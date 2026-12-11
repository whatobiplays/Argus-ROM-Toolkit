//! Closed ObserverV1 request and response wire shapes.
//!
//! The production endpoint and host tests use the same bounded decoder,
//! serializers, and frame helpers. Socket and runtime ownership stay outside
//! this protocol module.

use std::collections::HashSet;
use std::io::{self, Write};
#[cfg(feature = "observer-measurement")]
use std::time::Instant;

use argus_application::{
    ApplicationError, ApplicationSeverity, ArchitectureClass, DiagnosticStage, ErrorCategory,
    FailureRole, JobDetail, JobRunProjection, JobRunState, LibraryRefreshJobDetail,
    LibraryRefreshRootOutcomeCoverage, LibraryScanJobDetail, MigrationOutcome, OperationDetail,
    PathClass, PersistedSettingsReason, PlatformClass, Recoverability, RefreshIssueFact,
    RefreshProgressFacts, RetryPolicy, SafeContextField, SafeContextValue, ScanRunProjection,
    ScanRunStatus, SettingsDomain, TechnicalClass,
};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use serde_json::{Value, json};

use super::ObserverCancellationHandle;
#[cfg(feature = "observer-measurement")]
use super::ObserverMeasurementPhase;

const MAX_OBSERVER_V1_REQUEST_BODY_BYTES: usize = 16_384;
const MAX_OBSERVER_V1_REQUEST_PRIOR_IDS: usize = 256;
const MAX_OBSERVER_V1_RETAINED_JOBS: usize = 512;
const MAX_OBSERVER_V1_RESPONSE_BODY_BYTES: usize = 33_554_432;
const MAX_OBSERVER_V1_RESPONSE_FRAME_BYTES: usize = MAX_OBSERVER_V1_RESPONSE_BODY_BYTES + 4;

/// Peak capacities for the non-overlapping response phases.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) struct ResponseAllocationPeaks {
    pub(super) body_writer_capacity_bytes: usize,
    pub(super) serialization_peak_bytes: usize,
    pub(super) framing_peak_bytes: usize,
    pub(super) jni_delivery_peak_bytes: usize,
}

impl ResponseAllocationPeaks {
    pub(super) const fn peak_live_bytes(self) -> usize {
        let serialization_or_framing = if self.serialization_peak_bytes > self.framing_peak_bytes {
            self.serialization_peak_bytes
        } else {
            self.framing_peak_bytes
        };
        if serialization_or_framing > self.jni_delivery_peak_bytes {
            serialization_or_framing
        } else {
            self.jni_delivery_peak_bytes
        }
    }
}

/// Estimates response-buffer peaks before materializing the membership DTO.
///
/// The result and envelope JSON writers can each retain geometric capacity,
/// while an owned result copy is still live. Framing happens after those DTOs
/// are serialized. The measurement bridge then releases the frame before JNI
/// conversion; its Rust string buffer, modified-UTF-8 temporary, and Java
/// UTF-16 storage are charged as a separate peak. `dynamic_unicode_bytes` is a
/// checked upper bound for response bytes that may contain persisted text.
pub(super) fn accounted_response_allocation_peaks(
    response_bytes: usize,
    dynamic_unicode_bytes: usize,
) -> Option<ResponseAllocationPeaks> {
    const JNI_OBJECT_RESERVE_BYTES: usize = 256;

    if response_bytes > MAX_OBSERVER_V1_RESPONSE_BODY_BYTES
        || dynamic_unicode_bytes > response_bytes
    {
        return None;
    }

    let body_writer_capacity_bytes = response_bytes
        .checked_mul(2)?
        .clamp(64, MAX_OBSERVER_V1_RESPONSE_BODY_BYTES);
    let serialization_peak_bytes = body_writer_capacity_bytes
        .checked_mul(2)?
        .checked_add(response_bytes)?;
    let response_frame_bytes = response_bytes.checked_add(4)?;
    let framing_peak_bytes = body_writer_capacity_bytes.checked_add(response_frame_bytes)?;

    // CESU-8 expands each supplementary UTF-8 scalar by at most two bytes for
    // every four input bytes. The JNI crate's CString buffer can grow to twice
    // that encoded length when it appends its terminating NUL.
    let cesu8_expansion_bytes = dynamic_unicode_bytes.checked_add(1)?.checked_div(2)?;
    let modified_utf8_bytes = response_bytes.checked_add(cesu8_expansion_bytes)?;
    let jni_temporary_capacity_bytes = modified_utf8_bytes.checked_mul(2)?.checked_add(1)?;
    let java_utf16_storage_bytes = response_bytes.checked_mul(2)?;
    let jni_delivery_peak_bytes = body_writer_capacity_bytes
        .checked_add(jni_temporary_capacity_bytes)?
        .checked_add(java_utf16_storage_bytes)?
        .checked_add(JNI_OBJECT_RESERVE_BYTES)?;

    Some(ResponseAllocationPeaks {
        body_writer_capacity_bytes,
        serialization_peak_bytes,
        framing_peak_bytes,
        jni_delivery_peak_bytes,
    })
}

/// Returns a conservative standalone response peak when field-level text
/// accounting is unavailable. Every response byte is treated as potentially
/// expandable Unicode during JNI conversion.
pub(super) fn accounted_response_allocation_bytes(response_bytes: usize) -> Option<usize> {
    accounted_response_allocation_peaks(response_bytes, response_bytes)
        .map(ResponseAllocationPeaks::peak_live_bytes)
}

/// Encoding failures for one retained-history result.
#[derive(Debug)]
pub enum ObserverV1SerializationError {
    /// The observer interval ended before it started.
    InvalidSnapshotInterval,
    /// A job or scope does not prove complete retained history.
    IncompleteHistory,
    /// A retained job identity appears more than once.
    DuplicateJobRunId,
    /// A detail is outside the closed ObserverV1 job-detail contract.
    InvalidJobDetail,
    /// A framed response body exceeds the protocol's unsigned 32-bit length.
    FrameTooLarge,
    /// The complete result would exceed the caller's byte limit.
    ResourceLimitExceeded,
    /// A request envelope has invalid protocol identities or a zero budget.
    InvalidRequestMetadata,
    /// A failure envelope does not match the typed failure contract.
    InvalidFailureEnvelope,
    /// Cancellation was requested while the result was being encoded.
    Cancelled,
    /// JSON encoding failed.
    Json(serde_json::Error),
}

/// Serializes one result while keeping its complete JSON body within `max_bytes`.
///
/// The function returns either the full encoded value or a resource-limit
/// error. It never returns the prefix written before an oversized value was
/// rejected.
pub fn serialize_observer_result_v1<T: Serialize>(
    result: &T,
    max_bytes: usize,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    serialize_observer_result_v1_inner(
        result,
        max_bytes.min(MAX_OBSERVER_V1_RESPONSE_BODY_BYTES),
        None,
    )
}

pub(super) fn serialize_observer_result_v1_cancellable<T: Serialize>(
    result: &T,
    max_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    serialize_observer_result_v1_inner(
        result,
        max_bytes.min(MAX_OBSERVER_V1_RESPONSE_BODY_BYTES),
        Some(cancellation),
    )
}

fn serialize_observer_result_v1_inner<T: Serialize>(
    result: &T,
    max_bytes: usize,
    cancellation: Option<&ObserverCancellationHandle>,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    #[cfg(feature = "observer-measurement")]
    let serialization_started_at = cancellation.map(|_| Instant::now());
    #[cfg(feature = "observer-measurement")]
    if let Some(cancellation) = cancellation {
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Serialization);
    }
    let mut writer = BoundedJsonWriter::new(max_bytes, cancellation.cloned());
    let encoded = match serde_json::to_writer(&mut writer, result) {
        Ok(()) => Ok(writer.into_bytes()),
        Err(error) if error.is_io() && error.io_error_kind() == Some(io::ErrorKind::BrokenPipe) => {
            Err(ObserverV1SerializationError::Cancelled)
        }
        Err(error) if error.is_io() && error.io_error_kind() == Some(io::ErrorKind::Other) => {
            Err(ObserverV1SerializationError::ResourceLimitExceeded)
        }
        Err(error) => Err(ObserverV1SerializationError::Json(error)),
    };
    #[cfg(feature = "observer-measurement")]
    if let (Some(cancellation), Some(started_at)) = (cancellation, serialization_started_at) {
        let duration_ns = u64::try_from(started_at.elapsed().as_nanos()).unwrap_or(u64::MAX);
        cancellation.record_result_json_serialization(duration_ns);
    }
    encoded
}

struct BoundedJsonWriter {
    bytes: Vec<u8>,
    max_bytes: usize,
    cancellation: Option<ObserverCancellationHandle>,
}

impl BoundedJsonWriter {
    fn new(max_bytes: usize, cancellation: Option<ObserverCancellationHandle>) -> Self {
        Self {
            bytes: Vec::new(),
            max_bytes,
            cancellation,
        }
    }

    fn into_bytes(self) -> Vec<u8> {
        self.bytes
    }

    fn try_reserve_capacity(&mut self, capacity: usize) -> io::Result<()> {
        let additional = capacity
            .checked_sub(self.bytes.len())
            .ok_or_else(|| io::Error::other("observer JSON capacity is below its length"))?;
        self.bytes
            .try_reserve_exact(additional)
            .map_err(|_| io::Error::other("observer JSON allocation limit exceeded"))
    }
}

fn checked_json_length(current: usize, additional: usize) -> io::Result<usize> {
    current
        .checked_add(additional)
        .ok_or_else(|| io::Error::other("observer JSON byte limit exceeded"))
}

