import 'dart:async';

import 'package:argus/app/platform/platform_host.dart';
import 'package:argus/core/bridge/bridge.dart';
import 'package:argus/core/client/client.dart';
import 'package:riverpod_annotation/riverpod_annotation.dart';

import 'client_bootstrap.dart';

part 'foreground_execution_coordinator.g.dart';

/// Creates the one app-lifetime coordinator over the root client's focused
/// capabilities. Desktop composition supplies no host and remains pass-through.
@Riverpod(keepAlive: true)
ForegroundExecutionCoordinator foregroundExecutionCoordinator(Ref ref) {
  final client = ref.watch(argusClientProvider);
  final coordinator = ForegroundExecutionCoordinator(
    sources: client.sources,
    jobs: client.jobs,
    refresh: client.refresh,
    events: client.events,
    host: ref.watch(foregroundExecutionHostApiProvider),
  );
  ref.onDispose(() => unawaited(coordinator.dispose()));
  return coordinator;
}

/// App-composition decorator that hosts qualifying Library and composed-refresh
/// admissions.
///
/// The coordinator owns only transient native leases. Jobs and Sources remain
/// the authoritative product APIs, and every reconciliation reads current
/// durable Jobs state before changing the lease set or notification
/// projection.
final class ForegroundExecutionCoordinator {
  factory ForegroundExecutionCoordinator({
    required SourcesApi sources,
    required JobsApi jobs,
    required LibraryRefreshApi refresh,
    required EventsApi events,
    ForegroundExecutionHostApi? host,
    FrbExecutionHostControl? executionHostControl,
  }) => ForegroundExecutionCoordinator._(
    sources,
    jobs,
    refresh,
    events,
    host,
    executionHostControl,
  );

  ForegroundExecutionCoordinator._(
    this._sources,
    this._jobs,
    this._refresh,
    this._events,
    this._host,
    FrbExecutionHostControl? executionHostControl,
  ) : _executionHostControl =
          executionHostControl ?? FrbExecutionHostControl() {
    final executionHost = _host;
    if (executionHost == null) return;
    _hostEventsSubscription = executionHost.events.listen((event) {
      unawaited(_handleHostEvent(event));
    });
    _runtimeEventsSubscription = _events.events.listen((_) {
      unawaited(_reconcileSerialized().catchError((_) {}));
    });
  }

  final SourcesApi _sources;
  final JobsApi _jobs;
  final LibraryRefreshApi _refresh;
  final EventsApi _events;
  final ForegroundExecutionHostApi? _host;
  final FrbExecutionHostControl _executionHostControl;
  final List<_ForegroundLeaseRecord> _leases = [];
  final Map<JobRunId, Future<void>> _cancellationInFlight = {};
  Future<void> _admissionTail = Future<void>.value();
  // Admission overlap requests a follow-up, but a complete snapshot can still
  // retire bindings that existed before its read began.
  int _admissionsInFlight = 0;
  int _admissionGeneration = 0;
  Future<void>? _reconciliation;
  // A trigger during a read requests another authoritative job list afterward.
  bool _reconciliationPending = false;
  // Pending reads retry cleanup only when one of their triggers requested it.
  bool _reconciliationPendingRetryCleanupRecords = false;
  // If a queued read fails, allow one final pass to check durable state.
  bool _reconciliationPendingFailureFallback = false;
  // Admissions do not wait for a queued background read to finish.
  bool _reconciliationIsBackgroundHandoff = false;
  StreamSubscription<ForegroundExecutionHostEvent>? _hostEventsSubscription;
  StreamSubscription<RuntimeEvent>? _runtimeEventsSubscription;
  bool _disposed = false;

  /// Sources API decorated with pre-admission foreground hosting.
  late final SourcesApi sourcesApi = ForegroundHostedSourcesApi(this, _sources);

  /// Jobs API decorated with authoritative retry qualification and hosting.
  late final JobsApi jobsApi = ForegroundHostedJobsApi(this, _jobs);

