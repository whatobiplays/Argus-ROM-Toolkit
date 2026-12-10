//! JNI entry points compiled only for the dedicated observer measurement APK.

use std::collections::{HashSet, VecDeque};
use std::fmt::Write as _;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use argus_application::{
    AppearanceSettings, GameId, GetGameResult, ListGamesQuery, LogicalContentUnitOfWork,
    LogicalLibraryQueries, OperationContext, PersistenceError, ThemeMode,
};
use argus_runtime::ApplicationHost;
use argus_runtime::observer_measurement::{
    MeasurementWorkTimingSnapshot, ObserverCancellationHandle, ObserverMeasurementFixtureProfile,
    ObserverMeasurementFixtureProgressEvent, ObserverMeasurementPhase,
    ObserverMeasurementWalCheckpoint, ObserverV1FailureCode, ObserverV1FailureResponseMetadata,
    ObserverV1FailureStage, ObserverV1QueryError, ObserverV1RequestMetadata,
    ObserverV1RequestOperation, ObserverV1ResourceLimits, ObserverV1SerializationError,
    ObserverV1SuccessResponseMetadata, SqliteDatabaseExecutor, SqliteExecutorError,
    SqliteObserverV1Queries, frame_observer_message_v1_bounded,
    serialize_observer_cancel_v1_bounded, serialize_observer_failure_response_v1_bounded,
    serialize_observer_request_v1_bounded,
    serialize_observer_success_response_v1_from_json_bounded,
    take_observer_measurement_resource_estimate,
};
use jni::objects::{JClass, JObjectArray, JString};
use jni::sys::{jboolean, jint, jstring};
use jni::{JNIEnv, JavaVM};

use super::host;

const MAX_RESPONSE_BYTES: usize = 32 * 1024 * 1024;
const MAX_ACCOUNTED_ALLOCATION_BYTES: usize = 128 * 1024 * 1024;
const MAX_FRAME_BYTES: usize = MAX_RESPONSE_BYTES + 4;
const MAX_REQUEST_BYTES: usize = 16 * 1024;
const MAX_RETAINED_JOB_COUNT: usize = 512;
const MAX_MEMBERSHIP_GAME_COUNT: usize = 25_000;
const MAX_PRIOR_LOOKUP_COUNT: usize = 256;
const MEMBERSHIP_PAGE_SIZE: u32 = 128;
const MEASUREMENT_CLEANUP_GRACE: Duration = Duration::from_secs(5);
const MAX_FIXTURE_PROGRESS_EVENTS: usize = 256;
const MAX_REQUEST_INPUT_STRING_BYTES: usize = 14 * 1024;
const MAX_REQUEST_FIELD_UTF16_UNITS: usize = 128;
const MAX_PRIOR_GAME_ID_UTF16_UNITS: usize = 64;
const ORDINARY_MEASUREMENT_OBSERVATIONS: usize = 2_000;
const MAX_ORDINARY_OBSERVER_INTERVALS: usize = 2_048;
const RESOURCE_ADMISSION_REPETITIONS: usize = 3;
const MAX_SCENARIO_REPORT_BYTES: usize = 512 * 1024;
const MEASUREMENT_SCENARIO_WATCH_INTERVAL: Duration = Duration::from_millis(2);
const MEASUREMENT_MEMBERSHIP_REQUEST_TIMEOUT: Duration = Duration::from_secs(90);

static LAST_SCENARIO_REPORT: OnceLock<Mutex<Option<String>>> = OnceLock::new();

fn scenario_report_slot() -> &'static Mutex<Option<String>> {
    LAST_SCENARIO_REPORT.get_or_init(|| Mutex::new(None))
}

fn reset_scenario_report() {
    *scenario_report_slot()
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner) = None;
}

fn publish_scenario_report(report: String) {
    let mut slot = scenario_report_slot()
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    *slot = Some(if report.len() <= MAX_SCENARIO_REPORT_BYTES {
        report
    } else {
        "scenarioReportComplete=false\nscenarioReportFailure=bounded_report_capacity_exceeded\n"
            .to_owned()
    });
}

fn current_scenario_report() -> String {
    scenario_report_slot()
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .clone()
        .unwrap_or_default()
}

fn measurement_elapsed_ns(origin: Instant) -> u64 {
    u64::try_from(origin.elapsed().as_nanos()).unwrap_or(u64::MAX)
}

fn measurement_clock_resolution_ns() -> u64 {
    let mut minimum_positive_tick = u128::MAX;
    for _ in 0..1_024 {
        let start = Instant::now();
        let elapsed = Instant::now().saturating_duration_since(start).as_nanos();
        if elapsed > 0 {
            minimum_positive_tick = minimum_positive_tick.min(elapsed);
        }
    }
    if minimum_positive_tick == u128::MAX {
        0
    } else {
        u64::try_from(minimum_positive_tick).unwrap_or(u64::MAX)
    }
}

fn append_ordinary_timing_row(
    rows: &mut String,
    sample: &OrdinaryTimingSample,
    coordination_wait_ns: u64,
    observer_attempt_index: Option<usize>,
    overlapped_observer: bool,
) {
    if !rows.is_empty() {
        rows.push(';');
    }
    let timing_values = [
        sample.timing.submitted_ns,
        sample.timing.admitted_ns,
        sample.timing.worker_started_ns,
        sample.timing.worker_terminal_ns,
        sample.timing.api_terminal_ns,
    ];
    let _ = write!(
        rows,
        "{},{},{},{},{},{},{},{},{},{},{},{},{},{}",
        sample.api_started_ns,
        sample.api_terminal_ns,
        sample.verification_started_ns.unwrap_or(u64::MAX),
        sample.verification_terminal_ns.unwrap_or(u64::MAX),
        coordination_wait_ns,
        timing_values[0].unwrap_or(u64::MAX),
        timing_values[1].unwrap_or(u64::MAX),
        timing_values[2].unwrap_or(u64::MAX),
        timing_values[3].unwrap_or(u64::MAX),
        timing_values[4].unwrap_or(u64::MAX),
        sample.api_succeeded,
        sample.verified,
        observer_attempt_index
            .map(|index| index.to_string())
            .unwrap_or_else(|| "-1".to_owned()),
        overlapped_observer,
    );
}

/// Keeps each Runtime API interval separate from verification performed after it returns.
struct OrdinaryTimingSample {
    api_started_ns: u64,
    api_terminal_ns: u64,
    verification_started_ns: Option<u64>,
    verification_terminal_ns: Option<u64>,
    timing: MeasurementWorkTimingSnapshot,
    api_succeeded: bool,
    verified: bool,
}

struct PendingOrdinaryTimingSample {
    sample: OrdinaryTimingSample,
    coordination_wait_ns: u64,
}

#[derive(Clone, Copy)]
enum OrdinaryMeasurementKind {
    Read,
    Write,
}

struct OrdinaryMeasurementResult {
    complete: bool,
    report: String,
}

/// Returns a bounded report with a completion flag for the retained outcome.
fn finish_ordinary_measurement(complete: bool, report: String) -> OrdinaryMeasurementResult {
    if report.len() > MAX_SCENARIO_REPORT_BYTES {
        return OrdinaryMeasurementResult {
            complete: false,
            report:
                "ordinaryReportComplete=false\nordinaryFailure=bounded_report_capacity_exceeded\n"
                    .to_owned(),
        };
    }
    OrdinaryMeasurementResult { complete, report }
}

struct MeasurementScenarioState {
    cancelled: AtomicBool,
    next_attempt_id: AtomicU64,
    active_child: Mutex<Option<(u64, ObserverCancellationHandle)>>,
}

#[derive(Clone)]
struct MeasurementScenarioControl {
    parent: ObserverCancellationHandle,
    deadline: Instant,
    state: Arc<MeasurementScenarioState>,
}

/// Owns one bounded scenario and gives each observer request a fresh handle.
struct MeasurementScenarioOwner {
    control: MeasurementScenarioControl,
    stop_monitor: Arc<AtomicBool>,
    monitor: Option<std::thread::JoinHandle<()>>,
}

struct MeasurementScenarioAttempt {
    control: MeasurementScenarioControl,
    id: u64,
    cancellation: ObserverCancellationHandle,
}

impl MeasurementScenarioOwner {
    fn new(parent: ObserverCancellationHandle, deadline: Instant) -> std::io::Result<Self> {
        let control = MeasurementScenarioControl {
            parent,
            deadline,
            state: Arc::new(MeasurementScenarioState {
                cancelled: AtomicBool::new(false),
                next_attempt_id: AtomicU64::new(1),
                active_child: Mutex::new(None),
            }),
        };
        let stop_monitor = Arc::new(AtomicBool::new(false));
        let monitor_control = control.clone();
        let monitor_stop = Arc::clone(&stop_monitor);
        let monitor = std::thread::Builder::new()
            .name("observer-measurement-scenario-watch".into())
            .spawn(move || {
                while !monitor_stop.load(Ordering::Acquire) {
                    if monitor_control.is_cancelled() {
                        break;
                    }
                    std::thread::sleep(MEASUREMENT_SCENARIO_WATCH_INTERVAL);
                }
            })?;
        Ok(Self {
            control,
            stop_monitor,
            monitor: Some(monitor),
        })
    }

    fn control(&self) -> MeasurementScenarioControl {
        self.control.clone()
    }
}

impl Drop for MeasurementScenarioOwner {
    fn drop(&mut self) {
        self.stop_monitor.store(true, Ordering::Release);
        let has_active_child = self
            .control
            .state
            .active_child
            .lock()
            .is_ok_and(|active| active.is_some());
        if has_active_child {
            self.control.cancel();
        }
        if let Some(monitor) = self.monitor.take() {
            let _ = monitor.join();
        }
    }
}

impl MeasurementScenarioControl {
    fn is_cancelled(&self) -> bool {
        if self.state.cancelled.load(Ordering::Acquire) {
            return true;
        }
        if Instant::now() >= self.deadline || self.parent.is_cancelled() {
            self.cancel();
            true
        } else {
            false
        }
    }

    fn begin_attempt(&self, operation_deadline: Instant) -> Option<MeasurementScenarioAttempt> {
        if self.is_cancelled() {
            return None;
        }
        let id = self.state.next_attempt_id.fetch_add(1, Ordering::Relaxed);
        if id == 0 {
            self.cancel();
            return None;
        }
        let cancellation = ObserverCancellationHandle::new();
        cancellation.set_request_deadline(self.deadline.min(operation_deadline));
        let mut active_child = self.state.active_child.lock().ok()?;
        if active_child.is_some() {
            drop(active_child);
            self.cancel();
            return None;
        }
        if self.state.cancelled.load(Ordering::Acquire)
            || Instant::now() >= self.deadline
            || self.parent.is_cancelled()
        {
            drop(active_child);
            self.cancel();
            return None;
        }
        *active_child = Some((id, cancellation.clone()));
        drop(active_child);
        if self.is_cancelled() {
            self.cancel();
            return None;
        }
        Some(MeasurementScenarioAttempt {
            control: self.clone(),
            id,
            cancellation,
        })
    }

    fn cancel(&self) {
        self.state.cancelled.store(true, Ordering::Release);
        let child = self
            .state
            .active_child
            .lock()
            .ok()
            .and_then(|active| active.as_ref().map(|(_, child)| child.clone()));
        if let Some(child) = child {
            let _ = child.cancel();
        }
    }
}

impl MeasurementScenarioAttempt {
    fn cancellation(&self) -> &ObserverCancellationHandle {
        &self.cancellation
    }
}

impl Drop for MeasurementScenarioAttempt {
    fn drop(&mut self) {
        if let Ok(mut active_child) = self.control.state.active_child.lock()
            && active_child.as_ref().is_some_and(|(id, _)| *id == self.id)
        {
            *active_child = None;
        }
    }
}

fn with_measurement_observer_attempt<T>(
    app_host: &ApplicationHost,
    scenario: &MeasurementScenarioControl,
    operation_timeout: Duration,
    operation: impl FnOnce(OperationContext, ObserverCancellationHandle) -> T,
) -> Result<(T, String), ObserverAttemptStartFailure> {
    let (context, _lease) = app_host
        .begin_operation("observer", "measurement")
        .map_err(|_| ObserverAttemptStartFailure {
            reason: ObserverAttemptAdmissionFailure::RuntimeOperationAdmissionFailed,
            runtime_trace_id: None,
        })?;
    let attempt_id = context.trace_id().to_string();
    let operation_deadline = Instant::now()
        .checked_add(operation_timeout)
        .unwrap_or(scenario.deadline);
    let attempt =
        scenario
            .begin_attempt(operation_deadline)
            .ok_or_else(|| ObserverAttemptStartFailure {
                reason: ObserverAttemptAdmissionFailure::ScenarioCancelledOrAttemptNotRetired,
                runtime_trace_id: Some(attempt_id.clone()),
            })?;
    let result = operation(context, attempt.cancellation().clone());
    drop(attempt);
    Ok((result, attempt_id))
}

/// Describes why an overlap attempt could not enter a Runtime operation or scenario.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum ObserverAttemptAdmissionFailure {
    RuntimeOperationAdmissionFailed,
    ScenarioCancelledOrAttemptNotRetired,
}

impl ObserverAttemptAdmissionFailure {
    fn report_code(self) -> &'static str {
        match self {
            Self::RuntimeOperationAdmissionFailed => "runtime_operation_admission_failed",
            Self::ScenarioCancelledOrAttemptNotRetired => {
                "scenario_cancelled_or_attempt_not_retired"
            }
        }
    }
}

/// Keeps admission diagnostics typed and carries a Runtime trace when one exists.
#[derive(Debug)]
struct ObserverAttemptStartFailure {
    reason: ObserverAttemptAdmissionFailure,
    runtime_trace_id: Option<String>,
}

impl std::fmt::Display for ObserverAttemptStartFailure {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(self.reason.report_code())
    }
}

/// Holds the closed failure details written beside a completed overlap interval.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum ObserverAttemptFailure {
    Query {
        code: ObserverV1FailureCode,
        stage: ObserverV1FailureStage,
    },
    Admission(ObserverAttemptAdmissionFailure),
}

fn observer_attempt_failure_from_query_error(
    error: &ObserverV1QueryError,
) -> ObserverAttemptFailure {
    let (code, stage) = failure_for_query_error(error);
    ObserverAttemptFailure::Query { code, stage }
}

/// Records a worker-local attempt identity, its Runtime trace when admitted, and its outcome.
#[derive(Clone)]
struct ObserverAttemptInterval {
    attempt_id: String,
    runtime_trace_id: Option<String>,
    started_ns: u64,
    finished_ns: u64,
    outcome: Result<(), ObserverAttemptFailure>,
}

/// Encodes one bounded row for the host-side overlap report validator.
fn format_observer_attempt_interval(interval: &ObserverAttemptInterval) -> String {
    let (succeeded, failure_kind, failure_code, failure_stage) = match interval.outcome {
        Ok(()) => ("true", "none", "none".to_owned(), "none".to_owned()),
        Err(ObserverAttemptFailure::Query { code, stage }) => {
            ("false", "query", format!("{code:?}"), format!("{stage:?}"))
        }
        Err(ObserverAttemptFailure::Admission(reason)) => (
            "false",
            "admission",
            reason.report_code().to_owned(),
            "Admission".to_owned(),
        ),
    };
    format!(
        "{},{},{},{},{},{},{},{}",
        interval.attempt_id,
        interval.started_ns,
        interval.finished_ns,
        succeeded,
        failure_kind,
        failure_code,
        failure_stage,
        interval.runtime_trace_id.as_deref().unwrap_or("none"),
    )
}

#[derive(Clone, Default)]
struct WalSnapshotProbeState {
    snapshot_hook_started_ns: Option<u64>,
    snapshot_hook_finished_ns: Option<u64>,
    snapshot_owned_during_hook: bool,
    verified_write_count: usize,
    write_timing_complete: bool,
    write_timing_rows: String,
    restoration_verified: bool,
    held_checkpoint_after_writes: Option<ObserverMeasurementWalCheckpoint>,
    held_checkpoint_after_restore: Option<ObserverMeasurementWalCheckpoint>,
}

fn ordinary_measurement_spec(
    operation: &str,
) -> Option<(OrdinaryMeasurementKind, bool, &'static str)> {
    match operation {
        "OrdinaryReadBaseline" => Some((OrdinaryMeasurementKind::Read, false, "Runtime::get_game")),
        "OrdinaryReadMembershipOverlap" => {
            Some((OrdinaryMeasurementKind::Read, true, "Runtime::get_game"))
        }
        "OrdinaryWriteBaseline" => Some((
            OrdinaryMeasurementKind::Write,
            false,
            "Runtime::update_appearance_settings",
        )),
        "OrdinaryWriteMembershipOverlap" => Some((
            OrdinaryMeasurementKind::Write,
            true,
            "Runtime::update_appearance_settings",
        )),
        _ => None,
    }
}

/// Associates a Runtime API interval with the completed observer attempt that overlaps it.
fn associated_observer_attempt(
    intervals: &[ObserverAttemptInterval],
    api_started_ns: u64,
    api_terminal_ns: u64,
) -> Option<(usize, bool)> {
    let mut first_failed_overlap = None;
    for (index, interval) in intervals.iter().enumerate() {
        let overlaps =
            api_started_ns < interval.finished_ns && api_terminal_ns > interval.started_ns;
        if !overlaps {
            continue;
        }
        if interval.outcome.is_ok() {
            return Some((index, true));
        }
        first_failed_overlap.get_or_insert((index, false));
    }
    first_failed_overlap
}

fn finalize_ordinary_timing_rows(
    rows: &mut String,
    pending: &[PendingOrdinaryTimingSample],
    intervals: &[ObserverAttemptInterval],
    require_overlap: bool,
) -> (usize, usize) {
    let mut successful_overlaps = 0;
    let mut unqualified_observations = 0;
    for pending_sample in pending {
        let association = if require_overlap {
            associated_observer_attempt(
                intervals,
                pending_sample.sample.api_started_ns,
                pending_sample.sample.api_terminal_ns,
            )
        } else {
            None
        };
        let overlapped = association.is_some_and(|(_, succeeded)| succeeded);
        if overlapped {
            successful_overlaps += 1;
        } else if require_overlap {
            unqualified_observations += 1;
        }
        append_ordinary_timing_row(
            rows,
            &pending_sample.sample,
            pending_sample.coordination_wait_ns,
            association.map(|(index, _)| index),
            overlapped,
        );
    }
    (successful_overlaps, unqualified_observations)
}