impl Write for BoundedJsonWriter {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        #[cfg(feature = "observer-measurement")]
        if self.cancellation.as_ref().is_some_and(|cancellation| {
            cancellation.wait_for_measurement_phase_gate(ObserverMeasurementPhase::Serialization)
        }) {
            return Err(io::Error::new(
                io::ErrorKind::BrokenPipe,
                "observer JSON serialization cancelled",
            ));
        }
        if self
            .cancellation
            .as_ref()
            .is_some_and(ObserverCancellationHandle::is_cancelled)
        {
            return Err(io::Error::new(
                io::ErrorKind::BrokenPipe,
                "observer JSON serialization cancelled",
            ));
        }
        let new_length = checked_json_length(self.bytes.len(), bytes.len())?;
        if new_length > self.max_bytes {
            return Err(io::Error::other("observer JSON byte limit exceeded"));
        }
        if new_length > self.bytes.capacity() {
            // Grow geometrically so small serializer writes do not repeatedly copy the body.
            let next_capacity = self
                .bytes
                .capacity()
                .saturating_mul(2)
                .max(new_length)
                .max(64)
                .min(self.max_bytes);
            self.try_reserve_capacity(next_capacity)?;
        }
        self.bytes.extend_from_slice(bytes);
        Ok(bytes.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// Encodes one complete retained-history result using the ObserverV1 field order.
///
/// The caller supplies elapsed-realtime timestamps from one monotonic clock.
/// Details with incomplete root coverage are rejected before any JSON is returned.
#[cfg(feature = "test-support")]
pub fn serialize_retained_library_refresh_history_v1(
    details: &[JobDetail],
    snapshot_started_elapsed_realtime_ms: u64,
    snapshot_finished_elapsed_realtime_ms: u64,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    let result = retained_library_refresh_history_dto(
        details,
        snapshot_started_elapsed_realtime_ms,
        snapshot_finished_elapsed_realtime_ms,
        None,
    )?;
    serde_json::to_vec(&result).map_err(ObserverV1SerializationError::Json)
}

/// Encodes a complete JobDetail result within the caller's byte limit.
pub fn serialize_job_detail_v1_bounded(
    detail: &JobDetail,
    max_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    let result = job_detail_dto(detail)?;
    serialize_observer_result_v1_cancellable(&result, max_bytes, cancellation)
}

/// Encodes complete retained history, rejecting the whole result when either
/// the job count or encoded JSON body exceeds its supplied limit.
pub fn serialize_retained_library_refresh_history_v1_bounded(
    details: &[JobDetail],
    snapshot_started_elapsed_realtime_ms: u64,
    snapshot_finished_elapsed_realtime_ms: u64,
    max_job_count: usize,
    max_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    if details.len() > max_job_count || details.len() > MAX_OBSERVER_V1_RETAINED_JOBS {
        return Err(ObserverV1SerializationError::ResourceLimitExceeded);
    }
    let result = retained_library_refresh_history_dto(
        details,
        snapshot_started_elapsed_realtime_ms,
        snapshot_finished_elapsed_realtime_ms,
        Some(cancellation),
    )?;
    serialize_observer_result_v1_cancellable(&result, max_bytes, cancellation)
}

/// Encodes the Ready state used by ObserverV1 readiness checks.
pub fn serialize_readiness_result_v1_bounded(
    max_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    serialize_observer_result_v1_cancellable(
        &ReadinessResultDto { state: "Ready" },
        max_bytes,
        cancellation,
    )
}

/// Encodes a bounded success response with the ObserverV1 response envelope.
/// Identity and timing fields copied into a successful ObserverV1 response.
#[derive(Debug, Clone, Copy)]
pub struct ObserverV1SuccessResponseMetadata<'a> {
    pub request_id: &'a str,
    pub connection_id: &'a str,
    pub attempt_id: &'a str,
    pub observer_started_elapsed_realtime_ms: u64,
    pub observer_finished_elapsed_realtime_ms: u64,
}

pub fn serialize_observer_success_response_v1_bounded<T: Serialize>(
    result: &T,
    metadata: ObserverV1SuccessResponseMetadata<'_>,
    max_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    if metadata.observer_finished_elapsed_realtime_ms
        < metadata.observer_started_elapsed_realtime_ms
    {
        return Err(ObserverV1SerializationError::InvalidSnapshotInterval);
    }
    let response = ObserverSuccessResponseDto {
        protocol_id: "argus.product-observer",
        protocol_version: 1,
        request_id: metadata.request_id,
        connection_id: metadata.connection_id,
        attempt_id: metadata.attempt_id,
        outcome: ObserverSuccessOutcomeDto {
            kind: "CompleteSuccess",
            result,
        },
        observer_started_elapsed_realtime_ms: metadata.observer_started_elapsed_realtime_ms,
        observer_finished_elapsed_realtime_ms: metadata.observer_finished_elapsed_realtime_ms,
    };
    serialize_observer_result_v1_cancellable(&response, max_bytes, cancellation)
}

/// Identity and budget fields for one complete ObserverV1 request.
#[derive(Debug, Clone, Copy)]
pub struct ObserverV1RequestMetadata<'a> {
    pub request_id: &'a str,
    pub connection_id: &'a str,
    pub attempt_id: &'a str,
    pub remaining_budget_ms: u32,
}

/// The closed request operation set measured by the inactive ObserverV1 contract.
pub enum ObserverV1RequestOperation<'a> {
    Readiness,
    GetJob { job_run_id: &'a str },
    RetainedLibraryRefreshHistory,
    AllActiveLibraryMembership { prior_game_ids: &'a [String] },
}

/// A request operation accepted by the production ObserverV1 decoder.
#[derive(Clone, Debug, Eq, PartialEq)]
pub enum ObserverV1DecodedOperation {
    /// Reports whether the initialized application runtime is ready.
    Readiness,
    /// Returns one complete retained JobRun detail.
    GetJob { job_run_id: String },
    /// Returns complete retained LibraryRefresh history.
    RetainedLibraryRefreshHistory,
    /// Returns full active membership and bounded prior-ID results.
    AllActiveLibraryMembership { prior_game_ids: Vec<String> },
}

/// One validated request decoded from the bounded ObserverV1 JSON body.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ObserverV1DecodedRequest {
    request_id: String,
    connection_id: String,
    attempt_id: String,
    remaining_budget_ms: u32,
    operation: ObserverV1DecodedOperation,
}

impl ObserverV1DecodedRequest {
    /// Returns the validated request identities and caller budget.
    pub fn metadata(&self) -> ObserverV1RequestMetadata<'_> {
        ObserverV1RequestMetadata {
            request_id: &self.request_id,
            connection_id: &self.connection_id,
            attempt_id: &self.attempt_id,
            remaining_budget_ms: self.remaining_budget_ms,
        }
    }

    /// Returns the operation using the borrowed serializer-facing shape.
    pub fn operation(&self) -> ObserverV1RequestOperation<'_> {
        match &self.operation {
            ObserverV1DecodedOperation::Readiness => ObserverV1RequestOperation::Readiness,
            ObserverV1DecodedOperation::GetJob { job_run_id } => {
                ObserverV1RequestOperation::GetJob { job_run_id }
            }
            ObserverV1DecodedOperation::RetainedLibraryRefreshHistory => {
                ObserverV1RequestOperation::RetainedLibraryRefreshHistory
            }
            ObserverV1DecodedOperation::AllActiveLibraryMembership { prior_game_ids } => {
                ObserverV1RequestOperation::AllActiveLibraryMembership { prior_game_ids }
            }
        }
    }

    /// Returns the operation selected by the validated wire request.
    pub fn decoded_operation(&self) -> &ObserverV1DecodedOperation {
        &self.operation
    }
}

/// A validated cancellation-control message correlated to one request.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ObserverV1DecodedCancellation {
    request_id: String,
    connection_id: String,
    attempt_id: String,
}

impl ObserverV1DecodedCancellation {
    /// Returns the identity tuple used to match the active request.
    pub fn identities(&self) -> (&str, &str, &str) {
        (&self.request_id, &self.connection_id, &self.attempt_id)
    }
}

/// Closed failures produced while decoding a request or cancellation frame.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ObserverV1RequestDecodeError {
    /// The frame body exceeds the protocol request cap.
    ResourceLimitExceeded,
    /// The protocol identifier or wire version is not supported.
    UnsupportedVersion,
    /// The operation tag is outside the closed ObserverV1 operation set.
    UnsupportedOperation,
    /// JSON fields, identifiers, budgets, or operation values are invalid.
    MalformedRequest,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ObserverRequestInput {
    protocol_id: String,
    protocol_version: u8,
    request_id: String,
    connection_id: String,
    attempt_id: String,
    remaining_budget_ms: u32,
    operation: ObserverOperationInput,
}

#[derive(Deserialize)]
#[serde(tag = "kind", rename_all = "PascalCase", deny_unknown_fields)]
enum ObserverOperationInput {
    Readiness {},
    GetJob {
        job_run_id: String,
    },
    RetainedLibraryRefreshHistory {},
    AllActiveLibraryMembership {
        prior_game_ids: Vec<String>,
    },
    #[serde(other)]
    Unsupported,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ObserverCancellationInput {
    protocol_id: String,
    protocol_version: u8,
    request_id: String,
    connection_id: String,
    attempt_id: String,
    control: String,
}

/// Decodes the closed ObserverV1 request schema within the request-body cap.
pub fn decode_observer_request_v1(
    body: &[u8],
) -> Result<ObserverV1DecodedRequest, ObserverV1RequestDecodeError> {
    if body.len() > MAX_OBSERVER_V1_REQUEST_BODY_BYTES {
        return Err(ObserverV1RequestDecodeError::ResourceLimitExceeded);
    }
    let input: ObserverRequestInput =
        serde_json::from_slice(body).map_err(|_| ObserverV1RequestDecodeError::MalformedRequest)?;
    if input.protocol_id != "argus.product-observer" || input.protocol_version != 1 {
        return Err(ObserverV1RequestDecodeError::UnsupportedVersion);
    }
    if !valid_observer_ids(&input.request_id, &input.connection_id, &input.attempt_id)
        || input.remaining_budget_ms == 0
    {
        return Err(ObserverV1RequestDecodeError::MalformedRequest);
    }
    let operation = match input.operation {
        ObserverOperationInput::Readiness {} => ObserverV1DecodedOperation::Readiness,
        ObserverOperationInput::GetJob { job_run_id } => {
            if !valid_canonical_id_wire_value(&job_run_id) {
                return Err(ObserverV1RequestDecodeError::MalformedRequest);
            }
            ObserverV1DecodedOperation::GetJob { job_run_id }
        }
        ObserverOperationInput::RetainedLibraryRefreshHistory {} => {
            ObserverV1DecodedOperation::RetainedLibraryRefreshHistory
        }
        ObserverOperationInput::AllActiveLibraryMembership { prior_game_ids } => {
            if prior_game_ids.len() > MAX_OBSERVER_V1_REQUEST_PRIOR_IDS {
                return Err(ObserverV1RequestDecodeError::ResourceLimitExceeded);
            }
            let mut unique = HashSet::new();
            unique
                .try_reserve(prior_game_ids.len())
                .map_err(|_| ObserverV1RequestDecodeError::ResourceLimitExceeded)?;
            for game_id in &prior_game_ids {
                if !valid_canonical_id_wire_value(game_id) || !unique.insert(game_id) {
                    return Err(ObserverV1RequestDecodeError::MalformedRequest);
                }
            }
            ObserverV1DecodedOperation::AllActiveLibraryMembership { prior_game_ids }
        }
        ObserverOperationInput::Unsupported => {
            return Err(ObserverV1RequestDecodeError::UnsupportedOperation);
        }
    };
    Ok(ObserverV1DecodedRequest {
        request_id: input.request_id,
        connection_id: input.connection_id,
        attempt_id: input.attempt_id,
        remaining_budget_ms: input.remaining_budget_ms,
        operation,
    })
}

/// Identifies a request that can receive a correlated typed failure response.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ObserverV1RequestCorrelation {
    request_id: String,
    connection_id: String,
    attempt_id: String,
}

