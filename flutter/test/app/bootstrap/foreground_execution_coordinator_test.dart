import 'dart:async';

import 'package:argus/app/bootstrap/foreground_execution_coordinator.dart';
import 'package:argus/app/platform/application/foreground_execution_host_api.dart';
import 'package:argus/core/bridge/bridge.dart';
import 'package:argus/core/client/client.dart';
import 'package:flutter_test/flutter_test.dart';

import '../../features/jobs/jobs_test_fakes.dart' as jobs_fakes;
import '../../features/library/library_test_fakes.dart' as library_fakes;
import '../../features/sources/sources_test_fakes.dart' as sources_fakes;

void main() {
  const admittedJobId = JobRunId('11111111111111111111111111111111');
  const activeJobId = JobRunId('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa');
  const secondActiveJobId = JobRunId('bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb');

  Future<void> admitTestJob(
    ForegroundExecutionCoordinator coordinator, {
    JobRunId jobRunId = activeJobId,
  }) => coordinator.admit(() async {}, jobRunIdOf: (_) => jobRunId);

  test('acquires before Add & Scan and retains an admitted lease', () async {
    final host = FakeForegroundHost();
    final sources = sources_fakes.FakeSourcesApi();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: admittedJobId.value)],
    );
    var admissionSawLease = false;
    sources.onAddAndScan = (selection) {
      admissionSawLease = host.leases.isNotEmpty;
      return AddLocalLibraryRootAndScanResult.addedAndScanAdmitted(
        root: sources_fakes.fakeRoot(id: 'cccccccccccccccccccccccccccccccc'),
        handle: const OperationHandle(
          jobRunId: admittedJobId,
          operationType: 'library_scan',
        ),
      );
    };
    final coordinator = makeCoordinator(host, sources, jobs);

    final result = await coordinator.sourcesApi.addLocalLibraryRootAndScan(
      LocalFilesystemRootSelection.path('/library/Games'),
    );

    expect(result, isA<AddLocalLibraryRootAndScanResultAddedAndScanAdmitted>());
    expect(admissionSawLease, isTrue);
    expect(host.acquireCalls, 1);
    expect(host.leases, hasLength(1));
    await coordinator.dispose();
  });

  test(
    'serializes direct admissions while reconciliation is in flight',
    () async {
      final host = FakeForegroundHost();
      final sources = sources_fakes.FakeSourcesApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: admittedJobId.value)],
      );
      final listStarted = Completer<void>();
      final releaseList = Completer<void>();
      var firstList = true;
      jobs.listGate = () async {
        if (!firstList) return;
        firstList = false;
        listStarted.complete();
        await releaseList.future;
      };
      final coordinator = makeCoordinator(host, sources, jobs);

      final first = coordinator.sourcesApi.addLocalLibraryRootAndScan(
        LocalFilesystemRootSelection.path('/library/First'),
      );
      await listStarted.future;
      final second = coordinator.sourcesApi.addLocalLibraryRootAndScan(
        LocalFilesystemRootSelection.path('/library/Second'),
      );
      await Future<void>.delayed(Duration.zero);

      expect(sources.addAndScanCalls, 1);
      releaseList.complete();
      await Future.wait([first, second]);

      expect(sources.addAndScanCalls, 2);
      expect(host.acquireCalls, 2);
      await coordinator.dispose();
    },
  );

  test('acquires before Start Scan and retains an admitted lease', () async {
    final host = FakeForegroundHost();
    final sources = sources_fakes.FakeSourcesApi();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: admittedJobId.value)],
    );
    var admissionSawLease = false;
    sources.onStartScan = (_) {
      admissionSawLease = host.leases.isNotEmpty;
      return const StartLibraryScanResult.admitted(
        OperationHandle(jobRunId: admittedJobId, operationType: 'library_scan'),
      );
    };
    final coordinator = makeCoordinator(host, sources, jobs);

    final result = await coordinator.sourcesApi.startLibraryScan(
      const LibraryRootId('cccccccccccccccccccccccccccccccc'),
    );

    expect(result, isA<StartLibraryScanResultAdmitted>());
    expect(admissionSawLease, isTrue);
    expect(sources.startScanCalls, 1);
    expect(host.acquireCalls, 1);
    expect(host.leases, hasLength(1));
    await coordinator.dispose();
  });

  test('lease acquisition failure prevents durable admission', () async {
    final host = FakeForegroundHost()
      ..acquireFailure = const TransportFailure('foreground unavailable');
    final sources = sources_fakes.FakeSourcesApi();
    final jobs = jobs_fakes.FakeJobsApi();
    final coordinator = makeCoordinator(host, sources, jobs);

    await expectLater(
      coordinator.sourcesApi.addLocalLibraryRootAndScan(
        LocalFilesystemRootSelection.path('/library/Games'),
      ),
      throwsA(isA<TransportFailure>()),
    );

    expect(sources.addAndScanCalls, 0);
    await coordinator.dispose();
  });

  test(
    'extractor failure decrements once and drains demand after a gated admission',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        events: events,
      );
      await admitTestJob(coordinator);
      final initialLease = host.leases.single;
      jobs.activeJobResponses.addAll([
        [jobs_fakes.jobItem(id: activeJobId.value)],
        [jobs_fakes.jobItem(id: activeJobId.value)],
        [
          jobs_fakes.jobItem(id: activeJobId.value),
          jobs_fakes.jobItem(id: secondActiveJobId.value),
        ],
      ]);
      final firstReadStarted = Completer<void>();
      final finishFirstRead = Completer<void>();
      final backgroundReadStarted = Completer<void>();
      final finishBackgroundRead = Completer<void>();
      final finalReadStarted = Completer<void>();
      final failedLeaseReleased = Completer<void>();
      host.onLeaseReleased = (lease) {
        if (!identical(lease, initialLease) &&
            !failedLeaseReleased.isCompleted) {
          failedLeaseReleased.complete();
        }
      };
      jobs.listGate = () async {
        switch (jobs.activeCalls) {
          case 2:
            firstReadStarted.complete();
            await finishFirstRead.future;
          case 3:
            backgroundReadStarted.complete();
            await finishBackgroundRead.future;
          case 4:
            finalReadStarted.complete();
        }
      };
      void emitStateChange(BigInt sequence) {
        events.emit(
          RuntimeEvent(
            runtimeInstanceId: RuntimeInstanceId(
              '11111111111111111111111111111111',
            ),
            sequence: sequence,
            occurredAtMs: sequence,
            payload: const RuntimeEventPayload.jobStateChanged(
              jobRunId: activeJobId,
            ),
          ),
        );
      }

      emitStateChange(BigInt.one);
      await firstReadStarted.future;
      emitStateChange(BigInt.from(2));
      await pumpCoordinator();

      final extractorFailure = StateError(
        'synthetic admission receipt failure',
      );
      var operationCalls = 0;
      final failedAdmission = coordinator.admit<String>(() async {
        operationCalls++;
        return 'result without a readable receipt';
      }, jobRunIdOf: (_) => throw extractorFailure);
      await failedLeaseReleased.future;
      await pumpCoordinator();
      final secondOperationStarted = Completer<void>();
      final finishSecondOperation = Completer<void>();
      final secondAdmission = coordinator.admit<String>(() async {
        secondOperationStarted.complete();
        jobs.activeJobs = [
          jobs_fakes.jobItem(id: activeJobId.value),
          jobs_fakes.jobItem(id: secondActiveJobId.value),
        ];
        await finishSecondOperation.future;
        return 'accepted';
      }, jobRunIdOf: (_) => secondActiveJobId);

      finishFirstRead.complete();
      await expectLater(failedAdmission, throwsA(same(extractorFailure)));
      await secondOperationStarted.future;
      await pumpCoordinator();
      expect(backgroundReadStarted.isCompleted, isTrue);
      expect(finishSecondOperation.isCompleted, isFalse);

      final secondLease = host.leases.last;
      finishSecondOperation.complete();
      expect(await secondAdmission, 'accepted');
      finishBackgroundRead.complete();
      await finalReadStarted.future;
      await pumpCoordinator();

      expect(operationCalls, 1);
      expect(jobs.activeCalls, 4);
      expect(jobs.activeJobResponses, isEmpty);
      expect(host.leases, [same(initialLease), same(secondLease)]);
      expect(host.projections.last.activeJobCount, 2);
      await coordinator.dispose();
    },
  );

  test('Scan All remains raw pass-through', () async {
    final host = FakeForegroundHost();
    final sources = sources_fakes.FakeSourcesApi();
    sources.onStartScanAll = (request) =>
        const StartLibraryScanAllResult.nothingEligible(exclusions: []);
    final coordinator = makeCoordinator(
      host,
      sources,
      jobs_fakes.FakeJobsApi(),
    );

    await coordinator.sourcesApi.startLibraryScanAll(
      const ScanAllRequestIdentity('request-1'),
    );

    expect(host.acquireCalls, 0);
    expect(sources.startScanAllCalls, 1);
    await coordinator.dispose();
  });

  test('Library refresh acquires the existing foreground lease', () async {
    final host = FakeForegroundHost();
    final refresh = FakeLibraryRefreshApi();
    var admissionSawLease = false;
    refresh.onRefresh = () async {
      admissionSawLease = host.leases.isNotEmpty;
      return const OperationHandle(
        jobRunId: admittedJobId,
        operationType: 'library_refresh',
      );
    };
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: admittedJobId.value)],
      ),
      refresh: refresh,
    );

    final result = await coordinator.refreshApi.refreshLibrary();

    expect(result.operationType, 'library_refresh');
    expect(admissionSawLease, isTrue);
    expect(host.acquireCalls, 1);
    expect(host.leases, hasLength(1));
    await coordinator.dispose();
  });

  test(
    'onboarding refresh acquires its lease before durable completion',
    () async {
      final host = FakeForegroundHost();
      final acquireStarted = Completer<void>();
      final finishAcquire = Completer<void>();
      host.onAcquireLease = () async {
        acquireStarted.complete();
        await finishAcquire.future;
      };
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [
          const JobListItem(
            jobRunId: admittedJobId,
            operationType: 'library_refresh',
            lifecycleState: JobLifecycleState.running,
            createdAtMs: 1,
            cancellationRequested: false,
          ),
        ],
      );
      final onboarding = library_fakes.FakeLibraryOnboardingApi(
        library_fakes.completeLibraryOnboardingState(),
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
      );
      addTearDown(coordinator.dispose);

      final admission = ForegroundHostedLibraryOnboardingApi(
        coordinator,
        onboarding,
      ).completeAndRefresh();
      final acquiredBeforeCompletion = await Future.any<bool>([
        acquireStarted.future.then((_) => true),
        admission.then((_) => false),
      ]);
      final completionCallsBeforeAcquireRelease = onboarding.completeCalls;
      finishAcquire.complete();
      final result = await admission;

      expect(completionCallsBeforeAcquireRelease, 0);
      expect(acquiredBeforeCompletion, isTrue);
      expect(onboarding.completeCalls, 1);
      expect(result, isA<CompleteLibraryOnboardingAndRefreshResultAdmitted>());
      expect(host.acquireCalls, 1);
      expect(host.leases, hasLength(1));
    },
  );

  test(
    'keeps a provisional refresh lease while reconciliation is in flight',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final jobs = jobs_fakes.FakeJobsApi();
      final refreshStarted = Completer<void>();
      final refreshCompletion = Completer<OperationHandle>();
      final listStarted = Completer<void>();
      final releaseList = Completer<void>();
      final stopReasons = <ExecutionHostStopReason>[];
      var firstList = true;
      jobs.listGate = () async {
        if (!firstList) return;
        firstList = false;
        listStarted.complete();
        await releaseList.future;
      };
      final refresh = FakeLibraryRefreshApi()
        ..onRefresh = () {
          refreshStarted.complete();
          return refreshCompletion.future;
        };
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        refresh: refresh,
        events: events,
        onHostStop: ({required jobRunIds, required reason}) async {
          stopReasons.add(reason);
        },
      );
      addTearDown(coordinator.dispose);

      final admission = coordinator.refreshApi.refreshLibrary();
      await refreshStarted.future;
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.one,
          occurredAtMs: BigInt.one,
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: activeJobId,
          ),
        ),
      );
      await listStarted.future;
      releaseList.complete();
      await pumpCoordinator();
      final leasesBeforeAdmissionCompletes = host.leases.length;

      jobs.activeJobs = [
        const JobListItem(
          jobRunId: admittedJobId,
          operationType: 'library_refresh',
          lifecycleState: JobLifecycleState.running,
          createdAtMs: 1,
          cancellationRequested: false,
        ),
      ];
      refreshCompletion.complete(
        const OperationHandle(
          jobRunId: admittedJobId,
          operationType: 'library_refresh',
        ),
      );
      final result = await admission;

      expect(result.jobRunId, admittedJobId);
      expect(
        stopReasons,
        isEmpty,
        reason:
            'leases before completion: $leasesBeforeAdmissionCompletes; '
            'leases after completion: ${host.leases.length}',
      );
      expect(leasesBeforeAdmissionCompletes, 1);
      expect(host.leases, hasLength(1));
    },
  );

  test(
    'retry acquires only after authoritative LibraryScan retryability',
    () async {
      final host = FakeForegroundHost();
      final jobs = jobs_fakes.FakeJobsApi();
      const retryId = JobRunId('dddddddddddddddddddddddddddddddd');
      jobs.details[retryId] = jobs_fakes.jobDetail(
        id: retryId.value,
        canRetry: true,
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
      );

      await coordinator.jobsApi.retryJob(retryId);

      expect(jobs.getCalls, 1);
      expect(jobs.retryCalls, 1);
      expect(host.acquireCalls, 1);
      await coordinator.dispose();
    },
  );

  test(
    'non-LibraryScan retry stays raw and does not acquire a lease',
    () async {
      final host = FakeForegroundHost();
      final jobs = jobs_fakes.FakeJobsApi();
      const retryId = JobRunId('eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee');
      final detail = jobs_fakes.jobDetail(id: retryId.value, canRetry: true);
      jobs.details[retryId] = detail.copyWith(
        job: detail.job.copyWith(operationType: 'other_operation'),
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
      );

      await coordinator.jobsApi.retryJob(retryId);

      expect(jobs.getCalls, 1);
      expect(jobs.retryCalls, 1);
      expect(host.acquireCalls, 0);
      await coordinator.dispose();
    },
  );

  test('Add & Scan transport ambiguity is admitted exactly once', () async {
    final host = FakeForegroundHost();
    final sources = sources_fakes.FakeSourcesApi();
    sources.onAddAndScan = (_) {
      throw const TransportFailure(
        'Composite transport response was ambiguous',
        kind: TransportFailureKind.communicationFailed,
      );
    };
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final reported = <JobRunId>[];
    final coordinator = makeCoordinator(
      host,
      sources,
      jobs,
      onHostStop: ({required jobRunIds, required reason}) async {
        reported.addAll(jobRunIds);
      },
    );

    await expectLater(
      coordinator.sourcesApi.addLocalLibraryRootAndScan(
        LocalFilesystemRootSelection.path('/library/Games'),
      ),
      throwsA(isA<TransportFailure>()),
    );

    expect(sources.addAndScanCalls, 1);
    expect(jobs.activeCalls, 1);
    expect(host.acquireCalls, 1);
    expect(host.leases, isEmpty);
    expect(reported, isEmpty);
    expect(host.projections.last.activeJobCount, 0);
    await coordinator.dispose();
  });

  test(
    'typed nonadmission and duplicate receipt release provisional leases',
    () async {
      final host = FakeForegroundHost();
      final sources = sources_fakes.FakeSourcesApi();
      const rootId = LibraryRootId('cccccccccccccccccccccccccccccccc');
      sources.onStartScan = (_) => const StartLibraryScanResult.alreadyScanning(
        libraryRootId: rootId,
        activeJobRunId: activeJobId,
        activeScanRunId: ScanRunId('dddddddddddddddddddddddddddddddd'),
      );
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final coordinator = makeCoordinator(host, sources, jobs);
      await admitTestJob(coordinator);
      final priorLease = host.leases.single;

      final nonadmitted = await coordinator.sourcesApi.startLibraryScan(rootId);
      expect(nonadmitted, isA<StartLibraryScanResultAlreadyScanning>());
      expect(host.leases, [same(priorLease)]);

      final duplicate = await coordinator.admit<String>(
        () async => 'already owned',
        jobRunIdOf: (_) => activeJobId,
      );
      expect(duplicate, 'already owned');
      expect(host.leases, [same(priorLease)]);
      expect(host.releasedLeases, hasLength(2));
      expect(host.projections.last.activeJobCount, 1);
      await coordinator.dispose();
    },
  );

  test('failed host-stop report is not replayed', () async {
    final host = FakeForegroundHost();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    var reportCalls = 0;
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
      onHostStop: ({required jobRunIds, required reason}) async {
        reportCalls++;
        throw StateError('synthetic report failure');
      },
    );
    await admitTestJob(coordinator);

    host.emit(const ForegroundExecutionTimedOut());
    await pumpCoordinator();

    expect(reportCalls, 1);
    expect(host.releasedLeases, hasLength(1));
    expect(host.leases, isEmpty);
    await coordinator.dispose();
    expect(reportCalls, 1);
  });

  test('failed host-stop report reconciles a surviving bound owner', () async {
    final host = FakeForegroundHost();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final sources = sources_fakes.FakeSourcesApi();
    final stopStarted = Completer<void>();
    final finishStop = Completer<void>();
    final followUpReadStarted = Completer<void>();
    final finishFollowUpRead = Completer<void>();
    final reportedBatches = <List<JobRunId>>[];
    var hostStopCalls = 0;
    jobs.listGate = () async {
      if (jobs.activeCalls == 4) {
        followUpReadStarted.complete();
        await finishFollowUpRead.future;
      }
    };
    sources.onStartScan = (_) {
      jobs.activeJobs = [
        jobs_fakes.jobItem(id: activeJobId.value),
        jobs_fakes.jobItem(id: admittedJobId.value),
      ];
      return const StartLibraryScanResult.admitted(
        OperationHandle(jobRunId: admittedJobId, operationType: 'library_scan'),
      );
    };
    final coordinator = makeCoordinator(
      host,
      sources,
      jobs,
      onHostStop: ({required jobRunIds, required reason}) async {
        hostStopCalls++;
        reportedBatches.add(List<JobRunId>.of(jobRunIds));
        expect(reason, ExecutionHostStopReason.hostLost);
        stopStarted.complete();
        await finishStop.future;
        throw StateError('synthetic report failure');
      },
    );
    await admitTestJob(coordinator);
    final invalidatedLease = host.leases.single;

    host.emit(const ForegroundExecutionHostLost());
    await stopStarted.future;
    final admitted = await coordinator.sourcesApi.startLibraryScan(
      const LibraryRootId('cccccccccccccccccccccccccccccccc'),
    );
    expect(admitted, isA<StartLibraryScanResultAdmitted>());
    final survivingLease = host.leases.singleWhere(
      (lease) => lease != invalidatedLease,
    );
    expect(host.projections.last.activeJobCount, 2);

    finishStop.complete();
    await followUpReadStarted.future;
    expect(jobs.activeCalls, 4);
    expect(reportedBatches, [
      <JobRunId>[activeJobId],
    ]);
    expect(host.releasedLeases, [same(invalidatedLease)]);
    expect(host.leases, [same(survivingLease)]);

    // A remains active, but only B still owns a foreground lease.
    finishFollowUpRead.complete();
    await pumpCoordinator();
    expect(jobs.activeCalls, 4);
    expect(hostStopCalls, 1);
    expect(reportedBatches, [
      <JobRunId>[activeJobId],
    ]);
    expect(host.leases, [same(survivingLease)]);
    expect(host.projections.last.activeJobCount, 1);
    await coordinator.dispose();
  });

  test(
    'host-stop refresh does not retry unrelated failed lease cleanup',
    () async {
      final host = FakeForegroundHost();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final sources = sources_fakes.FakeSourcesApi();
      final stopStarted = Completer<void>();
      final finishStop = Completer<void>();
      final admissionReadStarted = Completer<void>();
      final finishAdmissionRead = Completer<void>();
      final followUpReadStarted = Completer<void>();
      final finishFollowUpRead = Completer<void>();
      final firstReleaseFailed = Completer<void>();
      var reportCalls = 0;
      var initialReleaseAttempts = 0;
      ForegroundExecutionLease? invalidatedLease;
      jobs.listGate = () async {
        if (jobs.activeCalls == 3) {
          admissionReadStarted.complete();
          await finishAdmissionRead.future;
        } else if (jobs.activeCalls == 4) {
          followUpReadStarted.complete();
          await finishFollowUpRead.future;
        }
      };
      sources.onStartScan = (_) {
        jobs.activeJobs = [
          jobs_fakes.jobItem(id: activeJobId.value),
          jobs_fakes.jobItem(id: admittedJobId.value),
        ];
        return const StartLibraryScanResult.admitted(
          OperationHandle(
            jobRunId: admittedJobId,
            operationType: 'library_scan',
          ),
        );
      };
      host.onReleaseLease = (lease) async {
        if (lease == invalidatedLease) {
          initialReleaseAttempts++;
          if (initialReleaseAttempts == 1) {
            firstReleaseFailed.complete();
            throw StateError('synthetic first release failure');
          }
        }
      };
      final coordinator = makeCoordinator(
        host,
        sources,
        jobs,
        onHostStop: ({required jobRunIds, required reason}) async {
          reportCalls++;
          stopStarted.complete();
          await finishStop.future;
        },
      );
      await admitTestJob(coordinator);
      invalidatedLease = host.leases.single;

      host.emit(const ForegroundExecutionHostLost());
      await stopStarted.future;
      final admittedScan = coordinator.sourcesApi.startLibraryScan(
        const LibraryRootId('cccccccccccccccccccccccccccccccc'),
      );
      await admissionReadStarted.future;
      final survivingLease = host.leases.singleWhere(
        (lease) => lease != invalidatedLease,
      );

      finishStop.complete();
      await firstReleaseFailed.future;
      await pumpCoordinator();
      expect(initialReleaseAttempts, 1);

      finishAdmissionRead.complete();
      await followUpReadStarted.future;
      expect(await admittedScan, isA<StartLibraryScanResultAdmitted>());
      expect(jobs.activeCalls, 4);
      expect(reportCalls, 1);
      expect(initialReleaseAttempts, 1);
      expect(host.leases, [same(invalidatedLease), same(survivingLease)]);

      finishFollowUpRead.complete();
      await pumpCoordinator();
      expect(initialReleaseAttempts, 1);
      expect(host.leases, [same(invalidatedLease), same(survivingLease)]);

      await coordinator.dispose();
      expect(initialReleaseAttempts, 2);
      expect(host.leases, isEmpty);
    },
  );

  test(
    'disposal during host-stop follow-up suppresses its late projection',
    () async {
      final host = FakeForegroundHost();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final sources = sources_fakes.FakeSourcesApi();
      final stopStarted = Completer<void>();
      final finishStop = Completer<void>();
      final followUpReadStarted = Completer<void>();
      final finishFollowUpRead = Completer<void>();
      final reportedBatches = <List<JobRunId>>[];
      jobs.listGate = () async {
        if (jobs.activeCalls == 4) {
          followUpReadStarted.complete();
          await finishFollowUpRead.future;
        }
      };
      sources.onStartScan = (_) {
        jobs.activeJobs = [
          jobs_fakes.jobItem(id: activeJobId.value),
          jobs_fakes.jobItem(id: admittedJobId.value),
        ];
        return const StartLibraryScanResult.admitted(
          OperationHandle(
            jobRunId: admittedJobId,
            operationType: 'library_scan',
          ),
        );
      };
      final coordinator = makeCoordinator(
        host,
        sources,
        jobs,
        onHostStop: ({required jobRunIds, required reason}) async {
          reportedBatches.add(List<JobRunId>.of(jobRunIds));
          stopStarted.complete();
          await finishStop.future;
        },
      );
      await admitTestJob(coordinator);

      host.emit(const ForegroundExecutionHostLost());
      await stopStarted.future;
      final admitted = await coordinator.sourcesApi.startLibraryScan(
        const LibraryRootId('cccccccccccccccccccccccccccccccc'),
      );
      expect(admitted, isA<StartLibraryScanResultAdmitted>());
      final survivingLease = host.leases.last;
      finishStop.complete();
      await followUpReadStarted.future;

      await coordinator.dispose();
      expect(host.leases, isEmpty);
      expect(host.releasedLeases, contains(same(survivingLease)));
      const replacementProjection = ForegroundExecutionProjection(
        activeJobCount: 7,
      );
      await host.updateProjection(replacementProjection);
      final projectionCountAfterReplacement = host.projections.length;

      finishFollowUpRead.complete();
      await pumpCoordinator();
      expect(host.projections, hasLength(projectionCountAfterReplacement));
      expect(host.projections.last, same(replacementProjection));
      expect(reportedBatches, [
        <JobRunId>[activeJobId],
      ]);
      expect(host.leases, isEmpty);
    },
  );

  test('exhausted host-stop follow-up reads retain surviving leases', () async {
    final host = FakeForegroundHost();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final sources = sources_fakes.FakeSourcesApi();
    final stopStarted = Completer<void>();
    final finishStop = Completer<void>();
    final exhaustedReads = Completer<void>();
    final reportedBatches = <List<JobRunId>>[];
    jobs.listGate = () async {
      if (jobs.activeCalls >= 4) {
        if (jobs.activeCalls == 5) exhaustedReads.complete();
        throw StateError('synthetic Jobs read failure');
      }
    };
    sources.onStartScan = (_) {
      jobs.activeJobs = [
        jobs_fakes.jobItem(id: activeJobId.value),
        jobs_fakes.jobItem(id: admittedJobId.value),
      ];
      return const StartLibraryScanResult.admitted(
        OperationHandle(jobRunId: admittedJobId, operationType: 'library_scan'),
      );
    };
    final coordinator = makeCoordinator(
      host,
      sources,
      jobs,
      onHostStop: ({required jobRunIds, required reason}) async {
        reportedBatches.add(List<JobRunId>.of(jobRunIds));
        stopStarted.complete();
        await finishStop.future;
        throw StateError('synthetic report failure');
      },
    );
    await admitTestJob(coordinator);
    final invalidatedLease = host.leases.single;

    host.emit(const ForegroundExecutionHostLost());
    await stopStarted.future;
    final admitted = await coordinator.sourcesApi.startLibraryScan(
      const LibraryRootId('cccccccccccccccccccccccccccccccc'),
    );
    expect(admitted, isA<StartLibraryScanResultAdmitted>());
    final survivingLease = host.leases.singleWhere(
      (lease) => lease != invalidatedLease,
    );
    finishStop.complete();
    await exhaustedReads.future;
    await pumpCoordinator();

    expect(jobs.activeCalls, 5);
    expect(reportedBatches, [
      <JobRunId>[activeJobId],
    ]);
    expect(host.releasedLeases, [same(invalidatedLease)]);
    expect(host.leases, [same(survivingLease)]);
    await coordinator.dispose();
  });

  test(
    'disposal stops host-stop batches and suppresses late projection',
    () async {
      final host = FakeForegroundHost();
      final jobs = jobs_fakes.FakeJobsApi();
      final reportedBatches = <List<JobRunId>>[];
      final stopStarted = Completer<void>();
      final finishStop = Completer<void>();
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        onHostStop: ({required jobRunIds, required reason}) async {
          reportedBatches.add(List<JobRunId>.of(jobRunIds));
          if (reportedBatches.length == 1) {
            stopStarted.complete();
            await finishStop.future;
          }
        },
      );
      final jobRunIds = List<JobRunId>.generate(
        FrbExecutionHostControl.maxJobRunIds + 1,
        (index) => JobRunId((index + 1).toRadixString(16).padLeft(32, '0')),
      );
      for (final jobRunId in jobRunIds) {
        jobs.activeJobs = [
          ...jobs.activeJobs,
          jobs_fakes.jobItem(id: jobRunId.value),
        ];
        await coordinator.admit<void>(() async {}, jobRunIdOf: (_) => jobRunId);
      }

      host.emit(const ForegroundExecutionHostLost());
      await stopStarted.future;
      expect(reportedBatches, hasLength(1));
      expect(
        reportedBatches.single,
        hasLength(FrbExecutionHostControl.maxJobRunIds),
      );

      await coordinator.dispose();
      expect(host.leases, isEmpty);
      expect(host.releaseCalls, jobRunIds.length);

      const replacementProjection = ForegroundExecutionProjection(
        activeJobCount: 7,
      );
      await host.updateProjection(replacementProjection);
      final projectionCountAfterReplacement = host.projections.length;
      finishStop.complete();
      await pumpCoordinator();

      expect(reportedBatches, hasLength(1));
      expect(host.projections, hasLength(projectionCountAfterReplacement));
      expect(host.projections.last, same(replacementProjection));
      expect(host.releaseCalls, jobRunIds.length);
    },
  );

  test(
    'timeout reports host stop and never calls durable cancellation',
    () async {
      final host = FakeForegroundHost();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final stopReasons = <ExecutionHostStopReason>[];
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        onHostStop: ({required jobRunIds, required reason}) async {
          expect(jobRunIds, [activeJobId]);
          stopReasons.add(reason);
        },
      );

      await admitTestJob(coordinator);

      host.emit(const ForegroundExecutionTimedOut());
      await pumpCoordinator();

      expect(stopReasons, [ExecutionHostStopReason.timeout]);
      expect(jobs.cancelCalls, 0);
      await coordinator.dispose();
    },
  );

  test('native cancel uses raw Jobs cancellation exactly once', () async {
    final host = FakeForegroundHost();
    final events = FakeEventsApi();
    final jobs = jobs_fakes.FakeJobsApi();
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
      events: events,
    );

    host.emit(const ForegroundExecutionCancelRequested(activeJobId));
    host.emit(const ForegroundExecutionCancelRequested(activeJobId));
    await pumpCoordinator();

    expect(jobs.cancelCalls, 1);
    await coordinator.dispose();
  });

  test(
    'native cancellation rereads after a queued snapshot and overlapping demand',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final sources = sources_fakes.FakeSourcesApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [
          jobs_fakes.jobItem(
            id: admittedJobId.value,
            state: JobLifecycleState.queued,
          ),
        ],
      );
      final reported = <JobRunId>[];
      sources.onAddAndScan = (_) =>
          AddLocalLibraryRootAndScanResult.addedAndScanAdmitted(
            root: sources_fakes.fakeRoot(
              id: 'cccccccccccccccccccccccccccccccc',
            ),
            handle: const OperationHandle(
              jobRunId: admittedJobId,
              operationType: 'library_scan',
            ),
          );
      final coordinator = makeCoordinator(
        host,
        sources,
        jobs,
        events: events,
        onHostStop: ({required jobRunIds, required reason}) async {
          reported.addAll(jobRunIds);
        },
      );
      await coordinator.sourcesApi.addLocalLibraryRootAndScan(
        LocalFilesystemRootSelection.path('/library/Games'),
      );
      expect(host.leases, hasLength(1));
      jobs.activeJobResponses.addAll([jobs.activeJobs, []]);
      final started = Completer<void>();
      final release = Completer<void>();
      var gateFirst = true;
      jobs.listGate = () async {
        if (!gateFirst) return;
        gateFirst = false;
        started.complete();
        await release.future;
      };
      host.emit(const ForegroundExecutionCancelRequested(admittedJobId));
      await started.future;
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.one,
          occurredAtMs: BigInt.one,
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: admittedJobId,
          ),
        ),
      );
      jobs.activeJobs = [];
      release.complete();
      await pumpCoordinator();
      expect(jobs.cancelCalls, 1);
      expect(jobs.activeCalls, 3);
      expect(host.leases, isEmpty);
      expect(reported, isEmpty);
      await coordinator.dispose();
    },
  );

  test(
    'reconciliation keeps demand received during its follow-up read',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final reported = <JobRunId>[];
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        events: events,
        onHostStop: ({required jobRunIds, required reason}) async {
          reported.addAll(jobRunIds);
        },
      );
      await admitTestJob(coordinator);
      final queuedSnapshot = [jobs_fakes.jobItem(id: activeJobId.value)];
      jobs.activeJobResponses.addAll([queuedSnapshot, queuedSnapshot]);
      final firstReadStarted = Completer<void>();
      final finishFirstRead = Completer<void>();
      final followUpReadStarted = Completer<void>();
      final finishFollowUpRead = Completer<void>();
      final handoffReadStarted = Completer<void>();
      var readNumber = 0;
      jobs.listGate = () async {
        readNumber++;
        switch (readNumber) {
          case 1:
            firstReadStarted.complete();
            await finishFirstRead.future;
            break;
          case 2:
            followUpReadStarted.complete();
            await finishFollowUpRead.future;
            break;
          case 3:
            handoffReadStarted.complete();
            break;
        }
      };
      var eventSequence = BigInt.zero;
      void emitStateChange() {
        eventSequence += BigInt.one;
        events.emit(
          RuntimeEvent(
            runtimeInstanceId: RuntimeInstanceId(
              '11111111111111111111111111111111',
            ),
            sequence: eventSequence,
            occurredAtMs: eventSequence,
            payload: const RuntimeEventPayload.jobStateChanged(
              jobRunId: activeJobId,
            ),
          ),
        );
      }

      emitStateChange();
      await firstReadStarted.future;
      emitStateChange();
      await pumpCoordinator();
      finishFirstRead.complete();
      await followUpReadStarted.future;
      jobs.activeJobs = [];
      emitStateChange();
      await pumpCoordinator();
      finishFollowUpRead.complete();
      await handoffReadStarted.future;
      await pumpCoordinator();

      expect(jobs.activeCalls, 4);
      expect(host.leases, isEmpty);
      await coordinator.dispose();
    },
  );

  test(
    'retires a terminal lease captured before an unrelated admission',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        events: events,
      );
      await admitTestJob(coordinator);
      final firstLease = host.leases.single;

      final admissionStarted = Completer<void>();
      final finishAdmission = Completer<void>();
      var admissionOperationCompleted = false;
      final admission = coordinator.admit<void>(() async {
        admissionStarted.complete();
        await finishAdmission.future;
        admissionOperationCompleted = true;
      }, jobRunIdOf: (_) => secondActiveJobId);
      await admissionStarted.future;
      final provisionalLease = host.leases.singleWhere(
        (lease) => !identical(lease, firstLease),
      );

      jobs.activeJobResponses.add(<JobListItem>[]);
      final readStarted = Completer<void>();
      final finishRead = Completer<void>();
      jobs.listGate = () async {
        if (jobs.activeCalls == 2) {
          readStarted.complete();
          await finishRead.future;
        }
      };
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.one,
          occurredAtMs: BigInt.one,
          payload: RuntimeEventPayload.jobStateChanged(jobRunId: activeJobId),
        ),
      );

      try {
        await readStarted.future;
        expect(jobs.activeCalls, 2);
        expect(jobs.activeJobResponses, isEmpty);

        finishRead.complete();
        await pumpCoordinator();

        expect(admissionOperationCompleted, isFalse);
        expect(host.releasedLeases, [same(firstLease)]);
        expect(host.leases, [same(provisionalLease)]);
        expect(host.projections.last.activeJobCount, 0);

        jobs.activeJobs = [jobs_fakes.jobItem(id: secondActiveJobId.value)];
        finishAdmission.complete();
        await admission;
        expect(host.leases, [same(provisionalLease)]);
        expect(host.projections.last.activeJobCount, 1);
      } finally {
        if (!finishRead.isCompleted) finishRead.complete();
        if (!finishAdmission.isCompleted) finishAdmission.complete();
        await admission;
        await coordinator.dispose();
      }
    },
  );

  test(
    'does not retire a lease bound after the active snapshot was captured',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        events: events,
      );
      await admitTestJob(coordinator);
      final firstLease = host.leases.single;

      jobs.activeJobResponses.add(<JobListItem>[]);
      final staleReadStarted = Completer<void>();
      final finishStaleRead = Completer<void>();
      final followUpReadStarted = Completer<void>();
      final finishFollowUpRead = Completer<void>();
      jobs.listGate = () async {
        if (jobs.activeCalls == 2) {
          staleReadStarted.complete();
          await finishStaleRead.future;
        } else if (jobs.activeCalls == 3) {
          followUpReadStarted.complete();
          await finishFollowUpRead.future;
        }
      };
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.one,
          occurredAtMs: BigInt.one,
          payload: RuntimeEventPayload.jobStateChanged(jobRunId: activeJobId),
        ),
      );

      var admissionCompleted = false;
      final bindingReceiptExtracted = Completer<void>();
      late final ForegroundExecutionLease secondLease;
      Future<void>? admission;
      try {
        await staleReadStarted.future;
        jobs.activeJobs = [jobs_fakes.jobItem(id: secondActiveJobId.value)];
        admission = coordinator
            .admit<void>(
              () async {},
              jobRunIdOf: (_) {
                bindingReceiptExtracted.complete();
                return secondActiveJobId;
              },
            )
            .then((_) {
              admissionCompleted = true;
            });
        await bindingReceiptExtracted.future;
        expect(admissionCompleted, isFalse);
        expect(host.leases, hasLength(2));
        secondLease = host.leases.last;
        final projectionCountBeforeStaleResult = host.projections.length;

        finishStaleRead.complete();
        await followUpReadStarted.future;

        expect(jobs.activeCalls, 3);
        expect(host.releasedLeases, [same(firstLease)]);
        expect(host.leases, [same(secondLease)]);
        expect(host.projections, hasLength(projectionCountBeforeStaleResult));

        finishFollowUpRead.complete();
        await pumpCoordinator();
        await admission;
        expect(host.leases, [same(secondLease)]);
        expect(host.projections.last.activeJobCount, 1);
      } finally {
        if (!finishStaleRead.isCompleted) finishStaleRead.complete();
        if (!finishFollowUpRead.isCompleted) finishFollowUpRead.complete();
        final pendingAdmission = admission;
        if (pendingAdmission != null) await pendingAdmission;
        await coordinator.dispose();
      }
    },
  );

  test(
    'coalesced reconciliation keeps unleased rows out of lease ownership',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [
          jobs_fakes.jobItem(id: activeJobId.value),
          jobs_fakes.jobItem(id: secondActiveJobId.value),
        ],
      );
      final reported = <JobRunId>[];
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        events: events,
        onHostStop: ({required jobRunIds, required reason}) async {
          reported.addAll(jobRunIds);
        },
      );
      final firstReadStarted = Completer<void>();
      final finishFirstRead = Completer<void>();
      final followUpReadStarted = Completer<void>();
      final finishFollowUpRead = Completer<void>();
      final nextReadStarted = Completer<void>();
      var thirdReadActiveJobIds = <JobRunId>[];
      var readNumber = 0;
      jobs.listGate = () async {
        readNumber++;
        if (readNumber == 1) {
          firstReadStarted.complete();
          await finishFirstRead.future;
        } else if (readNumber == 2) {
          followUpReadStarted.complete();
          await finishFollowUpRead.future;
        } else if (readNumber == 3) {
          thirdReadActiveJobIds = jobs.activeJobs
              .map((item) => item.jobRunId)
              .toList();
          nextReadStarted.complete();
        }
      };

      final firstAdmission = coordinator.admit<String>(
        () async => 'first accepted',
        jobRunIdOf: (_) => secondActiveJobId,
      );
      await firstReadStarted.future;
      final secondLease = host.leases.single;
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.one,
          occurredAtMs: BigInt.one,
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: activeJobId,
          ),
        ),
      );
      await pumpCoordinator();
      finishFirstRead.complete();
      await followUpReadStarted.future;

      expect(await firstAdmission, 'first accepted');
      final thirdAdmission = coordinator.admit<String>(() async {
        jobs.activeJobs = [
          jobs_fakes.jobItem(id: activeJobId.value),
          jobs_fakes.jobItem(id: secondActiveJobId.value),
          jobs_fakes.jobItem(id: admittedJobId.value),
        ];
        return 'third accepted';
      }, jobRunIdOf: (_) => admittedJobId);
      expect(await thirdAdmission, 'third accepted');
      final thirdLease = host.leases.last;
      expect(jobs.activeCalls, 2);
      expect(host.leases, [same(secondLease), same(thirdLease)]);
      finishFollowUpRead.complete();
      await nextReadStarted.future;
      await pumpCoordinator();
      expect(jobs.activeCalls, 3);
      expect(thirdReadActiveJobIds, [
        activeJobId,
        secondActiveJobId,
        admittedJobId,
      ]);
      expect(host.leases, [same(secondLease), same(thirdLease)]);
      expect(host.releasedLeases, isEmpty);
      expect(reported, isEmpty);
      await coordinator.dispose();
    },
  );

  test(
    'Flutter cancellation performs a bounded authoritative follow-up',
    () async {
      final host = FakeForegroundHost();
      final sources = sources_fakes.FakeSourcesApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [
          jobs_fakes.jobItem(
            id: admittedJobId.value,
            state: JobLifecycleState.queued,
          ),
        ],
      );
      final reported = <JobRunId>[];
      sources.onAddAndScan = (_) =>
          AddLocalLibraryRootAndScanResult.addedAndScanAdmitted(
            root: sources_fakes.fakeRoot(
              id: 'cccccccccccccccccccccccccccccccc',
            ),
            handle: const OperationHandle(
              jobRunId: admittedJobId,
              operationType: 'library_scan',
            ),
          );
      final coordinator = makeCoordinator(
        host,
        sources,
        jobs,
        onHostStop: ({required jobRunIds, required reason}) async {
          reported.addAll(jobRunIds);
        },
      );
      await coordinator.sourcesApi.addLocalLibraryRootAndScan(
        LocalFilesystemRootSelection.path('/library/Games'),
      );
      expect(host.leases, hasLength(1));
      final ownedLease = host.leases.single;
      jobs.activeJobResponses.addAll([jobs.activeJobs, []]);
      final firstReadStarted = Completer<void>();
      final retryReadStarted = Completer<void>();
      final finishRetryRead = Completer<void>();
      final ownedLeaseReleased = Completer<void>();
      host.onLeaseReleased = (lease) {
        if (identical(lease, ownedLease) && !ownedLeaseReleased.isCompleted) {
          ownedLeaseReleased.complete();
        }
      };
      var cancellationReadCount = 0;
      jobs.listGate = () async {
        cancellationReadCount++;
        if (cancellationReadCount == 1) {
          firstReadStarted.complete();
        } else if (cancellationReadCount == 2) {
          retryReadStarted.complete();
          await finishRetryRead.future;
        }
      };
      final readsBeforeCancellation = jobs.activeCalls;
      final cancellation = coordinator.jobsApi.cancelJob(admittedJobId);
      await firstReadStarted.future;
      await pumpCoordinator();
      expect(jobs.activeCalls, readsBeforeCancellation + 2);
      await retryReadStarted.future;
      expect(finishRetryRead.isCompleted, isFalse);
      final result = await cancellation;
      expect(result, CancelJobResult.cancellationRequested);
      expect(jobs.cancelCalls, 1);
      expect(jobs.activeJobResponses, isEmpty);
      expect(host.leases, [same(ownedLease)]);
      expect(host.releaseCalls, 0);

      finishRetryRead.complete();
      await ownedLeaseReleased.future;
      expect(cancellationReadCount, 2);
      expect(jobs.cancelCalls, 1);
      expect(host.releaseCalls, 1);
      expect(host.releasedLeases, [same(ownedLease)]);
      expect(host.leases, isEmpty);
      expect(reported, isEmpty);
      await coordinator.dispose();
      expect(host.releaseCalls, 1);
    },
  );

  test('unleased active jobs do not infer execution host loss', () async {
    final host = FakeForegroundHost();
    final events = FakeEventsApi();
    final sources = sources_fakes.FakeSourcesApi();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    sources.onStartScanAll = (_) => const StartLibraryScanAllResult.admitted(
      handle: OperationHandle(
        jobRunId: secondActiveJobId,
        operationType: 'library_scan',
      ),
      admittedRoots: [LibraryRootId('cccccccccccccccccccccccccccccccc')],
      exclusions: [],
    );
    final reported = <JobRunId>[];
    const replacementUnleasedJobId = JobRunId(
      'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
    );
    final coordinator = makeCoordinator(
      host,
      sources,
      jobs,
      events: events,
      onHostStop: ({required jobRunIds, required reason}) async {
        reported.addAll(jobRunIds);
        expect(reason, ExecutionHostStopReason.hostLost);
      },
    );

    await admitTestJob(coordinator);
    final boundLease = host.leases.single;
    await coordinator.sourcesApi.startLibraryScanAll(
      const ScanAllRequestIdentity('raw-scan-all'),
    );
    jobs.activeJobs = [
      jobs_fakes.jobItem(id: activeJobId.value),
      jobs_fakes.jobItem(id: secondActiveJobId.value),
      jobs_fakes.jobItem(id: admittedJobId.value),
    ];
    events.emit(
      RuntimeEvent(
        runtimeInstanceId: RuntimeInstanceId(
          '11111111111111111111111111111111',
        ),
        sequence: BigInt.one,
        occurredAtMs: BigInt.one,
        payload: const RuntimeEventPayload.jobStateChanged(
          jobRunId: secondActiveJobId,
        ),
      ),
    );
    await pumpCoordinator();
    expect(host.leases, [same(boundLease)]);
    expect(host.projections.last.activeJobCount, 1);

    jobs.activeJobs = [
      jobs_fakes.jobItem(id: secondActiveJobId.value),
      jobs_fakes.jobItem(id: admittedJobId.value),
      jobs_fakes.jobItem(id: replacementUnleasedJobId.value),
    ];
    events.emit(
      RuntimeEvent(
        runtimeInstanceId: RuntimeInstanceId(
          '11111111111111111111111111111111',
        ),
        sequence: BigInt.from(2),
        occurredAtMs: BigInt.from(2),
        payload: const RuntimeEventPayload.jobStateChanged(
          jobRunId: activeJobId,
        ),
      ),
    );
    await pumpCoordinator();

    expect(host.acquireCalls, 1);
    expect(sources.startScanAllCalls, 1);
    expect(reported, isEmpty);
    expect(host.releaseCalls, 1);
    expect(host.releasedLeases, [same(boundLease)]);
    expect(host.leases, isEmpty);
    expect(host.projections.last.activeJobCount, 0);
    await coordinator.dispose();
  });

  test(
    'host-loss reconciliation preserves a lease admitted during reporting',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final sources = sources_fakes.FakeSourcesApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final stopStarted = Completer<void>();
      final finishStop = Completer<void>();
      final followUpReadStarted = Completer<void>();
      final finishFollowUpRead = Completer<void>();
      final scanStarted = Completer<void>();
      final admittedLeaseReleased = Completer<void>();
      ForegroundExecutionLease? initialLease;
      final reported = <JobRunId>[];
      var hostStopCalls = 0;
      jobs.listGate = () async {
        if (jobs.activeCalls == 4) {
          followUpReadStarted.complete();
          await finishFollowUpRead.future;
        }
      };
      host.onLeaseReleased = (lease) {
        if (lease == initialLease && !admittedLeaseReleased.isCompleted) {
          admittedLeaseReleased.complete();
        }
      };
      sources.onStartScan = (_) {
        scanStarted.complete();
        jobs.activeJobs = [
          jobs_fakes.jobItem(id: activeJobId.value),
          jobs_fakes.jobItem(id: admittedJobId.value),
        ];
        return const StartLibraryScanResult.admitted(
          OperationHandle(
            jobRunId: admittedJobId,
            operationType: 'library_scan',
          ),
        );
      };
      final coordinator = makeCoordinator(
        host,
        sources,
        jobs,
        events: events,
        onHostStop: ({required jobRunIds, required reason}) async {
          hostStopCalls++;
          reported.addAll(jobRunIds);
          expect(reason, ExecutionHostStopReason.hostLost);
          if (hostStopCalls == 1) {
            stopStarted.complete();
            await finishStop.future;
          }
        },
      );
      await admitTestJob(coordinator);
      expect(host.leases, hasLength(1));
      initialLease = host.leases.single;

      jobs.activeJobs = [jobs_fakes.jobItem(id: activeJobId.value)];
      host.emit(const ForegroundExecutionHostLost());
      await stopStarted.future;

      final admittedScan = coordinator.sourcesApi.startLibraryScan(
        const LibraryRootId('cccccccccccccccccccccccccccccccc'),
      );
      await scanStarted.future;
      expect(host.leases, hasLength(2));
      expect(await admittedScan, isA<StartLibraryScanResultAdmitted>());
      final admittedLease = host.leases.singleWhere(
        (lease) => lease != initialLease,
      );
      finishStop.complete();
      await admittedLeaseReleased.future;
      expect(host.leases, [same(admittedLease)]);

      // Jobs signals an authoritative read after the host loss cleanup.
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.one,
          occurredAtMs: BigInt.one,
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: activeJobId,
          ),
        ),
      );
      await followUpReadStarted.future;
      expect(jobs.activeJobs.map((item) => item.jobRunId).toList(), [
        activeJobId,
        admittedJobId,
      ]);
      expect(host.leases, [same(admittedLease)]);
      finishFollowUpRead.complete();
      await pumpCoordinator();

      expect(hostStopCalls, 1);
      expect(reported, [activeJobId]);
      expect(host.releaseCalls, 1);
      expect(host.leases, [same(admittedLease)]);
      expect(host.projections.last.activeJobCount, 1);

      jobs.activeJobs = [jobs_fakes.jobItem(id: activeJobId.value)];
      final admittedLeaseReleasedAfterTerminal = Completer<void>();
      host.onLeaseReleased = (lease) {
        if (lease == admittedLease &&
            !admittedLeaseReleasedAfterTerminal.isCompleted) {
          admittedLeaseReleasedAfterTerminal.complete();
        }
      };
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.from(2),
          occurredAtMs: BigInt.from(2),
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: admittedJobId,
          ),
        ),
      );
      await admittedLeaseReleasedAfterTerminal.future;
      expect(host.releaseCalls, 2);
      expect(host.leases, isEmpty);
      await coordinator.dispose();
      expect(host.releaseCalls, 2);
      expect(host.leases, isEmpty);
    },
  );

  test(
    'host loss clears every captured owner before waiting for release',
    () async {
      final host = FakeForegroundHost();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final reported = <JobRunId>[];
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        onHostStop: ({required jobRunIds, required reason}) async {
          reported.addAll(jobRunIds);
        },
      );
      await admitTestJob(coordinator);
      final firstLease = host.leases.single;
      jobs.activeJobs = [
        jobs_fakes.jobItem(id: activeJobId.value),
        jobs_fakes.jobItem(id: secondActiveJobId.value),
      ];
      await admitTestJob(coordinator, jobRunId: secondActiveJobId);
      final secondLease = host.leases.last;
      final firstReleaseStarted = Completer<void>();
      final finishFirstRelease = Completer<void>();
      final secondReleaseStarted = Completer<void>();
      final failSecondRelease = Completer<void>();
      final secondReleaseFailed = Completer<void>();
      var secondReleaseCalls = 0;
      host.onReleaseLease = (lease) async {
        if (lease == firstLease) {
          firstReleaseStarted.complete();
          await finishFirstRelease.future;
        } else if (lease == secondLease) {
          secondReleaseCalls++;
          if (secondReleaseCalls == 1) {
            secondReleaseStarted.complete();
            try {
              await failSecondRelease.future;
              throw StateError('synthetic second lease release failure');
            } finally {
              secondReleaseFailed.complete();
            }
          }
        }
      };

      host.emit(const ForegroundExecutionHostLost());
      await firstReleaseStarted.future;
      await secondReleaseStarted.future;
      expect(reported, [activeJobId, secondActiveJobId]);
      expect(host.leases, [same(firstLease), same(secondLease)]);

      final thirdAdmission = coordinator.admit<String>(() async {
        jobs.activeJobs = [
          jobs_fakes.jobItem(id: activeJobId.value),
          jobs_fakes.jobItem(id: secondActiveJobId.value),
          jobs_fakes.jobItem(id: admittedJobId.value),
        ];
        return 'third accepted';
      }, jobRunIdOf: (_) => admittedJobId);
      expect(await thirdAdmission, 'third accepted');
      final thirdLease = host.leases.last;
      expect(thirdLease, isNot(same(firstLease)));
      expect(thirdLease, isNot(same(secondLease)));
      expect(host.leases, [
        same(firstLease),
        same(secondLease),
        same(thirdLease),
      ]);
      expect(jobs.activeCalls, 4);
      expect(host.projections.last.activeJobCount, 1);
      expect(reported, [activeJobId, secondActiveJobId]);

      failSecondRelease.complete();
      await secondReleaseFailed.future;
      final disposal = coordinator.dispose();
      await pumpCoordinator();
      expect(host.releaseCalls, 2);
      finishFirstRelease.complete();
      await disposal;
      expect(host.leases, isEmpty);
      expect(host.releaseCalls, 4);
      expect(
        host.releasedLeases,
        containsAll([firstLease, secondLease, thirdLease]),
      );
    },
  );

  test(
    'cancellation read failure retains the lease until authoritative retry',
    () async {
      final host = FakeForegroundHost();
      final sources = sources_fakes.FakeSourcesApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: admittedJobId.value)],
      );
      sources.onAddAndScan = (_) =>
          AddLocalLibraryRootAndScanResult.addedAndScanAdmitted(
            root: sources_fakes.fakeRoot(
              id: 'cccccccccccccccccccccccccccccccc',
            ),
            handle: const OperationHandle(
              jobRunId: admittedJobId,
              operationType: 'library_scan',
            ),
          );
      final coordinator = makeCoordinator(host, sources, jobs);
      await coordinator.sourcesApi.addLocalLibraryRootAndScan(
        LocalFilesystemRootSelection.path('/library/Games'),
      );
      expect(host.leases, hasLength(1));
      final ownedLease = host.leases.single;
      final readsBeforeCancellation = jobs.activeCalls;
      jobs.activeJobResponses.addAll([
        [jobs_fakes.jobItem(id: admittedJobId.value)],
        [],
      ]);
      jobs.listFailure = StateError('synthetic read failure');
      final retryReadStarted = Completer<void>();
      final finishRetryRead = Completer<void>();
      final ownedLeaseReleased = Completer<void>();
      var cancellationReadCount = 0;
      jobs.listGate = () async {
        cancellationReadCount++;
        if (cancellationReadCount == 2) {
          retryReadStarted.complete();
          await finishRetryRead.future;
        }
      };
      host.onLeaseReleased = (lease) {
        if (identical(lease, ownedLease) && !ownedLeaseReleased.isCompleted) {
          ownedLeaseReleased.complete();
        }
      };

      final cancellation = coordinator.jobsApi.cancelJob(admittedJobId);
      await pumpCoordinator();
      expect(jobs.activeCalls, readsBeforeCancellation + 2);
      await retryReadStarted.future;
      expect(finishRetryRead.isCompleted, isFalse);
      expect(cancellationReadCount, 2);
      expect(host.leases, [same(ownedLease)]);
      expect(host.releaseCalls, 0);

      await cancellation;
      finishRetryRead.complete();
      await ownedLeaseReleased.future;

      expect(jobs.cancelCalls, 1);
      expect(jobs.activeJobResponses, isEmpty);
      expect(host.releaseCalls, 1);
      expect(host.releasedLeases, [same(ownedLease)]);
      expect(host.leases, isEmpty);
      await coordinator.dispose();
      expect(host.releaseCalls, 1);
      expect(host.leases, isEmpty);
    },
  );

  test(
    'failed provisional cleanup does not block admission or lose ownership',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        events: events,
      );
      await admitTestJob(coordinator);
      final firstLease = host.leases.single;
      final firstReleaseStarted = Completer<void>();
      final finishFirstRelease = Completer<void>();
      final firstReleaseFailed = Completer<void>();
      var provisionalReleaseCalls = 0;
      host.onReleaseLease = (lease) async {
        if (lease == firstLease) return;
        provisionalReleaseCalls++;
        if (provisionalReleaseCalls == 1) {
          firstReleaseStarted.complete();
          try {
            await finishFirstRelease.future;
            throw StateError('synthetic provisional release failure');
          } finally {
            firstReleaseFailed.complete();
          }
        }
      };

      final nonAdmission = coordinator.admit<String>(
        () async => 'not admitted',
        jobRunIdOf: (_) => null,
      );
      await firstReleaseStarted.future;
      expect(await nonAdmission, 'not admitted');

      final nextAdmission = coordinator.admit<String>(() async {
        jobs.activeJobs = [
          jobs_fakes.jobItem(id: activeJobId.value),
          jobs_fakes.jobItem(id: secondActiveJobId.value),
        ];
        return 'next accepted';
      }, jobRunIdOf: (_) => secondActiveJobId);
      expect(await nextAdmission, 'next accepted');
      final admittedLease = host.leases.last;
      expect(admittedLease, isNot(same(firstLease)));

      finishFirstRelease.complete();
      await firstReleaseFailed.future;
      await pumpCoordinator();
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.one,
          occurredAtMs: BigInt.one,
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: secondActiveJobId,
          ),
        ),
      );
      await pumpCoordinator();

      expect(provisionalReleaseCalls, 2);
      expect(host.leases, [same(firstLease), same(admittedLease)]);
      expect(host.releasedLeases, hasLength(1));
      expect(host.releasedLeases.single, isNot(same(firstLease)));
      expect(host.projections.last.activeJobCount, 2);
      await coordinator.dispose();
    },
  );

  test('failed stale release still projects surviving bound jobs', () async {
    final host = FakeForegroundHost();
    final events = FakeEventsApi();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
      events: events,
    );
    await admitTestJob(coordinator);
    final removedLease = host.leases.single;
    jobs.activeJobs = [
      jobs_fakes.jobItem(id: activeJobId.value),
      jobs_fakes.jobItem(id: secondActiveJobId.value),
    ];
    await admitTestJob(coordinator, jobRunId: secondActiveJobId);
    final survivingLease = host.leases.last;
    var failedFirstRelease = false;
    host.onReleaseLease = (lease) async {
      if (lease == removedLease && !failedFirstRelease) {
        failedFirstRelease = true;
        throw StateError('synthetic stale lease release failure');
      }
    };
    jobs.activeJobs = [jobs_fakes.jobItem(id: secondActiveJobId.value)];

    void emitStateChange(BigInt sequence, JobRunId jobRunId) {
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: sequence,
          occurredAtMs: sequence,
          payload: RuntimeEventPayload.jobStateChanged(jobRunId: jobRunId),
        ),
      );
    }

    emitStateChange(BigInt.one, activeJobId);
    await pumpCoordinator();
    expect(host.leases, [same(removedLease), same(survivingLease)]);
    expect(host.projections.last.activeJobCount, 1);

    emitStateChange(BigInt.from(2), secondActiveJobId);
    await pumpCoordinator();
    expect(host.releaseCalls, 2);
    expect(host.leases, [same(survivingLease)]);
    expect(host.projections.last.activeJobCount, 1);
    await coordinator.dispose();
  });

  test(
    'disposal during accepted cancellation prevents follow-up reads',
    () async {
      final host = FakeForegroundHost();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final reported = <JobRunId>[];
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        onHostStop: ({required jobRunIds, required reason}) async {
          reported.addAll(jobRunIds);
        },
      );
      await admitTestJob(coordinator);
      final readsBeforeCancellation = jobs.activeCalls;
      jobs.activeJobResponses.add([jobs_fakes.jobItem(id: activeJobId.value)]);
      final readStarted = Completer<void>();
      final finishRead = Completer<void>();
      jobs.listGate = () async {
        readStarted.complete();
        await finishRead.future;
      };

      final cancellation = coordinator.jobsApi.cancelJob(activeJobId);
      await readStarted.future;
      final disposal = coordinator.dispose();
      jobs.activeJobs = [];
      finishRead.complete();
      final result = await cancellation;
      await disposal;

      expect(result, CancelJobResult.cancellationRequested);
      expect(jobs.cancelCalls, 1);
      expect(jobs.activeCalls, readsBeforeCancellation + 1);
      expect(host.leases, isEmpty);
      expect(reported, isEmpty);
    },
  );

  test(
    'pending lease acquisition retries release once after disposal',
    () async {
      final host = FakeForegroundHost();
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs_fakes.FakeJobsApi(),
      );
      final acquireStarted = Completer<void>();
      final finishAcquire = Completer<void>();
      host.onAcquireLease = () async {
        acquireStarted.complete();
        await finishAcquire.future;
      };
      final releaseAttempts = <ForegroundExecutionLease>[];
      host.onReleaseLease = (lease) async {
        releaseAttempts.add(lease);
        if (releaseAttempts.length == 1) {
          throw StateError('synthetic first late-release failure');
        }
      };
      var operationCalls = 0;

      final admission = coordinator.admit(() async {
        operationCalls++;
      }, jobRunIdOf: (_) => admittedJobId);
      await acquireStarted.future;
      await coordinator.dispose();
      finishAcquire.complete();
      await expectLater(admission, throwsA(isA<StateError>()));

      expect(host.acquireCalls, 1);
      expect(host.releaseCalls, 2);
      expect(releaseAttempts, hasLength(2));
      expect(releaseAttempts[1], same(releaseAttempts[0]));
      expect(host.releasedLeases, [same(releaseAttempts.first)]);
      expect(host.leases, isEmpty);
      expect(operationCalls, 0);
    },
  );

  test(
    'pending lease acquisition surfaces two failed releases after disposal',
    () async {
      final host = FakeForegroundHost();
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs_fakes.FakeJobsApi(),
      );
      final acquireStarted = Completer<void>();
      final finishAcquire = Completer<void>();
      host.onAcquireLease = () async {
        acquireStarted.complete();
        await finishAcquire.future;
      };
      final releaseAttempts = <ForegroundExecutionLease>[];
      final releaseFailure = StateError(
        'synthetic repeated late-release failure',
      );
      host.onReleaseLease = (lease) async {
        releaseAttempts.add(lease);
        throw releaseFailure;
      };
      var operationCalls = 0;

      final admission = coordinator.admit(() async {
        operationCalls++;
      }, jobRunIdOf: (_) => admittedJobId);
      await acquireStarted.future;
      await coordinator.dispose();
      finishAcquire.complete();
      await expectLater(admission, throwsA(same(releaseFailure)));

      expect(host.acquireCalls, 1);
      expect(host.releaseCalls, 2);
      expect(releaseAttempts, hasLength(2));
      expect(releaseAttempts[1], same(releaseAttempts[0]));
      expect(host.leases, hasLength(1));
      expect(operationCalls, 0);
    },
  );

  test(
    'native host loss cannot bind a provisional lease to a late handle',
    () async {
      final host = FakeForegroundHost();
      final refresh = FakeLibraryRefreshApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: admittedJobId.value)],
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        refresh: refresh,
      );
      final admissionStarted = Completer<void>();
      final finishAdmission = Completer<void>();
      final releaseFinished = Completer<void>();
      host.onReleaseLease = (_) async {
        if (!releaseFinished.isCompleted) releaseFinished.complete();
      };
      refresh.onRefresh = () async {
        admissionStarted.complete();
        await finishAdmission.future;
        return const OperationHandle(
          jobRunId: admittedJobId,
          operationType: 'library_refresh',
        );
      };

      final admission = coordinator.refreshApi.refreshLibrary();
      await admissionStarted.future;
      expect(host.leases, hasLength(1));
      host.emit(const ForegroundExecutionHostLost());
      await releaseFinished.future;
      finishAdmission.complete();

      expect(await admission, isA<OperationHandle>());
      expect(host.releaseCalls, 1);
      expect(host.leases, isEmpty);
      await coordinator.dispose();
      expect(host.releaseCalls, 1);
    },
  );

  test(
    'native host loss skips reporting after both active reads fail',
    () async {
      final host = FakeForegroundHost();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      var reportCalls = 0;
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        onHostStop: ({required jobRunIds, required reason}) async {
          reportCalls++;
        },
      );
      await admitTestJob(coordinator);
      final bothReadsFailed = Completer<void>();
      final releaseFinished = Completer<void>();
      var failedReads = 0;
      jobs.listGate = () async {
        failedReads++;
        if (failedReads == 2) bothReadsFailed.complete();
        throw StateError('synthetic active read failure');
      };
      host.onReleaseLease = (_) async {
        releaseFinished.complete();
      };

      host.emit(const ForegroundExecutionHostLost());
      await bothReadsFailed.future;
      await releaseFinished.future;
      await pumpCoordinator();

      expect(failedReads, 2);
      expect(reportCalls, 0);
      expect(host.releaseCalls, 1);
      expect(host.leases, isEmpty);
      await coordinator.dispose();
    },
  );

  test('accepted cancellation survives exhausted Jobs read retries', () async {
    final host = FakeForegroundHost();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
    );
    await admitTestJob(coordinator);
    final readsBeforeCancellation = jobs.activeCalls;
    jobs.listGate = () async => throw StateError('synthetic read failure');

    final result = await coordinator.jobsApi.cancelJob(activeJobId);
    await pumpCoordinator();

    expect(result, CancelJobResult.cancellationRequested);
    expect(jobs.cancelCalls, 1);
    expect(jobs.activeCalls, readsBeforeCancellation + 2);
    expect(host.leases, hasLength(1));
    await coordinator.dispose();
  });

  test('failed handoff gets one bounded recovery pass', () async {
    final host = FakeForegroundHost();
    final events = FakeEventsApi();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
      events: events,
    );
    await admitTestJob(coordinator);
    jobs.activeJobResponses.addAll([
      [jobs_fakes.jobItem(id: activeJobId.value)],
      [],
    ]);
    final firstReadStarted = Completer<void>();
    final finishFirstRead = Completer<void>();
    final handoffReadStarted = Completer<void>();
    final handoffRetryStarted = Completer<void>();
    final recoveryReadStarted = Completer<void>();
    var readNumber = 0;
    jobs.listGate = () async {
      readNumber++;
      switch (readNumber) {
        case 1:
          firstReadStarted.complete();
          await finishFirstRead.future;
          break;
        case 2:
        case 3:
          if (readNumber == 2) handoffReadStarted.complete();
          if (readNumber == 3) handoffRetryStarted.complete();
          throw StateError('synthetic handoff read failure');
        case 4:
          recoveryReadStarted.complete();
      }
    };
    void emitStateChange(BigInt sequence) {
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: sequence,
          occurredAtMs: sequence,
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: activeJobId,
          ),
        ),
      );
    }

    emitStateChange(BigInt.one);
    await firstReadStarted.future;
    emitStateChange(BigInt.two);
    await pumpCoordinator();
    jobs.activeJobs = [];
    finishFirstRead.complete();
    await handoffReadStarted.future;
    await handoffRetryStarted.future;
    await recoveryReadStarted.future;
    await pumpCoordinator();

    expect(jobs.activeCalls, 5);
    expect(host.leases, isEmpty);
    await coordinator.dispose();
  });

  test(
    'failed recovery pass does not retry again without new demand',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        events: events,
      );
      await admitTestJob(coordinator);
      jobs.activeJobResponses.addAll([
        [jobs_fakes.jobItem(id: activeJobId.value)],
        [],
      ]);
      final firstReadStarted = Completer<void>();
      final finishFirstRead = Completer<void>();
      final handoffReadStarted = Completer<void>();
      final handoffRetryStarted = Completer<void>();
      final recoveryReadStarted = Completer<void>();
      final recoveryRetryStarted = Completer<void>();
      var readNumber = 0;
      jobs.listGate = () async {
        readNumber++;
        switch (readNumber) {
          case 1:
            firstReadStarted.complete();
            await finishFirstRead.future;
            break;
          case 2:
          case 3:
            if (readNumber == 2) handoffReadStarted.complete();
            if (readNumber == 3) handoffRetryStarted.complete();
            throw StateError('synthetic handoff read failure');
          case 4:
          case 5:
            if (readNumber == 4) recoveryReadStarted.complete();
            if (readNumber == 5) recoveryRetryStarted.complete();
            throw StateError('synthetic recovery read failure');
        }
      };
      void emitStateChange(BigInt sequence) {
        events.emit(
          RuntimeEvent(
            runtimeInstanceId: RuntimeInstanceId(
              '11111111111111111111111111111111',
            ),
            sequence: sequence,
            occurredAtMs: sequence,
            payload: const RuntimeEventPayload.jobStateChanged(
              jobRunId: activeJobId,
            ),
          ),
        );
      }

      emitStateChange(BigInt.one);
      await firstReadStarted.future;
      emitStateChange(BigInt.two);
      await pumpCoordinator();
      jobs.activeJobs = [];
      finishFirstRead.complete();
      await handoffReadStarted.future;
      await handoffRetryStarted.future;
      await recoveryReadStarted.future;
      await recoveryRetryStarted.future;
      await pumpCoordinator();

      expect(jobs.activeCalls, 6);
      expect(host.leases, hasLength(1));
      await coordinator.dispose();
    },
  );

  test('cancellation keeps the other active job lease', () async {
    final host = FakeForegroundHost();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
    );
    await admitTestJob(coordinator);
    jobs.activeJobs = [
      jobs_fakes.jobItem(id: activeJobId.value),
      jobs_fakes.jobItem(id: secondActiveJobId.value),
    ];
    await admitTestJob(coordinator, jobRunId: secondActiveJobId);
    expect(host.leases, hasLength(2));

    jobs.activeJobs = [jobs_fakes.jobItem(id: secondActiveJobId.value)];
    await coordinator.jobsApi.cancelJob(activeJobId);
    await pumpCoordinator();

    expect(jobs.cancelCalls, 1);
    expect(host.leases, hasLength(1));
    await coordinator.dispose();
    expect(host.leases, isEmpty);
  });

  test('cancellation preserves a concurrent admission lease', () async {
    final host = FakeForegroundHost();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final reported = <JobRunId>[];
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
      onHostStop: ({required jobRunIds, required reason}) async {
        reported.addAll(jobRunIds);
      },
    );
    await admitTestJob(coordinator);

    final readStarted = Completer<void>();
    final finishRead = Completer<void>();
    var gateFirstRead = true;
    jobs.listGate = () async {
      if (!gateFirstRead) return;
      gateFirstRead = false;
      readStarted.complete();
      await finishRead.future;
    };
    final cancellation = coordinator.jobsApi.cancelJob(activeJobId);
    await readStarted.future;

    final admissionStarted = Completer<void>();
    final finishAdmission = Completer<void>();
    final admission = coordinator.admit(() async {
      admissionStarted.complete();
      await finishAdmission.future;
    }, jobRunIdOf: (_) => secondActiveJobId);
    await admissionStarted.future;
    jobs.activeJobs = [
      jobs_fakes.jobItem(id: activeJobId.value),
      jobs_fakes.jobItem(id: secondActiveJobId.value),
    ];
    finishRead.complete();

    final cancellationResult = await cancellation;
    expect(cancellationResult, CancelJobResult.cancellationRequested);
    finishAdmission.complete();
    await admission;

    expect(jobs.cancelCalls, 1);
    expect(host.leases, hasLength(2));
    expect(reported, isEmpty);
    await coordinator.dispose();
  });

  test('reconciliation keeps a lease appended during release', () async {
    final host = FakeForegroundHost();
    final events = FakeEventsApi();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final reported = <JobRunId>[];
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
      events: events,
      onHostStop: ({required jobRunIds, required reason}) async {
        reported.addAll(jobRunIds);
      },
    );
    await admitTestJob(coordinator);
    jobs.activeJobs = [
      jobs_fakes.jobItem(id: activeJobId.value),
      jobs_fakes.jobItem(id: secondActiveJobId.value),
    ];
    await admitTestJob(coordinator, jobRunId: secondActiveJobId);
    jobs.activeJobs = [jobs_fakes.jobItem(id: activeJobId.value)];

    final releaseStarted = Completer<void>();
    final finishRelease = Completer<void>();
    var gateFirstRelease = true;
    host.onReleaseLease = (_) async {
      if (!gateFirstRelease) return;
      gateFirstRelease = false;
      releaseStarted.complete();
      await finishRelease.future;
    };
    final followUpReadStarted = Completer<void>();
    var readNumber = 0;
    jobs.listGate = () async {
      readNumber++;
      if (readNumber == 2) followUpReadStarted.complete();
    };

    events.emit(
      RuntimeEvent(
        runtimeInstanceId: RuntimeInstanceId(
          '11111111111111111111111111111111',
        ),
        sequence: BigInt.one,
        occurredAtMs: BigInt.one,
        payload: const RuntimeEventPayload.jobStateChanged(
          jobRunId: activeJobId,
        ),
      ),
    );
    await releaseStarted.future;

    final admissionStateUpdated = Completer<void>();
    final admission = coordinator.admit(() async {
      jobs.activeJobs = [
        jobs_fakes.jobItem(id: activeJobId.value),
        jobs_fakes.jobItem(id: admittedJobId.value),
      ];
      admissionStateUpdated.complete();
    }, jobRunIdOf: (_) => admittedJobId);
    await admissionStateUpdated.future;
    finishRelease.complete();
    await followUpReadStarted.future;
    await admission;

    expect(host.leases, hasLength(2));
    expect(reported, isEmpty);
    await coordinator.dispose();
    expect(host.leases, isEmpty);
  });

  test('disposal skips a lease released while waiting on another', () async {
    final host = FakeForegroundHost();
    final events = FakeEventsApi();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
      events: events,
    );
    await admitTestJob(coordinator);
    final firstLease = host.leases.single;
    jobs.activeJobs = [
      jobs_fakes.jobItem(id: activeJobId.value),
      jobs_fakes.jobItem(id: secondActiveJobId.value),
    ];
    await admitTestJob(coordinator, jobRunId: secondActiveJobId);
    final secondLease = host.leases.last;
    jobs.activeJobs = [];

    final firstReleaseStarted = Completer<void>();
    final finishFirstRelease = Completer<void>();
    final secondReleaseStarted = Completer<void>();
    final finishSecondRelease = Completer<void>();
    final secondLeaseReleased = Completer<void>();
    host.onReleaseLease = (lease) async {
      if (lease == firstLease) {
        firstReleaseStarted.complete();
        await finishFirstRelease.future;
      } else if (lease == secondLease) {
        secondReleaseStarted.complete();
        await finishSecondRelease.future;
      }
    };
    host.onLeaseReleased = (lease) {
      if (lease == secondLease && !secondLeaseReleased.isCompleted) {
        secondLeaseReleased.complete();
      }
    };
    events.emit(
      RuntimeEvent(
        runtimeInstanceId: RuntimeInstanceId(
          '11111111111111111111111111111111',
        ),
        sequence: BigInt.one,
        occurredAtMs: BigInt.one,
        payload: const RuntimeEventPayload.jobStateChanged(
          jobRunId: activeJobId,
        ),
      ),
    );
    await firstReleaseStarted.future;
    await secondReleaseStarted.future;

    final disposal = coordinator.dispose();
    finishSecondRelease.complete();
    await secondLeaseReleased.future;
    expect(host.releaseCalls, 2);
    finishFirstRelease.complete();
    await disposal;

    expect(host.releaseCalls, 2);
    expect(host.leases, isEmpty);
  });

  test(
    'disposal overlaps reconciliation release without a teardown error',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        events: events,
      );
      await admitTestJob(coordinator);
      jobs.activeJobs = [];

      final firstReleaseStarted = Completer<void>();
      final finishFirstRelease = Completer<void>();
      var releaseCalls = 0;
      host.onReleaseLease = (_) async {
        releaseCalls++;
        if (releaseCalls == 1) {
          firstReleaseStarted.complete();
          await finishFirstRelease.future;
        }
      };
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.one,
          occurredAtMs: BigInt.one,
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: activeJobId,
          ),
        ),
      );
      await firstReleaseStarted.future;

      final disposal = coordinator.dispose();
      finishFirstRelease.complete();
      await disposal;
      await pumpCoordinator();

      expect(releaseCalls, 1);
      expect(host.leases, isEmpty);
    },
  );

  test('disposal retries its own failed first lease release once', () async {
    final host = FakeForegroundHost();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
    );
    await admitTestJob(coordinator);
    final firstLease = host.leases.single;
    jobs.activeJobs = [
      jobs_fakes.jobItem(id: activeJobId.value),
      jobs_fakes.jobItem(id: secondActiveJobId.value),
    ];
    await admitTestJob(coordinator, jobRunId: secondActiveJobId);
    final secondLease = host.leases.last;

    final initialReleaseStarted = Completer<void>();
    final failInitialRelease = Completer<void>();
    final retryStarted = Completer<void>();
    final finishRetry = Completer<void>();
    final releaseAttempts = <ForegroundExecutionLease>[];
    var firstLeaseAttempts = 0;
    host.onReleaseLease = (lease) async {
      releaseAttempts.add(lease);
      if (identical(lease, firstLease)) {
        firstLeaseAttempts++;
        if (firstLeaseAttempts == 1) {
          initialReleaseStarted.complete();
          await failInitialRelease.future;
          throw StateError('synthetic first disposal release failure');
        }
        retryStarted.complete();
        await finishRetry.future;
      }
    };

    var disposalFinished = false;
    Object? disposalFailure;
    final disposal = coordinator.dispose().then<void>(
      (_) => disposalFinished = true,
      onError: (Object error, StackTrace _) {
        disposalFailure = error;
        disposalFinished = true;
      },
    );
    try {
      await initialReleaseStarted.future;
      expect(host.leases, [same(firstLease), same(secondLease)]);

      failInitialRelease.complete();
      await Future.any<void>([retryStarted.future, disposal]);

      expect(retryStarted.isCompleted, isTrue);
      expect(disposalFinished, isFalse);
      expect(releaseAttempts, [same(firstLease), same(firstLease)]);

      finishRetry.complete();
      await disposal;

      expect(disposalFailure, isNull);
      expect(releaseAttempts, [
        same(firstLease),
        same(firstLease),
        same(secondLease),
      ]);
      expect(host.leases, isEmpty);
    } finally {
      if (!failInitialRelease.isCompleted) failInitialRelease.complete();
      if (!finishRetry.isCompleted) finishRetry.complete();
      await disposal;
    }
  });

  test(
    'disposal surfaces the second release failure and continues other leases',
    () async {
      final host = FakeForegroundHost();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
      );
      await admitTestJob(coordinator);
      final firstLease = host.leases.single;
      jobs.activeJobs = [
        jobs_fakes.jobItem(id: activeJobId.value),
        jobs_fakes.jobItem(id: secondActiveJobId.value),
      ];
      await admitTestJob(coordinator, jobRunId: secondActiveJobId);
      final secondLease = host.leases.last;

      final initialReleaseStarted = Completer<void>();
      final failInitialRelease = Completer<void>();
      final firstFailure = StateError('synthetic first disposal failure');
      final retryFailure = StateError('synthetic disposal retry failure');
      final releaseAttempts = <ForegroundExecutionLease>[];
      var firstLeaseAttempts = 0;
      host.onReleaseLease = (lease) async {
        releaseAttempts.add(lease);
        if (identical(lease, firstLease)) {
          firstLeaseAttempts++;
          if (firstLeaseAttempts == 1) {
            initialReleaseStarted.complete();
            await failInitialRelease.future;
            throw firstFailure;
          }
          throw retryFailure;
        }
      };

      Object? disposalFailure;
      final disposal = coordinator.dispose().then<void>(
        (_) {},
        onError: (Object error, StackTrace _) => disposalFailure = error,
      );
      try {
        await initialReleaseStarted.future;
        failInitialRelease.complete();
        await disposal;

        expect(disposalFailure, same(retryFailure));
        expect(releaseAttempts, [
          same(firstLease),
          same(firstLease),
          same(secondLease),
        ]);
        expect(host.leases, [same(firstLease)]);
      } finally {
        if (!failInitialRelease.isCompleted) failInitialRelease.complete();
        await disposal;
      }
    },
  );

  test(
    'disposal joins one retry after an overlapping failed cleanup',
    () async {
      final host = FakeForegroundHost();
      final events = FakeEventsApi();
      final jobs = jobs_fakes.FakeJobsApi(
        activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
      );
      final coordinator = makeCoordinator(
        host,
        sources_fakes.FakeSourcesApi(),
        jobs,
        events: events,
      );
      await admitTestJob(coordinator);
      jobs.activeJobs = [];
      final releaseStarted = Completer<void>();
      final failFirstRelease = Completer<void>();
      final retryStarted = Completer<void>();
      final finishRetry = Completer<void>();
      final handoffReadStarted = Completer<void>();
      jobs.listGate = () async {
        if (jobs.activeCalls == 3 && !handoffReadStarted.isCompleted) {
          handoffReadStarted.complete();
        }
      };
      var releaseCalls = 0;
      host.onReleaseLease = (_) async {
        releaseCalls++;
        if (releaseCalls == 1) {
          releaseStarted.complete();
          await failFirstRelease.future;
          throw StateError('synthetic release failure');
        }
        if (releaseCalls == 2) {
          retryStarted.complete();
          await finishRetry.future;
        }
      };
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.one,
          occurredAtMs: BigInt.one,
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: activeJobId,
          ),
        ),
      );
      await releaseStarted.future;

      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.from(2),
          occurredAtMs: BigInt.from(2),
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: activeJobId,
          ),
        ),
      );
      await pumpCoordinator();

      failFirstRelease.complete();
      await handoffReadStarted.future;
      await pumpCoordinator();
      events.emit(
        RuntimeEvent(
          runtimeInstanceId: RuntimeInstanceId(
            '11111111111111111111111111111111',
          ),
          sequence: BigInt.from(3),
          occurredAtMs: BigInt.from(3),
          payload: const RuntimeEventPayload.jobStateChanged(
            jobRunId: activeJobId,
          ),
        ),
      );
      await retryStarted.future;

      var disposalFinished = false;
      final disposal = coordinator.dispose().whenComplete(() {
        disposalFinished = true;
      });
      await pumpCoordinator();
      expect(releaseCalls, 2);
      expect(disposalFinished, isFalse);

      finishRetry.complete();
      await disposal;

      expect(releaseCalls, 2);
      expect(host.leases, isEmpty);
    },
  );

  test('disposal does not repeat a failed joined retry', () async {
    final host = FakeForegroundHost();
    final events = FakeEventsApi();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: activeJobId.value)],
    );
    final coordinator = makeCoordinator(
      host,
      sources_fakes.FakeSourcesApi(),
      jobs,
      events: events,
    );
    await admitTestJob(coordinator);
    final lease = host.leases.single;
    jobs.activeJobs = [];
    final firstReleaseStarted = Completer<void>();
    final failFirstRelease = Completer<void>();
    final retryStarted = Completer<void>();
    final failRetry = Completer<void>();
    final handoffReadStarted = Completer<void>();
    jobs.listGate = () async {
      if (jobs.activeCalls == 3 && !handoffReadStarted.isCompleted) {
        handoffReadStarted.complete();
      }
    };
    var releaseCalls = 0;
    host.onReleaseLease = (_) async {
      releaseCalls++;
      if (releaseCalls == 1) {
        firstReleaseStarted.complete();
        await failFirstRelease.future;
        throw StateError('synthetic initial release failure');
      }
      if (releaseCalls == 2) {
        retryStarted.complete();
        await failRetry.future;
        throw StateError('synthetic retry release failure');
      }
    };

    events.emit(
      RuntimeEvent(
        runtimeInstanceId: RuntimeInstanceId(
          '11111111111111111111111111111111',
        ),
        sequence: BigInt.one,
        occurredAtMs: BigInt.one,
        payload: const RuntimeEventPayload.jobStateChanged(
          jobRunId: activeJobId,
        ),
      ),
    );
    await firstReleaseStarted.future;
    events.emit(
      RuntimeEvent(
        runtimeInstanceId: RuntimeInstanceId(
          '11111111111111111111111111111111',
        ),
        sequence: BigInt.from(2),
        occurredAtMs: BigInt.from(2),
        payload: const RuntimeEventPayload.jobStateChanged(
          jobRunId: activeJobId,
        ),
      ),
    );
    await pumpCoordinator();
    failFirstRelease.complete();
    await handoffReadStarted.future;
    await pumpCoordinator();
    events.emit(
      RuntimeEvent(
        runtimeInstanceId: RuntimeInstanceId(
          '11111111111111111111111111111111',
        ),
        sequence: BigInt.from(3),
        occurredAtMs: BigInt.from(3),
        payload: const RuntimeEventPayload.jobStateChanged(
          jobRunId: activeJobId,
        ),
      ),
    );
    await retryStarted.future;

    final disposal = coordinator.dispose();
    await pumpCoordinator();
    failRetry.complete();
    await expectLater(disposal, throwsA(isA<StateError>()));

    expect(releaseCalls, 2);
    expect(host.leases, [same(lease)]);
  });

  test('terminal authoritative state releases the final lease', () async {
    final host = FakeForegroundHost();
    final events = FakeEventsApi();
    final sources = sources_fakes.FakeSourcesApi();
    final jobs = jobs_fakes.FakeJobsApi(
      activeJobs: [jobs_fakes.jobItem(id: admittedJobId.value)],
    );
    sources.onAddAndScan = (selection) =>
        AddLocalLibraryRootAndScanResult.addedAndScanAdmitted(
          root: sources_fakes.fakeRoot(id: 'cccccccccccccccccccccccccccccccc'),
          handle: const OperationHandle(
            jobRunId: admittedJobId,
            operationType: 'library_scan',
          ),
        );
    final coordinator = makeCoordinator(host, sources, jobs, events: events);

    await coordinator.sourcesApi.addLocalLibraryRootAndScan(
      LocalFilesystemRootSelection.path('/library/Games'),
    );
    expect(host.leases, hasLength(1));

    jobs.activeJobs = [];
    events.emit(
      RuntimeEvent(
        runtimeInstanceId: RuntimeInstanceId(
          '11111111111111111111111111111111',
        ),
        sequence: BigInt.one,
        occurredAtMs: BigInt.one,
        payload: const RuntimeEventPayload.jobStateChanged(
          jobRunId: admittedJobId,
        ),
      ),
    );
    await pumpCoordinator();

    expect(host.leases, isEmpty);
    expect(host.projections.last.activeJobCount, 0);
    await coordinator.dispose();
  });
}

