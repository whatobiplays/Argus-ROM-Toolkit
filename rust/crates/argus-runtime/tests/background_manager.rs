#![cfg(feature = "test-support")]

//! Deterministic Slice 002 background-manager regression tests.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc::{self, Receiver, Sender};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use argus_application::{
    ApplicationError, ApplicationEvent, ApplicationPortError, BackgroundOperationHandler,
    BackgroundOperationStopReason, CancelJobResult, EventRecorder, EventRecordingError,
    JobProgressReporter, JobRunId, JobRunProjection, JobRunRepository, JobRunState, JobsQueries,
    JobsService, LibraryRootAvailability, LibraryRootId, LibraryRootLastScanStatus,
    LibraryRootRepository, LibrarySourceRepository, NewJobRun, NewLibraryRoot, NewScanRun,
    OperationCompletion, OperationContext, OperationDetail, OperationHandle, OperationName,
    PersistenceError, RootLocator, ScanRunRepository, ScanRunStatus, SubsystemName, TraceId,
    UnitOfWork, UnitOfWorkFactory,
};
use argus_infrastructure::sqlite::{SqliteDatabaseExecutor, SqliteJobsQueries};
use argus_runtime::background::{
    BackgroundManagerConfig, BackgroundOperationManager, QueuedStopFailure, UnresolvedQueuedStop,
};
use argus_runtime::operations::ResourceClass;
use argus_runtime::{ApplicationHost, EventBus, KernelBootstrapOptions, KernelUnitOfWorkFactory};

fn context() -> OperationContext {
    OperationContext::new(
        TraceId::try_from(1).expect("trace"),
        SubsystemName::try_from("test").expect("subsystem"),
        OperationName::try_from("background_manager").expect("operation"),
    )
}

fn open_executor(directory: &std::path::Path) -> SqliteDatabaseExecutor {
    SqliteDatabaseExecutor::open(directory.join("argus.sqlite3")).expect("executor")
}

fn manager(
    executor: &SqliteDatabaseExecutor,
) -> BackgroundOperationManager<SqliteDatabaseExecutor> {
    BackgroundOperationManager::new(
        executor.clone(),
        Arc::new(EventBus::new(
            Vec::new(),
            Vec::new(),
            Vec::new(),
            Vec::new(),
        )),
        BackgroundManagerConfig::default(),
    )
}

fn manager_with_deadline(
    executor: &SqliteDatabaseExecutor,
    drain_deadline: Duration,
) -> BackgroundOperationManager<SqliteDatabaseExecutor> {
    let config = BackgroundManagerConfig {
        drain_deadline,
        ..BackgroundManagerConfig::default()
    };
    BackgroundOperationManager::new(
        executor.clone(),
        Arc::new(EventBus::new(
            Vec::new(),
            Vec::new(),
            Vec::new(),
            Vec::new(),
        )),
        config,
    )
}

fn insert_job(executor: &SqliteDatabaseExecutor) -> JobRunId {
    executor
        .execute(&context(), |mut scope| {
            let id = scope.job_runs().insert(NewJobRun::new("library_scan", 1))?;
            scope.commit()?;
            Ok::<_, argus_application::ApplicationPortError>(id)
        })
        .expect("insert job")
}

fn job_state(executor: &SqliteDatabaseExecutor, job_run_id: JobRunId) -> JobRunState {
    SqliteJobsQueries::new(executor.clone())
        .get_job(&context(), job_run_id)
        .expect("job state read")
        .map(|detail| detail.job().state())
        .expect("job row exists")
}

fn wait_until<F>(mut predicate: F, timeout: Duration) -> bool
where
    F: FnMut() -> bool,
{
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if predicate() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    predicate()
}

fn handle(job_run_id: JobRunId) -> OperationHandle {
    OperationHandle::new(job_run_id, "test")
}

const RESOURCES: &[ResourceClass] = &[
    ResourceClass::FilesystemRead,
    ResourceClass::PersistenceWrite,
];

/// Handler that signals when execution starts and blocks until released.
struct BlockingHandler {
    invoked: Arc<AtomicUsize>,
    started: Sender<()>,
    release: std::sync::Mutex<Receiver<()>>,
    completion: JobRunState,
}