impl ObserverV1RequestCorrelation {
    /// Returns the validated response identity tuple.
    pub fn identities(&self) -> (&str, &str, &str) {
        (&self.request_id, &self.connection_id, &self.attempt_id)
    }
}

#[derive(Deserialize)]
struct ObserverRequestCorrelationInput {
    protocol_id: String,
    request_id: String,
    connection_id: String,
    attempt_id: String,
}

/// Extracts response identities when the closed request decoder rejects a body.
///
/// Unknown operation fields are allowed here only so a malformed or newer
/// request can receive a typed failure when its protocol and correlation IDs
/// are still unambiguous. Duplicate identity fields remain invalid.
pub fn correlate_observer_request_v1(body: &[u8]) -> Option<ObserverV1RequestCorrelation> {
    if body.len() > MAX_OBSERVER_V1_REQUEST_BODY_BYTES {
        return None;
    }
    let input: ObserverRequestCorrelationInput = serde_json::from_slice(body).ok()?;
    if input.protocol_id != "argus.product-observer"
        || !valid_observer_ids(&input.request_id, &input.connection_id, &input.attempt_id)
    {
        return None;
    }
    Some(ObserverV1RequestCorrelation {
        request_id: input.request_id,
        connection_id: input.connection_id,
        attempt_id: input.attempt_id,
    })
}

/// Decodes one strict cancellation message from its bounded JSON body.
pub fn decode_observer_cancellation_v1(
    body: &[u8],
) -> Result<ObserverV1DecodedCancellation, ObserverV1RequestDecodeError> {
    if body.len() > MAX_OBSERVER_V1_REQUEST_BODY_BYTES {
        return Err(ObserverV1RequestDecodeError::ResourceLimitExceeded);
    }
    let input: ObserverCancellationInput =
        serde_json::from_slice(body).map_err(|_| ObserverV1RequestDecodeError::MalformedRequest)?;
    if input.protocol_id != "argus.product-observer" || input.protocol_version != 1 {
        return Err(ObserverV1RequestDecodeError::UnsupportedVersion);
    }
    if input.control != "Cancel"
        || !valid_observer_ids(&input.request_id, &input.connection_id, &input.attempt_id)
    {
        return Err(ObserverV1RequestDecodeError::MalformedRequest);
    }
    Ok(ObserverV1DecodedCancellation {
        request_id: input.request_id,
        connection_id: input.connection_id,
        attempt_id: input.attempt_id,
    })
}

/// Serializes a complete ObserverV1 request before adding its four-byte frame.
pub fn serialize_observer_request_v1_bounded(
    metadata: ObserverV1RequestMetadata<'_>,
    operation: ObserverV1RequestOperation<'_>,
    max_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    if !valid_observer_ids(
        metadata.request_id,
        metadata.connection_id,
        metadata.attempt_id,
    ) || metadata.remaining_budget_ms == 0
    {
        return Err(ObserverV1SerializationError::InvalidRequestMetadata);
    }
    if let ObserverV1RequestOperation::GetJob { job_run_id } = &operation
        && !valid_canonical_id_wire_value(job_run_id)
    {
        return Err(ObserverV1SerializationError::InvalidRequestMetadata);
    }
    if let ObserverV1RequestOperation::AllActiveLibraryMembership { prior_game_ids } = &operation {
        if prior_game_ids.len() > MAX_OBSERVER_V1_REQUEST_PRIOR_IDS {
            return Err(ObserverV1SerializationError::ResourceLimitExceeded);
        }
        let mut unique = HashSet::new();
        unique
            .try_reserve(prior_game_ids.len())
            .map_err(|_| ObserverV1SerializationError::ResourceLimitExceeded)?;
        for id in prior_game_ids.iter() {
            if !valid_canonical_id_wire_value(id) {
                return Err(ObserverV1SerializationError::InvalidRequestMetadata);
            }
            if !unique.insert(id) {
                return Err(ObserverV1SerializationError::InvalidRequestMetadata);
            }
        }
    }
    let operation = match operation {
        ObserverV1RequestOperation::Readiness => ObserverOperationDto::Readiness {},
        ObserverV1RequestOperation::GetJob { job_run_id } => {
            ObserverOperationDto::GetJob { job_run_id }
        }
        ObserverV1RequestOperation::RetainedLibraryRefreshHistory => {
            ObserverOperationDto::RetainedLibraryRefreshHistory {}
        }
        ObserverV1RequestOperation::AllActiveLibraryMembership { prior_game_ids } => {
            ObserverOperationDto::AllActiveLibraryMembership { prior_game_ids }
        }
    };
    let request = ObserverRequestDto {
        protocol_id: "argus.product-observer",
        protocol_version: 1,
        request_id: metadata.request_id,
        connection_id: metadata.connection_id,
        attempt_id: metadata.attempt_id,
        remaining_budget_ms: metadata.remaining_budget_ms,
        operation,
    };
    serialize_observer_result_v1_cancellable(
        &request,
        max_bytes.min(MAX_OBSERVER_V1_REQUEST_BODY_BYTES),
        cancellation,
    )
}

/// Serializes the matching ObserverCancelV1 control request.
pub fn serialize_observer_cancel_v1_bounded(
    request_id: &str,
    connection_id: &str,
    attempt_id: &str,
    max_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    if !valid_observer_ids(request_id, connection_id, attempt_id) {
        return Err(ObserverV1SerializationError::InvalidRequestMetadata);
    }
    let request = ObserverCancelDto {
        protocol_id: "argus.product-observer",
        protocol_version: 1,
        request_id,
        connection_id,
        attempt_id,
        control: "Cancel",
    };
    serialize_observer_result_v1_cancellable(&request, max_bytes, cancellation)
}

/// Serializes the complete success envelope around an already bounded result body.
pub fn serialize_observer_success_response_v1_from_json_bounded(
    result_json: &[u8],
    metadata: ObserverV1SuccessResponseMetadata<'_>,
    max_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    if !valid_observer_ids(
        metadata.request_id,
        metadata.connection_id,
        metadata.attempt_id,
    ) {
        return Err(ObserverV1SerializationError::InvalidRequestMetadata);
    }
    if metadata.observer_finished_elapsed_realtime_ms
        < metadata.observer_started_elapsed_realtime_ms
    {
        return Err(ObserverV1SerializationError::InvalidSnapshotInterval);
    }
    let max_bytes = max_bytes.min(MAX_OBSERVER_V1_RESPONSE_BODY_BYTES);
    if result_json.len() > max_bytes {
        return Err(ObserverV1SerializationError::ResourceLimitExceeded);
    }
    let mut result_copy = Vec::new();
    result_copy
        .try_reserve_exact(result_json.len())
        .map_err(|_| ObserverV1SerializationError::ResourceLimitExceeded)?;
    result_copy.extend_from_slice(result_json);
    let result_json = String::from_utf8(result_copy).map_err(|error| {
        ObserverV1SerializationError::Json(serde_json::Error::io(io::Error::other(error)))
    })?;
    let result = RawValue::from_string(result_json).map_err(ObserverV1SerializationError::Json)?;
    let response = ObserverRawSuccessResponseDto {
        protocol_id: "argus.product-observer",
        protocol_version: 1,
        request_id: metadata.request_id,
        connection_id: metadata.connection_id,
        attempt_id: metadata.attempt_id,
        outcome: ObserverRawSuccessOutcomeDto {
            kind: "CompleteSuccess",
            result: &result,
        },
        observer_started_elapsed_realtime_ms: metadata.observer_started_elapsed_realtime_ms,
        observer_finished_elapsed_realtime_ms: metadata.observer_finished_elapsed_realtime_ms,
    };
    serialize_observer_result_v1_cancellable(&response, max_bytes, cancellation)
}

/// Serializes a success envelope while taking ownership of its encoded result.
///
/// Consuming the result buffer avoids retaining a second copy while the
/// response envelope is encoded.
pub fn serialize_observer_success_response_v1_from_json_owned_bounded(
    result_json: Vec<u8>,
    metadata: ObserverV1SuccessResponseMetadata<'_>,
    max_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    if !valid_observer_ids(
        metadata.request_id,
        metadata.connection_id,
        metadata.attempt_id,
    ) {
        return Err(ObserverV1SerializationError::InvalidRequestMetadata);
    }
    if metadata.observer_finished_elapsed_realtime_ms
        < metadata.observer_started_elapsed_realtime_ms
    {
        return Err(ObserverV1SerializationError::InvalidSnapshotInterval);
    }
    let max_bytes = max_bytes.min(MAX_OBSERVER_V1_RESPONSE_BODY_BYTES);
    if result_json.len() > max_bytes {
        return Err(ObserverV1SerializationError::ResourceLimitExceeded);
    }
    let result_json = String::from_utf8(result_json).map_err(|error| {
        ObserverV1SerializationError::Json(serde_json::Error::io(io::Error::other(error)))
    })?;
    let result = RawValue::from_string(result_json).map_err(ObserverV1SerializationError::Json)?;
    let response = ObserverRawSuccessResponseDto {
        protocol_id: "argus.product-observer",
        protocol_version: 1,
        request_id: metadata.request_id,
        connection_id: metadata.connection_id,
        attempt_id: metadata.attempt_id,
        outcome: ObserverRawSuccessOutcomeDto {
            kind: "CompleteSuccess",
            result: &result,
        },
        observer_started_elapsed_realtime_ms: metadata.observer_started_elapsed_realtime_ms,
        observer_finished_elapsed_realtime_ms: metadata.observer_finished_elapsed_realtime_ms,
    };
    serialize_observer_result_v1_cancellable(&response, max_bytes, cancellation)
}