  /// Library refresh admissions decorated with the existing native lease.
  late final LibraryRefreshApi refreshApi = ForegroundHostedLibraryRefreshApi(
    this,
    _refresh,
  );

  /// Releases transient native state and detaches event listeners.
  Future<void> dispose() async {
    if (_disposed) return;
    _disposed = true;
    await _hostEventsSubscription?.cancel();
    await _runtimeEventsSubscription?.cancel();
    await _releaseAllLeases();
  }

  Future<T> admit<T>(
    Future<T> Function() operation, {
    required JobRunId? Function(T result) jobRunIdOf,
  }) async {
    // Serialize direct admissions so one response cannot release the
    // provisional lease belonging to another durable call still in flight.
    final previous = _admissionTail;
    final turn = Completer<void>();
    _admissionTail = turn.future;
    await previous;
    try {
      if (_disposed) {
        throw StateError('Foreground coordinator disposed before admission.');
      }
      final host = _host;
      if (host == null) return operation();

      // The native acknowledgement is awaited before the durable call begins.
      final lease = await host.acquireLibraryScanLease();
      if (_disposed) {
        // dispose() could not release a lease that had not entered _leases.
        try {
          await host.releaseLease(lease);
        } catch (_) {
          // Retry the same opaque lease once after a failed release.
          await host.releaseLease(lease);
        }
        throw StateError('Foreground coordinator disposed during admission.');
      }
      final record = _ForegroundLeaseRecord(lease);
      _leases.add(record);
      _admissionsInFlight++;
      _admissionGeneration++;
      try {
        late final T result;
        late final JobRunId? jobRunId;
        try {
          result = await operation();
          jobRunId = jobRunIdOf(result);
        } finally {
          _admissionsInFlight--;
        }
        if (_disposed ||
            record.invalidated ||
            record.cleanupOnly ||
            jobRunId == null ||
            _leases.any(
              (current) =>
                  !identical(current, record) &&
                  !current.cleanupOnly &&
                  current.jobRunId == jobRunId,
            )) {
          _startLeaseCleanup(record);
        } else {
          record.jobRunId = jobRunId;
          _admissionGeneration++;
        }
        // A successful result is returned unchanged even if a secondary
        // notification projection update fails.
        try {
          await _reconcileSerialized(
            waitForBackgroundHandoff: false,
            retryCleanupRecords: false,
          );
        } catch (_) {
          // The next runtime event or direct admission retries authority reads.
        }
        return result;
      } catch (error, stackTrace) {
        _startLeaseCleanup(record);
        try {
          await _reconcileSerialized(
            waitForBackgroundHandoff: false,
            retryCleanupRecords: false,
          );
        } catch (_) {
          // Preserve the original typed product failure exactly.
        }
        Error.throwWithStackTrace(error, stackTrace);
      }
    } finally {
      turn.complete();
    }
  }

  Future<RetryJobResult> retry(JobRunId jobRunId) async {
    if (_host == null) return _jobs.retryJob(jobRunId);

    // Retry qualification is authoritative and must precede lease acquisition.
    final detail = await _jobs.getJob(jobRunId);
    final qualifies =
        _foregroundOperationTypes.contains(detail.job.operationType) &&
        detail.job.controls.canRetry;
    if (!qualifies) return _jobs.retryJob(jobRunId);
    return admit(
      () => _jobs.retryJob(jobRunId),
      jobRunIdOf: (result) => switch (result) {
        RetryJobResultAdmitted(:final handle) => handle.jobRunId,
        RetryJobResultAlreadyRetried() || RetryJobResultNotAdmitted() => null,
      },
    );
  }

  Future<void> _reconcileAcceptedCancellation() async {
    try {
      await _reconcileSerialized();
    } catch (_) {
      // A failed read cannot undo the accepted cancellation result.
      return;
    }
    if (_leases.isNotEmpty && !_disposed) {
      try {
        await _reconcileSerialized();
      } catch (_) {
        // Keep the lease until an authoritative read can release it.
      }
    }
  }

