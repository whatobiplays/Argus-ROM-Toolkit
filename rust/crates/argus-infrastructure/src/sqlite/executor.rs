//! Bounded one-worker SQLite executor.

use std::any::Any;
use std::path::{Path, PathBuf};
#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
use std::sync::Condvar;
#[cfg(feature = "observer-measurement")]
use std::sync::Weak;
#[cfg(feature = "observer-measurement")]
use std::sync::atomic::AtomicU8;
#[cfg(any(
    test,
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
use std::sync::atomic::AtomicU64;
#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
use std::sync::atomic::AtomicUsize;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, SyncSender};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle, ThreadId};
#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
use std::time::Duration;
#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
use std::time::Instant;

use argus_application::{
    ApplicationPortError, OperationContext, PersistenceError, UnitOfWorkFactory,
};
#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
use rusqlite::InterruptHandle;
#[cfg(feature = "test-support")]
use rusqlite::trace::{TraceEvent, TraceEventCodes};
use rusqlite::{Connection, OpenFlags};

use super::connection::SqliteConnection;
use super::errors::{SqliteExecutorError, SqliteOperationError, operation_error};
use super::migrations::{MigrationRegistry, MigrationSummary, apply_migrations};
use super::unit_of_work::SqliteUnitOfWork;

/// Default bounded queue capacity for the database worker.
pub const DEFAULT_QUEUE_CAPACITY: usize = 32;

#[cfg(test)]
static OBSERVER_SNAPSHOT_DIAGNOSTICS_ENABLED: AtomicBool = AtomicBool::new(false);
#[cfg(test)]
static OBSERVER_SNAPSHOT_BEGIN_NS: AtomicU64 = AtomicU64::new(0);
#[cfg(test)]
static OBSERVER_SNAPSHOT_BEGIN_COUNT: AtomicU64 = AtomicU64::new(0);

#[cfg(test)]
pub(crate) fn reset_observer_snapshot_diagnostics() {
    OBSERVER_SNAPSHOT_BEGIN_NS.store(0, Ordering::Relaxed);
    OBSERVER_SNAPSHOT_BEGIN_COUNT.store(0, Ordering::Relaxed);
    OBSERVER_SNAPSHOT_DIAGNOSTICS_ENABLED.store(true, Ordering::Release);
}

#[cfg(all(test, feature = "observer-measurement"))]
mod measurement_gate_deadline_tests {
    use super::*;

    fn wait_until_gate_is_waiting(handle: &ObserverCancellationHandle) {
        let deadline = Instant::now() + Duration::from_secs(1);
        while !handle.measurement_phase_gate_waiting() {
            assert!(
                Instant::now() < deadline,
                "measurement phase gate did not start"
            );
            thread::yield_now();
        }
    }

    #[test]
    fn measurement_phase_gate_excludes_only_the_worker_unit_deadline() {
        let unit_deadline_handle = ObserverCancellationHandle::with_measurement_cancel_phase(Some(
            ObserverMeasurementPhase::Sql,
        ));
        let unit_started_at = Instant::now();
        let initial_unit_deadline = unit_started_at + Duration::from_millis(150);
        unit_deadline_handle.mark_measurement_phase(ObserverMeasurementPhase::Sql);
        *unit_deadline_handle
            .unit_deadline
            .lock()
            .expect("unit deadline lock") = Some(initial_unit_deadline);

        let gate_handle = unit_deadline_handle.clone();
        let gate = thread::spawn(move || {
            gate_handle.wait_for_measurement_phase_gate(ObserverMeasurementPhase::Sql)
        });
        wait_until_gate_is_waiting(&unit_deadline_handle);
        let gate_observed_at = Instant::now();
        thread::sleep(Duration::from_millis(200));
        let unit_expired_during_gate = unit_deadline_handle.is_cancelled();
        let gate_release_requested_at = Instant::now();
        unit_deadline_handle.release_measurement_phase_gate();
        let gate_cancelled = gate.join().expect("measurement phase gate thread");
        let adjusted_unit_deadline = unit_deadline_handle
            .unit_deadline
            .lock()
            .expect("unit deadline lock")
            .expect("unit deadline remains active");

        assert!(
            !unit_expired_during_gate,
            "synthetic phase coordination must not consume the worker unit budget"
        );
        assert!(!gate_cancelled, "releasing the gate is not cancellation");
        assert!(
            adjusted_unit_deadline
                >= initial_unit_deadline
                    + gate_release_requested_at.duration_since(gate_observed_at),
            "the worker deadline includes the elapsed phase gate"
        );
        assert!(
            adjusted_unit_deadline > initial_unit_deadline,
            "the worker retains useful time after phase coordination"
        );

        let request_deadline_handle = ObserverCancellationHandle::with_measurement_cancel_phase(
            Some(ObserverMeasurementPhase::Sql),
        );
        request_deadline_handle.mark_measurement_phase(ObserverMeasurementPhase::Sql);
        *request_deadline_handle
            .deadline
            .lock()
            .expect("request deadline lock") = Some(Instant::now() + Duration::from_secs(60));

        let gate_handle = request_deadline_handle.clone();
        let gate = thread::spawn(move || {
            gate_handle.wait_for_measurement_phase_gate(ObserverMeasurementPhase::Sql)
        });
        wait_until_gate_is_waiting(&request_deadline_handle);
        *request_deadline_handle
            .deadline
            .lock()
            .expect("request deadline lock") = Some(Instant::now() - Duration::from_secs(1));
        let request_expired_during_gate = request_deadline_handle.is_cancelled();
        request_deadline_handle.release_measurement_phase_gate();
        let gate_cancelled = gate.join().expect("request-deadline gate thread");

        assert!(
            request_expired_during_gate,
            "the request deadline remains active during the measurement gate"
        );
        assert!(
            gate_cancelled,
            "request expiration cancels the measurement gate"
        );
    }
}

#[cfg(test)]
pub(crate) fn stop_observer_snapshot_diagnostics() -> (u64, u64) {
    OBSERVER_SNAPSHOT_DIAGNOSTICS_ENABLED.store(false, Ordering::Release);
    (
        OBSERVER_SNAPSHOT_BEGIN_NS.load(Ordering::Relaxed),
        OBSERVER_SNAPSHOT_BEGIN_COUNT.load(Ordering::Relaxed),
    )
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
const NORMAL_BUSY_TIMEOUT: Duration = Duration::from_millis(5_000);
#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
const OBSERVER_UNIT_USEFUL_WORK: Duration = Duration::from_millis(150);
#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
const OBSERVER_UNIT_CLEANUP: Duration = Duration::from_millis(50);
#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
const DEFAULT_OBSERVER_REQUEST_TIMEOUT: Duration = Duration::from_secs(64);
#[cfg(feature = "observer-measurement")]
const CANCELLATION_PHASE_GATE_TIMEOUT: Duration = Duration::from_secs(30);
#[cfg(any(
    feature = "observer-measurement",
    feature = "test-support",
    feature = "observer-v1"
))]
const CANCELLATION_PHASE_GATE_POLL_INTERVAL: Duration = Duration::from_millis(5);

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
static NEXT_OBSERVER_RUNTIME_GENERATION: AtomicU64 = AtomicU64::new(1);

type JobResult = Result<Box<dyn Any + Send>, SqliteExecutorError>;
type Job = Box<dyn FnOnce(&mut Connection, OperationContext) -> JobResult + Send + 'static>;

struct WorkItem {
    context: OperationContext,
    job: Job,
    response: mpsc::Sender<JobResult>,
    #[cfg(feature = "observer-measurement")]
    measurement_timing: Option<Arc<MeasurementWorkTiming>>,
}

/// Monotonic boundaries captured for one ordinary SQLite work item.
#[cfg(feature = "observer-measurement")]
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub struct MeasurementWorkTimingSnapshot {
    /// Time the work item entered executor submission.
    pub submitted_ns: Option<u64>,
    /// Time the bounded queue accepted the work item.
    pub admitted_ns: Option<u64>,
    /// Time the SQLite worker began executing the item.
    pub worker_started_ns: Option<u64>,
    /// Time the SQLite worker completed the item.
    pub worker_terminal_ns: Option<u64>,
    /// Time the runtime API call returned to its caller.
    pub api_terminal_ns: Option<u64>,
}

#[cfg(feature = "observer-measurement")]
struct MeasurementWorkTiming {
    origin: Instant,
    expected_executor: Weak<SharedExecutor>,
    claimed: AtomicBool,
    submitted_ns: AtomicU64,
    admitted_ns: AtomicU64,
    worker_started_ns: AtomicU64,
    worker_terminal_ns: AtomicU64,
    api_terminal_ns: AtomicU64,
}

#[cfg(feature = "observer-measurement")]
impl MeasurementWorkTiming {
    fn new(expected_executor: Weak<SharedExecutor>) -> Self {
        Self {
            origin: Instant::now(),
            expected_executor,
            claimed: AtomicBool::new(false),
            submitted_ns: AtomicU64::new(0),
            admitted_ns: AtomicU64::new(0),
            worker_started_ns: AtomicU64::new(0),
            worker_terminal_ns: AtomicU64::new(0),
            api_terminal_ns: AtomicU64::new(0),
        }
    }

    fn mark(&self, field: &AtomicU64) {
        let elapsed = u64::try_from(self.origin.elapsed().as_nanos()).unwrap_or(u64::MAX);
        field.store(elapsed.saturating_add(1), Ordering::Relaxed);
    }

    fn mark_if_unset(&self, field: &AtomicU64) {
        let elapsed = u64::try_from(self.origin.elapsed().as_nanos()).unwrap_or(u64::MAX);
        let _ = field.compare_exchange(
            0,
            elapsed.saturating_add(1),
            Ordering::Relaxed,
            Ordering::Relaxed,
        );
    }

    fn snapshot(&self) -> MeasurementWorkTimingSnapshot {
        fn read(field: &AtomicU64) -> Option<u64> {
            match field.load(Ordering::Relaxed) {
                0 => None,
                value => Some(value),
            }
        }

        MeasurementWorkTimingSnapshot {
            submitted_ns: read(&self.submitted_ns),
            admitted_ns: read(&self.admitted_ns),
            worker_started_ns: read(&self.worker_started_ns),
            worker_terminal_ns: read(&self.worker_terminal_ns),
            api_terminal_ns: read(&self.api_terminal_ns),
        }
    }
}

#[cfg(feature = "observer-measurement")]
thread_local! {
    static ACTIVE_MEASUREMENT_TIMING: std::cell::RefCell<Option<Arc<MeasurementWorkTiming>>> =
        const { std::cell::RefCell::new(None) };
}

#[cfg(feature = "observer-measurement")]
struct MeasurementTimingRestore(Option<Arc<MeasurementWorkTiming>>);

#[cfg(feature = "observer-measurement")]
impl Drop for MeasurementTimingRestore {
    fn drop(&mut self) {
        ACTIVE_MEASUREMENT_TIMING.with(|active| {
            active.replace(self.0.take());
        });
    }
}

#[cfg(feature = "observer-measurement")]
fn active_measurement_timing(shared: &Arc<SharedExecutor>) -> Option<Arc<MeasurementWorkTiming>> {
    ACTIVE_MEASUREMENT_TIMING.with(|active| {
        let timing = active.borrow().as_ref().cloned()?;
        let expected = timing.expected_executor.upgrade()?;
        Arc::ptr_eq(&expected, shared)
            .then_some(timing)
            .filter(|timing| {
                timing
                    .claimed
                    .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
                    .is_ok()
            })
    })
}

enum Command {
    Work(WorkItem),
}

struct ExecutorState {
    sender: Option<SyncSender<Command>>,
    join: Option<JoinHandle<()>>,
    cleanup_owner: Option<JoinHandle<Result<(), SqliteExecutorError>>>,
    worker_id: Option<ThreadId>,
    shutdown_progress: ShutdownProgress,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum ShutdownProgress {
    Open,
    InProgress,
    AwaitingWorker,
    CleanupOwner,
    Complete,
    Failed,
}

enum ShutdownAction {
    Start,
    ResumeWorker,
    ReapCleanupOwner(JoinHandle<Result<(), SqliteExecutorError>>),
}

fn shutdown_incomplete_error() -> SqliteExecutorError {
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    {
        SqliteExecutorError::ObserverCleanupIncomplete
    }
    #[cfg(not(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    )))]
    {
        SqliteExecutorError::Shutdown
    }
}

struct SharedExecutor {
    state: Mutex<ExecutorState>,
    /// Counts public executor handles without counting worker-owned references.
    public_executor_handles: std::sync::atomic::AtomicUsize,
    /// Serializes admission with shutdown. The lock is held through the
    /// bounded send so every admitted item is either accepted and drained or
    /// rejected before shutdown closes admission.
    admission: Mutex<()>,
    closed: AtomicBool,
    poisoned: AtomicBool,
    disconnected: AtomicBool,
    #[cfg(feature = "test-support")]
    attempted: std::sync::atomic::AtomicUsize,
    #[cfg(feature = "test-support")]
    accepted: std::sync::atomic::AtomicUsize,
    /// Tracks ordinary work waiting for or running on the worker.
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    ordinary_in_flight: AtomicUsize,
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    observer_in_flight: AtomicBool,
    /// Reserves the next queue slot for the admitted request's first observer unit.
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    observer_first_unit_pending: AtomicBool,
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    observer_schedule_generation: Mutex<u64>,
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    observer_schedule_changed: Condvar,
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    observer_read_lifecycle: Arc<ObserverReadLifecycle>,
    #[cfg(feature = "test-support")]
    test_progress: Mutex<()>,
    #[cfg(feature = "test-support")]
    test_progress_notify: Condvar,
    #[cfg(test)]
    fail_cleanup_owner_spawn_for_test: AtomicBool,
    #[cfg(test)]
    panic_after_worker_job_for_test: AtomicBool,
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
struct ObserverReadLifecycle {
    path: PathBuf,
    runtime_generation: u64,
    state: Mutex<ObserverReadLifecycleState>,
    changed: Condvar,
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
struct ObserverReadLifecycleState {
    shutting_down: bool,
    active: bool,
    cancellation: Option<ObserverCancellationHandle>,
    database_identity: Option<RuntimeDatabaseIdentity>,
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
#[derive(Clone, Debug, Eq, PartialEq)]
struct RuntimeDatabaseIdentity {
    canonical_path: PathBuf,
    file: DatabaseFileIdentity,
    schema_version: i64,
    user_version: i64,
    runtime_generation: u64,
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
#[derive(Clone, Debug, Eq, PartialEq)]
struct DatabaseFileIdentity {
    #[cfg(unix)]
    device: u64,
    #[cfg(unix)]
    inode: u64,
    #[cfg(windows)]
    volume_serial_number: u64,
    #[cfg(windows)]
    file_id: [u8; 16],
    #[cfg(not(any(unix, windows)))]
    length: u64,
    #[cfg(not(any(unix, windows)))]
    modified: Option<std::time::SystemTime>,
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
struct ObserverReadLeaseGuard {
    lifecycle: Arc<ObserverReadLifecycle>,
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
impl ObserverReadLifecycle {
    fn acquire(self: &Arc<Self>) -> Result<ObserverReadLeaseGuard, SqliteExecutorError> {
        let mut state = self
            .state
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        if state.shutting_down {
            return Err(SqliteExecutorError::Shutdown);
        }
        if state.active {
            return Err(SqliteExecutorError::ObserverBusy);
        }
        state.active = true;
        Ok(ObserverReadLeaseGuard {
            lifecycle: Arc::clone(self),
        })
    }

    fn register_cancellation(
        &self,
        cancellation: ObserverCancellationHandle,
    ) -> Result<(), SqliteExecutorError> {
        let should_cancel = {
            let mut state = self
                .state
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            if state.shutting_down {
                true
            } else {
                state.cancellation = Some(cancellation.clone());
                false
            }
        };
        if should_cancel {
            let _ = cancellation.cancel();
            Err(SqliteExecutorError::Shutdown)
        } else {
            Ok(())
        }
    }

    fn expected_database_identity(&self) -> Result<RuntimeDatabaseIdentity, SqliteExecutorError> {
        let state = self
            .state
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        if state.shutting_down {
            return Err(SqliteExecutorError::Shutdown);
        }
        let identity = state
            .database_identity
            .clone()
            .ok_or(SqliteExecutorError::DatabaseOpenFailed)?;
        if identity.runtime_generation != self.runtime_generation {
            return Err(SqliteExecutorError::DatabaseOpenFailed);
        }
        Ok(identity)
    }

    #[cfg(any(test, feature = "test-support", feature = "observer-measurement"))]
    fn acknowledge_measurement_fixture_schema_change(
        &self,
        schema_version_before_fixture_marker: i64,
        observed: &RuntimeDatabaseIdentity,
    ) -> Result<(), SqliteExecutorError> {
        let mut state = self
            .state
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        if state.shutting_down {
            return Err(SqliteExecutorError::Shutdown);
        }
        let current = state
            .database_identity
            .as_ref()
            .ok_or(SqliteExecutorError::DatabaseOpenFailed)?;
        if current.runtime_generation != self.runtime_generation
            || observed.runtime_generation != self.runtime_generation
            || current.canonical_path != observed.canonical_path
            || current.file != observed.file
            || current.user_version != observed.user_version
            || current.schema_version != schema_version_before_fixture_marker
        {
            return Err(SqliteExecutorError::DatabaseOpenFailed);
        }
        if observed.schema_version == schema_version_before_fixture_marker {
            return Ok(());
        }
        if schema_version_before_fixture_marker.checked_add(1) != Some(observed.schema_version)
            || state.active
        {
            return Err(SqliteExecutorError::DatabaseOpenFailed);
        }
        state
            .database_identity
            .as_mut()
            .expect("identity was checked above")
            .schema_version = observed.schema_version;
        Ok(())
    }

    fn is_shutting_down(&self) -> Result<bool, SqliteExecutorError> {
        self.state
            .lock()
            .map(|state| state.shutting_down)
            .map_err(|_| SqliteExecutorError::Internal)
    }

    fn cancel_and_wait_for_release(&self) -> Result<(), SqliteExecutorError> {
        let cancellation = {
            let mut state = self
                .state
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            state.shutting_down = true;
            state.cancellation.clone()
        };
        if let Some(cancellation) = cancellation {
            let _ = cancellation.cancel();
        }

        let deadline = Instant::now() + Duration::from_secs(2);
        let mut state = self
            .state
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        while state.active {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Err(SqliteExecutorError::ObserverCleanupIncomplete);
            }
            let (next, result) = self
                .changed
                .wait_timeout(state, remaining)
                .map_err(|_| SqliteExecutorError::Internal)?;
            state = next;
            if result.timed_out() && state.active {
                return Err(SqliteExecutorError::ObserverCleanupIncomplete);
            }
        }
        Ok(())
    }

