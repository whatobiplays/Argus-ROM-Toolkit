import 'dart:async';

import 'package:argus/core/client/client.dart';

/// Deterministic focused Jobs API fake.
final class FakeJobsApi implements JobsApi {
  FakeJobsApi({
    List<JobListItem>? activeJobs,
    List<JobListItem>? recentJobs,
    Map<JobRunId, JobDetail>? details,
  }) : activeJobs = activeJobs ?? [],
       recentJobs = recentJobs ?? [],
       details = details ?? {};

  List<JobListItem> activeJobs;
  final List<List<JobListItem>> activeJobResponses = [];
  List<JobListItem> recentJobs;
  Map<JobRunId, JobDetail> details;
  Object? listFailure;
  Future<void> Function()? listGate;
  Object? detailFailure;
  FutureOr<CancelJobResult> Function(JobRunId jobRunId)? onCancel;
  RetryJobResult Function(JobRunId jobRunId)? onRetry;
  LibraryRootScanAdmission? Function(LibraryRootId libraryRootId)?
  onRootScanAdmission;
  FutureOr<LibraryScanAllRequestResolution> Function(
    ScanAllRequestIdentity requestIdentity,
  )?
  onResolveScanAllRequest;

  int activeCalls = 0;
  int recentCalls = 0;
  int getCalls = 0;
  int cancelCalls = 0;
  int retryCalls = 0;
  int rootScanAdmissionCalls = 0;
  int resolveScanAllRequestCalls = 0;

  @override
  Future<JobSummaryPage> listActiveJobs() async {
    activeCalls++;
    final snapshot = activeJobResponses.isEmpty
        ? activeJobs
        : activeJobResponses.removeAt(0);
    final gate = listGate;
    if (gate != null) await gate();
    final failure = listFailure;
    if (failure != null) {
      listFailure = null;
      throw failure;
    }
    return JobSummaryPage(items: snapshot, totalCount: snapshot.length);
  }

  @override
  Future<JobSummaryPage> listRecentTerminalJobs({
    required int offset,
    required int pageSize,
  }) async {
    recentCalls++;
    final failure = listFailure;
    if (failure != null) {
      listFailure = null;
      throw failure;
    }
    final page = recentJobs.skip(offset).take(pageSize).toList();
    return JobSummaryPage(
      items: page,
      totalCount: recentJobs.length,
      nextOffset: offset + page.length < recentJobs.length
          ? offset + page.length
          : null,
    );
  }

  @override
  Future<JobDetail> getJob(JobRunId jobRunId) async {
    getCalls++;
    final failure = detailFailure;
    if (failure != null) {
      detailFailure = null;
      throw failure;
    }
    return details[jobRunId] ?? (throw jobNotFoundFailure());
  }

  @override
  Future<CancelJobResult> cancelJob(JobRunId jobRunId) async {
    cancelCalls++;
    final handler = onCancel;
    if (handler != null) return handler(jobRunId);
    return CancelJobResult.cancellationRequested;
  }

  @override
  Future<RetryJobResult> retryJob(JobRunId jobRunId) async {
    retryCalls++;
    final handler = onRetry;
    if (handler != null) return handler(jobRunId);
    return RetryJobResult.admitted(
      OperationHandle(jobRunId: jobRunId, operationType: 'library_scan'),
    );
  }

  @override
  Future<LibraryRootScanAdmission?> getRootScanAdmission(
    LibraryRootId libraryRootId,
  ) async {
    rootScanAdmissionCalls++;
    final handler = onRootScanAdmission;
    if (handler != null) return handler(libraryRootId);
    return null;
  }

  @override
  Future<LibraryScanAllRequestResolution> resolveScanAllRequest(
    ScanAllRequestIdentity requestIdentity,
  ) async {
    resolveScanAllRequestCalls++;
    final handler = onResolveScanAllRequest;
    if (handler != null) return handler(requestIdentity);
    return const LibraryScanAllRequestResolution.nothingAdmitted();
  }

  @override
  Future<ActiveJobSummary> getActiveJobSummary() async {
    final active = await listActiveJobs();
    return ActiveJobSummary(
      activeCount: active.items.length,
      soleActiveJobRunId: active.items.length == 1
          ? active.items.single.jobRunId
          : null,
    );
  }
}

JobRunId jobRunId(String value) => JobRunId(value);