/// Measures full Runtime API calls and correlates successful ObserverV1 work.
/// Executor admission, worker execution, readback, and coordination timings are
/// reported separately; overlap uses only the Runtime API call interval.
fn measure_ordinary_operations(
    app_host: ApplicationHost,
    executor: SqliteDatabaseExecutor,
    operation: &str,
    prior_game_ids: &[GameId],
    cancellation: ObserverCancellationHandle,
    request_deadline: Instant,
    observation_count: usize,
) -> OrdinaryMeasurementResult {
    let Some((kind, require_overlap, api_name)) = ordinary_measurement_spec(operation) else {
        return OrdinaryMeasurementResult {
            complete: false,
            report: "ordinaryReportComplete=false\nordinaryFailure=unsupported_operation\n"
                .to_owned(),
        };
    };
    if observation_count == 0 || observation_count > ORDINARY_MEASUREMENT_OBSERVATIONS {
        return OrdinaryMeasurementResult {
            complete: false,
            report: "ordinaryReportComplete=false\nordinaryFailure=invalid_observation_count\n"
                .to_owned(),
        };
    }
    let Some(game_id) = prior_game_ids.first().cloned() else {
        return OrdinaryMeasurementResult {
            complete: false,
            report: "ordinaryReportComplete=false\nordinaryFailure=verified_fixture_game_missing\n"
                .to_owned(),
        };
    };
    let fixture_game_is_present = matches!(
        app_host.get_game(game_id),
        Ok(GetGameResult::Found(detail)) if detail.game_id() == game_id
    );
    if !fixture_game_is_present {
        return OrdinaryMeasurementResult {
            complete: false,
            report: "ordinaryReportComplete=false\nordinaryFailure=fixture_game_not_found_or_redirected\n"
                .to_owned(),
        };
    }

    let original_settings = match kind {
        OrdinaryMeasurementKind::Read => None,
        OrdinaryMeasurementKind::Write => match app_host.get_appearance_settings() {
            Ok(settings) => Some(settings),
            Err(_) => {
                return OrdinaryMeasurementResult {
                    complete: false,
                    report:
                        "ordinaryReportComplete=false\nordinaryFailure=appearance_read_failed\n"
                            .to_owned(),
                };
            }
        },
    };

    let scenario_owner = if require_overlap {
        match MeasurementScenarioOwner::new(cancellation.clone(), request_deadline) {
            Ok(owner) => Some(owner),
            Err(_) => {
                return OrdinaryMeasurementResult {
                    complete: false,
                    report: "ordinaryReportComplete=false\nordinaryFailure=scenario_monitor_unavailable\n"
                        .to_owned(),
                };
            }
        }
    } else {
        None
    };
    let scenario_control = scenario_owner
        .as_ref()
        .map(MeasurementScenarioOwner::control);
    let origin = Instant::now();
    let clock_resolution_ns = measurement_clock_resolution_ns();
    let stop_observer = Arc::new(AtomicBool::new(false));
    let current_observer_start = Arc::new(AtomicU64::new(0));
    let observer_intervals = Arc::new(Mutex::new(Vec::<ObserverAttemptInterval>::new()));
    let observer_successes = Arc::new(AtomicUsize::new(0));
    let observer_failures = Arc::new(AtomicUsize::new(0));
    let observer_interval_overflow = Arc::new(AtomicBool::new(false));

    let observer_worker = if let Some(scenario_control) = scenario_control.clone() {
        let stop = Arc::clone(&stop_observer);
        let active_start = Arc::clone(&current_observer_start);
        let intervals = Arc::clone(&observer_intervals);
        let successes = Arc::clone(&observer_successes);
        let failures = Arc::clone(&observer_failures);
        let overflow = Arc::clone(&observer_interval_overflow);
        let observer_executor = executor.clone();
        let observer_host = app_host.clone();
        let observer_prior_ids = prior_game_ids.to_vec();
        let observer_origin = origin;
        match std::thread::Builder::new()
            .name("observer-measurement-overlap".into())
            .spawn(move || {
                let mut attempt_ordinal = 0_u64;
                while !stop.load(Ordering::Acquire) && !scenario_control.is_cancelled() {
                    attempt_ordinal = attempt_ordinal.saturating_add(1);
                    let attempt_id = format!("attempt-{attempt_ordinal}");
                    let started_ns = measurement_elapsed_ns(observer_origin).max(1);
                    active_start.store(started_ns, Ordering::Release);
                    let attempt = with_measurement_observer_attempt(
                        &observer_host,
                        &scenario_control,
                        MEASUREMENT_MEMBERSHIP_REQUEST_TIMEOUT,
                        |context, child_cancellation| {
                            SqliteObserverV1Queries::new(observer_executor.clone(), limits())
                                .all_active_library_membership(
                                    context,
                                    &observer_prior_ids,
                                    child_cancellation,
                                )
                        },
                    );
                    let terminal_ns = measurement_elapsed_ns(observer_origin);
                    let (runtime_trace_id, outcome) = match attempt {
                        Ok((Ok(body), runtime_trace_id)) => {
                            drop(body);
                            (Some(runtime_trace_id), Ok(()))
                        }
                        Ok((Err(error), runtime_trace_id)) => (
                            Some(runtime_trace_id),
                            Err(observer_attempt_failure_from_query_error(&error)),
                        ),
                        Err(failure) => (
                            failure.runtime_trace_id,
                            Err(ObserverAttemptFailure::Admission(failure.reason)),
                        ),
                    };
                    let succeeded = outcome.is_ok();
                    let mut recorded = false;
                    if let Ok(mut intervals) = intervals.lock()
                        && intervals.len() < MAX_ORDINARY_OBSERVER_INTERVALS
                    {
                        intervals.push(ObserverAttemptInterval {
                            attempt_id,
                            runtime_trace_id,
                            started_ns,
                            finished_ns: terminal_ns,
                            outcome,
                        });
                        recorded = true;
                    }
                    if !recorded {
                        overflow.store(true, Ordering::Release);
                        stop.store(true, Ordering::Release);
                    }
                    active_start.store(0, Ordering::Release);
                    if succeeded {
                        successes.fetch_add(1, Ordering::AcqRel);
                    } else {
                        failures.fetch_add(1, Ordering::AcqRel);
                        stop.store(true, Ordering::Release);
                    }
                }
            }) {
            Ok(worker) => Some(worker),
            Err(_) => {
                observer_failures.store(1, Ordering::Release);
                stop_observer.store(true, Ordering::Release);
                None
            }
        }
    } else {
        None
    };

    let mut pending_timing_rows = Vec::with_capacity(observation_count);
    let mut successful_samples = 0usize;
    let mut committed_changes = 0usize;
    let mut timing_complete = true;
    let mut coordination_wait_total_ns = 0u64;
    let mut coordination_wait_max_ns = 0u64;
    let mut failure = if require_overlap && observer_worker.is_none() {
        "observer_worker_unavailable"
    } else {
        "none"
    };
    let mut current_settings = original_settings;

    if require_overlap {
        let gate_deadline = request_deadline.min(Instant::now() + Duration::from_secs(5));
        while current_observer_start.load(Ordering::Acquire) == 0
            && Instant::now() < gate_deadline
            && !cancellation.is_cancelled()
        {
            std::thread::yield_now();
        }
        if current_observer_start.load(Ordering::Acquire) == 0 {
            failure = "observer_load_not_started";
        }
    }

    let mut attempted_samples = 0usize;
    while attempted_samples < observation_count
        && failure == "none"
        && Instant::now() < request_deadline
        && !cancellation.is_cancelled()
        && !scenario_control
            .as_ref()
            .is_some_and(MeasurementScenarioControl::is_cancelled)
    {
        let coordination_started = Instant::now();
        if require_overlap {
            while current_observer_start.load(Ordering::Acquire) == 0
                && Instant::now() < request_deadline
                && !cancellation.is_cancelled()
                && observer_failures.load(Ordering::Acquire) == 0
                && !observer_interval_overflow.load(Ordering::Acquire)
            {
                std::thread::yield_now();
            }
            if current_observer_start.load(Ordering::Acquire) == 0 {
                failure = if observer_interval_overflow.load(Ordering::Acquire) {
                    "observer_interval_overflow"
                } else if observer_failures.load(Ordering::Acquire) > 0 {
                    "observer_attempt_failed"
                } else {
                    "observer_load_not_active_for_sample"
                };
                break;
            }
        }
        let coordination_wait_ns =
            u64::try_from(coordination_started.elapsed().as_nanos()).unwrap_or(u64::MAX);

        let (
            api_started_ns,
            api_terminal_ns,
            verification_started_ns,
            verification_terminal_ns,
            api_succeeded,
            verified,
            timing,
        ) = match kind {
            OrdinaryMeasurementKind::Read => {
                let mut api_started_ns = 0;
                let mut api_terminal_ns = 0;
                let (result, timing) = executor.measure_next_work_item(|| {
                    api_started_ns = measurement_elapsed_ns(origin).max(1);
                    let result = app_host.get_game(game_id);
                    api_terminal_ns = measurement_elapsed_ns(origin);
                    result
                });
                let verification_started_ns = measurement_elapsed_ns(origin);
                let verified = matches!(
                    &result,
                    Ok(GetGameResult::Found(detail)) if detail.game_id() == game_id
                );
                let verification_terminal_ns = measurement_elapsed_ns(origin);
                (
                    api_started_ns,
                    api_terminal_ns,
                    Some(verification_started_ns),
                    Some(verification_terminal_ns),
                    result.is_ok(),
                    verified,
                    timing,
                )
            }
            OrdinaryMeasurementKind::Write => {
                let Some(settings_before) = current_settings else {
                    failure = "appearance_original_state_missing";
                    break;
                };
                let target = next_appearance_settings(&settings_before);
                let mut api_started_ns = 0;
                let mut api_terminal_ns = 0;
                let (result, timing) = executor.measure_next_work_item(|| {
                    api_started_ns = measurement_elapsed_ns(origin).max(1);
                    let result = app_host.update_appearance_settings(target);
                    api_terminal_ns = measurement_elapsed_ns(origin);
                    result
                });
                let verification_started_ns = measurement_elapsed_ns(origin);
                let actual = app_host.get_appearance_settings();
                let verification_terminal_ns = measurement_elapsed_ns(origin);
                let verified =
                    result.is_ok() && actual.as_ref().is_ok_and(|value| *value == target);
                current_settings = actual.ok();
                if verified {
                    committed_changes += 1;
                }
                (
                    api_started_ns,
                    api_terminal_ns,
                    Some(verification_started_ns),
                    Some(verification_terminal_ns),
                    result.is_ok(),
                    verified,
                    timing,
                )
            }
        };

        coordination_wait_total_ns =
            coordination_wait_total_ns.saturating_add(coordination_wait_ns);
        coordination_wait_max_ns = coordination_wait_max_ns.max(coordination_wait_ns);

        attempted_samples += 1;
        if api_succeeded && verified {
            successful_samples += 1;
        } else if failure == "none" {
            failure = if !api_succeeded {
                "ordinary_api_failed"
            } else {
                "ordinary_result_not_verified"
            };
        }
        let timing_values = [
            timing.submitted_ns,
            timing.admitted_ns,
            timing.worker_started_ns,
            timing.worker_terminal_ns,
            timing.api_terminal_ns,
        ];
        let timing_boundaries = timing_values.into_iter().collect::<Option<Vec<_>>>();
        let api_timing_valid = api_started_ns > 0
            && api_terminal_ns >= api_started_ns
            && verification_started_ns.is_some_and(|value| value >= api_terminal_ns)
            && verification_terminal_ns
                .zip(verification_started_ns)
                .is_some_and(|(terminal, start)| terminal >= start);
        let executor_timing_valid = timing_boundaries.as_ref().is_some_and(|values| {
            values[0] <= values[1]
                && values[1] <= values[2]
                && values[2] <= values[3]
                && values[3] <= values[4]
        });
        let admission_wait_valid = timing_boundaries
            .as_ref()
            .is_some_and(|values| values[1].saturating_sub(values[0]) <= 250_000_000);
        let row_timing_valid = api_timing_valid && executor_timing_valid && admission_wait_valid;
        if !row_timing_valid && failure == "none" {
            failure = if !api_timing_valid {
                "ordinary_api_or_verification_timing_invalid"
            } else if !executor_timing_valid {
                "ordinary_executor_timing_order_invalid"
            } else {
                "ordinary_admission_wait_over_250ms"
            };
        }
        timing_complete &= row_timing_valid;
        pending_timing_rows.push(PendingOrdinaryTimingSample {
            sample: OrdinaryTimingSample {
                api_started_ns,
                api_terminal_ns,
                verification_started_ns,
                verification_terminal_ns,
                timing,
                api_succeeded,
                verified,
            },
            coordination_wait_ns,
        });
    }
    if attempted_samples != observation_count && failure == "none" {
        failure = if cancellation.is_cancelled()
            || scenario_control
                .as_ref()
                .is_some_and(MeasurementScenarioControl::is_cancelled)
        {
            "measurement_cancelled_or_scenario_deadline"
        } else {
            "ordinary_observation_deadline"
        };
    }

    stop_observer.store(true, Ordering::Release);
    if let Some(worker) = observer_worker {
        let _ = join_after_worker_termination(worker);
    }
    drop(scenario_owner);

    let restoration_verified = if let Some(original) = original_settings {
        app_host.update_appearance_settings(original).is_ok()
            && app_host
                .get_appearance_settings()
                .is_ok_and(|actual| actual == original)
    } else {
        true
    };
    if !restoration_verified && failure == "none" {
        failure = "appearance_restore_not_verified";
    }

    let interval_snapshot = observer_intervals
        .lock()
        .map(|intervals| intervals.clone())
        .unwrap_or_default();
    if require_overlap && observer_failures.load(Ordering::Acquire) > 0 && failure == "none" {
        failure = "observer_attempt_failed";
    }
    if require_overlap && observer_interval_overflow.load(Ordering::Acquire) && failure == "none" {
        failure = "observer_interval_overflow";
    }
    let mut timing_rows = String::with_capacity(256 * 1024);
    let (overlap_samples, unqualified_observations) = finalize_ordinary_timing_rows(
        &mut timing_rows,
        &pending_timing_rows,
        &interval_snapshot,
        require_overlap,
    );
    if unqualified_observations > 0 && failure == "none" {
        failure = "ordinary_api_interval_outside_successful_observer_interval";
    }

    let observer_attempt_count =
        observer_successes.load(Ordering::Acquire) + observer_failures.load(Ordering::Acquire);
    let observer_failure_count = observer_failures.load(Ordering::Acquire);
    let interval_overflow = observer_interval_overflow.load(Ordering::Acquire);
    let intervals = interval_snapshot
        .iter()
        .map(|interval| format!("{},{}", interval.started_ns, interval.finished_ns))
        .collect::<Vec<_>>()
        .join(";");
    let attempt_intervals = interval_snapshot
        .iter()
        .map(format_observer_attempt_interval)
        .collect::<Vec<_>>()
        .join(";");
    let complete = attempted_samples == observation_count
        && successful_samples == observation_count
        && (!require_overlap
            || (overlap_samples == observation_count
                && observer_successes.load(Ordering::Acquire) > 0
                && observer_failure_count == 0
                && !interval_overflow))
        && restoration_verified
        && timing_complete;

    let report = format!(
        "ordinaryTimingSchemaVersion=4\nordinaryApi={api_name}\nordinaryRequestedSamples={observation_count}\nordinaryObservationCount={attempted_samples}\nordinarySuccessfulSamples={successful_samples}\nordinaryCommittedChangeCount={committed_changes}\nordinaryRestorationVerified={restoration_verified}\nordinaryOverlapRequired={require_overlap}\nordinaryOverlapCount={overlap_samples}\nordinaryCoordinationWaitTotalNs={coordination_wait_total_ns}\nordinaryCoordinationWaitMaxNs={coordination_wait_max_ns}\nordinaryClockResolutionNs={clock_resolution_ns}\nordinaryObserverOperation=AllActiveLibraryMembership\nordinaryObserverAttemptCount={observer_attempt_count}\nordinaryObserverSuccessfulCount={}\nordinaryObserverFailureCount={observer_failure_count}\nordinaryObserverIntervalOverflow={interval_overflow}\nordinaryObserverIntervals={intervals}\nordinaryObserverAttemptIntervals={attempt_intervals}\nordinaryTimingComplete={}\nordinaryTimingRows={timing_rows}\nordinaryReportComplete={complete}\nordinaryFailure={failure}\n",
        observer_successes.load(Ordering::Acquire),
        timing_complete && attempted_samples == observation_count,
    );
    finish_ordinary_measurement(complete, report)
}

fn next_appearance_settings(settings: &AppearanceSettings) -> AppearanceSettings {
    let theme_mode = match settings.theme_mode {
        ThemeMode::Light => ThemeMode::Dark,
        ThemeMode::Dark | ThemeMode::System => ThemeMode::Light,
    };
    AppearanceSettings::new(theme_mode)
}

fn append_wal_checkpoint_report(
    report: &mut String,
    prefix: &str,
    checkpoint: Option<ObserverMeasurementWalCheckpoint>,
) -> bool {
    let Some(checkpoint) = checkpoint else {
        let _ = writeln!(report, "{prefix}Available=false");
        return false;
    };
    let _ = writeln!(report, "{prefix}Available=true");
    let _ = writeln!(report, "{prefix}Busy={}", checkpoint.busy);
    let _ = writeln!(report, "{prefix}LogFrames={}", checkpoint.log_frames);
    let _ = writeln!(
        report,
        "{prefix}CheckpointedFrames={}",
        checkpoint.checkpointed_frames
    );
    match checkpoint.wal_file_bytes {
        Some(bytes) => {
            let _ = writeln!(report, "{prefix}WalFileBytes={bytes}");
            checkpoint.busy >= 0
                && checkpoint.log_frames >= 0
                && checkpoint.checkpointed_frames >= 0
        }
        None => {
            let _ = writeln!(report, "{prefix}WalFileBytes=unavailable");
            false
        }
    }
}

fn measure_retained_history_wal_probe(
    executor: SqliteDatabaseExecutor,
    context: OperationContext,
    queries: SqliteObserverV1Queries,
    cancellation: ObserverCancellationHandle,
    java_vm: Option<Arc<JavaVM>>,
) -> Result<Vec<u8>, ObserverV1QueryError> {
    let Some(java_vm) = java_vm else {
        publish_scenario_report(
            "scenarioReportComplete=false\nscenarioReportFailure=clock_unavailable\n".into(),
        );
        return Err(ObserverV1QueryError::ClockUnavailable);
    };
    let started_vm = Arc::clone(&java_vm);
    let finished_vm = Arc::clone(&java_vm);
    measure_retained_history_wal_probe_with_clocks(
        host().clone(),
        executor,
        context,
        queries,
        cancellation,
        move || elapsed_realtime_ms_from_vm(&started_vm),
        move || elapsed_realtime_ms_from_vm(&finished_vm),
    )
}