/// Closed ObserverV1 failure codes used by the complete measurement envelope.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ObserverV1FailureCode {
    Busy,
    Cancelled,
    TimedOut,
    StaleLibraryView,
    InvalidLibraryViewToken,
    UnauthorizedPeer,
    UnsupportedVersion,
    UnsupportedOperation,
    MalformedRequest,
    IncompleteEvidence,
    IncompleteHistory,
    IncompleteMembership,
    IntegrityConflict,
    ResourceLimitExceeded,
    NotReady,
    InternalError,
    ApplicationFailure,
}

impl ObserverV1FailureCode {
    fn as_str(self) -> &'static str {
        match self {
            Self::Busy => "Busy",
            Self::Cancelled => "Cancelled",
            Self::TimedOut => "TimedOut",
            Self::StaleLibraryView => "StaleLibraryView",
            Self::InvalidLibraryViewToken => "InvalidLibraryViewToken",
            Self::UnauthorizedPeer => "UnauthorizedPeer",
            Self::UnsupportedVersion => "UnsupportedVersion",
            Self::UnsupportedOperation => "UnsupportedOperation",
            Self::MalformedRequest => "MalformedRequest",
            Self::IncompleteEvidence => "IncompleteEvidence",
            Self::IncompleteHistory => "IncompleteHistory",
            Self::IncompleteMembership => "IncompleteMembership",
            Self::IntegrityConflict => "IntegrityConflict",
            Self::ResourceLimitExceeded => "ResourceLimitExceeded",
            Self::NotReady => "NotReady",
            Self::InternalError => "InternalError",
            Self::ApplicationFailure => "ApplicationFailure",
        }
    }
}

/// Closed ObserverV1 stages used by typed failures.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum ObserverV1FailureStage {
    Accept,
    AuthenticatePeer,
    Parse,
    Validate,
    Read,
    Assemble,
    Serialize,
    Cancel,
    Transport,
}

impl ObserverV1FailureStage {
    fn as_str(self) -> &'static str {
        match self {
            Self::Accept => "Accept",
            Self::AuthenticatePeer => "AuthenticatePeer",
            Self::Parse => "Parse",
            Self::Validate => "Validate",
            Self::Read => "Read",
            Self::Assemble => "Assemble",
            Self::Serialize => "Serialize",
            Self::Cancel => "Cancel",
            Self::Transport => "Transport",
        }
    }
}

/// Serializes a complete typed ObserverV1 failure response.
#[derive(Clone, Copy, Debug)]
pub struct ObserverV1FailureResponseMetadata<'a> {
    /// Request identity copied into the response envelope.
    pub request_id: &'a str,
    /// Connection identity copied into the response envelope.
    pub connection_id: &'a str,
    /// Attempt identity copied into the response envelope.
    pub attempt_id: &'a str,
    /// Stable ObserverV1 failure code.
    pub code: ObserverV1FailureCode,
    /// Processing stage where the request failed.
    pub stage: ObserverV1FailureStage,
    /// Application detail required only for an application-failure code.
    pub application_error: Option<&'a ApplicationError>,
}

pub fn serialize_observer_failure_response_v1_bounded(
    metadata: ObserverV1FailureResponseMetadata<'_>,
    max_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    if !valid_observer_ids(
        metadata.request_id,
        metadata.connection_id,
        metadata.attempt_id,
    ) || (metadata.code == ObserverV1FailureCode::ApplicationFailure)
        != metadata.application_error.is_some()
    {
        return Err(ObserverV1SerializationError::InvalidFailureEnvelope);
    }
    let response = ObserverFailureResponseDto {
        protocol_id: "argus.product-observer",
        protocol_version: 1,
        request_id: metadata.request_id,
        connection_id: metadata.connection_id,
        attempt_id: metadata.attempt_id,
        outcome: ObserverFailureOutcomeDto {
            kind: "Failure",
            code: metadata.code.as_str(),
            stage: metadata.stage.as_str(),
            application_error: metadata.application_error.map(application_error_dto),
        },
    };
    serialize_observer_result_v1_cancellable(&response, max_bytes, cancellation)
}

/// Adds ObserverV1's four-byte unsigned big-endian frame prefix within a byte cap.
pub fn frame_observer_message_v1_bounded(
    body: &[u8],
    max_frame_bytes: usize,
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    frame_observer_message_v1_bounded_with_checkpoint(body, max_frame_bytes, cancellation, || {})
}

fn frame_observer_message_v1_bounded_with_checkpoint(
    body: &[u8],
    max_frame_bytes: usize,
    cancellation: &ObserverCancellationHandle,
    mut after_chunk: impl FnMut(),
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    const FRAME_COPY_CHUNK_BYTES: usize = 64 * 1024;
    let (body_length, total_length) = checked_frame_lengths(
        body.len(),
        max_frame_bytes.min(MAX_OBSERVER_V1_RESPONSE_FRAME_BYTES),
    )?;
    if cancellation.is_cancelled() {
        return Err(ObserverV1SerializationError::Cancelled);
    }
    let mut framed = Vec::new();
    framed
        .try_reserve_exact(total_length)
        .map_err(|_| ObserverV1SerializationError::ResourceLimitExceeded)?;
    framed.extend_from_slice(&body_length.to_be_bytes());
    for chunk in body.chunks(FRAME_COPY_CHUNK_BYTES) {
        if cancellation.is_cancelled() {
            return Err(ObserverV1SerializationError::Cancelled);
        }
        framed.extend_from_slice(chunk);
        after_chunk();
        if cancellation.is_cancelled() {
            return Err(ObserverV1SerializationError::Cancelled);
        }
    }
    Ok(framed)
}

fn checked_frame_lengths(
    body_length: usize,
    max_frame_bytes: usize,
) -> Result<(u32, usize), ObserverV1SerializationError> {
    let total_length = body_length
        .checked_add(4)
        .ok_or(ObserverV1SerializationError::FrameTooLarge)?;
    let body_length =
        u32::try_from(body_length).map_err(|_| ObserverV1SerializationError::FrameTooLarge)?;
    if total_length > max_frame_bytes {
        return Err(ObserverV1SerializationError::ResourceLimitExceeded);
    }
    Ok((body_length, total_length))
}

/// Adds the four-byte frame prefix within the request-specific transport cap.
pub fn frame_observer_request_v1_bounded(
    body: &[u8],
    cancellation: &ObserverCancellationHandle,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    if body.len() > MAX_OBSERVER_V1_REQUEST_BODY_BYTES {
        return Err(ObserverV1SerializationError::ResourceLimitExceeded);
    }
    frame_observer_message_v1_bounded(body, MAX_OBSERVER_V1_REQUEST_BODY_BYTES + 4, cancellation)
}

fn valid_observer_ids(request_id: &str, connection_id: &str, attempt_id: &str) -> bool {
    let ids = [request_id, connection_id, attempt_id];
    ids.iter().all(|id| {
        id.len() == 32
            && id
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
    }) && request_id != connection_id
        && request_id != attempt_id
        && connection_id != attempt_id
}

fn valid_canonical_id_wire_value(id: &str) -> bool {
    id.len() == 32
        && id
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

#[derive(Serialize)]
struct ObserverRequestDto<'a> {
    protocol_id: &'static str,
    protocol_version: u8,
    request_id: &'a str,
    connection_id: &'a str,
    attempt_id: &'a str,
    remaining_budget_ms: u32,
    operation: ObserverOperationDto<'a>,
}

#[derive(Serialize)]
#[serde(tag = "kind", rename_all = "PascalCase")]
enum ObserverOperationDto<'a> {
    Readiness {},
    GetJob { job_run_id: &'a str },
    RetainedLibraryRefreshHistory {},
    AllActiveLibraryMembership { prior_game_ids: &'a [String] },
}

#[derive(Serialize)]
struct ObserverCancelDto<'a> {
    protocol_id: &'static str,
    protocol_version: u8,
    request_id: &'a str,
    connection_id: &'a str,
    attempt_id: &'a str,
    control: &'static str,
}

#[derive(Serialize)]
struct ObserverRawSuccessResponseDto<'a> {
    protocol_id: &'static str,
    protocol_version: u8,
    request_id: &'a str,
    connection_id: &'a str,
    attempt_id: &'a str,
    outcome: ObserverRawSuccessOutcomeDto<'a>,
    observer_started_elapsed_realtime_ms: u64,
    observer_finished_elapsed_realtime_ms: u64,
}

#[derive(Serialize)]
struct ObserverRawSuccessOutcomeDto<'a> {
    kind: &'static str,
    result: &'a RawValue,
}

#[derive(Serialize)]
struct ObserverFailureResponseDto<'a> {
    protocol_id: &'static str,
    protocol_version: u8,
    request_id: &'a str,
    connection_id: &'a str,
    attempt_id: &'a str,
    outcome: ObserverFailureOutcomeDto,
}

#[derive(Serialize)]
struct ObserverFailureOutcomeDto {
    kind: &'static str,
    code: &'static str,
    stage: &'static str,
    #[serde(rename = "applicationError", skip_serializing_if = "Option::is_none")]
    application_error: Option<ApplicationErrorDto>,
}