ForegroundExecutionCoordinator makeCoordinator(
  FakeForegroundHost host,
  SourcesApi sources,
  JobsApi jobs, {
  LibraryRefreshApi? refresh,
  FakeEventsApi? events,
  Future<void> Function({
    required List<JobRunId> jobRunIds,
    required ExecutionHostStopReason reason,
  })?
  onHostStop,
}) => ForegroundExecutionCoordinator(
  sources: sources,
  jobs: jobs,
  refresh: refresh ?? FakeLibraryRefreshApi(),
  events: events ?? FakeEventsApi(),
  host: host,
  executionHostControl: FrbExecutionHostControl(
    report: onHostStop ?? ({required jobRunIds, required reason}) async {},
  ),
);

Future<void> pumpCoordinator() async {
  await Future<void>.delayed(Duration.zero);
  await Future<void>.delayed(Duration.zero);
}

final class FakeForegroundHost implements ForegroundExecutionHostApi {
  final controller = StreamController<ForegroundExecutionHostEvent>.broadcast();
  final leases = <ForegroundExecutionLease>[];
  final releasedLeases = <ForegroundExecutionLease>[];
  final projections = <ForegroundExecutionProjection>[];
  Object? acquireFailure;
  Future<void> Function()? onAcquireLease;
  Future<void> Function(ForegroundExecutionLease lease)? onReleaseLease;
  void Function(ForegroundExecutionLease lease)? onLeaseReleased;
  int acquireCalls = 0;
  int releaseCalls = 0;
  int _nextLease = 1;