  Future<void> _handleHostEvent(ForegroundExecutionHostEvent event) async {
    if (_disposed) return;
    switch (event) {
      case ForegroundExecutionCancelRequested(:final jobRunId):
        await _cancelFromNative(jobRunId);
      case ForegroundExecutionTimedOut():
        await _reportHostStop(ExecutionHostStopReason.timeout);
      case ForegroundExecutionHostLost():
        await _reportHostStop(ExecutionHostStopReason.hostLost);
    }
  }

  Future<void> _cancelFromNative(JobRunId jobRunId) async {
    final existing = _cancellationInFlight[jobRunId];
    if (existing != null) return existing;
    final operation = () async {
      final result = await _jobs.cancelJob(jobRunId);
      if (result == CancelJobResult.cancellationRequested) {
        await _reconcileAcceptedCancellation();
      } else {
        await _reconcileSerialized();
      }
    }();
    _cancellationInFlight[jobRunId] = operation;
    try {
      await operation;
    } finally {
      _cancellationInFlight.remove(jobRunId);
    }
  }

  Future<void> _reportHostStop(ExecutionHostStopReason reason) async {
    final leasesAtHostStop = _leases
        .where((record) => !record.cleanupOnly)
        .toList();
    for (final record in leasesAtHostStop) {
      if (record.jobRunId == null) record.invalidated = true;
    }
    final capturedJobRunIds = leasesAtHostStop
        .map((record) => record.jobRunId)
        .whereType<JobRunId>()
        .toSet();
    try {
      final active = await _readActiveWithOneQueryRetry();
      final ids = [
        for (final item in active)
          if (capturedJobRunIds.contains(item.jobRunId)) item.jobRunId,
      ];
      if (ids.isNotEmpty && !_disposed) {
        await _reportExecutionHostStopForIds(ids, reason);
      }
    } catch (_) {
      // An exhausted read cannot authorize a stop for any job ID.
    } finally {
      await _invalidateLeasesAfterHostStop(leasesAtHostStop);
      _scheduleReconciliationAfterHostStop();
    }
  }

  void _scheduleReconciliationAfterHostStop() {
    final hasBoundLease = _leases.any(
      (record) => !record.cleanupOnly && record.jobRunId != null,
    );
    if (_disposed || !hasBoundLease) return;

    // A failed host-stop report may leave no Jobs event to refresh surviving owners.
    unawaited(
      _reconcileSerialized(
        waitForBackgroundHandoff: false,
        isBackgroundHandoff: true,
        retryCleanupRecords: false,
      ).catchError((_) {}),
    );
  }

  /// Coalesces active-job reads and schedules follow-up reads after each pass.
  ///
  /// Admissions can continue while a background follow-up runs. A failed
  /// follow-up gets one recovery pass; another trigger is needed if it fails.
  Future<void> _reconcileSerialized({
    bool waitForBackgroundHandoff = true,
    bool isBackgroundHandoff = false,
    bool retryOnceAfterFailure = false,
    bool retryCleanupRecords = true,
  }) async {
    if (_host == null || _disposed) return;
    final existing = _reconciliation;
    if (existing != null) {
      _reconciliationPending = true;
      _reconciliationPendingRetryCleanupRecords |= retryCleanupRecords;
      _reconciliationPendingFailureFallback = true;
      if (_reconciliationIsBackgroundHandoff && !waitForBackgroundHandoff) {
        return;
      }
      return existing;
    }
    final pendingFailureFallback = _reconciliationPendingFailureFallback;
    final pendingRetryCleanupRecords =
        _reconciliationPendingRetryCleanupRecords;
    _reconciliationPending = false;
    _reconciliationPendingRetryCleanupRecords = false;
    _reconciliationPendingFailureFallback = false;
    final retryCleanupForOperation =
        retryCleanupRecords || pendingRetryCleanupRecords;
    final allowFailureFallback =
        retryOnceAfterFailure || pendingFailureFallback;
    _reconciliationIsBackgroundHandoff = isBackgroundHandoff;
    final operation = Future<void>.value().then((_) async {
      if (_disposed) return;
      if (retryCleanupForOperation) await _retryCleanupRecords();
      if (_disposed) return;
      await _reconcileWithOneQueryRetry(
        retryCleanupRecords: retryCleanupForOperation,
      );
    });
    _reconciliation = operation;
    try {
      await operation;
    } catch (error, stackTrace) {
      if (allowFailureFallback && !_disposed && _leases.isNotEmpty) {
        _reconciliationPending = true;
        _reconciliationPendingRetryCleanupRecords |= retryCleanupForOperation;
      }
      Error.throwWithStackTrace(error, stackTrace);
    } finally {
      if (identical(_reconciliation, operation)) {
        _reconciliation = null;
        _reconciliationIsBackgroundHandoff = false;
        final handoffPendingDemand =
            _reconciliationPending &&
            !_disposed &&
            _leases.isNotEmpty &&
            _admissionsInFlight == 0;
        final retryHandoffAfterFailure = _reconciliationPendingFailureFallback;
        final retryCleanupOnHandoff = _reconciliationPendingRetryCleanupRecords;
        if (handoffPendingDemand || _disposed || _leases.isEmpty) {
          _reconciliationPending = false;
          _reconciliationPendingRetryCleanupRecords = false;
          _reconciliationPendingFailureFallback = false;
        }
        if (handoffPendingDemand) {
          unawaited(
            _reconcileSerialized(
              waitForBackgroundHandoff: false,
              isBackgroundHandoff: true,
              retryOnceAfterFailure: retryHandoffAfterFailure,
              retryCleanupRecords: retryCleanupOnHandoff,
            ).catchError((_) {}),
          );
        }
      }
    }
  }