impl BlockingHandler {
    fn new(completion: JobRunState) -> (Self, Receiver<()>, Sender<()>) {
        let (started_tx, started_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        (
            Self {
                invoked: Arc::new(AtomicUsize::new(0)),
                started: started_tx,
                release: std::sync::Mutex::new(release_rx),
                completion,
            },
            started_rx,
            release_tx,
        )
    }
}

impl BackgroundOperationHandler for BlockingHandler {
    fn execute(
        &self,
        _context: &OperationContext,
        _stop_reason: &dyn Fn() -> Option<BackgroundOperationStopReason>,
        _progress: &dyn JobProgressReporter,
    ) -> Result<OperationCompletion, ApplicationError> {
        self.invoked.fetch_add(1, Ordering::SeqCst);
        let _ = self.started.send(());
        let _ = self.release.lock().expect("release lock").recv();
        Ok(OperationCompletion::new(self.completion, None, None))
    }
}

/// Handler that records invocation and optional pre-execution cleanup.
struct CountingHandler {
    invoked: Arc<AtomicUsize>,
    cleanup: Arc<AtomicUsize>,
    reason: Mutex<Option<BackgroundOperationStopReason>>,
}

impl CountingHandler {
    fn new() -> (Self, Arc<AtomicUsize>, Arc<AtomicUsize>) {
        let invoked = Arc::new(AtomicUsize::new(0));
        let cleanup = Arc::new(AtomicUsize::new(0));
        (
            Self {
                invoked: Arc::clone(&invoked),
                cleanup: Arc::clone(&cleanup),
                reason: Mutex::new(None),
            },
            invoked,
            cleanup,
        )
    }
}

impl BackgroundOperationHandler for CountingHandler {
    fn execute(
        &self,
        _context: &OperationContext,
        _stop_reason: &dyn Fn() -> Option<BackgroundOperationStopReason>,
        _progress: &dyn JobProgressReporter,
    ) -> Result<OperationCompletion, ApplicationError> {
        self.invoked.fetch_add(1, Ordering::SeqCst);
        Ok(OperationCompletion::new(JobRunState::Completed, None, None))
    }

    fn stopped_before_execution(
        &self,
        _context: &OperationContext,
        reason: BackgroundOperationStopReason,
    ) -> Result<(), ApplicationError> {
        *self.reason.lock().unwrap() = Some(reason);
        self.cleanup.fetch_add(1, Ordering::SeqCst);
        Ok(())
    }
}

#[test]
fn queued_cancellation_never_executes_the_handler() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor = open_executor(directory.path());
    let manager = manager(&executor);
    let a_id = insert_job(&executor);
    let (a_handler, a_started, a_release) = BlockingHandler::new(JobRunState::Completed);
    let a_invoked = Arc::clone(&a_handler.invoked);
    manager
        .register(&handle(a_id), Arc::new(a_handler), RESOURCES)
        .expect("register A");
    a_started
        .recv_timeout(Duration::from_secs(5))
        .expect("A starts and holds resources");

    let b_id = insert_job(&executor);
    let (b_handler, b_invoked, b_cleanup) = CountingHandler::new();
    manager
        .register(&handle(b_id), Arc::new(b_handler), RESOURCES)
        .expect("register B");
    assert!(
        wait_until(
            || job_state(&executor, b_id) == JobRunState::Queued,
            Duration::from_secs(5)
        ),
        "B should be queued while A holds the resources"
    );
    assert_eq!(job_state(&executor, b_id), JobRunState::Queued);

    manager.notify_cancellation(b_id);
    assert!(
        wait_until(
            || manager.active_len_for_tests() == 1
                && job_state(&executor, b_id) == JobRunState::Cancelled,
            Duration::from_secs(5)
        ),
        "B must reach terminal Cancelled"
    );
    assert_eq!(
        b_invoked.load(Ordering::SeqCst),
        0,
        "B handler never executes"
    );
    assert_eq!(
        b_cleanup.load(Ordering::SeqCst),
        1,
        "generic cleanup seam runs"
    );

    assert_eq!(a_invoked.load(Ordering::SeqCst), 1, "A unaffected");
    assert!(
        !job_state(&executor, a_id).is_terminal(),
        "A still running while blocked"
    );

    a_release.send(()).expect("release A");
    assert!(
        wait_until(
            || job_state(&executor, a_id) == JobRunState::Completed,
            Duration::from_secs(5)
        ),
        "A completes after release"
    );

    // B's pre-execution cancellation must not leak resources.
    let c_id = insert_job(&executor);
    let (c_handler, _, _) = CountingHandler::new();
    manager
        .register(&handle(c_id), Arc::new(c_handler), RESOURCES)
        .expect("register C after cancellation");
    assert!(
        wait_until(
            || job_state(&executor, c_id) == JobRunState::Completed,
            Duration::from_secs(5)
        ),
        "C proceeds after B's queued cancellation"
    );
    manager.shutdown();
    executor.shutdown().expect("shutdown");
}