    /// Waits until the scoped reader releases its lifecycle lease.
    fn wait_until_released(&self) {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        while state.active {
            state = self
                .changed
                .wait(state)
                .unwrap_or_else(std::sync::PoisonError::into_inner);
        }
    }
}

/// Waits for an operation-scoped observer reader before retiring the worker.
fn wait_for_scoped_reader_release(shared: &SharedExecutor) {
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    shared.observer_read_lifecycle.wait_until_released();

    #[cfg(not(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    )))]
    let _ = shared;
}

fn spawn_shutdown_cleanup_owner(
    shared: Arc<SharedExecutor>,
    worker: JoinHandle<()>,
) -> Result<JoinHandle<Result<(), SqliteExecutorError>>, JoinHandle<()>> {
    #[cfg(test)]
    if shared
        .fail_cleanup_owner_spawn_for_test
        .swap(false, Ordering::AcqRel)
    {
        return Err(worker);
    }

    let worker_slot = Arc::new(Mutex::new(Some(worker)));
    let worker_slot_for_cleanup = Arc::clone(&worker_slot);
    let shared_for_cleanup = Arc::clone(&shared);
    match thread::Builder::new()
        .name("argus-sqlite-shutdown-cleanup".into())
        .spawn(move || {
            wait_for_scoped_reader_release(&shared_for_cleanup);
            let worker = worker_slot_for_cleanup
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner)
                .take();
            worker.map_or(Ok(()), |worker| {
                worker.join().map_err(|_| SqliteExecutorError::Internal)
            })
        }) {
        Ok(cleanup_owner) => Ok(cleanup_owner),
        Err(_) => Err(worker_slot
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .take()
            .expect("failed cleanup-owner spawn retains the worker handle")),
    }
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
fn database_file_identity(path: &Path) -> Result<DatabaseFileIdentity, SqliteExecutorError> {
    #[cfg(windows)]
    {
        windows_database_file_identity(path)
    }
    #[cfg(not(windows))]
    {
        let metadata =
            std::fs::metadata(path).map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            Ok(DatabaseFileIdentity {
                device: metadata.dev(),
                inode: metadata.ino(),
            })
        }
        #[cfg(not(unix))]
        {
            Ok(DatabaseFileIdentity {
                length: metadata.len(),
                modified: metadata.modified().ok(),
            })
        }
    }
}

#[cfg(any(
    test,
    all(
        windows,
        any(
            feature = "test-support",
            feature = "observer-measurement",
            feature = "observer-v1"
        )
    )
))]
/// Returns false when Windows cannot provide a unique 128-bit file ID.
fn windows_file_id_is_usable(file_id: &[u8; 16]) -> bool {
    file_id != &[0; 16] && file_id != &[u8::MAX; 16]
}

#[cfg(all(
    windows,
    any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    )
))]
#[allow(unsafe_code)]
fn windows_database_file_identity(
    path: &Path,
) -> Result<DatabaseFileIdentity, SqliteExecutorError> {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::Storage::FileSystem::{
        FILE_ID_INFO, FileIdInfo, GetFileInformationByHandleEx,
    };

    let file = std::fs::File::open(path).map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    let mut information = FILE_ID_INFO::default();
    let information_size = u32::try_from(std::mem::size_of::<FILE_ID_INFO>())
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;

    // SAFETY: the owned file handle stays open, and `information` is a writable
    // FILE_ID_INFO buffer whose size is passed to the Windows API.
    let succeeded = unsafe {
        GetFileInformationByHandleEx(
            file.as_raw_handle(),
            FileIdInfo,
            (&mut information as *mut FILE_ID_INFO).cast(),
            information_size,
        )
    };
    if succeeded == 0 || !windows_file_id_is_usable(&information.FileId.Identifier) {
        return Err(SqliteExecutorError::DatabaseOpenFailed);
    }

    Ok(DatabaseFileIdentity {
        volume_serial_number: information.VolumeSerialNumber,
        file_id: information.FileId.Identifier,
    })
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
fn capture_runtime_database_identity(
    path: &Path,
    connection: &Connection,
    runtime_generation: u64,
) -> Result<RuntimeDatabaseIdentity, SqliteExecutorError> {
    let canonical_path =
        std::fs::canonicalize(path).map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    let file = database_file_identity(&canonical_path)?;
    let schema_version = connection
        .query_row("PRAGMA schema_version", [], |row| row.get(0))
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    let user_version = connection
        .query_row("PRAGMA user_version", [], |row| row.get(0))
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    Ok(RuntimeDatabaseIdentity {
        canonical_path,
        file,
        schema_version,
        user_version,
        runtime_generation,
    })
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
fn runtime_database_path_matches(
    lifecycle: &ObserverReadLifecycle,
    expected: &RuntimeDatabaseIdentity,
) -> Result<(), SqliteExecutorError> {
    if lifecycle.expected_database_identity()? != *expected {
        return Err(SqliteExecutorError::DatabaseOpenFailed);
    }
    let current_path = std::fs::canonicalize(&lifecycle.path)
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    if current_path != expected.canonical_path
        || database_file_identity(&current_path)? != expected.file
    {
        return Err(SqliteExecutorError::DatabaseOpenFailed);
    }
    Ok(())
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
fn main_database_path(connection: &Connection) -> Result<PathBuf, SqliteExecutorError> {
    let mut statement = connection
        .prepare("PRAGMA database_list")
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    let rows = statement
        .query_map([], |row| {
            Ok((row.get::<_, String>(1)?, row.get::<_, String>(2)?))
        })
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    for row in rows {
        let (name, path) = row.map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        if name == "main" && !path.is_empty() {
            return Ok(PathBuf::from(path));
        }
    }
    Err(SqliteExecutorError::DatabaseOpenFailed)
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
fn verify_runtime_database_identity(
    connection: &Connection,
    lifecycle: &ObserverReadLifecycle,
    expected: &RuntimeDatabaseIdentity,
) -> Result<(), SqliteExecutorError> {
    if lifecycle.is_shutting_down()? {
        return Err(SqliteExecutorError::Shutdown);
    }
    runtime_database_path_matches(lifecycle, expected)?;
    let opened_path = main_database_path(connection)?;
    let opened_path =
        std::fs::canonicalize(opened_path).map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    if opened_path != expected.canonical_path
        || database_file_identity(&opened_path)? != expected.file
    {
        return Err(SqliteExecutorError::DatabaseOpenFailed);
    }
    let schema_version: i64 = connection
        .query_row("PRAGMA schema_version", [], |row| row.get(0))
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    let user_version: i64 = connection
        .query_row("PRAGMA user_version", [], |row| row.get(0))
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    if schema_version != expected.schema_version || user_version != expected.user_version {
        return Err(SqliteExecutorError::DatabaseOpenFailed);
    }
    Ok(())
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
impl Drop for ObserverReadLeaseGuard {
    fn drop(&mut self) {
        if let Ok(mut state) = self.lifecycle.state.lock() {
            state.active = false;
            state.cancellation = None;
            self.lifecycle.changed.notify_all();
        }
    }
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
struct OrdinaryWorkGuard(Arc<SharedExecutor>);

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
impl Drop for OrdinaryWorkGuard {
    fn drop(&mut self) {
        self.0.ordinary_in_flight.fetch_sub(1, Ordering::AcqRel);
        notify_observer_schedule_changed(&self.0);
    }
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
enum ObserverCancellationState {
    Queued,
    Running(InterruptHandle),
    Retiring,
    Idle,
    Cancelled,
    Finished,
    /// Cancellation can no longer revoke a response after this point.
    ResponseCommitted,
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
type ObserverProgressHook = Arc<dyn Fn() + Send + Sync>;
#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
type ObserverWakeWaiter = Arc<dyn Fn() + Send + Sync>;

/// Controls cancellation for one observer request.
///
/// Transport cancellation can interrupt database work while it is active. It
/// can also replace a prepared response until delivery is committed. A
/// success, typed failure, or cancellation failure closes that boundary. JNI
/// builds the response envelope and frame after executor work ends.
#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
#[doc(hidden)]
#[derive(Clone)]
pub struct ObserverCancellationHandle {
    state: Arc<Mutex<ObserverCancellationState>>,
    cancelled: Arc<AtomicBool>,
    wake_waiter: Arc<Mutex<Option<ObserverWakeWaiter>>>,
    deadline: Arc<Mutex<Option<Instant>>>,
    unit_deadline: Arc<Mutex<Option<Instant>>>,
    deadline_exceeded: Arc<AtomicBool>,
    unit_start: Arc<(Mutex<Option<Instant>>, Condvar)>,
    #[cfg(test)]
    sqlite_progress_callbacks: Arc<std::sync::atomic::AtomicU64>,
    #[cfg(test)]
    full_membership_diagnostics_enabled: Arc<AtomicBool>,
    #[cfg(feature = "observer-measurement")]
    phase: Arc<AtomicU8>,
    #[cfg(feature = "observer-measurement")]
    cancel_target_phase: Arc<AtomicU8>,
    #[cfg(feature = "observer-measurement")]
    phase_gate_waited: Arc<AtomicBool>,
    #[cfg(feature = "observer-measurement")]
    phase_gate_waiting: Arc<AtomicBool>,
    #[cfg(feature = "observer-measurement")]
    phase_gate_released: Arc<AtomicBool>,
    #[cfg(feature = "observer-measurement")]
    measurement: Arc<Mutex<ObserverCancellationMeasurementState>>,
    #[cfg(feature = "test-support")]
    progress_hook: Arc<Mutex<Option<ObserverProgressHook>>>,
    #[cfg(feature = "test-support")]
    fail_cleanup_for_test: Arc<AtomicBool>,
    #[cfg(feature = "test-support")]
    membership_detail_read_attempts_for_tests: Arc<AtomicUsize>,
    #[cfg(feature = "test-support")]
    prior_detail_read_attempts_for_tests: Arc<AtomicUsize>,
}

#[cfg(feature = "observer-measurement")]
#[derive(Clone, Debug, Default)]
struct ObserverCancellationMeasurementState {
    started_at: Option<Instant>,
    operation_started_at: Option<Instant>,
    result_json_serialization_ns: Option<u64>,
    cancel_initiated_at: Option<Instant>,
    cancellation_phase: Option<ObserverMeasurementPhase>,
    snapshot_released_at: Option<Instant>,
    interrupt_retired_at: Option<Instant>,
    operation_terminated_at: Option<Instant>,
    phase_gate_wait_ns: Option<u64>,
    phase_gate_timed_out: bool,
}

/// Phase labels emitted by the isolated Android measurement harness.
#[cfg(feature = "observer-measurement")]
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u8)]
pub enum ObserverMeasurementPhase {
    Idle = 0,
    Sql = 1,
    Assembly = 2,
    Serialization = 3,
    Complete = 4,
}

/// Monotonic event times for one observer cancellation attempt.
#[cfg(feature = "observer-measurement")]
#[derive(Clone, Copy, Debug, Default)]
pub struct ObserverCancellationMeasurement {
    pub operation_started_ns: Option<u64>,
    pub result_json_serialization_ns: Option<u64>,
    pub cancel_initiated_ns: Option<u64>,
    /// Phase observed by the executor when it recorded the cancellation request.
    pub cancellation_phase: Option<ObserverMeasurementPhase>,
    pub snapshot_released_ns: Option<u64>,
    pub interrupt_retired_ns: Option<u64>,
    pub operation_terminated_ns: Option<u64>,
    /// Time spent at an artificial phase gate; `None` means the gate was not used.
    pub phase_gate_wait_ns: Option<u64>,
    pub phase_gate_timed_out: bool,
}

#[cfg(feature = "observer-measurement")]
impl ObserverCancellationMeasurement {
    /// Returns operation time after removing the measured test-only phase-gate delay.
    pub fn operation_duration_excluding_phase_gate_ns(&self) -> Option<u64> {
        let elapsed_ns = self
            .operation_terminated_ns?
            .checked_sub(self.operation_started_ns?)?;
        elapsed_ns.checked_sub(self.phase_gate_wait_ns.unwrap_or_default())
    }

    /// Returns true when cleanup order matches the cancelled phase and the executor is reusable.
    pub fn cancellation_completed_with_reuse(&self, ordinary_executor_reuse: bool) -> bool {
        if !ordinary_executor_reuse || self.phase_gate_timed_out {
            return false;
        }

        let (
            Some(operation_started_ns),
            Some(cancel_initiated_ns),
            Some(cancellation_phase),
            Some(snapshot_released_ns),
            Some(interrupt_retired_ns),
            Some(operation_terminated_ns),
        ) = (
            self.operation_started_ns,
            self.cancel_initiated_ns,
            self.cancellation_phase,
            self.snapshot_released_ns,
            self.interrupt_retired_ns,
            self.operation_terminated_ns,
        )
        else {
            return false;
        };

        let cleanup_order_is_valid = match cancellation_phase {
            ObserverMeasurementPhase::Sql => {
                cancel_initiated_ns <= snapshot_released_ns
                    && cancel_initiated_ns <= interrupt_retired_ns
            }
            ObserverMeasurementPhase::Assembly | ObserverMeasurementPhase::Serialization => {
                snapshot_released_ns <= cancel_initiated_ns
                    && interrupt_retired_ns <= cancel_initiated_ns
            }
            ObserverMeasurementPhase::Idle | ObserverMeasurementPhase::Complete => false,
        };

        operation_started_ns <= cancel_initiated_ns
            && operation_started_ns <= snapshot_released_ns
            && operation_started_ns <= interrupt_retired_ns
            && cleanup_order_is_valid
            && cancel_initiated_ns <= operation_terminated_ns
            && snapshot_released_ns <= operation_terminated_ns
            && interrupt_retired_ns <= operation_terminated_ns
    }
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
impl ObserverCancellationHandle {
    /// Creates a cancellation handle for one observer operation.
    pub fn new() -> Self {
        Self {
            state: Arc::new(Mutex::new(ObserverCancellationState::Queued)),
            cancelled: Arc::new(AtomicBool::new(false)),
            wake_waiter: Arc::new(Mutex::new(None)),
            deadline: Arc::new(Mutex::new(None)),
            unit_deadline: Arc::new(Mutex::new(None)),
            deadline_exceeded: Arc::new(AtomicBool::new(false)),
            unit_start: Arc::new((Mutex::new(None), Condvar::new())),
            #[cfg(test)]
            sqlite_progress_callbacks: Arc::new(std::sync::atomic::AtomicU64::new(0)),
            #[cfg(test)]
            full_membership_diagnostics_enabled: Arc::new(AtomicBool::new(false)),
            #[cfg(feature = "observer-measurement")]
            phase: Arc::new(AtomicU8::new(ObserverMeasurementPhase::Idle as u8)),
            #[cfg(feature = "observer-measurement")]
            cancel_target_phase: Arc::new(AtomicU8::new(ObserverMeasurementPhase::Idle as u8)),
            #[cfg(feature = "observer-measurement")]
            phase_gate_waited: Arc::new(AtomicBool::new(false)),
            #[cfg(feature = "observer-measurement")]
            phase_gate_waiting: Arc::new(AtomicBool::new(false)),
            #[cfg(feature = "observer-measurement")]
            phase_gate_released: Arc::new(AtomicBool::new(false)),
            #[cfg(feature = "observer-measurement")]
            measurement: Arc::new(Mutex::new(ObserverCancellationMeasurementState {
                started_at: Some(Instant::now()),
                ..ObserverCancellationMeasurementState::default()
            })),
            #[cfg(feature = "test-support")]
            progress_hook: Arc::new(Mutex::new(None)),
            #[cfg(feature = "test-support")]
            fail_cleanup_for_test: Arc::new(AtomicBool::new(false)),
            #[cfg(feature = "test-support")]
            membership_detail_read_attempts_for_tests: Arc::new(AtomicUsize::new(0)),
            #[cfg(feature = "test-support")]
            prior_detail_read_attempts_for_tests: Arc::new(AtomicUsize::new(0)),
        }
    }

    /// Returns membership detail reads started by a host regression.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn membership_detail_read_attempt_count_for_tests(&self) -> usize {
        self.membership_detail_read_attempts_for_tests
            .load(Ordering::Relaxed)
    }

    /// Returns prior-ID detail reads started by a host regression.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn prior_detail_read_attempt_count_for_tests(&self) -> usize {
        self.prior_detail_read_attempts_for_tests
            .load(Ordering::Relaxed)
    }

    #[cfg(feature = "test-support")]
    pub(crate) fn record_membership_detail_read_attempt_for_tests(&self) {
        self.membership_detail_read_attempts_for_tests
            .fetch_add(1, Ordering::Relaxed);
    }

    #[cfg(feature = "test-support")]
    pub(crate) fn record_prior_detail_read_attempt_for_tests(&self) {
        self.prior_detail_read_attempts_for_tests
            .fetch_add(1, Ordering::Relaxed);
    }

    /// Forces one observer cleanup attempt to fail in an isolated test.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn fail_observer_cleanup_for_tests(&self) {
        self.fail_cleanup_for_test.store(true, Ordering::Release);
    }

    #[cfg(feature = "test-support")]
    fn take_cleanup_failure_for_test(&self) -> bool {
        self.fail_cleanup_for_test.swap(false, Ordering::AcqRel)
    }

    /// Creates a handle that pauses once inside the selected phase until cancellation arrives.
    #[cfg(feature = "observer-measurement")]
    pub fn with_measurement_cancel_phase(phase: Option<ObserverMeasurementPhase>) -> Self {
        let handle = Self::new();
        handle.cancel_target_phase.store(
            phase.map_or(ObserverMeasurementPhase::Idle as u8, |phase| phase as u8),
            Ordering::Release,
        );
        handle
    }

    /// Installs a test hook called while SQLite runs an observer statement.
    ///
    /// Tests use the hook to coordinate cancellation without timing sleeps.
    #[doc(hidden)]
    #[cfg(feature = "test-support")]
    pub fn with_progress_hook_for_tests(&self, hook: impl Fn() + Send + Sync + 'static) {
        if let Ok(mut progress_hook) = self.progress_hook.lock() {
            *progress_hook = Some(Arc::new(hook));
        }
    }

    /// Reports whether cancellation has been requested for this operation.
    pub fn is_cancelled(&self) -> bool {
        if self.cancelled.load(Ordering::Acquire) {
            return true;
        }
        let now = Instant::now();
        let request_expired = self
            .request_deadline()
            .is_some_and(|deadline| now >= deadline);
        #[cfg(feature = "observer-measurement")]
        let unit_expired = self.unit_deadline_expired(now);
        #[cfg(not(feature = "observer-measurement"))]
        let unit_expired = self
            .unit_deadline
            .lock()
            .ok()
            .and_then(|deadline| *deadline)
            .is_some_and(|deadline| now >= deadline);
        if request_expired || unit_expired {
            self.deadline_exceeded.store(true, Ordering::Release);
            let _ = self.cancel();
            true
        } else {
            false
        }
    }

    /// Returns the phase currently observed by the measurement harness.
    #[cfg(feature = "observer-measurement")]
    pub fn measurement_phase(&self) -> ObserverMeasurementPhase {
        match self.phase.load(Ordering::Acquire) {
            1 => ObserverMeasurementPhase::Sql,
            2 => ObserverMeasurementPhase::Assembly,
            3 => ObserverMeasurementPhase::Serialization,
            4 => ObserverMeasurementPhase::Complete,
            _ => ObserverMeasurementPhase::Idle,
        }
    }

    /// Reports when a selected phase is paused at its cancellation gate.
    #[cfg(feature = "observer-measurement")]
    pub fn measurement_phase_gate_waiting(&self) -> bool {
        self.phase_gate_waiting.load(Ordering::Acquire)
    }

    /// Releases a measurement phase gate without cancelling the observer request.
    #[cfg(feature = "observer-measurement")]
    pub fn release_measurement_phase_gate(&self) {
        self.phase_gate_released.store(true, Ordering::Release);
    }

    /// Checks the shared-worker useful-work deadline.
    ///
    /// Measurement phase-gate time is added back when the gate ends, so it
    /// does not consume the worker's useful-work window.
    #[cfg(feature = "observer-measurement")]
    fn unit_deadline_expired(&self, now: Instant) -> bool {
        #[cfg(feature = "observer-measurement")]
        if self.phase_gate_waiting.load(Ordering::Acquire) {
            return false;
        }

        self.unit_deadline
            .lock()
            .ok()
            .and_then(|deadline| *deadline)
            .is_some_and(|deadline| now >= deadline)
    }

    /// Returns event timestamps measured from handle creation.
    #[cfg(feature = "observer-measurement")]
    pub fn measurement_snapshot(&self) -> ObserverCancellationMeasurement {
        let Ok(state) = self.measurement.lock() else {
            return ObserverCancellationMeasurement::default();
        };
        let Some(started_at) = state.started_at else {
            return ObserverCancellationMeasurement::default();
        };
        let relative_ns = |time: Option<Instant>| {
            time.map(|time| {
                u64::try_from(time.saturating_duration_since(started_at).as_nanos())
                    .unwrap_or(u64::MAX)
            })
        };
        ObserverCancellationMeasurement {
            operation_started_ns: relative_ns(state.operation_started_at),
            result_json_serialization_ns: state.result_json_serialization_ns,
            cancel_initiated_ns: relative_ns(state.cancel_initiated_at),
            cancellation_phase: state.cancellation_phase,
            snapshot_released_ns: relative_ns(state.snapshot_released_at),
            interrupt_retired_ns: relative_ns(state.interrupt_retired_at),
            operation_terminated_ns: relative_ns(state.operation_terminated_at),
            phase_gate_wait_ns: state.phase_gate_wait_ns,
            phase_gate_timed_out: state.phase_gate_timed_out,
        }
    }

    #[cfg(feature = "observer-measurement")]
    pub(crate) fn record_result_json_serialization(&self, duration_ns: u64) {
        if let Ok(mut state) = self.measurement.lock() {
            state.result_json_serialization_ns = Some(duration_ns);
        }
    }

    #[cfg(feature = "observer-measurement")]
    pub(crate) fn mark_measurement_phase(&self, phase: ObserverMeasurementPhase) {
        self.phase.store(phase as u8, Ordering::Release);
    }

    #[cfg(feature = "observer-measurement")]
    pub(crate) fn wait_for_measurement_phase_gate(&self, phase: ObserverMeasurementPhase) -> bool {
        if self.cancel_target_phase.load(Ordering::Acquire) != phase as u8
            || self.phase_gate_waited.swap(true, Ordering::AcqRel)
        {
            return self.is_cancelled();
        }
        if self.is_cancelled() {
            return true;
        }
        let gate_started = Instant::now();
        self.phase_gate_waiting.store(true, Ordering::Release);
        while !self.cancelled.load(Ordering::Acquire)
            && !self.phase_gate_released.load(Ordering::Acquire)
            && gate_started.elapsed() < CANCELLATION_PHASE_GATE_TIMEOUT
        {
            thread::sleep(Duration::from_millis(1));
        }
        let gate_wait = gate_started.elapsed();
        if let Ok(mut deadline) = self.unit_deadline.lock()
            && let Some(deadline) = deadline.as_mut()
        {
            *deadline += gate_wait;
        }
        self.phase_gate_waiting.store(false, Ordering::Release);
        let cancelled = self.cancelled.load(Ordering::Acquire);
        let released = self.phase_gate_released.load(Ordering::Acquire);
        if let Ok(mut state) = self.measurement.lock() {
            state.phase_gate_wait_ns =
                Some(u64::try_from(gate_started.elapsed().as_nanos()).unwrap_or(u64::MAX));
            state.phase_gate_timed_out = !cancelled && !released;
        }
        cancelled
    }

    #[cfg(feature = "observer-measurement")]
    pub(crate) fn mark_snapshot_released(&self) {
        if let Ok(mut state) = self.measurement.lock() {
            state.snapshot_released_at = Some(Instant::now());
        }
    }

    #[cfg(feature = "observer-measurement")]
    fn mark_interrupt_retired(&self) {
        if let Ok(mut state) = self.measurement.lock() {
            state.interrupt_retired_at = Some(Instant::now());
        }
    }

    #[cfg(feature = "observer-measurement")]
    pub(crate) fn mark_operation_terminated(&self) {
        if let Ok(mut state) = self.measurement.lock() {
            state
                .operation_terminated_at
                .get_or_insert_with(Instant::now);
        }
        self.mark_measurement_phase(ObserverMeasurementPhase::Complete);
    }

    /// Reports whether cancellation has been recorded for a test operation.
    #[doc(hidden)]
    #[cfg(feature = "test-support")]
    pub fn is_cancelled_for_tests(&self) -> bool {
        self.is_cancelled()
    }

    #[cfg(feature = "test-support")]
    fn progress_hook(&self) -> Option<ObserverProgressHook> {
        self.progress_hook.lock().ok()?.clone()
    }

    /// Cancels database work while the executor operation remains active.
    ///
    /// Returns `false` after the executor request has completed.
    pub fn cancel(&self) -> Result<bool, SqliteExecutorError> {
        self.cancel_inner(false)
    }

    /// Cancels a transport request until a terminal response commits.
    ///
    /// This can still win after database work ends.
    #[doc(hidden)]
    pub fn cancel_transport_request(&self) -> Result<bool, SqliteExecutorError> {
        self.cancel_inner(true)
    }

    fn cancel_inner(&self, allow_finished: bool) -> Result<bool, SqliteExecutorError> {
        let mut state = self
            .state
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        let changed = match &*state {
            ObserverCancellationState::Queued => {
                #[cfg(feature = "observer-measurement")]
                if let Ok(mut measurement) = self.measurement.lock() {
                    measurement
                        .cancellation_phase
                        .get_or_insert_with(|| self.measurement_phase());
                    measurement
                        .cancel_initiated_at
                        .get_or_insert_with(Instant::now);
                }
                self.cancelled.store(true, Ordering::Release);
                *state = ObserverCancellationState::Cancelled;
                true
            }
            ObserverCancellationState::Idle => {
                #[cfg(feature = "observer-measurement")]
                if let Ok(mut measurement) = self.measurement.lock() {
                    measurement
                        .cancellation_phase
                        .get_or_insert_with(|| self.measurement_phase());
                    measurement
                        .cancel_initiated_at
                        .get_or_insert_with(Instant::now);
                }
                self.cancelled.store(true, Ordering::Release);
                *state = ObserverCancellationState::Cancelled;
                true
            }
            ObserverCancellationState::Finished if allow_finished => {
                #[cfg(feature = "observer-measurement")]
                if let Ok(mut measurement) = self.measurement.lock() {
                    measurement
                        .cancellation_phase
                        .get_or_insert_with(|| self.measurement_phase());
                    measurement
                        .cancel_initiated_at
                        .get_or_insert_with(Instant::now);
                }
                self.cancelled.store(true, Ordering::Release);
                *state = ObserverCancellationState::Cancelled;
                true
            }
            ObserverCancellationState::Finished | ObserverCancellationState::ResponseCommitted => {
                false
            }
            ObserverCancellationState::Running(interrupt) => {
                // Keep this lock until the interrupt call completes. The
                // worker cannot retire this handle or start the next item
                // while cancellation targets the current connection.
                #[cfg(feature = "observer-measurement")]
                if let Ok(mut measurement) = self.measurement.lock() {
                    measurement
                        .cancellation_phase
                        .get_or_insert_with(|| self.measurement_phase());
                    measurement
                        .cancel_initiated_at
                        .get_or_insert_with(Instant::now);
                }
                self.cancelled.store(true, Ordering::Release);
                interrupt.interrupt();
                *state = ObserverCancellationState::Cancelled;
                true
            }
            ObserverCancellationState::Retiring | ObserverCancellationState::Cancelled => false,
        };
        drop(state);
        if changed
            && let Ok(wake_waiter) = self.wake_waiter.lock()
            && let Some(wake_waiter) = wake_waiter.as_ref()
        {
            wake_waiter();
        }
        if changed {
            self.unit_start.1.notify_all();
        }
        Ok(changed)
    }

    /// Claims success delivery after executor work completes or is not required.
    #[doc(hidden)]
    pub fn try_commit_response(&self) -> bool {
        self.try_commit_response_inner(false)
    }

    /// Claims delivery for a typed failure that can occur before executor work starts.
    #[doc(hidden)]
    pub fn try_commit_failure_response(&self) -> bool {
        self.try_commit_response_inner(true)
    }

    fn try_commit_response_inner(&self, allow_queued: bool) -> bool {
        let Ok(mut state) = self.state.lock() else {
            return false;
        };
        let Ok(deadline) = self.deadline.lock() else {
            return false;
        };
        let deadline_expired = deadline.is_some_and(|deadline| Instant::now() >= deadline);
        if self.cancelled.load(Ordering::Acquire) || deadline_expired {
            if deadline_expired {
                self.deadline_exceeded.store(true, Ordering::Release);
            }
            self.cancelled.store(true, Ordering::Release);
            if !matches!(&*state, ObserverCancellationState::ResponseCommitted) {
                *state = ObserverCancellationState::Cancelled;
            }
            return false;
        }
        match &*state {
            ObserverCancellationState::Idle | ObserverCancellationState::Finished => {
                *state = ObserverCancellationState::ResponseCommitted;
                true
            }
            ObserverCancellationState::Queued if allow_queued => {
                *state = ObserverCancellationState::ResponseCommitted;
                true
            }
            _ => false,
        }
    }

    /// Claims delivery for a cancellation failure after cancellation has won.
    #[doc(hidden)]
    pub fn try_commit_cancellation_response(&self) -> bool {
        let Ok(mut state) = self.state.lock() else {
            return false;
        };
        if !self.cancelled.load(Ordering::Acquire) {
            return false;
        }
        match &*state {
            ObserverCancellationState::Cancelled => {
                *state = ObserverCancellationState::ResponseCommitted;
                true
            }
            _ => false,
        }
    }

    fn set_wake_waiter(&self, wake_waiter: Option<ObserverWakeWaiter>) {
        if let Ok(mut current) = self.wake_waiter.lock() {
            *current = wake_waiter;
        }
    }

    fn prepare_unit(&self) -> Result<(), SqliteExecutorError> {
        let mut state = self
            .state
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        match &*state {
            ObserverCancellationState::Queued => {
                self.reset_unit_start();
                self.reset_unit_deadline();
                Ok(())
            }
            ObserverCancellationState::Idle => {
                *state = ObserverCancellationState::Queued;
                self.reset_unit_start();
                self.reset_unit_deadline();
                Ok(())
            }
            ObserverCancellationState::Cancelled => Err(SqliteExecutorError::ObserverCancelled),
            ObserverCancellationState::Running(_)
            | ObserverCancellationState::Retiring
            | ObserverCancellationState::Finished
            | ObserverCancellationState::ResponseCommitted => Err(SqliteExecutorError::Internal),
        }
    }

    /// Activates a shared-worker operation with its bounded useful-work window.
    fn activate(
        &self,
        interrupt: InterruptHandle,
    ) -> Result<ObserverOperationGuard, SqliteExecutorError> {
        self.activate_with_unit_deadline(interrupt, Some(OBSERVER_UNIT_USEFUL_WORK))
    }

    /// Activates a scoped reader governed by the request deadline.
    fn activate_for_scoped_read(
        &self,
        interrupt: InterruptHandle,
    ) -> Result<ObserverOperationGuard, SqliteExecutorError> {
        self.activate_with_unit_deadline(interrupt, None)
    }

    fn activate_with_unit_deadline(
        &self,
        interrupt: InterruptHandle,
        useful_work_limit: Option<Duration>,
    ) -> Result<ObserverOperationGuard, SqliteExecutorError> {
        let mut state = self
            .state
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        match &*state {
            ObserverCancellationState::Queued => {
                *state = ObserverCancellationState::Running(interrupt);
                let started_at = Instant::now();
                self.mark_unit_started(started_at);
                #[cfg(test)]
                self.sqlite_progress_callbacks.store(0, Ordering::Relaxed);
                if let Ok(mut deadline) = self.unit_deadline.lock() {
                    *deadline = useful_work_limit.map(|limit| started_at + limit);
                }
                #[cfg(feature = "observer-measurement")]
                if let Ok(mut measurement) = self.measurement.lock() {
                    measurement
                        .operation_started_at
                        .get_or_insert_with(Instant::now);
                }
                Ok(ObserverOperationGuard {
                    cancellation: self.clone(),
                })
            }
            ObserverCancellationState::Cancelled => Err(SqliteExecutorError::ObserverCancelled),
            ObserverCancellationState::Running(_)
            | ObserverCancellationState::Retiring
            | ObserverCancellationState::Idle
            | ObserverCancellationState::Finished
            | ObserverCancellationState::ResponseCommitted => Err(SqliteExecutorError::Internal),
        }
    }

    fn retire(&self) -> Result<bool, SqliteExecutorError> {
        let mut state = self
            .state
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        match &*state {
            ObserverCancellationState::Running(_) => {
                *state = ObserverCancellationState::Retiring;
                Ok(false)
            }
            ObserverCancellationState::Cancelled => Ok(true),
            ObserverCancellationState::Queued
            | ObserverCancellationState::Retiring
            | ObserverCancellationState::Idle
            | ObserverCancellationState::Finished
            | ObserverCancellationState::ResponseCommitted => Err(SqliteExecutorError::Internal),
        }
    }

    fn finish_unit(&self) {
        match self.state.lock() {
            Ok(mut state)
                if matches!(
                    &*state,
                    ObserverCancellationState::Queued
                        | ObserverCancellationState::Running(_)
                        | ObserverCancellationState::Retiring
                ) =>
            {
                *state = ObserverCancellationState::Idle;
            }
            _ => {}
        }
        self.reset_unit_deadline();
    }

    fn finish_request(&self) {
        if let Ok(mut state) = self.state.lock()
            && !matches!(
                &*state,
                ObserverCancellationState::Cancelled
                    | ObserverCancellationState::Finished
                    | ObserverCancellationState::ResponseCommitted
            )
        {
            *state = ObserverCancellationState::Finished;
        }
        self.reset_unit_deadline();
    }

    fn set_deadline(&self, deadline: Instant) {
        if let Ok(mut current) = self.deadline.lock() {
            *current = Some(current.map_or(deadline, |current| current.min(deadline)));
        }
    }

    #[cfg(test)]
    fn record_sqlite_progress_callback_for_tests(&self) {
        self.sqlite_progress_callbacks
            .fetch_add(1, Ordering::Relaxed);
    }

    #[cfg(test)]
    pub(super) fn sqlite_progress_callback_count_for_tests(&self) -> u64 {
        self.sqlite_progress_callbacks.load(Ordering::Relaxed)
    }

    #[cfg(test)]
    pub(super) fn enable_full_membership_diagnostics_for_tests(&self) {
        self.full_membership_diagnostics_enabled
            .store(true, Ordering::Release);
    }

    #[cfg(test)]
    pub(super) fn full_membership_diagnostics_enabled_for_tests(&self) -> bool {
        self.full_membership_diagnostics_enabled
            .load(Ordering::Acquire)
    }

    fn request_deadline(&self) -> Option<Instant> {
        self.deadline.lock().ok().and_then(|deadline| *deadline)
    }

    fn observer_wait_deadline(
        &self,
        request_deadline: Instant,
    ) -> Result<(Instant, bool), SqliteExecutorError> {
        let unit_deadline = self
            .unit_deadline
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        #[cfg(feature = "observer-measurement")]
        let phase_gate_waiting = self.phase_gate_waiting.load(Ordering::Acquire);
        #[cfg(not(feature = "observer-measurement"))]
        let phase_gate_waiting = false;

        if phase_gate_waiting {
            return Ok((request_deadline, true));
        }

        Ok((
            request_deadline.min(unit_deadline.unwrap_or(request_deadline)),
            false,
        ))
    }

    /// Sets or tightens the monotonic deadline shared by one observer request.
    #[doc(hidden)]
    pub fn set_request_deadline(&self, deadline: Instant) {
        self.set_deadline(deadline);
    }

    /// Marks the request deadline as expired and interrupts active work.
    #[doc(hidden)]
    pub fn expire_request(&self) {
        self.deadline_exceeded.store(true, Ordering::Release);
        let _ = self.cancel_transport_request();
    }

    /// Returns the effective deadline shared by one observer request.
    #[doc(hidden)]
    pub fn effective_request_deadline(&self) -> Option<Instant> {
        self.request_deadline()
    }

    fn request_timed_out(&self) -> bool {
        let expired = self
            .request_deadline()
            .is_some_and(|deadline| Instant::now() >= deadline);
        if expired {
            self.deadline_exceeded.store(true, Ordering::Release);
        }
        expired
    }

    /// Reports whether the shared request deadline has expired.
    #[doc(hidden)]
    pub fn deadline_exceeded(&self) -> bool {
        self.deadline_exceeded.load(Ordering::Acquire) || self.request_timed_out()
    }

    fn expire_if_needed(&self) -> bool {
        let now = Instant::now();
        let request_expired = self
            .request_deadline()
            .is_some_and(|deadline| now >= deadline);
        #[cfg(feature = "observer-measurement")]
        let unit_expired = self.unit_deadline_expired(now);
        #[cfg(not(feature = "observer-measurement"))]
        let unit_expired = self
            .unit_deadline
            .lock()
            .ok()
            .and_then(|deadline| *deadline)
            .is_some_and(|deadline| now >= deadline);
        if request_expired || unit_expired {
            self.deadline_exceeded.store(true, Ordering::Release);
            let _ = self.cancel();
            true
        } else {
            self.cancelled.load(Ordering::Acquire)
        }
    }

    fn wait_for_unit_start(&self, deadline: Instant) -> Result<bool, SqliteExecutorError> {
        let mut started = self
            .unit_start
            .0
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        loop {
            if started.is_some() {
                return Ok(true);
            }
            if self.cancelled.load(Ordering::Acquire) {
                return Ok(false);
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return Ok(false);
            }
            let (next, result) = self
                .unit_start
                .1
                .wait_timeout(started, remaining)
                .map_err(|_| SqliteExecutorError::Internal)?;
            started = next;
            if result.timed_out() && started.is_none() {
                return Ok(false);
            }
        }
    }

    fn reset_unit_start(&self) {
        if let Ok(mut started) = self.unit_start.0.lock() {
            *started = None;
        }
    }

    fn mark_unit_started(&self, started_at: Instant) {
        if let Ok(mut started) = self.unit_start.0.lock() {
            *started = Some(started_at);
            self.unit_start.1.notify_all();
        }
    }

    fn reset_unit_deadline(&self) {
        if let Ok(mut deadline) = self.unit_deadline.lock() {
            *deadline = None;
        }
    }
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
impl Default for ObserverCancellationHandle {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
struct ObserverOperationGuard {
    cancellation: ObserverCancellationHandle,
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
impl ObserverOperationGuard {
    fn retire(&self) -> Result<bool, SqliteExecutorError> {
        self.cancellation.retire()
    }
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
impl Drop for ObserverOperationGuard {
    fn drop(&mut self) {
        self.cancellation.finish_unit();
    }
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
pub(super) struct ObserverRequestPermit {
    shared: Arc<SharedExecutor>,
    cancellation: ObserverCancellationHandle,
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
impl Drop for ObserverRequestPermit {
    fn drop(&mut self) {
        self.cancellation.finish_request();
        self.cancellation.set_wake_waiter(None);
        #[cfg(feature = "observer-measurement")]
        self.cancellation.mark_operation_terminated();
        self.shared
            .observer_first_unit_pending
            .store(false, Ordering::Release);
        self.shared
            .observer_in_flight
            .store(false, Ordering::Release);
        notify_observer_schedule_changed(&self.shared);
    }
}

/// The owned, cloneable handle for one dedicated SQLite worker thread.
pub struct SqliteDatabaseExecutor {
    shared: Arc<SharedExecutor>,
    migration_summary: MigrationSummary,
    library_view_key: Option<[u8; 32]>,
}

impl Clone for SqliteDatabaseExecutor {
    fn clone(&self) -> Self {
        self.shared
            .public_executor_handles
            .fetch_add(1, Ordering::AcqRel);
        Self {
            shared: Arc::clone(&self.shared),
            migration_summary: self.migration_summary.clone(),
            library_view_key: self.library_view_key,
        }
    }
}

/// SQLite checkpoint counters and WAL file size from a measurement-only probe.
#[cfg(feature = "observer-measurement")]
#[doc(hidden)]
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ObserverMeasurementWalCheckpoint {
    pub busy: i64,
    pub log_frames: i64,
    pub checkpointed_frames: i64,
    pub wal_file_bytes: Option<u64>,
}

thread_local! {
    static IN_DATABASE_WORKER: std::cell::Cell<bool> = const { std::cell::Cell::new(false) };
}

#[cfg(feature = "test-support")]
thread_local! {
    static TEST_SQL_STATEMENT_COUNT: std::cell::Cell<usize> = const { std::cell::Cell::new(0) };
}

#[cfg(feature = "test-support")]
fn count_test_sql_statement(event: TraceEvent<'_>) {
    if matches!(event, TraceEvent::Stmt(_, _)) {
        TEST_SQL_STATEMENT_COUNT.with(|count| count.set(count.get().saturating_add(1)));
    }
}

impl SqliteDatabaseExecutor {
    /// Opens/configures/migrates one database using the embedded registry.
    pub fn open(path: impl AsRef<Path>) -> Result<Self, SqliteExecutorError> {
        Self::open_with_registry(path, MigrationRegistry::embedded())
    }

    /// Opens/configures/migrates one database with an explicit queue capacity.
    pub fn open_with_capacity(
        path: impl AsRef<Path>,
        capacity: usize,
    ) -> Result<Self, SqliteExecutorError> {
        Self::open_with_capacity_and_registry(path, capacity, MigrationRegistry::embedded())
    }

    /// Opens/configures/migrates one database with a custom migration registry.
    pub fn open_with_registry(
        path: impl AsRef<Path>,
        registry: MigrationRegistry,
    ) -> Result<Self, SqliteExecutorError> {
        Self::open_with_capacity_and_registry(path, DEFAULT_QUEUE_CAPACITY, registry)
    }

    /// Opens the database with the process key used to authenticate Library views.
    pub fn open_with_capacity_and_view_key(
        path: impl AsRef<Path>,
        capacity: usize,
        library_view_key: [u8; 32],
    ) -> Result<Self, SqliteExecutorError> {
        Self::open_with_capacity_and_registry_and_view_key(
            path,
            capacity,
            MigrationRegistry::embedded(),
            Some(library_view_key),
        )
    }

    fn open_with_capacity_and_registry(
        path: impl AsRef<Path>,
        capacity: usize,
        registry: MigrationRegistry,
    ) -> Result<Self, SqliteExecutorError> {
        Self::open_with_capacity_and_registry_and_view_key(path, capacity, registry, None)
    }

    fn open_with_capacity_and_registry_and_view_key(
        path: impl AsRef<Path>,
        capacity: usize,
        registry: MigrationRegistry,
        library_view_key: Option<[u8; 32]>,
    ) -> Result<Self, SqliteExecutorError> {
        if capacity == 0 {
            return Err(SqliteExecutorError::Internal);
        }
        let path = path.as_ref().to_path_buf();
        if let Some(parent) = path
            .parent()
            .filter(|parent| !parent.as_os_str().is_empty())
        {
            std::fs::create_dir_all(parent).map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        }
        #[cfg(any(
            feature = "test-support",
            feature = "observer-measurement",
            feature = "observer-v1"
        ))]
        let observer_runtime_generation =
            NEXT_OBSERVER_RUNTIME_GENERATION.fetch_add(1, Ordering::AcqRel);
        let (sender, receiver) = mpsc::sync_channel(capacity);
        let (startup_sender, startup_receiver) = mpsc::channel();
        let shared = Arc::new(SharedExecutor {
            state: Mutex::new(ExecutorState {
                sender: Some(sender),
                join: None,
                cleanup_owner: None,
                worker_id: None,
                shutdown_progress: ShutdownProgress::Open,
            }),
            public_executor_handles: std::sync::atomic::AtomicUsize::new(1),
            admission: Mutex::new(()),
            closed: AtomicBool::new(false),
            poisoned: AtomicBool::new(false),
            disconnected: AtomicBool::new(false),
            #[cfg(feature = "test-support")]
            attempted: std::sync::atomic::AtomicUsize::new(0),
            #[cfg(feature = "test-support")]
            accepted: std::sync::atomic::AtomicUsize::new(0),
            #[cfg(any(
                feature = "test-support",
                feature = "observer-measurement",
                feature = "observer-v1"
            ))]
            ordinary_in_flight: AtomicUsize::new(0),
            #[cfg(any(
                feature = "test-support",
                feature = "observer-measurement",
                feature = "observer-v1"
            ))]
            observer_in_flight: AtomicBool::new(false),
            #[cfg(any(
                feature = "test-support",
                feature = "observer-measurement",
                feature = "observer-v1"
            ))]
            observer_first_unit_pending: AtomicBool::new(false),
            #[cfg(any(
                feature = "test-support",
                feature = "observer-measurement",
                feature = "observer-v1"
            ))]
            observer_schedule_generation: Mutex::new(0),
            #[cfg(any(
                feature = "test-support",
                feature = "observer-measurement",
                feature = "observer-v1"
            ))]
            observer_schedule_changed: Condvar::new(),
            #[cfg(any(
                feature = "test-support",
                feature = "observer-measurement",
                feature = "observer-v1"
            ))]
            observer_read_lifecycle: Arc::new(ObserverReadLifecycle {
                path: path.clone(),
                runtime_generation: observer_runtime_generation,
                state: Mutex::new(ObserverReadLifecycleState {
                    shutting_down: false,
                    active: false,
                    cancellation: None,
                    database_identity: None,
                }),
                changed: Condvar::new(),
            }),
            #[cfg(feature = "test-support")]
            test_progress: Mutex::new(()),
            #[cfg(feature = "test-support")]
            test_progress_notify: Condvar::new(),
            #[cfg(test)]
            fail_cleanup_owner_spawn_for_test: AtomicBool::new(false),
            #[cfg(test)]
            panic_after_worker_job_for_test: AtomicBool::new(false),
        });
        let shared_for_worker = Arc::clone(&shared);
        let worker_path = path.clone();
        let join = thread::Builder::new()
            .name("argus-sqlite-worker".into())
            .spawn(move || {
                worker_main(
                    shared_for_worker,
                    worker_path,
                    receiver,
                    startup_sender,
                    registry,
                )
            })
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        {
            let mut state = shared
                .state
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            state.join = Some(join);
        }
        match startup_receiver.recv() {
            Ok(Ok(summary)) => Ok(Self {
                shared,
                migration_summary: summary,
                library_view_key,
            }),
            Ok(Err(error)) => {
                let executor = Self {
                    shared,
                    migration_summary: empty_summary(),
                    library_view_key,
                };
                let _ = executor.shutdown();
                Err(error)
            }
            Err(_) => {
                let executor = Self {
                    shared,
                    migration_summary: empty_summary(),
                    library_view_key,
                };
                let _ = executor.shutdown();
                Err(SqliteExecutorError::DatabaseOpenFailed)
            }
        }
    }

    /// Returns the migration summary produced during startup.
    pub fn migration_summary(&self) -> &MigrationSummary {
        &self.migration_summary
    }

    /// Captures the next work item this thread submits while the normal
    /// runtime operation runs.
    #[cfg(feature = "observer-measurement")]
    #[doc(hidden)]
    pub fn measure_next_work_item<T>(
        &self,
        operation: impl FnOnce() -> T,
    ) -> (T, MeasurementWorkTimingSnapshot) {
        let timing = Arc::new(MeasurementWorkTiming::new(Arc::downgrade(&self.shared)));
        let previous =
            ACTIVE_MEASUREMENT_TIMING.with(|active| active.replace(Some(Arc::clone(&timing))));
        let _restore = MeasurementTimingRestore(previous);
        let result = operation();
        timing.mark(&timing.api_terminal_ns);
        (result, timing.snapshot())
    }

    /// Runs a passive WAL checkpoint probe without exposing arbitrary SQL.
    #[cfg(feature = "observer-measurement")]
    #[doc(hidden)]
    pub fn observer_measurement_wal_checkpoint(
        &self,
        context: OperationContext,
    ) -> Result<ObserverMeasurementWalCheckpoint, SqliteExecutorError> {
        let mut wal_path = self
            .shared
            .observer_read_lifecycle
            .path
            .as_os_str()
            .to_os_string();
        wal_path.push("-wal");
        let wal_path = PathBuf::from(wal_path);
        let (busy, log_frames, checkpointed_frames) = self
            .with_connection(context, |connection| {
                connection.measurement_wal_checkpoint_passive()
            })?;
        let wal_file_bytes = std::fs::metadata(wal_path)
            .ok()
            .map(|metadata| metadata.len());
        Ok(ObserverMeasurementWalCheckpoint {
            busy,
            log_frames,
            checkpointed_frames,
            wal_file_bytes,
        })
    }

    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    fn attempted_work_count_for_tests(&self) -> usize {
        self.shared
            .attempted
            .load(std::sync::atomic::Ordering::Acquire)
    }

    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    fn accepted_work_count_for_tests(&self) -> usize {
        self.shared
            .accepted
            .load(std::sync::atomic::Ordering::Acquire)
    }

    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn wait_for_admitted_for_tests(&self, expected: usize, timeout: Duration) -> bool {
        self.wait_for_test_condition(timeout, || self.accepted_work_count_for_tests() >= expected)
    }

    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn wait_for_attempted_for_tests(&self, expected: usize, timeout: Duration) -> bool {
        self.wait_for_test_condition(timeout, || {
            self.attempted_work_count_for_tests() >= expected
        })
    }

    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    fn admission_closed_for_tests(&self) -> bool {
        self.shared.closed.load(Ordering::Acquire)
    }

    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn wait_for_admission_closed_for_tests(&self, timeout: Duration) -> bool {
        self.wait_for_test_condition(timeout, || self.admission_closed_for_tests())
    }

    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn wait_for_disconnected_for_tests(&self, timeout: Duration) -> bool {
        self.wait_for_test_condition(timeout, || self.shared.disconnected.load(Ordering::Acquire))
    }

    /// Drops the worker's command sender to exercise the stable disconnect
    /// mapping without adding worker-control behavior to production callers.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn disconnect_worker_for_tests(&self) {
        if let Ok(mut state) = self.shared.state.lock() {
            state.sender.take();
        }
        self.notify_test_progress();
    }

    /// Executes a callback on the dedicated database thread.
    #[cfg_attr(
        not(any(
            feature = "test-support",
            feature = "observer-measurement",
            feature = "observer-v1"
        )),
        allow(dead_code)
    )]
    pub(crate) fn with_connection<T, F>(
        &self,
        context: OperationContext,
        callback: F,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: FnOnce(&mut SqliteConnection<'_>) -> Result<T, SqliteOperationError> + Send + 'static,
    {
        self.submit(context, callback)
    }

    /// Records the verified fixture-marker table change in the runtime identity.
    #[cfg(any(test, feature = "test-support", feature = "observer-measurement"))]
    pub(super) fn refresh_measurement_fixture_schema_identity(
        &self,
        connection: &Connection,
        schema_version_before_fixture_marker: i64,
    ) -> Result<(), SqliteExecutorError> {
        const EXPECTED_MARKER_SCHEMA: &str = "create table observer_measurement_fixture ( fixture_key text primary key, profile text not null )";
        let marker_schema: String = connection
            .query_row(
                "SELECT sql FROM main.sqlite_schema
                 WHERE type = 'table' AND name = 'observer_measurement_fixture'",
                [],
                |row| row.get::<_, String>(0),
            )
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        let normalized_marker_schema = marker_schema
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ")
            .to_ascii_lowercase();
        if normalized_marker_schema != EXPECTED_MARKER_SCHEMA {
            return Err(SqliteExecutorError::DatabaseOpenFailed);
        }

        let lifecycle = &self.shared.observer_read_lifecycle;
        let opened_path = main_database_path(connection)?;
        let opened_path = std::fs::canonicalize(opened_path)
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        let observed = capture_runtime_database_identity(
            &lifecycle.path,
            connection,
            lifecycle.runtime_generation,
        )?;
        if opened_path != observed.canonical_path
            || database_file_identity(&opened_path)? != observed.file
        {
            return Err(SqliteExecutorError::DatabaseOpenFailed);
        }
        lifecycle.acknowledge_measurement_fixture_schema_change(
            schema_version_before_fixture_marker,
            &observed,
        )
    }

    /// Executes a raw SQLite callback for infrastructure integration tests.
    ///
    /// This surface is available only with the `test-support` feature and is
    /// intentionally absent from normal production builds.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn with_connection_for_tests<T, F>(
        &self,
        context: OperationContext,
        callback: F,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: FnOnce(&mut SqliteConnection<'_>) -> Result<T, SqliteOperationError> + Send + 'static,
    {
        self.with_connection(context, callback)
    }

    /// Runs one observer callback with bounded queueing and cancellation.
    ///
    /// The observer operation uses a zero-millisecond SQLite busy timeout and
    /// restores the normal five-second timeout before returning. This
    /// capability is available to host tests and the dedicated measurement
    /// build. A progress check covers cancellation before the first statement.
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    #[doc(hidden)]
    pub fn with_observer_connection<T, F>(
        &self,
        context: OperationContext,
        cancellation: ObserverCancellationHandle,
        callback: F,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: FnOnce(&mut SqliteConnection<'_>) -> Result<T, SqliteOperationError> + Send + 'static,
    {
        let request =
            self.begin_observer_request(cancellation.clone(), DEFAULT_OBSERVER_REQUEST_TIMEOUT)?;
        self.with_observer_connection_in_request(context, cancellation, request, callback)
    }

    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    pub(super) fn begin_observer_request(
        &self,
        cancellation: ObserverCancellationHandle,
        timeout: Duration,
    ) -> Result<Arc<ObserverRequestPermit>, SqliteExecutorError> {
        cancellation.set_deadline(Instant::now() + timeout);
        if cancellation.request_timed_out() {
            cancellation.finish_request();
            return Err(SqliteExecutorError::ObserverTimedOut);
        }
        if cancellation.is_cancelled() {
            return Err(SqliteExecutorError::ObserverCancelled);
        }
        if self.shared.poisoned.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::Poisoned);
        }
        if self.shared.closed.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::Shutdown);
        }
        if self.shared.disconnected.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::Disconnected);
        }
        if self
            .shared
            .observer_in_flight
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .is_err()
        {
            cancellation.finish_request();
            return Err(SqliteExecutorError::ObserverBusy);
        }
        let shared = Arc::downgrade(&self.shared);
        cancellation.set_wake_waiter(Some(Arc::new(move || {
            if let Some(shared) = shared.upgrade() {
                notify_observer_schedule_changed(&shared);
            }
        })));
        let request = Arc::new(ObserverRequestPermit {
            shared: Arc::clone(&self.shared),
            cancellation,
        });

        let request_deadline = request
            .cancellation
            .request_deadline()
            .ok_or(SqliteExecutorError::Internal)?;
        loop {
            if request.cancellation.is_cancelled() {
                drop(request);
                return Err(SqliteExecutorError::ObserverCancelled);
            }
            if request.cancellation.request_timed_out() {
                drop(request);
                return Err(SqliteExecutorError::ObserverTimedOut);
            }
            if self.shared.poisoned.load(Ordering::Acquire) {
                drop(request);
                return Err(SqliteExecutorError::Poisoned);
            }
            if self.shared.closed.load(Ordering::Acquire) {
                drop(request);
                return Err(SqliteExecutorError::Shutdown);
            }
            if self.shared.disconnected.load(Ordering::Acquire) {
                drop(request);
                return Err(SqliteExecutorError::Disconnected);
            }

            let observed_generation = *self
                .shared
                .observer_schedule_generation
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            let admission = match self.shared.admission.try_lock() {
                Ok(admission) => admission,
                Err(std::sync::TryLockError::Poisoned(_)) => {
                    drop(request);
                    return Err(SqliteExecutorError::Internal);
                }
                Err(std::sync::TryLockError::WouldBlock) => {
                    wait_for_observer_schedule_change(
                        &self.shared,
                        observed_generation,
                        &request.cancellation,
                        request_deadline,
                    )?;
                    continue;
                }
            };
            let ordinary_work_pending = self.shared.ordinary_in_flight.load(Ordering::Acquire) > 0;
            if !ordinary_work_pending {
                self.shared
                    .observer_first_unit_pending
                    .store(true, Ordering::Release);
                drop(admission);
                break;
            }
            drop(admission);
            wait_for_observer_schedule_change(
                &self.shared,
                observed_generation,
                &request.cancellation,
                request_deadline,
            )?;
        }
        Ok(request)
    }

    /// Runs one history read on a request-scoped, read-only WAL connection.
    ///
    /// The connection belongs to the executor runtime, uses one deferred
    /// snapshot, and is disposed before this method returns.
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    pub(super) fn with_observer_read_only_connection_in_request<T, F>(
        &self,
        context: OperationContext,
        cancellation: ObserverCancellationHandle,
        _request: Arc<ObserverRequestPermit>,
        callback: F,
    ) -> Result<T, SqliteExecutorError>
    where
        F: FnOnce(&mut SqliteConnection<'_>) -> Result<T, SqliteOperationError>,
    {
        if cancellation.is_cancelled() {
            return Err(SqliteExecutorError::ObserverCancelled);
        }
        if self.shared.closed.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::Shutdown);
        }
        let lifecycle = Arc::clone(&self.shared.observer_read_lifecycle);
        let _lease = lifecycle.acquire()?;
        let database_identity = lifecycle.expected_database_identity()?;
        runtime_database_path_matches(&lifecycle, &database_identity)?;
        let mut connection = Connection::open_with_flags(
            &database_identity.canonical_path,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .map_err(|error| match operation_error(&error) {
            SqliteOperationError::Locked => SqliteExecutorError::DatabaseLocked,
            _ => SqliteExecutorError::DatabaseOpenFailed,
        })?;
        connection
            .busy_timeout(Duration::from_millis(50))
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        connection
            .execute_batch(
                "PRAGMA query_only = ON;\nPRAGMA cache_size = -8192;\nPRAGMA temp_store = FILE;\nPRAGMA mmap_size = 0;",
            )
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        let journal_mode: String = connection
            .query_row("PRAGMA journal_mode", [], |row| row.get(0))
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        if !journal_mode.eq_ignore_ascii_case("wal") {
            return Err(SqliteExecutorError::DatabaseOpenFailed);
        }
        let query_only: i64 = connection
            .query_row("PRAGMA query_only", [], |row| row.get(0))
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        let cache_size: i64 = connection
            .query_row("PRAGMA cache_size", [], |row| row.get(0))
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        let temp_store: i64 = connection
            .query_row("PRAGMA temp_store", [], |row| row.get(0))
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        let mmap_size: i64 = connection
            .query_row("PRAGMA mmap_size", [], |row| row.get(0))
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        let setup_busy_timeout: i64 = connection
            .query_row("PRAGMA busy_timeout", [], |row| row.get(0))
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        if query_only != 1
            || cache_size != -8_192
            || temp_store != 1
            || mmap_size != 0
            || setup_busy_timeout != 50
        {
            return Err(SqliteExecutorError::DatabaseOpenFailed);
        }
        verify_runtime_database_identity(&connection, &lifecycle, &database_identity)?;
        lifecycle.register_cancellation(cancellation.clone())?;
        let operation = cancellation.activate_for_scoped_read(connection.get_interrupt_handle())?;
        connection
            .busy_timeout(Duration::ZERO)
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        let active_busy_timeout: i64 = connection
            .query_row("PRAGMA busy_timeout", [], |row| row.get(0))
            .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
        if active_busy_timeout != 0 {
            let _ = operation.retire();
            return Err(SqliteExecutorError::DatabaseOpenFailed);
        }

        let progress_cancellation = cancellation.clone();
        let progress_interval = 1_000;
        if connection
            .progress_handler(
                progress_interval,
                Some(move || {
                    #[cfg(feature = "observer-measurement")]
                    if progress_cancellation.measurement_phase() == ObserverMeasurementPhase::Sql
                        && progress_cancellation
                            .wait_for_measurement_phase_gate(ObserverMeasurementPhase::Sql)
                    {
                        return true;
                    }
                    progress_cancellation.expire_if_needed()
                }),
            )
            .is_err()
        {
            let _ = operation.retire();
            let _ = connection.progress_handler(0, None::<fn() -> bool>);
            #[cfg(feature = "observer-measurement")]
            cancellation.mark_interrupt_retired();
            return Err(SqliteExecutorError::Internal);
        }

        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Sql);
        // This connection is ready for its first read; ordinary executor work can now overlap it.
        self.shared
            .observer_first_unit_pending
            .store(false, Ordering::Release);
        notify_observer_schedule_changed(&self.shared);
        let operation_result = {
            let mut scoped_connection = SqliteConnection::new(&mut connection, context);
            callback(&mut scoped_connection)
        };
        cancellation.expire_if_needed();
        let cancelled = operation.retire()?;
        let handler_cleared = connection.progress_handler(0, None::<fn() -> bool>);
        #[cfg(feature = "observer-measurement")]
        if handler_cleared.is_ok() {
            cancellation.mark_interrupt_retired();
        }
        let transaction_released = if connection.is_autocommit() {
            true
        } else {
            connection.execute_batch("ROLLBACK").is_ok() && connection.is_autocommit()
        };
        #[cfg(feature = "observer-measurement")]
        if transaction_released {
            cancellation.mark_snapshot_released();
        }
        if handler_cleared.is_err() || !transaction_released {
            return Err(SqliteExecutorError::ObserverCleanupIncomplete);
        }
        let identity_result =
            verify_runtime_database_identity(&connection, &lifecycle, &database_identity);
        if cancellation.deadline_exceeded.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::ObserverTimedOut);
        }
        if cancelled || cancellation.is_cancelled() || lifecycle.is_shutting_down()? {
            return Err(SqliteExecutorError::ObserverCancelled);
        }
        identity_result?;
        operation_result.map_err(|error| match error {
            SqliteOperationError::Locked => SqliteExecutorError::ObserverBusy,
            SqliteOperationError::Constraint | SqliteOperationError::Failed => {
                SqliteExecutorError::Internal
            }
            SqliteOperationError::Application(error) => {
                SqliteExecutorError::ApplicationCallback(error)
            }
        })
    }

    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    pub(super) fn with_observer_connection_in_request<T, F>(
        &self,
        context: OperationContext,
        cancellation: ObserverCancellationHandle,
        request: Arc<ObserverRequestPermit>,
        callback: F,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: FnOnce(&mut SqliteConnection<'_>) -> Result<T, SqliteOperationError> + Send + 'static,
    {
        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Sql);
        let worker_cancellation = cancellation.clone();
        let worker_request = Arc::clone(&request);
        let job: Job = Box::new(move |connection, operation_context| {
            let _request = worker_request;
            let operation = worker_cancellation.activate(connection.get_interrupt_handle())?;
            if connection.busy_timeout(Duration::ZERO).is_err() {
                let cancelled = operation.retire();
                let restored = connection.busy_timeout(NORMAL_BUSY_TIMEOUT);
                #[cfg(feature = "observer-measurement")]
                worker_cancellation.mark_interrupt_retired();
                if restored.is_err() {
                    return Err(SqliteExecutorError::Poisoned);
                }
                if cancelled? {
                    return Err(SqliteExecutorError::ObserverCancelled);
                }
                return Err(SqliteExecutorError::Internal);
            }

            let progress_cancellation = worker_cancellation.clone();
            #[cfg(feature = "observer-measurement")]
            let progress_measurement_cancellation = worker_cancellation.clone();
            #[cfg(feature = "test-support")]
            let progress_hook = worker_cancellation.progress_hook();
            #[cfg(not(feature = "test-support"))]
            let progress_hook: Option<ObserverProgressHook> = None;
            #[cfg(feature = "observer-measurement")]
            let phase_gate_selected = worker_cancellation
                .cancel_target_phase
                .load(Ordering::Acquire)
                == ObserverMeasurementPhase::Sql as u8;
            #[cfg(not(feature = "observer-measurement"))]
            let phase_gate_selected = false;
            let progress_interval = if progress_hook.is_some() || phase_gate_selected {
                1
            } else {
                1_000
            };
            if connection
                .progress_handler(
                    progress_interval,
                    Some(move || {
                        #[cfg(test)]
                        progress_cancellation.record_sqlite_progress_callback_for_tests();
                        if let Some(hook) = &progress_hook {
                            hook();
                        }
                        #[cfg(feature = "observer-measurement")]
                        if progress_measurement_cancellation.measurement_phase()
                            == ObserverMeasurementPhase::Sql
                            && progress_measurement_cancellation
                                .wait_for_measurement_phase_gate(ObserverMeasurementPhase::Sql)
                        {
                            return true;
                        }
                        progress_cancellation.expire_if_needed()
                    }),
                )
                .is_err()
            {
                let cancelled = operation.retire();
                let handler_cleared = connection.progress_handler(0, None::<fn() -> bool>);
                let restored = connection.busy_timeout(NORMAL_BUSY_TIMEOUT);
                #[cfg(feature = "observer-measurement")]
                if handler_cleared.is_ok() {
                    worker_cancellation.mark_interrupt_retired();
                }
                if handler_cleared.is_err() || restored.is_err() {
                    return Err(SqliteExecutorError::Poisoned);
                }
                if cancelled? {
                    return Err(SqliteExecutorError::ObserverCancelled);
                }
                return Err(SqliteExecutorError::Internal);
            }

            let operation_result = {
                let mut scoped_connection = SqliteConnection::new(connection, operation_context);
                callback(&mut scoped_connection)
            };
            worker_cancellation.expire_if_needed();
            let cancelled = operation.retire();
            let handler_cleared = connection.progress_handler(0, None::<fn() -> bool>);
            let restored = connection.busy_timeout(NORMAL_BUSY_TIMEOUT);
            #[cfg(feature = "observer-measurement")]
            if handler_cleared.is_ok() {
                worker_cancellation.mark_interrupt_retired();
            }
            let transaction_released = if connection.is_autocommit() {
                true
            } else {
                let rollback_succeeded =
                    connection.execute_batch("ROLLBACK").is_ok() && connection.is_autocommit();
                #[cfg(feature = "observer-measurement")]
                if rollback_succeeded {
                    worker_cancellation.mark_snapshot_released();
                }
                rollback_succeeded
            };
            #[cfg(feature = "test-support")]
            let injected_cleanup_failure = worker_cancellation.take_cleanup_failure_for_test();
            #[cfg(not(feature = "test-support"))]
            let injected_cleanup_failure = false;
            if handler_cleared.is_err()
                || restored.is_err()
                || !transaction_released
                || injected_cleanup_failure
            {
                return Err(SqliteExecutorError::Poisoned);
            }
            if worker_cancellation
                .deadline_exceeded
                .load(Ordering::Acquire)
            {
                return Err(SqliteExecutorError::ObserverTimedOut);
            }
            if cancelled? {
                return Err(SqliteExecutorError::ObserverCancelled);
            }
            operation_result
                .map(|value| Box::new(value) as Box<dyn Any + Send>)
                .map_err(|error| match error {
                    SqliteOperationError::Locked => SqliteExecutorError::ObserverBusy,
                    SqliteOperationError::Constraint | SqliteOperationError::Failed => {
                        SqliteExecutorError::Internal
                    }
                    SqliteOperationError::Application(error) => {
                        SqliteExecutorError::ApplicationCallback(error)
                    }
                })
        });
        self.submit_observer_inner(context, cancellation, request, job)
    }

    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn with_observer_connection_for_tests<T, F>(
        &self,
        context: OperationContext,
        cancellation: ObserverCancellationHandle,
        callback: F,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: FnOnce(&mut SqliteConnection<'_>) -> Result<T, SqliteOperationError> + Send + 'static,
    {
        self.with_observer_connection(context, cancellation, callback)
    }

    /// Runs a read transaction through observer cancellation.
    ///
    /// The callback receives the existing executor's deferred transaction.
    /// Returning without committing rolls back the unit of work. If an
    /// interrupted read leaves that rollback incomplete, the executor retries
    /// it after retiring the interrupt and before admitting ordinary work.
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    #[doc(hidden)]
    pub fn with_observer_unit_of_work<T, F>(
        &self,
        context: OperationContext,
        cancellation: ObserverCancellationHandle,
        callback: F,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: for<'scope> FnOnce(SqliteUnitOfWork<'scope>) -> Result<T, ApplicationPortError>
            + Send
            + 'static,
    {
        let library_view_key = self.library_view_key;
        #[cfg(feature = "observer-measurement")]
        let measurement = cancellation.clone();
        self.with_observer_connection(context, cancellation, move |connection| {
            let operation_context = connection.operation_context().clone();
            let transaction = connection
                .connection
                .transaction_with_behavior(rusqlite::TransactionBehavior::Deferred)
                .map_err(|error| operation_error(&error))?;
            let work = SqliteUnitOfWork::new_with_library_view_key(
                transaction,
                operation_context,
                library_view_key,
            );
            let result = callback(work);
            if connection.is_autocommit() {
                #[cfg(feature = "observer-measurement")]
                measurement.mark_snapshot_released();
            }
            result.map_err(SqliteOperationError::Application)
        })
    }

    /// Runs one SQL snapshot unit while the observer request remains active.
    /// Callers mark Assembly after this transaction has been released.
    #[cfg(any(feature = "observer-measurement", feature = "observer-v1"))]
    #[doc(hidden)]
    pub(crate) fn with_observer_snapshot<T, F>(
        &self,
        connection: &mut SqliteConnection<'_>,
        cancellation: &ObserverCancellationHandle,
        callback: F,
    ) -> Result<T, SqliteOperationError>
    where
        F: for<'scope> FnOnce(SqliteUnitOfWork<'scope>) -> Result<T, SqliteOperationError>,
    {
        self.with_observer_snapshot_inner(connection, cancellation, || {}, callback)
    }

    #[cfg(test)]
    fn with_observer_snapshot_after_begin_for_test<T, F, H>(
        &self,
        connection: &mut SqliteConnection<'_>,
        cancellation: &ObserverCancellationHandle,
        after_begin: H,
        callback: F,
    ) -> Result<T, SqliteOperationError>
    where
        F: for<'scope> FnOnce(SqliteUnitOfWork<'scope>) -> Result<T, SqliteOperationError>,
        H: FnOnce(),
    {
        self.with_observer_snapshot_inner(connection, cancellation, after_begin, callback)
    }

    #[cfg(any(feature = "observer-measurement", feature = "observer-v1"))]
    fn with_observer_snapshot_inner<T, F, H>(
        &self,
        connection: &mut SqliteConnection<'_>,
        cancellation: &ObserverCancellationHandle,
        after_begin: H,
        callback: F,
    ) -> Result<T, SqliteOperationError>
    where
        F: for<'scope> FnOnce(SqliteUnitOfWork<'scope>) -> Result<T, SqliteOperationError>,
        H: FnOnce(),
    {
        if cancellation.is_cancelled() {
            return Err(SqliteOperationError::Failed);
        }
        let operation_context = connection.operation_context().clone();
        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Sql);
        #[cfg(test)]
        let snapshot_begin_started = OBSERVER_SNAPSHOT_DIAGNOSTICS_ENABLED
            .load(Ordering::Acquire)
            .then(Instant::now);
        let transaction = match connection
            .connection
            .transaction_with_behavior(rusqlite::TransactionBehavior::Deferred)
        {
            Ok(transaction) => transaction,
            Err(error) => {
                #[cfg(feature = "observer-measurement")]
                cancellation.mark_snapshot_released();
                return Err(operation_error(&error));
            }
        };
        #[cfg(test)]
        if let Some(started) = snapshot_begin_started {
            let elapsed = u64::try_from(started.elapsed().as_nanos()).unwrap_or(u64::MAX);
            OBSERVER_SNAPSHOT_BEGIN_NS.fetch_add(elapsed, Ordering::Relaxed);
            OBSERVER_SNAPSHOT_BEGIN_COUNT.fetch_add(1, Ordering::Relaxed);
        }
        after_begin();
        let work = SqliteUnitOfWork::new_with_library_view_key(
            transaction,
            operation_context,
            self.library_view_key,
        );
        let result = callback(work);
        if connection.is_autocommit() {
            #[cfg(feature = "observer-measurement")]
            cancellation.mark_snapshot_released();
        }
        if cancellation.is_cancelled() {
            return Err(SqliteOperationError::Failed);
        }
        result
    }

    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn with_observer_unit_of_work_for_tests<T, F>(
        &self,
        context: OperationContext,
        cancellation: ObserverCancellationHandle,
        callback: F,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: for<'scope> FnOnce(SqliteUnitOfWork<'scope>) -> Result<T, ApplicationPortError>
            + Send
            + 'static,
    {
        self.with_observer_unit_of_work(context, cancellation, callback)
    }

    /// Executes one transaction-scoped callback on the database worker.
    ///
    /// The callback owns the transaction scope. Returning without calling
    /// `commit` or `rollback` drops that scope and therefore rolls it back;
    /// there is no implicit commit on a successful callback result.
    pub fn with_unit_of_work<T, F>(
        &self,
        context: OperationContext,
        callback: F,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: for<'scope> FnOnce(SqliteUnitOfWork<'scope>) -> Result<T, ApplicationPortError>
            + Send
            + 'static,
    {
        self.with_unit_of_work_inner(context, callback, None)
    }

    /// Runs one ordinary unit of work and signals when the measurement probe is queued.
    #[cfg(feature = "observer-measurement")]
    #[doc(hidden)]
    pub fn with_unit_of_work_for_measurement<T, F>(
        &self,
        context: OperationContext,
        callback: F,
        queue_accepted: Arc<AtomicBool>,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: for<'scope> FnOnce(SqliteUnitOfWork<'scope>) -> Result<T, ApplicationPortError>
            + Send
            + 'static,
    {
        self.with_unit_of_work_inner(context, callback, Some(queue_accepted))
    }

    fn with_unit_of_work_inner<T, F>(
        &self,
        context: OperationContext,
        callback: F,
        queue_accepted: Option<Arc<AtomicBool>>,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: for<'scope> FnOnce(SqliteUnitOfWork<'scope>) -> Result<T, ApplicationPortError>
            + Send
            + 'static,
    {
        let library_view_key = self.library_view_key;
        self.submit_inner_with_queue_signal(
            context,
            Box::new(
                move |connection: &mut Connection, operation_context: OperationContext| {
                    let transaction = connection
                        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
                        .map_err(|error| match operation_error(&error) {
                            SqliteOperationError::Locked => SqliteExecutorError::DatabaseLocked,
                            _ => SqliteExecutorError::Internal,
                        })?;
                    let work = SqliteUnitOfWork::new_with_library_view_key(
                        transaction,
                        operation_context,
                        library_view_key,
                    );
                    callback(work)
                        .map(|value| Box::new(value) as Box<dyn Any + Send>)
                        .map_err(SqliteExecutorError::ApplicationCallback)
                },
            ),
            queue_accepted,
        )
    }

    /// Runs a transaction-scoped callback and returns its SQLite statement
    /// count for scale tests. The trace hook is installed only for this
    /// test-support operation and is never part of the production API.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn with_unit_of_work_and_statement_count_for_tests<T, F>(
        &self,
        context: OperationContext,
        callback: F,
    ) -> Result<(T, usize), SqliteExecutorError>
    where
        T: Send + 'static,
        F: for<'scope> FnOnce(SqliteUnitOfWork<'scope>) -> Result<T, ApplicationPortError>
            + Send
            + 'static,
    {
        let library_view_key = self.library_view_key;
        let (value, statement_count): (T, usize) = self.submit_job(
            context,
            Box::new(move |connection, operation_context| {
                TEST_SQL_STATEMENT_COUNT.with(|count| count.set(0));
                connection.trace_v2(
                    TraceEventCodes::SQLITE_TRACE_STMT,
                    Some(count_test_sql_statement),
                );
                let transaction = connection
                    .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
                    .map_err(|error| match operation_error(&error) {
                        SqliteOperationError::Locked => SqliteExecutorError::DatabaseLocked,
                        _ => SqliteExecutorError::Internal,
                    })?;
                let work = SqliteUnitOfWork::new_with_library_view_key(
                    transaction,
                    operation_context,
                    library_view_key,
                );
                let result = callback(work)
                    .map(|value| {
                        let statement_count = TEST_SQL_STATEMENT_COUNT.with(std::cell::Cell::get);
                        Box::new((value, statement_count)) as Box<dyn Any + Send>
                    })
                    .map_err(SqliteExecutorError::ApplicationCallback);
                connection.trace_v2(TraceEventCodes::SQLITE_TRACE_STMT, None);
                result
            }),
        )?;
        Ok((value, statement_count))
    }

    /// Runs bounded backend I/O on the dedicated worker without opening a
    /// SQLite write transaction.
    ///
    /// Provider HTTP and artwork-object reads use this seam so the caller can
    /// preserve the invariant that external I/O never occurs while a database
    /// write transaction is held.
    pub fn execute_on_worker<T, F>(
        &self,
        context: OperationContext,
        callback: F,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: FnOnce() -> Result<T, SqliteExecutorError> + Send + 'static,
    {
        self.submit_job(
            context,
            Box::new(move |_connection, _operation_context| {
                callback().map(|value| Box::new(value) as Box<dyn Any + Send>)
            }),
        )
    }

    /// Closes admission, drains accepted work, retires the worker connection,
    /// and joins it. If an observer reader exceeds the bounded cleanup wait,
    /// this returns `ObserverCleanupIncomplete` while worker retirement remains
    /// owned by a cleanup thread or by the worker's retained join handle. A
    /// later call reports completion only when the worker join succeeds.
    pub fn shutdown(&self) -> Result<(), SqliteExecutorError> {
        if IN_DATABASE_WORKER.with(std::cell::Cell::get) {
            return Err(SqliteExecutorError::ReentrantSubmission);
        }
        self.shared.closed.store(true, Ordering::Release);
        #[cfg(any(
            feature = "test-support",
            feature = "observer-measurement",
            feature = "observer-v1"
        ))]
        notify_observer_schedule_changed(&self.shared);

        let action = {
            let mut state = self
                .shared
                .state
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            match state.shutdown_progress {
                ShutdownProgress::Complete => return Ok(()),
                ShutdownProgress::Failed => return Err(SqliteExecutorError::Internal),
                ShutdownProgress::InProgress => return Err(shutdown_incomplete_error()),
                ShutdownProgress::Open => {
                    state.shutdown_progress = ShutdownProgress::InProgress;
                    ShutdownAction::Start
                }
                ShutdownProgress::AwaitingWorker => {
                    state.shutdown_progress = ShutdownProgress::InProgress;
                    ShutdownAction::ResumeWorker
                }
                ShutdownProgress::CleanupOwner => {
                    if state
                        .cleanup_owner
                        .as_ref()
                        .is_some_and(JoinHandle::is_finished)
                    {
                        state.shutdown_progress = ShutdownProgress::InProgress;
                        ShutdownAction::ReapCleanupOwner(
                            state
                                .cleanup_owner
                                .take()
                                .expect("finished cleanup owner is retained in executor state"),
                        )
                    } else {
                        return Err(shutdown_incomplete_error());
                    }
                }
            }
        };

        let resuming_worker = match action {
            ShutdownAction::Start => false,
            ShutdownAction::ResumeWorker => true,
            ShutdownAction::ReapCleanupOwner(cleanup_owner) => {
                let result = cleanup_owner
                    .join()
                    .unwrap_or(Err(SqliteExecutorError::Internal));
                let mut state = self
                    .shared
                    .state
                    .lock()
                    .map_err(|_| SqliteExecutorError::Internal)?;
                state.shutdown_progress = if result.is_ok() {
                    ShutdownProgress::Complete
                } else {
                    ShutdownProgress::Failed
                };
                return result;
            }
        };
        #[cfg(any(
            feature = "test-support",
            feature = "observer-measurement",
            feature = "observer-v1"
        ))]
        if let Err(cleanup_error) = self
            .shared
            .observer_read_lifecycle
            .cancel_and_wait_for_release()
        {
            let (sender, worker) = {
                let mut state = self
                    .shared
                    .state
                    .lock()
                    .unwrap_or_else(std::sync::PoisonError::into_inner);
                (state.sender.take(), state.join.take())
            };
            drop(sender);

            let mut state = self
                .shared
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            match worker {
                Some(worker) => {
                    match spawn_shutdown_cleanup_owner(Arc::clone(&self.shared), worker) {
                        Ok(cleanup_owner) => {
                            state.cleanup_owner = Some(cleanup_owner);
                            state.shutdown_progress = ShutdownProgress::CleanupOwner;
                        }
                        Err(worker) => {
                            state.join = Some(worker);
                            state.shutdown_progress = ShutdownProgress::AwaitingWorker;
                        }
                    }
                }
                None => state.shutdown_progress = ShutdownProgress::AwaitingWorker,
            }
            #[cfg(feature = "test-support")]
            self.notify_test_progress();
            return Err(cleanup_error);
        }

        if resuming_worker {
            let worker = {
                let mut state = self
                    .shared
                    .state
                    .lock()
                    .map_err(|_| SqliteExecutorError::Internal)?;
                state.join.take()
            };
            if let Some(worker) = worker {
                if !worker.is_finished() {
                    let mut state = self
                        .shared
                        .state
                        .lock()
                        .unwrap_or_else(std::sync::PoisonError::into_inner);
                    match spawn_shutdown_cleanup_owner(Arc::clone(&self.shared), worker) {
                        Ok(cleanup_owner) => {
                            state.cleanup_owner = Some(cleanup_owner);
                            state.shutdown_progress = ShutdownProgress::CleanupOwner;
                        }
                        Err(worker) => {
                            state.join = Some(worker);
                            state.shutdown_progress = ShutdownProgress::AwaitingWorker;
                        }
                    }
                    return Err(shutdown_incomplete_error());
                }
                let result = worker.join().map_err(|_| SqliteExecutorError::Internal);
                let mut state = self
                    .shared
                    .state
                    .lock()
                    .map_err(|_| SqliteExecutorError::Internal)?;
                state.shutdown_progress = if result.is_ok() {
                    ShutdownProgress::Complete
                } else {
                    ShutdownProgress::Failed
                };
                return result;
            }
            let mut state = self
                .shared
                .state
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            state.shutdown_progress = ShutdownProgress::Failed;
            return Err(SqliteExecutorError::Internal);
        }

        #[cfg(feature = "test-support")]
        self.notify_test_progress();
        let _admission = self
            .shared
            .admission
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        let join = {
            let mut state = self
                .shared
                .state
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            state.sender.take();
            state.join.take()
        };
        drop(_admission);
        let result = join
            .map(|join| join.join().map_err(|_| SqliteExecutorError::Internal))
            .unwrap_or(Ok(()));
        let mut state = self
            .shared
            .state
            .lock()
            .map_err(|_| SqliteExecutorError::Internal)?;
        state.shutdown_progress = if result.is_ok() {
            ShutdownProgress::Complete
        } else {
            ShutdownProgress::Failed
        };
        result
    }

    #[cfg_attr(
        not(any(
            feature = "test-support",
            feature = "observer-measurement",
            feature = "observer-v1"
        )),
        allow(dead_code)
    )]
    fn submit<T, F>(&self, context: OperationContext, callback: F) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
        F: FnOnce(&mut SqliteConnection<'_>) -> Result<T, SqliteOperationError> + Send + 'static,
    {
        self.submit_inner(context, callback_job(callback))
    }

    fn submit_job<T>(&self, context: OperationContext, job: Job) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
    {
        self.submit_inner(context, job)
    }

    fn submit_inner<T>(&self, context: OperationContext, job: Job) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
    {
        self.submit_inner_with_queue_signal(context, job, None)
    }

    fn submit_inner_with_queue_signal<T>(
        &self,
        context: OperationContext,
        job: Job,
        queue_accepted: Option<Arc<AtomicBool>>,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
    {
        if IN_DATABASE_WORKER.with(std::cell::Cell::get) {
            return Err(SqliteExecutorError::ReentrantSubmission);
        }

        // Poison takes precedence over shutdown so callers observing a panic
        // generation receive the stable poison result rather than a channel
        // disconnect or incidental shutdown result.
        if self.shared.poisoned.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::Poisoned);
        }
        if self.shared.closed.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::Shutdown);
        }
        if self.shared.disconnected.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::Disconnected);
        }

        let _admission = loop {
            let admission = self
                .shared
                .admission
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            #[cfg(any(
                feature = "test-support",
                feature = "observer-measurement",
                feature = "observer-v1"
            ))]
            if self
                .shared
                .observer_first_unit_pending
                .load(Ordering::Acquire)
            {
                drop(admission);
                wait_for_observer_first_unit(&self.shared)?;
                continue;
            }
            break admission;
        };
        if self.shared.poisoned.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::Poisoned);
        }
        if self.shared.closed.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::Shutdown);
        }
        if self.shared.disconnected.load(Ordering::Acquire) {
            return Err(SqliteExecutorError::Disconnected);
        }
        let worker_id = {
            let state = self
                .shared
                .state
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            if state.sender.is_none() {
                return if self.shared.poisoned.load(Ordering::Acquire) {
                    Err(SqliteExecutorError::Poisoned)
                } else if self.shared.closed.load(Ordering::Acquire) {
                    Err(SqliteExecutorError::Shutdown)
                } else {
                    Err(SqliteExecutorError::Disconnected)
                };
            }
            state.worker_id
        };
        if worker_id.is_some_and(|id| id == thread::current().id()) {
            return Err(SqliteExecutorError::ReentrantSubmission);
        }
        #[cfg(any(
            feature = "test-support",
            feature = "observer-measurement",
            feature = "observer-v1"
        ))]
        let job = {
            self.shared
                .ordinary_in_flight
                .fetch_add(1, Ordering::AcqRel);
            let completion = OrdinaryWorkGuard(Arc::clone(&self.shared));
            Box::new(
                move |connection: &mut Connection, operation_context: OperationContext| {
                    let _completion = completion;
                    job(connection, operation_context)
                },
            ) as Job
        };
        let (response_sender, response_receiver) = mpsc::channel();
        #[cfg(feature = "observer-measurement")]
        let measurement_timing = active_measurement_timing(&self.shared);
        #[cfg(feature = "observer-measurement")]
        if let Some(timing) = &measurement_timing {
            timing.mark(&timing.submitted_ns);
        }
        let item = WorkItem {
            context,
            job,
            response: response_sender,
            #[cfg(feature = "observer-measurement")]
            measurement_timing: measurement_timing.clone(),
        };
        #[cfg(feature = "test-support")]
        {
            self.shared.attempted.fetch_add(1, Ordering::AcqRel);
            self.notify_test_progress();
        }
        let sender = {
            let state = self
                .shared
                .state
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            state
                .sender
                .as_ref()
                .ok_or_else(|| {
                    if self.shared.poisoned.load(Ordering::Acquire) {
                        SqliteExecutorError::Poisoned
                    } else if self.shared.closed.load(Ordering::Acquire) {
                        SqliteExecutorError::Shutdown
                    } else {
                        SqliteExecutorError::Disconnected
                    }
                })?
                .clone()
        };

        // This is deliberately blocking backpressure. Holding admission over
        // the send makes shutdown's linearization point unambiguous.
        if sender.send(Command::Work(item)).is_err() {
            return if self.shared.poisoned.load(Ordering::Acquire) {
                Err(SqliteExecutorError::Poisoned)
            } else if self.shared.closed.load(Ordering::Acquire) {
                Err(SqliteExecutorError::Shutdown)
            } else {
                Err(SqliteExecutorError::Disconnected)
            };
        }
        #[cfg(feature = "observer-measurement")]
        if let Some(timing) = &measurement_timing {
            timing.mark_if_unset(&timing.admitted_ns);
        }
        if let Some(queue_accepted) = queue_accepted {
            queue_accepted.store(true, Ordering::Release);
        }
        #[cfg(feature = "test-support")]
        {
            self.shared.accepted.fetch_add(1, Ordering::AcqRel);
            self.notify_test_progress();
        }
        drop(_admission);
        #[cfg(any(
            feature = "test-support",
            feature = "observer-measurement",
            feature = "observer-v1"
        ))]
        notify_observer_schedule_changed(&self.shared);

        let response = response_receiver.recv();
        let result = response.map_err(|_| {
            if self.shared.poisoned.load(Ordering::Acquire) {
                SqliteExecutorError::Poisoned
            } else if self.shared.closed.load(Ordering::Acquire) {
                SqliteExecutorError::Shutdown
            } else {
                SqliteExecutorError::Disconnected
            }
        })??;
        result
            .downcast::<T>()
            .map(|value| *value)
            .map_err(|_| SqliteExecutorError::Internal)
    }

    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    fn submit_observer_inner<T>(
        &self,
        context: OperationContext,
        cancellation: ObserverCancellationHandle,
        request: Arc<ObserverRequestPermit>,
        job: Job,
    ) -> Result<T, SqliteExecutorError>
    where
        T: Send + 'static,
    {
        if IN_DATABASE_WORKER.with(std::cell::Cell::get) {
            return Err(SqliteExecutorError::ReentrantSubmission);
        }
        let request_deadline = cancellation
            .request_deadline()
            .ok_or(SqliteExecutorError::Internal)?;
        cancellation.prepare_unit()?;
        #[cfg(feature = "test-support")]
        {
            self.shared.attempted.fetch_add(1, Ordering::AcqRel);
            self.notify_test_progress();
        }
        if cancellation.is_cancelled() {
            return Err(SqliteExecutorError::ObserverCancelled);
        }
        let (response_sender, response_receiver) = mpsc::channel();
        let item = WorkItem {
            context,
            job: Box::new(move |connection, operation_context| {
                let _request = request;
                job(connection, operation_context)
            }),
            response: response_sender,
            #[cfg(feature = "observer-measurement")]
            measurement_timing: None,
        };
        let mut command = Some(Command::Work(item));

        loop {
            if cancellation.is_cancelled() {
                return Err(SqliteExecutorError::ObserverCancelled);
            }
            if cancellation.request_timed_out() {
                let _ = cancellation.cancel();
                return Err(SqliteExecutorError::ObserverTimedOut);
            }
            if self.shared.poisoned.load(Ordering::Acquire) {
                return Err(SqliteExecutorError::Poisoned);
            }
            if self.shared.closed.load(Ordering::Acquire) {
                return Err(SqliteExecutorError::Shutdown);
            }
            if self.shared.disconnected.load(Ordering::Acquire) {
                return Err(SqliteExecutorError::Disconnected);
            }
            let observed_generation = *self
                .shared
                .observer_schedule_generation
                .lock()
                .map_err(|_| SqliteExecutorError::Internal)?;
            let admission = match self.shared.admission.try_lock() {
                Ok(admission) => admission,
                Err(std::sync::TryLockError::Poisoned(_)) => {
                    return Err(SqliteExecutorError::Internal);
                }
                Err(std::sync::TryLockError::WouldBlock) => {
                    wait_for_observer_schedule_change(
                        &self.shared,
                        observed_generation,
                        &cancellation,
                        request_deadline,
                    )?;
                    continue;
                }
            };
            if cancellation.is_cancelled() {
                drop(admission);
                return Err(SqliteExecutorError::ObserverCancelled);
            }
            if cancellation.request_timed_out() {
                drop(admission);
                let _ = cancellation.cancel();
                return Err(SqliteExecutorError::ObserverTimedOut);
            }
            let sender = {
                let state = self
                    .shared
                    .state
                    .lock()
                    .map_err(|_| SqliteExecutorError::Internal)?;
                state.sender.as_ref().cloned().ok_or_else(|| {
                    if self.shared.poisoned.load(Ordering::Acquire) {
                        SqliteExecutorError::Poisoned
                    } else if self.shared.closed.load(Ordering::Acquire) {
                        SqliteExecutorError::Shutdown
                    } else {
                        SqliteExecutorError::Disconnected
                    }
                })?
            };
            let pending = command.take().ok_or(SqliteExecutorError::Internal)?;
            match sender.try_send(pending) {
                Ok(()) => {
                    #[cfg(feature = "test-support")]
                    {
                        self.shared.accepted.fetch_add(1, Ordering::AcqRel);
                        self.notify_test_progress();
                    }
                    self.shared
                        .observer_first_unit_pending
                        .store(false, Ordering::Release);
                    drop(admission);
                    notify_observer_schedule_changed(&self.shared);
                    break;
                }
                Err(mpsc::TrySendError::Full(pending)) => {
                    command = Some(pending);
                    drop(admission);
                    wait_for_observer_schedule_change(
                        &self.shared,
                        observed_generation,
                        &cancellation,
                        request_deadline,
                    )?;
                }
                Err(mpsc::TrySendError::Disconnected(_)) => {
                    return if self.shared.poisoned.load(Ordering::Acquire) {
                        Err(SqliteExecutorError::Poisoned)
                    } else if self.shared.closed.load(Ordering::Acquire) {
                        Err(SqliteExecutorError::Shutdown)
                    } else {
                        Err(SqliteExecutorError::Disconnected)
                    };
                }
            }
        }

        let started = cancellation.wait_for_unit_start(request_deadline)?;
        if !started {
            let timed_out = cancellation.request_timed_out();
            let _ = cancellation.cancel();
            return match response_receiver.recv_timeout(OBSERVER_UNIT_CLEANUP) {
                Ok(Err(error @ SqliteExecutorError::Poisoned))
                | Ok(Err(error @ SqliteExecutorError::Shutdown))
                | Ok(Err(error @ SqliteExecutorError::Disconnected)) => Err(error),
                Ok(_) if timed_out => Err(SqliteExecutorError::ObserverTimedOut),
                Ok(_) => Err(SqliteExecutorError::ObserverCancelled),
                Err(mpsc::RecvTimeoutError::Timeout) => {
                    Err(SqliteExecutorError::ObserverCleanupIncomplete)
                }
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    if self.shared.poisoned.load(Ordering::Acquire) {
                        Err(SqliteExecutorError::Poisoned)
                    } else if self.shared.closed.load(Ordering::Acquire) {
                        Err(SqliteExecutorError::Shutdown)
                    } else {
                        Err(SqliteExecutorError::Disconnected)
                    }
                }
            };
        }

        let response = loop {
            let (observation_deadline, phase_gate_waiting) =
                cancellation.observer_wait_deadline(request_deadline)?;
            let remaining = observation_deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break None;
            }
            let wait = if phase_gate_waiting {
                remaining.min(CANCELLATION_PHASE_GATE_POLL_INTERVAL)
            } else {
                remaining
            };
            match response_receiver.recv_timeout(wait) {
                Ok(response) => break Some(response),
                Err(mpsc::RecvTimeoutError::Timeout) => continue,
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    return if self.shared.poisoned.load(Ordering::Acquire) {
                        Err(SqliteExecutorError::Poisoned)
                    } else if self.shared.closed.load(Ordering::Acquire) {
                        Err(SqliteExecutorError::Shutdown)
                    } else {
                        Err(SqliteExecutorError::Disconnected)
                    };
                }
            }
        };
        let Some(response) = response else {
            cancellation
                .deadline_exceeded
                .store(true, Ordering::Release);
            let _ = cancellation.cancel();
            return match response_receiver.recv_timeout(OBSERVER_UNIT_CLEANUP) {
                Ok(Err(error @ SqliteExecutorError::Poisoned))
                | Ok(Err(error @ SqliteExecutorError::Shutdown))
                | Ok(Err(error @ SqliteExecutorError::Disconnected)) => Err(error),
                Ok(Err(SqliteExecutorError::ObserverCleanupIncomplete))
                | Err(mpsc::RecvTimeoutError::Timeout) => {
                    Err(SqliteExecutorError::ObserverCleanupIncomplete)
                }
                Ok(Err(SqliteExecutorError::ObserverTimedOut)) => {
                    Err(SqliteExecutorError::ObserverTimedOut)
                }
                Ok(_) => Err(SqliteExecutorError::ObserverTimedOut),
                Err(mpsc::RecvTimeoutError::Disconnected) => {
                    if self.shared.poisoned.load(Ordering::Acquire) {
                        Err(SqliteExecutorError::Poisoned)
                    } else if self.shared.closed.load(Ordering::Acquire) {
                        Err(SqliteExecutorError::Shutdown)
                    } else {
                        Err(SqliteExecutorError::Disconnected)
                    }
                }
            };
        };
        let result = response?;
        if cancellation.expire_if_needed() {
            if cancellation.deadline_exceeded.load(Ordering::Acquire) {
                return Err(SqliteExecutorError::ObserverTimedOut);
            }
            return Err(SqliteExecutorError::ObserverCancelled);
        }
        result
            .downcast::<T>()
            .map(|value| *value)
            .map_err(|_| SqliteExecutorError::Internal)
    }

    #[cfg(feature = "test-support")]
    fn notify_test_progress(&self) {
        notify_test_progress_shared(&self.shared);
    }

    #[cfg(feature = "test-support")]
    fn wait_for_test_condition<F>(&self, timeout: Duration, condition: F) -> bool
    where
        F: Fn() -> bool,
    {
        if condition() {
            return true;
        }
        let deadline = Instant::now() + timeout;
        let mut guard = match self.shared.test_progress.lock() {
            Ok(guard) => guard,
            Err(_) => return false,
        };
        loop {
            if condition() {
                return true;
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                return condition();
            }
            let result = self
                .shared
                .test_progress_notify
                .wait_timeout(guard, remaining);
            let (next_guard, timeout_result) = match result {
                Ok(result) => result,
                Err(_) => return false,
            };
            guard = next_guard;
            if timeout_result.timed_out() {
                return condition();
            }
        }
    }
}