/// Holds the history reader snapshot only during the probe hook, then reports
/// read ownership and release before the checkpoint observations.
fn measure_retained_history_wal_probe_with_clocks<Started, Finished>(
    app_host: ApplicationHost,
    executor: SqliteDatabaseExecutor,
    context: OperationContext,
    queries: SqliteObserverV1Queries,
    cancellation: ObserverCancellationHandle,
    snapshot_started_clock: Started,
    snapshot_finished_clock: Finished,
) -> Result<Vec<u8>, ObserverV1QueryError>
where
    Started: FnOnce() -> Option<u64> + Send + 'static,
    Finished: FnOnce() -> Option<u64> + Send + 'static,
{
    let original = match app_host.get_appearance_settings() {
        Ok(settings) => settings,
        Err(_) => {
            publish_scenario_report(
                "scenarioReportComplete=false\nscenarioReportFailure=appearance_read_failed\n"
                    .into(),
            );
            return Err(ObserverV1QueryError::InvalidLimits);
        }
    };
    let checkpoint_before = executor
        .observer_measurement_wal_checkpoint(context.clone())
        .ok();
    let state = Arc::new(Mutex::new(WalSnapshotProbeState::default()));
    let hook_state = Arc::clone(&state);
    let hook_executor = executor.clone();
    let hook_context = context.clone();
    let hook_original = original;
    let hook_host = app_host.clone();
    let hook_started = Instant::now();
    let history_result = queries.retained_library_refresh_history_with_snapshot_hook(
        context.clone(),
        snapshot_started_clock,
        snapshot_finished_clock,
        cancellation.clone(),
        move || {
            let hook_started_ns = measurement_elapsed_ns(hook_started);
            let mut verified_write_count = 0usize;
            let mut write_timing_complete = true;
            let mut write_timing_rows = String::with_capacity(512);
            let mut current = hook_original;
            let snapshot_owned_during_hook = true;
            for _ in 0..3 {
                let target = next_appearance_settings(&current);
                let mut api_started_ns = 0;
                let mut api_terminal_ns = 0;
                let (update_result, timing) = hook_executor.measure_next_work_item(|| {
                    api_started_ns = measurement_elapsed_ns(hook_started).max(1);
                    let result = hook_host.update_appearance_settings(target);
                    api_terminal_ns = measurement_elapsed_ns(hook_started);
                    result
                });
                let updated = update_result.is_ok();
                let verification_started_ns = measurement_elapsed_ns(hook_started);
                let actual = hook_host.get_appearance_settings();
                let verification_terminal_ns = measurement_elapsed_ns(hook_started);
                let verified = updated && actual.is_ok_and(|value| value == target);
                let timing_values = [
                    timing.submitted_ns,
                    timing.admitted_ns,
                    timing.worker_started_ns,
                    timing.worker_terminal_ns,
                    timing.api_terminal_ns,
                ];
                let timing_boundaries = timing_values.into_iter().collect::<Option<Vec<_>>>();
                let row_timing_valid = api_started_ns > 0
                    && api_terminal_ns >= api_started_ns
                    && verification_terminal_ns >= verification_started_ns
                    && timing_boundaries.as_ref().is_some_and(|values| {
                        values[0] <= values[1]
                            && values[1] <= values[2]
                            && values[2] <= values[3]
                            && values[3] <= values[4]
                            && values[1].saturating_sub(values[0]) <= 250_000_000
                    });
                append_ordinary_timing_row(
                    &mut write_timing_rows,
                    &OrdinaryTimingSample {
                        api_started_ns,
                        api_terminal_ns,
                        verification_started_ns: Some(verification_started_ns),
                        verification_terminal_ns: Some(verification_terminal_ns),
                        timing,
                        api_succeeded: updated,
                        verified,
                    },
                    0,
                    None,
                    true,
                );
                write_timing_complete &= row_timing_valid;
                if updated && verified {
                    verified_write_count += 1;
                    current = target;
                } else {
                    break;
                }
            }
            let held_checkpoint_after_writes = hook_executor
                .observer_measurement_wal_checkpoint(hook_context.clone())
                .ok();
            let restored = hook_host.update_appearance_settings(hook_original).is_ok()
                && hook_host
                    .get_appearance_settings()
                    .is_ok_and(|actual| actual == hook_original);
            let held_checkpoint_after_restore = hook_executor
                .observer_measurement_wal_checkpoint(hook_context)
                .ok();
            let hook_finished_ns = measurement_elapsed_ns(hook_started);
            if let Ok(mut state) = hook_state.lock() {
                state.snapshot_hook_started_ns = Some(hook_started_ns);
                state.snapshot_hook_finished_ns = Some(hook_finished_ns);
                state.snapshot_owned_during_hook = snapshot_owned_during_hook;
                state.verified_write_count = verified_write_count;
                state.write_timing_complete =
                    write_timing_complete && write_timing_rows.split(';').count() == 3;
                state.write_timing_rows = write_timing_rows;
                state.restoration_verified = restored;
                state.held_checkpoint_after_writes = held_checkpoint_after_writes;
                state.held_checkpoint_after_restore = held_checkpoint_after_restore;
            }
        },
    );
    let history_elapsed_ns = measurement_elapsed_ns(hook_started);
    let checkpoint_after_release = executor.observer_measurement_wal_checkpoint(context).ok();
    let probe = state.lock().map(|state| state.clone()).unwrap_or_default();
    let reader_scope_closed_before_checkpoint = history_result.is_ok()
        && probe.snapshot_owned_during_hook
        && probe.snapshot_hook_started_ns.is_some()
        && probe.snapshot_hook_finished_ns.is_some();

    let mut report = format!(
        "scenarioReportVersion=1\nscenarioType=retained_history_wal_snapshot\nhistorySnapshotProbeElapsedNs={history_elapsed_ns}\nhistorySnapshotOwner=operation_scoped_read_only_transaction\nhistorySnapshotOwnedDuringHook={}\nhistorySnapshotReleasedBeforeCheckpoint={reader_scope_closed_before_checkpoint}\nhistoryOperationComplete={}\nhistoryReaderScopeClosedBeforeCheckpoint={reader_scope_closed_before_checkpoint}\nsnapshotHookStartedNs={}\nsnapshotHookFinishedNs={}\nsnapshotHookWorkDurationNs={}\nsnapshotProbeArtificialCoordinationDelayNs=0\nsnapshotProbeWriteApi=Runtime::update_appearance_settings\nsnapshotProbeWriteCount={}\nsnapshotProbeWritesRequired=3\nsnapshotProbeWriteTimingComplete={}\nsnapshotProbeWriteTimingRows={}\nsnapshotProbeRestorationVerified={}\n",
        probe.snapshot_owned_during_hook,
        history_result.is_ok(),
        probe.snapshot_hook_started_ns.unwrap_or(u64::MAX),
        probe.snapshot_hook_finished_ns.unwrap_or(u64::MAX),
        probe
            .snapshot_hook_started_ns
            .zip(probe.snapshot_hook_finished_ns)
            .map_or(u64::MAX, |(start, finish)| finish.saturating_sub(start)),
        probe.verified_write_count,
        probe.write_timing_complete,
        probe.write_timing_rows,
        probe.restoration_verified,
    );
    let before_valid =
        append_wal_checkpoint_report(&mut report, "walBeforeSnapshot", checkpoint_before);
    let held_valid = append_wal_checkpoint_report(
        &mut report,
        "walWhileSnapshotHeld",
        probe.held_checkpoint_after_writes,
    );
    let held_restored_valid = append_wal_checkpoint_report(
        &mut report,
        "walWhileSnapshotHeldAfterRestore",
        probe.held_checkpoint_after_restore,
    );
    let after_valid = append_wal_checkpoint_report(
        &mut report,
        "walAfterSnapshotRelease",
        checkpoint_after_release,
    );
    let baseline_checkpoint_clean = checkpoint_before
        .is_some_and(|before| before.busy == 0 && before.log_frames == before.checkpointed_frames);
    let wal_growth_observed = baseline_checkpoint_clean
        && probe
            .held_checkpoint_after_writes
            .is_some_and(|held| held.log_frames > held.checkpointed_frames);
    let checkpoint_interference_observed = probe
        .held_checkpoint_after_writes
        .is_some_and(|held| held.checkpointed_frames < held.log_frames);
    let checkpoint_progress_after_release = checkpoint_after_release.is_some_and(|after| {
        after.busy == 0
            && after.log_frames == after.checkpointed_frames
            && probe
                .held_checkpoint_after_writes
                .is_some_and(|held| after.checkpointed_frames > held.checkpointed_frames)
    });
    let complete = history_result.is_ok()
        && probe.snapshot_owned_during_hook
        && reader_scope_closed_before_checkpoint
        && probe.verified_write_count == 3
        && probe.write_timing_complete
        && probe.restoration_verified
        && before_valid
        && held_valid
        && held_restored_valid
        && after_valid
        && wal_growth_observed
        && checkpoint_interference_observed
        && checkpoint_progress_after_release;
    let _ = writeln!(report, "walGrowthObserved={wal_growth_observed}");
    let _ = writeln!(
        report,
        "walCheckpointInterferenceObserved={checkpoint_interference_observed}"
    );
    let _ = writeln!(
        report,
        "walCheckpointProgressAfterRelease={checkpoint_progress_after_release}"
    );
    let _ = writeln!(report, "scenarioReportComplete={complete}");
    let _ = writeln!(
        report,
        "scenarioReportFailure={}",
        if complete {
            "none"
        } else {
            "wal_snapshot_probe_incomplete"
        }
    );
    publish_scenario_report(report);

    match history_result {
        Ok(body) if complete => Ok(body),
        Err(error) => Err(error),
        Ok(_) => Err(ObserverV1QueryError::InvalidLimits),
    }
}

/// A deadline probe is complete only after its read snapshot has been released.
/// Confirms snapshot release completed no later than operation termination.
fn snapshot_released_before_operation_termination(
    snapshot_released_ns: Option<u64>,
    operation_terminated_ns: Option<u64>,
) -> bool {
    snapshot_released_ns
        .zip(operation_terminated_ns)
        .is_some_and(|(released, terminated)| released <= terminated)
}

/// A deadline probe is complete only after its read snapshot has been released.
fn retained_history_deadline_probe_complete(
    expected_timeout: bool,
    deadline_exceeded: bool,
    snapshot_released_before_return: bool,
) -> bool {
    expected_timeout && deadline_exceeded && snapshot_released_before_return
}

fn measure_retained_history_deadline_probe(
    queries: SqliteObserverV1Queries,
    context: OperationContext,
    cancellation: ObserverCancellationHandle,
    java_vm: Option<Arc<JavaVM>>,
) -> Result<Vec<u8>, ObserverV1QueryError> {
    let Some(java_vm) = java_vm else {
        publish_scenario_report(
            "scenarioReportComplete=false\nscenarioReportFailure=clock_unavailable\n".into(),
        );
        return Err(ObserverV1QueryError::ClockUnavailable);
    };
    let started_at = Instant::now();
    let started_vm = Arc::clone(&java_vm);
    let finished_vm = Arc::clone(&java_vm);
    let hook_cancellation = cancellation.clone();
    let result = queries.retained_library_refresh_history_with_snapshot_hook(
        context,
        move || elapsed_realtime_ms_from_vm(&started_vm),
        move || elapsed_realtime_ms_from_vm(&finished_vm),
        cancellation.clone(),
        move || {
            while !hook_cancellation.is_cancelled() {
                std::thread::sleep(Duration::from_millis(1));
            }
        },
    );
    let elapsed_ns = measurement_elapsed_ns(started_at);
    let expected_timeout = matches!(
        &result,
        Err(ObserverV1QueryError::Executor(
            SqliteExecutorError::ObserverTimedOut
        ))
    );
    let deadline_exceeded = cancellation.deadline_exceeded();
    let measurement = cancellation.measurement_snapshot();
    let snapshot_released_before_return = snapshot_released_before_operation_termination(
        measurement.snapshot_released_ns,
        measurement.operation_terminated_ns,
    );
    let complete = retained_history_deadline_probe_complete(
        expected_timeout,
        deadline_exceeded,
        snapshot_released_before_return,
    );
    publish_scenario_report(format!(
        "scenarioReportVersion=1\nscenarioType=retained_history_deadline\nscenarioReportComplete={complete}\nsnapshotDeadlineMs=2000\nsnapshotDeadlineOutcome={}\nsnapshotDeadlineElapsedNs={elapsed_ns}\nsnapshotDeadlineArtificialWait=true\nsnapshotDeadlineArtificialWaitGranularityMs=1\nsnapshotDeadlineExceeded={deadline_exceeded}\nsnapshotReleasedBeforeReturn={}\nscenarioReportFailure={}\n",
        if expected_timeout {
            "ObserverTimedOut"
        } else {
            "unexpected_terminal_outcome"
        },
        snapshot_released_before_return,
        if complete {
            "none"
        } else if !expected_timeout {
            "expected_two_second_timeout_not_observed"
        } else if !deadline_exceeded {
            "history_deadline_not_exceeded"
        } else {
            "snapshot_not_released_before_return"
        },
    ));
    result
}

struct ResourceAdmissionResult {
    complete: bool,
    report: String,
}

fn resource_query_outcome(result: &Result<Vec<u8>, ObserverV1QueryError>) -> &'static str {
    match result {
        Ok(_) => "Complete",
        Err(ObserverV1QueryError::ResourceLimitExceeded) => "ResourceLimitExceeded",
        Err(ObserverV1QueryError::Executor(SqliteExecutorError::ObserverTimedOut)) => {
            "ObserverTimedOut"
        }
        Err(ObserverV1QueryError::Cancelled) => "Cancelled",
        Err(_) => "OtherFailure",
    }
}

fn measure_resource_admission_boundaries(
    app_host: ApplicationHost,
    executor: SqliteDatabaseExecutor,
    prior_game_ids: &[GameId],
    cancellation: ObserverCancellationHandle,
    scenario_deadline: Instant,
    repetitions: usize,
) -> ResourceAdmissionResult {
    if repetitions == 0 || repetitions > RESOURCE_ADMISSION_REPETITIONS {
        return ResourceAdmissionResult {
            complete: false,
            report: "scenarioReportVersion=1\nscenarioType=resource_admission_boundaries\nscenarioReportComplete=false\nscenarioReportFailure=invalid_boundary_repetition_count\n".to_owned(),
        };
    }
    let owner = match MeasurementScenarioOwner::new(cancellation.clone(), scenario_deadline) {
        Ok(owner) => owner,
        Err(_) => {
            return ResourceAdmissionResult {
                complete: false,
                report: "scenarioReportVersion=1\nscenarioType=resource_admission_boundaries\nscenarioReportComplete=false\nscenarioReportFailure=scenario_monitor_unavailable\n".to_owned(),
            };
        }
    };
    let scenario = owner.control();
    let baseline_attempt =
        with_measurement_observer_attempt(
            &app_host,
            &scenario,
            MEASUREMENT_MEMBERSHIP_REQUEST_TIMEOUT,
            |context, child_cancellation| {
                SqliteObserverV1Queries::new(executor.clone(), limits())
                    .all_active_library_membership(context, prior_game_ids, child_cancellation)
            },
        );
    let baseline = match baseline_attempt {
        Ok((result, _)) => result,
        Err(_) => {
            return ResourceAdmissionResult {
                complete: false,
                report: "scenarioReportVersion=1\nscenarioType=resource_admission_boundaries\nscenarioReportComplete=false\nscenarioReportFailure=baseline_membership_attempt_not_admitted\n".to_owned(),
            };
        }
    };
    let baseline_estimate = take_observer_measurement_resource_estimate();
    let (baseline_body, estimate) = match (baseline, baseline_estimate) {
        (Ok(body), Some(estimate)) => (body, estimate),
        _ => {
            return ResourceAdmissionResult {
                complete: false,
                report: "scenarioReportVersion=1\nscenarioType=resource_admission_boundaries\nscenarioReportComplete=false\nscenarioReportFailure=baseline_membership_estimate_unavailable\n".to_owned(),
            };
        }
    };
    let baseline_response_bytes = baseline_body.len();
    drop(baseline_body);
    let Some(response_below) = estimate.response_bytes.checked_sub(1) else {
        return ResourceAdmissionResult {
            complete: false,
            report: "scenarioReportVersion=1\nscenarioType=resource_admission_boundaries\nscenarioReportComplete=false\nscenarioReportFailure=response_boundary_underflow\n".to_owned(),
        };
    };
    let Some(response_above) = estimate.response_bytes.checked_add(1) else {
        return ResourceAdmissionResult {
            complete: false,
            report: "scenarioReportVersion=1\nscenarioType=resource_admission_boundaries\nscenarioReportComplete=false\nscenarioReportFailure=response_boundary_overflow\n".to_owned(),
        };
    };
    let Some(allocation_below) = estimate.accounted_allocation_bytes.checked_sub(1) else {
        return ResourceAdmissionResult {
            complete: false,
            report: "scenarioReportVersion=1\nscenarioType=resource_admission_boundaries\nscenarioReportComplete=false\nscenarioReportFailure=allocation_boundary_underflow\n".to_owned(),
        };
    };
    let Some(allocation_above) = estimate.accounted_allocation_bytes.checked_add(1) else {
        return ResourceAdmissionResult {
            complete: false,
            report: "scenarioReportVersion=1\nscenarioType=resource_admission_boundaries\nscenarioReportComplete=false\nscenarioReportFailure=allocation_boundary_overflow\n".to_owned(),
        };
    };
    if response_above > MAX_RESPONSE_BYTES || allocation_above > MAX_ACCOUNTED_ALLOCATION_BYTES {
        return ResourceAdmissionResult {
            complete: false,
            report: "scenarioReportVersion=1\nscenarioType=resource_admission_boundaries\nscenarioReportComplete=false\nscenarioReportFailure=above_boundary_exceeds_approved_candidate_cap\n".to_owned(),
        };
    }

    let estimate_within_candidate = estimate.response_bytes <= MAX_RESPONSE_BYTES
        && estimate.accounted_allocation_bytes <= MAX_ACCOUNTED_ALLOCATION_BYTES;
    let response_envelope_reached = estimate.response_bytes >= MAX_RESPONSE_BYTES;
    let allocation_envelope_reached =
        estimate.accounted_allocation_bytes >= MAX_ACCOUNTED_ALLOCATION_BYTES;
    let mut report = format!(
        "scenarioReportVersion=1\nscenarioType=resource_admission_boundaries\nresourceBoundaryClassification=lowered_measurement_limits\nresourceResponseLimitBytes={MAX_RESPONSE_BYTES}\nresourceAccountedAllocationLimitBytes={MAX_ACCOUNTED_ALLOCATION_BYTES}\nresourceResponseEnvelopeReached={response_envelope_reached}\nresourceAllocationEnvelopeReached={allocation_envelope_reached}\nbaselineMembershipComplete=true\nbaselineMembershipResultJsonBytes={baseline_response_bytes}\nresourceEstimateResponseBytes={}\nresourceEstimateAccountedAllocationBytes={}\n",
        estimate.response_bytes, estimate.accounted_allocation_bytes
    );
    let mut complete =
        estimate_within_candidate && baseline_response_bytes <= estimate.response_bytes;
    let mut case_count = 0usize;
    for repetition in 1..=repetitions {
        for (case_name, limit, dimension, should_reject) in [
            ("ResponseBelow", response_below, "response", true),
            ("ResponseAt", estimate.response_bytes, "response", false),
            ("ResponseAbove", response_above, "response", false),
            ("AllocationBelow", allocation_below, "allocation", true),
            (
                "AllocationAt",
                estimate.accounted_allocation_bytes,
                "allocation",
                false,
            ),
            ("AllocationAbove", allocation_above, "allocation", false),
        ] {
            case_count += 1;
            let name = format!("{case_name}Rep{repetition}");
            let mut case_limits = limits();
            case_limits = if dimension == "response" {
                case_limits.with_measurement_response_limit(limit)
            } else {
                case_limits.with_measurement_allocation_limit(limit)
            };
            let attempt = with_measurement_observer_attempt(
                &app_host,
                &scenario,
                MEASUREMENT_MEMBERSHIP_REQUEST_TIMEOUT,
                |context, child_cancellation| {
                    SqliteObserverV1Queries::new(executor.clone(), case_limits)
                        .all_active_library_membership(context, prior_game_ids, child_cancellation)
                },
            );
            let (result, attempt_error) = match attempt {
                Ok((result, _)) => (result, None),
                Err(error) => (Err(ObserverV1QueryError::Busy), Some(error)),
            };
            let outcome = attempt_error
                .as_ref()
                .map_or_else(|| resource_query_outcome(&result), |_| "AttemptNotAdmitted");
            let observed_estimate = take_observer_measurement_resource_estimate();
            let estimate_matches = observed_estimate == Some(estimate);
            let response_limit = if dimension == "response" {
                limit
            } else {
                MAX_RESPONSE_BYTES
            };
            let allocation_limit = if dimension == "allocation" {
                limit
            } else {
                MAX_ACCOUNTED_ALLOCATION_BYTES
            };
            let (
                actual_limiting_dimension,
                measured_response_estimate,
                measured_allocation_estimate,
            ) = observed_estimate.map_or(("unavailable", None, None), |observed| {
                let response_exceeded = observed.response_bytes > response_limit;
                let allocation_exceeded = observed.accounted_allocation_bytes > allocation_limit;
                let dimension = match (response_exceeded, allocation_exceeded) {
                    (true, false) => "response",
                    (false, true) => "allocation",
                    (true, true) => "response_and_allocation",
                    (false, false) => "none",
                };
                (
                    dimension,
                    Some(observed.response_bytes),
                    Some(observed.accounted_allocation_bytes),
                )
            });
            let mut actual_json_bytes = None;
            let mut actual_response_body_bytes = None;
            let mut actual_response_frame_bytes = None;
            let mut no_partial_response = false;
            let mut case_valid = false;
            if let Ok(body) = &result {
                actual_json_bytes = Some(body.len());
                case_valid = !should_reject
                    && outcome == "Complete"
                    && estimate_matches
                    && body.len() <= estimate.response_bytes;
                if std::str::from_utf8(body).is_ok() {
                    let metadata = ObserverV1SuccessResponseMetadata {
                        request_id: "00000000000000000000000000000001",
                        connection_id: "00000000000000000000000000000002",
                        attempt_id: "00000000000000000000000000000003",
                        observer_started_elapsed_realtime_ms: 1,
                        observer_finished_elapsed_realtime_ms: 2,
                    };
                    match serialize_observer_success_response_v1_from_json_bounded(
                        body,
                        metadata,
                        MAX_RESPONSE_BYTES,
                        &cancellation,
                    ) {
                        Ok(envelope) => {
                            actual_response_body_bytes = Some(envelope.len());
                            match frame_observer_message_v1_bounded(
                                &envelope,
                                MAX_FRAME_BYTES,
                                &cancellation,
                            ) {
                                Ok(frame) => actual_response_frame_bytes = Some(frame.len()),
                                Err(_) => case_valid = false,
                            }
                        }
                        Err(_) => case_valid = false,
                    }
                } else {
                    case_valid = false;
                }
                complete &= case_valid;
            } else if matches!(&result, Err(ObserverV1QueryError::ResourceLimitExceeded)) {
                no_partial_response = true;
                let expected_dimension = if should_reject { dimension } else { "none" };
                case_valid = should_reject && actual_limiting_dimension == expected_dimension;
            }
            complete &= case_valid;
            let _ = writeln!(report, "resourceCase{name}Limit={limit}");
            let _ = writeln!(report, "resourceCase{name}Dimension={dimension}");
            let _ = writeln!(
                report,
                "resourceCase{name}ActualLimitingDimension={actual_limiting_dimension}"
            );
            let _ = writeln!(
                report,
                "resourceCase{name}MeasuredResponseEstimateBytes={}",
                measured_response_estimate
                    .map_or_else(|| "unavailable".to_owned(), |value| value.to_string())
            );
            let _ = writeln!(
                report,
                "resourceCase{name}MeasuredAllocationEstimateBytes={}",
                measured_allocation_estimate
                    .map_or_else(|| "unavailable".to_owned(), |value| value.to_string())
            );
            let _ = writeln!(report, "resourceCase{name}Outcome={outcome}");
            let _ = writeln!(
                report,
                "resourceCase{name}NoPartialResponse={no_partial_response}"
            );
            if let Some(error) = attempt_error {
                let _ = writeln!(report, "resourceCase{name}AttemptFailure={error}");
            }
            let _ = writeln!(report, "resourceCase{name}Valid={case_valid}");
            let _ = writeln!(
                report,
                "resourceCase{name}EstimateMatches={estimate_matches}"
            );
            let _ = writeln!(
                report,
                "resourceCase{name}ResultJsonBytes={}",
                actual_json_bytes
                    .map_or_else(|| "unavailable".to_owned(), |value| value.to_string())
            );
            let _ = writeln!(
                report,
                "resourceCase{name}ResponseBodyBytes={}",
                actual_response_body_bytes
                    .map_or_else(|| "unavailable".to_owned(), |value| value.to_string())
            );
            let _ = writeln!(
                report,
                "resourceCase{name}ResponseFrameBytes={}",
                actual_response_frame_bytes
                    .map_or_else(|| "unavailable".to_owned(), |value| value.to_string())
            );
        }
    }
    let game_id = prior_game_ids.first().cloned();
    let executor_reuse = if let Some(game_id) = game_id {
        let (result, timing) = executor.measure_next_work_item(|| app_host.get_game(game_id));
        matches!(result, Ok(GetGameResult::Found(detail)) if detail.game_id() == game_id)
            && timing.submitted_ns.is_some()
            && timing.admitted_ns.is_some()
            && timing.worker_started_ns.is_some()
            && timing.worker_terminal_ns.is_some()
            && timing.api_terminal_ns.is_some()
    } else {
        false
    };
    complete &= executor_reuse;
    let _ = writeln!(report, "resourceAdmissionRepetitionCount={repetitions}");
    let _ = writeln!(report, "resourceAdmissionCaseCount={case_count}");
    let _ = writeln!(report, "resourceAdmissionExecutorReuse={executor_reuse}");
    let _ = writeln!(report, "resourceAdmissionReadOnly=true");
    let _ = writeln!(report, "resourceAdmissionComplete={complete}");
    let _ = writeln!(report, "scenarioReportComplete={complete}");
    let _ = writeln!(
        report,
        "scenarioReportFailure={}",
        if complete {
            "none"
        } else {
            "resource_boundary_case_invalid"
        }
    );
    ResourceAdmissionResult { complete, report }
}

