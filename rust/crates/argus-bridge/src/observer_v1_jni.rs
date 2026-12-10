//! JNI boundary for the app-owned production ObserverV1 socket endpoint.

use std::panic::{AssertUnwindSafe, catch_unwind};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use argus_application::{ApplicationPortError, GameId, OperationContext, PersistenceError};
use argus_runtime::RuntimeInstanceId;
use argus_runtime::observer_v1::{
    ObserverCancellationHandle, ObserverV1DecodedOperation, ObserverV1DecodedRequest,
    ObserverV1FailureCode, ObserverV1FailureResponseMetadata, ObserverV1FailureStage,
    ObserverV1QueryError, ObserverV1RequestCorrelation, ObserverV1RequestDecodeError,
    ObserverV1ResourceLimits, ObserverV1SuccessResponseMetadata, SqliteDatabaseExecutor,
    SqliteExecutorError, SqliteObserverV1Queries, correlate_observer_request_v1,
    decode_observer_cancellation_v1, decode_observer_request_v1, frame_observer_message_v1_bounded,
    serialize_observer_failure_response_v1_bounded,
    serialize_observer_success_response_v1_from_json_owned_bounded,
};
use jni::JNIEnv;
use jni::JavaVM;
use jni::objects::{JByteArray, JClass, JObject, JString, JValue};
use jni::sys::{jboolean, jlong};

const MAX_REQUEST_BODY_BYTES: usize = 16 * 1024;
const MAX_RESPONSE_BODY_BYTES: usize = 32 * 1024 * 1024;
const MAX_RESPONSE_FRAME_BYTES: usize = MAX_RESPONSE_BODY_BYTES + 4;
const MAX_HOST_REQUEST_BUDGET: Duration = Duration::from_secs(90);
const ACTIVE_READ_COMPLETE: i32 = 0;
const ACTIVE_READ_CANCELLED: i32 = 1;
const ACTIVE_READ_TIMED_OUT: i32 = 4;

#[derive(Debug, PartialEq, Eq)]
enum PreparedObserverFrame {
    Success(Vec<u8>),
    Failure(Vec<u8>),
    CancellationFailure(Vec<u8>),
}

struct ActiveRequest {
    token: u64,
    runtime_instance_id: RuntimeInstanceId,
    request_id: String,
    connection_id: String,
    attempt_id: String,
    cancellation: ObserverCancellationHandle,
}

static ACTIVE_REQUEST: OnceLock<Mutex<Option<ActiveRequest>>> = OnceLock::new();

fn active_request_slot() -> &'static Mutex<Option<ActiveRequest>> {
    ACTIVE_REQUEST.get_or_init(|| Mutex::new(None))
}

fn operation_budget(operation: &ObserverV1DecodedOperation) -> Duration {
    match operation {
        ObserverV1DecodedOperation::Readiness => Duration::from_secs(5),
        ObserverV1DecodedOperation::GetJob { .. }
        | ObserverV1DecodedOperation::RetainedLibraryRefreshHistory => Duration::from_secs(2),
        ObserverV1DecodedOperation::AllActiveLibraryMembership { .. } => Duration::from_secs(90),
    }
}

fn bounded_request_budget(
    requested_budget_ms: u32,
    operation: &ObserverV1DecodedOperation,
) -> Duration {
    Duration::from_millis(u64::from(requested_budget_ms))
        .min(operation_budget(operation))
        .min(MAX_HOST_REQUEST_BUDGET)
}

fn effective_request_budget_ms(body: &[u8]) -> Option<u64> {
    let request = decode_observer_request_v1(body).ok()?;
    u64::try_from(
        bounded_request_budget(
            request.metadata().remaining_budget_ms,
            request.decoded_operation(),
        )
        .as_millis(),
    )
    .ok()
}

fn request_deadline_from(
    now: Instant,
    frame_acquisition_elapsed_nanos: u64,
    budget: Duration,
) -> Instant {
    if u128::from(frame_acquisition_elapsed_nanos) >= budget.as_nanos() {
        return now;
    }
    let Some(accepted) = now.checked_sub(Duration::from_nanos(frame_acquisition_elapsed_nanos))
    else {
        return now;
    };
    accepted.checked_add(budget).unwrap_or(now)
}

fn request_deadline(
    request: &ObserverV1DecodedRequest,
    frame_acquisition_elapsed_nanos: u64,
) -> Instant {
    request_deadline_from(
        Instant::now(),
        frame_acquisition_elapsed_nanos,
        bounded_request_budget(
            request.metadata().remaining_budget_ms,
            request.decoded_operation(),
        ),
    )
}

fn elapsed_realtime_ms(env: &mut JNIEnv<'_>) -> Option<u64> {
    let value = env
        .call_static_method("android/os/SystemClock", "elapsedRealtime", "()J", &[])
        .ok()?
        .j()
        .ok()?;
    u64::try_from(value).ok()
}

fn elapsed_realtime_ms_from_vm(vm: &JavaVM) -> Option<u64> {
    let mut env = vm.attach_current_thread().ok()?;
    elapsed_realtime_ms(&mut env)
}