#[cfg(feature = "test-support")]
fn notify_test_progress_shared(shared: &SharedExecutor) {
    if let Ok(_guard) = shared.test_progress.lock() {
        shared.test_progress_notify.notify_all();
    }
}

/// Stops the worker when the last public executor handle is dropped.
///
/// The worker and cleanup thread hold their own references to shared state. A
/// separate handle count tracks executor clones. Dropping the last handle
/// requests bounded shutdown; deferred cleanup stays with the executor's
/// cleanup path.
impl Drop for SqliteDatabaseExecutor {
    fn drop(&mut self) {
        if self
            .shared
            .public_executor_handles
            .fetch_sub(1, Ordering::AcqRel)
            == 1
        {
            if IN_DATABASE_WORKER.with(std::cell::Cell::get) {
                close_admission_after_worker_owned_drop(&self.shared);
            } else {
                let _ = self.shutdown();
            }
        }
    }
}

/// Closes admission after accepted worker work releases the final public handle.
///
/// The worker cannot join itself. Dropping the sender lets it drain accepted work
/// and exit after the receiver has processed the queue.
fn close_admission_after_worker_owned_drop(shared: &SharedExecutor) {
    shared.closed.store(true, Ordering::Release);
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    notify_observer_schedule_changed(shared);

    let sender = {
        let mut state = shared
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        state.sender.take()
    };
    drop(sender);
}