#[derive(Default)]
struct FixtureProgressBuffer {
    pending: VecDeque<ObserverMeasurementFixtureProgressEvent>,
    current: Option<(ObserverMeasurementFixtureProgressEvent, Instant)>,
    dropped_event_count: u64,
}

struct FixtureProgressDrain {
    events: Vec<ObserverMeasurementFixtureProgressEvent>,
    current: Option<(ObserverMeasurementFixtureProgressEvent, Instant)>,
    dropped_event_count: u64,
}

static FIXTURE_PROGRESS_BUFFER: OnceLock<Mutex<FixtureProgressBuffer>> = OnceLock::new();

fn fixture_progress_buffer() -> &'static Mutex<FixtureProgressBuffer> {
    FIXTURE_PROGRESS_BUFFER.get_or_init(|| Mutex::new(FixtureProgressBuffer::default()))
}

fn reset_fixture_progress() {
    *fixture_progress_buffer()
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner) = FixtureProgressBuffer::default();
}

fn record_fixture_progress(event: ObserverMeasurementFixtureProgressEvent) {
    let mut buffer = fixture_progress_buffer()
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    buffer.current = Some((event.clone(), Instant::now()));
    let should_queue = event.category != "progress" || event.completed_count.is_multiple_of(16);
    if !should_queue {
        return;
    }
    if buffer.pending.len() == MAX_FIXTURE_PROGRESS_EVENTS {
        buffer.dropped_event_count = buffer.dropped_event_count.saturating_add(1);
    } else {
        buffer.pending.push_back(event);
    }
}

fn drain_fixture_progress() -> FixtureProgressDrain {
    let mut buffer = fixture_progress_buffer()
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner);
    FixtureProgressDrain {
        events: buffer.pending.drain(..).collect(),
        current: buffer.current.clone(),
        dropped_event_count: std::mem::take(&mut buffer.dropped_event_count),
    }
}

#[cfg(test)]
mod fixture_progress_buffer_tests {
    use super::*;

    fn event(
        event_sequence: u64,
        category: &'static str,
        completed_count: u64,
    ) -> ObserverMeasurementFixtureProgressEvent {
        ObserverMeasurementFixtureProgressEvent {
            event_sequence,
            stage: "membership_insert_batches",
            category,
            completed_count,
            total_count: 300,
            elapsed_ms: event_sequence * 10,
            stage_elapsed_ms: Some(event_sequence * 5),
            executor_admission_ms: None,
        }
    }

    #[test]
    fn progress_drain_is_bounded_and_reset_releases_its_state() {
        reset_fixture_progress();
        record_fixture_progress(event(1, "progress", 1));
        let coalesced = drain_fixture_progress();
        assert!(coalesced.events.is_empty());
        assert_eq!(
            coalesced
                .current
                .as_ref()
                .map(|(event, _)| event.completed_count),
            Some(1)
        );

        record_fixture_progress(event(16, "progress", 16));
        let sampled = drain_fixture_progress();
        assert_eq!(sampled.events.len(), 1);
        assert_eq!(sampled.events[0].completed_count, 16);

        for sequence in 1..=(MAX_FIXTURE_PROGRESS_EVENTS as u64 + 1) {
            record_fixture_progress(event(sequence, "completed", sequence));
        }
        let overflow = drain_fixture_progress();
        assert_eq!(overflow.events.len(), MAX_FIXTURE_PROGRESS_EVENTS);
        assert_eq!(overflow.dropped_event_count, 1);
        assert_eq!(
            overflow
                .current
                .as_ref()
                .map(|(event, _)| event.event_sequence),
            Some(MAX_FIXTURE_PROGRESS_EVENTS as u64 + 1)
        );

        reset_fixture_progress();
        let cleared = drain_fixture_progress();
        assert!(cleared.events.is_empty());
        assert!(cleared.current.is_none());
        assert_eq!(cleared.dropped_event_count, 0);
    }
}

fn fixture_progress_payload() -> String {
    let drain = drain_fixture_progress();
    let mut output = String::new();
    for event in drain.events {
        let _ = write!(
            output,
            "event eventSequence={} stage={} category={} completedCount={} totalCount={} elapsedMs={}",
            event.event_sequence,
            event.stage,
            event.category,
            event.completed_count,
            event.total_count,
            event.elapsed_ms,
        );
        if let Some(stage_elapsed_ms) = event.stage_elapsed_ms {
            let _ = write!(output, " stageElapsedMs={stage_elapsed_ms}");
        }
        if let Some(executor_admission_ms) = event.executor_admission_ms {
            let _ = write!(output, " executorAdmissionMs={executor_admission_ms}");
        }
        output.push('\n');
    }

    if let Some((event, updated_at)) = drain.current {
        let last_progress_age_ms =
            u64::try_from(updated_at.elapsed().as_millis()).unwrap_or(u64::MAX);
        let elapsed_ms = event.elapsed_ms.saturating_add(last_progress_age_ms);
        let stage_elapsed_ms = match event.category {
            "started" => Some(last_progress_age_ms),
            "progress" => Some(
                event
                    .stage_elapsed_ms
                    .unwrap_or_default()
                    .saturating_add(last_progress_age_ms),
            ),
            _ => event.stage_elapsed_ms,
        };
        let _ = write!(
            output,
            "snapshot stage={} category={} eventSequence={} completedCount={} totalCount={} elapsedMs={} lastProgressAgeMs={} droppedCount={}",
            event.stage,
            event.category,
            event.event_sequence,
            event.completed_count,
            event.total_count,
            elapsed_ms,
            last_progress_age_ms,
            drain.dropped_event_count,
        );
        if let Some(stage_elapsed_ms) = stage_elapsed_ms {
            let _ = write!(output, " stageElapsedMs={stage_elapsed_ms}");
        }
        if let Some(executor_admission_ms) = event.executor_admission_ms {
            let _ = write!(output, " executorAdmissionMs={executor_admission_ms}");
        }
    } else {
        let _ = write!(
            output,
            "snapshot stage=unavailable category=unavailable eventSequence=0 completedCount=0 totalCount=0 elapsedMs=0 lastProgressAgeMs=0 droppedCount={}",
            drain.dropped_event_count,
        );
    }
    output
}
const MEASUREMENT_WAIT_POLL_INTERVAL: Duration = Duration::from_millis(1);
const QUARANTINE_REAPER_POLL_INTERVAL: Duration = Duration::from_millis(50);
const NATIVE_START_WAIT: Duration = Duration::from_secs(120);

static NEXT_CANCELLATION_ID: AtomicU64 = AtomicU64::new(1);
static ACTIVE_CANCELLATION: OnceLock<Mutex<ActiveCancellationRegistry>> = OnceLock::new();
static LAST_CANCEL_BODY_BYTES: AtomicUsize = AtomicUsize::new(0);
static LAST_CANCEL_FRAME_BYTES: AtomicUsize = AtomicUsize::new(0);
static LAST_CANCEL_SERIALIZATION_NS: AtomicU64 = AtomicU64::new(0);
static LAST_RUN_REPORT: OnceLock<Mutex<String>> = OnceLock::new();

#[derive(Clone)]
struct RequestIdentity {
    request_id: String,
    connection_id: String,
    attempt_id: String,
}

struct ActiveCancellation {
    id: u64,
    handle: ObserverCancellationHandle,
    identity: RequestIdentity,
    request_deadline: Instant,
}

/// Keeps cancellation attached to one queued or active measurement run.
#[derive(Default)]
struct ActiveCancellationRegistry {
    active: Option<ActiveCancellation>,
    run_queued: bool,
    pending_cancel: bool,
}

/// Describes whether a cancel signal was routed, retained, or rejected.
enum CancellationRequest {
    Active(u64, Box<ObserverCancellationHandle>, RequestIdentity),
    Queued,
    Idle,
}

impl ActiveCancellationRegistry {
    fn queue_run(&mut self) -> bool {
        if self.run_queued || self.active.is_some() {
            return false;
        }
        self.run_queued = true;
        true
    }

    fn request_cancellation(&mut self) -> CancellationRequest {
        if let Some(entry) = self.active.as_ref() {
            return CancellationRequest::Active(
                entry.id,
                Box::new(entry.handle.clone()),
                entry.identity.clone(),
            );
        }
        if self.run_queued {
            self.pending_cancel = true;
            return CancellationRequest::Queued;
        }
        CancellationRequest::Idle
    }

    fn install(&mut self, active: ActiveCancellation) -> Option<ObserverCancellationHandle> {
        if !self.run_queued {
            return None;
        }
        let handle = active.handle.clone();
        self.active = Some(active);
        if std::mem::take(&mut self.pending_cancel) {
            Some(handle)
        } else {
            None
        }
    }

    fn finish_active(&mut self, id: u64) {
        if self.active.as_ref().is_some_and(|entry| entry.id == id) {
            self.active = None;
            self.run_queued = false;
            self.pending_cancel = false;
        }
    }

    fn abandon_queued_run(&mut self) {
        if self.active.is_none() {
            self.run_queued = false;
            self.pending_cancel = false;
        }
    }
}

struct ActiveCancellationRegistration {
    id: u64,
    armed: bool,
}

struct QueuedMeasurementRunRegistration;

impl QueuedMeasurementRunRegistration {
    fn claim() -> Option<Self> {
        active_cancellation()
            .lock()
            .ok()
            .filter(|registry| registry.run_queued)
            .map(|_| Self)
    }
}

impl Drop for QueuedMeasurementRunRegistration {
    fn drop(&mut self) {
        if let Ok(mut registry) = active_cancellation().lock() {
            registry.abandon_queued_run();
        }
    }
}

impl ActiveCancellationRegistration {
    fn install(
        handle: ObserverCancellationHandle,
        identity: RequestIdentity,
        request_deadline: Instant,
    ) -> Self {
        let id = NEXT_CANCELLATION_ID.fetch_add(1, Ordering::Relaxed);
        let pending_handle = if let Ok(mut registry) = active_cancellation().lock() {
            registry.install(ActiveCancellation {
                id,
                handle,
                identity: identity.clone(),
                request_deadline,
            })
        } else {
            None
        };
        if let Some(pending_handle) = pending_handle {
            record_cancel_request(&identity);
            let _ = pending_handle.cancel();
        }
        Self { id, armed: true }
    }

    /// Leaves the registry entry for the reaper to clear after worker exit.
    fn disarm(mut self) -> u64 {
        self.armed = false;
        self.id
    }
}

impl Drop for ActiveCancellationRegistration {
    fn drop(&mut self) {
        if self.armed
            && let Ok(mut registry) = active_cancellation().lock()
        {
            registry.finish_active(self.id);
        }
    }
}

/// Returns true only when the worker has exited by the deadline.
fn wait_for_worker_until<T>(worker: &std::thread::JoinHandle<T>, deadline: Instant) -> bool {
    while !worker.is_finished() {
        let remaining = deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return worker.is_finished();
        }
        std::thread::sleep(MEASUREMENT_WAIT_POLL_INTERVAL.min(remaining));
    }
    true
}

/// Polls until the worker has exited, keeping its supervisor alive meanwhile.
fn wait_for_worker_termination<T>(worker: &std::thread::JoinHandle<T>) {
    while !worker.is_finished() {
        std::thread::sleep(MEASUREMENT_WAIT_POLL_INTERVAL);
    }
}

/// Collects the worker result after the worker has exited.
fn join_after_worker_termination<T>(worker: std::thread::JoinHandle<T>) -> std::thread::Result<T> {
    wait_for_worker_termination(&worker);
    worker.join()
}

fn wait_for_measurement_phase_gate() -> bool {
    let start_deadline = Instant::now() + NATIVE_START_WAIT;
    loop {
        let active = active_cancellation().lock().ok().map(|registry| {
            (
                registry
                    .active
                    .as_ref()
                    .map(|entry| (entry.handle.clone(), entry.request_deadline)),
                registry.run_queued,
            )
        });
        let Some((active, run_queued)) = active else {
            return false;
        };
        if let Some((cancellation, request_deadline)) = active {
            while Instant::now() < request_deadline {
                if cancellation.measurement_phase_gate_waiting() {
                    return true;
                }
                if cancellation.is_cancelled()
                    || cancellation.measurement_phase() == ObserverMeasurementPhase::Complete
                {
                    return false;
                }
                let remaining = request_deadline.saturating_duration_since(Instant::now());
                if remaining.is_zero() {
                    return false;
                }
                std::thread::sleep(MEASUREMENT_WAIT_POLL_INTERVAL.min(remaining));
            }
            return false;
        }
        if !run_queued {
            return false;
        }
        let remaining = start_deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            return false;
        }
        std::thread::sleep(MEASUREMENT_WAIT_POLL_INTERVAL.min(remaining));
    }
}

fn request_measurement_cancellation(
    cancellation: &ObserverCancellationHandle,
    identity: &RequestIdentity,
) {
    if !cancellation.is_cancelled() {
        let _ = record_cancel_request(identity);
        let _ = cancellation.cancel();
    }
    cancellation.release_measurement_phase_gate();
}

fn active_cancellation() -> &'static Mutex<ActiveCancellationRegistry> {
    ACTIVE_CANCELLATION.get_or_init(|| Mutex::new(ActiveCancellationRegistry::default()))
}

fn limits() -> ObserverV1ResourceLimits {
    ObserverV1ResourceLimits::new(
        MAX_RESPONSE_BYTES,
        MAX_RETAINED_JOB_COUNT,
        MAX_MEMBERSHIP_GAME_COUNT,
        MAX_PRIOR_LOOKUP_COUNT,
        MEMBERSHIP_PAGE_SIZE,
    )
}

#[derive(Default)]
struct RequestStringBudget {
    bytes: usize,
}

impl RequestStringBudget {
    fn charge(&mut self, bytes: usize) -> Result<(), ()> {
        let total = self.bytes.checked_add(bytes).ok_or(())?;
        if total > MAX_REQUEST_INPUT_STRING_BYTES {
            return Err(());
        }
        self.bytes = total;
        Ok(())
    }
}

fn checked_java_string_length(length: i32, maximum: usize) -> Result<usize, ()> {
    let length = usize::try_from(length).map_err(|_| ())?;
    (length <= maximum).then_some(length).ok_or(())
}

fn read_java_string_bounded(
    env: &mut JNIEnv<'_>,
    value: &JString<'_>,
    max_utf16_units: usize,
    max_utf8_bytes: usize,
    budget: Option<&mut RequestStringBudget>,
) -> Result<String, ()> {
    let java_length = env
        .call_method(value, "length", "()I", &[])
        .map_err(|_| ())?
        .i()
        .map_err(|_| ())?;
    let units = checked_java_string_length(java_length, max_utf16_units)?;
    let java_value = env.get_string(value).map_err(|_| ())?;
    let owned: String = java_value.into();
    if owned.len() > max_utf8_bytes || owned.len() > units.saturating_mul(4) {
        return Err(());
    }
    if let Some(budget) = budget {
        budget.charge(owned.len())?;
    }
    Ok(owned)
}

fn read_java_string(env: &mut JNIEnv<'_>, value: &JString<'_>) -> Result<String, ()> {
    read_java_string_bounded(
        env,
        value,
        MAX_REQUEST_FIELD_UTF16_UNITS,
        MAX_REQUEST_FIELD_UTF16_UNITS * 4,
        None,
    )
}

/// Checks the prior-ID limit before the JNI array is copied into Rust memory.
fn checked_prior_game_id_count(length: i32) -> Result<usize, ()> {
    let count = usize::try_from(length).map_err(|_| ())?;
    if count > MAX_PRIOR_LOOKUP_COUNT {
        return Err(());
    }
    Ok(count)
}

fn read_java_string_array(
    env: &mut JNIEnv<'_>,
    values: &JObjectArray<'_>,
    budget: &mut RequestStringBudget,
) -> Result<Vec<String>, ()> {
    let length = env.get_array_length(values).map_err(|_| ())?;
    let count = checked_prior_game_id_count(length)?;
    let mut strings = Vec::new();
    strings.try_reserve_exact(count).map_err(|_| ())?;
    for index in 0..length {
        let value = env
            .get_object_array_element(values, index)
            .map_err(|_| ())?;
        strings.push(read_java_string_bounded(
            env,
            &JString::from(value),
            MAX_PRIOR_GAME_ID_UTF16_UNITS,
            MAX_PRIOR_GAME_ID_UTF16_UNITS,
            Some(budget),
        )?);
    }
    Ok(strings)
}