fn decoded_query(
    env: &mut JNIEnv<'_>,
    executor: SqliteDatabaseExecutor,
    context: OperationContext,
    request: &ObserverV1DecodedRequest,
    cancellation: ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1QueryError> {
    let queries = SqliteObserverV1Queries::new(executor, ObserverV1ResourceLimits::production());
    match request.decoded_operation() {
        ObserverV1DecodedOperation::Readiness => queries.readiness(&cancellation),
        ObserverV1DecodedOperation::GetJob { job_run_id } => {
            queries.get_job(context, job_run_id.clone(), cancellation)
        }
        ObserverV1DecodedOperation::RetainedLibraryRefreshHistory => {
            let vm = Arc::new(
                env.get_java_vm()
                    .map_err(|_| ObserverV1QueryError::ClockUnavailable)?,
            );
            let start_vm = Arc::clone(&vm);
            queries.retained_library_refresh_history_with_clocks(
                context,
                move || elapsed_realtime_ms_from_vm(&start_vm),
                move || elapsed_realtime_ms_from_vm(&vm),
                cancellation,
            )
        }
        ObserverV1DecodedOperation::AllActiveLibraryMembership { prior_game_ids } => {
            let mut ids = Vec::new();
            ids.try_reserve_exact(prior_game_ids.len())
                .map_err(|_| ObserverV1QueryError::ResourceLimitExceeded)?;
            for value in prior_game_ids {
                ids.push(
                    GameId::try_from(value.as_str())
                        .map_err(|_| ObserverV1QueryError::InvalidLimits)?,
                );
            }
            queries.all_active_library_membership(context, &ids, cancellation)
        }
    }
}

fn failure_for_decode_error(
    error: ObserverV1RequestDecodeError,
) -> (ObserverV1FailureCode, ObserverV1FailureStage) {
    use ObserverV1FailureCode as Code;
    use ObserverV1FailureStage as Stage;
    match error {
        ObserverV1RequestDecodeError::ResourceLimitExceeded => {
            (Code::ResourceLimitExceeded, Stage::Validate)
        }
        ObserverV1RequestDecodeError::UnsupportedVersion => {
            (Code::UnsupportedVersion, Stage::Parse)
        }
        ObserverV1RequestDecodeError::UnsupportedOperation => {
            (Code::UnsupportedOperation, Stage::Validate)
        }
        ObserverV1RequestDecodeError::MalformedRequest => (Code::MalformedRequest, Stage::Parse),
    }
}

fn failure_for_query_error(
    error: &ObserverV1QueryError,
    cancellation: &ObserverCancellationHandle,
) -> (ObserverV1FailureCode, ObserverV1FailureStage) {
    use ObserverV1FailureCode as Code;
    use ObserverV1FailureStage as Stage;
    if cancellation.deadline_exceeded() {
        return (Code::TimedOut, Stage::Read);
    }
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
        #[cfg(feature = "observer-measurement")]
        ObserverV1QueryError::FixtureProfileConflict
        | ObserverV1QueryError::FixtureManifestMismatch => {
            (Code::IncompleteEvidence, Stage::Validate)
        }
        #[cfg(feature = "observer-measurement")]
        ObserverV1QueryError::InvalidFixtureProfile => (Code::MalformedRequest, Stage::Validate),
        ObserverV1QueryError::Cancelled => (Code::Cancelled, Stage::Cancel),
        ObserverV1QueryError::Busy => (Code::Busy, Stage::Read),
        ObserverV1QueryError::Application(error) => match error {
            ApplicationPortError::LibraryViewStale => (Code::StaleLibraryView, Stage::Read),
            ApplicationPortError::LibraryViewTokenInvalid => {
                (Code::InvalidLibraryViewToken, Stage::Validate)
            }
            ApplicationPortError::Persistence(PersistenceError::DatabaseLocked) => {
                (Code::Busy, Stage::Read)
            }
            ApplicationPortError::Persistence(PersistenceError::Cancelled) => {
                (Code::Cancelled, Stage::Cancel)
            }
            ApplicationPortError::LibraryViewUnavailable | ApplicationPortError::Persistence(_) => {
                (Code::IncompleteMembership, Stage::Read)
            }
            ApplicationPortError::EventRecording => (Code::InternalError, Stage::Read),
        },
        ObserverV1QueryError::Executor(SqliteExecutorError::ObserverTimedOut) => {
            (Code::TimedOut, Stage::Read)
        }
        ObserverV1QueryError::Executor(SqliteExecutorError::ObserverCancelled) => {
            (Code::Cancelled, Stage::Cancel)
        }
        ObserverV1QueryError::Executor(SqliteExecutorError::ObserverBusy)
        | ObserverV1QueryError::Executor(SqliteExecutorError::DatabaseLocked) => {
            (Code::Busy, Stage::Read)
        }
        ObserverV1QueryError::Executor(_) => (Code::InternalError, Stage::Read),
        ObserverV1QueryError::Serialization(_) => (Code::InternalError, Stage::Serialize),
    }
}

fn failure_frame(
    identity: (&str, &str, &str),
    code: ObserverV1FailureCode,
    stage: ObserverV1FailureStage,
    request_cancellation: Option<&ObserverCancellationHandle>,
) -> Option<Vec<u8>> {
    let cancellation = ObserverCancellationHandle::new();
    if let Some(deadline) =
        request_cancellation.and_then(|handle| handle.effective_request_deadline())
    {
        cancellation.set_request_deadline(deadline);
    }
    let body = serialize_observer_failure_response_v1_bounded(
        ObserverV1FailureResponseMetadata {
            request_id: identity.0,
            connection_id: identity.1,
            attempt_id: identity.2,
            code,
            stage,
            application_error: None,
        },
        MAX_RESPONSE_BODY_BYTES,
        &cancellation,
    )
    .ok()?;
    frame_observer_message_v1_bounded(&body, MAX_RESPONSE_FRAME_BYTES, &cancellation).ok()
}