impl UnitOfWorkFactory for SqliteDatabaseExecutor {
    type Scope<'scope>
        = SqliteUnitOfWork<'scope>
    where
        Self: 'scope;

    fn execute<T, F>(
        &self,
        context: &OperationContext,
        operation: F,
    ) -> Result<T, ApplicationPortError>
    where
        T: Send + 'static,
        F: for<'scope> FnOnce(Self::Scope<'scope>) -> Result<T, ApplicationPortError>
            + Send
            + 'static,
    {
        self.with_unit_of_work(context.clone(), operation)
            .map_err(|error| match error {
                SqliteExecutorError::ApplicationCallback(application_error) => application_error,
                SqliteExecutorError::DatabaseOpenFailed
                | SqliteExecutorError::Shutdown
                | SqliteExecutorError::Poisoned
                | SqliteExecutorError::Disconnected => {
                    ApplicationPortError::Persistence(PersistenceError::Unavailable)
                }
                #[cfg(any(
                    feature = "test-support",
                    feature = "observer-measurement",
                    feature = "observer-v1"
                ))]
                SqliteExecutorError::ObserverCleanupIncomplete
                | SqliteExecutorError::ObserverTimedOut => {
                    ApplicationPortError::Persistence(PersistenceError::Unavailable)
                }
                SqliteExecutorError::DatabaseLocked => {
                    ApplicationPortError::Persistence(PersistenceError::DatabaseLocked)
                }
                SqliteExecutorError::MigrationFailed { .. } => {
                    ApplicationPortError::Persistence(PersistenceError::MigrationFailed)
                }
                SqliteExecutorError::IncompatibleSchema => {
                    ApplicationPortError::Persistence(PersistenceError::CorruptOrIncompatible)
                }
                #[cfg(any(
                    feature = "test-support",
                    feature = "observer-measurement",
                    feature = "observer-v1"
                ))]
                SqliteExecutorError::ObserverBusy | SqliteExecutorError::ObserverCancelled => {
                    ApplicationPortError::Persistence(PersistenceError::Internal)
                }
                SqliteExecutorError::ReentrantSubmission | SqliteExecutorError::Internal => {
                    ApplicationPortError::Persistence(PersistenceError::Internal)
                }
            })
    }
}