fn retained_library_refresh_history_dto<'a>(
    details: &'a [JobDetail],
    snapshot_started_elapsed_realtime_ms: u64,
    snapshot_finished_elapsed_realtime_ms: u64,
    cancellation: Option<&ObserverCancellationHandle>,
) -> Result<RetainedLibraryRefreshHistoryDto<'a>, ObserverV1SerializationError> {
    if snapshot_finished_elapsed_realtime_ms < snapshot_started_elapsed_realtime_ms {
        return Err(ObserverV1SerializationError::InvalidSnapshotInterval);
    }

    if details.len() > MAX_OBSERVER_V1_RETAINED_JOBS {
        return Err(ObserverV1SerializationError::ResourceLimitExceeded);
    }
    let mut seen_job_run_ids = HashSet::new();
    seen_job_run_ids
        .try_reserve(details.len())
        .map_err(|_| ObserverV1SerializationError::ResourceLimitExceeded)?;
    let mut jobs = Vec::new();
    jobs.try_reserve_exact(details.len())
        .map_err(|_| ObserverV1SerializationError::ResourceLimitExceeded)?;
    for detail in details {
        if cancellation.is_some_and(ObserverCancellationHandle::is_cancelled) {
            return Err(ObserverV1SerializationError::Cancelled);
        }
        if !matches!(
            detail.operation_detail(),
            OperationDetail::LibraryRefresh(_)
        ) || detail.job().operation_type() != "library_refresh"
        {
            return Err(ObserverV1SerializationError::InvalidJobDetail);
        }
        if !seen_job_run_ids.insert(detail.job().job_run_id()) {
            return Err(ObserverV1SerializationError::DuplicateJobRunId);
        }
        jobs.push(job_detail_dto(detail)?);
    }
    let retained_job_count =
        u64::try_from(jobs.len()).map_err(|_| ObserverV1SerializationError::InvalidJobDetail)?;
    let result = RetainedLibraryRefreshHistoryDto {
        retention_scope: "AllRetainedLibraryRefreshRunsAtSnapshot",
        snapshot_started_elapsed_realtime_ms,
        snapshot_finished_elapsed_realtime_ms,
        retained_job_count,
        jobs,
    };
    Ok(result)
}

/// Encodes the reviewed success envelope around one ObserverV1 result.
///
/// This helper exists only in the host measurement build and does not add a
/// transport or accept caller-controlled operation data.
#[doc(hidden)]
#[cfg(feature = "test-support")]
pub fn serialize_observer_success_response_v1_for_tests<T: Serialize>(
    result: &T,
    request_id: &str,
    connection_id: &str,
    attempt_id: &str,
    observer_started_elapsed_realtime_ms: u64,
    observer_finished_elapsed_realtime_ms: u64,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    if observer_finished_elapsed_realtime_ms < observer_started_elapsed_realtime_ms {
        return Err(ObserverV1SerializationError::InvalidSnapshotInterval);
    }
    let response = ObserverSuccessResponseDto {
        protocol_id: "argus.product-observer",
        protocol_version: 1,
        request_id,
        connection_id,
        attempt_id,
        outcome: ObserverSuccessOutcomeDto {
            kind: "CompleteSuccess",
            result,
        },
        observer_started_elapsed_realtime_ms,
        observer_finished_elapsed_realtime_ms,
    };
    serde_json::to_vec(&response).map_err(ObserverV1SerializationError::Json)
}

/// Encodes a complete retained-history result inside its ObserverV1 envelope.
#[doc(hidden)]
#[cfg(feature = "test-support")]
pub fn serialize_retained_library_refresh_history_response_v1_for_tests(
    details: &[JobDetail],
    request_id: &str,
    connection_id: &str,
    attempt_id: &str,
    observer_started_elapsed_realtime_ms: u64,
    observer_finished_elapsed_realtime_ms: u64,
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    let result = retained_library_refresh_history_dto(
        details,
        observer_started_elapsed_realtime_ms,
        observer_finished_elapsed_realtime_ms,
        None,
    )?;
    serialize_observer_success_response_v1_for_tests(
        &result,
        request_id,
        connection_id,
        attempt_id,
        observer_started_elapsed_realtime_ms,
        observer_finished_elapsed_realtime_ms,
    )
}

/// Adds the four-byte big-endian length prefix used by ObserverV1 framing.
#[doc(hidden)]
#[cfg(feature = "test-support")]
pub fn frame_observer_response_v1_for_tests(
    body: &[u8],
) -> Result<Vec<u8>, ObserverV1SerializationError> {
    let (body_length, total_length) =
        checked_frame_lengths(body.len(), MAX_OBSERVER_V1_RESPONSE_FRAME_BYTES)?;
    let mut framed = Vec::new();
    framed
        .try_reserve_exact(total_length)
        .map_err(|_| ObserverV1SerializationError::ResourceLimitExceeded)?;
    framed.extend_from_slice(&body_length.to_be_bytes());
    framed.extend_from_slice(body);
    Ok(framed)
}

#[derive(Serialize)]
struct ReadinessResultDto {
    state: &'static str,
}

#[derive(Serialize)]
struct ObserverSuccessResponseDto<'a, T> {
    protocol_id: &'static str,
    protocol_version: u8,
    request_id: &'a str,
    connection_id: &'a str,
    attempt_id: &'a str,
    outcome: ObserverSuccessOutcomeDto<'a, T>,
    observer_started_elapsed_realtime_ms: u64,
    observer_finished_elapsed_realtime_ms: u64,
}

#[derive(Serialize)]
struct ObserverSuccessOutcomeDto<'a, T> {
    kind: &'static str,
    result: &'a T,
}

fn job_detail_dto(detail: &JobDetail) -> Result<JobDetailDto<'_>, ObserverV1SerializationError> {
    let (kind, detail_value) = match detail.operation_detail() {
        OperationDetail::LibraryScan(scan) if detail.job().operation_type() == "library_scan" => {
            ("LibraryScan", library_scan_detail_value(scan))
        }
        OperationDetail::LibraryRefresh(refresh)
            if detail.job().operation_type() == "library_refresh" =>
        {
            (
                "LibraryRefresh",
                serde_json::to_value(library_refresh_detail_dto(refresh))
                    .map_err(ObserverV1SerializationError::Json)?,
            )
        }
        OperationDetail::GameRefresh(refresh)
            if detail.job().operation_type() == "game_refresh" =>
        {
            (
                "GameRefresh",
                json!({
                    "gameIds": refresh.game_ids().iter().map(ToString::to_string).collect::<Vec<_>>(),
                    "mode": refresh.mode().as_str(),
                    "progress": refresh_progress_facts_value(refresh.progress()),
                    "retrySourceJobRunId": refresh.retry_source_job_run_id().map(|id| id.to_string()),
                    "retrySuccessorJobRunId": refresh.retry_successor_job_run_id().map(|id| id.to_string()),
                }),
            )
        }
        OperationDetail::LibraryResolutionRefresh(refresh)
            if detail.job().operation_type() == "library_resolution_refresh" =>
        {
            (
                "LibraryResolutionRefresh",
                json!({
                    "jobRunId": refresh.job_run_id().to_string(),
                    "settingsRevision": refresh.settings_revision(),
                    "progress": refresh_progress_facts_value(refresh.progress()),
                    "retrySourceJobRunId": refresh.retry_source_job_run_id().map(|id| id.to_string()),
                    "retrySuccessorJobRunId": refresh.retry_successor_job_run_id().map(|id| id.to_string()),
                }),
            )
        }
        _ => return Err(ObserverV1SerializationError::InvalidJobDetail),
    };

    Ok(JobDetailDto {
        job: job_run_dto(detail.job()),
        operation_detail: OperationDetailDto {
            kind,
            detail: detail_value,
        },
    })
}

fn library_scan_detail_value(scan: &LibraryScanJobDetail) -> Value {
    let progress = scan.progress();
    json!({
        "requestedRoots": scan.requested_roots().iter().map(|root| json!({
            "libraryRootId": root.library_root_id().to_string(),
            "displayName": root.display_name(),
            "safeLocationDisplay": root.safe_location_display(),
        })).collect::<Vec<_>>(),
        "admittedRoots": scan.admitted_roots().iter().map(|root| json!({
            "libraryRootId": root.library_root_id().to_string(),
            "displayName": root.display_name(),
            "safeLocationDisplay": root.safe_location_display(),
        })).collect::<Vec<_>>(),
        "exclusions": scan.exclusions().iter().map(exclusion_dto).collect::<Vec<_>>(),
        "scanRuns": scan.scan_runs().iter().map(scan_run_dto).collect::<Vec<_>>(),
        "progress": {
            "phase": progress.phase(),
            "completedUnits": progress.completed_units(),
            "totalUnits": progress.total_units(),
            "statusKey": progress.status_key(),
            "rootsRequested": progress.roots_requested(),
            "rootsAdmitted": progress.roots_admitted(),
            "rootsTerminal": progress.roots_terminal(),
            "entriesObserved": progress.entries_observed(),
            "entriesCommitted": progress.entries_committed(),
            "issueCount": progress.issue_count(),
        },
        "retrySourceJobRunId": scan.retry_source_job_run_id().map(|id| id.to_string()),
        "retrySuccessorJobRunId": scan.retry_successor_job_run_id().map(|id| id.to_string()),
    })
}

fn refresh_progress_facts_value(progress: &RefreshProgressFacts) -> Value {
    json!({
        "phase": progress.phase(),
        "completedUnits": progress.completed_units(),
        "totalUnits": progress.total_units(),
        "statusKey": progress.status_key(),
        "issueCount": progress.issue_count(),
        "issues": progress.issues().iter().map(|issue| json!({
            "kind": issue.kind().as_str(),
            "reason": issue.reason().as_str(),
            "providerId": issue.provider_id().map(|provider| provider.as_str()),
            "occurrences": issue.occurrences(),
        })).collect::<Vec<_>>(),
    })
}

fn job_run_dto(job: &JobRunProjection) -> JobRunDto<'_> {
    let terminal_error_code = job.terminal_error_code();
    let terminal_safe_context = job.terminal_safe_context();
    let bounded_terminal_failure = (terminal_error_code.is_some()
        || terminal_safe_context.is_some())
    .then_some(BoundedTerminalFailureDto {
        error_code: terminal_error_code,
        safe_context: terminal_safe_context,
    });

    JobRunDto {
        job_run_id: job.job_run_id().to_string(),
        operation_type: job.operation_type(),
        state: job_state_name(job.state()),
        phase: job.phase(),
        completed_units: job.completed_units(),
        total_units: job.total_units(),
        status_key: job.status_key(),
        created_at_ms: job.created_at_ms(),
        queued_at_ms: job.queued_at_ms(),
        started_at_ms: job.started_at_ms(),
        terminal_at_ms: job.terminal_at_ms(),
        cancellation_requested: job.cancellation_requested(),
        controls: JobControlAvailabilityDto {
            can_cancel: job.controls().can_cancel(),
            can_retry: job.controls().can_retry(),
        },
        bounded_terminal_failure,
    }
}