#[test]
fn shutdown_before_execution_never_executes_the_handler() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor = open_executor(directory.path());
    let manager = manager_with_deadline(&executor, Duration::from_millis(100));
    let a_id = insert_job(&executor);
    let (a_handler, a_started, a_release) = BlockingHandler::new(JobRunState::Completed);
    manager
        .register(&handle(a_id), Arc::new(a_handler), RESOURCES)
        .expect("register A");
    a_started
        .recv_timeout(Duration::from_secs(5))
        .expect("A holds resources");

    let b_id = insert_job(&executor);
    let (b_handler, b_invoked, b_cleanup) = CountingHandler::new();
    manager
        .register(&handle(b_id), Arc::new(b_handler), RESOURCES)
        .expect("register B");
    assert!(
        wait_until(
            || job_state(&executor, b_id) == JobRunState::Queued,
            Duration::from_secs(5)
        ),
        "B queued while A holds resources"
    );

    let _ = manager.shutdown();
    assert!(
        wait_until(
            || manager.active_len_for_tests() == 1
                && job_state(&executor, b_id) == JobRunState::Cancelled,
            Duration::from_secs(5)
        ),
        "B reaches Cancelled without executing"
    );
    assert_eq!(b_invoked.load(Ordering::SeqCst), 0);
    assert_eq!(b_cleanup.load(Ordering::SeqCst), 1);

    // A's cooperative handler may still be finishing its current work.
    a_release.send(()).expect("release A");
    assert!(
        wait_until(
            || job_state(&executor, a_id) == JobRunState::Completed,
            Duration::from_secs(5)
        ),
        "A completes after release"
    );
    executor.shutdown().expect("shutdown");
}

#[test]
fn resources_serialize_without_deadlock() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor = open_executor(directory.path());
    let manager = manager(&executor);
    let a_id = insert_job(&executor);
    let (a_handler, a_started, a_release) = BlockingHandler::new(JobRunState::Completed);
    let a_invoked = Arc::clone(&a_handler.invoked);
    manager
        .register(&handle(a_id), Arc::new(a_handler), RESOURCES)
        .expect("register A");
    a_started
        .recv_timeout(Duration::from_secs(5))
        .expect("A holds resources");

    let b_id = insert_job(&executor);
    let (b_handler, b_invoked, _) = CountingHandler::new();
    manager
        .register(&handle(b_id), Arc::new(b_handler), RESOURCES)
        .expect("register B");
    assert!(
        wait_until(
            || job_state(&executor, b_id) == JobRunState::Queued,
            Duration::from_secs(5)
        ),
        "B queued behind A"
    );
    std::thread::sleep(Duration::from_millis(50));
    assert_eq!(
        job_state(&executor, b_id),
        JobRunState::Queued,
        "B stays queued"
    );
    assert_eq!(a_invoked.load(Ordering::SeqCst), 1);
    assert_eq!(b_invoked.load(Ordering::SeqCst), 0);

    a_release.send(()).expect("release A");
    assert!(
        wait_until(
            || job_state(&executor, b_id) == JobRunState::Completed,
            Duration::from_secs(5)
        ),
        "B proceeds after A releases"
    );
    assert_eq!(b_invoked.load(Ordering::SeqCst), 1);
    assert_eq!(a_invoked.load(Ordering::SeqCst), 1);
    manager.shutdown();
    executor.shutdown().expect("shutdown");
}

#[test]
fn lifecycle_remains_queued_until_resources_are_acquired() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor = open_executor(directory.path());
    let manager = manager(&executor);
    let a_id = insert_job(&executor);
    let (a_handler, a_started, a_release) = BlockingHandler::new(JobRunState::Completed);
    manager
        .register(&handle(a_id), Arc::new(a_handler), RESOURCES)
        .expect("register A");
    a_started
        .recv_timeout(Duration::from_secs(5))
        .expect("A holds resources");

    let b_id = insert_job(&executor);
    let (b_handler, b_started, b_release) = BlockingHandler::new(JobRunState::Completed);
    manager
        .register(&handle(b_id), Arc::new(b_handler), RESOURCES)
        .expect("register B");
    assert!(
        wait_until(
            || job_state(&executor, b_id) == JobRunState::Queued,
            Duration::from_secs(5)
        ),
        "B queued while waiting"
    );
    for _ in 0..10 {
        assert_eq!(
            job_state(&executor, b_id),
            JobRunState::Queued,
            "B must remain Queued while waiting for resources"
        );
        std::thread::sleep(Duration::from_millis(10));
    }

    a_release.send(()).expect("release A");
    assert!(
        wait_until(
            || b_started.recv_timeout(Duration::from_millis(10)).is_ok(),
            Duration::from_secs(5)
        ),
        "B starts after acquisition"
    );
    assert_eq!(
        job_state(&executor, b_id),
        JobRunState::Running,
        "B runs while blocked"
    );
    b_release.send(()).expect("release B");
    assert!(
        wait_until(
            || job_state(&executor, b_id) == JobRunState::Completed,
            Duration::from_secs(5)
        ),
        "B completes"
    );
    manager.shutdown();
    executor.shutdown().expect("shutdown");
}