/// Converts the bounded prior-ID input before the observer worker is queued.
fn parse_prior_game_ids(values: &[String]) -> Result<Vec<GameId>, ()> {
    if values.len() > MAX_PRIOR_LOOKUP_COUNT {
        return Err(());
    }
    let mut seen = HashSet::new();
    seen.try_reserve(values.len()).map_err(|_| ())?;
    let mut ids = Vec::new();
    ids.try_reserve_exact(values.len()).map_err(|_| ())?;
    for value in values {
        let id = GameId::try_from(value.as_str()).map_err(|_| ())?;
        if !seen.insert(id) {
            return Err(());
        }
        ids.push(id);
    }
    Ok(ids)
}

fn return_java_string(env: &mut JNIEnv<'_>, value: &str) -> jstring {
    env.new_string(value)
        .map(JString::into_raw)
        .unwrap_or(std::ptr::null_mut())
}

fn failure_for_query_error(
    error: &ObserverV1QueryError,
) -> (ObserverV1FailureCode, ObserverV1FailureStage) {
    use ObserverV1FailureCode as Code;
    use ObserverV1FailureStage as Stage;
    match error {
        ObserverV1QueryError::ResourceLimitExceeded => {
            (Code::ResourceLimitExceeded, Stage::Assemble)
        }
        ObserverV1QueryError::MissingJob => (Code::IncompleteHistory, Stage::Read),
        ObserverV1QueryError::InvalidMembershipResult
        | ObserverV1QueryError::IncompleteMembership => {
            (Code::IncompleteMembership, Stage::Assemble)
        }
        ObserverV1QueryError::InvalidLimits | ObserverV1QueryError::DuplicatePriorGameId => {
            (Code::MalformedRequest, Stage::Validate)
        }
        ObserverV1QueryError::ClockUnavailable => (Code::InternalError, Stage::Read),
        ObserverV1QueryError::FixtureProfileConflict
        | ObserverV1QueryError::FixtureManifestMismatch => {
            (Code::IncompleteEvidence, Stage::Validate)
        }
        ObserverV1QueryError::InvalidFixtureProfile => (Code::MalformedRequest, Stage::Validate),
        ObserverV1QueryError::Cancelled => (Code::Cancelled, Stage::Cancel),
        ObserverV1QueryError::Busy => (Code::Busy, Stage::Read),
        ObserverV1QueryError::Application(error) => match error {
            argus_application::ApplicationPortError::LibraryViewStale => {
                (Code::StaleLibraryView, Stage::Read)
            }
            argus_application::ApplicationPortError::LibraryViewTokenInvalid => {
                (Code::InvalidLibraryViewToken, Stage::Validate)
            }
            argus_application::ApplicationPortError::Persistence(
                PersistenceError::DatabaseLocked,
            ) => (Code::Busy, Stage::Read),
            argus_application::ApplicationPortError::Persistence(PersistenceError::Cancelled) => {
                (Code::Cancelled, Stage::Cancel)
            }
            argus_application::ApplicationPortError::LibraryViewUnavailable
            | argus_application::ApplicationPortError::Persistence(_) => {
                (Code::IncompleteMembership, Stage::Read)
            }
            argus_application::ApplicationPortError::EventRecording => {
                (Code::InternalError, Stage::Read)
            }
        },
        ObserverV1QueryError::Executor(_) => (Code::InternalError, Stage::Read),
        ObserverV1QueryError::Serialization(_) => (Code::InternalError, Stage::Serialize),
    }
}

fn fixture_output(
    fixture: argus_runtime::observer_measurement::ObserverMeasurementFixtureIds,
) -> String {
    let manifest = fixture.manifest;
    let mut output = String::with_capacity(fixture.prior_game_ids.len() * 34 + 512);
    let _ = writeln!(output, "manifest.profileId={}", manifest.profile_id);
    let _ = writeln!(
        output,
        "manifest.fixtureVersion={}",
        manifest.fixture_version
    );
    let _ = writeln!(
        output,
        "manifest.relationshipsValid={}",
        manifest.relationships_valid
    );
    let _ = writeln!(
        output,
        "manifest.activeGameCount={}",
        manifest.active_game_count
    );
    let _ = writeln!(
        output,
        "manifest.membershipCount={}",
        manifest.membership_count
    );
    let _ = writeln!(output, "manifest.identityCount={}", manifest.identity_count);
    let _ = writeln!(
        output,
        "manifest.identitiesPerGame={}",
        manifest.identities_per_game
    );
    let _ = writeln!(
        output,
        "manifest.gameTitleLength={}",
        manifest.game_title_length
    );
    let _ = writeln!(
        output,
        "manifest.sourceLocationLength={}",
        manifest.source_location_length
    );
    let _ = writeln!(
        output,
        "manifest.membershipIdentityBindingCount={}",
        manifest.membership_identity_binding_count
    );
    let _ = writeln!(
        output,
        "manifest.deterministicMembershipIdentityCount={}",
        manifest.deterministic_membership_identity_count
    );
    let _ = writeln!(
        output,
        "manifest.libraryRootCount={}",
        manifest.library_root_count
    );
    let _ = writeln!(
        output,
        "manifest.retainedJobCount={}",
        manifest.retained_job_count
    );
    let _ = writeln!(output, "manifest.scanRunCount={}", manifest.scan_run_count);
    let _ = writeln!(
        output,
        "manifest.requestedTargetCount={}",
        manifest.requested_target_count
    );
    let _ = writeln!(
        output,
        "manifest.admittedTargetCount={}",
        manifest.admitted_target_count
    );
    let _ = writeln!(
        output,
        "manifest.excludedTargetCount={}",
        manifest.excluded_target_count
    );
    let _ = writeln!(
        output,
        "manifest.retryLinkCount={}",
        manifest.retry_link_count
    );
    let _ = writeln!(
        output,
        "manifest.priorLookupCount={}",
        manifest.prior_lookup_count
    );
    let _ = writeln!(
        output,
        "manifest.priorActiveCount={}",
        manifest.prior_active_count
    );
    let _ = writeln!(
        output,
        "manifest.priorRedirectCount={}",
        manifest.prior_redirect_count
    );
    let _ = writeln!(
        output,
        "manifest.priorAbsentCount={}",
        manifest.prior_absent_count
    );
    let _ = writeln!(
        output,
        "jobRunId={}",
        fixture.get_job_run_id.unwrap_or_default()
    );
    let _ = write!(output, "priorGameIds={}", fixture.prior_game_ids.join(","));
    output
}

fn report_slot() -> &'static Mutex<String> {
    LAST_RUN_REPORT.get_or_init(|| Mutex::new(String::new()))
}

fn optional_ns(value: Option<u64>) -> String {
    value.map_or_else(|| "none".to_owned(), |value| value.to_string())
}

fn failure_response(
    request_id: &str,
    connection_id: &str,
    attempt_id: &str,
    code: ObserverV1FailureCode,
    stage: ObserverV1FailureStage,
) -> Vec<u8> {
    let terminal_encoder = ObserverCancellationHandle::new();
    terminal_encoder.set_request_deadline(Instant::now() + MEASUREMENT_CLEANUP_GRACE);
    serialize_observer_failure_response_v1_bounded(
        ObserverV1FailureResponseMetadata {
            request_id,
            connection_id,
            attempt_id,
            code,
            stage,
            application_error: None,
        },
        MAX_RESPONSE_BYTES,
        &terminal_encoder,
    )
    .unwrap_or_else(|_| {
        format!(
            "{{\"protocol_id\":\"argus.product-observer\",\"protocol_version\":1,\
             \"request_id\":\"{request_id}\",\"connection_id\":\"{connection_id}\",\
             \"attempt_id\":\"{attempt_id}\",\"outcome\":{{\"kind\":\"Failure\",\
             \"code\":\"InternalError\",\"stage\":\"Serialize\"}}}}"
        )
        .into_bytes()
    })
}

fn frame_terminal_response_body(body: &[u8]) -> Result<Vec<u8>, ObserverV1SerializationError> {
    let terminal_encoder = ObserverCancellationHandle::new();
    terminal_encoder.set_request_deadline(Instant::now() + MEASUREMENT_CLEANUP_GRACE);
    frame_observer_message_v1_bounded(body, MAX_FRAME_BYTES, &terminal_encoder)
}

fn request_terminal_failure(
    cancellation: &ObserverCancellationHandle,
) -> Option<(ObserverV1FailureCode, ObserverV1FailureStage)> {
    if cancellation.deadline_exceeded() {
        Some((
            ObserverV1FailureCode::TimedOut,
            ObserverV1FailureStage::Cancel,
        ))
    } else if cancellation.is_cancelled() {
        Some((
            ObserverV1FailureCode::Cancelled,
            ObserverV1FailureStage::Cancel,
        ))
    } else {
        None
    }
}

fn response_success_is_allowed(cancellation: &ObserverCancellationHandle) -> bool {
    request_terminal_failure(cancellation).is_none()
}

/// Builds a success value only while the request is live and checks again before returning it.
fn publish_success_if_live<T>(
    cancellation: &ObserverCancellationHandle,
    publish: impl FnOnce() -> T,
) -> Result<T, (ObserverV1FailureCode, ObserverV1FailureStage)> {
    if let Some(failure) = request_terminal_failure(cancellation) {
        return Err(failure);
    }
    let value = publish();
    if let Some(failure) = request_terminal_failure(cancellation) {
        drop(value);
        return Err(failure);
    }
    Ok(value)
}

fn deadline_response_body(
    cancellation: &ObserverCancellationHandle,
    request_id: &str,
    connection_id: &str,
    attempt_id: &str,
    operation_response_body: Vec<u8>,
    operation_response_succeeded: bool,
) -> (Vec<u8>, bool) {
    if let Some((code, stage)) = request_terminal_failure(cancellation) {
        (
            failure_response(request_id, connection_id, attempt_id, code, stage),
            false,
        )
    } else {
        (operation_response_body, operation_response_succeeded)
    }
}