#[cfg(all(test, feature = "observer-measurement"))]
mod observer_deadline_tests {
    use super::{
        ObserverCancellationHandle, ObserverMeasurementPhase, ShutdownProgress,
        SqliteDatabaseExecutor, SqliteExecutorError, SqliteOperationError, operation_error,
    };
    use argus_application::{OperationContext, OperationName, SubsystemName, TraceId};
    use std::sync::atomic::Ordering;
    use std::sync::{Arc, mpsc};
    use std::thread;
    use std::time::{Duration, Instant};

    fn context(name: &str) -> OperationContext {
        OperationContext::new(
            TraceId::try_from(76_u128).expect("trace id"),
            SubsystemName::try_from("observer_deadline_test").expect("subsystem"),
            OperationName::try_from(name).expect("operation"),
        )
    }

    fn scoped_value_executor(directory: &tempfile::TempDir) -> SqliteDatabaseExecutor {
        let path = directory.path().join("library.sqlite3");
        let executor = SqliteDatabaseExecutor::open(path).expect("database opens");
        let schema_executor = executor.clone();
        executor
            .with_connection(context("seed_scoped_reader_fixture"), move |connection| {
                let schema_version_before = connection
                    .connection
                    .query_row("PRAGMA schema_version", [], |row| row.get::<_, i64>(0))
                    .map_err(|error| operation_error(&error))?;
                connection
                    .connection
                    .execute_batch(
                        "CREATE TABLE observer_measurement_fixture ( fixture_key TEXT PRIMARY KEY, profile TEXT NOT NULL );\
                         INSERT INTO observer_measurement_fixture (fixture_key, profile) VALUES ('scoped-value', '0');\
                         PRAGMA wal_autocheckpoint = 0;",
                    )
                    .map_err(|error| operation_error(&error))?;
                schema_executor
                    .refresh_measurement_fixture_schema_identity(
                        connection.connection,
                        schema_version_before,
                    )
                    .map_err(|_| SqliteOperationError::Failed)
            })
            .expect("fixture schema and explicit checkpoint behavior are recorded");
        executor
    }