#[test]
fn resources_are_released_after_every_terminal_execution_path() {
    for completion in [
        JobRunState::Completed,
        JobRunState::Failed,
        JobRunState::Cancelled,
    ] {
        let directory = tempfile::tempdir().expect("tempdir");
        let executor = open_executor(directory.path());
        let manager = manager(&executor);
        let a_id = insert_job(&executor);
        let (a_handler, a_started, a_release) = BlockingHandler::new(completion);
        manager
            .register(&handle(a_id), Arc::new(a_handler), RESOURCES)
            .expect("register A");
        a_started
            .recv_timeout(Duration::from_secs(5))
            .expect("A holds resources");
        a_release.send(()).expect("release A");
        assert!(
            wait_until(
                || job_state(&executor, a_id) == completion,
                Duration::from_secs(5)
            ),
            "A terminal via {completion:?}"
        );

        let b_id = insert_job(&executor);
        let (b_handler, b_invoked, _) = CountingHandler::new();
        manager
            .register(&handle(b_id), Arc::new(b_handler), RESOURCES)
            .expect("register B");
        assert!(
            wait_until(
                || job_state(&executor, b_id) == JobRunState::Completed,
                Duration::from_secs(5)
            ),
            "B proceeds after {completion:?}"
        );
        assert_eq!(b_invoked.load(Ordering::SeqCst), 1);
        manager.shutdown();
        executor.shutdown().expect("shutdown");
    }
}

#[test]
fn queued_execution_host_timeout_fails_without_executing_the_handler() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor = open_executor(directory.path());
    let manager = manager(&executor);
    let a_id = insert_job(&executor);
    let (a_handler, a_started, a_release) = BlockingHandler::new(JobRunState::Completed);
    manager
        .register(&handle(a_id), Arc::new(a_handler), RESOURCES)
        .expect("register A");
    a_started
        .recv_timeout(Duration::from_secs(5))
        .expect("A holds resources");

    let b_id = insert_job(&executor);
    let (b_handler, b_invoked, b_cleanup) = CountingHandler::new();
    manager
        .register(&handle(b_id), Arc::new(b_handler), RESOURCES)
        .expect("register B");
    assert!(wait_until(
        || job_state(&executor, b_id) == JobRunState::Queued,
        Duration::from_secs(5)
    ));

    manager.notify_execution_host_stop(b_id, BackgroundOperationStopReason::ExecutionHostTimeout);
    assert!(wait_until(
        || manager.active_len_for_tests() == 1 && job_state(&executor, b_id) == JobRunState::Failed,
        Duration::from_secs(5)
    ));
    assert_eq!(b_invoked.load(Ordering::SeqCst), 0);
    assert_eq!(b_cleanup.load(Ordering::SeqCst), 1);

    a_release.send(()).expect("release A");
    assert!(wait_until(
        || job_state(&executor, a_id) == JobRunState::Completed,
        Duration::from_secs(5)
    ));
    manager.shutdown();
    executor.shutdown().expect("shutdown");
}

#[test]
fn queued_execution_host_loss_fails_without_executing_the_handler() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor = open_executor(directory.path());
    let manager = manager(&executor);
    let a_id = insert_job(&executor);
    let (a_handler, a_started, a_release) = BlockingHandler::new(JobRunState::Completed);
    manager
        .register(&handle(a_id), Arc::new(a_handler), RESOURCES)
        .expect("register A");
    a_started
        .recv_timeout(Duration::from_secs(5))
        .expect("A holds resources");

    let b_id = insert_job(&executor);
    let (b_handler, b_invoked, b_cleanup) = CountingHandler::new();
    manager
        .register(&handle(b_id), Arc::new(b_handler), RESOURCES)
        .expect("register B");
    assert!(wait_until(
        || job_state(&executor, b_id) == JobRunState::Queued,
        Duration::from_secs(5)
    ));

    manager.notify_execution_host_stop(b_id, BackgroundOperationStopReason::ExecutionHostLost);
    assert!(wait_until(
        || job_state(&executor, b_id) == JobRunState::Failed,
        Duration::from_secs(5)
    ));
    assert!(wait_until(
        || b_cleanup.load(Ordering::SeqCst) == 1,
        Duration::from_secs(5)
    ));
    assert_eq!(b_invoked.load(Ordering::SeqCst), 0);
    assert_eq!(b_cleanup.load(Ordering::SeqCst), 1);

    a_release.send(()).expect("release A");
    assert!(wait_until(
        || job_state(&executor, a_id) == JobRunState::Completed,
        Duration::from_secs(5)
    ));
    manager.shutdown();
    executor.shutdown().expect("shutdown");
}

enum Submission {
    Proceed,
    Reject(PersistenceError),
    LoseReply,
}

/// Pause each submission before it takes a write lock. The test can inspect
/// the run and commit a cancellation between attempts.
#[derive(Clone)]
struct PausedWorker {
    factory: KernelUnitOfWorkFactory,
    pause: Arc<Mutex<Option<Receiver<Submission>>>>,
    reached: Sender<TraceId>,
}

impl UnitOfWorkFactory for PausedWorker {
    type Scope<'a> = <KernelUnitOfWorkFactory as UnitOfWorkFactory>::Scope<'a>;