fn decode_failure_frame(body: &[u8], error: ObserverV1RequestDecodeError) -> Option<Vec<u8>> {
    let correlation: ObserverV1RequestCorrelation = correlate_observer_request_v1(body)?;
    failure_frame(
        correlation.identities(),
        failure_for_decode_error(error).0,
        failure_for_decode_error(error).1,
        None,
    )
}

fn deliver_frame(env: &mut JNIEnv<'_>, socket: &JObject<'_>, frame: Vec<u8>) -> bool {
    let Ok(output) = env
        .call_method(socket, "getOutputStream", "()Ljava/io/OutputStream;", &[])
        .and_then(|value| value.l())
    else {
        return false;
    };
    let Ok(bytes) = env.byte_array_from_slice(&frame) else {
        return false;
    };
    env.call_method(
        &output,
        "write",
        "([B)V",
        &[JValue::Object(&JObject::from(bytes))],
    )
    .and_then(|_| env.call_method(&output, "flush", "()V", &[]))
    .is_ok()
}

fn register_request(
    token: u64,
    runtime_instance_id: RuntimeInstanceId,
    request: &ObserverV1DecodedRequest,
    cancellation: ObserverCancellationHandle,
) -> bool {
    let identity = request.metadata();
    let mut active = match active_request_slot().lock() {
        Ok(active) => active,
        Err(_) => return false,
    };
    if active.is_some() {
        return false;
    }
    *active = Some(ActiveRequest {
        token,
        runtime_instance_id,
        request_id: identity.request_id.to_owned(),
        connection_id: identity.connection_id.to_owned(),
        attempt_id: identity.attempt_id.to_owned(),
        cancellation,
    });
    true
}

fn active_request_matches(
    active: &ActiveRequest,
    token: u64,
    runtime_instance_id: RuntimeInstanceId,
    identities: (&str, &str, &str),
) -> bool {
    active.token == token
        && active.runtime_instance_id == runtime_instance_id
        && active.request_id == identities.0
        && active.connection_id == identities.1
        && active.attempt_id == identities.2
}

fn owned_request_cancellation(
    active: &ActiveRequest,
    token: u64,
    runtime_instance_id: RuntimeInstanceId,
) -> Option<ObserverCancellationHandle> {
    (active.token == token && active.runtime_instance_id == runtime_instance_id)
        .then(|| active.cancellation.clone())
}

fn runtime_instance_id_from_java(
    env: &mut JNIEnv<'_>,
    value: &JString<'_>,
) -> Option<RuntimeInstanceId> {
    let value: String = env.get_string(value).ok()?.into();
    RuntimeInstanceId::from_hex(&value).ok()
}

fn active_read_start(env: &mut JNIEnv<'_>, active_read: &JObject<'_>) -> Option<bool> {
    env.call_method(active_read, "start", "()Z", &[])
        .ok()?
        .z()
        .ok()
}

fn active_read_finish(env: &mut JNIEnv<'_>, active_read: &JObject<'_>) -> Option<i32> {
    env.call_method(active_read, "finishForResponse", "()I", &[])
        .ok()?
        .i()
        .ok()
}

fn deliver_in_runtime_generation(
    env: &mut JNIEnv<'_>,
    socket: &JObject<'_>,
    runtime_instance_id: RuntimeInstanceId,
    frame: Vec<u8>,
) -> bool {
    super::host()
        .with_observer_v1_generation(runtime_instance_id, || deliver_frame(env, socket, frame))
        .unwrap_or(false)
}

fn finalize_prepared_frame(
    prepared_frame: Option<PreparedObserverFrame>,
    active_read_result: i32,
    identities: (&str, &str, &str),
    cancellation: &ObserverCancellationHandle,
) -> Option<PreparedObserverFrame> {
    match active_read_result {
        ACTIVE_READ_COMPLETE if cancellation.is_cancelled() => {
            let code = if cancellation.deadline_exceeded() {
                ObserverV1FailureCode::TimedOut
            } else {
                ObserverV1FailureCode::Cancelled
            };
            failure_frame(
                identities,
                code,
                ObserverV1FailureStage::Read,
                Some(cancellation),
            )
            .map(PreparedObserverFrame::CancellationFailure)
        }
        ACTIVE_READ_COMPLETE => prepared_frame,
        ACTIVE_READ_CANCELLED => {
            let code = if cancellation.deadline_exceeded() {
                ObserverV1FailureCode::TimedOut
            } else {
                ObserverV1FailureCode::Cancelled
            };
            failure_frame(
                identities,
                code,
                ObserverV1FailureStage::Read,
                Some(cancellation),
            )
            .map(PreparedObserverFrame::CancellationFailure)
        }
        ACTIVE_READ_TIMED_OUT => {
            cancellation.expire_request();
            failure_frame(
                identities,
                ObserverV1FailureCode::TimedOut,
                ObserverV1FailureStage::Read,
                Some(cancellation),
            )
            .map(PreparedObserverFrame::CancellationFailure)
        }
        _ => None,
    }
}