  Future<void> _reconcileWithOneQueryRetry({
    required bool retryCleanupRecords,
  }) async {
    final admissionGeneration = _admissionGeneration;
    final admissionWasInFlight = _admissionsInFlight > 0;
    final bindingsAtReadStart = <_ForegroundLeaseRecord, JobRunId>{};
    for (final record in _leases) {
      final jobRunId = record.jobRunId;
      if (!record.cleanupOnly && jobRunId != null) {
        bindingsAtReadStart[record] = jobRunId;
      }
    }
    final active = await _readActiveWithOneQueryRetry();
    if (_disposed) return;
    if (admissionWasInFlight || admissionGeneration != _admissionGeneration) {
      _reconciliationPending = true;
      _reconciliationPendingRetryCleanupRecords |= retryCleanupRecords;
    }
    await _applyAuthoritativeActiveJobs(
      active,
      bindingsAtReadStart: bindingsAtReadStart,
    );
  }

  Future<List<JobListItem>> _readActiveWithOneQueryRetry() async {
    try {
      return await _readActiveQualifyingJobs();
    } catch (_) {
      // A transient Jobs read failure retains provisional leases. Only the
      // authoritative query is retried once; no business command is replayed.
      await Future<void>.delayed(Duration.zero);
      return _readActiveQualifyingJobs();
    }
  }

  Future<List<JobListItem>> _readActiveQualifyingJobs() async {
    final page = await _jobs.listActiveJobs();
    return [
      for (final item in page.items)
        if (_foregroundOperationTypes.contains(item.operationType) &&
            !item.lifecycleState.isTerminal)
          item,
    ];
  }

  Future<void> _applyAuthoritativeActiveJobs(
    List<JobListItem> active, {
    required Map<_ForegroundLeaseRecord, JobRunId> bindingsAtReadStart,
  }) async {
    final host = _host;
    if (host == null) return;
    final activeIds = {for (final item in active) item.jobRunId};
    for (final entry in bindingsAtReadStart.entries) {
      final record = entry.key;
      if (!_leases.any((current) => identical(current, record)) ||
          record.cleanupOnly ||
          record.jobRunId != entry.value) {
        continue;
      }
      if (!activeIds.contains(entry.value)) {
        _startLeaseCleanup(record);
      }
    }
    final hostedActive = [
      for (final item in active)
        if (bindingsAtReadStart.entries.any((entry) {
          final record = entry.key;
          return entry.value == item.jobRunId &&
              _leases.any((current) => identical(current, record)) &&
              !record.cleanupOnly &&
              record.jobRunId == entry.value;
        }))
          item,
    ];
    final generation = _admissionGeneration;
    final projection = await _projectionFor(hostedActive);
    final hasUncapturedBoundLease = _leases.any((record) {
      final jobRunId = record.jobRunId;
      return !record.cleanupOnly &&
          jobRunId != null &&
          bindingsAtReadStart[record] != jobRunId;
    });
    if (generation == _admissionGeneration &&
        !_disposed &&
        !hasUncapturedBoundLease) {
      await _updateProjection(projection);
    }
  }