    fn execute<T, F>(
        &self,
        context: &OperationContext,
        operation: F,
    ) -> Result<T, ApplicationPortError>
    where
        T: Send + 'static,
        F: for<'a> FnOnce(Self::Scope<'a>) -> Result<T, ApplicationPortError> + Send + 'static,
    {
        let pause = self.pause.lock().unwrap().take();
        if let Some(resume) = pause {
            self.reached.send(context.trace_id()).unwrap();
            let submission = resume
                .recv_timeout(Duration::from_secs(5))
                .expect("resume worker");
            *self.pause.lock().unwrap() = Some(resume);
            match submission {
                Submission::Proceed => {}
                Submission::Reject(error) => return Err(error.into()),
                Submission::LoseReply => {
                    self.factory.execute(context, operation)?;
                    return Err(PersistenceError::DatabaseLocked.into());
                }
            }
        }
        self.factory.execute(context, operation)
    }
}

#[derive(Clone)]
struct IgnoreEvents;

impl EventRecorder for IgnoreEvents {
    fn record(&self, _: ApplicationEvent) -> Result<(), EventRecordingError> {
        Ok(())
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum CancelAt {
    BeforeHostSignal,
    AfterHostSample,
    AfterTerminalCommit,
}

fn check_queued_stop(host: BackgroundOperationStopReason, cancel_at: CancelAt) {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor = open_executor(directory.path());
    let factory = KernelUnitOfWorkFactory::new(executor.clone());
    let queries = SqliteJobsQueries::new(executor.clone());
    let jobs = JobsService::new(queries.clone(), factory.clone());
    let (reached, sampled) = mpsc::channel();
    let (resume, paused) = mpsc::channel();
    let pause = Arc::new(Mutex::new(None));
    let manager = BackgroundOperationManager::new(
        PausedWorker {
            factory,
            pause: pause.clone(),
            reached,
        },
        Arc::new(EventBus::new(vec![], vec![], vec![], vec![])),
        BackgroundManagerConfig::default(),
    );
    let a_id = insert_job(&executor);
    let (a_handler, a_started, a_release) = BlockingHandler::new(JobRunState::Completed);
    manager
        .register(&handle(a_id), Arc::new(a_handler), RESOURCES)
        .expect("register A");
    a_started
        .recv_timeout(Duration::from_secs(5))
        .expect("A holds resources");

    *pause.lock().unwrap() = Some(paused);
    let b_id = insert_job(&executor);
    let (b_handler, b_invoked, b_cleanup) = CountingHandler::new();
    let b_handler = Arc::new(b_handler);
    manager
        .register(&handle(b_id), b_handler.clone(), RESOURCES)
        .expect("register B");
    assert_eq!(job_state(&executor, b_id), JobRunState::Queued);
    let cancel = || {
        jobs.cancel_job(b_id, context(), IgnoreEvents)
            .expect("cancel B")
    };
    if cancel_at == CancelAt::BeforeHostSignal {
        assert_eq!(cancel(), CancelJobResult::CancellationRequested);
    }
    manager.notify_execution_host_stop(b_id, host);
    sampled
        .recv_timeout(Duration::from_secs(5))
        .expect("B selected host stop");
    let stage = manager.execution_stage_for_tests(b_id);
    assert!(
        stage.contains("StoppedBeforeExecution")
            && stage.contains(&format!("stopReason=Some({host:?})")),
        "{stage}"
    );
    if cancel_at == CancelAt::AfterHostSample {
        assert_eq!(cancel(), CancelJobResult::CancellationRequested);
    }
    // Withhold the token notification until the worker has committed and
    // finished cleanup. Only the durable flag can influence its decision.
    resume.send(Submission::Proceed).unwrap();
    assert!(wait_until(
        || manager.active_len_for_tests() == 1,
        Duration::from_secs(5)
    ));
    let accepted = cancel_at != CancelAt::AfterTerminalCommit;
    if accepted {
        manager.notify_cancellation(b_id);
    } else {
        assert_eq!(cancel(), CancelJobResult::NoLongerCancellable);
    }
    let detail = queries.get_job(&context(), b_id).unwrap().unwrap();
    let expected = if accepted {
        JobRunState::Cancelled
    } else {
        JobRunState::Failed
    };
    let reason = if accepted {
        BackgroundOperationStopReason::CancellationRequested
    } else {
        host
    };
    assert_eq!(detail.job().cancellation_requested(), accepted);
    assert_eq!(detail.job().started_at_ms(), None);
    assert!(detail.job().terminal_at_ms().is_some());
    assert_eq!(detail.job().state(), expected, "{host:?} {cancel_at:?}");
    assert_eq!(*b_handler.reason.lock().unwrap(), Some(reason));
    assert_eq!(b_invoked.load(Ordering::SeqCst), 0);
    assert_eq!(b_cleanup.load(Ordering::SeqCst), 1);
    *pause.lock().unwrap() = None;

    a_release.send(()).expect("release A");
    assert!(wait_until(
        || job_state(&executor, a_id) == JobRunState::Completed,
        Duration::from_secs(5)
    ));
    let c_id = insert_job(&executor);
    let (c_handler, c_invoked, _) = CountingHandler::new();
    manager
        .register(&handle(c_id), Arc::new(c_handler), RESOURCES)
        .expect("register C");
    assert!(wait_until(
        || manager.active_len_for_tests() == 0,
        Duration::from_secs(5)
    ));
    assert_eq!(job_state(&executor, c_id), JobRunState::Completed);
    assert_eq!(c_invoked.load(Ordering::SeqCst), 1);
    assert_eq!(manager.pending_len_for_tests(), 0);
    assert!(manager.shutdown());
    executor.shutdown().expect("shutdown");
}

#[test]
fn accepted_cancellation_wins_when_host_stop_already_exists() {
    for host in [
        BackgroundOperationStopReason::ExecutionHostLost,
        BackgroundOperationStopReason::ExecutionHostTimeout,
    ] {
        check_queued_stop(host, CancelAt::AfterHostSample);
        check_queued_stop(host, CancelAt::BeforeHostSignal);
    }
}

#[test]
fn committed_host_failure_rejects_late_cancellation() {
    for host in [
        BackgroundOperationStopReason::ExecutionHostLost,
        BackgroundOperationStopReason::ExecutionHostTimeout,
    ] {
        check_queued_stop(host, CancelAt::AfterTerminalCommit);
    }
}

#[test]
fn queued_finish_retries_a_lock_and_rechecks_durable_cancellation() {
    check_finish_failure(FinishCase::Recovered);
}

#[test]
fn exhausted_queued_finish_leaves_the_job_for_startup() {
    check_finish_failure(FinishCase::Exhausted);
}

#[test]
fn shutdown_suppresses_queued_finish_retry_and_drains_the_worker() {
    check_finish_failure(FinishCase::Shutdown);
}

#[test]
fn permanent_and_uncertain_queued_finishes_are_never_replayed() {
    check_finish_failure(FinishCase::Permanent);
    check_finish_failure(FinishCase::LostReply);
}

#[test]
fn startup_recovers_a_running_scan_after_losing_the_cancellation_reply() {
    check_finish_failure(FinishCase::LostCancellationReply);
}

#[test]
fn startup_preserves_shutdown_cancellation_after_a_lost_terminal_reply() {
    check_finish_failure(FinishCase::LostShutdownReply);
}

struct StateChanges(Sender<JobRunId>);

impl argus_application::JobsSubscriber for StateChanges {
    fn job_state_changed(
        &self,
        event: argus_application::JobStateChanged,
    ) -> Result<(), argus_application::EventSubscriberError> {
        self.0.send(event.job_run_id).unwrap();
        Ok(())
    }

    fn job_progress_changed(
        &self,
        _: argus_application::JobProgressChanged,
    ) -> Result<(), argus_application::EventSubscriberError> {
        panic!("a queued stop cannot report progress")
    }
}

#[derive(Clone, Copy)]
enum FinishCase {
    Recovered,
    Exhausted,
    Shutdown,
    Permanent,
    LostReply,
    LostCancellationReply,
    LostShutdownReply,
}

impl FinishCase {
    fn first_submission(self, executor: &SqliteDatabaseExecutor) -> Submission {
        match self {
            Self::Permanent => {
                // Fail inside a real transaction to exercise explicit rollback.
                executor
                    .execute(&context(), |mut scope| {
                        scope.execute_batch_for_tests(
                            "CREATE TEMP TRIGGER reject_finish BEFORE UPDATE OF state ON job_run
                         BEGIN SELECT RAISE(ABORT, 'synthetic constraint'); END;",
                        )?;
                        scope.commit()
                    })
                    .unwrap();
                Submission::Proceed
            }
            Self::LostReply | Self::LostCancellationReply | Self::LostShutdownReply => {
                Submission::LoseReply
            }
            _ => Submission::Reject(PersistenceError::DatabaseLocked),
        }
    }

    fn expected_failure(self) -> Option<QueuedStopFailure> {
        use PersistenceError::{ConstraintViolation, DatabaseLocked};
        use QueuedStopFailure::{OutcomeUnknown, Uncommitted};
        match self {
            Self::Recovered => None,
            Self::Exhausted | Self::Shutdown => Some(Uncommitted(DatabaseLocked.into())),
            Self::Permanent => Some(Uncommitted(ConstraintViolation.into())),
            Self::LostReply | Self::LostCancellationReply | Self::LostShutdownReply => {
                Some(OutcomeUnknown(DatabaseLocked.into()))
            }
        }
    }
}

fn add_running_scan(executor: &SqliteDatabaseExecutor, id: JobRunId) -> LibraryRootId {
    executor
        .execute(&context(), move |mut scope| {
            let source = scope.library_source().ensure_local_filesystem_source()?;
            let locator = RootLocator::from_provider("/library/A".to_owned());
            let root = scope.library_roots().insert(NewLibraryRoot::new(
                source,
                locator.clone(),
                "A".to_owned(),
                "/library/A".to_owned(),
                LibraryRootAvailability::Available,
                1,
            ))?;
            scope.scan_runs().insert(NewScanRun::new(
                id,
                root,
                locator,
                "A",
                "/library/A",
                1,
                1,
                1,
            ))?;
            scope.commit()?;
            Ok(root)
        })
        .unwrap()
}

fn has_active_scan(executor: &SqliteDatabaseExecutor, root: LibraryRootId) -> bool {
    executor
        .execute(&context(), move |mut scope| {
            let active = scope.scan_runs().find_active_ownership(root)?.is_some();
            scope.rollback()?;
            Ok(active)
        })
        .unwrap()
}

fn check_finish_failure(case: FinishCase) {
    use FinishCase::*;
    let directory = tempfile::tempdir().unwrap();
    let executor = open_executor(directory.path());
    let factory = KernelUnitOfWorkFactory::new(executor.clone());
    let queries = SqliteJobsQueries::new(executor.clone());
    let jobs = JobsService::new(queries.clone(), factory.clone());
    let (reached, attempts) = mpsc::channel();
    let (resume, paused) = mpsc::channel();
    let (events, changes) = mpsc::channel();
    let manager = BackgroundOperationManager::new(
        PausedWorker {
            factory,
            pause: Arc::new(Mutex::new(Some(paused))),
            reached,
        },
        Arc::new(EventBus::new(
            vec![],
            vec![],
            vec![Box::new(StateChanges(events))],
            vec![],
        )),
        // No resource can be acquired, so only the stopped worker can submit.
        BackgroundManagerConfig {
            capacities: Default::default(),
            ..Default::default()
        },
    );
    let id = insert_job(&executor);
    let root = matches!(
        case,
        Exhausted | Shutdown | LostReply | LostCancellationReply | LostShutdownReply
    )
    .then(|| add_running_scan(&executor, id));
    let (handler, invoked, cleanup) = CountingHandler::new();
    let handler = Arc::new(handler);
    manager
        .register(&handle(id), handler.clone(), RESOURCES)
        .unwrap();
    let timeout = Duration::from_secs(5);
    let start_shutdown = || {
        let draining = manager.clone();
        std::thread::spawn(move || draining.shutdown())
    };
    let mut shutdown = None;
    if matches!(case, LostShutdownReply) {
        // Shutdown alone stops the queued worker. No user cancellation was requested.
        shutdown = Some(start_shutdown());
    } else {
        manager.notify_execution_host_stop(id, BackgroundOperationStopReason::ExecutionHostLost);
    }
    let trace = attempts.recv_timeout(timeout).unwrap();
    if matches!(case, Shutdown) {
        shutdown = Some(start_shutdown());
        assert!(wait_until(
            || manager
                .execution_stage_for_tests(id)
                .contains("CancellationRequested"),
            timeout
        ));
    }
    let retried = matches!(case, Recovered | Exhausted);
    let recovered = matches!(case, Recovered);
    // For user cancellation, withhold notification so only the durable flag
    // can override the host stop the worker already sampled.
    let cancel = || {
        assert_eq!(
            jobs.cancel_job(id, context(), IgnoreEvents).unwrap(),
            CancelJobResult::CancellationRequested
        );
    };
    if matches!(case, LostCancellationReply) {
        cancel();
    }
    resume.send(case.first_submission(&executor)).unwrap();
    if retried {
        assert_eq!(
            attempts.recv_timeout(timeout).expect("retry submission"),
            trace
        );
        assert_eq!(manager.active_len_for_tests(), 1);
        assert_eq!(job_state(&executor, id), JobRunState::Queued);
        assert_eq!(cleanup.load(Ordering::SeqCst), 0);
        assert!(changes.try_recv().is_err());
        cancel();
        resume
            .send(if recovered {
                Submission::Proceed
            } else {
                Submission::Reject(PersistenceError::DatabaseLocked)
            })
            .unwrap();
    }
    assert!(wait_until(
        || manager.active_len_for_tests() == 0 || attempts.try_recv().is_ok(),
        timeout
    ));
    assert_eq!(manager.active_len_for_tests(), 0, "unexpected replay");
    if let Some(thread) = shutdown {
        assert!(thread.join().unwrap(), "worker did not drain");
    }
    assert_eq!(
        manager.last_unresolved_queued_stop(),
        case.expected_failure().map(|failure| UnresolvedQueuedStop {
            job_run_id: id,
            trace_id: trace,
            attempts: if retried { 2 } else { 1 },
            failure,
        })
    );
    assert_eq!(invoked.load(Ordering::SeqCst), 0);
    assert_eq!(cleanup.load(Ordering::SeqCst), usize::from(recovered));
    assert_eq!(
        *handler.reason.lock().unwrap(),
        recovered.then_some(BackgroundOperationStopReason::CancellationRequested)
    );
    assert_eq!(changes.try_recv().ok(), recovered.then_some(id));
    assert!(changes.try_recv().is_err());
    let expected = match case {
        Recovered | LostCancellationReply | LostShutdownReply => JobRunState::Cancelled,
        LostReply => JobRunState::Failed,
        _ => JobRunState::Queued,
    };
    let detail = queries.get_job(&context(), id).unwrap().unwrap();
    assert_eq!(detail.job().state(), expected);
    assert_eq!(detail.job().started_at_ms(), None);
    assert_eq!(
        detail.job().terminal_at_ms().is_some(),
        expected.is_terminal()
    );
    assert_eq!(
        detail.job().cancellation_requested(),
        retried || matches!(case, LostCancellationReply)
    );
    assert!(manager.shutdown());
    if let Some(root) = root {
        assert!(has_active_scan(&executor, root));
    }
    executor.shutdown().unwrap();
    if let Some(root) = root {
        check_restart(directory.path(), detail.job(), root, case);
    }
}

fn check_restart(
    directory: &std::path::Path,
    before: &JobRunProjection,
    root: LibraryRootId,
    case: FinishCase,
) {
    let id = before.job_run_id();
    let replacement = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
        directory.to_owned(),
    ));
    replacement.initialize().unwrap();
    use FinishCase::*;
    let (parent, child, scan) = match case {
        Exhausted | LostCancellationReply | LostShutdownReply => (
            JobRunState::Cancelled,
            ScanRunStatus::Cancelled,
            LibraryRootLastScanStatus::Cancelled,
        ),
        Shutdown => (
            JobRunState::Abandoned,
            ScanRunStatus::Abandoned,
            LibraryRootLastScanStatus::Abandoned,
        ),
        LostReply => (
            JobRunState::Failed,
            ScanRunStatus::Abandoned,
            LibraryRootLastScanStatus::Abandoned,
        ),
        Recovered | Permanent => unreachable!("no scan fixture"),
    };
    let detail = replacement.get_job(id).unwrap();
    assert_eq!(detail.job().state(), parent);
    if before.state().is_terminal() {
        assert_eq!(detail.job().state(), before.state());
        assert_eq!(detail.job().terminal_at_ms(), before.terminal_at_ms());
    }
    assert_eq!(
        detail.job().cancellation_requested(),
        before.cancellation_requested()
    );
    let OperationDetail::LibraryScan(operation) = detail.operation_detail() else {
        panic!("expected library scan");
    };
    assert_eq!(operation.scan_runs().len(), 1);
    assert_eq!(operation.scan_runs()[0].status(), child);
    assert_eq!(
        replacement
            .get_library_root(root)
            .unwrap()
            .last_scan()
            .unwrap()
            .status(),
        scan
    );
    replacement.general_shutdown().unwrap();
    let reopened = open_executor(directory);
    assert!(!has_active_scan(&reopened, root));
    reopened.shutdown().unwrap();
}