JobListItem jobItem({
  String id = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  JobLifecycleState state = JobLifecycleState.running,
  bool cancellationRequested = false,
}) => JobListItem(
  jobRunId: JobRunId(id),
  operationType: 'library_scan',
  lifecycleState: state,
  createdAtMs: 1,
  cancellationRequested: cancellationRequested,
);

JobDetail jobDetail({
  String id = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  JobLifecycleState state = JobLifecycleState.running,
  bool cancellationRequested = false,
  bool canRetry = false,
  JobRunId? retrySourceJobRunId,
  JobRunId? retrySuccessorJobRunId,
  int? entriesObserved,
  int? entriesCommitted,
  int? issueCount,
  List<LibraryScanRootSummary> requestedRoots = const [],
  List<LibraryScanAdmissionExclusion> exclusions = const [],
  List<ScanRunSummary> scanRuns = const [],
  int rootsRequested = 1,
  int rootsAdmitted = 1,
  int rootsTerminal = 0,
}) => JobDetail(
  job: JobRunProjection(
    jobRunId: JobRunId(id),
    operationType: 'library_scan',
    lifecycleState: state,
    createdAtMs: 1,
    cancellationRequested: cancellationRequested,
    controls: JobControlAvailability(
      canCancel: state == JobLifecycleState.running && !cancellationRequested,
      canRetry: canRetry,
    ),
  ),
  operationDetail: OperationDetail.libraryScan(
    LibraryScanJobDetail(
      requestedRoots: requestedRoots,
      admittedRoots: const [],
      exclusions: exclusions,
      scanRuns: scanRuns,
      progress: ScanProgressFacts(
        rootsRequested: rootsRequested,
        rootsAdmitted: rootsAdmitted,
        rootsTerminal: rootsTerminal,
        entriesObserved: entriesObserved,
        entriesCommitted: entriesCommitted,
        issueCount: issueCount,
      ),
      retrySourceJobRunId: retrySourceJobRunId,
      retrySuccessorJobRunId: retrySuccessorJobRunId,
    ),
  ),
);

/// Builds one terminal-success Library refresh detail fixture.
///
/// Completed fixtures have a terminal phase and fully completed unit counts;
/// for running or unsuccessful Library refresh states, construct a `JobDetail`
/// with `OperationDetail.libraryRefresh(...)` directly.
JobDetail libraryRefreshJobDetail({
  String id = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
  JobLifecycleState state = JobLifecycleState.completedWithIssues,
  bool cancellationRequested = false,
  bool canRetry = false,
  String? statusKey,
  int? issueCount,
  List<RefreshIssueFact> issues = const [],
}) {
  assert(
    state == JobLifecycleState.completed ||
        state == JobLifecycleState.completedWithIssues,
    'Library refresh fixture progress describes a successful terminal run.',
  );
  return JobDetail(
    job: JobRunProjection(
      jobRunId: JobRunId(id),
      operationType: 'library_refresh',
      lifecycleState: state,
      createdAtMs: 1,
      cancellationRequested: cancellationRequested,
      controls: JobControlAvailability(canCancel: false, canRetry: canRetry),
    ),
    operationDetail: OperationDetail.libraryRefresh(
      LibraryRefreshJobDetail(
        trigger: 'manual',
        mode: 'eligible_only',
        requestedRootIds: const [],
        scanRuns: const [],
        exclusions: const [],
        rootOutcomeCoverage:
            LibraryRefreshRootOutcomeCoverage.historicalUnavailable,
        progress: RefreshProgressFacts(
          phase: 'library_refresh.completed',
          completedUnits: 1,
          totalUnits: 1,
          statusKey: statusKey,
          issueCount: issueCount,
          issues: issues,
        ),
      ),
    ),
  );
}

ApplicationFailure jobNotFoundFailure() => ApplicationFailure(
  ClientApplicationError(
    code: const ErrorCode('ARGUS.V1.JOBS.JOB_RUN_NOT_FOUND'),
    category: ErrorCategory.operation,
    severity: ApplicationSeverity.warning,
    recoverability: Recoverability.userAction,
    retryPolicy: RetryPolicy.never,
    messageKey: const MessageKey('errors.jobs.job_run_not_found'),
    traceId: const TraceId('11111111111111111111111111111111'),
    safeContext: const [],
  ),
);