  Future<void> _reportExecutionHostStopForIds(
    List<JobRunId> jobRunIds,
    ExecutionHostStopReason reason,
  ) async {
    for (
      var offset = 0;
      offset < jobRunIds.length;
      offset += FrbExecutionHostControl.maxJobRunIds
    ) {
      // Do not send another batch after disposal hands off host ownership.
      if (_disposed) return;
      final end =
          offset + FrbExecutionHostControl.maxJobRunIds < jobRunIds.length
          ? offset + FrbExecutionHostControl.maxJobRunIds
          : jobRunIds.length;
      await _executionHostControl.reportExecutionHostStop(
        jobRunIds: jobRunIds.sublist(offset, end),
        reason: reason,
      );
    }
  }

  Future<ForegroundExecutionProjection> _projectionFor(
    List<JobListItem> active,
  ) async {
    if (active.isEmpty) {
      return const ForegroundExecutionProjection(activeJobCount: 0);
    }
    var phase = active.length == 1 ? active.single.phase : null;
    final operationLabel = active.length == 1
        ? _foregroundOperationLabel(active.single.operationType)
        : 'Library work';
    int? completedUnits;
    int? totalUnits;
    String? statusKey;
    JobRunId? cancellableJobRunId;
    if (active.length == 1) {
      try {
        final detail = await _jobs.getJob(active.single.jobRunId);
        if (detail.job.controls.canCancel) {
          cancellableJobRunId = active.single.jobRunId;
        }
        if (detail.operationDetail case OperationDetailLibraryScan(
          :final detail,
        )) {
          phase ??= detail.progress.phase;
          completedUnits = detail.progress.completedUnits;
          totalUnits = detail.progress.totalUnits;
          statusKey = detail.progress.statusKey;
        } else {
          final progress = switch (detail.operationDetail) {
            OperationDetailLibraryRefresh(:final detail) => detail.progress,
            OperationDetailGameRefresh(:final detail) => detail.progress,
            OperationDetailLibraryResolutionRefresh(:final detail) =>
              detail.progress,
            OperationDetailLibraryScan() => null,
          };
          if (progress != null) {
            phase ??= progress.phase;
            completedUnits = progress.completedUnits;
            totalUnits = progress.totalUnits;
            statusKey = progress.statusKey;
          }
        }
      } catch (_) {
        // A bounded list read remains useful for count/projection even when a
        // detail read is temporarily unavailable; no cancel action is shown.
      }
    }
    return ForegroundExecutionProjection(
      activeJobCount: active.length,
      completedUnits: completedUnits,
      totalUnits: totalUnits,
      phase: phase,
      statusKey: statusKey,
      operationLabel: operationLabel,
      cancellableJobRunId: cancellableJobRunId,
    );
  }

  Future<void> _updateProjection(ForegroundExecutionProjection projection) {
    final host = _host;
    return host == null
        ? Future<void>.value()
        : host.updateProjection(projection);
  }

  Future<void> _releaseAllLeases() async {
    final host = _host;
    if (host == null) return;
    Object? firstFailure;
    StackTrace? firstStack;
    for (final record in List<_ForegroundLeaseRecord>.of(_leases)) {
      if (!_leases.any((current) => identical(current, record))) continue;
      try {
        await _releaseLeaseRecord(record, retryCleanup: true);
      } catch (error, stackTrace) {
        firstFailure ??= error;
        firstStack ??= stackTrace;
      }
    }
    if (firstFailure != null) {
      Error.throwWithStackTrace(firstFailure, firstStack!);
    }
  }