// JNI exports opt in locally because their linker attributes are unsafe.
#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeRuntimeReady(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
) -> jboolean {
    match host().try_current_state() {
        Ok(state) if state.lifecycle() == argus_runtime::RuntimeLifecycle::Ready => 1,
        _ => 0,
    }
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
/// Shuts down the shared application runtime and reports whether its drain completed.
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeGeneralShutdown(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
) -> jstring {
    let shutdown_result = host().general_shutdown();
    let shutdown_incomplete = host().shutdown_was_incomplete();
    let report = match shutdown_result {
        Ok(()) => format!("shutdownResult=ok\nshutdownWasIncomplete={shutdown_incomplete}\n"),
        Err(error) => format!(
            "shutdownResult=error\nshutdownError={error:?}\nshutdownWasIncomplete={shutdown_incomplete}\n"
        ),
    };
    return_java_string(&mut env, &report)
}

fn fixture_error_category(error: &ObserverV1QueryError) -> &'static str {
    match error {
        ObserverV1QueryError::FixtureProfileConflict => "FixtureProfileConflict",
        ObserverV1QueryError::FixtureManifestMismatch => "FixtureManifestMismatch",
        ObserverV1QueryError::InvalidFixtureProfile => "InvalidFixtureProfile",
        ObserverV1QueryError::ResourceLimitExceeded => "ResourceLimitExceeded",
        ObserverV1QueryError::Busy => "ExecutorBusy",
        ObserverV1QueryError::Application(_) => "ApplicationQueryFailure",
        ObserverV1QueryError::Executor(_) => "ExecutorFailure",
        ObserverV1QueryError::Serialization(_) => "SerializationFailure",
        ObserverV1QueryError::Cancelled => "FixtureOperationCancelled",
        _ => "NativeFixtureError",
    }
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativePrepareFixture(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    profile_id: JString<'_>,
) -> jstring {
    reset_fixture_progress();
    let Ok(profile_id) = read_java_string(&mut env, &profile_id) else {
        return return_java_string(&mut env, "ERROR:InvalidFixtureProfile");
    };
    let Some(profile) = ObserverMeasurementFixtureProfile::named(&profile_id) else {
        return return_java_string(&mut env, "ERROR:InvalidFixtureProfile");
    };

    let prepared = host().with_observer_measurement_executor(|executor, context| {
        SqliteObserverV1Queries::new(executor, limits())
            .prepare_deterministic_fixture_with_progress(context, profile, record_fixture_progress)
    });
    let value = match prepared {
        Ok(Ok(fixture)) => fixture_output(fixture),
        Ok(Err(error)) => format!("ERROR:{}", fixture_error_category(&error)),
        Err(_) => "ERROR:RuntimeNotReady".into(),
    };
    return_java_string(&mut env, &value)
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeDrainFixtureProgress(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
) -> jstring {
    let payload = fixture_progress_payload();
    return_java_string(&mut env, &payload)
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeClearFixtureProgress(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
) {
    reset_fixture_progress();
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeValidateFixture(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    profile_id: JString<'_>,
) -> jstring {
    reset_fixture_progress();
    let Ok(profile_id) = read_java_string(&mut env, &profile_id) else {
        return return_java_string(&mut env, "ERROR:InvalidFixtureProfile");
    };
    let Some(profile) = ObserverMeasurementFixtureProfile::named(&profile_id) else {
        return return_java_string(&mut env, "ERROR:InvalidFixtureProfile");
    };
    let validated = host().with_observer_measurement_executor(|executor, context| {
        SqliteObserverV1Queries::new(executor, limits())
            .validate_deterministic_fixture_with_progress(context, profile, record_fixture_progress)
    });
    let value = match validated {
        Ok(Ok(fixture)) => fixture_output(fixture),
        Ok(Err(error)) => format!("ERROR:{}", fixture_error_category(&error)),
        Err(_) => "ERROR:RuntimeNotReady".into(),
    };
    return_java_string(&mut env, &value)
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeRun(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    operation: JString<'_>,
    job_run_id: JString<'_>,
    prior_game_ids: JObjectArray<'_>,
    request_id: JString<'_>,
    connection_id: JString<'_>,
    attempt_id: JString<'_>,
    remaining_budget_ms: jint,
    cancel_phase: jint,
) -> jstring {
    let Some(_queued_run) = QueuedMeasurementRunRegistration::claim() else {
        return return_java_string(&mut env, "ERROR:RunNotQueued");
    };
    reset_scenario_report();

    let Ok(remaining_budget_ms) = u32::try_from(remaining_budget_ms) else {
        return return_java_string(&mut env, "ERROR:InvalidRequest");
    };
    let Some(request_deadline) =
        Instant::now().checked_add(Duration::from_millis(u64::from(remaining_budget_ms)))
    else {
        return return_java_string(&mut env, "ERROR:InvalidRequest");
    };
    let cancel_phase = match cancel_phase {
        0 => None,
        1 => Some(ObserverMeasurementPhase::Sql),
        2 => Some(ObserverMeasurementPhase::Assembly),
        3 => Some(ObserverMeasurementPhase::Serialization),
        _ => return return_java_string(&mut env, "ERROR:InvalidCancelPhase"),
    };
    let cancellation = ObserverCancellationHandle::with_measurement_cancel_phase(cancel_phase);
    cancellation.set_request_deadline(request_deadline);

    let mut request_string_budget = RequestStringBudget::default();
    let Ok(operation) = read_java_string_bounded(
        &mut env,
        &operation,
        MAX_REQUEST_FIELD_UTF16_UNITS,
        MAX_REQUEST_FIELD_UTF16_UNITS * 4,
        Some(&mut request_string_budget),
    ) else {
        return return_java_string(&mut env, "ERROR:InvalidRequest");
    };
    let Ok(job_run_id) = read_java_string_bounded(
        &mut env,
        &job_run_id,
        MAX_REQUEST_FIELD_UTF16_UNITS,
        MAX_REQUEST_FIELD_UTF16_UNITS * 4,
        Some(&mut request_string_budget),
    ) else {
        return return_java_string(&mut env, "ERROR:InvalidRequest");
    };
    let Ok(prior_ids) =
        read_java_string_array(&mut env, &prior_game_ids, &mut request_string_budget)
    else {
        return return_java_string(&mut env, "ERROR:InvalidPriorGameIds");
    };
    let Ok(request_id) = read_java_string_bounded(
        &mut env,
        &request_id,
        32,
        32,
        Some(&mut request_string_budget),
    ) else {
        return return_java_string(&mut env, "ERROR:InvalidRequest");
    };
    let Ok(connection_id) = read_java_string_bounded(
        &mut env,
        &connection_id,
        32,
        32,
        Some(&mut request_string_budget),
    ) else {
        return return_java_string(&mut env, "ERROR:InvalidRequest");
    };
    let Ok(attempt_id) = read_java_string_bounded(
        &mut env,
        &attempt_id,
        32,
        32,
        Some(&mut request_string_budget),
    ) else {
        return return_java_string(&mut env, "ERROR:InvalidRequest");
    };

    let Ok(prior_game_ids) = parse_prior_game_ids(&prior_ids) else {
        return return_java_string(&mut env, "ERROR:InvalidPriorGameIds");
    };
    let request_operation = match operation.as_str() {
        "Readiness" => ObserverV1RequestOperation::Readiness,
        "OrdinaryReadBaseline"
        | "OrdinaryReadMembershipOverlap"
        | "OrdinaryWriteBaseline"
        | "OrdinaryWriteMembershipOverlap" => ObserverV1RequestOperation::Readiness,
        "GetJob" if !job_run_id.is_empty() => ObserverV1RequestOperation::GetJob {
            job_run_id: &job_run_id,
        },
        "RetainedLibraryRefreshHistory" => {
            ObserverV1RequestOperation::RetainedLibraryRefreshHistory
        }
        "RetainedHistoryWalProbe"
        | "RetainedHistoryDeadlineProbe"
        | "RetainedHistorySnapshotCancellation" => {
            ObserverV1RequestOperation::RetainedLibraryRefreshHistory
        }
        "AllActiveLibraryMembership" | "ExecutorContention" | "ResourceAdmissionBoundaries" => {
            ObserverV1RequestOperation::AllActiveLibraryMembership {
                prior_game_ids: &prior_ids,
            }
        }
        _ => return return_java_string(&mut env, "ERROR:UnsupportedOperation"),
    };
    let request_metadata = ObserverV1RequestMetadata {
        request_id: &request_id,
        connection_id: &connection_id,
        attempt_id: &attempt_id,
        remaining_budget_ms,
    };
    let identity = RequestIdentity {
        request_id: request_id.clone(),
        connection_id: connection_id.clone(),
        attempt_id: attempt_id.clone(),
    };
    let registration = ActiveCancellationRegistration::install(
        cancellation.clone(),
        identity.clone(),
        request_deadline,
    );
    let request_serialization_started_at = Instant::now();
    let request_body = match serialize_observer_request_v1_bounded(
        request_metadata,
        request_operation,
        MAX_REQUEST_BYTES,
        &cancellation,
    ) {
        Ok(body) => body,
        Err(_) => return return_java_string(&mut env, "ERROR:MalformedRequest"),
    };
    let request_frame =
        match frame_observer_message_v1_bounded(&request_body, MAX_REQUEST_BYTES, &cancellation) {
            Ok(frame) => frame,
            Err(_) => return return_java_string(&mut env, "ERROR:ResourceLimitExceeded"),
        };
    let request_serialization_ns =
        u64::try_from(request_serialization_started_at.elapsed().as_nanos()).unwrap_or(u64::MAX);

    let prior_lookup_input_count = prior_game_ids.len();
    LAST_CANCEL_BODY_BYTES.store(0, Ordering::Release);
    LAST_CANCEL_FRAME_BYTES.store(0, Ordering::Release);
    LAST_CANCEL_SERIALIZATION_NS.store(0, Ordering::Release);
    let java_vm = env.get_java_vm().ok().map(Arc::new);
    let observer_started_elapsed_realtime_ms = elapsed_realtime_ms(&mut env).ok();

    let worker_operation = operation.clone();
    let worker_job_run_id = job_run_id.clone();
    let worker_prior_game_ids = prior_game_ids.clone();
    let worker_cancellation = cancellation.clone();
    let worker_java_vm = java_vm.clone();
    let worker_request_deadline = request_deadline;
    let execution_worker = match std::thread::Builder::new()
        .name("observer-measurement-run".into())
        .spawn(move || {
            host().with_observer_measurement_executor(|executor, context| {
                let queries = SqliteObserverV1Queries::new(executor.clone(), limits());
                let mut executor_contention_probe_ns = None;
                let mut executor_contention_probe_succeeded = false;
                let mut executor_contention_overlap = false;
                let query_result = match worker_operation.as_str() {
                    "OrdinaryReadBaseline"
                    | "OrdinaryReadMembershipOverlap"
                    | "OrdinaryWriteBaseline"
                    | "OrdinaryWriteMembershipOverlap" => {
                        let scenario = measure_ordinary_operations(
                        host().clone(),
                            executor.clone(),
                            &worker_operation,
                            &worker_prior_game_ids,
                            worker_cancellation.clone(),
                            worker_request_deadline,
                        ORDINARY_MEASUREMENT_OBSERVATIONS,
                        );
                        let complete = scenario.complete;
                        publish_scenario_report(scenario.report);
                        if complete {
                            queries.readiness(&worker_cancellation)
                        } else {
                            Err(ObserverV1QueryError::InvalidLimits)
                        }
                    }
                    "RetainedHistoryWalProbe" => measure_retained_history_wal_probe(
                        executor.clone(),
                        context.clone(),
                        queries,
                        worker_cancellation.clone(),
                        worker_java_vm.clone(),
                    ),
                    "RetainedHistoryDeadlineProbe" => measure_retained_history_deadline_probe(
                        queries,
                        context.clone(),
                        worker_cancellation.clone(),
                        worker_java_vm.clone(),
                    ),
                    "RetainedHistorySnapshotCancellation" => {
                        let Some(java_vm) = worker_java_vm.as_ref() else {
                            return Err(ObserverV1QueryError::ClockUnavailable);
                        };
                        let started_vm = Arc::clone(java_vm);
                        let finished_vm = Arc::clone(java_vm);
                        let result = queries.retained_library_refresh_history_with_snapshot_hook(
                            context.clone(),
                            move || elapsed_realtime_ms_from_vm(&started_vm),
                            move || elapsed_realtime_ms_from_vm(&finished_vm),
                            worker_cancellation.clone(),
                            || {},
                        );
                        let measurement = worker_cancellation.measurement_snapshot();
                        let snapshot_held_during_cancel = matches!(
                            &result,
                            Err(ObserverV1QueryError::Cancelled)
                        ) && matches!(
                            (
                                measurement.cancel_initiated_ns,
                                measurement.snapshot_released_ns,
                            ),
                            (Some(cancelled), Some(released)) if cancelled <= released
        ) && measurement.cancellation_phase == Some(ObserverMeasurementPhase::Assembly);
                        let cleanup_milestones_complete = measurement
                            .operation_started_ns
                            .zip(measurement.cancel_initiated_ns)
                            .zip(measurement.snapshot_released_ns)
                            .zip(measurement.interrupt_retired_ns)
                            .zip(measurement.operation_terminated_ns)
                            .is_some_and(
                                |((((started, cancelled), released), retired), terminated)| {
                                    started <= cancelled
                                        && cancelled <= released
                                        && cancelled <= retired
                                        && released <= terminated
                                        && retired <= terminated
                                },
                            );
                        let snapshot_released_before_return = measurement
                            .snapshot_released_ns
                            .zip(measurement.operation_terminated_ns)
                            .is_some_and(|(released, terminated)| released <= terminated);
                        publish_scenario_report(format!(
            "scenarioReportVersion=1\nscenarioType=retained_history_snapshot_cancellation\nsnapshotCancellationScope=inside_retained_history_read_transaction\nsnapshotOwner=operation_scoped_read_only_connection\nsnapshotOwnershipVerified={snapshot_held_during_cancel}\nsnapshotHeldDuringCancellation={snapshot_held_during_cancel}\nsnapshotReleaseAfterCancellation={snapshot_held_during_cancel}\nsnapshotCancelCleanupComplete={cleanup_milestones_complete}\nsnapshotReleasedBeforeReturn={snapshot_released_before_return}\nscenarioReportComplete={}\n",
                            snapshot_held_during_cancel
                                && cleanup_milestones_complete
                                && snapshot_released_before_return
                        ));
                        result
                    }
                    "ResourceAdmissionBoundaries" => {
                        let scenario = measure_resource_admission_boundaries(
                        host().clone(),
                            executor.clone(),
                            &worker_prior_game_ids,
                            worker_cancellation.clone(),
                        worker_request_deadline,
                        RESOURCE_ADMISSION_REPETITIONS,
                        );
                        let complete = scenario.complete;
                        publish_scenario_report(scenario.report);
                        if complete {
                            queries.readiness(&worker_cancellation)
                        } else {
                            Err(ObserverV1QueryError::InvalidLimits)
                        }
                    }
                    "Readiness" => queries.readiness(&worker_cancellation),
                    "GetJob" if !worker_job_run_id.is_empty() => queries.get_job(
                        context.clone(),
                        worker_job_run_id.clone(),
                        worker_cancellation.clone(),
                    ),
                    "RetainedLibraryRefreshHistory" => {
                        let Some(java_vm) = worker_java_vm.as_ref() else {
                            return Err(ObserverV1QueryError::ClockUnavailable);
                        };
                        let started_clock = Arc::clone(&java_vm);
                        let finished_clock = Arc::clone(&java_vm);
                        queries.retained_library_refresh_history_with_clocks(
                            context.clone(),
                            move || elapsed_realtime_ms_from_vm(&started_clock),
                            move || elapsed_realtime_ms_from_vm(&finished_clock),
                            worker_cancellation.clone(),
                        )
                    }
                    "AllActiveLibraryMembership" => queries.all_active_library_membership(
                        context.clone(),
                        &worker_prior_game_ids,
                        worker_cancellation.clone(),
                    ),
                    "ExecutorContention" => {
                        let query_executor = executor.clone();
                        let query_context = context.clone();
                        let query_prior_game_ids = worker_prior_game_ids.clone();
                        let query_cancellation = worker_cancellation.clone();
                        let observer_query = std::thread::spawn(move || {
                            SqliteObserverV1Queries::new(query_executor, limits())
                                .all_active_library_membership(
                                    query_context,
                                    &query_prior_game_ids,
                                    query_cancellation,
                                )
                        });

                        let phase_deadline = Instant::now() + Duration::from_secs(5);
                        while !worker_cancellation.measurement_phase_gate_waiting()
                            && Instant::now() < phase_deadline
                        {
                            std::thread::sleep(Duration::from_millis(1));
                        }
                        let phase_gate_observed =
                            worker_cancellation.measurement_phase_gate_waiting();
                        let probe = if phase_gate_observed {
                            let queue_accepted =
                                Arc::new(std::sync::atomic::AtomicBool::new(false));
                            let probe_queue_accepted = Arc::clone(&queue_accepted);
                            let probe_executor = executor.clone();
                            let probe_context = context.clone();
                            Some((
                                queue_accepted,
                                std::thread::spawn(move || {
                                    let started_at = Instant::now();
                                    let ordinary_query = ListGamesQuery::builder()
                                        .page_size(1)
                                        .build()
                                        .expect("bounded executor contention query");
                                    let result = probe_executor.with_unit_of_work_for_measurement(
                                        probe_context,
                                        move |mut work| {
                                            let page = work
                                                .logical_content()
                                                .list_games_identity_revision_fenced(
                                                    &ordinary_query,
                                                    None,
                                                )?;
                                            Ok(page.page().items().len() == 1)
                                        },
                                        probe_queue_accepted,
                                    );
                                    let elapsed_ns = u64::try_from(started_at.elapsed().as_nanos())
                                        .unwrap_or(u64::MAX);
                                    (matches!(result, Ok(true)), elapsed_ns)
                                }),
                            ))
                        } else {
                            None
                        };

                        if let Some((queue_accepted, _)) = probe.as_ref() {
                            let queue_deadline = Instant::now() + Duration::from_secs(5);
                            while !queue_accepted.load(Ordering::Acquire)
                                && Instant::now() < queue_deadline
                            {
                                std::thread::sleep(Duration::from_millis(1));
                            }
                            executor_contention_overlap = phase_gate_observed
                                && queue_accepted.load(Ordering::Acquire)
                                && worker_cancellation.measurement_phase_gate_waiting();
                        }
                        worker_cancellation.release_measurement_phase_gate();

                        if let Some((_, probe)) = probe {
                            if let Ok((succeeded, elapsed_ns)) =
                                join_after_worker_termination(probe)
                            {
                                executor_contention_probe_ns = Some(elapsed_ns);
                                executor_contention_probe_succeeded = succeeded;
                            }
                        }

                        match join_after_worker_termination(observer_query) {
                            Ok(result) => result,
                            Err(_) => Err(ObserverV1QueryError::InvalidLimits),
                        }
                    }
                    "GetJob" => Err(ObserverV1QueryError::MissingJob),
                    _ => Err(ObserverV1QueryError::InvalidLimits),
                };
                let ordinary_reuse = if worker_cancellation.is_cancelled() {
                    let reuse_query = ListGamesQuery::builder()
                        .page_size(1)
                        .build()
                        .expect("bounded ordinary library query");
                    let reuse_started_at = Instant::now();
                    let reuse_result =
                        executor.with_unit_of_work(context.clone(), move |mut work| {
                            let page = work
                                .logical_content()
                                .list_games_identity_revision_fenced(&reuse_query, None)?;
                            Ok(page.page().items().len())
                        });
                    let reuse_elapsed_ns =
                        u64::try_from(reuse_started_at.elapsed().as_nanos()).unwrap_or(u64::MAX);
                    Some((matches!(reuse_result, Ok(1)), reuse_elapsed_ns))
                } else {
                    None
                };
                Ok((
                    query_result,
                    ordinary_reuse,
                    executor_contention_probe_ns,
                    executor_contention_probe_succeeded,
                    executor_contention_overlap,
                ))
            })
        }) {
        Ok(worker) => worker,
        Err(_) => {
            drop(registration);
            return return_java_string(&mut env, "ERROR:MeasurementWorkerUnavailable");
        }
    };

    while !execution_worker.is_finished() && Instant::now() < request_deadline {
        let remaining = request_deadline.saturating_duration_since(Instant::now());
        if remaining.is_zero() {
            break;
        }
        std::thread::sleep(MEASUREMENT_WAIT_POLL_INTERVAL.min(remaining));
    }

    let request_timed_out = !execution_worker.is_finished();
    if request_timed_out {
        request_measurement_cancellation(&cancellation, &identity);
        let cleanup_deadline = Instant::now() + MEASUREMENT_CLEANUP_GRACE;
        if !wait_for_worker_until(&execution_worker, cleanup_deadline) {
            let registration_id = registration.disarm();
            let reaper = std::thread::Builder::new()
                .name("observer-measurement-reaper".into())
                .spawn(move || {
                    while !execution_worker.is_finished() {
                        std::thread::sleep(QUARANTINE_REAPER_POLL_INTERVAL);
                    }
                    let _ = execution_worker.join();
                    if let Ok(mut registry) = active_cancellation().lock() {
                        registry.finish_active(registration_id);
                    }
                });
            let response = if reaper.is_ok() {
                "ERROR:MeasurementIncomplete"
            } else {
                "ERROR:MeasurementIncomplete:QuarantineRetained"
            };
            return return_java_string(&mut env, response);
        }
    }

    let execution = match execution_worker.join() {
        Ok(execution) => execution,
        Err(_) => {
            drop(registration);
            return return_java_string(&mut env, "ERROR:MeasurementWorkerPanicked");
        }
    };

    let response_envelope_and_frame_started_at = Instant::now();
    let mut response_is_success = false;
    let (
        response_body,
        ordinary_reuse,
        executor_contention_probe_ns,
        executor_contention_probe_succeeded,
        executor_contention_overlap,
    ) = match execution {
        Ok(Ok((Ok(result_json), ordinary_reuse, probe_ns, probe_succeeded, overlap))) => {
            let Some(observer_finished_elapsed_realtime_ms) = java_vm
                .as_ref()
                .and_then(|java_vm| elapsed_realtime_ms_from_vm(java_vm))
                .or_else(|| elapsed_realtime_ms(&mut env).ok())
            else {
                return return_java_string(&mut env, "ERROR:ClockUnavailable");
            };
            let body = observer_started_elapsed_realtime_ms.map(|started| {
                serialize_observer_success_response_v1_from_json_bounded(
                    &result_json,
                    ObserverV1SuccessResponseMetadata {
                        request_id: &request_id,
                        connection_id: &connection_id,
                        attempt_id: &attempt_id,
                        observer_started_elapsed_realtime_ms: started,
                        observer_finished_elapsed_realtime_ms,
                    },
                    MAX_RESPONSE_BYTES,
                    &cancellation,
                )
            });
            match body {
                Some(Ok(body)) => {
                    response_is_success = true;
                    (body, ordinary_reuse, probe_ns, probe_succeeded, overlap)
                }
                Some(Err(
                    ObserverV1SerializationError::ResourceLimitExceeded
                    | ObserverV1SerializationError::FrameTooLarge,
                )) => (
                    failure_response(
                        &request_id,
                        &connection_id,
                        &attempt_id,
                        ObserverV1FailureCode::ResourceLimitExceeded,
                        ObserverV1FailureStage::Serialize,
                    ),
                    ordinary_reuse,
                    probe_ns,
                    probe_succeeded,
                    overlap,
                ),
                Some(Err(ObserverV1SerializationError::Cancelled)) => (
                    failure_response(
                        &request_id,
                        &connection_id,
                        &attempt_id,
                        ObserverV1FailureCode::Cancelled,
                        ObserverV1FailureStage::Cancel,
                    ),
                    ordinary_reuse,
                    probe_ns,
                    probe_succeeded,
                    overlap,
                ),
                Some(Err(_)) | None => (
                    failure_response(
                        &request_id,
                        &connection_id,
                        &attempt_id,
                        ObserverV1FailureCode::InternalError,
                        ObserverV1FailureStage::Serialize,
                    ),
                    ordinary_reuse,
                    probe_ns,
                    probe_succeeded,
                    overlap,
                ),
            }
        }
        Ok(Ok((Err(error), ordinary_reuse, probe_ns, probe_succeeded, overlap))) => {
            let (code, stage) = failure_for_query_error(&error);
            (
                failure_response(&request_id, &connection_id, &attempt_id, code, stage),
                ordinary_reuse,
                probe_ns,
                probe_succeeded,
                overlap,
            )
        }
        Ok(Err(error)) => {
            let (code, stage) = failure_for_query_error(&error);
            (
                failure_response(&request_id, &connection_id, &attempt_id, code, stage),
                None,
                None,
                false,
                false,
            )
        }
        Err(_) => (
            failure_response(
                &request_id,
                &connection_id,
                &attempt_id,
                ObserverV1FailureCode::NotReady,
                ObserverV1FailureStage::Accept,
            ),
            None,
            None,
            false,
            false,
        ),
    };
    let (mut response_body, mut response_is_success) = deadline_response_body(
        &cancellation,
        &request_id,
        &connection_id,
        &attempt_id,
        response_body,
        response_is_success,
    );
    let response_frame = if response_is_success {
        frame_observer_message_v1_bounded(&response_body, MAX_FRAME_BYTES, &cancellation)
    } else {
        frame_terminal_response_body(&response_body)
    };
    let mut response_frame = match response_frame {
        Ok(frame) => frame,
        Err(_) => {
            let (code, stage) = request_terminal_failure(&cancellation).unwrap_or((
                ObserverV1FailureCode::ResourceLimitExceeded,
                ObserverV1FailureStage::Serialize,
            ));
            response_body = failure_response(&request_id, &connection_id, &attempt_id, code, stage);
            response_is_success = false;
            match frame_terminal_response_body(&response_body) {
                Ok(frame) => frame,
                Err(_) => return return_java_string(&mut env, "ERROR:ResponseFrameFailed"),
            }
        }
    };
    if let Some((code, stage)) = request_terminal_failure(&cancellation) {
        response_body = failure_response(&request_id, &connection_id, &attempt_id, code, stage);
        response_frame = match frame_terminal_response_body(&response_body) {
            Ok(frame) => frame,
            Err(_) => return return_java_string(&mut env, "ERROR:ResponseFrameFailed"),
        };
        response_is_success = false;
    }
    let mut response_value = match String::from_utf8(response_body) {
        Ok(value) => value,
        Err(_) => return return_java_string(&mut env, "ERROR:InvalidUtf8"),
    };
    let mut response_body_bytes = response_value.len();
    let mut response_frame_bytes = response_frame.len();
    // This bridge returns the unframed body as a Java string; retain the frame
    // size for diagnostics, then release the frame before JNI conversion.
    drop(response_frame);
    let mut successful_java_string = None;
    if response_is_success {
        match publish_success_if_live(&cancellation, || env.new_string(&response_value)) {
            Err((code, stage)) => {
                response_value = String::from_utf8(failure_response(
                    &request_id,
                    &connection_id,
                    &attempt_id,
                    code,
                    stage,
                ))
                .unwrap_or_else(|_| "ERROR:ResponseSerializeFailed".to_owned());
                response_body_bytes = response_value.len();
                response_frame_bytes = frame_terminal_response_body(response_value.as_bytes())
                    .map_or(0, |frame| frame.len());
            }
            Ok(Err(_)) => return std::ptr::null_mut(),
            Ok(Ok(java_string)) => {
                if response_success_is_allowed(&cancellation) {
                    successful_java_string = Some(java_string);
                } else {
                    let (code, stage) = request_terminal_failure(&cancellation).unwrap_or((
                        ObserverV1FailureCode::TimedOut,
                        ObserverV1FailureStage::Cancel,
                    ));
                    response_value = String::from_utf8(failure_response(
                        &request_id,
                        &connection_id,
                        &attempt_id,
                        code,
                        stage,
                    ))
                    .unwrap_or_else(|_| "ERROR:ResponseSerializeFailed".to_owned());
                    response_body_bytes = response_value.len();
                    response_frame_bytes = frame_terminal_response_body(response_value.as_bytes())
                        .map_or(0, |frame| frame.len());
                }
            }
        }
    }
    let response_envelope_and_frame_serialization_ns =
        u64::try_from(response_envelope_and_frame_started_at.elapsed().as_nanos())
            .unwrap_or(u64::MAX);
    let measurement = cancellation.measurement_snapshot();
    let result_json_serialization_ns = measurement.result_json_serialization_ns.unwrap_or(0);
    let response_serialization_ns =
        result_json_serialization_ns.saturating_add(response_envelope_and_frame_serialization_ns);
    let query_duration_ns = elapsed_between(
        measurement.operation_started_ns,
        measurement.operation_terminated_ns,
    );
    let ordinary_executor_reuse = ordinary_reuse.is_some_and(|(success, _)| success);
    let snapshot_history_cancellation_complete = operation == "RetainedHistorySnapshotCancellation"
        && ordinary_executor_reuse
        && measurement.cancellation_phase == Some(ObserverMeasurementPhase::Assembly)
        && measurement
            .operation_started_ns
            .zip(measurement.cancel_initiated_ns)
            .zip(measurement.interrupt_retired_ns)
            .zip(measurement.snapshot_released_ns)
            .zip(measurement.operation_terminated_ns)
            .is_some_and(
                |(((((started, cancelled), retired), released), terminated))| {
                    started <= cancelled
                        && cancelled <= retired
                        && retired <= released
                        && released <= terminated
                },
            );
    let cancellation_complete = if operation == "RetainedHistorySnapshotCancellation" {
        snapshot_history_cancellation_complete
    } else {
        measurement.cancellation_completed_with_reuse(ordinary_executor_reuse)
    };
    let mut report = format!(
        "cancelPhase={}\ncancellationPhase={}\npriorLookupInputCount={}\nrequestSerializationNs={}\nrequestBodyBytes={}\nrequestFrameBytes={}\nresponseResultJsonSerializationNs={}\nresponseEnvelopeAndFrameSerializationNs={}\nresponseSerializationNs={}\nresponseBodyBytes={}\nresponseFrameBytes={}\ncancelRequestSerializationNs={}\ncancelRequestBodyBytes={}\ncancelRequestFrameBytes={}\noperationStartedNs={}\nqueryDurationNs={}\nqueryDurationExcludingPhaseGateNs={}\ncancelInitiatedNs={}\nsnapshotReleasedNs={}\ninterruptRetiredNs={}\noperationTerminatedNs={}\nphaseGateWaitNs={}\nphaseGateTimedOut={}\ncancellationComplete={}\nordinaryExecutorReuse={}\nordinaryExecutorReuseNs={}\nexecutorContentionProbeNs={}\nexecutorContentionProbeSucceeded={}\nexecutorContentionOverlap={}\n",
        cancel_phase.map_or(0, |phase| phase as u8),
        measurement
            .cancellation_phase
            .map_or(0, |phase| phase as u8),
        prior_lookup_input_count,
        request_serialization_ns,
        request_body.len(),
        request_frame.len(),
        result_json_serialization_ns,
        response_envelope_and_frame_serialization_ns,
        response_serialization_ns,
        response_body_bytes,
        response_frame_bytes,
        LAST_CANCEL_SERIALIZATION_NS.load(Ordering::Acquire),
        LAST_CANCEL_BODY_BYTES.load(Ordering::Acquire),
        LAST_CANCEL_FRAME_BYTES.load(Ordering::Acquire),
        optional_ns(measurement.operation_started_ns),
        optional_ns(query_duration_ns),
        optional_ns(measurement.operation_duration_excluding_phase_gate_ns()),
        optional_ns(measurement.cancel_initiated_ns),
        optional_ns(measurement.snapshot_released_ns),
        optional_ns(measurement.interrupt_retired_ns),
        optional_ns(measurement.operation_terminated_ns),
        optional_ns(measurement.phase_gate_wait_ns),
        measurement.phase_gate_timed_out,
        cancellation_complete,
        ordinary_executor_reuse,
        ordinary_reuse.map_or_else(|| "none".to_owned(), |(_, ns)| ns.to_string()),
        optional_ns(executor_contention_probe_ns),
        executor_contention_probe_succeeded,
        executor_contention_overlap,
    );
    let scenario_report = current_scenario_report();
    if !scenario_report.is_empty() {
        report.push_str(&scenario_report);
        if !scenario_report.ends_with('\n') {
            report.push('\n');
        }
    }
    if let Ok(mut last_report) = report_slot().lock() {
        *last_report = report.clone();
    }
    if let Some(java_string) = successful_java_string {
        if response_success_is_allowed(&cancellation) {
            return java_string.into_raw();
        }

        let old_body_bytes = response_body_bytes;
        let old_frame_bytes = response_frame_bytes;
        let (code, stage) = request_terminal_failure(&cancellation).unwrap_or((
            ObserverV1FailureCode::TimedOut,
            ObserverV1FailureStage::Cancel,
        ));
        response_value = String::from_utf8(failure_response(
            &request_id,
            &connection_id,
            &attempt_id,
            code,
            stage,
        ))
        .unwrap_or_else(|_| "ERROR:ResponseSerializeFailed".to_owned());
        response_body_bytes = response_value.len();
        response_frame_bytes =
            frame_terminal_response_body(response_value.as_bytes()).map_or(0, |frame| frame.len());
        report = report.replace(
            &format!("responseBodyBytes={old_body_bytes}\n"),
            &format!("responseBodyBytes={response_body_bytes}\n"),
        );
        report = report.replace(
            &format!("responseFrameBytes={old_frame_bytes}\n"),
            &format!("responseFrameBytes={response_frame_bytes}\n"),
        );
        if let Ok(mut last_report) = report_slot().lock() {
            *last_report = report;
        }
    }
    return_java_string(&mut env, &response_value)
}

fn elapsed_realtime_ms(env: &mut JNIEnv<'_>) -> Result<u64, ()> {
    let value = env
        .call_static_method("android/os/SystemClock", "elapsedRealtime", "()J", &[])
        .map_err(|_| ())?
        .j()
        .map_err(|_| ())?;
    u64::try_from(value).map_err(|_| ())
}

fn elapsed_realtime_ms_from_vm(java_vm: &JavaVM) -> Option<u64> {
    let mut env = java_vm.attach_current_thread().ok()?;
    elapsed_realtime_ms(&mut env).ok()
}

fn elapsed_between(started_ns: Option<u64>, finished_ns: Option<u64>) -> Option<u64> {
    finished_ns?.checked_sub(started_ns?)
}

fn record_cancel_request(identity: &RequestIdentity) -> bool {
    record_cancel_request_with_limit(identity, MAX_REQUEST_BYTES)
}

fn record_cancel_request_with_limit(identity: &RequestIdentity, max_bytes: usize) -> bool {
    let serialization_started_at = Instant::now();
    let cancel_encoder = ObserverCancellationHandle::new();
    let cancel_body = match serialize_observer_cancel_v1_bounded(
        &identity.request_id,
        &identity.connection_id,
        &identity.attempt_id,
        max_bytes,
        &cancel_encoder,
    ) {
        Ok(body) => body,
        Err(_) => return false,
    };
    let cancel_frame =
        match frame_observer_message_v1_bounded(&cancel_body, max_bytes, &cancel_encoder) {
            Ok(frame) => frame,
            Err(_) => return false,
        };
    let serialization_ns =
        u64::try_from(serialization_started_at.elapsed().as_nanos()).unwrap_or(u64::MAX);
    LAST_CANCEL_SERIALIZATION_NS.store(serialization_ns, Ordering::Release);
    LAST_CANCEL_BODY_BYTES.store(cancel_body.len(), Ordering::Release);
    LAST_CANCEL_FRAME_BYTES.store(cancel_frame.len(), Ordering::Release);
    true
}

fn cancel_active_request_and_record(
    cancellation: &ObserverCancellationHandle,
    record: impl FnOnce() -> bool,
) -> bool {
    let cancellation_accepted = cancellation.cancel().ok() == Some(true);
    let _diagnostic_recorded = record();
    cancellation_accepted
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeQueueRun(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
) -> jboolean {
    active_cancellation()
        .lock()
        .map(|mut registry| jboolean::from(registry.queue_run()))
        .unwrap_or(0)
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeCancelActive(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
) -> jboolean {
    let request = active_cancellation()
        .lock()
        .ok()
        .map(|mut registry| registry.request_cancellation());
    let Some(request) = request else {
        return 0;
    };
    let (id, cancellation, identity) = match request {
        CancellationRequest::Active(id, cancellation, identity) => (id, cancellation, identity),
        CancellationRequest::Queued => return 1,
        CancellationRequest::Idle => return 0,
    };
    let still_active = active_cancellation()
        .lock()
        .ok()
        .is_some_and(|registry| registry.active.as_ref().is_some_and(|entry| entry.id == id));
    if !still_active {
        return 0;
    }
    jboolean::from(cancel_active_request_and_record(&cancellation, || {
        record_cancel_request(&identity)
    }))
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeRunActive(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
) -> jboolean {
    match active_cancellation().lock() {
        Ok(registry) if registry.active.is_some() => 1,
        _ => 0,
    }
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeActivePhase(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
) -> jint {
    active_cancellation()
        .lock()
        .ok()
        .and_then(|registry| {
            registry
                .active
                .as_ref()
                .map(|entry| entry.handle.measurement_phase())
        })
        .map_or(ObserverMeasurementPhase::Idle as jint, |phase| {
            phase as jint
        })
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativePhaseGateWaiting(
    _env: JNIEnv<'_>,
    _class: JClass<'_>,
) -> jboolean {
    // The Activity calls this from its phase-monitor executor, not the UI thread.
    jboolean::from(wait_for_measurement_phase_gate())
}

#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeLastReport(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
) -> jstring {
    let report = report_slot()
        .lock()
        .map(|report| report.clone())
        .unwrap_or_default();
    return_java_string(&mut env, &report)
}

#[cfg(test)]
mod deadline_probe_tests {
    use super::{
        retained_history_deadline_probe_complete, snapshot_released_before_operation_termination,
    };

    #[test]
    fn snapshot_release_must_precede_operation_termination() {
        assert!(snapshot_released_before_operation_termination(
            Some(10),
            Some(10)
        ));
        assert!(snapshot_released_before_operation_termination(
            Some(9),
            Some(10)
        ));
        assert!(!snapshot_released_before_operation_termination(
            Some(11),
            Some(10)
        ));
        assert!(!snapshot_released_before_operation_termination(
            None,
            Some(10)
        ));
        assert!(!snapshot_released_before_operation_termination(
            Some(9),
            None
        ));
    }

    #[test]
    fn deadline_probe_requires_snapshot_release_before_terminal_report() {
        assert!(!retained_history_deadline_probe_complete(true, true, false));
        assert!(retained_history_deadline_probe_complete(true, true, true));
    }

    #[test]
    fn deadline_probe_requires_typed_timeout_and_expired_deadline() {
        assert!(!retained_history_deadline_probe_complete(false, true, true));
        assert!(!retained_history_deadline_probe_complete(true, false, true));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    static ISOLATED_MEASUREMENT_ROOT_SEQUENCE: AtomicU64 = AtomicU64::new(1);

    #[test]
    fn oversized_ordinary_report_cannot_return_complete() {
        let result = finish_ordinary_measurement(true, "x".repeat(MAX_SCENARIO_REPORT_BYTES + 1));

        assert!(!result.complete);
        assert_eq!(
            result.report,
            "ordinaryReportComplete=false\nordinaryFailure=bounded_report_capacity_exceeded\n"
        );
    }

    #[test]
    fn bounded_ordinary_report_preserves_completion() {
        let result = finish_ordinary_measurement(true, "ordinaryReportComplete=true\n".to_owned());

        assert!(result.complete);
        assert_eq!(result.report, "ordinaryReportComplete=true\n");
    }

    struct IsolatedMeasurementHost {
        root: std::path::PathBuf,
        host: argus_runtime::ApplicationHost,
    }

    impl IsolatedMeasurementHost {
        fn new() -> Self {
            let nonce = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("system clock")
                .as_nanos();
            let sequence = ISOLATED_MEASUREMENT_ROOT_SEQUENCE.fetch_add(1, Ordering::Relaxed);
            let root = std::env::temp_dir().join(format!(
                "argus-observer-measurement-{}-{nonce}-{sequence}",
                std::process::id()
            ));
            std::fs::create_dir(&root).expect("unique isolated runtime directory");
            let host = argus_runtime::ApplicationHost::new(
                argus_runtime::KernelBootstrapOptions::with_data_directory(&root),
            );
            host.initialize().expect("initialized measurement runtime");
            Self { root, host }
        }

        fn seed_fixture_for(
            &self,
            profile_id: &str,
        ) -> (
            ObserverMeasurementFixtureProfile,
            Vec<GameId>,
            argus_runtime::observer_measurement::ObserverMeasurementFixtureIds,
        ) {
            let profile = ObserverMeasurementFixtureProfile::named(profile_id)
                .expect("closed fixture profile");
            let fixture = self
                .host
                .with_observer_measurement_executor(|executor, context| {
                    SqliteObserverV1Queries::new(executor, limits())
                        .prepare_deterministic_fixture(context, profile)
                })
                .expect("fixture preparation runtime")
                .expect("fixture preparation");
            let prior_game_ids =
                parse_prior_game_ids(&fixture.prior_game_ids).expect("fixture prior IDs");
            (profile, prior_game_ids, fixture)
        }
    }

    impl Drop for IsolatedMeasurementHost {
        fn drop(&mut self) {
            let _ = self.host.general_shutdown();
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    #[test]
    fn cancel_dispatch_survives_cancel_diagnostic_serialization_failure() {
        let identity = RequestIdentity {
            request_id: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa".to_owned(),
            connection_id: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb".to_owned(),
            attempt_id: "cccccccccccccccccccccccccccccccc".to_owned(),
        };
        assert!(
            !record_cancel_request_with_limit(&identity, 1),
            "valid metadata reaches the bounded serializer, which rejects the tiny limit"
        );

        let cancellation = ObserverCancellationHandle::new();
        let accepted = cancel_active_request_and_record(&cancellation, || {
            record_cancel_request_with_limit(&identity, 1)
        });

        assert!(accepted, "diagnostic failure does not reject cancellation");
        assert!(cancellation.is_cancelled());
    }

    #[test]
    fn prior_game_id_array_length_is_rejected_before_allocation() {
        assert_eq!(checked_prior_game_id_count(0), Ok(0));
        assert_eq!(
            checked_prior_game_id_count(MAX_PRIOR_LOOKUP_COUNT as i32),
            Ok(MAX_PRIOR_LOOKUP_COUNT),
        );
        assert_eq!(
            checked_prior_game_id_count(MAX_PRIOR_LOOKUP_COUNT as i32 + 1),
            Err(()),
        );
        assert_eq!(checked_prior_game_id_count(-1), Err(()));
    }

    #[test]
    fn prior_game_id_indexes_reserve_before_insert_and_reject_duplicates() {
        let values = (1..=MAX_PRIOR_LOOKUP_COUNT)
            .map(|value| format!("{value:032x}"))
            .collect::<Vec<_>>();
        let parsed = parse_prior_game_ids(&values).expect("all bounded IDs are unique");
        assert_eq!(parsed.len(), MAX_PRIOR_LOOKUP_COUNT);

        let mut duplicate = values[..2].to_vec();
        duplicate[1] = duplicate[0].clone();
        assert!(parse_prior_game_ids(&duplicate).is_err());

        let mut too_many = values;
        too_many.push(format!("{:032x}", MAX_PRIOR_LOOKUP_COUNT + 1));
        assert!(parse_prior_game_ids(&too_many).is_err());
    }

    #[test]
    fn request_string_limits_reject_oversize_before_jni_conversion() {
        assert_eq!(checked_java_string_length(0, 64), Ok(0));
        assert_eq!(checked_java_string_length(64, 64), Ok(64));
        assert_eq!(checked_java_string_length(65, 64), Err(()));
        assert_eq!(checked_java_string_length(-1, 64), Err(()));

        let mut budget = RequestStringBudget::default();
        assert!(budget.charge(MAX_REQUEST_INPUT_STRING_BYTES).is_ok());
        assert!(budget.charge(1).is_err());
    }

    #[test]
    fn observer_executor_busy_uses_the_typed_busy_failure() {
        let error = ObserverV1QueryError::Busy;
        let (code, stage) = failure_for_query_error(&error);

        assert_eq!(code, ObserverV1FailureCode::Busy);
        assert_eq!(stage, ObserverV1FailureStage::Read);
    }

    #[test]
    fn v2_database_lock_uses_the_typed_busy_failure() {
        let error = ObserverV1QueryError::Application(
            argus_application::ApplicationPortError::Persistence(
                argus_application::PersistenceError::DatabaseLocked,
            ),
        );
        let (code, stage) = failure_for_query_error(&error);

        assert_eq!(code, ObserverV1FailureCode::Busy);
        assert_eq!(stage, ObserverV1FailureStage::Read);
    }

    #[test]
    fn v2_cancellation_uses_the_typed_cancelled_failure() {
        let error = ObserverV1QueryError::Application(
            argus_application::ApplicationPortError::Persistence(
                argus_application::PersistenceError::Cancelled,
            ),
        );
        let (code, stage) = failure_for_query_error(&error);

        assert_eq!(code, ObserverV1FailureCode::Cancelled);
        assert_eq!(stage, ObserverV1FailureStage::Cancel);
    }

    #[test]
    fn request_deadline_expiry_after_query_replaces_success_before_envelope() {
        let request_id = "00000000000000000000000000000001";
        let connection_id = "00000000000000000000000000000002";
        let attempt_id = "00000000000000000000000000000003";
        let operation_result = b"complete operation result".to_vec();
        let cancellation = ObserverCancellationHandle::new();
        cancellation.set_request_deadline(Instant::now() - Duration::from_millis(1));

        let (timed_out, response_succeeded) = deadline_response_body(
            &cancellation,
            request_id,
            connection_id,
            attempt_id,
            operation_result.clone(),
            true,
        );
        let encoded = std::str::from_utf8(&timed_out).expect("typed timeout response");
        assert!(encoded.contains("\"kind\":\"Failure\""));
        assert!(encoded.contains("\"code\":\"TimedOut\""));
        assert!(encoded.contains("\"stage\":\"Cancel\""));
        assert!(!response_succeeded);
        assert!(!response_success_is_allowed(&cancellation));

        let live_cancellation = ObserverCancellationHandle::new();
        live_cancellation.set_request_deadline(Instant::now() + Duration::from_secs(5));
        let (live_body, live_success) = deadline_response_body(
            &live_cancellation,
            request_id,
            connection_id,
            attempt_id,
            operation_result.clone(),
            true,
        );
        assert_eq!(live_body, operation_result);
        assert!(live_success);
    }

    #[test]
    fn cancellation_remains_terminal_after_query_operation_finishes() {
        let cancellation = ObserverCancellationHandle::new();
        assert!(
            cancellation
                .cancel()
                .expect("request cancellation succeeds")
        );

        assert_eq!(
            request_terminal_failure(&cancellation),
            Some((
                ObserverV1FailureCode::Cancelled,
                ObserverV1FailureStage::Cancel,
            ))
        );
    }

    #[test]
    fn deadline_before_jni_publication_skips_success_value_creation() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.set_request_deadline(Instant::now() - Duration::from_millis(1));
        let mut publication_called = false;

        let result = publish_success_if_live(&cancellation, || {
            publication_called = true;
        });

        assert_eq!(
            result,
            Err((
                ObserverV1FailureCode::TimedOut,
                ObserverV1FailureStage::Cancel,
            ))
        );
        assert!(!publication_called);
    }

    #[test]
    fn deadline_expiring_during_jni_value_creation_rejects_success_publication() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.set_request_deadline(Instant::now() + Duration::from_secs(5));

        let result = publish_success_if_live(&cancellation, || {
            cancellation.set_request_deadline(Instant::now() - Duration::from_millis(1));
            "created success value"
        });

        assert_eq!(
            result,
            Err((
                ObserverV1FailureCode::TimedOut,
                ObserverV1FailureStage::Cancel,
            ))
        );
    }

    #[test]
    fn queued_lifecycle_cancellation_is_applied_when_native_run_registers() {
        let mut registry = ActiveCancellationRegistry::default();
        assert!(registry.queue_run());
        assert!(matches!(
            registry.request_cancellation(),
            CancellationRequest::Queued
        ));

        let handle = ObserverCancellationHandle::new();
        let pending = registry.install(ActiveCancellation {
            id: 17,
            handle: handle.clone(),
            identity: RequestIdentity {
                request_id: "00000000000000000000000000000001".to_owned(),
                connection_id: "00000000000000000000000000000002".to_owned(),
                attempt_id: "00000000000000000000000000000003".to_owned(),
            },
            request_deadline: Instant::now(),
        });

        assert!(pending.is_some());
        assert!(
            pending
                .expect("pending cancellation handle")
                .cancel()
                .expect("queued cancellation is accepted")
        );
        assert!(handle.is_cancelled());
        registry.finish_active(17);
        assert!(matches!(
            registry.request_cancellation(),
            CancellationRequest::Idle
        ));
    }

    #[test]
    fn idle_cancellation_does_not_leak_into_the_next_queued_run() {
        let mut registry = ActiveCancellationRegistry::default();
        assert!(matches!(
            registry.request_cancellation(),
            CancellationRequest::Idle
        ));
        assert!(registry.queue_run());

        let handle = ObserverCancellationHandle::new();
        let pending = registry.install(ActiveCancellation {
            id: 18,
            handle: handle.clone(),
            identity: RequestIdentity {
                request_id: "00000000000000000000000000000011".to_owned(),
                connection_id: "00000000000000000000000000000012".to_owned(),
                attempt_id: "00000000000000000000000000000013".to_owned(),
            },
            request_deadline: Instant::now(),
        });

        assert!(pending.is_none());
        assert!(!handle.is_cancelled());
        registry.finish_active(18);
        assert!(matches!(
            registry.request_cancellation(),
            CancellationRequest::Idle
        ));
        assert!(registry.queue_run());

        let next_handle = ObserverCancellationHandle::new();
        assert!(
            registry
                .install(ActiveCancellation {
                    id: 19,
                    handle: next_handle.clone(),
                    identity: RequestIdentity {
                        request_id: "00000000000000000000000000000021".to_owned(),
                        connection_id: "00000000000000000000000000000022".to_owned(),
                        attempt_id: "00000000000000000000000000000023".to_owned(),
                    },
                    request_deadline: Instant::now(),
                })
                .is_none()
        );
        assert!(!next_handle.is_cancelled());
    }

    #[test]
    fn resource_boundary_scenario_completes_all_requests_on_initialized_runtime() {
        run_resource_boundary_scenario("correctness-anchor");
    }

    #[test]
    #[ignore = "explicitly run to qualify ordinary overlap collection throughput"]
    fn ordinary_overlap_collection_scales_on_initialized_correctness_fixture() {
        let isolated = IsolatedMeasurementHost::new();
        let (profile, prior_game_ids, fixture) = isolated.seed_fixture_for("correctness-anchor");
        let verified_before = isolated
            .host
            .with_observer_measurement_executor(|executor, context| {
                SqliteObserverV1Queries::new(executor, limits())
                    .validate_deterministic_fixture(context, profile)
            })
            .expect("fixture verification runtime")
            .expect("fixture verification before observations");
        assert_eq!(fixture.manifest, verified_before.manifest);
        for operation in [
            "OrdinaryReadBaseline",
            "OrdinaryReadMembershipOverlap",
            "OrdinaryWriteBaseline",
            "OrdinaryWriteMembershipOverlap",
        ] {
            let started = Instant::now();
            let result = isolated
                .host
                .with_observer_measurement_executor(|executor, _context| {
                    measure_ordinary_operations(
                        isolated.host.clone(),
                        executor,
                        operation,
                        &prior_game_ids,
                        ObserverCancellationHandle::new(),
                        Instant::now() + Duration::from_secs(1_800),
                        ORDINARY_MEASUREMENT_OBSERVATIONS,
                    )
                })
                .expect("ordinary collector runtime");
            let elapsed = started.elapsed();
            assert!(result.complete, "{operation}: {}", result.report);
            assert!(result.report.len() <= MAX_SCENARIO_REPORT_BYTES);
            assert!(result.report.contains("ordinaryObservationCount=2000\n"));

            let attempt_count = result
                .report
                .lines()
                .find_map(|line| line.strip_prefix("ordinaryObserverAttemptCount="))
                .and_then(|value| value.parse::<usize>().ok())
                .expect("observer attempt count is present");
            let coordination_ns = result
                .report
                .lines()
                .find_map(|line| line.strip_prefix("ordinaryCoordinationWaitTotalNs="))
                .and_then(|value| value.parse::<u64>().ok())
                .expect("coordination wait is present");
            if operation.ends_with("MembershipOverlap") {
                assert!(attempt_count > 0, "{operation}: {}", result.report);
                let timing_rows = result
                    .report
                    .lines()
                    .find_map(|line| line.strip_prefix("ordinaryTimingRows="))
                    .expect("timing rows are present");
                let mut observations_by_attempt = std::collections::HashMap::new();
                for row in timing_rows.split(';') {
                    let attempt_index = row
                        .split(',')
                        .nth(12)
                        .and_then(|value| value.parse::<usize>().ok())
                        .expect("each overlap row identifies its observer attempt");
                    *observations_by_attempt
                        .entry(attempt_index)
                        .or_insert(0usize) += 1;
                }
                assert!(
                    observations_by_attempt.values().any(|count| *count > 1),
                    "{operation} did not collect multiple observations per attempt"
                );
            } else {
                assert_eq!(attempt_count, 0, "{operation}: {}", result.report);
            }
            let throughput = ORDINARY_MEASUREMENT_OBSERVATIONS as f64
                / elapsed.as_secs_f64().max(f64::MIN_POSITIVE);
            eprintln!(
                "ordinaryScale operation={operation} observations={} observerAttempts={attempt_count} coordinationWaitNs={coordination_ns} reportBytes={} elapsedMs={} observationsPerSecond={throughput:.1}",
                ORDINARY_MEASUREMENT_OBSERVATIONS,
                result.report.len(),
                elapsed.as_millis(),
            );
        }

        let verified_after = isolated
            .host
            .with_observer_measurement_executor(|executor, context| {
                SqliteObserverV1Queries::new(executor, limits())
                    .validate_deterministic_fixture(context, profile)
            })
            .expect("post-observation fixture verification runtime")
            .expect("fixture verification after observations");
        assert_eq!(fixture.manifest, verified_after.manifest);
    }

    #[test]
    #[ignore = "full-size stress fixture scenario is run explicitly in Release mode"]
    fn stress_fixture_scenario_completes_all_requests_on_initialized_runtime() {
        run_resource_boundary_scenario("stress-proposed");
    }

    fn run_resource_boundary_scenario(profile_id: &str) {
        let isolated = IsolatedMeasurementHost::new();
        let (profile, prior_game_ids, fixture) = isolated.seed_fixture_for(profile_id);
        let verified_before = isolated
            .host
            .with_observer_measurement_executor(|executor, context| {
                SqliteObserverV1Queries::new(executor, limits())
                    .validate_deterministic_fixture(context, profile)
            })
            .expect("fixture verification runtime")
            .expect("fixture verification before measurements");
        assert_eq!(fixture.manifest, verified_before.manifest);

        let ordinary_results = [
            "OrdinaryReadBaseline",
            "OrdinaryReadMembershipOverlap",
            "OrdinaryWriteBaseline",
            "OrdinaryWriteMembershipOverlap",
        ]
        .map(|operation| {
            isolated
                .host
                .with_observer_measurement_executor(|executor, _context| {
                    measure_ordinary_operations(
                        isolated.host.clone(),
                        executor,
                        operation,
                        &prior_game_ids,
                        ObserverCancellationHandle::new(),
                        Instant::now() + Duration::from_secs(180),
                        2,
                    )
                })
                .expect("ordinary scenario runtime")
        });
        let result = isolated
            .host
            .with_observer_measurement_executor(|executor, _context| {
                measure_resource_admission_boundaries(
                    isolated.host.clone(),
                    executor,
                    &prior_game_ids,
                    ObserverCancellationHandle::new(),
                    Instant::now() + Duration::from_secs(180),
                    1,
                )
            })
            .expect("measurement scenario runtime");
        let wal_probe = isolated
            .host
            .with_observer_measurement_executor(|executor, context| {
                let queries = SqliteObserverV1Queries::new(executor.clone(), limits());
                measure_retained_history_wal_probe_with_clocks(
                    isolated.host.clone(),
                    executor,
                    context,
                    queries,
                    ObserverCancellationHandle::new(),
                    || Some(1_000),
                    || Some(1_001),
                )
            })
            .expect("WAL scenario runtime")
            .expect("WAL scenario completes");
        drop(wal_probe);

        assert!(
            ordinary_results.iter().all(|result| result.complete) && result.complete,
            "ordinary reports: {:?}\nresource report: {}",
            ordinary_results
                .iter()
                .map(|result| &result.report)
                .collect::<Vec<_>>(),
            result.report
        );
        for ordinary in &ordinary_results {
            assert!(ordinary.report.contains("ordinaryRequestedSamples=2\n"));
            assert!(ordinary.report.contains("ordinaryTimingSchemaVersion=4\n"));
            if ordinary.report.contains("ordinaryOverlapRequired=true") {
                assert!(ordinary.report.contains("ordinaryOverlapCount=2\n"));
                let successful_attempts = ordinary
                    .report
                    .lines()
                    .find_map(|line| line.strip_prefix("ordinaryObserverSuccessfulCount="))
                    .and_then(|value| value.parse::<usize>().ok())
                    .expect("observer success count is reported");
                assert!(successful_attempts >= 1, "{}", ordinary.report);
            }
            if ordinary
                .report
                .contains("ordinaryApi=Runtime::update_appearance_settings")
            {
                assert!(ordinary.report.contains("ordinaryCommittedChangeCount=2\n"));
                assert!(
                    ordinary
                        .report
                        .contains("ordinaryRestorationVerified=true\n")
                );
            }
        }
        assert!(
            result
                .report
                .contains("resourceAdmissionRepetitionCount=1\n")
        );
        for case in [
            "ResponseBelowRep1",
            "ResponseAtRep1",
            "ResponseAboveRep1",
            "AllocationBelowRep1",
            "AllocationAtRep1",
            "AllocationAboveRep1",
        ] {
            assert!(
                result
                    .report
                    .contains(&format!("resourceCase{case}Valid=true\n")),
                "resource case {case} was not admitted: {}",
                result.report
            );
        }
        let wal_report = current_scenario_report();
        assert!(wal_report.contains("scenarioType=retained_history_wal_snapshot\n"));
        assert!(
            wal_report.contains("historySnapshotOwner=operation_scoped_read_only_transaction\n")
        );
        assert!(wal_report.contains("historySnapshotOwnedDuringHook=true\n"));
        assert!(
            wal_report.contains("scenarioReportComplete=true\n"),
            "{wal_report}"
        );
        let verified = isolated
            .host
            .with_observer_measurement_executor(|executor, context| {
                SqliteObserverV1Queries::new(executor, limits())
                    .validate_deterministic_fixture(context, profile)
            })
            .expect("fixture verification runtime")
            .expect("fixture verification");
        assert_eq!(fixture.manifest, verified.manifest);
        if profile_id == "stress-proposed" {
            println!("hostSmokeProfile={profile_id}");
            println!("hostSmokeFixtureManifest={:?}", verified.manifest);
            for (index, ordinary) in ordinary_results.iter().enumerate() {
                println!("hostSmokeOrdinaryScenario{index}=\n{}", ordinary.report);
            }
            println!("hostSmokeResourceBoundaryScenario=\n{}", result.report);
            println!("hostSmokeWalScenario=\n{}", wal_report);
        }
    }

    #[test]
    fn scenario_cancellation_propagates_to_child_and_retires_it_before_next_attempt() {
        let isolated = IsolatedMeasurementHost::new();
        let parent = ObserverCancellationHandle::new();
        let owner =
            MeasurementScenarioOwner::new(parent.clone(), Instant::now() + Duration::from_secs(5))
                .expect("bounded scenario monitor");
        let scenario = owner.control();
        let (started_sender, started_receiver) = std::sync::mpsc::channel();
        let worker_host = isolated.host.clone();
        let worker_scenario = scenario.clone();
        let worker = std::thread::spawn(move || {
            with_measurement_observer_attempt(
                &worker_host,
                &worker_scenario,
                Duration::from_secs(5),
                |_context, child| {
                    started_sender.send(()).expect("publish active child");
                    while !child.is_cancelled() {
                        std::thread::yield_now();
                    }
                    child.is_cancelled()
                },
            )
        });
        started_receiver
            .recv_timeout(Duration::from_secs(1))
            .expect("child attempt became active");
        assert!(parent.cancel().expect("parent cancellation accepted"));
        assert!(worker.join().expect("scenario worker joined").unwrap().0);
        assert!(scenario.is_cancelled());
        assert!(
            scenario
                .state
                .active_child
                .lock()
                .expect("child registry available")
                .is_none()
        );
        assert!(
            with_measurement_observer_attempt(
                &isolated.host,
                &scenario,
                Duration::from_secs(1),
                |_context, _child| (),
            )
            .is_err()
        );

        let pending = [PendingOrdinaryTimingSample {
            sample: OrdinaryTimingSample {
                api_started_ns: 10,
                api_terminal_ns: 20,
                verification_started_ns: Some(21),
                verification_terminal_ns: Some(22),
                timing: MeasurementWorkTimingSnapshot::default(),
                api_succeeded: true,
                verified: true,
            },
            coordination_wait_ns: 0,
        }];
        let cancelled_interval = [ObserverAttemptInterval {
            attempt_id: "cancelled-attempt".to_owned(),
            runtime_trace_id: Some("a".repeat(32)),
            started_ns: 1,
            finished_ns: 30,
            outcome: Err(ObserverAttemptFailure::Query {
                code: ObserverV1FailureCode::Cancelled,
                stage: ObserverV1FailureStage::Cancel,
            }),
        }];
        let mut rows = String::new();
        let (overlaps, unqualified) =
            finalize_ordinary_timing_rows(&mut rows, &pending, &cancelled_interval, true);
        assert_eq!((overlaps, unqualified), (0, 1));
        assert_eq!(rows.split(';').count(), 1);
        assert!(rows.ends_with(",0,false"));
    }

    #[test]
    fn many_ordinary_observations_bind_to_one_completed_observer_attempt() {
        let pending = (0..ORDINARY_MEASUREMENT_OBSERVATIONS)
            .map(|index| {
                let started = u64::try_from(index).unwrap_or(u64::MAX) * 100 + 10;
                PendingOrdinaryTimingSample {
                    sample: OrdinaryTimingSample {
                        api_started_ns: started,
                        api_terminal_ns: started + 5,
                        verification_started_ns: Some(started + 6),
                        verification_terminal_ns: Some(started + 7),
                        timing: MeasurementWorkTimingSnapshot::default(),
                        api_succeeded: true,
                        verified: true,
                    },
                    coordination_wait_ns: 0,
                }
            })
            .collect::<Vec<_>>();
        let intervals = [ObserverAttemptInterval {
            attempt_id: "one-successful-attempt".to_owned(),
            runtime_trace_id: Some("b".repeat(32)),
            started_ns: 1,
            finished_ns: u64::MAX,
            outcome: Ok(()),
        }];
        let mut rows = String::with_capacity(256 * 1024);

        let (overlaps, unqualified) =
            finalize_ordinary_timing_rows(&mut rows, &pending, &intervals, true);

        assert_eq!(overlaps, ORDINARY_MEASUREMENT_OBSERVATIONS);
        assert_eq!(unqualified, 0);
        assert_eq!(rows.split(';').count(), ORDINARY_MEASUREMENT_OBSERVATIONS);
        assert!(rows.split(';').all(|row| {
            row.split(',').nth(12) == Some("0") && row.split(',').nth(13) == Some("true")
        }));
        assert!(rows.len() < MAX_SCENARIO_REPORT_BYTES);
        assert!(rows.starts_with("10,15,16,17,0,"));
        assert!(rows.ends_with(",0,true"));
    }

    #[test]
    fn failed_observer_attempt_does_not_qualify_ordinary_overlap() {
        let pending = [PendingOrdinaryTimingSample {
            sample: OrdinaryTimingSample {
                api_started_ns: 10,
                api_terminal_ns: 20,
                verification_started_ns: Some(21),
                verification_terminal_ns: Some(22),
                timing: MeasurementWorkTimingSnapshot::default(),
                api_succeeded: true,
                verified: true,
            },
            coordination_wait_ns: 0,
        }];
        let intervals = [ObserverAttemptInterval {
            attempt_id: "failed-attempt".to_owned(),
            runtime_trace_id: Some("c".repeat(32)),
            started_ns: 1,
            finished_ns: 30,
            outcome: Err(ObserverAttemptFailure::Query {
                code: ObserverV1FailureCode::Busy,
                stage: ObserverV1FailureStage::Read,
            }),
        }];
        let mut rows = String::new();

        let (overlaps, unqualified) =
            finalize_ordinary_timing_rows(&mut rows, &pending, &intervals, true);

        assert_eq!((overlaps, unqualified), (0, 1));
        assert!(rows.ends_with(",0,false"));
    }

    #[test]
    fn observer_attempt_interval_preserves_typed_query_failure() {
        let interval = ObserverAttemptInterval {
            attempt_id: "attempt-7".to_owned(),
            runtime_trace_id: Some("a".repeat(32)),
            started_ns: 10,
            finished_ns: 20,
            outcome: Err(observer_attempt_failure_from_query_error(
                &ObserverV1QueryError::Busy,
            )),
        };

        assert_eq!(
            format_observer_attempt_interval(&interval),
            "attempt-7,10,20,false,query,Busy,Read,aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        );
    }

    #[test]
    fn observer_attempt_interval_preserves_typed_admission_failure() {
        let interval = ObserverAttemptInterval {
            attempt_id: "attempt-8".to_owned(),
            runtime_trace_id: None,
            started_ns: 30,
            finished_ns: 31,
            outcome: Err(ObserverAttemptFailure::Admission(
                ObserverAttemptAdmissionFailure::RuntimeOperationAdmissionFailed,
            )),
        };

        assert_eq!(
            format_observer_attempt_interval(&interval),
            "attempt-8,30,31,false,admission,runtime_operation_admission_failed,Admission,none"
        );
    }

    #[test]
    fn verification_only_overlap_does_not_qualify_an_ordinary_write() {
        let pending = [PendingOrdinaryTimingSample {
            sample: OrdinaryTimingSample {
                api_started_ns: 10,
                api_terminal_ns: 20,
                verification_started_ns: Some(21),
                verification_terminal_ns: Some(30),
                timing: MeasurementWorkTimingSnapshot::default(),
                api_succeeded: true,
                verified: true,
            },
            coordination_wait_ns: 0,
        }];
        let intervals = [ObserverAttemptInterval {
            attempt_id: "verification-only".to_owned(),
            runtime_trace_id: Some("d".repeat(32)),
            started_ns: 21,
            finished_ns: 30,
            outcome: Ok(()),
        }];
        let mut rows = String::new();

        let (overlaps, unqualified) =
            finalize_ordinary_timing_rows(&mut rows, &pending, &intervals, true);

        assert_eq!((overlaps, unqualified), (0, 1));
        assert!(rows.ends_with(",-1,false"));
    }

    #[test]
    fn scenario_deadline_cancels_active_child_and_retires_attempt() {
        let isolated = IsolatedMeasurementHost::new();
        let parent = ObserverCancellationHandle::new();
        let owner =
            MeasurementScenarioOwner::new(parent, Instant::now() + Duration::from_millis(250))
                .expect("bounded scenario monitor");
        let scenario = owner.control();
        let (started_sender, started_receiver) = std::sync::mpsc::channel();
        let worker_host = isolated.host.clone();
        let worker_scenario = scenario.clone();
        let worker = std::thread::spawn(move || {
            with_measurement_observer_attempt(
                &worker_host,
                &worker_scenario,
                Duration::from_secs(5),
                |_context, child| {
                    started_sender.send(()).expect("publish active child");
                    let observation_deadline = Instant::now() + Duration::from_secs(2);
                    while !child.is_cancelled() && Instant::now() < observation_deadline {
                        std::thread::yield_now();
                    }
                    child.is_cancelled()
                },
            )
        });
        started_receiver
            .recv_timeout(Duration::from_secs(1))
            .expect("child attempt became active before scenario expiry");
        assert!(worker.join().expect("scenario worker joined").unwrap().0);
        assert!(scenario.is_cancelled());
        assert!(
            scenario
                .state
                .active_child
                .lock()
                .expect("child registry available")
                .is_none()
        );
        assert!(
            with_measurement_observer_attempt(
                &isolated.host,
                &scenario,
                Duration::from_secs(1),
                |_context, _child| (),
            )
            .is_err()
        );
    }

    #[test]
    fn dropping_scenario_owner_cancels_child_before_monitor_cleanup() {
        let isolated = IsolatedMeasurementHost::new();
        let owner = MeasurementScenarioOwner::new(
            ObserverCancellationHandle::new(),
            Instant::now() + Duration::from_secs(5),
        )
        .expect("bounded scenario monitor");
        let scenario = owner.control();
        let (started_sender, started_receiver) = std::sync::mpsc::channel();
        let worker_host = isolated.host.clone();
        let worker_scenario = scenario.clone();
        let worker = std::thread::spawn(move || {
            with_measurement_observer_attempt(
                &worker_host,
                &worker_scenario,
                Duration::from_secs(5),
                |_context, child| {
                    started_sender.send(()).expect("publish active child");
                    let observation_deadline = Instant::now() + Duration::from_secs(2);
                    while !child.is_cancelled() && Instant::now() < observation_deadline {
                        std::thread::yield_now();
                    }
                    child.is_cancelled()
                },
            )
        });
        started_receiver
            .recv_timeout(Duration::from_secs(1))
            .expect("child attempt became active before owner cleanup");
        drop(owner);
        assert!(worker.join().expect("scenario worker joined").unwrap().0);
        assert!(scenario.is_cancelled());
        assert!(
            scenario
                .state
                .active_child
                .lock()
                .expect("child registry available")
                .is_none()
        );
    }
}