  @override
  Stream<ForegroundExecutionHostEvent> get events => controller.stream;

  @override
  Future<ForegroundExecutionLease> acquireLibraryScanLease() async {
    acquireCalls++;
    final failure = acquireFailure;
    if (failure != null) throw failure;
    await onAcquireLease?.call();
    final lease = ForegroundExecutionLease('lease-${_nextLease++}');
    leases.add(lease);
    return lease;
  }

  @override
  Future<void> releaseLease(ForegroundExecutionLease lease) async {
    releaseCalls++;
    await onReleaseLease?.call(lease);
    leases.remove(lease);
    releasedLeases.add(lease);
    onLeaseReleased?.call(lease);
  }

  @override
  Future<void> updateProjection(
    ForegroundExecutionProjection projection,
  ) async {
    projections.add(projection);
  }

  void emit(ForegroundExecutionHostEvent event) {
    controller.add(event);
  }
}

final class FakeEventsApi implements EventsApi {
  final controller = StreamController<RuntimeEvent>.broadcast();

  @override
  Stream<RuntimeEvent> get events => controller.stream;

  void emit(RuntimeEvent event) => controller.add(event);
}

final class FakeLibraryRefreshApi implements LibraryRefreshApi {
  Future<OperationHandle> Function()? onRefresh;
  Future<OperationHandle> Function(List<GameId>, RefreshMode)? onGameRefresh;

  @override
  Future<OperationHandle> refreshLibrary() =>
      onRefresh?.call() ??
      Future.value(
        OperationHandle(
          jobRunId: JobRunId('cccccccccccccccccccccccccccccccc'),
          operationType: 'library_refresh',
        ),
      );

  @override
  Future<OperationHandle> startGameRefresh({
    required List<GameId> gameIds,
    required RefreshMode mode,
  }) =>
      onGameRefresh?.call(gameIds, mode) ??
      Future.value(
        OperationHandle(
          jobRunId: JobRunId('dddddddddddddddddddddddddddddddd'),
          operationType: 'game_refresh',
        ),
      );
}