fn library_refresh_detail_dto<'a>(
    refresh: &'a LibraryRefreshJobDetail,
) -> LibraryRefreshDetailDto<'a> {
    let trigger = refresh.trigger();
    let trigger_root_id = trigger.root_id().map(|root_id| root_id.to_string());
    LibraryRefreshDetailDto {
        trigger: trigger.kind(),
        trigger_root_id,
        mode: refresh.mode().as_str(),
        requested_root_ids: refresh
            .requested_root_ids()
            .iter()
            .map(ToString::to_string)
            .collect(),
        scan_runs: refresh.scan_runs().iter().map(scan_run_dto).collect(),
        progress: refresh_progress_dto(refresh),
        retry_source_job_run_id: refresh
            .retry_source_job_run_id()
            .map(|job_run_id| job_run_id.to_string()),
        retry_successor_job_run_id: refresh
            .retry_successor_job_run_id()
            .map(|job_run_id| job_run_id.to_string()),
        exclusions: refresh.exclusions().iter().map(exclusion_dto).collect(),
        root_outcome_coverage: match refresh.root_outcome_coverage() {
            LibraryRefreshRootOutcomeCoverage::Complete => "Complete",
            LibraryRefreshRootOutcomeCoverage::HistoricalUnavailable => "HistoricalUnavailable",
        },
    }
}

fn scan_run_dto(scan_run: &ScanRunProjection) -> ScanRunDto<'_> {
    ScanRunDto {
        scan_run_id: scan_run.scan_run_id().to_string(),
        job_run_id: scan_run.job_run_id().to_string(),
        library_root_id: scan_run.library_root_id().to_string(),
        display_name: scan_run.display_name(),
        safe_location_display: scan_run.safe_location_display(),
        status: scan_status_name(scan_run.status()),
        started_at_ms: scan_run.started_at_ms(),
        completed_at_ms: scan_run.completed_at_ms(),
        failure_reason: scan_run.failure_reason(),
    }
}

fn refresh_progress_dto<'a>(refresh: &'a LibraryRefreshJobDetail) -> RefreshProgressDto<'a> {
    let progress = refresh.progress();
    RefreshProgressDto {
        phase: progress.phase(),
        completed_units: progress.completed_units(),
        total_units: progress.total_units(),
        status_key: progress.status_key(),
        issue_count: progress.issue_count(),
        issues: progress.issues().iter().map(refresh_issue_dto).collect(),
    }
}

fn refresh_issue_dto(issue: &RefreshIssueFact) -> RefreshIssueDto {
    RefreshIssueDto {
        kind: issue.kind().as_str(),
        reason: issue.reason().as_str(),
        provider_id: issue
            .provider_id()
            .map(|provider_id| provider_id.as_str().to_owned()),
        occurrences: issue.occurrences(),
    }
}

fn exclusion_dto(exclusion: &argus_application::LibraryScanAdmissionExclusion) -> ExclusionDto<'_> {
    ExclusionDto {
        library_root_id: exclusion.library_root_id().to_string(),
        reason: exclusion.reason().as_str(),
        active_job_run_id: exclusion
            .active_job_run_id()
            .map(|job_run_id| job_run_id.to_string()),
        active_scan_run_id: exclusion
            .active_scan_run_id()
            .map(|scan_run_id| scan_run_id.to_string()),
        application_error: exclusion.application_error().map(application_error_dto),
    }
}

fn application_error_dto(error: &ApplicationError) -> ApplicationErrorDto {
    ApplicationErrorDto {
        code: error.code.as_str().to_owned(),
        category: category_name(error.category),
        severity: severity_name(error.severity),
        recoverability: recoverability_name(error.recoverability),
        retry_policy: retry_policy_name(error.retry_policy),
        message_key: error.message_key.as_str().to_owned(),
        trace_id: error.trace_id.to_string(),
        safe_context: error
            .safe_context
            .iter()
            .map(|(field, value)| SafeContextEntryDto {
                field: safe_context_field_name(*field),
                value: safe_context_value_name(value),
            })
            .collect(),
    }
}

fn category_name(value: ErrorCategory) -> &'static str {
    match value {
        ErrorCategory::Validation => "validation",
        ErrorCategory::Configuration => "configuration",
        ErrorCategory::Filesystem => "filesystem",
        ErrorCategory::Persistence => "persistence",
        ErrorCategory::Provider => "provider",
        ErrorCategory::Runtime => "runtime",
        ErrorCategory::Operation => "operation",
        ErrorCategory::Internal => "internal",
    }
}

fn severity_name(value: ApplicationSeverity) -> &'static str {
    match value {
        ApplicationSeverity::Info => "Info",
        ApplicationSeverity::Warning => "Warning",
        ApplicationSeverity::Error => "Error",
        ApplicationSeverity::Fatal => "Fatal",
    }
}

fn recoverability_name(value: Recoverability) -> &'static str {
    match value {
        Recoverability::None => "None",
        Recoverability::Retry => "Retry",
        Recoverability::UserAction => "UserAction",
        Recoverability::RestartRequired => "RestartRequired",
        Recoverability::ManualIntervention => "ManualIntervention",
    }
}

fn retry_policy_name(value: RetryPolicy) -> &'static str {
    match value {
        RetryPolicy::Never => "Never",
        RetryPolicy::Immediate => "Immediate",
        RetryPolicy::Backoff => "Backoff",
        RetryPolicy::UserInitiated => "UserInitiated",
    }
}

fn safe_context_field_name(field: SafeContextField) -> &'static str {
    match field {
        SafeContextField::Stage => "stage",
        SafeContextField::PathClass => "path_class",
        SafeContextField::MigrationCount => "migration_count",
        SafeContextField::SchemaVersion => "schema_version",
        SafeContextField::MigrationOutcome => "migration_outcome",
        SafeContextField::ApplicationVersion => "application_version",
        SafeContextField::BackendVersion => "backend_version",
        SafeContextField::Platform => "platform",
        SafeContextField::Architecture => "architecture",
        SafeContextField::TechnicalClass => "technical_class",
        SafeContextField::FailureRole => "failure_role",
        SafeContextField::SettingsDomain => "settings_domain",
        SafeContextField::PersistedSettingsReason => "persisted_settings_reason",
    }
}

fn safe_context_value_name(value: &SafeContextValue) -> String {
    match value {
        SafeContextValue::Stage(stage) => match stage {
            DiagnosticStage::Environment => "environment".to_owned(),
            DiagnosticStage::Observability => "observability".to_owned(),
            DiagnosticStage::Persistence => "persistence".to_owned(),
        },
        SafeContextValue::PathClass(path_class) => match path_class {
            PathClass::StandardApplicationData => "standard_application_data".to_owned(),
            PathClass::ExplicitOverride => "explicit_override".to_owned(),
        },
        SafeContextValue::MigrationCount(count) => count.to_string(),
        SafeContextValue::SchemaVersion(version) => version.to_string(),
        SafeContextValue::MigrationOutcome(outcome) => match outcome {
            MigrationOutcome::Applied => "applied".to_owned(),
            MigrationOutcome::AlreadyCurrent => "already_current".to_owned(),
        },
        SafeContextValue::ApplicationVersion(version) => version.as_str().to_owned(),
        SafeContextValue::BackendVersion(version) => version.as_str().to_owned(),
        SafeContextValue::Platform(platform) => match platform {
            PlatformClass::Windows => "windows".to_owned(),
            PlatformClass::MacOs => "macos".to_owned(),
            PlatformClass::Unix => "unix".to_owned(),
            PlatformClass::Android => "android".to_owned(),
        },
        SafeContextValue::Architecture(architecture) => match architecture {
            ArchitectureClass::X8664 => "x86_64".to_owned(),
            ArchitectureClass::Aarch64 => "aarch64".to_owned(),
            ArchitectureClass::X86 => "x86".to_owned(),
            ArchitectureClass::Arm => "arm".to_owned(),
            ArchitectureClass::Unknown => "unknown".to_owned(),
        },
        SafeContextValue::TechnicalClass(technical) => match technical {
            TechnicalClass::ConfigurationInvalid => "configuration_invalid".to_owned(),
            TechnicalClass::FilesystemPermissionDenied => "filesystem_permission_denied".to_owned(),
            TechnicalClass::DatabaseOpenFailed => "database_open_failed".to_owned(),
            TechnicalClass::DatabaseLocked => "database_locked".to_owned(),
            TechnicalClass::MigrationFailed => "migration_failed".to_owned(),
            TechnicalClass::IncompatibleSchema => "incompatible_schema".to_owned(),
            TechnicalClass::Internal => "internal".to_owned(),
        },
        SafeContextValue::FailureRole(role) => match role {
            FailureRole::Primary => "primary".to_owned(),
            FailureRole::Secondary => "secondary".to_owned(),
        },
        SafeContextValue::SettingsDomain(domain) => match domain {
            SettingsDomain::Appearance => "appearance".to_owned(),
            SettingsDomain::ObserverDiagnostics => "observer_diagnostics".to_owned(),
        },
        SafeContextValue::PersistedSettingsReason(reason) => match reason {
            PersistedSettingsReason::Missing => "missing".to_owned(),
            PersistedSettingsReason::InvalidValue => "invalid_value".to_owned(),
            PersistedSettingsReason::MappingFailed => "mapping_failed".to_owned(),
        },
    }
}

fn job_state_name(state: JobRunState) -> &'static str {
    match state {
        JobRunState::Queued => "Queued",
        JobRunState::Preparing => "Preparing",
        JobRunState::Running => "Running",
        JobRunState::Completed => "Completed",
        JobRunState::CompletedWithIssues => "CompletedWithIssues",
        JobRunState::Failed => "Failed",
        JobRunState::Cancelled => "Cancelled",
        JobRunState::Interrupted => "Interrupted",
        JobRunState::Abandoned => "Abandoned",
    }
}