/// Delivers the selected response unless cancellation won before terminal commit.
fn deliver_response_or_cancellation(
    frame: Vec<u8>,
    cancellation: &ObserverCancellationHandle,
    identities: (&str, &str, &str),
    response_commit_won: bool,
    deliver: impl FnOnce(Vec<u8>) -> bool,
) -> bool {
    if response_commit_won {
        return deliver(frame);
    }
    if !cancellation.is_cancelled() {
        return false;
    }

    let code = if cancellation.deadline_exceeded() {
        ObserverV1FailureCode::TimedOut
    } else {
        ObserverV1FailureCode::Cancelled
    };
    failure_frame(
        identities,
        code,
        ObserverV1FailureStage::Transport,
        Some(cancellation),
    )
    .is_some_and(|frame| cancellation.try_commit_cancellation_response() && deliver(frame))
}

fn deliver_finalized_frame(
    frame: PreparedObserverFrame,
    cancellation: &ObserverCancellationHandle,
    identities: (&str, &str, &str),
    deliver: impl FnOnce(Vec<u8>) -> bool,
) -> bool {
    match frame {
        PreparedObserverFrame::Success(frame) => deliver_response_or_cancellation(
            frame,
            cancellation,
            identities,
            cancellation.try_commit_response(),
            deliver,
        ),
        PreparedObserverFrame::Failure(frame) => deliver_response_or_cancellation(
            frame,
            cancellation,
            identities,
            cancellation.try_commit_failure_response(),
            deliver,
        ),
        PreparedObserverFrame::CancellationFailure(frame) => {
            cancellation.try_commit_cancellation_response() && deliver(frame)
        }
    }
}

fn execute_request(
    env: &mut JNIEnv<'_>,
    socket: &JObject<'_>,
    active_read: &JObject<'_>,
    token: u64,
    runtime_instance_id: RuntimeInstanceId,
    frame_acquisition_elapsed_nanos: u64,
    body: &[u8],
) -> Option<bool> {
    let request = match decode_observer_request_v1(body) {
        Ok(request) => request,
        Err(error) => {
            let frame = decode_failure_frame(body, error)?;
            return Some(deliver_in_runtime_generation(
                env,
                socket,
                runtime_instance_id,
                frame,
            ));
        }
    };
    let identity = request.metadata();
    let deadline = request_deadline(&request, frame_acquisition_elapsed_nanos);
    let cancellation = ObserverCancellationHandle::new();
    cancellation.set_request_deadline(deadline);
    if !register_request(token, runtime_instance_id, &request, cancellation.clone()) {
        let frame = failure_frame(
            (
                identity.request_id,
                identity.connection_id,
                identity.attempt_id,
            ),
            ObserverV1FailureCode::Busy,
            ObserverV1FailureStage::Accept,
            None,
        )?;
        return Some(deliver_in_runtime_generation(
            env,
            socket,
            runtime_instance_id,
            frame,
        ));
    }
    if !active_read_start(env, active_read)? {
        return Some(false);
    }
    let started = elapsed_realtime_ms(env)?;
    let host_result = super::host().with_observer_v1_generation(runtime_instance_id, || {
        let prepared_frame = match super::host().with_observer_v1_executor(
            runtime_instance_id,
            |executor, context| {
                if Instant::now() >= deadline {
                    cancellation.expire_request();
                    return failure_frame(
                        (
                            identity.request_id,
                            identity.connection_id,
                            identity.attempt_id,
                        ),
                        ObserverV1FailureCode::TimedOut,
                        ObserverV1FailureStage::Parse,
                        Some(&cancellation),
                    )
                    .map(PreparedObserverFrame::Failure);
                }

                let query = decoded_query(env, executor, context, &request, cancellation.clone());
                match query {
                    Ok(result_json) => {
                        let finished = elapsed_realtime_ms(env)?;
                        let response =
                            serialize_observer_success_response_v1_from_json_owned_bounded(
                                result_json,
                                ObserverV1SuccessResponseMetadata {
                                    request_id: identity.request_id,
                                    connection_id: identity.connection_id,
                                    attempt_id: identity.attempt_id,
                                    observer_started_elapsed_realtime_ms: started,
                                    observer_finished_elapsed_realtime_ms: finished,
                                },
                                MAX_RESPONSE_BODY_BYTES,
                                &cancellation,
                            );
                        match response {
                            Ok(body) => frame_observer_message_v1_bounded(
                                &body,
                                MAX_RESPONSE_FRAME_BYTES,
                                &cancellation,
                            )
                            .ok()
                            .map(PreparedObserverFrame::Success),
                            Err(_) if cancellation.is_cancelled() => None,
                            Err(_) => failure_frame(
                                (
                                    identity.request_id,
                                    identity.connection_id,
                                    identity.attempt_id,
                                ),
                                ObserverV1FailureCode::ResourceLimitExceeded,
                                ObserverV1FailureStage::Serialize,
                                Some(&cancellation),
                            )
                            .map(PreparedObserverFrame::Failure),
                        }
                    }
                    Err(error) => {
                        let (code, stage) = failure_for_query_error(&error, &cancellation);
                        failure_frame(
                            (
                                identity.request_id,
                                identity.connection_id,
                                identity.attempt_id,
                            ),
                            code,
                            stage,
                            Some(&cancellation),
                        )
                        .map(PreparedObserverFrame::Failure)
                    }
                }
            },
        ) {
            Ok(frame) => frame,
            Err(_) => failure_frame(
                (
                    identity.request_id,
                    identity.connection_id,
                    identity.attempt_id,
                ),
                ObserverV1FailureCode::NotReady,
                ObserverV1FailureStage::Read,
                Some(&cancellation),
            )
            .map(PreparedObserverFrame::Failure),
        };

        let read_result = active_read_finish(env, active_read)?;
        let frame = finalize_prepared_frame(
            prepared_frame,
            read_result,
            (
                identity.request_id,
                identity.connection_id,
                identity.attempt_id,
            ),
            &cancellation,
        );
        Some(frame.is_some_and(|frame| {
            deliver_finalized_frame(
                frame,
                &cancellation,
                (
                    identity.request_id,
                    identity.connection_id,
                    identity.attempt_id,
                ),
                |frame| deliver_frame(env, socket, frame),
            )
        }))
    });
    host_result.unwrap_or(Some(false))
}