  /// Releases the lease snapshot tied to a host-stop report.
  ///
  /// Admissions that finish while the report is pending keep their leases.
  Future<void> _invalidateLeasesAfterHostStop(
    List<_ForegroundLeaseRecord> leasesAtHostStop,
  ) async {
    final host = _host;
    if (host == null) return;
    // Claim every captured record before awaiting any native release so an
    // overlapping Jobs read cannot publish a host already declared lost.
    final releases = [
      for (final record in leasesAtHostStop)
        _releaseLeaseRecord(record).catchError((Object _) {}),
    ];
    for (final release in releases) {
      await release;
    }
    // Do not overwrite a projection published by a replacement coordinator.
    if (_disposed) return;
    if (!_leases.any((record) => !record.cleanupOnly)) {
      try {
        await host.updateProjection(
          const ForegroundExecutionProjection(activeJobCount: 0),
        );
      } catch (_) {
        // Projection cleanup is secondary to the host-stop control report.
      }
    }
  }

  Future<void> _retryCleanupRecords() async {
    for (final record in List<_ForegroundLeaseRecord>.of(_leases)) {
      if (_disposed) return;
      if (!record.cleanupOnly || record.releaseFuture != null) continue;
      unawaited(
        _releaseLeaseRecord(
          record,
          retryCleanup: true,
        ).catchError((Object _) {}),
      );
    }
  }

  /// Releases one lease record, joining any release already in progress.
  ///
  /// A cleanup pass or disposal can retry one confirmed failed release.
  Future<void> _releaseLeaseRecord(
    _ForegroundLeaseRecord record, {
    bool retryCleanup = false,
  }) async {
    while (true) {
      final existing = record.releaseFuture;
      if (existing != null) {
        try {
          await existing;
          return;
        } catch (_) {
          if (!retryCleanup || record.releaseAttemptCount >= 2) rethrow;
          // The failed attempt clears its slot before this future completes.
          // Loop so one caller claims the next attempt and others join it.
          continue;
        }
      }
      if (record.cleanupOnly && !retryCleanup) return;
      if (record.releaseAttemptCount >= 2) {
        final failure = record.lastReleaseFailure;
        if (failure != null) {
          Error.throwWithStackTrace(failure, record.lastReleaseStack!);
        }
        return;
      }
      record.cleanupOnly = true;
      record.jobRunId = null;
      _admissionGeneration++;
      final host = _host;
      if (host == null) return;
      record.releaseAttemptCount++;
      late final Future<void> release;
      release =
          Future<void>.microtask(() async {
            try {
              await host.releaseLease(record.lease);
              _leases.removeWhere((current) => identical(current, record));
              record.lastReleaseFailure = null;
              record.lastReleaseStack = null;
            } catch (error, stackTrace) {
              record.lastReleaseFailure = error;
              record.lastReleaseStack = stackTrace;
              Error.throwWithStackTrace(error, stackTrace);
            }
          }).whenComplete(() {
            if (identical(record.releaseFuture, release)) {
              record.releaseFuture = null;
            }
          });
      record.releaseFuture = release;
      try {
        await release;
        return;
      } catch (_) {
        if (!retryCleanup || record.releaseAttemptCount >= 2) rethrow;
        // Use the remaining cleanup attempt when this caller started the
        // release instead of joining an existing release future.
        continue;
      }
    }
  }

  /// Starts cleanup without holding up admission or projection work.
  ///
  /// The lease record keeps the release attempt available for reconciliation
  /// and disposal to join. A failed release stays outside hosted ownership.
  void _startLeaseCleanup(_ForegroundLeaseRecord record) {
    unawaited(_releaseLeaseRecord(record).catchError((Object _) {}));
  }
}

final class _ForegroundLeaseRecord {
  _ForegroundLeaseRecord(this.lease);

  final ForegroundExecutionLease lease;
  JobRunId? jobRunId;
  bool invalidated = false;
  bool cleanupOnly = false;
  // Each record gets one initial attempt and at most one retry.
  int releaseAttemptCount = 0;
  Object? lastReleaseFailure;
  StackTrace? lastReleaseStack;
  Future<void>? releaseFuture;
}