fn scan_status_name(status: ScanRunStatus) -> &'static str {
    match status {
        ScanRunStatus::Running => "Running",
        ScanRunStatus::Complete => "Complete",
        ScanRunStatus::Partial => "Partial",
        ScanRunStatus::Failed => "Failed",
        ScanRunStatus::Cancelled => "Cancelled",
        ScanRunStatus::Abandoned => "Abandoned",
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct RetainedLibraryRefreshHistoryDto<'a> {
    retention_scope: &'static str,
    snapshot_started_elapsed_realtime_ms: u64,
    snapshot_finished_elapsed_realtime_ms: u64,
    retained_job_count: u64,
    jobs: Vec<JobDetailDto<'a>>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct JobDetailDto<'a> {
    job: JobRunDto<'a>,
    operation_detail: OperationDetailDto,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct JobRunDto<'a> {
    job_run_id: String,
    operation_type: &'a str,
    state: &'static str,
    phase: Option<&'a str>,
    completed_units: Option<u64>,
    total_units: Option<u64>,
    status_key: Option<&'a str>,
    created_at_ms: i64,
    queued_at_ms: Option<i64>,
    started_at_ms: Option<i64>,
    terminal_at_ms: Option<i64>,
    cancellation_requested: bool,
    controls: JobControlAvailabilityDto,
    bounded_terminal_failure: Option<BoundedTerminalFailureDto<'a>>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct JobControlAvailabilityDto {
    can_cancel: bool,
    can_retry: bool,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct BoundedTerminalFailureDto<'a> {
    error_code: Option<&'a str>,
    safe_context: Option<&'a str>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct OperationDetailDto {
    kind: &'static str,
    detail: Value,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct LibraryRefreshDetailDto<'a> {
    trigger: &'a str,
    trigger_root_id: Option<String>,
    mode: &'a str,
    requested_root_ids: Vec<String>,
    scan_runs: Vec<ScanRunDto<'a>>,
    progress: RefreshProgressDto<'a>,
    retry_source_job_run_id: Option<String>,
    retry_successor_job_run_id: Option<String>,
    exclusions: Vec<ExclusionDto<'a>>,
    root_outcome_coverage: &'static str,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct ScanRunDto<'a> {
    scan_run_id: String,
    job_run_id: String,
    library_root_id: String,
    display_name: &'a str,
    safe_location_display: &'a str,
    status: &'static str,
    started_at_ms: i64,
    completed_at_ms: Option<i64>,
    failure_reason: Option<&'a str>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct RefreshProgressDto<'a> {
    phase: Option<&'a str>,
    completed_units: Option<u64>,
    total_units: Option<u64>,
    status_key: Option<&'a str>,
    issue_count: Option<u64>,
    issues: Vec<RefreshIssueDto>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct RefreshIssueDto {
    kind: &'static str,
    reason: &'static str,
    provider_id: Option<String>,
    occurrences: u64,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct ExclusionDto<'a> {
    library_root_id: String,
    reason: &'a str,
    active_job_run_id: Option<String>,
    active_scan_run_id: Option<String>,
    application_error: Option<ApplicationErrorDto>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct ApplicationErrorDto {
    code: String,
    category: &'static str,
    severity: &'static str,
    recoverability: &'static str,
    retry_policy: &'static str,
    message_key: String,
    trace_id: String,
    safe_context: Vec<SafeContextEntryDto>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct SafeContextEntryDto {
    field: &'static str,
    value: String,
}

#[cfg(test)]
mod tests {
    use super::{
        BoundedJsonWriter, MAX_OBSERVER_V1_RESPONSE_BODY_BYTES, ObserverV1FailureCode,
        ObserverV1FailureResponseMetadata, ObserverV1FailureStage, ObserverV1RequestMetadata,
        ObserverV1RequestOperation, ObserverV1SerializationError, ResponseAllocationPeaks,
        accounted_response_allocation_peaks, checked_frame_lengths, checked_json_length,
        frame_observer_request_v1_bounded, serialize_observer_failure_response_v1_bounded,
        serialize_observer_request_v1_bounded, serialize_observer_result_v1,
        serialize_observer_result_v1_cancellable,
    };
    use crate::sqlite::ObserverCancellationHandle;
    use argus_application::{
        GameRefreshJobDetail, JobControlAvailability, JobDetail, JobRunProjection, JobRunState,
        LibraryRefreshJobDetail, LibraryRefreshTrigger, LibraryResolutionRefreshJobDetail,
        LibraryScanJobDetail, OperationDetail, RefreshMode, RefreshProgressFacts,
        ScanProgressFacts,
    };
    use argus_domain::{GameId, JobRunId};
    use serde::ser::SerializeSeq;
    use std::io::Write;

    fn completed_job(operation_type: &str, detail: OperationDetail) -> JobDetail {
        let job_run_id =
            JobRunId::try_from("00000000000000000000000000000011").expect("canonical job ID");
        let job = JobRunProjection::new(
            job_run_id,
            operation_type,
            JobRunState::Completed,
            None,
            None,
            None,
            None,
            1,
            None,
            Some(1),
            Some(2),
            false,
            JobControlAvailability::new(false, false),
            None,
            None,
        );
        JobDetail::new(job, detail)
    }

    fn completed_refresh_job(index: usize) -> JobDetail {
        let raw_job_run_id = format!("{index:032x}");
        let job_run_id = JobRunId::try_from(raw_job_run_id.as_str()).expect("canonical job ID");
        let job = JobRunProjection::new(
            job_run_id,
            "library_refresh",
            JobRunState::Completed,
            None,
            None,
            None,
            None,
            1,
            None,
            Some(1),
            Some(2),
            false,
            JobControlAvailability::new(false, false),
            None,
            None,
        );
        let detail = OperationDetail::LibraryRefresh(LibraryRefreshJobDetail::new(
            LibraryRefreshTrigger::Manual,
            RefreshMode::EligibleOnly,
            Vec::new(),
            refresh_progress(),
            None,
            None,
        ));
        JobDetail::new(job, detail)
    }

    fn refresh_progress() -> RefreshProgressFacts {
        RefreshProgressFacts::new(None, None, None, None, None).expect("valid empty progress")
    }

    #[test]
    fn bounded_serializer_accepts_payload_at_limit() {
        let encoded = serialize_observer_result_v1(&"x", 3).expect("payload fits");

        assert_eq!(encoded, br#""x""#);
    }

    #[test]
    fn bounded_serializer_rejects_payload_above_limit() {
        let result = serialize_observer_result_v1(&"x", 2);

        assert!(matches!(
            result,
            Err(ObserverV1SerializationError::ResourceLimitExceeded)
        ));
    }

    #[test]
    fn response_allocation_peaks_cover_writer_frame_and_jni_capacities() {
        let peaks = accounted_response_allocation_peaks(1_000, 0).unwrap();

        assert_eq!(
            peaks,
            ResponseAllocationPeaks {
                body_writer_capacity_bytes: 2_000,
                serialization_peak_bytes: 5_000,
                framing_peak_bytes: 3_004,
                jni_delivery_peak_bytes: 6_257,
            }
        );
        assert_eq!(peaks.peak_live_bytes(), 6_257);
        assert_eq!(
            accounted_response_allocation_peaks(MAX_OBSERVER_V1_RESPONSE_BODY_BYTES, 0),
            Some(ResponseAllocationPeaks {
                body_writer_capacity_bytes: MAX_OBSERVER_V1_RESPONSE_BODY_BYTES,
                serialization_peak_bytes: 100_663_296,
                framing_peak_bytes: 67_108_868,
                jni_delivery_peak_bytes: 167_772_417,
            })
        );
        assert_eq!(accounted_response_allocation_peaks(usize::MAX, 0), None);
        assert_eq!(accounted_response_allocation_peaks(1_000, 1_001), None);
    }

    #[test]
    fn response_allocation_peaks_bound_modified_utf8_expansion() {
        let peaks = accounted_response_allocation_peaks(1_000, 500).unwrap();

        assert_eq!(peaks.body_writer_capacity_bytes, 2_000);
        assert_eq!(peaks.serialization_peak_bytes, 5_000);
        assert_eq!(peaks.jni_delivery_peak_bytes, 6_757);
    }

    #[test]
    fn response_allocation_peaks_cover_the_stress_observation() {
        let peaks = accounted_response_allocation_peaks(20_842_914, 3_525_000).unwrap();

        assert_eq!(peaks.serialization_peak_bytes, 87_951_778);
        assert_eq!(peaks.framing_peak_bytes, 54_397_350);
        assert_eq!(peaks.jni_delivery_peak_bytes, 120_451_345);
    }

    #[test]
    fn response_allocation_peaks_cover_the_refined_stress_estimate() {
        let peaks = accounted_response_allocation_peaks(23_700_624, 3_675_000).unwrap();

        assert_eq!(
            peaks,
            ResponseAllocationPeaks {
                body_writer_capacity_bytes: 33_554_432,
                serialization_peak_bytes: 90_809_488,
                framing_peak_bytes: 57_255_060,
                jni_delivery_peak_bytes: 132_032_185,
            }
        );
    }

    #[test]
    fn retained_history_job_count_accepts_511_and_512_and_rejects_513() {
        for (count, accepted) in [(511, true), (512, true), (513, false)] {
            let details = (1..=count).map(completed_refresh_job).collect::<Vec<_>>();
            let result = super::serialize_retained_library_refresh_history_v1_bounded(
                &details,
                10,
                20,
                super::MAX_OBSERVER_V1_RETAINED_JOBS,
                super::MAX_OBSERVER_V1_RESPONSE_BODY_BYTES,
                &ObserverCancellationHandle::new(),
            );
            assert_eq!(result.is_ok(), accepted, "retained history count {count}");
            if !accepted {
                assert!(matches!(
                    result,
                    Err(ObserverV1SerializationError::ResourceLimitExceeded)
                ));
            }
        }
    }

    #[test]
    fn response_frame_stops_when_request_deadline_expires_mid_copy() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation
            .set_request_deadline(std::time::Instant::now() + std::time::Duration::from_secs(5));
        let body = vec![b'x'; 128 * 1024 + 1];
        let mut copied_chunks = 0;

        let result = super::frame_observer_message_v1_bounded_with_checkpoint(
            &body,
            body.len() + 4,
            &cancellation,
            || {
                copied_chunks += 1;
                if copied_chunks == 1 {
                    cancellation.set_request_deadline(
                        std::time::Instant::now() - std::time::Duration::from_millis(1),
                    );
                }
            },
        );

        assert!(matches!(
            result,
            Err(ObserverV1SerializationError::Cancelled)
        ));
        assert_eq!(copied_chunks, 1);
    }

    #[test]
    fn bounded_serializer_stops_when_cancelled() {
        let cancellation = ObserverCancellationHandle::new();
        cancellation.cancel().expect("request cancellation");

        let result = serialize_observer_result_v1_cancellable(&"x", 3, &cancellation);

        assert!(matches!(
            result,
            Err(ObserverV1SerializationError::Cancelled)
        ));
    }

    #[test]
    fn bounded_serializer_observes_cancellation_after_writing_a_prefix() {
        struct CancelAfterPrefix<'a> {
            cancellation: &'a ObserverCancellationHandle,
        }

        impl serde::Serialize for CancelAfterPrefix<'_> {
            fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
            where
                S: serde::Serializer,
            {
                let mut sequence = serializer.serialize_seq(Some(2))?;
                sequence.serialize_element(&"prefix".repeat(256))?;
                self.cancellation
                    .cancel()
                    .expect("request cancellation during serialization");
                sequence.serialize_element(&"suffix".repeat(256))?;
                sequence.end()
            }
        }

        let cancellation = ObserverCancellationHandle::new();
        let result = serialize_observer_result_v1_cancellable(
            &CancelAfterPrefix {
                cancellation: &cancellation,
            },
            4_096,
            &cancellation,
        );

        assert!(matches!(
            result,
            Err(ObserverV1SerializationError::Cancelled)
        ));
    }

    #[test]
    fn bounded_writer_grows_amortized_without_changing_bytes_or_limit() {
        let expected: Vec<u8> = (0..65_536).map(|index| (index % 251) as u8).collect();
        let mut writer = BoundedJsonWriter::new(expected.len(), None);
        let mut capacity_changes = 0;
        let mut previous_capacity = writer.bytes.capacity();

        for byte in &expected {
            writer
                .write_all(std::slice::from_ref(byte))
                .expect("write one byte");
            let capacity = writer.bytes.capacity();
            if capacity != previous_capacity {
                capacity_changes += 1;
                previous_capacity = capacity;
            }
            assert!(capacity <= expected.len());
        }

        assert_eq!(writer.bytes, expected);
        assert!(
            capacity_changes < 32,
            "capacity changed {capacity_changes} times"
        );
    }

    #[test]
    fn bounded_writer_reports_length_overflow_and_reservation_failure() {
        assert!(checked_json_length(usize::MAX, 1).is_err());

        let mut writer = BoundedJsonWriter::new(usize::MAX, None);
        assert!(writer.try_reserve_capacity(usize::MAX).is_err());
    }

    #[test]
    fn request_membership_prior_id_count_is_bounded_below_at_and_above_limit() {
        let cancellation = ObserverCancellationHandle::new();
        for (count, accepted) in [(255, true), (256, true), (257, false)] {
            let prior_ids = (1..=count)
                .map(|id| format!("{id:032x}"))
                .collect::<Vec<_>>();
            let result = serialize_observer_request_v1_bounded(
                ObserverV1RequestMetadata {
                    request_id: "00000000000000000000000000000001",
                    connection_id: "00000000000000000000000000000002",
                    attempt_id: "00000000000000000000000000000003",
                    remaining_budget_ms: 1,
                },
                ObserverV1RequestOperation::AllActiveLibraryMembership {
                    prior_game_ids: &prior_ids,
                },
                usize::MAX,
                &cancellation,
            );
            assert_eq!(result.is_ok(), accepted, "prior-ID count {count}");
            if let Ok(body) = result {
                assert!(body.len() <= 16_384);
            }
        }
    }

    #[test]
    fn request_serializer_rejects_duplicate_and_invalid_job_ids() {
        let cancellation = ObserverCancellationHandle::new();
        let prior_ids = vec!["00000000000000000000000000000004".to_owned(); 2];
        let duplicate = serialize_observer_request_v1_bounded(
            ObserverV1RequestMetadata {
                request_id: "00000000000000000000000000000001",
                connection_id: "00000000000000000000000000000002",
                attempt_id: "00000000000000000000000000000003",
                remaining_budget_ms: 1,
            },
            ObserverV1RequestOperation::AllActiveLibraryMembership {
                prior_game_ids: &prior_ids,
            },
            16_384,
            &cancellation,
        );
        assert!(matches!(
            duplicate,
            Err(ObserverV1SerializationError::InvalidRequestMetadata)
        ));

        let invalid_job_id = serialize_observer_request_v1_bounded(
            ObserverV1RequestMetadata {
                request_id: "00000000000000000000000000000001",
                connection_id: "00000000000000000000000000000002",
                attempt_id: "00000000000000000000000000000003",
                remaining_budget_ms: 1,
            },
            ObserverV1RequestOperation::GetJob {
                job_run_id: "not-a-canonical-id",
            },
            16_384,
            &cancellation,
        );
        assert!(matches!(
            invalid_job_id,
            Err(ObserverV1SerializationError::InvalidRequestMetadata)
        ));
    }

    #[test]
    fn request_frame_accepts_exact_limit_and_rejects_one_byte_over() {
        let cancellation = ObserverCancellationHandle::new();
        let body = vec![b'x'; 16_384];
        let framed = frame_observer_request_v1_bounded(&body, &cancellation)
            .expect("request body at the candidate limit fits");
        assert_eq!(framed.len(), 16_388);
        assert_eq!(&framed[..4], &(16_384_u32.to_be_bytes()));

        let too_large = vec![b'x'; 16_385];
        assert!(matches!(
            frame_observer_request_v1_bounded(&too_large, &cancellation),
            Err(ObserverV1SerializationError::ResourceLimitExceeded)
        ));
    }

    #[test]
    fn frame_length_checks_candidate_boundary_and_integer_overflow() {
        assert_eq!(
            checked_frame_lengths(33_554_432, 33_554_436)
                .expect("response frame at candidate limit fits"),
            (33_554_432, 33_554_436)
        );
        assert!(matches!(
            checked_frame_lengths(33_554_433, 33_554_436),
            Err(ObserverV1SerializationError::ResourceLimitExceeded)
        ));
        assert!(matches!(
            checked_frame_lengths(usize::MAX, usize::MAX),
            Err(ObserverV1SerializationError::FrameTooLarge)
        ));
    }

    #[test]
    fn failure_envelope_remains_complete_with_candidate_body_cap() {
        let cancellation = ObserverCancellationHandle::new();
        let response = serialize_observer_failure_response_v1_bounded(
            ObserverV1FailureResponseMetadata {
                request_id: "00000000000000000000000000000001",
                connection_id: "00000000000000000000000000000002",
                attempt_id: "00000000000000000000000000000003",
                code: ObserverV1FailureCode::ResourceLimitExceeded,
                stage: ObserverV1FailureStage::Validate,
                application_error: None,
            },
            usize::MAX,
            &cancellation,
        )
        .expect("typed failure envelope is small and complete");
        let value: serde_json::Value = serde_json::from_slice(&response).expect("valid JSON");
        assert_eq!(value["outcome"]["kind"], "Failure");
        assert_eq!(value["outcome"]["code"], "ResourceLimitExceeded");
    }

    #[test]
    fn get_job_serializer_covers_all_four_authoritative_detail_variants() {
        let cancellation = ObserverCancellationHandle::new();
        let game_id =
            GameId::try_from("00000000000000000000000000000021").expect("canonical Game ID");
        let job_run_id =
            JobRunId::try_from("00000000000000000000000000000011").expect("canonical job ID");
        let cases = [
            (
                "library_scan",
                OperationDetail::LibraryScan(LibraryScanJobDetail::new(
                    Vec::new(),
                    Vec::new(),
                    Vec::new(),
                    Vec::new(),
                    ScanProgressFacts::default(),
                    None,
                    None,
                )),
                "LibraryScan",
            ),
            (
                "library_refresh",
                OperationDetail::LibraryRefresh(LibraryRefreshJobDetail::new(
                    LibraryRefreshTrigger::Manual,
                    RefreshMode::EligibleOnly,
                    Vec::new(),
                    refresh_progress(),
                    None,
                    None,
                )),
                "LibraryRefresh",
            ),
            (
                "game_refresh",
                OperationDetail::GameRefresh(GameRefreshJobDetail::new(
                    vec![game_id],
                    RefreshMode::EligibleOnly,
                    refresh_progress(),
                    None,
                    None,
                )),
                "GameRefresh",
            ),
            (
                "library_resolution_refresh",
                OperationDetail::LibraryResolutionRefresh(LibraryResolutionRefreshJobDetail::new(
                    job_run_id,
                    1,
                    refresh_progress(),
                    None,
                    None,
                )),
                "LibraryResolutionRefresh",
            ),
        ];

        for (operation_type, detail, expected_kind) in cases {
            let job = completed_job(operation_type, detail);
            let bytes = super::serialize_job_detail_v1_bounded(&job, 16_384, &cancellation)
                .expect("complete GetJob variant fits the response cap");
            let value: serde_json::Value = serde_json::from_slice(&bytes).expect("valid JSON");
            assert_eq!(
                value["operationDetail"]["kind"], expected_kind,
                "operation type {operation_type}"
            );
        }
    }

    #[test]
    fn bounded_serializer_preserves_json_bytes_and_rejects_partial_result() {
        let result: Vec<String> = (0..2_048).map(|index| format!("game-{index:04}")).collect();
        let expected = serde_json::to_vec(&result).expect("encode reference JSON");

        assert_eq!(
            serialize_observer_result_v1(&result, expected.len()).expect("result fits exact limit"),
            expected
        );
        assert!(matches!(
            serialize_observer_result_v1(&result, expected.len() - 1),
            Err(ObserverV1SerializationError::ResourceLimitExceeded)
        ));
    }
}