    #[cfg(any(unix, windows))]
    #[test]
    fn database_file_identity_stays_stable_across_wal_checkpoint() {
        let directory = tempfile::tempdir().expect("temporary database directory");
        let path = directory.path().join("identity.sqlite3");
        {
            let connection = rusqlite::Connection::open(&path).expect("database opens");
            connection
                .execute_batch(
                    "PRAGMA journal_mode = WAL;
                     CREATE TABLE identity_probe (value BLOB NOT NULL);",
                )
                .expect("WAL fixture is created");
        }

        let before = super::database_file_identity(&path).expect("initial file identity");
        let before_length = std::fs::metadata(&path)
            .expect("initial database metadata")
            .len();
        {
            let connection = rusqlite::Connection::open(&path).expect("database reopens");
            connection
                .execute(
                    "INSERT INTO identity_probe(value) VALUES (?1)",
                    [vec![b'x'; 32 * 1024]],
                )
                .expect("database write succeeds");
            let busy: i64 = connection
                .query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |row| row.get(0))
                .expect("WAL checkpoint succeeds");
            assert_eq!(busy, 0, "checkpoint has no active readers");
        }

        let after = super::database_file_identity(&path).expect("post-checkpoint file identity");
        let after_length = std::fs::metadata(&path)
            .expect("post-checkpoint database metadata")
            .len();
        assert!(
            after_length > before_length,
            "checkpointed write changes database length"
        );
        assert_eq!(after, before, "in-place writes preserve file identity");
    }

    #[cfg(any(unix, windows))]
    #[test]
    fn database_file_identity_changes_when_database_is_replaced() {
        let directory = tempfile::tempdir().expect("temporary database directory");
        let path = directory.path().join("identity.sqlite3");
        {
            let connection = rusqlite::Connection::open(&path).expect("database opens");
            connection
                .execute_batch("CREATE TABLE identity_probe (value INTEGER NOT NULL);")
                .expect("initial database is created");
        }
        let original = super::database_file_identity(&path).expect("initial file identity");

        let retained_path = directory.path().join("retained.sqlite3");
        std::fs::rename(&path, &retained_path).expect("original database remains available");
        {
            let connection = rusqlite::Connection::open(&path).expect("replacement database opens");
            connection
                .execute_batch("CREATE TABLE identity_probe (value INTEGER NOT NULL);")
                .expect("replacement database is created");
        }

        let replacement = super::database_file_identity(&path).expect("replacement file identity");
        assert_ne!(
            replacement, original,
            "replacement has a distinct file identity"
        );
    }

    #[cfg(any(unix, windows))]
    #[test]
    fn runtime_database_identity_rejects_replacement_after_reopen() {
        let directory = tempfile::tempdir().expect("temporary database directory");
        let path = directory.path().join("identity.sqlite3");
        let expected = {
            let connection = rusqlite::Connection::open(&path).expect("database opens");
            connection
                .execute_batch("CREATE TABLE identity_probe (value INTEGER NOT NULL);")
                .expect("initial database is created");
            super::capture_runtime_database_identity(&path, &connection, 7)
                .expect("initial runtime identity is captured")
        };

        let retained_path = directory.path().join("retained.sqlite3");
        std::fs::rename(&path, &retained_path).expect("closed database can be displaced");
        let replacement_connection =
            rusqlite::Connection::open(&path).expect("replacement database opens");
        replacement_connection
            .execute_batch("CREATE TABLE identity_probe (value INTEGER NOT NULL);")
            .expect("replacement database is created");

        let lifecycle = super::ObserverReadLifecycle {
            path: path.clone(),
            runtime_generation: 7,
            state: std::sync::Mutex::new(super::ObserverReadLifecycleState {
                shutting_down: false,
                active: false,
                cancellation: None,
                database_identity: Some(expected.clone()),
            }),
            changed: std::sync::Condvar::new(),
        };

        assert!(matches!(
            super::verify_runtime_database_identity(
                &replacement_connection,
                &lifecycle,
                &expected
            ),
            Err(SqliteExecutorError::DatabaseOpenFailed)
        ));
    }

    #[test]
    fn windows_file_id_rejects_unavailable_sentinels() {
        assert!(!super::windows_file_id_is_usable(&[0; 16]));
        assert!(!super::windows_file_id_is_usable(&[u8::MAX; 16]));
        assert!(super::windows_file_id_is_usable(&[0x5a; 16]));
    }

    #[test]
    fn last_observer_handle_drop_on_worker_closes_admission_and_retires_state() {
        let directory = tempfile::tempdir().expect("temporary database directory");
        let executor = scoped_value_executor(&directory);
        let shared = Arc::downgrade(&executor.shared);
        let cancellation = ObserverCancellationHandle::new();
        let request = executor
            .begin_observer_request(cancellation.clone(), Duration::from_millis(40))
            .expect("observer request starts");
        let (started_sender, started_receiver) = mpsc::channel();
        let (release_sender, release_receiver) = mpsc::channel();

        let result = super::super::observer::run_observer_snapshot_unit(
            &executor,
            context("last_observer_handle_drop_on_worker"),
            request,
            cancellation,
            move |_unit| {
                started_sender.send(()).expect("test remains available");
                release_receiver
                    .recv()
                    .expect("test releases accepted work");
                Ok(())
            },
        );

        assert!(matches!(
            result,
            Err(super::super::observer::ObserverV1QueryError::Executor(
                SqliteExecutorError::ObserverCleanupIncomplete
            ))
        ));
        started_receiver
            .recv_timeout(Duration::from_secs(1))
            .expect("accepted observer callback started");
        drop(executor);
        assert!(
            shared.strong_count() > 0,
            "accepted work retains the worker state"
        );

        release_sender
            .send(())
            .expect("accepted work is still blocked");
        let retire_deadline = Instant::now() + Duration::from_secs(1);
        while shared.strong_count() > 0 && Instant::now() < retire_deadline {
            thread::yield_now();
        }
        assert_eq!(shared.strong_count(), 0, "worker and shared state retire");
    }

    #[test]
    fn dropping_last_executor_handle_joins_worker_and_releases_shared_state() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = SqliteDatabaseExecutor::open(directory.path().join("library.sqlite3"))
            .expect("database opens");
        let shared = Arc::downgrade(&executor.shared);

        drop(executor);

        assert!(
            shared.upgrade().is_none(),
            "dropping the public executor handle must stop its worker and release shared state"
        );
    }

    #[test]
    fn dropping_nonfinal_executor_handle_keeps_worker_available() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = SqliteDatabaseExecutor::open(directory.path().join("library.sqlite3"))
            .expect("database opens");
        let peer = executor.clone();

        drop(peer);

        let value = executor
            .with_connection(context("nonfinal_handle_drop"), |connection| {
                connection
                    .connection
                    .query_row("SELECT 1", [], |row| row.get::<_, i64>(0))
                    .map_err(|_| SqliteOperationError::Failed)
            })
            .expect("remaining executor handle keeps the worker available");
        assert_eq!(value, 1);
        executor.shutdown().expect("executor shuts down");
    }

    #[test]
    fn incomplete_shutdown_keeps_worker_owned_until_scoped_reader_and_accepted_work_retire() {
        run_incomplete_shutdown_retirement(false, true);
    }

    #[test]
    fn incomplete_shutdown_without_cleanup_owner_spawn_still_retires_worker() {
        run_incomplete_shutdown_retirement(true, false);
    }

    #[test]
    fn deferred_shutdown_keeps_worker_panic_as_a_failure() {
        run_deferred_shutdown_worker_panic(false);
    }

    #[test]
    fn resumed_shutdown_keeps_worker_panic_as_a_failure() {
        run_deferred_shutdown_worker_panic(true);
    }

    fn run_deferred_shutdown_worker_panic(fail_cleanup_owner_spawn: bool) {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = scoped_value_executor(&directory);
        if fail_cleanup_owner_spawn {
            executor
                .shared
                .fail_cleanup_owner_spawn_for_test
                .store(true, Ordering::Release);
        }
        let cancellation = ObserverCancellationHandle::new();
        let request = executor
            .begin_observer_request(cancellation.clone(), Duration::from_secs(10))
            .expect("observer request is admitted");
        let reader_executor = executor.clone();
        let (reader_started_sender, reader_started_receiver) = mpsc::sync_channel(1);
        let (release_reader_sender, release_reader_receiver) = mpsc::channel();
        let reader = thread::spawn(move || {
            reader_executor.with_observer_read_only_connection_in_request(
                context("panic_during_deferred_shutdown"),
                cancellation,
                request,
                |connection| {
                    connection
                        .connection
                        .query_row(
                            "SELECT profile FROM observer_measurement_fixture WHERE fixture_key = 'scoped-value'",
                            [],
                            |row| row.get::<_, String>(0),
                        )
                        .map_err(|error| operation_error(&error))?;
                    reader_started_sender
                        .send(())
                        .expect("test observes the active scoped snapshot");
                    release_reader_receiver
                        .recv()
                        .map_err(|_| SqliteOperationError::Failed)?;
                    Ok(())
                },
            )
        });
        reader_started_receiver
            .recv_timeout(Duration::from_secs(3))
            .expect("scoped reader has an active WAL snapshot");

        executor
            .shared
            .panic_after_worker_job_for_test
            .store(true, Ordering::Release);
        assert!(
            executor
                .execute_on_worker(context("panic_worker_before_shutdown"), || Ok(()))
                .is_err(),
            "a worker panic must fail its in-flight submission"
        );
        assert!(matches!(
            executor.shutdown(),
            Err(SqliteExecutorError::ObserverCleanupIncomplete)
        ));

        release_reader_sender
            .send(())
            .expect("scoped reader remains available for cleanup");
        assert!(reader.join().expect("reader thread completes").is_err());

        if !fail_cleanup_owner_spawn {
            let cleanup_deadline = Instant::now() + Duration::from_secs(3);
            while !executor
                .shared
                .state
                .lock()
                .expect("shutdown state is available")
                .cleanup_owner
                .as_ref()
                .is_some_and(|cleanup_owner| cleanup_owner.is_finished())
                && Instant::now() < cleanup_deadline
            {
                thread::sleep(Duration::from_millis(10));
            }
        }
        assert!(matches!(
            executor.shutdown(),
            Err(SqliteExecutorError::Internal)
        ));
        assert_eq!(
            executor
                .shared
                .state
                .lock()
                .expect("shutdown state is available")
                .shutdown_progress,
            ShutdownProgress::Failed
        );
        assert!(matches!(
            executor.shutdown(),
            Err(SqliteExecutorError::Internal)
        ));
    }

    fn run_incomplete_shutdown_retirement(
        fail_cleanup_owner_spawn: bool,
        concurrent_shutdown: bool,
    ) {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = scoped_value_executor(&directory);
        let shared = Arc::downgrade(&executor.shared);
        if fail_cleanup_owner_spawn {
            executor
                .shared
                .fail_cleanup_owner_spawn_for_test
                .store(true, Ordering::Release);
        }

        let cancellation = ObserverCancellationHandle::new();
        let request = executor
            .begin_observer_request(cancellation.clone(), Duration::from_secs(10))
            .expect("observer request is admitted");
        let reader_executor = executor.clone();
        let (reader_started_sender, reader_started_receiver) = mpsc::sync_channel(1);
        let (release_reader_sender, release_reader_receiver) = mpsc::channel();
        let reader = thread::spawn(move || {
            reader_executor.with_observer_read_only_connection_in_request(
                context("held_scoped_reader_during_shutdown"),
                cancellation,
                request,
                |connection| {
                    connection
                        .connection
                        .query_row(
                            "SELECT profile FROM observer_measurement_fixture WHERE fixture_key = 'scoped-value'",
                            [],
                            |row| row.get::<_, String>(0),
                        )
                        .map_err(|error| operation_error(&error))?;
                    reader_started_sender
                        .send(())
                        .expect("test observes the active scoped snapshot");
                    release_reader_receiver
                        .recv()
                        .map_err(|_| SqliteOperationError::Failed)?;
                    Ok(())
                },
            )
        });
        reader_started_receiver
            .recv_timeout(Duration::from_secs(3))
            .expect("scoped reader has an active WAL snapshot");

        let (ordinary_started_sender, ordinary_started_receiver) = mpsc::sync_channel(1);
        let (release_ordinary_sender, release_ordinary_receiver) = mpsc::channel();
        let ordinary_executor = executor.clone();
        let ordinary = thread::spawn(move || {
            ordinary_executor.with_connection(
                context("blocked_accepted_ordinary_work"),
                move |_| {
                    ordinary_started_sender
                        .send(())
                        .expect("test observes accepted ordinary work");
                    release_ordinary_receiver
                        .recv()
                        .map_err(|_| SqliteOperationError::Failed)?;
                    Ok(())
                },
            )
        });
        ordinary_started_receiver
            .recv_timeout(Duration::from_secs(3))
            .expect("ordinary work is accepted and running on the worker");

        let started = Instant::now();
        if concurrent_shutdown {
            let shutdown_executor = executor.clone();
            let shutdown_owner = thread::spawn(move || shutdown_executor.shutdown());
            let owner_deadline = Instant::now() + Duration::from_secs(1);
            while executor
                .shared
                .state
                .lock()
                .expect("shutdown progress is available")
                .shutdown_progress
                != ShutdownProgress::InProgress
                && Instant::now() < owner_deadline
            {
                thread::sleep(Duration::from_millis(5));
            }
            let repeated_started = Instant::now();
            assert!(matches!(
                executor.shutdown(),
                Err(SqliteExecutorError::ObserverCleanupIncomplete)
            ));
            assert!(repeated_started.elapsed() < Duration::from_millis(250));
            assert!(matches!(
                shutdown_owner.join().expect("first shutdown owner returns"),
                Err(SqliteExecutorError::ObserverCleanupIncomplete)
            ));
        } else {
            assert!(matches!(
                executor.shutdown(),
                Err(SqliteExecutorError::ObserverCleanupIncomplete)
            ));
            if !fail_cleanup_owner_spawn {
                assert!(matches!(
                    executor.shutdown(),
                    Err(SqliteExecutorError::ObserverCleanupIncomplete)
                ));
            }
        }
        assert!(
            started.elapsed() < Duration::from_secs(4),
            "incomplete cleanup returns within its existing grace: {:?}",
            started.elapsed()
        );
        {
            let state = executor
                .shared
                .state
                .lock()
                .expect("shutdown ownership is observable in the test");
            if fail_cleanup_owner_spawn {
                assert_eq!(state.shutdown_progress, ShutdownProgress::AwaitingWorker);
                assert!(state.join.is_some());
                assert!(state.cleanup_owner.is_none());
            } else {
                assert_eq!(state.shutdown_progress, ShutdownProgress::CleanupOwner);
                assert!(state.join.is_none());
                assert!(state.cleanup_owner.is_some());
            }
        }
        assert!(matches!(
            executor.with_connection(context("rejected_after_incomplete_shutdown"), |_| Ok(())),
            Err(SqliteExecutorError::Shutdown)
        ));

        // Dropping the caller cannot strand the worker or rely on another
        // shutdown call. The accepted callback and scoped snapshot own their
        // normal completion paths until both resources are released.
        drop(executor);
        release_reader_sender
            .send(())
            .expect("scoped reader remains available for cleanup");
        release_ordinary_sender
            .send(())
            .expect("accepted ordinary work remains available for drain");
        assert!(reader.join().expect("reader thread completes").is_err());
        ordinary
            .join()
            .expect("ordinary submitter thread completes")
            .expect("accepted ordinary work drains before worker exit");

        let retirement_deadline = Instant::now() + Duration::from_secs(3);
        while shared.upgrade().is_some() && Instant::now() < retirement_deadline {
            thread::sleep(Duration::from_millis(10));
        }
        assert!(
            shared.upgrade().is_none(),
            "worker releases its shared owner after accepted work drains"
        );

        let checkpoint = rusqlite::Connection::open(directory.path().join("library.sqlite3"))
            .expect("worker connection has been retired");
        let (busy, log_frames, checkpointed_frames) = checkpoint
            .query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |row| {
                Ok((
                    row.get::<_, i64>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, i64>(2)?,
                ))
            })
            .expect("WAL checkpoint completes after reader and worker retirement");
        assert_eq!(busy, 0);
        assert_eq!(log_frames, checkpointed_frames);
    }

    #[test]
    fn cancellation_during_second_snapshot_acquisition_uses_sql_phase_and_reuses_executor() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = SqliteDatabaseExecutor::open(directory.path().join("library.sqlite3"))
            .expect("database opens");
        let cancellation = ObserverCancellationHandle::new();
        let request = executor
            .begin_observer_request(cancellation.clone(), Duration::from_secs(2))
            .expect("observer request is admitted");

        let first_executor = executor.clone();
        let first_cancellation = cancellation.clone();
        let first_result = executor.with_observer_connection_in_request(
            context("first_snapshot_unit"),
            first_cancellation.clone(),
            Arc::clone(&request),
            move |connection| {
                first_executor
                    .with_observer_snapshot(connection, &first_cancellation, |_work| Ok(()))
            },
        );
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Assembly);

        let (phase_sender, phase_receiver) = mpsc::sync_channel(1);
        let (continue_sender, continue_receiver) = mpsc::sync_channel(1);
        let second_executor = executor.clone();
        let second_snapshot_executor = second_executor.clone();
        let second_cancellation = cancellation.clone();
        let second_request = Arc::clone(&request);
        let second = thread::spawn(move || {
            second_executor.with_observer_connection_in_request(
                context("second_snapshot_unit"),
                second_cancellation.clone(),
                second_request,
                move |connection| {
                    second_snapshot_executor.with_observer_snapshot_after_begin_for_test(
                        connection,
                        &second_cancellation,
                        || {
                            let _ = phase_sender.send(second_cancellation.measurement_phase());
                            let _ = continue_receiver.recv_timeout(Duration::from_secs(3));
                        },
                        |_work| Ok(()),
                    )
                },
            )
        });

        let phase_at_snapshot_begin = phase_receiver.recv_timeout(Duration::from_secs(3)).ok();
        let cancellation_recorded = cancellation.cancel().unwrap_or(false);
        let _ = continue_sender.send(());
        let second_result = second.join();
        drop(request);

        let ordinary_result =
            executor.with_connection(context("ordinary_after_snapshot_cancel"), |connection| {
                connection
                    .connection
                    .query_row("SELECT 1", [], |row| row.get::<_, i64>(0))
                    .map_err(|error| operation_error(&error))
            });
        let measurement = cancellation.measurement_snapshot();

        assert!(
            first_result.is_ok(),
            "first snapshot unit failed: {first_result:?}"
        );
        assert_eq!(
            phase_at_snapshot_begin,
            Some(ObserverMeasurementPhase::Sql),
            "the second unit must leave the previous assembly phase before snapshot setup"
        );
        assert!(cancellation_recorded, "cancellation was not recorded");
        assert!(
            matches!(
                second_result,
                Ok(Err(SqliteExecutorError::ObserverCancelled))
            ),
            "expected one cancelled terminal outcome, got {second_result:?}"
        );
        assert_eq!(
            measurement.cancellation_phase,
            Some(ObserverMeasurementPhase::Sql)
        );
        assert!(measurement.snapshot_released_ns.is_some());
        assert!(measurement.interrupt_retired_ns.is_some());
        assert!(measurement.operation_terminated_ns.is_some());
        assert_eq!(
            ordinary_result.expect("ordinary executor remains usable"),
            1
        );
        assert!(
            measurement.cancellation_completed_with_reuse(true),
            "cancellation milestones did not satisfy cleanup ordering: {measurement:?}"
        );
    }

    #[test]
    fn request_timeout_cancels_sql_and_allows_ordinary_executor_reuse() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = SqliteDatabaseExecutor::open(directory.path().join("library.sqlite3"))
            .expect("database opens");
        let cancellation = ObserverCancellationHandle::new();
        let request = executor
            .begin_observer_request(cancellation.clone(), Duration::from_millis(100))
            .expect("observer request is admitted");
        let started = Instant::now();
        let result = executor.with_observer_connection_in_request(
            context("long_observer_read"),
            cancellation,
            request,
            |connection| {
                connection
                    .connection
                    .query_row(
                        "WITH RECURSIVE counter(value) AS (\
                            VALUES(0) UNION ALL \
                            SELECT value + 1 FROM counter WHERE value < 100000000\
                         ) SELECT sum(value) FROM counter",
                        [],
                        |row| row.get::<_, i64>(0),
                    )
                    .map_err(|error| operation_error(&error))
            },
        );

        assert!(
            matches!(result, Err(SqliteExecutorError::ObserverTimedOut)),
            "unexpected observer timeout result: {result:?}"
        );
        assert!(started.elapsed() < Duration::from_secs(2));

        let ordinary = executor
            .with_connection(context("ordinary_after_timeout"), |connection| {
                connection
                    .connection
                    .query_row("SELECT 1", [], |row| row.get::<_, i64>(0))
                    .map_err(|error| operation_error(&error))
            })
            .expect("ordinary executor remains usable");
        assert_eq!(ordinary, 1);
    }

    #[test]
    fn scoped_reader_can_outlive_worker_unit_while_writes_continue_in_wal() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = scoped_value_executor(&directory);

        let cancellation = ObserverCancellationHandle::new();
        let request = executor
            .begin_observer_request(cancellation.clone(), Duration::from_secs(2))
            .expect("observer request is admitted");
        let reader_executor = executor.clone();
        let (snapshot_started_sender, snapshot_started_receiver) =
            mpsc::channel::<Result<i64, String>>();
        let (release_reader_sender, release_reader_receiver) = mpsc::channel();
        let reader_started = Instant::now();
        let reader = thread::spawn(move || {
            reader_executor.with_observer_read_only_connection_in_request(
                context("scoped_reader_over_worker_limit"),
                cancellation,
                request,
                move |connection| {
                    if let Err(error) = connection.connection.execute_batch("BEGIN") {
                        let _ = snapshot_started_sender.send(Err(error.to_string()));
                        return Err(operation_error(&error));
                    }
                    let before: i64 = match connection
                        .connection
                        .query_row(
                            "SELECT CAST(profile AS INTEGER) FROM observer_measurement_fixture WHERE fixture_key = 'scoped-value'",
                            [],
                            |row| row.get(0),
                        )
                    {
                        Ok(value) => value,
                        Err(error) => {
                            let _ = snapshot_started_sender.send(Err(error.to_string()));
                            return Err(operation_error(&error));
                        }
                    };
                    snapshot_started_sender
                        .send(Ok(before))
                        .expect("test remains ready to observe the snapshot");
                    release_reader_receiver
                        .recv_timeout(Duration::from_secs(1))
                        .map_err(|_| SqliteOperationError::Failed)?;
                    let after: i64 = connection
                        .connection
                        .query_row(
                            "SELECT CAST(profile AS INTEGER) FROM observer_measurement_fixture WHERE fixture_key = 'scoped-value'",
                            [],
                            |row| row.get(0),
                        )
                        .map_err(|error| operation_error(&error))?;
                    Ok((before, after))
                },
            )
        });

        let snapshot_value = match snapshot_started_receiver.recv_timeout(Duration::from_secs(1)) {
            Ok(Ok(value)) => value,
            Ok(Err(error)) => panic!("scoped snapshot setup failed: {error}"),
            Err(error) => {
                let reader_result = reader.join().expect("scoped reader thread joins");
                panic!(
                    "scoped snapshot did not start ({error:?}); reader result: {reader_result:?}"
                );
            }
        };
        assert_eq!(snapshot_value, 0);
        executor
            .with_connection(context("write_during_scoped_snapshot"), |connection| {
                connection
                    .connection
                    .execute(
                        "UPDATE observer_measurement_fixture SET profile = '1' WHERE fixture_key = 'scoped-value'",
                        [],
                    )
                    .map_err(|error| operation_error(&error))
            })
            .expect("ordinary WAL write overlaps the scoped read");

        let checkpoint_while_reading = executor
            .with_connection(
                context("checkpoint_while_scoped_snapshot_is_open"),
                |connection| {
                    connection
                        .connection
                        .query_row("PRAGMA wal_checkpoint(PASSIVE)", [], |row| {
                            Ok((
                                row.get::<_, i64>(0)?,
                                row.get::<_, i64>(1)?,
                                row.get::<_, i64>(2)?,
                            ))
                        })
                        .map_err(|error| operation_error(&error))
                },
            )
            .expect("passive checkpoint observes the held snapshot");
        assert_eq!(checkpoint_while_reading.0, 0);
        assert!(
            checkpoint_while_reading.2 < checkpoint_while_reading.1,
            "the open snapshot must prevent checkpointing frames from the concurrent write: {checkpoint_while_reading:?}"
        );

        thread::sleep(Duration::from_millis(175));
        release_reader_sender
            .send(())
            .expect("scoped reader remains blocked on the test gate");
        let scoped_result = reader.join().expect("scoped reader thread joins");
        assert_eq!(
            scoped_result.expect("request-scoped read uses its request deadline"),
            (0, 0),
            "the reader retains one coherent WAL snapshot across the write"
        );
        assert!(reader_started.elapsed() > Duration::from_millis(150));
        assert!(reader_started.elapsed() < Duration::from_secs(2));

        let checkpoint_after_reading = executor
            .with_connection(
                context("checkpoint_after_scoped_snapshot_release"),
                |connection| {
                    connection
                        .connection
                        .query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |row| {
                            Ok((
                                row.get::<_, i64>(0)?,
                                row.get::<_, i64>(1)?,
                                row.get::<_, i64>(2)?,
                            ))
                        })
                        .map_err(|error| operation_error(&error))
                },
            )
            .expect("checkpoint succeeds after scoped reader release");
        assert_eq!(checkpoint_after_reading.0, 0);
        let latest_value = executor
            .with_connection(context("ordinary_after_scoped_read"), |connection| {
                connection
                    .connection
                    .query_row(
                        "SELECT CAST(profile AS INTEGER) FROM observer_measurement_fixture WHERE fixture_key = 'scoped-value'",
                        [],
                        |row| row.get::<_, i64>(0),
                    )
                    .map_err(|error| operation_error(&error))
            })
            .expect("ordinary executor remains reusable");
        assert_eq!(latest_value, 1);
    }

    #[test]
    fn scoped_request_deadline_interrupts_and_releases_snapshot() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = scoped_value_executor(&directory);

        let cancellation = ObserverCancellationHandle::new();
        let request = executor
            .begin_observer_request(cancellation.clone(), Duration::from_millis(100))
            .expect("observer request is admitted");
        let reader_executor = executor.clone();
        let (snapshot_started_sender, snapshot_started_receiver) = mpsc::channel();
        let reader = thread::spawn(move || {
            reader_executor.with_observer_read_only_connection_in_request(
                context("scoped_request_deadline"),
                cancellation,
                request,
                move |connection| {
                    connection
                        .connection
                        .execute_batch("BEGIN")
                        .map_err(|error| operation_error(&error))?;
                    let _: i64 = connection
                        .connection
                        .query_row(
                            "SELECT CAST(profile AS INTEGER) FROM observer_measurement_fixture WHERE fixture_key = 'scoped-value'",
                            [],
                            |row| row.get(0),
                        )
                        .map_err(|error| operation_error(&error))?;
                    snapshot_started_sender
                        .send(())
                        .expect("test remains ready to observe the snapshot");
                    connection
                        .connection
                        .query_row(
                            "WITH RECURSIVE counter(value) AS (\
                                VALUES(0) UNION ALL \
                                SELECT value + 1 FROM counter WHERE value < 1000000000\
                             ) SELECT sum(value) FROM counter",
                            [],
                            |row| row.get::<_, i64>(0),
                        )
                        .map_err(|error| operation_error(&error))
                },
            )
        });
        snapshot_started_receiver
            .recv_timeout(Duration::from_secs(1))
            .expect("scoped snapshot starts before request deadline");
        let started = Instant::now();
        let result = reader.join().expect("scoped deadline thread joins");
        assert!(started.elapsed() < Duration::from_secs(2));
        assert!(
            matches!(result, Err(SqliteExecutorError::ObserverTimedOut)),
            "request deadline must remain active for the scoped reader: {result:?}"
        );

        let checkpoint = executor
            .with_connection(context("checkpoint_after_scoped_timeout"), |connection| {
                connection
                    .connection
                    .query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |row| {
                        Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?))
                    })
                    .map_err(|error| operation_error(&error))
            })
            .expect("checkpoint succeeds after request timeout cleanup");
        assert_eq!(checkpoint, (0, 0));
        executor
            .with_connection(context("ordinary_after_scoped_timeout"), |connection| {
                connection
                    .connection
                    .query_row("SELECT 1", [], |row| row.get::<_, i64>(0))
                    .map_err(|error| operation_error(&error))
            })
            .expect("ordinary executor remains reusable after scoped timeout");
    }

    #[test]
    fn scoped_cancellation_retires_interrupt_and_releases_snapshot() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = scoped_value_executor(&directory);

        let cancellation = ObserverCancellationHandle::new();
        let request = executor
            .begin_observer_request(cancellation.clone(), Duration::from_secs(3))
            .expect("observer request is admitted");
        let reader_executor = executor.clone();
        let reader_cancellation = cancellation.clone();
        let (snapshot_started_sender, snapshot_started_receiver) = mpsc::channel();
        let reader = thread::spawn(move || {
            reader_executor.with_observer_read_only_connection_in_request(
                context("scoped_reader_cancellation"),
                reader_cancellation,
                request,
                move |connection| {
                    connection
                        .connection
                        .execute_batch("BEGIN")
                        .map_err(|error| operation_error(&error))?;
                    let _: i64 = connection
                        .connection
                        .query_row(
                            "SELECT CAST(profile AS INTEGER) FROM observer_measurement_fixture WHERE fixture_key = 'scoped-value'",
                            [],
                            |row| row.get(0),
                        )
                        .map_err(|error| operation_error(&error))?;
                    snapshot_started_sender
                        .send(())
                        .expect("test remains ready to observe the snapshot");
                    connection
                        .connection
                        .query_row(
                            "WITH RECURSIVE counter(value) AS (\
                                VALUES(0) UNION ALL \
                                SELECT value + 1 FROM counter WHERE value < 1000000000\
                             ) SELECT sum(value) FROM counter",
                            [],
                            |row| row.get::<_, i64>(0),
                        )
                        .map_err(|error| operation_error(&error))
                },
            )
        });
        snapshot_started_receiver
            .recv_timeout(Duration::from_secs(1))
            .expect("scoped snapshot starts before cancellation");
        executor
            .with_connection(context("write_during_scoped_cancellation"), |connection| {
                connection
                    .connection
                    .execute(
                        "UPDATE observer_measurement_fixture SET profile = '1' WHERE fixture_key = 'scoped-value'",
                        [],
                    )
                    .map_err(|error| operation_error(&error))
            })
            .expect("ordinary write proceeds during scoped cancellation");
        assert!(cancellation.cancel().expect("cancellation is recorded"));
        let result = reader.join().expect("cancelled scoped reader joins");
        assert!(
            matches!(result, Err(SqliteExecutorError::ObserverCancelled)),
            "scoped read reports cancellation after cleanup: {result:?}"
        );

        let checkpoint = executor
            .with_connection(context("checkpoint_after_scoped_cancel"), |connection| {
                connection
                    .connection
                    .query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |row| {
                        Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?))
                    })
                    .map_err(|error| operation_error(&error))
            })
            .expect("checkpoint succeeds after scoped cancellation cleanup");
        assert_eq!(checkpoint, (0, 0));
        let ordinary = executor
            .with_connection(context("ordinary_after_scoped_cancel"), |connection| {
                connection
                    .connection
                    .query_row(
                        "SELECT CAST(profile AS INTEGER) FROM observer_measurement_fixture WHERE fixture_key = 'scoped-value'",
                        [],
                        |row| row.get::<_, i64>(0),
                    )
                    .map_err(|error| operation_error(&error))
            })
            .expect("ordinary executor is reusable after interrupt retirement");
        assert_eq!(ordinary, 1);
    }

    #[cfg(feature = "test-support")]
    #[test]
    fn shared_worker_still_enforces_useful_work_limit_before_request_deadline() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = SqliteDatabaseExecutor::open(directory.path().join("library.sqlite3"))
            .expect("database opens");
        let cancellation = ObserverCancellationHandle::new();
        cancellation.with_progress_hook_for_tests(|| {
            thread::sleep(Duration::from_millis(10));
        });
        let request = executor
            .begin_observer_request(cancellation.clone(), Duration::from_secs(5))
            .expect("observer request is admitted");
        let started = Instant::now();
        let result = executor.with_observer_connection_in_request(
            context("shared_worker_unit_deadline"),
            cancellation,
            request,
            |connection| {
                connection
                    .connection
                    .query_row(
                        "WITH RECURSIVE counter(value) AS (\
                            VALUES(0) UNION ALL \
                            SELECT value + 1 FROM counter WHERE value < 1000000000\
                         ) SELECT sum(value) FROM counter",
                        [],
                        |row| row.get::<_, i64>(0),
                    )
                    .map_err(|error| operation_error(&error))
            },
        );
        let elapsed = started.elapsed();

        assert!(
            matches!(result, Err(SqliteExecutorError::ObserverTimedOut)),
            "shared worker keeps its useful-work timeout: {result:?}"
        );
        assert!(
            elapsed >= Duration::from_millis(140),
            "elapsed: {elapsed:?}"
        );
        assert!(elapsed < Duration::from_secs(1), "elapsed: {elapsed:?}");
        let ordinary = executor
            .with_connection(context("ordinary_after_shared_timeout"), |connection| {
                connection
                    .connection
                    .query_row("SELECT 1", [], |row| row.get::<_, i64>(0))
                    .map_err(|error| operation_error(&error))
            })
            .expect("interrupt is retired and ordinary executor is reusable");
        assert_eq!(ordinary, 1);
    }
}