/// Executes one validated ObserverV1 frame body on the initialized runtime.
#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverV1Native_nativeHandleRequest(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    token: jlong,
    runtime_instance_id: JString<'_>,
    body: JByteArray<'_>,
    frame_acquisition_elapsed_nanos: jlong,
    socket: JObject<'_>,
    active_read: JObject<'_>,
) -> jboolean {
    let Some(token) = u64::try_from(token).ok().filter(|token| *token != 0) else {
        return 0;
    };
    let Some(frame_acquisition_elapsed_nanos) = u64::try_from(frame_acquisition_elapsed_nanos).ok()
    else {
        return 0;
    };
    let Some(runtime_instance_id) = runtime_instance_id_from_java(&mut env, &runtime_instance_id)
    else {
        return 0;
    };
    let Ok(length) = env.get_array_length(&body) else {
        return 0;
    };
    if length <= 0
        || usize::try_from(length)
            .ok()
            .is_none_or(|length| length > MAX_REQUEST_BODY_BYTES)
    {
        return 0;
    }
    let Ok(request_body) = env.convert_byte_array(&body) else {
        return 0;
    };
    let response = catch_unwind(AssertUnwindSafe(|| {
        execute_request(
            &mut env,
            &socket,
            &active_read,
            token,
            runtime_instance_id,
            frame_acquisition_elapsed_nanos,
            &request_body,
        )
    }))
    .ok()
    .flatten()
    .unwrap_or(false);
    if response { 1 } else { 0 }
}

/// Returns the effective request budget for a validated frame body.
#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverV1Native_nativeEffectiveRequestBudgetMs(
    env: JNIEnv<'_>,
    _class: JClass<'_>,
    body: JByteArray<'_>,
) -> jlong {
    let Ok(length) = env.get_array_length(&body) else {
        return -1;
    };
    if length <= 0
        || usize::try_from(length)
            .ok()
            .is_none_or(|length| length > MAX_REQUEST_BODY_BYTES)
    {
        return -1;
    }
    let Ok(body) = env.convert_byte_array(&body) else {
        return -1;
    };
    effective_request_budget_ms(&body)
        .and_then(|budget| jlong::try_from(budget).ok())
        .unwrap_or(-1)
}

/// Cancels the active request only when all three identities match.
#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverV1Native_nativeCancelRequest(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    token: jlong,
    runtime_instance_id: JString<'_>,
    body: JByteArray<'_>,
) -> jboolean {
    let Some(token) = u64::try_from(token).ok().filter(|token| *token != 0) else {
        return 0;
    };
    let Some(runtime_instance_id) = runtime_instance_id_from_java(&mut env, &runtime_instance_id)
    else {
        return 0;
    };
    let Ok(length) = env.get_array_length(&body) else {
        return 0;
    };
    if length <= 0
        || usize::try_from(length)
            .ok()
            .is_none_or(|length| length > MAX_REQUEST_BODY_BYTES)
    {
        return 0;
    }
    let Ok(body) = env.convert_byte_array(&body) else {
        return 0;
    };
    let Ok(cancel) = decode_observer_cancellation_v1(&body) else {
        return 0;
    };
    let identities = cancel.identities();
    let handle = active_request_slot().lock().ok().and_then(|active| {
        active.as_ref().and_then(|active| {
            active_request_matches(
                active,
                token,
                runtime_instance_id,
                (identities.0, identities.1, identities.2),
            )
            .then(|| active.cancellation.clone())
        })
    });
    let Some(handle) = handle else {
        return 0;
    };
    if handle.cancel_transport_request().is_ok() {
        1
    } else {
        0
    }
}

/// Cancels active work when its owning socket is disconnected or rejected.
#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverV1Native_nativeCancelConnection(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    token: jlong,
    runtime_instance_id: JString<'_>,
) {
    let Ok(token) = u64::try_from(token) else {
        return;
    };
    let Some(runtime_instance_id) = runtime_instance_id_from_java(&mut env, &runtime_instance_id)
    else {
        return;
    };
    cancel_owned_request(token, runtime_instance_id);
}