const Set<String> _foregroundOperationTypes = <String>{
  'library_scan',
  'library_refresh',
  'game_refresh',
  'library_resolution_refresh',
};

String _foregroundOperationLabel(String operationType) =>
    switch (operationType) {
      'library_scan' => 'Library scan',
      'library_refresh' => 'Library refresh',
      'game_refresh' => 'Game refresh',
      'library_resolution_refresh' => 'Metadata resolution',
      _ => 'Library work',
    };

/// Sources forwarding wrapper owned exclusively by app composition.
final class ForegroundHostedSourcesApi implements SourcesApi {
  const ForegroundHostedSourcesApi(this._coordinator, this._delegate);

  final ForegroundExecutionCoordinator _coordinator;
  final SourcesApi _delegate;

  @override
  Future<LibraryRootPage> listLibraryRoots({
    required int offset,
    required int pageSize,
  }) => _delegate.listLibraryRoots(offset: offset, pageSize: pageSize);

  @override
  Future<LibraryRoot> getLibraryRoot(LibraryRootId libraryRootId) =>
      _delegate.getLibraryRoot(libraryRootId);

  @override
  Future<AddLocalLibraryRootResult> addLocalLibraryRoot(
    LocalFilesystemRootSelection selection,
  ) => _delegate.addLocalLibraryRoot(selection);

  @override
  Future<AddLocalLibraryRootAndScanResult> addLocalLibraryRootAndScan(
    LocalFilesystemRootSelection selection,
  ) => _coordinator.admit(
    () => _delegate.addLocalLibraryRootAndScan(selection),
    jobRunIdOf: (result) => switch (result) {
      AddLocalLibraryRootAndScanResultAddedAndScanAdmitted(:final handle) =>
        handle.jobRunId,
      AddLocalLibraryRootAndScanResultAddedButScanNotAdmitted() ||
      AddLocalLibraryRootAndScanResultAlreadyConfigured() ||
      AddLocalLibraryRootAndScanResultOverlapsExisting() => null,
    },
  );

  @override
  Future<RemoveLibraryRootResult> removeLibraryRoot(
    LibraryRootId libraryRootId,
  ) => _delegate.removeLibraryRoot(libraryRootId);

  @override
  Future<StartLibraryScanResult> startLibraryScan(
    LibraryRootId libraryRootId,
  ) => _coordinator.admit(
    () => _delegate.startLibraryScan(libraryRootId),
    jobRunIdOf: (result) => switch (result) {
      StartLibraryScanResultAdmitted(:final handle) => handle.jobRunId,
      StartLibraryScanResultAlreadyScanning() => null,
    },
  );

  @override
  Future<StartLibraryScanAllResult> startLibraryScanAll(
    ScanAllRequestIdentity requestIdentity,
  ) => _delegate.startLibraryScanAll(requestIdentity);

  @override
  Future<SourceEntryChildrenPage> listSourceEntryChildren({
    required LibraryRootId libraryRootId,
    SourceEntryId? parentSourceEntryId,
    String? cursor,
    required int pageSize,
  }) => _delegate.listSourceEntryChildren(
    libraryRootId: libraryRootId,
    parentSourceEntryId: parentSourceEntryId,
    cursor: cursor,
    pageSize: pageSize,
  );

  @override
  Future<SourceEntryDetail> getSourceEntry(SourceEntryId sourceEntryId) =>
      _delegate.getSourceEntry(sourceEntryId);

  @override
  Future<List<LocalFilesystemBrowseRoot>> listLocalFilesystemBrowseRoots() =>
      _delegate.listLocalFilesystemBrowseRoots();

  @override
  Future<LocalFilesystemBrowsePage> listLocalFilesystemBrowseDirectories({
    required LocalFilesystemBrowseLocation location,
    String? cursor,
    required int pageSize,
  }) => _delegate.listLocalFilesystemBrowseDirectories(
    location: location,
    cursor: cursor,
    pageSize: pageSize,
  );
}