#[cfg(all(test, feature = "test-support"))]
mod observer_admission_race_tests {
    use super::{ObserverCancellationHandle, SqliteDatabaseExecutor, SqliteOperationError};
    use argus_application::{OperationContext, OperationName, SubsystemName, TraceId};
    use std::sync::{Arc, Mutex, mpsc};
    use std::thread;
    use std::time::Duration;

    fn context(name: &str) -> OperationContext {
        OperationContext::new(
            TraceId::try_from(76_u128).expect("trace id"),
            SubsystemName::try_from("observer_admission_test").expect("subsystem"),
            OperationName::try_from(name).expect("operation"),
        )
    }

    #[test]
    fn ordinary_work_cannot_overtake_the_reserved_first_observer_unit() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor =
            SqliteDatabaseExecutor::open_with_capacity(directory.path().join("library.sqlite3"), 8)
                .expect("database opens");
        let cancellation = ObserverCancellationHandle::new();
        let request = executor
            .begin_observer_request(cancellation.clone(), Duration::from_secs(5))
            .expect("observer request is admitted");

        let order = Arc::new(Mutex::new(Vec::new()));
        let (attempted_sender, attempted_receiver) = mpsc::channel();
        let (ordinary_sender, ordinary_receiver) = mpsc::channel();
        let ordinary_executor = executor.clone();
        let ordinary_order = Arc::clone(&order);
        let ordinary = thread::spawn(move || {
            attempted_sender
                .send(())
                .expect("attempt receiver remains open");
            let result = ordinary_executor.with_connection_for_tests(
                context("ordinary_after_observer_admission"),
                move |_connection| {
                    ordinary_order.lock().expect("order lock").push("ordinary");
                    Ok::<_, SqliteOperationError>(())
                },
            );
            ordinary_sender
                .send(result)
                .expect("ordinary result receiver remains open");
        });
        attempted_receiver
            .recv()
            .expect("ordinary submission reached its admission boundary");
        let early_ordinary = ordinary_receiver.recv_timeout(Duration::from_millis(100));
        let ordinary_waited = matches!(&early_ordinary, Err(mpsc::RecvTimeoutError::Timeout));