fn cancel_owned_request(token: u64, runtime_instance_id: RuntimeInstanceId) {
    if let Some(handle) = active_request_slot().lock().ok().and_then(|active| {
        active
            .as_ref()
            .and_then(|active| owned_request_cancellation(active, token, runtime_instance_id))
    }) {
        let _ = handle.cancel_transport_request();
    }
}

/// Expires the active request owned by one transport connection.
#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverV1Native_nativeExpireRequest(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    token: jlong,
    runtime_instance_id: JString<'_>,
) {
    let Ok(token) = u64::try_from(token) else {
        return;
    };
    let Some(runtime_instance_id) = runtime_instance_id_from_java(&mut env, &runtime_instance_id)
    else {
        return;
    };
    if let Some(handle) = active_request_slot().lock().ok().and_then(|active| {
        active
            .as_ref()
            .filter(|active| {
                active.token == token && active.runtime_instance_id == runtime_instance_id
            })
            .map(|active| active.cancellation.clone())
    }) {
        handle.expire_request();
    }
}

/// Cancels active work when the application retires its endpoint.
#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverV1Native_nativeCancelActive(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    runtime_instance_id: JString<'_>,
) {
    let Some(runtime_instance_id) = runtime_instance_id_from_java(&mut env, &runtime_instance_id)
    else {
        return;
    };
    if let Some(handle) = active_request_slot().lock().ok().and_then(|active| {
        active
            .as_ref()
            .filter(|active| active.runtime_instance_id == runtime_instance_id)
            .map(|active| active.cancellation.clone())
    }) {
        let _ = handle.cancel_transport_request();
    }
}