#[test]
fn host_stop_for_unknown_run_is_an_idempotent_no_op() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor = open_executor(directory.path());
    let manager = manager(&executor);
    let job_run_id = insert_job(&executor);
    let (handler, started, release) = BlockingHandler::new(JobRunState::Completed);
    manager
        .register(&handle(job_run_id), Arc::new(handler), RESOURCES)
        .expect("register run");
    started
        .recv_timeout(Duration::from_secs(5))
        .expect("run starts");

    let unknown_id = insert_job(&executor);
    manager.notify_execution_host_stop(
        unknown_id,
        BackgroundOperationStopReason::ExecutionHostTimeout,
    );
    release.send(()).expect("release run");
    assert!(wait_until(
        || job_state(&executor, job_run_id) == JobRunState::Completed,
        Duration::from_secs(5)
    ));
    manager.shutdown();
    executor.shutdown().expect("shutdown");
}

#[test]
fn registration_removes_the_run_when_worker_spawn_fails() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor = open_executor(directory.path());
    let manager = manager(&executor);
    manager.fail_next_spawn_for_tests();
    let job_run_id = insert_job(&executor);
    let (handler, _, _) = CountingHandler::new();
    let result = manager.register(&handle(job_run_id), Arc::new(handler), RESOURCES);
    assert!(
        result.is_err(),
        "spawn failure surfaces as a registration failure"
    );
    assert_eq!(
        manager.active_len_for_tests(),
        0,
        "no orphan in-memory ownership"
    );
    assert_eq!(manager.pending_len_for_tests(), 0, "no stale pending entry");
    manager.shutdown();
    executor.shutdown().expect("shutdown");
}