        let observer_order = Arc::clone(&order);
        let observer = executor.with_observer_connection_in_request(
            context("first_observer_unit"),
            cancellation,
            request,
            move |_connection| {
                observer_order.lock().expect("order lock").push("observer");
                Ok::<_, SqliteOperationError>(())
            },
        );
        let ordinary_result = match early_ordinary {
            Ok(result) => result,
            Err(mpsc::RecvTimeoutError::Timeout) => ordinary_receiver
                .recv_timeout(Duration::from_secs(2))
                .expect("ordinary work resumes after the observer unit"),
            Err(error) => panic!("ordinary result channel failed: {error}"),
        };

        assert!(observer.is_ok(), "observer failed: {observer:?}");
        assert_eq!(ordinary_result, Ok(()));
        assert_eq!(
            *order.lock().expect("order lock"),
            ["observer", "ordinary"],
            "ordinary work submitted after observer admission must follow its first unit"
        );
        ordinary.join().expect("ordinary submitter joins");
        executor.shutdown().expect("executor shuts down");
        assert!(
            ordinary_waited,
            "ordinary work was admitted before the first observer unit"
        );
    }
}

#[cfg_attr(
    not(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    )),
    allow(dead_code)
)]
fn callback_job<T, F>(callback: F) -> Job
where
    T: Send + 'static,
    F: FnOnce(&mut SqliteConnection<'_>) -> Result<T, SqliteOperationError> + Send + 'static,
{
    Box::new(move |connection, context| {
        let mut view = SqliteConnection::new(connection, context);
        callback(&mut view)
            .map(|value| Box::new(value) as Box<dyn Any + Send>)
            .map_err(|error| match error {
                SqliteOperationError::Locked => SqliteExecutorError::DatabaseLocked,
                SqliteOperationError::Constraint | SqliteOperationError::Failed => {
                    SqliteExecutorError::Internal
                }
                SqliteOperationError::Application(error) => {
                    SqliteExecutorError::ApplicationCallback(error)
                }
            })
    })
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
fn wait_for_observer_first_unit(shared: &SharedExecutor) -> Result<(), SqliteExecutorError> {
    let mut generation = shared
        .observer_schedule_generation
        .lock()
        .map_err(|_| SqliteExecutorError::Internal)?;
    while shared.observer_first_unit_pending.load(Ordering::Acquire)
        && !shared.closed.load(Ordering::Acquire)
        && !shared.poisoned.load(Ordering::Acquire)
        && !shared.disconnected.load(Ordering::Acquire)
    {
        generation = shared
            .observer_schedule_changed
            .wait(generation)
            .map_err(|_| SqliteExecutorError::Internal)?;
    }
    Ok(())
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
fn notify_observer_schedule_changed(shared: &SharedExecutor) {
    if let Ok(mut generation) = shared.observer_schedule_generation.lock() {
        *generation = generation.wrapping_add(1);
        shared.observer_schedule_changed.notify_all();
    }
}

#[cfg(any(
    feature = "test-support",
    feature = "observer-measurement",
    feature = "observer-v1"
))]
fn wait_for_observer_schedule_change(
    shared: &SharedExecutor,
    observed_generation: u64,
    cancellation: &ObserverCancellationHandle,
    deadline: Instant,
) -> Result<(), SqliteExecutorError> {
    let mut generation = shared
        .observer_schedule_generation
        .lock()
        .map_err(|_| SqliteExecutorError::Internal)?;
    while *generation == observed_generation
        && !cancellation.is_cancelled()
        && !shared.closed.load(Ordering::Acquire)
        && !shared.poisoned.load(Ordering::Acquire)
        && !shared.disconnected.load(Ordering::Acquire)
    {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return Err(SqliteExecutorError::ObserverTimedOut);
        }
        let (next, result) = shared
            .observer_schedule_changed
            .wait_timeout(generation, remaining)
            .map_err(|_| SqliteExecutorError::Internal)?;
        generation = next;
        if result.timed_out() && *generation == observed_generation {
            return Err(SqliteExecutorError::ObserverTimedOut);
        }
    }
    if cancellation.is_cancelled() {
        Err(SqliteExecutorError::ObserverCancelled)
    } else if cancellation.request_timed_out() {
        Err(SqliteExecutorError::ObserverTimedOut)
    } else if shared.poisoned.load(Ordering::Acquire) {
        Err(SqliteExecutorError::Poisoned)
    } else if shared.closed.load(Ordering::Acquire) {
        Err(SqliteExecutorError::Shutdown)
    } else if shared.disconnected.load(Ordering::Acquire) {
        Err(SqliteExecutorError::Disconnected)
    } else {
        Ok(())
    }
}

fn worker_main(
    shared: Arc<SharedExecutor>,
    path: PathBuf,
    receiver: Receiver<Command>,
    startup_sender: mpsc::Sender<Result<MigrationSummary, SqliteExecutorError>>,
    registry: MigrationRegistry,
) {
    IN_DATABASE_WORKER.with(|active| active.set(true));
    if let Ok(mut state) = shared.state.lock() {
        state.worker_id = Some(thread::current().id());
    }
    let connection = Connection::open_with_flags(
        &path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE,
    );
    let mut connection = match connection {
        Ok(connection) => connection,
        Err(error) => {
            let _ = startup_sender.send(Err(
                if matches!(operation_error(&error), SqliteOperationError::Locked) {
                    SqliteExecutorError::DatabaseLocked
                } else {
                    SqliteExecutorError::DatabaseOpenFailed
                },
            ));
            IN_DATABASE_WORKER.with(|active| active.set(false));
            return;
        }
    };
    if let Err(error) = configure_connection(&mut connection) {
        let _ = startup_sender.send(Err(error));
        IN_DATABASE_WORKER.with(|active| active.set(false));
        return;
    }
    let migration_summary = match apply_migrations(&mut connection, &registry) {
        Ok(summary) => summary,
        Err(error) => {
            let _ = startup_sender.send(Err(error));
            IN_DATABASE_WORKER.with(|active| active.set(false));
            return;
        }
    };
    if let Err(error) = super::library_view::install_tracking(&connection) {
        let _ = startup_sender.send(Err(match operation_error(&error) {
            SqliteOperationError::Locked => SqliteExecutorError::DatabaseLocked,
            _ => SqliteExecutorError::Internal,
        }));
        IN_DATABASE_WORKER.with(|active| active.set(false));
        return;
    }
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    if let Ok(identity) = capture_runtime_database_identity(
        &path,
        &connection,
        shared.observer_read_lifecycle.runtime_generation,
    ) && let Ok(mut state) = shared.observer_read_lifecycle.state.lock()
    {
        state.database_identity = Some(identity);
    }
    let _ = startup_sender.send(Ok(migration_summary));
    while let Ok(Command::Work(item)) = receiver.recv() {
        #[cfg(any(
            feature = "test-support",
            feature = "observer-measurement",
            feature = "observer-v1"
        ))]
        notify_observer_schedule_changed(&shared);
        #[cfg(feature = "observer-measurement")]
        let measurement_timing = item.measurement_timing.clone();
        #[cfg(feature = "observer-measurement")]
        if let Some(timing) = &measurement_timing {
            timing.mark_if_unset(&timing.admitted_ns);
            timing.mark(&timing.worker_started_ns);
        }
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            (item.job)(&mut connection, item.context)
        }));
        #[cfg(test)]
        if shared
            .panic_after_worker_job_for_test
            .swap(false, Ordering::AcqRel)
        {
            panic!("controlled worker panic for shutdown reporting");
        }
        #[cfg(feature = "observer-measurement")]
        if let Some(timing) = &measurement_timing {
            timing.mark(&timing.worker_terminal_ns);
        }
        match result {
            Ok(Err(error @ SqliteExecutorError::Poisoned)) => {
                shared.poisoned.store(true, Ordering::Release);
                shared.closed.store(true, Ordering::Release);
                #[cfg(feature = "test-support")]
                notify_test_progress_shared(&shared);
                let _ = item.response.send(Err(error));
                while let Ok(Command::Work(queued)) = receiver.try_recv() {
                    let _ = queued.response.send(Err(SqliteExecutorError::Poisoned));
                }
                #[cfg(any(
                    feature = "test-support",
                    feature = "observer-measurement",
                    feature = "observer-v1"
                ))]
                notify_observer_schedule_changed(&shared);
                break;
            }
            Ok(result) => {
                let _ = item.response.send(result);
            }
            Err(_) => {
                shared.poisoned.store(true, Ordering::Release);
                shared.closed.store(true, Ordering::Release);
                #[cfg(feature = "test-support")]
                notify_test_progress_shared(&shared);
                let _ = item.response.send(Err(SqliteExecutorError::Poisoned));
                while let Ok(Command::Work(queued)) = receiver.try_recv() {
                    let _ = queued.response.send(Err(SqliteExecutorError::Poisoned));
                }
                #[cfg(any(
                    feature = "test-support",
                    feature = "observer-measurement",
                    feature = "observer-v1"
                ))]
                notify_observer_schedule_changed(&shared);
                break;
            }
        }
        #[cfg(any(
            feature = "test-support",
            feature = "observer-measurement",
            feature = "observer-v1"
        ))]
        notify_observer_schedule_changed(&shared);
    }
    #[cfg(any(
        feature = "test-support",
        feature = "observer-measurement",
        feature = "observer-v1"
    ))]
    notify_observer_schedule_changed(&shared);
    if !shared.closed.load(Ordering::Acquire) && !shared.poisoned.load(Ordering::Acquire) {
        shared.disconnected.store(true, Ordering::Release);
        #[cfg(feature = "test-support")]
        notify_test_progress_shared(&shared);
    }
    drop(connection);
    IN_DATABASE_WORKER.with(|active| active.set(false));
}

fn configure_connection(connection: &mut Connection) -> Result<(), SqliteExecutorError> {
    connection
        .execute_batch(
            "PRAGMA foreign_keys = ON;\nPRAGMA journal_mode = WAL;\nPRAGMA synchronous = NORMAL;\nPRAGMA busy_timeout = 5000;\nPRAGMA temp_store = MEMORY;",
        )
        .map_err(|error| match operation_error(&error) {
            SqliteOperationError::Locked => SqliteExecutorError::DatabaseLocked,
            _ => SqliteExecutorError::DatabaseOpenFailed,
        })?;
    let foreign_keys: i64 = connection
        .query_row("PRAGMA foreign_keys", [], |row| row.get(0))
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    let journal_mode: String = connection
        .query_row("PRAGMA journal_mode", [], |row| row.get(0))
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    let busy_timeout: i64 = connection
        .query_row("PRAGMA busy_timeout", [], |row| row.get(0))
        .map_err(|_| SqliteExecutorError::DatabaseOpenFailed)?;
    if foreign_keys != 1 || !journal_mode.eq_ignore_ascii_case("wal") || busy_timeout != 5_000 {
        return Err(SqliteExecutorError::DatabaseOpenFailed);
    }
    Ok(())
}

fn empty_summary() -> MigrationSummary {
    MigrationSummary {
        applied_count: 0,
        current_version: 0,
        outcome: super::migrations::MigrationOutcome::AlreadyCurrent,
    }
}

#[cfg(test)]
mod observer_request_lifecycle_tests {
    use super::*;

    #[test]
    fn request_deadline_only_tightens_and_survives_executor_completion() {
        let cancellation = ObserverCancellationHandle::new();
        let authorized_deadline = Instant::now() + Duration::from_secs(2);
        cancellation.set_deadline(authorized_deadline);
        cancellation.set_deadline(authorized_deadline + Duration::from_secs(20));

        assert_eq!(cancellation.request_deadline(), Some(authorized_deadline));

        cancellation.finish_request();

        assert_eq!(cancellation.request_deadline(), Some(authorized_deadline));
    }

    #[test]
    fn cancellation_remains_available_after_executor_unit_completion() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.finish_unit();

        assert_eq!(cancellation.cancel(), Ok(true));
        assert!(cancellation.is_cancelled());
    }

    #[test]
    fn cancellation_after_executor_completion_prevents_response_commit() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.finish_request();

        assert!(
            cancellation
                .cancel_transport_request()
                .expect("late transport cancellation is recorded"),
            "transport cancellation must remain effective until response commitment"
        );
        assert!(cancellation.is_cancelled());
        assert!(!cancellation.try_commit_response());
        assert!(cancellation.try_commit_cancellation_response());
    }

    #[test]
    fn worker_cancellation_stops_after_executor_completion() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.finish_request();

        assert!(!cancellation.cancel().expect("completed worker operation"));
        assert!(!cancellation.is_cancelled());
    }

    #[test]
    fn committed_response_rejects_later_cancellation() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.finish_request();

        assert!(cancellation.try_commit_response());
        assert!(
            !cancellation
                .cancel_transport_request()
                .expect("committed response is retired")
        );
        assert!(!cancellation.try_commit_response());
        assert!(!cancellation.is_cancelled());
    }

    #[test]
    fn expired_request_deadline_prevents_response_commit() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.finish_request();
        cancellation.set_request_deadline(Instant::now());

        assert!(!cancellation.try_commit_response());
        assert!(cancellation.deadline_exceeded());
        assert!(cancellation.is_cancelled());
    }

    #[test]
    fn fixture_marker_schema_refresh_rejects_unapproved_table_definition() {
        let directory = tempfile::tempdir().expect("temporary database directory");
        let path = directory.path().join("library.sqlite3");
        let executor =
            SqliteDatabaseExecutor::open_with_capacity_and_view_key(path.clone(), 16, [0x76; 32])
                .expect("database opens");
        let connection = rusqlite::Connection::open(&path).expect("second connection opens");
        let schema_version_before_marker = connection
            .query_row("PRAGMA schema_version", [], |row| row.get::<_, i64>(0))
            .expect("schema version is readable");
        connection
            .execute_batch(
                "CREATE TABLE observer_measurement_fixture (
                     fixture_key TEXT PRIMARY KEY,
                     profile TEXT NOT NULL CHECK (length(profile) < 256)
                 )",
            )
            .expect("the test adds an unapproved marker constraint");

        let result = executor
            .refresh_measurement_fixture_schema_identity(&connection, schema_version_before_marker);
        assert!(
            matches!(result, Err(SqliteExecutorError::DatabaseOpenFailed)),
            "a matching table name cannot authorize a different fixture schema: {result:?}"
        );

        drop(connection);
        executor.shutdown().expect("executor shuts down cleanly");
    }
}

#[cfg(all(test, feature = "observer-measurement"))]
mod measurement_timing_tests {
    use super::{MeasurementWorkTiming, SqliteDatabaseExecutor, operation_error};
    use argus_application::{OperationContext, OperationName, SubsystemName, TraceId};
    use std::sync::mpsc;
    use std::thread;
    use std::time::Duration;

    fn context(name: &str) -> OperationContext {
        OperationContext::new(
            TraceId::try_from(76_u128).expect("trace id"),
            SubsystemName::try_from("observer_measurement").expect("subsystem"),
            OperationName::try_from(name).expect("operation"),
        )
    }

    #[test]
    fn late_submitter_does_not_overwrite_worker_admission_boundary() {
        let timing = MeasurementWorkTiming::new(std::sync::Weak::new());

        timing.mark_if_unset(&timing.admitted_ns);
        let worker_admission = timing
            .admitted_ns
            .load(std::sync::atomic::Ordering::Relaxed);
        timing.mark(&timing.worker_started_ns);
        timing.mark_if_unset(&timing.admitted_ns);

        let admitted = timing
            .admitted_ns
            .load(std::sync::atomic::Ordering::Relaxed);
        let worker_started = timing
            .worker_started_ns
            .load(std::sync::atomic::Ordering::Relaxed);
        assert_eq!(admitted, worker_admission);
        assert!(admitted <= worker_started);
    }

    #[test]
    fn measurement_capture_separates_queue_wait_from_worker_execution() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let executor = SqliteDatabaseExecutor::open(directory.path().join("library.sqlite3"))
            .expect("executor opens");
        let blocking_executor = executor.clone();
        let (entered_sender, entered_receiver) = mpsc::channel();
        let (release_sender, release_receiver) = mpsc::channel();
        let blocker = thread::spawn(move || {
            blocking_executor.with_connection(context("measurement_blocker"), move |_| {
                let _ = entered_sender.send(());
                let _ = release_receiver.recv();
                Ok(())
            })
        });
        entered_receiver
            .recv_timeout(Duration::from_secs(2))
            .expect("worker reached the bounded blocker");

        let releaser = thread::spawn(move || {
            thread::sleep(Duration::from_millis(40));
            let _ = release_sender.send(());
        });
        let (query, timing) = executor.measure_next_work_item(|| {
            executor.with_connection(context("measurement_probe"), |connection| {
                connection
                    .connection
                    .query_row("SELECT 1", [], |row| row.get::<_, i64>(0))
                    .map_err(|error| operation_error(&error))
            })
        });

        assert_eq!(query.expect("measured query succeeds"), 1);
        let submitted = timing.submitted_ns.expect("submission timestamp");
        let admitted = timing.admitted_ns.expect("queue admission timestamp");
        let worker_started = timing.worker_started_ns.expect("worker start timestamp");
        let worker_terminal = timing
            .worker_terminal_ns
            .expect("worker terminal timestamp");
        let api_terminal = timing.api_terminal_ns.expect("API terminal timestamp");
        assert!(submitted <= admitted);
        assert!(admitted <= worker_started);
        assert!(worker_started <= worker_terminal);
        assert!(worker_terminal <= api_terminal);
        assert!(
            worker_started.saturating_sub(admitted) >= 15_000_000,
            "the worker wait should include the deliberately blocked interval: {timing:?}"
        );

        blocker
            .join()
            .expect("blocker thread joins")
            .expect("blocker succeeds");
        releaser.join().expect("release thread joins");
        executor.shutdown().expect("executor shuts down");
    }
}