/// Coordinates the initial onboarding refresh with the foreground lease.
final class ForegroundHostedLibraryOnboardingApi
    implements LibraryOnboardingApi {
  const ForegroundHostedLibraryOnboardingApi(this._coordinator, this._delegate);

  final ForegroundExecutionCoordinator _coordinator;
  final LibraryOnboardingApi _delegate;

  @override
  Future<LibraryOnboardingState> getState() => _delegate.getState();

  @override
  Future<LibraryOnboardingState> confirmMetadataPreferences(
    MetadataSettings settings,
  ) => _delegate.confirmMetadataPreferences(settings);

  @override
  Future<LibraryOnboardingState> recordProviderSetup(
    LibraryProviderSetupDecision decision,
  ) => _delegate.recordProviderSetup(decision);

  @override
  Future<CompleteLibraryOnboardingAndRefreshResult> completeAndRefresh() =>
      _coordinator.admit(
        _delegate.completeAndRefresh,
        jobRunIdOf: (result) => switch (result) {
          CompleteLibraryOnboardingAndRefreshResultAdmitted(:final handle) =>
            handle.jobRunId,
          CompleteLibraryOnboardingAndRefreshResultNotAdmitted() => null,
        },
      );

  @override
  Future<AddLibraryRootAndRefreshResult> addLibraryRootAndRefresh(
    LocalFilesystemRootSelection selection,
  ) => _delegate.addLibraryRootAndRefresh(selection);
}

/// Library refresh forwarding wrapper owned exclusively by app composition.
final class ForegroundHostedLibraryRefreshApi implements LibraryRefreshApi {
  const ForegroundHostedLibraryRefreshApi(this._coordinator, this._delegate);

  final ForegroundExecutionCoordinator _coordinator;
  final LibraryRefreshApi _delegate;

  @override
  Future<OperationHandle> startGameRefresh({
    required List<GameId> gameIds,
    required RefreshMode mode,
  }) => _coordinator.admit(
    () => _delegate.startGameRefresh(gameIds: gameIds, mode: mode),
    jobRunIdOf: (handle) => handle.jobRunId,
  );

  @override
  Future<OperationHandle> refreshLibrary() => _coordinator.admit(
    _delegate.refreshLibrary,
    jobRunIdOf: (handle) => handle.jobRunId,
  );
}

/// Jobs forwarding wrapper owned exclusively by app composition.
final class ForegroundHostedJobsApi implements JobsApi {
  const ForegroundHostedJobsApi(this._coordinator, this._delegate);

  final ForegroundExecutionCoordinator _coordinator;
  final JobsApi _delegate;

  @override
  Future<JobSummaryPage> listActiveJobs() => _delegate.listActiveJobs();

  @override
  Future<JobSummaryPage> listRecentTerminalJobs({
    required int offset,
    required int pageSize,
  }) => _delegate.listRecentTerminalJobs(offset: offset, pageSize: pageSize);

  @override
  Future<JobDetail> getJob(JobRunId jobRunId) => _delegate.getJob(jobRunId);

  @override
  Future<CancelJobResult> cancelJob(JobRunId jobRunId) async {
    final result = await _delegate.cancelJob(jobRunId);
    if (result == CancelJobResult.cancellationRequested) {
      unawaited(_coordinator._reconcileAcceptedCancellation());
    }
    return result;
  }

  @override
  Future<RetryJobResult> retryJob(JobRunId jobRunId) =>
      _coordinator.retry(jobRunId);

  @override
  Future<LibraryRootScanAdmission?> getRootScanAdmission(
    LibraryRootId libraryRootId,
  ) => _delegate.getRootScanAdmission(libraryRootId);

  @override
  Future<LibraryScanAllRequestResolution> resolveScanAllRequest(
    ScanAllRequestIdentity requestIdentity,
  ) => _delegate.resolveScanAllRequest(requestIdentity);

  @override
  Future<ActiveJobSummary> getActiveJobSummary() =>
      _delegate.getActiveJobSummary();
}