/// Releases request ownership after the transport write has completed.
#[allow(non_snake_case, unsafe_code)]
#[flutter_rust_bridge::frb(ignore)]
#[unsafe(no_mangle)]
pub extern "system" fn Java_com_argusromtoolkit_argus_ObserverV1Native_nativeFinishRequest(
    mut env: JNIEnv<'_>,
    _class: JClass<'_>,
    token: jlong,
    runtime_instance_id: JString<'_>,
) {
    let Ok(token) = u64::try_from(token) else {
        return;
    };
    let Some(runtime_instance_id) = runtime_instance_id_from_java(&mut env, &runtime_instance_id)
    else {
        return;
    };
    if let Ok(mut active) = active_request_slot().lock() {
        if active.as_ref().is_some_and(|active| {
            active.token == token && active.runtime_instance_id == runtime_instance_id
        }) {
            *active = None;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::{
        ACTIVE_READ_CANCELLED, ACTIVE_READ_COMPLETE, ActiveRequest, ObserverV1FailureCode,
        ObserverV1FailureStage, PreparedObserverFrame, active_request_matches,
        bounded_request_budget, deliver_finalized_frame, effective_request_budget_ms,
        failure_frame, finalize_prepared_frame, owned_request_cancellation, request_deadline_from,
    };
    use argus_runtime::observer_v1::ObserverV1DecodedOperation;
    use argus_runtime::{RuntimeInstanceId, observer_v1::ObserverCancellationHandle};
    use std::time::{Duration, Instant};

    const OWNER_RUNTIME: &str = "00000000000000000000000000000001";
    const OTHER_RUNTIME: &str = "00000000000000000000000000000002";
    const REQUEST_ID: &str = "00000000000000000000000000000011";
    const CONNECTION_ID: &str = "00000000000000000000000000000012";
    const ATTEMPT_ID: &str = "00000000000000000000000000000013";

    #[test]
    fn different_connection_cannot_cancel_matching_protocol_ids() {
        let active = ActiveRequest {
            token: 41,
            runtime_instance_id: RuntimeInstanceId::from_hex(OWNER_RUNTIME).unwrap(),
            request_id: REQUEST_ID.to_owned(),
            connection_id: CONNECTION_ID.to_owned(),
            attempt_id: ATTEMPT_ID.to_owned(),
            cancellation: ObserverCancellationHandle::new(),
        };

        assert!(active_request_matches(
            &active,
            41,
            RuntimeInstanceId::from_hex(OWNER_RUNTIME).unwrap(),
            (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID),
        ));
        assert!(!active_request_matches(
            &active,
            42,
            RuntimeInstanceId::from_hex(OWNER_RUNTIME).unwrap(),
            (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID),
        ));
        assert!(!active_request_matches(
            &active,
            41,
            RuntimeInstanceId::from_hex(OTHER_RUNTIME).unwrap(),
            (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID),
        ));
        assert!(!active_request_matches(
            &active,
            41,
            RuntimeInstanceId::from_hex(OWNER_RUNTIME).unwrap(),
            (ATTEMPT_ID, CONNECTION_ID, ATTEMPT_ID),
        ));
        assert!(!active_request_matches(
            &active,
            41,
            RuntimeInstanceId::from_hex(OWNER_RUNTIME).unwrap(),
            (REQUEST_ID, ATTEMPT_ID, ATTEMPT_ID),
        ));
        assert!(!active_request_matches(
            &active,
            41,
            RuntimeInstanceId::from_hex(OWNER_RUNTIME).unwrap(),
            (REQUEST_ID, CONNECTION_ID, REQUEST_ID),
        ));
        let owner_cancellation = active.cancellation.clone();
        owned_request_cancellation(
            &active,
            41,
            RuntimeInstanceId::from_hex(OWNER_RUNTIME).unwrap(),
        )
        .expect("matching transport owner")
        .cancel()
        .expect("cancel owner request");
        assert!(owner_cancellation.is_cancelled());
        assert!(
            owned_request_cancellation(
                &active,
                42,
                RuntimeInstanceId::from_hex(OWNER_RUNTIME).unwrap(),
            )
            .is_none()
        );
        assert!(
            owned_request_cancellation(
                &active,
                41,
                RuntimeInstanceId::from_hex(OTHER_RUNTIME).unwrap(),
            )
            .is_none()
        );
    }

    #[test]
    fn cancellation_during_response_preparation_cannot_publish_success() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.cancel().expect("mark request cancelled");
        let prepared_success = vec![1, 2, 3];

        let terminal_frame = finalize_prepared_frame(
            Some(PreparedObserverFrame::Success(prepared_success.clone())),
            ACTIVE_READ_CANCELLED,
            (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID),
            &cancellation,
        )
        .expect("typed cancellation frame");

        assert_ne!(
            terminal_frame,
            PreparedObserverFrame::Success(prepared_success.clone())
        );
        let expected_cancel_frame = match &terminal_frame {
            PreparedObserverFrame::CancellationFailure(frame) => frame.clone(),
            _ => panic!("cancellation keeps a cancellation failure frame"),
        };
        let mut delivered_failure = None;
        assert!(deliver_finalized_frame(
            terminal_frame,
            &cancellation,
            (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID),
            |frame| {
                delivered_failure = Some(frame);
                true
            }
        ));
        assert_eq!(delivered_failure, Some(expected_cancel_frame));
        let completion = ObserverCancellationHandle::new();
        assert_eq!(
            finalize_prepared_frame(
                Some(PreparedObserverFrame::Success(prepared_success.clone())),
                ACTIVE_READ_COMPLETE,
                (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID),
                &completion,
            ),
            Some(PreparedObserverFrame::Success(prepared_success)),
        );
        for rejected in [2, 3, 5] {
            assert!(
                finalize_prepared_frame(
                    Some(PreparedObserverFrame::Success(vec![9])),
                    rejected,
                    (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID),
                    &cancellation,
                )
                .is_none()
            );
        }
    }

    #[test]
    fn cancellation_after_frame_selection_prevents_success_write() {
        let cancellation = ObserverCancellationHandle::new();
        let identities = (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID);
        let prepared_success = vec![4, 5, 6];
        let finalized = finalize_prepared_frame(
            Some(PreparedObserverFrame::Success(prepared_success)),
            ACTIVE_READ_COMPLETE,
            identities,
            &cancellation,
        )
        .expect("complete read retains the prepared success");

        assert!(
            cancellation
                .cancel_transport_request()
                .expect("cancel before delivery commit")
        );
        let expected_cancellation = failure_frame(
            identities,
            ObserverV1FailureCode::Cancelled,
            ObserverV1FailureStage::Transport,
            Some(&cancellation),
        )
        .expect("serialize cancellation failure");
        let mut delivered_frame = None;
        let delivered = deliver_finalized_frame(finalized, &cancellation, identities, |frame| {
            delivered_frame = Some(frame);
            true
        });

        assert!(delivered);
        assert_eq!(delivered_frame, Some(expected_cancellation));
    }

    #[test]
    fn cancellation_after_typed_failure_selection_delivers_cancellation_frame() {
        let cancellation = ObserverCancellationHandle::new();
        let identities = (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID);
        let typed_failure = failure_frame(
            identities,
            ObserverV1FailureCode::ResourceLimitExceeded,
            ObserverV1FailureStage::Serialize,
            None,
        )
        .expect("serialize typed failure");
        let finalized = finalize_prepared_frame(
            Some(PreparedObserverFrame::Failure(typed_failure)),
            ACTIVE_READ_COMPLETE,
            identities,
            &cancellation,
        )
        .expect("complete read retains typed failure");

        assert!(
            cancellation
                .cancel_transport_request()
                .expect("cancel before commit")
        );
        let expected_cancellation = failure_frame(
            identities,
            ObserverV1FailureCode::Cancelled,
            ObserverV1FailureStage::Transport,
            Some(&cancellation),
        )
        .expect("serialize cancellation failure");
        let mut delivered_frame = None;
        let delivered = deliver_finalized_frame(finalized, &cancellation, identities, |frame| {
            delivered_frame = Some(frame);
            true
        });

        assert!(delivered);
        assert_eq!(delivered_frame, Some(expected_cancellation));
    }

    #[test]
    fn queued_not_ready_failure_is_delivered_before_executor_dispatch() {
        let cancellation = ObserverCancellationHandle::new();
        let identities = (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID);
        let not_ready = failure_frame(
            identities,
            ObserverV1FailureCode::NotReady,
            ObserverV1FailureStage::Read,
            None,
        )
        .expect("serialize not-ready failure");
        let finalized = finalize_prepared_frame(
            Some(PreparedObserverFrame::Failure(not_ready.clone())),
            ACTIVE_READ_COMPLETE,
            identities,
            &cancellation,
        )
        .expect("complete control read retains not-ready failure");

        let mut delivered_frame = None;
        assert!(deliver_finalized_frame(
            finalized,
            &cancellation,
            identities,
            |frame| {
                delivered_frame = Some(frame);
                true
            },
        ));

        assert_eq!(delivered_frame, Some(not_ready));
        assert!(
            !cancellation
                .cancel_transport_request()
                .expect("response commit wins over later cancellation")
        );
    }

    #[test]
    fn success_response_cannot_commit_while_executor_work_is_queued() {
        let cancellation = ObserverCancellationHandle::new();
        let identities = (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID);
        let finalized = finalize_prepared_frame(
            Some(PreparedObserverFrame::Success(vec![1, 2, 3])),
            ACTIVE_READ_COMPLETE,
            identities,
            &cancellation,
        )
        .expect("complete control read retains success frame");
        let mut write_attempted = false;

        assert!(!deliver_finalized_frame(
            finalized,
            &cancellation,
            identities,
            |_| {
                write_attempted = true;
                true
            },
        ));
        assert!(!write_attempted);
    }

    #[test]
    fn deadline_after_typed_failure_selection_delivers_timeout_frame() {
        let cancellation = ObserverCancellationHandle::new();
        let identities = (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID);
        let typed_failure = failure_frame(
            identities,
            ObserverV1FailureCode::ResourceLimitExceeded,
            ObserverV1FailureStage::Serialize,
            None,
        )
        .expect("serialize typed failure");
        let finalized = finalize_prepared_frame(
            Some(PreparedObserverFrame::Failure(typed_failure)),
            ACTIVE_READ_COMPLETE,
            identities,
            &cancellation,
        )
        .expect("complete read retains typed failure");

        cancellation.expire_request();
        let expected_timeout = failure_frame(
            identities,
            ObserverV1FailureCode::TimedOut,
            ObserverV1FailureStage::Transport,
            Some(&cancellation),
        )
        .expect("serialize timeout failure");
        let mut delivered_frame = None;
        let delivered = deliver_finalized_frame(finalized, &cancellation, identities, |frame| {
            delivered_frame = Some(frame);
            true
        });

        assert!(delivered);
        assert_eq!(delivered_frame, Some(expected_timeout));
    }

    #[test]
    fn request_deadline_after_reader_completion_cannot_publish_success() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.expire_request();

        let terminal_frame = finalize_prepared_frame(
            Some(PreparedObserverFrame::Success(vec![1, 2, 3])),
            ACTIVE_READ_COMPLETE,
            (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID),
            &cancellation,
        )
        .expect("typed timeout frame");

        assert!(matches!(
            terminal_frame,
            PreparedObserverFrame::CancellationFailure(_)
        ));
    }

    #[test]
    fn deadline_during_cancelled_control_validation_reports_timeout() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.cancel().expect("accept cancellation control");
        assert!(cancellation.is_cancelled());
        cancellation.expire_request();
        assert!(cancellation.deadline_exceeded());
        let identities = (REQUEST_ID, CONNECTION_ID, ATTEMPT_ID);

        let terminal_frame =
            finalize_prepared_frame(None, ACTIVE_READ_CANCELLED, identities, &cancellation)
                .expect("timeout failure frame");
        let expected_timeout = failure_frame(
            identities,
            ObserverV1FailureCode::TimedOut,
            ObserverV1FailureStage::Read,
            Some(&cancellation),
        )
        .expect("expected timeout frame");

        assert_eq!(
            terminal_frame,
            PreparedObserverFrame::CancellationFailure(expected_timeout)
        );
    }

    #[test]
    fn deadline_uses_the_accept_origin_and_smallest_budget() {
        let operation = ObserverV1DecodedOperation::RetainedLibraryRefreshHistory;
        let budget = bounded_request_budget(30_000, &operation);
        let start = Instant::now();
        let deadline = request_deadline_from(start, 150_000_000, budget);
        let remaining = deadline.saturating_duration_since(start);

        assert!(remaining <= Duration::from_millis(1_850));
        assert!(remaining > Duration::from_millis(1_700));
        assert_eq!(budget, Duration::from_secs(2));
    }

    #[test]
    fn deadline_fails_closed_when_frame_age_cannot_be_represented() {
        let now = Instant::now();
        let deadline = request_deadline_from(now, u64::MAX, Duration::from_secs(90));

        assert_eq!(deadline, now);
    }

    #[test]
    fn transport_budget_uses_the_validated_operation_cap() {
        let history = br#"{"protocol_id":"argus.product-observer","protocol_version":1,"request_id":"00000000000000000000000000000001","connection_id":"00000000000000000000000000000002","attempt_id":"00000000000000000000000000000003","remaining_budget_ms":30000,"operation":{"kind":"RetainedLibraryRefreshHistory"}}"#;
        let readiness = br#"{"protocol_id":"argus.product-observer","protocol_version":1,"request_id":"00000000000000000000000000000001","connection_id":"00000000000000000000000000000002","attempt_id":"00000000000000000000000000000003","remaining_budget_ms":30000,"operation":{"kind":"Readiness"}}"#;
        let malformed = br#"{"protocol_id":"argus.product-observer","protocol_version":1}"#;

        assert_eq!(effective_request_budget_ms(history), Some(2_000));
        assert_eq!(effective_request_budget_ms(readiness), Some(5_000));
        assert_eq!(effective_request_budget_ms(malformed), None);
    }
}
