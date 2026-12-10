//! Bounded observer reads over the application's shared SQLite executor.
//!
//! This module provides the bounded production ObserverV1 queries and their
//! isolated measurement fixture support. Production builds compile only the
//! query surface; fixture generation and measurement controls stay disabled.

use std::collections::HashSet;
use std::fmt::Debug;
use std::fmt::Write as _;
#[cfg(any(
    feature = "observer-measurement",
    feature = "observer-v1",
    feature = "test-support"
))]
use std::sync::Arc;
#[cfg(any(test, feature = "observer-measurement"))]
use std::sync::Mutex;
#[cfg(feature = "observer-measurement")]
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;
#[cfg(any(test, feature = "observer-measurement"))]
use std::time::Instant;

use argus_application::{
    ApplicationPortError, GameDetail, GetGameResult, LibraryScope, LibrarySort, ListGamesQuery,
    LogicalContentUnitOfWork, LogicalLibraryQueries, OperationContext,
};
#[cfg(feature = "observer-measurement")]
use argus_application::{
    JobRunRepository, JobRunState, LibraryRefreshTrigger, LibraryRootId,
    LibraryScanAdmissionContextRepository, LibraryScanInvocationKind, LibraryScanTargetKind,
    LibraryScanTargetRepository, NewLibraryScanAdmissionContext, NewLibraryScanTarget, NewScanRun,
    RefreshMode, RootLocator, ScanRunRepository, UnitOfWork, UnitOfWorkFactory,
};
use argus_domain::{GameId, GameLifecycle};
use serde::Serialize;
use serde_json::{Value, json};

#[cfg(feature = "observer-measurement")]
use super::ObserverMeasurementPhase;
use super::errors::SqliteExecutorError;
use super::executor::ObserverRequestPermit;
use super::jobs::{
    observer_job_detail_resource_usage, read_job_detail,
    read_retained_history_snapshot_resource_bounded, with_deferred_read_snapshot,
};
use super::observer_v1::{
    ObserverV1SerializationError, serialize_job_detail_v1_bounded,
    serialize_observer_result_v1_cancellable, serialize_readiness_result_v1_bounded,
    serialize_retained_library_refresh_history_v1_bounded,
};
use super::{ObserverCancellationHandle, SqliteDatabaseExecutor, SqliteOperationError};

const READINESS_REQUEST_TIMEOUT: Duration = Duration::from_secs(5);
const JOB_DETAIL_REQUEST_TIMEOUT: Duration = Duration::from_secs(2);
const HISTORY_REQUEST_TIMEOUT: Duration = Duration::from_secs(2);
const MEMBERSHIP_REQUEST_TIMEOUT: Duration = Duration::from_secs(90);

const MAX_OBSERVER_V1_REQUEST_BODY_BYTES: usize = 16_384;
const MAX_OBSERVER_V1_RESPONSE_BODY_BYTES: usize = 33_554_432;
const MEMBERSHIP_FIXED_RESPONSE_BYTES: usize = 1_024;
const MEMBERSHIP_GAME_FIXED_RESPONSE_BYTES: usize = 216;
const MEMBERSHIP_IDENTITY_FIXED_RESPONSE_BYTES: usize = 181;
// The wire names are closed enum values. Their maximum UTF-8 length is checked
// against the enum projections in `identity_label_limits_cover_the_closed_wire_names`.
const GAME_ID_CANONICAL_TEXT_BYTES: usize = 36;
const MAX_IDENTITY_LABEL_BYTES: usize = 32;
const IDENTITY_DIGEST_HEX_BYTES: usize = 64;
const HASH_SET_RAW_SLOTS_PER_ITEM_BOUND: usize = 3;
const HASH_SET_CONTROL_GROUP_BYTES: usize = 16;
const MAX_OBSERVER_V1_RETAINED_JOBS: usize = 512;
const MAX_OBSERVER_V1_MEMBERSHIP_GAMES: usize = 25_000;
const MAX_OBSERVER_V1_PRIOR_LOOKUPS: usize = 256;
const MAX_OBSERVER_V1_MEMBERSHIP_PAGE_SIZE: u32 = 128;
const MAX_OBSERVER_V1_MEMBERSHIP_PAGE_PROJECTION_BYTES: usize = 1_048_576;
const MAX_OBSERVER_V1_IDENTITIES_PER_GAME: usize = 16;
const MAX_OBSERVER_V1_IDENTITIES_TOTAL: usize = 75_000;
const MAX_OBSERVER_V1_CONTENT_ROWS_PER_GAME: usize = 16;
const MAX_OBSERVER_V1_CONTENT_ROWS_TOTAL: usize = 100_000;
const MAX_OBSERVER_V1_METADATA_ITEMS_PER_GAME: usize = 16;
const MAX_OBSERVER_V1_METADATA_ITEMS_TOTAL: usize = 100_000;
const MAX_OBSERVER_V1_ARTWORK_PER_GAME: usize = 9;
const MAX_OBSERVER_V1_ARTWORK_TOTAL: usize = 225_000;
const MAX_OBSERVER_V1_PROVENANCE_MEMBERS_PER_GAME: usize = 32;
const MAX_OBSERVER_V1_PROVENANCE_MEMBERS_TOTAL: usize = 200_000;
const MAX_OBSERVER_V1_SOURCES_PER_GAME: usize = 16;
const MAX_OBSERVER_V1_SOURCES_TOTAL: usize = 100_000;
const MAX_OBSERVER_V1_SCAN_RUNS_PER_JOB: usize = 16;
const MAX_OBSERVER_V1_SCAN_RUNS_TOTAL: usize = 8_192;
const MAX_OBSERVER_V1_ROOTS_PER_JOB: usize = 16;
const MAX_OBSERVER_V1_ROOTS_TOTAL: usize = 8_192;
const MAX_OBSERVER_V1_EXCLUSIONS_PER_JOB: usize = 16;
const MAX_OBSERVER_V1_EXCLUSIONS_TOTAL: usize = 8_192;
const MAX_OBSERVER_V1_ISSUES_PER_JOB: usize = 128;
const MAX_OBSERVER_V1_ISSUES_TOTAL: usize = 65_536;
const MAX_OBSERVER_V1_RETRY_ENDPOINTS_PER_JOB: usize = 2;
const MAX_OBSERVER_V1_GAME_REFRESH_IDS: usize = 25_000;
const MAX_OBSERVER_V1_GAME_REFRESH_ID_BYTES: usize = 824_999;
const MAX_OBSERVER_V1_SCALAR_FIELD_BYTES: usize = 4_096;
const MAX_OBSERVER_V1_SCALAR_PARENT_BYTES: usize = 16_384;
const MAX_OBSERVER_V1_SCALAR_TOTAL_BYTES: usize = 16_777_216;
// 32 safe-context fields × (256 UTF-8 value bytes + 64 bytes for the field
// name, JSON syntax, and separators) bounds the largest encoded context.
const MAX_OBSERVER_V1_ERROR_CONTEXT_BYTES: usize = 10_240;
const MAX_OBSERVER_V1_NESTED_PARENT_BYTES: usize = 65_536;
const MAX_OBSERVER_V1_NESTED_TOTAL_BYTES: usize = 16_777_216;
const MAX_OBSERVER_V1_METADATA_CONTAINER_PER_GAME_BYTES: usize = 65_536;
const MAX_OBSERVER_V1_METADATA_CONTAINER_TOTAL_BYTES: usize = 16_777_216;
const MAX_OBSERVER_V1_OBSERVER_ALLOCATION_BYTES: usize = 134_217_728;

const fn candidate_limit(value: usize, maximum: usize) -> usize {
    if value > maximum { maximum } else { value }
}

const fn candidate_page_limit(value: u32, maximum: u32) -> u32 {
    if value > maximum { maximum } else { value }
}

#[cfg(test)]
#[derive(Clone, Copy, Debug, Default)]
struct FullMembershipPhaseDiagnostics {
    page_enumeration_ns: u64,
    page_query_count: u64,
    resource_preflight_ns: u64,
    resource_preflight_execution_unit_count: u64,
    resource_preflight_max_unit_ns: u64,
    resource_preflight_max_batch_games: usize,
    active_identity_response_bytes: usize,
    active_identity_scheme_storage_bytes: usize,
    active_identity_dto_allocation_bytes: usize,
    active_identity_index_allocation_bytes: usize,
    active_membership_assembly_peak_bytes: usize,
    prior_detail_response_bytes: usize,
    active_projection_peak_bytes: usize,
    prior_projection_peak_bytes: usize,
    prior_lookup_allocation_bytes: usize,
    prior_lookup_assembly_peak_bytes: usize,
    estimated_response_bytes: usize,
    estimated_response_frame_bytes: usize,
    response_serialization_peak_bytes: usize,
    result_serialization_peak_bytes: usize,
    response_framing_peak_bytes: usize,
    jni_dynamic_unicode_bytes_upper_bound: usize,
    jni_delivery_peak_bytes: usize,
    accounted_observer_allocation_bytes: usize,
    detail_retrieval_ns: u64,
    detail_read_count: u64,
    prior_id_resolution_ns: u64,
    prior_id_query_count: u64,
    membership_assembly_ns: u64,
    membership_assembly_count: u64,
    prior_result_assembly_ns: u64,
    prior_result_assembly_count: u64,
    result_json_serialization_ns: u64,
}

#[cfg(test)]
static FULL_MEMBERSHIP_PHASE_DIAGNOSTICS: Mutex<Option<FullMembershipPhaseDiagnostics>> =
    Mutex::new(None);

#[cfg(feature = "observer-measurement")]
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ObserverMeasurementResourceEstimate {
    pub response_bytes: usize,
    pub accounted_allocation_bytes: usize,
}

#[cfg(feature = "observer-measurement")]
static LAST_OBSERVER_MEASUREMENT_RESOURCE_ESTIMATE: Mutex<
    Option<ObserverMeasurementResourceEstimate>,
> = Mutex::new(None);

#[cfg(feature = "observer-measurement")]
fn clear_observer_measurement_resource_estimate() {
    *LAST_OBSERVER_MEASUREMENT_RESOURCE_ESTIMATE
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner) = None;
}

#[cfg(feature = "observer-measurement")]
fn publish_observer_measurement_resource_estimate(estimate: ObserverMeasurementResourceEstimate) {
    *LAST_OBSERVER_MEASUREMENT_RESOURCE_ESTIMATE
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(estimate);
}

/// Returns and clears the last complete membership admission estimate.
#[cfg(feature = "observer-measurement")]
#[doc(hidden)]
pub fn take_observer_measurement_resource_estimate() -> Option<ObserverMeasurementResourceEstimate>
{
    LAST_OBSERVER_MEASUREMENT_RESOURCE_ESTIMATE
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
        .take()
}

#[cfg(test)]
fn elapsed_diagnostic_ns(started: Instant) -> u64 {
    u64::try_from(started.elapsed().as_nanos()).unwrap_or(u64::MAX)
}

#[cfg(test)]
fn publish_full_membership_diagnostics(diagnostics: FullMembershipPhaseDiagnostics) {
    *FULL_MEMBERSHIP_PHASE_DIAGNOSTICS
        .lock()
        .expect("full membership diagnostics lock") = Some(diagnostics);
}

/// Caps retained events while leaving room for the stress trace with 16-Game batches.
#[cfg(test)]
const MAX_FULL_MEMBERSHIP_UNIT_DIAGNOSTICS: usize = 2_200;

#[cfg(test)]
const MAX_MEMBER_DETAIL_UNIT_SAMPLES: usize = 8;

#[cfg(test)]
#[derive(Clone, Copy, Debug)]
struct FullMembershipExecutionUnitDescriptor {
    kind: &'static str,
    ordinal: usize,
    cardinality: usize,
    sql_statement_identity: &'static str,
}

#[cfg(test)]
#[derive(Clone, Debug)]
struct FullMembershipExecutionUnitDiagnostic {
    sequence: usize,
    kind: &'static str,
    ordinal: usize,
    cardinality: usize,
    sql_statement_identity: &'static str,
    dispatched_after_ns: u64,
    queue_wait_ns: Option<u64>,
    worker_execution_ns: Option<u64>,
    snapshot_acquisition_ns: Option<u64>,
    callback_work_ns: Option<u64>,
    snapshot_cleanup_ns: Option<u64>,
    executor_cleanup_ns: Option<u64>,
    sqlite_progress_callbacks: Option<u64>,
    outcome: &'static str,
    error: Option<String>,
}

#[cfg(test)]
#[derive(Clone, Debug)]
struct FullMembershipExecutionUnitAggregate {
    kind: &'static str,
    dispatched: usize,
    terminal: usize,
    succeeded: usize,
    failed: usize,
    queue_wait_total_ns: u64,
    queue_wait_max_ns: u64,
    worker_execution_total_ns: u64,
    worker_execution_max_ns: u64,
    snapshot_acquisition_max_ns: u64,
    sqlite_progress_callbacks_total: u64,
    sqlite_progress_callbacks_max: u64,
    callback_work_total_ns: u64,
    callback_work_max_ns: u64,
    snapshot_cleanup_total_ns: u64,
    snapshot_cleanup_max_ns: u64,
    executor_cleanup_total_ns: u64,
    executor_cleanup_max_ns: u64,
    last_failure: Option<String>,
}

#[cfg(test)]
impl FullMembershipExecutionUnitAggregate {
    fn empty(kind: &'static str) -> Self {
        Self {
            kind,
            dispatched: 0,
            terminal: 0,
            succeeded: 0,
            failed: 0,
            queue_wait_total_ns: 0,
            queue_wait_max_ns: 0,
            worker_execution_total_ns: 0,
            worker_execution_max_ns: 0,
            snapshot_acquisition_max_ns: 0,
            sqlite_progress_callbacks_total: 0,
            sqlite_progress_callbacks_max: 0,
            callback_work_total_ns: 0,
            callback_work_max_ns: 0,
            snapshot_cleanup_total_ns: 0,
            snapshot_cleanup_max_ns: 0,
            executor_cleanup_total_ns: 0,
            executor_cleanup_max_ns: 0,
            last_failure: None,
        }
    }
}

#[cfg(test)]
struct FullMembershipExecutionUnitCapture {
    started_at: Option<Instant>,
    next_sequence: usize,
    dropped_events: usize,
    aggregates: Vec<FullMembershipExecutionUnitAggregate>,
    events: Vec<Arc<Mutex<FullMembershipExecutionUnitDiagnostic>>>,
}

#[cfg(test)]
static FULL_MEMBERSHIP_EXECUTION_UNIT_CAPTURE: Mutex<FullMembershipExecutionUnitCapture> =
    Mutex::new(FullMembershipExecutionUnitCapture {
        started_at: None,
        next_sequence: 0,
        dropped_events: 0,
        aggregates: Vec::new(),
        events: Vec::new(),
    });

#[cfg(test)]
fn begin_full_membership_execution_unit_capture() {
    let mut capture = FULL_MEMBERSHIP_EXECUTION_UNIT_CAPTURE
        .lock()
        .expect("full membership execution-unit capture lock");
    capture.started_at = Some(Instant::now());
    capture.next_sequence = 0;
    capture.dropped_events = 0;
    capture.aggregates = vec![
        FullMembershipExecutionUnitAggregate::empty("initial_membership_page"),
        FullMembershipExecutionUnitAggregate::empty("subsequent_membership_page"),
        FullMembershipExecutionUnitAggregate::empty("view_verification"),
        FullMembershipExecutionUnitAggregate::empty("resource_preflight_batch"),
        FullMembershipExecutionUnitAggregate::empty("member_detail"),
        FullMembershipExecutionUnitAggregate::empty("prior_id_lookup"),
    ];
    capture.events.clear();
}

#[cfg(test)]
fn begin_full_membership_execution_unit(
    descriptor: FullMembershipExecutionUnitDescriptor,
) -> Option<Arc<Mutex<FullMembershipExecutionUnitDiagnostic>>> {
    let mut capture = FULL_MEMBERSHIP_EXECUTION_UNIT_CAPTURE.lock().ok()?;
    let started_at = capture.started_at?;
    let sequence = capture.next_sequence;
    capture.next_sequence = capture.next_sequence.saturating_add(1);
    if let Some(aggregate) = capture
        .aggregates
        .iter_mut()
        .find(|aggregate| aggregate.kind == descriptor.kind)
    {
        aggregate.dispatched = aggregate.dispatched.saturating_add(1);
    }

    let event = Arc::new(Mutex::new(FullMembershipExecutionUnitDiagnostic {
        sequence,
        kind: descriptor.kind,
        ordinal: descriptor.ordinal,
        cardinality: descriptor.cardinality,
        sql_statement_identity: descriptor.sql_statement_identity,
        dispatched_after_ns: diagnostic_interval_ns(started_at, Instant::now()),
        queue_wait_ns: None,
        worker_execution_ns: None,
        snapshot_acquisition_ns: None,
        callback_work_ns: None,
        snapshot_cleanup_ns: None,
        executor_cleanup_ns: None,
        sqlite_progress_callbacks: None,
        outcome: "dispatched",
        error: None,
    }));
    let retain_detail_sample = descriptor.kind != "member_detail"
        || capture
            .aggregates
            .iter()
            .find(|aggregate| aggregate.kind == descriptor.kind)
            .is_some_and(|aggregate| aggregate.dispatched <= MAX_MEMBER_DETAIL_UNIT_SAMPLES);
    if !retain_detail_sample {
        return Some(event);
    }
    if capture.events.len() >= MAX_FULL_MEMBERSHIP_UNIT_DIAGNOSTICS {
        capture.dropped_events = capture.dropped_events.saturating_add(1);
        return Some(event);
    }
    capture.events.push(Arc::clone(&event));
    Some(event)
}

#[cfg(test)]
fn finish_full_membership_execution_unit(
    event: &Arc<Mutex<FullMembershipExecutionUnitDiagnostic>>,
) {
    let Some(event_snapshot) = event.lock().ok().map(|event| event.clone()) else {
        return;
    };
    let Ok(mut capture) = FULL_MEMBERSHIP_EXECUTION_UNIT_CAPTURE.lock() else {
        return;
    };
    if let Some(aggregate) = capture
        .aggregates
        .iter_mut()
        .find(|aggregate| aggregate.kind == event_snapshot.kind)
    {
        aggregate.terminal = aggregate.terminal.saturating_add(1);
        if event_snapshot.outcome == "success" {
            aggregate.succeeded = aggregate.succeeded.saturating_add(1);
        } else if event_snapshot.outcome == "failure" {
            aggregate.failed = aggregate.failed.saturating_add(1);
            aggregate.last_failure = event_snapshot.error.clone();
        }
        if let Some(value) = event_snapshot.queue_wait_ns {
            aggregate.queue_wait_total_ns = aggregate.queue_wait_total_ns.saturating_add(value);
            aggregate.queue_wait_max_ns = aggregate.queue_wait_max_ns.max(value);
        }
        if let Some(value) = event_snapshot.worker_execution_ns {
            aggregate.worker_execution_total_ns =
                aggregate.worker_execution_total_ns.saturating_add(value);
            aggregate.worker_execution_max_ns = aggregate.worker_execution_max_ns.max(value);
        }
        if let Some(value) = event_snapshot.snapshot_acquisition_ns {
            aggregate.snapshot_acquisition_max_ns =
                aggregate.snapshot_acquisition_max_ns.max(value);
        }
        if let Some(value) = event_snapshot.sqlite_progress_callbacks {
            aggregate.sqlite_progress_callbacks_total = aggregate
                .sqlite_progress_callbacks_total
                .saturating_add(value);
            aggregate.sqlite_progress_callbacks_max =
                aggregate.sqlite_progress_callbacks_max.max(value);
        }
        if let Some(value) = event_snapshot.callback_work_ns {
            aggregate.callback_work_total_ns =
                aggregate.callback_work_total_ns.saturating_add(value);
            aggregate.callback_work_max_ns = aggregate.callback_work_max_ns.max(value);
        }
        if let Some(value) = event_snapshot.snapshot_cleanup_ns {
            aggregate.snapshot_cleanup_total_ns =
                aggregate.snapshot_cleanup_total_ns.saturating_add(value);
            aggregate.snapshot_cleanup_max_ns = aggregate.snapshot_cleanup_max_ns.max(value);
        }
        if let Some(value) = event_snapshot.executor_cleanup_ns {
            aggregate.executor_cleanup_total_ns =
                aggregate.executor_cleanup_total_ns.saturating_add(value);
            aggregate.executor_cleanup_max_ns = aggregate.executor_cleanup_max_ns.max(value);
        }
    }
    if event_snapshot.outcome == "failure"
        && !capture
            .events
            .iter()
            .any(|stored| Arc::ptr_eq(stored, event))
        && capture.events.len() < MAX_FULL_MEMBERSHIP_UNIT_DIAGNOSTICS
    {
        capture.events.push(Arc::clone(event));
    }
}

#[cfg(test)]
fn take_full_membership_execution_unit_capture() -> (
    u64,
    usize,
    Vec<FullMembershipExecutionUnitAggregate>,
    Vec<FullMembershipExecutionUnitDiagnostic>,
) {
    let mut capture = FULL_MEMBERSHIP_EXECUTION_UNIT_CAPTURE
        .lock()
        .expect("full membership execution-unit capture lock");
    let elapsed_ns = capture
        .started_at
        .take()
        .map(|started_at| diagnostic_interval_ns(started_at, Instant::now()))
        .unwrap_or_default();
    let dropped_events = capture.dropped_events;
    let aggregates = std::mem::take(&mut capture.aggregates);
    let mut events: Vec<FullMembershipExecutionUnitDiagnostic> =
        std::mem::take(&mut capture.events)
            .into_iter()
            .filter_map(|event| event.lock().ok().map(|event| event.clone()))
            .collect();
    events.sort_by_key(|event| event.sequence);
    (elapsed_ns, dropped_events, aggregates, events)
}

#[cfg(test)]
fn full_membership_execution_unit_trace_json(
    profile_id: &str,
    elapsed_ns: u64,
    dropped_events: usize,
    aggregates: &[FullMembershipExecutionUnitAggregate],
    events: &[FullMembershipExecutionUnitDiagnostic],
) -> serde_json::Value {
    let aggregate_records = aggregates
        .iter()
        .map(|aggregate| {
            serde_json::json!({
                "kind": aggregate.kind,
                "dispatched": aggregate.dispatched,
                "terminal": aggregate.terminal,
                "succeeded": aggregate.succeeded,
                "failed": aggregate.failed,
                "queueWaitTotalNs": aggregate.queue_wait_total_ns,
                "queueWaitMaxNs": aggregate.queue_wait_max_ns,
                "workerExecutionTotalNs": aggregate.worker_execution_total_ns,
                "workerExecutionMaxNs": aggregate.worker_execution_max_ns,
                "snapshotAcquisitionMaxNs": aggregate.snapshot_acquisition_max_ns,
                "callbackWorkTotalNs": aggregate.callback_work_total_ns,
                "callbackWorkMaxNs": aggregate.callback_work_max_ns,
                "snapshotCleanupTotalNs": aggregate.snapshot_cleanup_total_ns,
                "snapshotCleanupMaxNs": aggregate.snapshot_cleanup_max_ns,
                "executorCleanupTotalNs": aggregate.executor_cleanup_total_ns,
                "executorCleanupMaxNs": aggregate.executor_cleanup_max_ns,
                "lastFailure": aggregate.last_failure,
            })
        })
        .collect::<Vec<_>>();
    let event_records = events
        .iter()
        .map(|event| {
            serde_json::json!({
                "sequence": event.sequence,
                "kind": event.kind,
                "ordinal": event.ordinal,
                "cardinality": event.cardinality,
                "sqlStatementIdentity": event.sql_statement_identity,
                "dispatchedAfterNs": event.dispatched_after_ns,
                "queueWaitNs": event.queue_wait_ns,
                "workerExecutionNs": event.worker_execution_ns,
                "snapshotAcquisitionNs": event.snapshot_acquisition_ns,
                "callbackWorkNs": event.callback_work_ns,
                "snapshotCleanupNs": event.snapshot_cleanup_ns,
                "executorCleanupNs": event.executor_cleanup_ns,
                "sqliteProgressCallbacks": event.sqlite_progress_callbacks,
                "outcome": event.outcome,
                "error": event.error,
            })
        })
        .collect::<Vec<_>>();
    serde_json::json!({
        "schemaVersion": 1,
        "profileId": profile_id,
        "captureElapsedNs": elapsed_ns,
        "eventCapacity": MAX_FULL_MEMBERSHIP_UNIT_DIAGNOSTICS,
        "detailEventSampleLimit": MAX_MEMBER_DETAIL_UNIT_SAMPLES,
        "droppedNonDetailEvents": dropped_events,
        "detailUnitsAreAggregated": true,
        "sqliteProgressCallbackIntervalVmSteps": 1_000,
        "aggregates": aggregate_records,
        "events": event_records,
    })
}

#[cfg(test)]
fn diagnostic_interval_ns(started_at: Instant, finished_at: Instant) -> u64 {
    u64::try_from(finished_at.saturating_duration_since(started_at).as_nanos()).unwrap_or(u64::MAX)
}

#[cfg(test)]
mod full_membership_execution_unit_diagnostics_tests {
    use super::*;

    #[test]
    fn capture_is_bounded_and_aggregates_terminal_outcomes() {
        begin_full_membership_execution_unit_capture();
        for ordinal in 0..(MAX_MEMBER_DETAIL_UNIT_SAMPLES + 3) {
            let event =
                begin_full_membership_execution_unit(FullMembershipExecutionUnitDescriptor {
                    kind: "member_detail",
                    ordinal,
                    cardinality: 1,
                    sql_statement_identity: "membership.member_detail.v2",
                })
                .expect("capture is enabled");
            if let Ok(mut event) = event.lock() {
                event.outcome = "success";
                event.worker_execution_ns = Some(ordinal as u64 + 1);
            }
            finish_full_membership_execution_unit(&event);
        }

        let failure = begin_full_membership_execution_unit(FullMembershipExecutionUnitDescriptor {
            kind: "resource_preflight_batch",
            ordinal: 7,
            cardinality: 128,
            sql_statement_identity: "membership.resource_preflight_batch.v2",
        })
        .expect("capture is enabled");
        if let Ok(mut event) = failure.lock() {
            event.outcome = "failure";
            event.error = Some("ResourceLimitExceeded".to_owned());
        }
        finish_full_membership_execution_unit(&failure);

        let (_, dropped, aggregates, events) = take_full_membership_execution_unit_capture();
        let detail = aggregates
            .iter()
            .find(|aggregate| aggregate.kind == "member_detail")
            .expect("member-detail aggregate is present");
        assert_eq!(detail.dispatched, MAX_MEMBER_DETAIL_UNIT_SAMPLES + 3);
        assert_eq!(detail.terminal, detail.dispatched);
        assert_eq!(detail.succeeded, detail.dispatched);
        assert_eq!(
            events
                .iter()
                .filter(|event| event.kind == "member_detail")
                .count(),
            8
        );
        assert!(events.iter().any(|event| {
            event.kind == "resource_preflight_batch"
                && event.outcome == "failure"
                && event.error.as_deref() == Some("ResourceLimitExceeded")
        }));
        assert_eq!(dropped, 0);

        begin_full_membership_execution_unit_capture();
        for ordinal in 0..(MAX_FULL_MEMBERSHIP_UNIT_DIAGNOSTICS + 5) {
            let event =
                begin_full_membership_execution_unit(FullMembershipExecutionUnitDescriptor {
                    kind: "view_verification",
                    ordinal,
                    cardinality: 128,
                    sql_statement_identity: "membership.view_verification.v2",
                })
                .expect("capture is enabled");
            if let Ok(mut event) = event.lock() {
                event.outcome = "success";
            }
            finish_full_membership_execution_unit(&event);
        }

        let (_, dropped, aggregates, events) = take_full_membership_execution_unit_capture();
        let verification = aggregates
            .iter()
            .find(|aggregate| aggregate.kind == "view_verification")
            .expect("view-verification aggregate is present");
        assert_eq!(
            verification.dispatched,
            MAX_FULL_MEMBERSHIP_UNIT_DIAGNOSTICS + 5
        );
        assert_eq!(verification.terminal, verification.dispatched);
        assert_eq!(events.len(), MAX_FULL_MEMBERSHIP_UNIT_DIAGNOSTICS);
        assert_eq!(dropped, 5);
    }
}

/// Candidate limits supplied by the measurement harness for one build.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ObserverV1ResourceLimits {
    pub(super) max_response_bytes: usize,
    pub(super) max_retained_job_count: usize,
    pub(super) max_membership_game_count: usize,
    pub(super) max_prior_lookup_count: usize,
    pub(super) membership_page_size: u32,
    pub(super) max_request_body_bytes: usize,
    pub(super) max_request_frame_bytes: usize,
    pub(super) max_response_frame_bytes: usize,
    pub(super) max_identities_per_game: usize,
    pub(super) max_identities_total: usize,
    pub(super) max_content_rows_per_game: usize,
    pub(super) max_content_rows_total: usize,
    pub(super) max_metadata_items_per_game: usize,
    pub(super) max_metadata_items_total: usize,
    pub(super) max_artwork_per_game: usize,
    pub(super) max_artwork_total: usize,
    pub(super) max_provenance_members_per_game: usize,
    pub(super) max_provenance_members_total: usize,
    pub(super) max_sources_per_game: usize,
    pub(super) max_sources_total: usize,
    pub(super) max_scan_runs_per_job: usize,
    pub(super) max_scan_runs_total: usize,
    pub(super) max_roots_per_job: usize,
    pub(super) max_roots_total: usize,
    pub(super) max_exclusions_per_job: usize,
    pub(super) max_exclusions_total: usize,
    pub(super) max_issues_per_job: usize,
    pub(super) max_issues_total: usize,
    pub(super) max_retry_endpoints_per_job: usize,
    pub(super) max_game_refresh_ids: usize,
    pub(super) max_game_refresh_id_bytes: usize,
    pub(super) max_scalar_field_bytes: usize,
    pub(super) max_scalar_parent_bytes: usize,
    pub(super) max_scalar_total_bytes: usize,
    pub(super) max_error_context_bytes: usize,
    pub(super) max_nested_parent_bytes: usize,
    pub(super) max_nested_total_bytes: usize,
    pub(super) max_metadata_container_per_game_bytes: usize,
    pub(super) max_metadata_container_total_bytes: usize,
    pub(super) max_accounted_allocation_bytes: usize,
}

impl ObserverV1ResourceLimits {
    /// Creates a resource envelope that cannot exceed adopted ObserverV1 limits.
    pub const fn new(
        max_response_bytes: usize,
        max_retained_job_count: usize,
        max_membership_game_count: usize,
        max_prior_lookup_count: usize,
        membership_page_size: u32,
    ) -> Self {
        let response_limit = if max_response_bytes > MAX_OBSERVER_V1_RESPONSE_BODY_BYTES {
            MAX_OBSERVER_V1_RESPONSE_BODY_BYTES
        } else {
            max_response_bytes
        };
        Self {
            max_response_bytes: response_limit,
            max_retained_job_count: candidate_limit(
                max_retained_job_count,
                MAX_OBSERVER_V1_RETAINED_JOBS,
            ),
            max_membership_game_count: candidate_limit(
                max_membership_game_count,
                MAX_OBSERVER_V1_MEMBERSHIP_GAMES,
            ),
            max_prior_lookup_count: candidate_limit(
                max_prior_lookup_count,
                MAX_OBSERVER_V1_PRIOR_LOOKUPS,
            ),
            membership_page_size: candidate_page_limit(
                membership_page_size,
                MAX_OBSERVER_V1_MEMBERSHIP_PAGE_SIZE,
            ),
            max_request_body_bytes: MAX_OBSERVER_V1_REQUEST_BODY_BYTES,
            max_request_frame_bytes: MAX_OBSERVER_V1_REQUEST_BODY_BYTES + 4,
            max_response_frame_bytes: response_limit.saturating_add(4),
            max_identities_per_game: MAX_OBSERVER_V1_IDENTITIES_PER_GAME,
            max_identities_total: MAX_OBSERVER_V1_IDENTITIES_TOTAL,
            max_content_rows_per_game: MAX_OBSERVER_V1_CONTENT_ROWS_PER_GAME,
            max_content_rows_total: MAX_OBSERVER_V1_CONTENT_ROWS_TOTAL,
            max_metadata_items_per_game: MAX_OBSERVER_V1_METADATA_ITEMS_PER_GAME,
            max_metadata_items_total: MAX_OBSERVER_V1_METADATA_ITEMS_TOTAL,
            max_artwork_per_game: MAX_OBSERVER_V1_ARTWORK_PER_GAME,
            max_artwork_total: MAX_OBSERVER_V1_ARTWORK_TOTAL,
            max_provenance_members_per_game: MAX_OBSERVER_V1_PROVENANCE_MEMBERS_PER_GAME,
            max_provenance_members_total: MAX_OBSERVER_V1_PROVENANCE_MEMBERS_TOTAL,
            max_sources_per_game: MAX_OBSERVER_V1_SOURCES_PER_GAME,
            max_sources_total: MAX_OBSERVER_V1_SOURCES_TOTAL,
            max_scan_runs_per_job: MAX_OBSERVER_V1_SCAN_RUNS_PER_JOB,
            max_scan_runs_total: MAX_OBSERVER_V1_SCAN_RUNS_TOTAL,
            max_roots_per_job: MAX_OBSERVER_V1_ROOTS_PER_JOB,
            max_roots_total: MAX_OBSERVER_V1_ROOTS_TOTAL,
            max_exclusions_per_job: MAX_OBSERVER_V1_EXCLUSIONS_PER_JOB,
            max_exclusions_total: MAX_OBSERVER_V1_EXCLUSIONS_TOTAL,
            max_issues_per_job: MAX_OBSERVER_V1_ISSUES_PER_JOB,
            max_issues_total: MAX_OBSERVER_V1_ISSUES_TOTAL,
            max_retry_endpoints_per_job: MAX_OBSERVER_V1_RETRY_ENDPOINTS_PER_JOB,
            max_game_refresh_ids: MAX_OBSERVER_V1_GAME_REFRESH_IDS,
            max_game_refresh_id_bytes: MAX_OBSERVER_V1_GAME_REFRESH_ID_BYTES,
            max_scalar_field_bytes: MAX_OBSERVER_V1_SCALAR_FIELD_BYTES,
            max_scalar_parent_bytes: MAX_OBSERVER_V1_SCALAR_PARENT_BYTES,
            max_scalar_total_bytes: MAX_OBSERVER_V1_SCALAR_TOTAL_BYTES,
            max_error_context_bytes: MAX_OBSERVER_V1_ERROR_CONTEXT_BYTES,
            max_nested_parent_bytes: MAX_OBSERVER_V1_NESTED_PARENT_BYTES,
            max_nested_total_bytes: MAX_OBSERVER_V1_NESTED_TOTAL_BYTES,
            max_metadata_container_per_game_bytes:
                MAX_OBSERVER_V1_METADATA_CONTAINER_PER_GAME_BYTES,
            max_metadata_container_total_bytes: MAX_OBSERVER_V1_METADATA_CONTAINER_TOTAL_BYTES,
            max_accounted_allocation_bytes: MAX_OBSERVER_V1_OBSERVER_ALLOCATION_BYTES,
        }
    }

    /// Returns the adopted ObserverV1 resource envelope.
    pub const fn production() -> Self {
        Self::new(
            MAX_OBSERVER_V1_RESPONSE_BODY_BYTES,
            MAX_OBSERVER_V1_RETAINED_JOBS,
            MAX_OBSERVER_V1_MEMBERSHIP_GAMES,
            MAX_OBSERVER_V1_PRIOR_LOOKUPS,
            MAX_OBSERVER_V1_MEMBERSHIP_PAGE_SIZE,
        )
    }

    /// Returns the production envelope used by retained measurement fixtures.
    #[cfg(feature = "observer-measurement")]
    pub const fn candidate() -> Self {
        Self::production()
    }

    /// Lowers one limit for a closed measurement-only boundary case.
    #[cfg(feature = "observer-measurement")]
    #[doc(hidden)]
    pub fn with_measurement_response_limit(mut self, limit: usize) -> Self {
        self.max_response_bytes = limit.min(MAX_OBSERVER_V1_RESPONSE_BODY_BYTES);
        self.max_response_frame_bytes = self.max_response_bytes.saturating_add(4);
        self
    }

    /// Lowers the accounted-allocation cap for a closed measurement-only case.
    #[cfg(feature = "observer-measurement")]
    #[doc(hidden)]
    pub fn with_measurement_allocation_limit(mut self, limit: usize) -> Self {
        self.max_accounted_allocation_bytes = limit.min(MAX_OBSERVER_V1_OBSERVER_ALLOCATION_BYTES);
        self
    }
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
struct GameScopeResourceUsage {
    game_count: usize,
    content_total: usize,
    content_per_game: usize,
    identity_total: usize,
    identity_per_game: usize,
    identity_scheme_bytes_total: usize,
    identity_scheme_json_bytes_total: usize,
    identity_scheme_bytes_per_game: usize,
    provenance_total: usize,
    provenance_per_game: usize,
    source_total: usize,
    source_per_game: usize,
    developers_total: usize,
    developers_per_game: usize,
    publishers_total: usize,
    publishers_per_game: usize,
    genres_total: usize,
    genres_per_game: usize,
    languages_total: usize,
    languages_per_game: usize,
    artwork_total: usize,
    artwork_per_game: usize,
    metadata_container_total_bytes: usize,
    metadata_container_per_game_bytes: usize,
    scalar_total_bytes: usize,
    scalar_per_game_bytes: usize,
    scalar_field_bytes: usize,
    nested_total_bytes: usize,
    nested_per_game_bytes: usize,
    allocation_bytes: usize,
    projection_peak_bytes: usize,
    response_bytes: usize,
}

impl GameScopeResourceUsage {
    fn within_game_limits(self, limits: ObserverV1ResourceLimits) -> bool {
        self.content_per_game <= limits.max_content_rows_per_game
            && self.identity_per_game <= limits.max_identities_per_game
            && self.provenance_per_game <= limits.max_provenance_members_per_game
            && self.source_per_game <= limits.max_sources_per_game
            && self.developers_per_game <= limits.max_metadata_items_per_game
            && self.publishers_per_game <= limits.max_metadata_items_per_game
            && self.genres_per_game <= limits.max_metadata_items_per_game
            && self.languages_per_game <= limits.max_metadata_items_per_game
            && self.artwork_per_game <= limits.max_artwork_per_game
            && self.metadata_container_per_game_bytes
                <= limits.max_metadata_container_per_game_bytes
            && self.nested_per_game_bytes <= limits.max_nested_parent_bytes
            && self.scalar_per_game_bytes <= limits.max_scalar_parent_bytes
            && self.scalar_field_bytes <= limits.max_scalar_field_bytes
    }

    fn within_membership_aggregate_limits(self, limits: ObserverV1ResourceLimits) -> bool {
        self.content_total <= limits.max_content_rows_total
            && self.identity_total <= limits.max_identities_total
            && self.provenance_total <= limits.max_provenance_members_total
            && self.source_total <= limits.max_sources_total
            && self.developers_total <= limits.max_metadata_items_total
            && self.publishers_total <= limits.max_metadata_items_total
            && self.genres_total <= limits.max_metadata_items_total
            && self.languages_total <= limits.max_metadata_items_total
            && self.artwork_total <= limits.max_artwork_total
            && self.metadata_container_total_bytes <= limits.max_metadata_container_total_bytes
            && self.within_game_limits(limits)
    }

    fn within_prior_detail_aggregate_limits(self, limits: ObserverV1ResourceLimits) -> bool {
        self.within_membership_aggregate_limits(limits)
            && self.scalar_total_bytes <= limits.max_scalar_total_bytes
            && self.nested_total_bytes <= limits.max_nested_total_bytes
    }

    fn within_membership_limits(self, limits: ObserverV1ResourceLimits) -> bool {
        self.game_count <= limits.max_membership_game_count
            && self.within_membership_aggregate_limits(limits)
    }
}

/// Reads counts and UTF-8 byte lengths before a V2 detail query allocates its
/// nested vectors and strings. Detail work rechecks each Game's resource
/// usage, while the view revision is fenced across membership pages.
#[derive(Clone, Copy)]
enum ResourceSourceJoinOrder {
    RequestScopeFirst,
    #[cfg(test)]
    Reference,
}

fn build_game_scope_resource_usage_query(
    scope_sql: &str,
    source_join_order: ResourceSourceJoinOrder,
) -> String {
    let source_scalar_join = match source_join_order {
        ResourceSourceJoinOrder::RequestScopeFirst => {
            // SQLite preserves CROSS JOIN order, so these lookups start from the request scope.
            r#"FROM scope s
            CROSS JOIN game_membership gm
            CROSS JOIN game_content_source gcs
            CROSS JOIN source_entry se
            CROSS JOIN library_root lr
            CROSS JOIN library_source sr
            WHERE gm.game_id = s.game_id
              AND gm.is_current = 1
              AND gcs.game_content_id = gm.game_content_id
              AND gcs.is_current = 1
              AND se.source_entry_id = gcs.source_entry_id
              AND lr.library_root_id = se.library_root_id
              AND sr.library_source_id = lr.library_source_id
            GROUP BY gm.game_id"#
        }
        #[cfg(test)]
        ResourceSourceJoinOrder::Reference => {
            r#"FROM game_membership gm
            JOIN scope s ON s.game_id = gm.game_id
            JOIN game_content_source gcs
              ON gcs.game_content_id = gm.game_content_id AND gcs.is_current = 1
            JOIN source_entry se ON se.source_entry_id = gcs.source_entry_id
            JOIN library_root lr ON lr.library_root_id = se.library_root_id
            JOIN library_source sr ON sr.library_source_id = lr.library_source_id
            WHERE gm.is_current = 1 GROUP BY gm.game_id"#
        }
    };
    format!(
        r#"
        WITH RECURSIVE scope(game_id) AS ({scope_sql}),
        metadata_list_storage(game_id, list_kind, encoded_value) AS (
            SELECT metadata.game_id, 'developers', metadata.developers
            FROM resolved_metadata metadata JOIN scope s ON s.game_id = metadata.game_id
            UNION ALL
            SELECT metadata.game_id, 'publishers', metadata.publishers
            FROM resolved_metadata metadata JOIN scope s ON s.game_id = metadata.game_id
            UNION ALL
            SELECT metadata.game_id, 'genres', metadata.genres
            FROM resolved_metadata metadata JOIN scope s ON s.game_id = metadata.game_id
            UNION ALL
            SELECT metadata.game_id, 'languages', metadata.languages
            FROM resolved_metadata metadata JOIN scope s ON s.game_id = metadata.game_id
        ),
        metadata_list_normalized(game_id, list_kind, encoded_value) AS (
            SELECT game_id, list_kind, ltrim(encoded_value, '|')
            FROM metadata_list_storage
            WHERE encoded_value <> ''
              AND length(CAST(encoded_value AS BLOB)) <= 65_536
        ),
        -- Stop at the first over-limit count; the recursive scan never follows
        -- an arbitrarily large stored list after it has enough evidence to reject it.
        metadata_list_parts(game_id, list_kind, remaining, item_bytes, ordinal) AS (
            SELECT game_id, list_kind,
                   CASE WHEN instr(encoded_value, '|') = 0 THEN ''
                        ELSE ltrim(substr(encoded_value, instr(encoded_value, '|') + 1), '|') END,
                   length(CAST(CASE WHEN instr(encoded_value, '|') = 0 THEN encoded_value
                                    ELSE substr(encoded_value, 1, instr(encoded_value, '|') - 1)
                               END AS BLOB)),
                   1
            FROM metadata_list_normalized
            WHERE encoded_value <> ''
            UNION ALL
            SELECT game_id, list_kind,
                   CASE WHEN instr(remaining, '|') = 0 THEN ''
                        ELSE ltrim(substr(remaining, instr(remaining, '|') + 1), '|') END,
                   length(CAST(CASE WHEN instr(remaining, '|') = 0 THEN remaining
                                    ELSE substr(remaining, 1, instr(remaining, '|') - 1)
                               END AS BLOB)),
                   ordinal + 1
            FROM metadata_list_parts
            WHERE remaining <> '' AND ordinal < 17
        ),
        metadata_list_stats AS (
            SELECT game_id,
                   SUM(CASE WHEN list_kind = 'developers' AND item_bytes > 0 THEN 1 ELSE 0 END)
                     AS developers_count,
                   SUM(CASE WHEN list_kind = 'publishers' AND item_bytes > 0 THEN 1 ELSE 0 END)
                     AS publishers_count,
                   SUM(CASE WHEN list_kind = 'genres' AND item_bytes > 0 THEN 1 ELSE 0 END)
                     AS genres_count,
                   SUM(CASE WHEN list_kind = 'languages' AND item_bytes > 0 THEN 1 ELSE 0 END)
                     AS languages_count,
                   SUM(item_bytes) AS scalar_bytes,
                   MAX(item_bytes) AS max_field_bytes
            FROM metadata_list_parts GROUP BY game_id
        ),
        metadata_provenance_stats AS (
            SELECT metadata.game_id,
                   CASE
                       WHEN length(CAST(metadata.field_provenance AS BLOB)) > 65_536 THEN 33
                       WHEN json_valid(metadata.field_provenance) IS NOT 1
                           THEN -9223372036854775807
                       WHEN json_type(metadata.field_provenance) IS NOT 'array'
                           THEN -9223372036854775807
                       WHEN json_array_length(metadata.field_provenance) > 32 THEN 33
                       WHEN SUM(CASE
                           WHEN member.type IS NOT NULL AND member.type <> 'object' THEN 1
                           ELSE 0
                       END) > 0 THEN -9223372036854775807
                       ELSE json_array_length(metadata.field_provenance)
                   END AS item_count,
                   length(CAST(metadata.field_provenance AS BLOB)) AS container_bytes,
                   COALESCE(SUM(
                       COALESCE(length(CAST(json_extract(
                           CASE WHEN member.type = 'object' THEN member.value ELSE '{{}}' END,
                           '$.field') AS BLOB)), 0)
                     + COALESCE(length(CAST(json_extract(
                           CASE WHEN member.type = 'object' THEN member.value ELSE '{{}}' END,
                           '$.provider_id') AS BLOB)), 0)
                     + COALESCE(length(CAST(json_extract(
                           CASE WHEN member.type = 'object' THEN member.value ELSE '{{}}' END,
                           '$.external_game_id') AS BLOB)), 0)
                     + COALESCE(length(CAST(json_extract(
                           CASE WHEN member.type = 'object' THEN member.value ELSE '{{}}' END,
                           '$.source') AS BLOB)), 0)
                   ), 0) AS scalar_bytes,
                   COALESCE(MAX(MAX(
                       COALESCE(length(CAST(json_extract(
                           CASE WHEN member.type = 'object' THEN member.value ELSE '{{}}' END,
                           '$.field') AS BLOB)), 0),
                       COALESCE(length(CAST(json_extract(
                           CASE WHEN member.type = 'object' THEN member.value ELSE '{{}}' END,
                           '$.provider_id') AS BLOB)), 0),
                       COALESCE(length(CAST(json_extract(
                           CASE WHEN member.type = 'object' THEN member.value ELSE '{{}}' END,
                           '$.external_game_id') AS BLOB)), 0),
                       COALESCE(length(CAST(json_extract(
                           CASE WHEN member.type = 'object' THEN member.value ELSE '{{}}' END,
                           '$.source') AS BLOB)), 0)
                   )), 0) AS max_field_bytes
            FROM resolved_metadata metadata
            JOIN scope s ON s.game_id = metadata.game_id
            LEFT JOIN json_each(
                CASE
                    WHEN length(CAST(metadata.field_provenance AS BLOB)) > 65_536 THEN '[]'
                    WHEN json_valid(metadata.field_provenance) IS NOT 1 THEN '[]'
                    WHEN json_type(metadata.field_provenance) IS NOT 'array' THEN '[]'
                    WHEN json_array_length(metadata.field_provenance) > 32 THEN '[]'
                    ELSE metadata.field_provenance
                END
            ) AS member
            GROUP BY metadata.game_id
        ),
        metadata_container_stats AS (
            SELECT game_id, SUM(container_bytes) AS total_bytes, MAX(container_bytes) AS max_bytes
            FROM (
                SELECT game_id, SUM(length(CAST(encoded_value AS BLOB))) AS container_bytes
                FROM metadata_list_storage GROUP BY game_id
                UNION ALL
                SELECT game_id, container_bytes FROM metadata_provenance_stats
            )
            GROUP BY game_id
        ),
        provenance_counts AS (
            SELECT game_id, SUM(item_count) AS item_count
            FROM (
                SELECT gm.game_id, COUNT(*) AS item_count
                FROM game_membership gm
                JOIN scope s ON s.game_id = gm.game_id
                JOIN content_identity ci ON ci.game_content_id = gm.game_content_id
                JOIN content_identity_provenance p
                  ON p.content_identity_id = ci.content_identity_id AND p.identity_is_current = 1
                WHERE gm.is_current = 1 AND ci.is_current = 1
                GROUP BY gm.game_id
                UNION ALL
                SELECT game_id, item_count FROM metadata_provenance_stats
            )
            GROUP BY game_id
        ),
        artwork_counts AS (
            SELECT artwork.game_id, COUNT(*) AS item_count
            FROM resolved_artwork artwork JOIN scope s ON s.game_id = artwork.game_id
            GROUP BY artwork.game_id
        ),
        metadata_content_counts AS (
            SELECT game_id, developers_count, publishers_count, genres_count, languages_count,
                   scalar_bytes, max_field_bytes
            FROM metadata_list_stats
        ),
        content_counts AS (
            SELECT gm.game_id, COUNT(DISTINCT gm.game_content_id) AS item_count
            FROM game_membership gm JOIN scope s ON s.game_id = gm.game_id
            WHERE gm.is_current = 1 GROUP BY gm.game_id
        ),
        identity_counts AS (
            SELECT gm.game_id, COUNT(DISTINCT ci.content_identity_id) AS item_count,
                   -- The quoted form matches the wire serializer; the raw count is
                   -- kept for allocation accounting and scalar field limits.
                   COALESCE(SUM(length(CAST(ci.scheme_id AS BLOB))), 0) AS scheme_bytes,
                   COALESCE(SUM(length(CAST(json_quote(ci.scheme_id) AS BLOB))), 0)
                       AS scheme_json_bytes
            FROM game_membership gm
            JOIN scope s ON s.game_id = gm.game_id
            JOIN content_identity ci ON ci.game_content_id = gm.game_content_id
            WHERE gm.is_current = 1 AND ci.is_current = 1 GROUP BY gm.game_id
        ),
        source_counts AS (
            SELECT gm.game_id, COUNT(*) AS item_count
            FROM game_membership gm
            JOIN scope s ON s.game_id = gm.game_id
            JOIN game_content_source gcs
              ON gcs.game_content_id = gm.game_content_id AND gcs.is_current = 1
            WHERE gm.is_current = 1 GROUP BY gm.game_id
        ),
        scalar_rows(game_id, byte_count, field_bytes) AS (
            SELECT g.game_id,
                   COALESCE(length(CAST(g.game_id AS BLOB)), 0)
                     + COALESCE(length(CAST(g.platform_id AS BLOB)), 0)
                     + COALESCE(length(CAST(g.lifecycle_state AS BLOB)), 0)
                     + COALESCE(length(CAST(g.hydration_state AS BLOB)), 0)
                     + COALESCE(length(CAST(g.fallback_title AS BLOB)), 0)
                     + COALESCE(length(CAST(glr.availability_state AS BLOB)), 0),
                   MAX(COALESCE(length(CAST(g.game_id AS BLOB)), 0),
                       COALESCE(length(CAST(g.platform_id AS BLOB)), 0),
                       COALESCE(length(CAST(g.lifecycle_state AS BLOB)), 0),
                       COALESCE(length(CAST(g.hydration_state AS BLOB)), 0),
                       COALESCE(length(CAST(g.fallback_title AS BLOB)), 0),
                       COALESCE(length(CAST(glr.availability_state AS BLOB)), 0))
            FROM scope s JOIN game g ON g.game_id = s.game_id
            LEFT JOIN game_library_row glr ON glr.game_id = g.game_id
            GROUP BY g.game_id
            UNION ALL
            SELECT gm.game_id,
                   SUM(COALESCE(length(CAST(gm.game_content_id AS BLOB)), 0)
                     + COALESCE(length(CAST(gm.relationship AS BLOB)), 0)
                     + COALESCE(length(CAST(gm.grouping_basis AS BLOB)), 0)),
                   MAX(MAX(COALESCE(length(CAST(gm.game_content_id AS BLOB)), 0),
                           COALESCE(length(CAST(gm.relationship AS BLOB)), 0),
                           COALESCE(length(CAST(gm.grouping_basis AS BLOB)), 0)))
            FROM game_membership gm JOIN scope s ON s.game_id = gm.game_id
            WHERE gm.is_current = 1 GROUP BY gm.game_id
            UNION ALL
            SELECT gm.game_id,
                   SUM(COALESCE(length(CAST(gc.platform_id AS BLOB)), 0)
                     + COALESCE(length(CAST(gc.content_type AS BLOB)), 0)
                     + COALESCE(length(CAST(gc.presence_state AS BLOB)), 0)
                     + COALESCE(length(CAST(gc.identification_state AS BLOB)), 0)),
                   MAX(MAX(COALESCE(length(CAST(gc.platform_id AS BLOB)), 0),
                           COALESCE(length(CAST(gc.content_type AS BLOB)), 0),
                           COALESCE(length(CAST(gc.presence_state AS BLOB)), 0),
                           COALESCE(length(CAST(gc.identification_state AS BLOB)), 0)))
            FROM game_membership gm
            JOIN scope s ON s.game_id = gm.game_id
            JOIN game_content gc ON gc.game_content_id = gm.game_content_id
            WHERE gm.is_current = 1 GROUP BY gm.game_id
            UNION ALL
            SELECT gm.game_id,
                   SUM(COALESCE(length(CAST(ci.scheme_id AS BLOB)), 0)
                     + COALESCE(length(CAST(ci.identity_value AS BLOB)), 0)
                     + COALESCE(length(CAST(ci.proving_source_entry_id AS BLOB)), 0)
                     + COALESCE(length(CAST(ci.proving_association_key AS BLOB)), 0)
                     + COALESCE(length(CAST(ci.proving_source_fingerprint AS BLOB)), 0)
                     + COALESCE(length(CAST(ci.proving_derived_fingerprint AS BLOB)), 0)
                     + COALESCE(length(CAST(ci.proving_scan_run_id AS BLOB)), 0)),
                   MAX(MAX(COALESCE(length(CAST(ci.scheme_id AS BLOB)), 0),
                           COALESCE(length(CAST(ci.identity_value AS BLOB)), 0),
                           COALESCE(length(CAST(ci.proving_source_entry_id AS BLOB)), 0),
                           COALESCE(length(CAST(ci.proving_association_key AS BLOB)), 0),
                           COALESCE(length(CAST(ci.proving_source_fingerprint AS BLOB)), 0),
                           COALESCE(length(CAST(ci.proving_derived_fingerprint AS BLOB)), 0),
                           COALESCE(length(CAST(ci.proving_scan_run_id AS BLOB)), 0)))
            FROM game_membership gm
            JOIN scope s ON s.game_id = gm.game_id
            JOIN content_identity ci ON ci.game_content_id = gm.game_content_id AND ci.is_current = 1
            WHERE gm.is_current = 1 GROUP BY gm.game_id
            UNION ALL
            SELECT gm.game_id,
                   SUM(COALESCE(length(CAST(p.role AS BLOB)), 0)
                     + COALESCE(length(CAST(p.association_key AS BLOB)), 0)
                     + COALESCE(length(CAST(p.source_entry_id AS BLOB)), 0)
                     + COALESCE(length(CAST(p.source_fingerprint AS BLOB)), 0)
                     + COALESCE(length(CAST(p.derived_fingerprint AS BLOB)), 0)
                     + COALESCE(length(CAST(p.last_observed_scan_id AS BLOB)), 0)),
                   MAX(MAX(COALESCE(length(CAST(p.role AS BLOB)), 0),
                           COALESCE(length(CAST(p.association_key AS BLOB)), 0),
                           COALESCE(length(CAST(p.source_entry_id AS BLOB)), 0),
                           COALESCE(length(CAST(p.source_fingerprint AS BLOB)), 0),
                           COALESCE(length(CAST(p.derived_fingerprint AS BLOB)), 0),
                           COALESCE(length(CAST(p.last_observed_scan_id AS BLOB)), 0)))
            FROM game_membership gm
            JOIN scope s ON s.game_id = gm.game_id
            JOIN content_identity ci ON ci.game_content_id = gm.game_content_id AND ci.is_current = 1
            JOIN content_identity_provenance p
              ON p.content_identity_id = ci.content_identity_id AND p.identity_is_current = 1
            WHERE gm.is_current = 1 GROUP BY gm.game_id
            UNION ALL
            SELECT gm.game_id,
                   SUM(COALESCE(length(CAST(gcs.source_entry_id AS BLOB)), 0)
                     + COALESCE(length(CAST(sr.library_source_id AS BLOB)), 0)
                     + COALESCE(length(CAST(sr.display_name AS BLOB)), 0)
                     + COALESCE(length(CAST(lr.library_root_id AS BLOB)), 0)
                     + COALESCE(length(CAST(lr.display_name AS BLOB)), 0)
                     + COALESCE(length(CAST(lr.safe_location_presentation AS BLOB)), 0)),
                   MAX(MAX(COALESCE(length(CAST(gcs.source_entry_id AS BLOB)), 0),
                           COALESCE(length(CAST(sr.library_source_id AS BLOB)), 0),
                           COALESCE(length(CAST(sr.display_name AS BLOB)), 0),
                           COALESCE(length(CAST(lr.library_root_id AS BLOB)), 0),
                           COALESCE(length(CAST(lr.display_name AS BLOB)), 0),
                           COALESCE(length(CAST(lr.safe_location_presentation AS BLOB)), 0)))
            {source_scalar_join}
            UNION ALL
            SELECT metadata.game_id,
                   COALESCE(length(CAST(metadata.display_title AS BLOB)), 0)
                     + COALESCE(length(CAST(metadata.sort_title AS BLOB)), 0)
                     + COALESCE(length(CAST(metadata.description AS BLOB)), 0)
                     + COALESCE(length(CAST(metadata.release_date AS BLOB)), 0)
                     + COALESCE(length(CAST(metadata.presentation_region AS BLOB)), 0)
                     + COALESCE(length(CAST(metadata.resolved_at AS BLOB)), 0),
                   MAX(COALESCE(length(CAST(metadata.display_title AS BLOB)), 0),
                       COALESCE(length(CAST(metadata.sort_title AS BLOB)), 0),
                       COALESCE(length(CAST(metadata.description AS BLOB)), 0),
                       COALESCE(length(CAST(metadata.release_date AS BLOB)), 0),
                       COALESCE(length(CAST(metadata.presentation_region AS BLOB)), 0),
                       COALESCE(length(CAST(metadata.resolved_at AS BLOB)), 0))
            FROM resolved_metadata metadata JOIN scope s ON s.game_id = metadata.game_id
            UNION ALL
            SELECT game_id, scalar_bytes, max_field_bytes FROM metadata_list_stats
            UNION ALL
            SELECT game_id, scalar_bytes, max_field_bytes FROM metadata_provenance_stats
            UNION ALL
            SELECT artwork.game_id,
                   SUM(COALESCE(length(CAST(artwork.artwork_type AS BLOB)), 0)
                     + COALESCE(length(CAST(artwork.reference_id AS BLOB)), 0)
                     + COALESCE(length(CAST(artwork.asset_id AS BLOB)), 0)
                     + COALESCE(length(CAST(artwork.selection_reason AS BLOB)), 0)
                     + COALESCE(length(CAST(artwork.resolved_at AS BLOB)), 0)),
                   MAX(MAX(COALESCE(length(CAST(artwork.artwork_type AS BLOB)), 0),
                           COALESCE(length(CAST(artwork.reference_id AS BLOB)), 0),
                           COALESCE(length(CAST(artwork.asset_id AS BLOB)), 0),
                           COALESCE(length(CAST(artwork.selection_reason AS BLOB)), 0),
                           COALESCE(length(CAST(artwork.resolved_at AS BLOB)), 0)))
            FROM resolved_artwork artwork JOIN scope s ON s.game_id = artwork.game_id
            GROUP BY artwork.game_id
        ), scalar_stats AS (
            SELECT game_id, SUM(byte_count) AS scalar_bytes, MAX(field_bytes) AS max_field_bytes
            FROM scalar_rows GROUP BY game_id
        ), per_game AS (
            SELECT s.game_id,
                   COALESCE(c.item_count, 0) AS content_count,
                   COALESCE(i.item_count, 0) AS identity_count,
                   COALESCE(i.scheme_bytes, 0) AS identity_scheme_bytes,
                   COALESCE(p.item_count, 0) AS provenance_count,
                   COALESCE(src.item_count, 0) AS source_count,
                   COALESCE(meta.developers_count, 0) AS developers_count,
                   COALESCE(meta.publishers_count, 0) AS publishers_count,
                   COALESCE(meta.genres_count, 0) AS genres_count,
                   COALESCE(meta.languages_count, 0) AS languages_count,
                   COALESCE(art.item_count, 0) AS artwork_count,
                   COALESCE(container.total_bytes, 0) AS metadata_container_bytes,
                   COALESCE(container.max_bytes, 0) AS metadata_container_max_bytes,
                   COALESCE(ss.scalar_bytes, 0) AS scalar_bytes,
                   COALESCE(ss.max_field_bytes, 0) AS max_field_bytes,
                   512 + COALESCE(ss.scalar_bytes, 0) * 6
                     + COALESCE(c.item_count, 0) * 512
                     + COALESCE(i.item_count, 0) * 256
                     + COALESCE(p.item_count, 0) * 384
                     + COALESCE(src.item_count, 0) * 512
                     + (COALESCE(meta.developers_count, 0)
                       + COALESCE(meta.publishers_count, 0)
                       + COALESCE(meta.genres_count, 0)
                       + COALESCE(meta.languages_count, 0)) * 96
                     + COALESCE(art.item_count, 0) * 320
                     + COALESCE(container.total_bytes, 0) * 2 AS nested_bytes,
                   COALESCE(ss.scalar_bytes, 0) * 4
                     + COALESCE(c.item_count, 0) * 384
                     + COALESCE(i.item_count, 0) * 256
                     + COALESCE(p.item_count, 0) * 256
                     + COALESCE(src.item_count, 0) * 384
                     + (COALESCE(meta.developers_count, 0)
                       + COALESCE(meta.publishers_count, 0)
                       + COALESCE(meta.genres_count, 0)
                       + COALESCE(meta.languages_count, 0)) * 128
                     + COALESCE(art.item_count, 0) * 256
                     + COALESCE(container.total_bytes, 0) * 4
                     + 1024 AS allocation_bytes,
                   128 + COALESCE(ss.scalar_bytes, 0) * 6
                     + COALESCE(c.item_count, 0) * 64
                     + COALESCE(i.item_count, 0) * 192
                     + COALESCE(p.item_count, 0) * 128
                     + COALESCE(src.item_count, 0) * 96
                     + (COALESCE(meta.developers_count, 0)
                       + COALESCE(meta.publishers_count, 0)
                       + COALESCE(meta.genres_count, 0)
                       + COALESCE(meta.languages_count, 0)) * 64
                     + COALESCE(art.item_count, 0) * 256 AS response_bytes,
                   COALESCE(i.scheme_json_bytes, 0) AS identity_scheme_json_bytes
            FROM scope s
            LEFT JOIN content_counts c ON c.game_id = s.game_id
            LEFT JOIN identity_counts i ON i.game_id = s.game_id
            LEFT JOIN provenance_counts p ON p.game_id = s.game_id
            LEFT JOIN source_counts src ON src.game_id = s.game_id
            LEFT JOIN metadata_content_counts meta ON meta.game_id = s.game_id
            LEFT JOIN artwork_counts art ON art.game_id = s.game_id
            LEFT JOIN metadata_container_stats container ON container.game_id = s.game_id
            LEFT JOIN scalar_stats ss ON ss.game_id = s.game_id
        )
        SELECT COUNT(*),
               COALESCE(SUM(content_count), 0), COALESCE(MAX(content_count), 0),
               COALESCE(SUM(identity_count), 0), COALESCE(MAX(identity_count), 0),
               COALESCE(SUM(identity_scheme_bytes), 0), COALESCE(MAX(identity_scheme_bytes), 0),
               COALESCE(SUM(provenance_count), 0), COALESCE(MAX(provenance_count), 0),
               COALESCE(SUM(source_count), 0), COALESCE(MAX(source_count), 0),
               COALESCE(SUM(developers_count), 0), COALESCE(MAX(developers_count), 0),
               COALESCE(SUM(publishers_count), 0), COALESCE(MAX(publishers_count), 0),
               COALESCE(SUM(genres_count), 0), COALESCE(MAX(genres_count), 0),
               COALESCE(SUM(languages_count), 0), COALESCE(MAX(languages_count), 0),
               COALESCE(SUM(artwork_count), 0), COALESCE(MAX(artwork_count), 0),
               COALESCE(SUM(metadata_container_bytes), 0),
               COALESCE(MAX(metadata_container_max_bytes), 0),
               COALESCE(SUM(scalar_bytes), 0), COALESCE(MAX(scalar_bytes), 0),
               COALESCE(MAX(max_field_bytes), 0),
               COALESCE(SUM(nested_bytes), 0), COALESCE(MAX(nested_bytes), 0),
               COALESCE(SUM(allocation_bytes), 0), COALESCE(MAX(allocation_bytes), 0),
               COALESCE(SUM(response_bytes), 0),
               COALESCE(SUM(identity_scheme_json_bytes), 0)
        FROM per_game
        "#
    )
}

fn read_game_scope_resource_usage<P: rusqlite::Params>(
    connection: &rusqlite::Connection,
    scope_sql: &str,
    params: P,
) -> Result<GameScopeResourceUsage, ObserverV1QueryError> {
    read_game_scope_resource_usage_with_join_order(
        connection,
        scope_sql,
        params,
        ResourceSourceJoinOrder::RequestScopeFirst,
    )
}

fn read_game_scope_resource_usage_with_join_order<P: rusqlite::Params>(
    connection: &rusqlite::Connection,
    scope_sql: &str,
    params: P,
    source_join_order: ResourceSourceJoinOrder,
) -> Result<GameScopeResourceUsage, ObserverV1QueryError> {
    let query = build_game_scope_resource_usage_query(scope_sql, source_join_order);
    let mut statement = connection
        .prepare_cached(&query)
        .map_err(map_resource_sqlite_error)?;
    let raw = statement
        .query_row(params, |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, i64>(2)?,
                row.get::<_, i64>(3)?,
                row.get::<_, i64>(4)?,
                row.get::<_, i64>(5)?,
                row.get::<_, i64>(6)?,
                row.get::<_, i64>(7)?,
                row.get::<_, i64>(8)?,
                row.get::<_, i64>(9)?,
                row.get::<_, i64>(10)?,
                row.get::<_, i64>(11)?,
                row.get::<_, i64>(12)?,
                row.get::<_, i64>(13)?,
                row.get::<_, i64>(14)?,
                row.get::<_, i64>(15)?,
                row.get::<_, i64>(16)?,
                row.get::<_, i64>(17)?,
                row.get::<_, i64>(18)?,
                row.get::<_, i64>(19)?,
                row.get::<_, i64>(20)?,
                row.get::<_, i64>(21)?,
                row.get::<_, i64>(22)?,
                row.get::<_, i64>(23)?,
                row.get::<_, i64>(24)?,
                row.get::<_, i64>(25)?,
                row.get::<_, i64>(26)?,
                row.get::<_, i64>(27)?,
                row.get::<_, i64>(28)?,
                row.get::<_, i64>(29)?,
                row.get::<_, i64>(30)?,
                row.get::<_, i64>(31)?,
            ))
        })
        .map_err(map_resource_sqlite_error)?;
    let to_usize =
        |value| usize::try_from(value).map_err(|_| ObserverV1QueryError::InvalidMembershipResult);
    Ok(GameScopeResourceUsage {
        game_count: to_usize(raw.0)?,
        content_total: to_usize(raw.1)?,
        content_per_game: to_usize(raw.2)?,
        identity_total: to_usize(raw.3)?,
        identity_per_game: to_usize(raw.4)?,
        identity_scheme_bytes_total: to_usize(raw.5)?,
        identity_scheme_bytes_per_game: to_usize(raw.6)?,
        identity_scheme_json_bytes_total: to_usize(raw.31)?,
        provenance_total: to_usize(raw.7)?,
        provenance_per_game: to_usize(raw.8)?,
        source_total: to_usize(raw.9)?,
        source_per_game: to_usize(raw.10)?,
        developers_total: to_usize(raw.11)?,
        developers_per_game: to_usize(raw.12)?,
        publishers_total: to_usize(raw.13)?,
        publishers_per_game: to_usize(raw.14)?,
        genres_total: to_usize(raw.15)?,
        genres_per_game: to_usize(raw.16)?,
        languages_total: to_usize(raw.17)?,
        languages_per_game: to_usize(raw.18)?,
        artwork_total: to_usize(raw.19)?,
        artwork_per_game: to_usize(raw.20)?,
        metadata_container_total_bytes: to_usize(raw.21)?,
        metadata_container_per_game_bytes: to_usize(raw.22)?,
        scalar_total_bytes: to_usize(raw.23)?,
        scalar_per_game_bytes: to_usize(raw.24)?,
        scalar_field_bytes: to_usize(raw.25)?,
        nested_total_bytes: to_usize(raw.26)?,
        nested_per_game_bytes: to_usize(raw.27)?,
        allocation_bytes: to_usize(raw.28)?,
        projection_peak_bytes: to_usize(raw.29)?,
        response_bytes: to_usize(raw.30)?,
    })
}

/// Accounts one bounded batch before any Game detail in that batch is loaded.
fn preflight_active_membership_batch(
    transaction: &rusqlite::Connection,
    limits: ObserverV1ResourceLimits,
    game_ids: &[GameId],
) -> Result<GameScopeResourceUsage, ObserverV1QueryError> {
    let mut encoded_ids = Vec::new();
    try_reserve_vec(&mut encoded_ids, game_ids.len())?;
    for game_id in game_ids {
        encoded_ids.push(game_id.to_string());
    }
    let usage = read_game_id_batch_resource_usage(transaction, &encoded_ids)?;
    if usage.game_count != game_ids.len() || !usage.within_membership_limits(limits) {
        return Err(ObserverV1QueryError::ResourceLimitExceeded);
    }
    Ok(usage)
}

/// Limits each resource-preflight worker callback to 16 Games. The caller checks
/// every batch and rechecks the accumulated usage in the same snapshot before
/// loading details.
const RESOURCE_PREFLIGHT_MAX_GAMES_PER_WORK_UNIT: usize = 16;

fn read_game_id_batch_resource_usage(
    transaction: &rusqlite::Connection,
    game_ids: &[String],
) -> Result<GameScopeResourceUsage, ObserverV1QueryError> {
    read_game_id_batch_resource_usage_with_join_order(
        transaction,
        game_ids,
        ResourceSourceJoinOrder::RequestScopeFirst,
    )
}

fn read_game_id_batch_resource_usage_with_join_order(
    transaction: &rusqlite::Connection,
    game_ids: &[String],
    source_join_order: ResourceSourceJoinOrder,
) -> Result<GameScopeResourceUsage, ObserverV1QueryError> {
    let mut scope_sql = String::with_capacity(game_ids.len().saturating_mul(8));
    scope_sql.push_str("VALUES ");
    for index in 1..=game_ids.len() {
        if index > 1 {
            scope_sql.push(',');
        }
        write!(&mut scope_sql, "(?{index})")
            .map_err(|_| ObserverV1QueryError::ResourceLimitExceeded)?;
    }
    read_game_scope_resource_usage_with_join_order(
        transaction,
        &scope_sql,
        rusqlite::params_from_iter(game_ids.iter()),
        source_join_order,
    )
}

fn add_game_scope_usage(
    total: &mut GameScopeResourceUsage,
    additional: GameScopeResourceUsage,
) -> Result<(), ObserverV1QueryError> {
    total.game_count = total
        .game_count
        .checked_add(additional.game_count)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.content_total = total
        .content_total
        .checked_add(additional.content_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.identity_total = total
        .identity_total
        .checked_add(additional.identity_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.identity_scheme_bytes_total = total
        .identity_scheme_bytes_total
        .checked_add(additional.identity_scheme_bytes_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.identity_scheme_json_bytes_total = total
        .identity_scheme_json_bytes_total
        .checked_add(additional.identity_scheme_json_bytes_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.provenance_total = total
        .provenance_total
        .checked_add(additional.provenance_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.source_total = total
        .source_total
        .checked_add(additional.source_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.developers_total = total
        .developers_total
        .checked_add(additional.developers_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.publishers_total = total
        .publishers_total
        .checked_add(additional.publishers_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.genres_total = total
        .genres_total
        .checked_add(additional.genres_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.languages_total = total
        .languages_total
        .checked_add(additional.languages_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.artwork_total = total
        .artwork_total
        .checked_add(additional.artwork_total)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.metadata_container_total_bytes = total
        .metadata_container_total_bytes
        .checked_add(additional.metadata_container_total_bytes)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.scalar_total_bytes = total
        .scalar_total_bytes
        .checked_add(additional.scalar_total_bytes)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.nested_total_bytes = total
        .nested_total_bytes
        .checked_add(additional.nested_total_bytes)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.allocation_bytes = total
        .allocation_bytes
        .checked_add(additional.allocation_bytes)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.projection_peak_bytes = total
        .projection_peak_bytes
        .max(additional.projection_peak_bytes);
    total.response_bytes = total
        .response_bytes
        .checked_add(additional.response_bytes)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    total.content_per_game = total.content_per_game.max(additional.content_per_game);
    total.identity_per_game = total.identity_per_game.max(additional.identity_per_game);
    total.identity_scheme_bytes_per_game = total
        .identity_scheme_bytes_per_game
        .max(additional.identity_scheme_bytes_per_game);
    total.provenance_per_game = total
        .provenance_per_game
        .max(additional.provenance_per_game);
    total.source_per_game = total.source_per_game.max(additional.source_per_game);
    total.developers_per_game = total
        .developers_per_game
        .max(additional.developers_per_game);
    total.publishers_per_game = total
        .publishers_per_game
        .max(additional.publishers_per_game);
    total.genres_per_game = total.genres_per_game.max(additional.genres_per_game);
    total.languages_per_game = total.languages_per_game.max(additional.languages_per_game);
    total.artwork_per_game = total.artwork_per_game.max(additional.artwork_per_game);
    total.metadata_container_per_game_bytes = total
        .metadata_container_per_game_bytes
        .max(additional.metadata_container_per_game_bytes);
    total.scalar_per_game_bytes = total
        .scalar_per_game_bytes
        .max(additional.scalar_per_game_bytes);
    total.scalar_field_bytes = total.scalar_field_bytes.max(additional.scalar_field_bytes);
    total.nested_per_game_bytes = total
        .nested_per_game_bytes
        .max(additional.nested_per_game_bytes);
    Ok(())
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
struct MembershipPayloadEstimate {
    active_identity_response_bytes: usize,
    active_identity_scheme_storage_bytes: usize,
    active_identity_dto_allocation_bytes: usize,
    active_identity_index_allocation_bytes: usize,
    active_membership_assembly_peak_bytes: usize,
    prior_detail_response_bytes: usize,
    prior_lookup_assembly_peak_bytes: usize,
    response_bytes: usize,
    response_frame_bytes: usize,
    response_serialization_peak_bytes: usize,
    result_serialization_peak_bytes: usize,
    response_framing_peak_bytes: usize,
    jni_dynamic_unicode_bytes_upper_bound: usize,
    jni_delivery_peak_bytes: usize,
    active_projection_peak_bytes: usize,
    prior_projection_peak_bytes: usize,
    prior_lookup_allocation_bytes: usize,
    accounted_allocation_bytes: usize,
}

fn vector_storage_bytes<T>(items: usize) -> Option<usize> {
    items.checked_mul(std::mem::size_of::<T>())
}

/// Uses a conservative three-slot-per-item model for table growth, control
/// bytes, and one control group without depending on the allocator's capacity.
fn hash_set_storage_bytes<T>(items: usize) -> Option<usize> {
    if items == 0 {
        return Some(0);
    }
    let raw_slots = items
        .checked_mul(HASH_SET_RAW_SLOTS_PER_ITEM_BOUND)?
        .checked_add(HASH_SET_CONTROL_GROUP_BYTES)?;
    raw_slots
        .checked_mul(std::mem::size_of::<T>().checked_add(1)?)?
        .checked_add(HASH_SET_CONTROL_GROUP_BYTES)
}

/// Counts owned UTF-8 identity text before JSON escaping. The wire-size
/// estimator accounts for JSON expansion separately.
fn active_identity_string_payload_bytes(usage: GameScopeResourceUsage) -> Option<usize> {
    let fixed_identity_text_bytes = MAX_IDENTITY_LABEL_BYTES
        .checked_mul(2)?
        .checked_add(IDENTITY_DIGEST_HEX_BYTES)?;
    usage
        .identity_total
        .checked_mul(fixed_identity_text_bytes)?
        .checked_add(usage.identity_scheme_bytes_total)
}

fn membership_payload_estimate(
    active: GameScopeResourceUsage,
    prior: GameScopeResourceUsage,
    limits: ObserverV1ResourceLimits,
    prior_lookup_count: usize,
    prior_lookup_allocation_bytes: usize,
) -> Result<Option<MembershipPayloadEstimate>, ObserverV1QueryError> {
    if active.game_count > limits.max_membership_game_count
        || !active.within_membership_aggregate_limits(limits)
        || prior_lookup_count > limits.max_prior_lookup_count
        || prior.game_count > prior_lookup_count
        || !prior.within_prior_detail_aggregate_limits(limits)
    {
        return Ok(None);
    }
    // Active membership retains only identity DTOs. Its full Game projections
    // are read one at a time, so charge their largest live projection rather
    // than summing every transient detail.
    let active_identity_response_bytes = active
        .game_count
        .checked_mul(MEMBERSHIP_GAME_FIXED_RESPONSE_BYTES)
        .and_then(|value| {
            value.checked_add(
                active
                    .identity_total
                    .checked_mul(MEMBERSHIP_IDENTITY_FIXED_RESPONSE_BYTES)?,
            )
        })
        .and_then(|value| value.checked_add(active.identity_scheme_json_bytes_total))
        .and_then(|value| value.checked_add(MEMBERSHIP_FIXED_RESPONSE_BYTES))
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let prior_result_allowance = prior_lookup_count
        .checked_mul(4_096)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let prior_detail_response_bytes = prior
        .response_bytes
        .checked_add(prior.nested_total_bytes)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let response_bytes = active_identity_response_bytes
        .checked_add(prior_detail_response_bytes)
        .and_then(|value| value.checked_add(prior_result_allowance))
        .and_then(|value| value.checked_add(MEMBERSHIP_FIXED_RESPONSE_BYTES))
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let response_frame_bytes = response_bytes
        .checked_add(4)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    // Below-limit measurement cases can estimate a rejected response, but
    // never model writer capacity beyond the hard candidate body boundary.
    if response_bytes > MAX_OBSERVER_V1_RESPONSE_BODY_BYTES {
        return Ok(None);
    }
    let dynamic_unicode_bytes = active
        .identity_scheme_json_bytes_total
        .checked_add(prior_detail_response_bytes)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let response_allocation_peaks = super::observer_v1::accounted_response_allocation_peaks(
        response_bytes,
        dynamic_unicode_bytes,
    )
    .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    // DTOs keep one copy of each identity string. The request-wide index keeps
    // the other; the per-Game set is gone before current identities enter the
    // request-wide set, so it shares that second-copy allowance.
    let active_identity_strings = active_identity_string_payload_bytes(active)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let active_identity_scheme_storage_bytes = active
        .identity_scheme_bytes_total
        .checked_mul(2)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let active_game_id_string_bytes = active
        .game_count
        .checked_mul(
            GAME_ID_CANONICAL_TEXT_BYTES
                .checked_mul(3)
                .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?,
        )
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let active_identity_dto_allocation_bytes = vector_storage_bytes::<String>(active.game_count)
        .and_then(|value| {
            value.checked_add(vector_storage_bytes::<MemberIdentityBindingDto>(
                active.game_count,
            )?)
        })
        .and_then(|value| {
            value.checked_add(vector_storage_bytes::<ObserverContentIdentityDto>(
                active.content_total,
            )?)
        })
        .and_then(|value| value.checked_add(active_identity_strings))
        .and_then(|value| value.checked_add(active_game_id_string_bytes))
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let active_identity_index_allocation_bytes =
        hash_set_storage_bytes::<ObserverIdentityTuple>(active.identity_total)
            .and_then(|value| value.checked_add(active_identity_strings))
            .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let active_game_id_index_bytes =
        hash_set_storage_bytes::<argus_domain::GameId>(active.game_count)
            .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let enumerated_game_id_buffer_bytes = vector_storage_bytes::<argus_domain::GameId>(
        active
            .game_count
            .checked_mul(2)
            .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?,
    )
    .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let page_game_id_buffer_bytes = usize::try_from(limits.membership_page_size)
        .ok()
        .and_then(vector_storage_bytes::<argus_domain::GameId>)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let per_game_identity_index_bytes =
        hash_set_storage_bytes::<ObserverIdentityTuple>(active.identity_per_game)
            .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let per_game_content_index_bytes =
        hash_set_storage_bytes::<argus_domain::GameContentId>(active.content_per_game)
            .and_then(|value| value.checked_mul(2))
            .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let prior_input_buffer_bytes = vector_storage_bytes::<argus_domain::GameId>(prior_lookup_count)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let prior_lookup_vector_bytes = vector_storage_bytes::<serde_json::Value>(prior_lookup_count)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let prior_lookup_owned_bytes = prior_lookup_allocation_bytes
        .checked_add(prior_lookup_vector_bytes)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let active_membership_transient_bytes = active
        .projection_peak_bytes
        .checked_add(MAX_OBSERVER_V1_MEMBERSHIP_PAGE_PROJECTION_BYTES)
        .and_then(|value| value.checked_add(page_game_id_buffer_bytes))
        .and_then(|value| value.checked_add(active_game_id_index_bytes))
        .and_then(|value| value.checked_add(enumerated_game_id_buffer_bytes))
        .and_then(|value| value.checked_add(per_game_identity_index_bytes))
        .and_then(|value| value.checked_add(per_game_content_index_bytes))
        .and_then(|value| value.checked_add(prior_input_buffer_bytes))
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let active_membership_assembly_peak_bytes = active_identity_dto_allocation_bytes
        .checked_add(active_identity_index_allocation_bytes)
        .and_then(|value| value.checked_add(active_membership_transient_bytes))
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let prior_lookup_assembly_peak_bytes = active_identity_dto_allocation_bytes
        .checked_add(active_game_id_index_bytes)
        .and_then(|value| value.checked_add(prior_lookup_owned_bytes))
        .and_then(|value| value.checked_add(prior_input_buffer_bytes))
        .and_then(|value| value.checked_add(prior.projection_peak_bytes))
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    let result_serialization_peak_bytes = active_identity_dto_allocation_bytes
        .checked_add(prior_lookup_owned_bytes)
        .and_then(|value| value.checked_add(prior_input_buffer_bytes))
        .and_then(|value| value.checked_add(response_allocation_peaks.serialization_peak_bytes))
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    // These phases happen in sequence. Only the retained DTO and serializer
    // buffers overlap during result serialization; frame and JNI copies begin
    // after the query DTOs have been released.
    let observer_owned_allocation = active_membership_assembly_peak_bytes
        .max(prior_lookup_assembly_peak_bytes)
        .max(result_serialization_peak_bytes)
        .max(response_allocation_peaks.framing_peak_bytes)
        .max(response_allocation_peaks.jni_delivery_peak_bytes);
    Ok(Some(MembershipPayloadEstimate {
        active_identity_response_bytes,
        active_identity_scheme_storage_bytes,
        active_identity_dto_allocation_bytes,
        active_identity_index_allocation_bytes,
        active_membership_assembly_peak_bytes,
        prior_detail_response_bytes,
        prior_lookup_assembly_peak_bytes,
        response_bytes,
        response_frame_bytes,
        response_serialization_peak_bytes: response_allocation_peaks.serialization_peak_bytes,
        result_serialization_peak_bytes,
        response_framing_peak_bytes: response_allocation_peaks.framing_peak_bytes,
        jni_dynamic_unicode_bytes_upper_bound: dynamic_unicode_bytes,
        jni_delivery_peak_bytes: response_allocation_peaks.jni_delivery_peak_bytes,
        active_projection_peak_bytes: active.projection_peak_bytes,
        prior_projection_peak_bytes: prior.projection_peak_bytes,
        prior_lookup_allocation_bytes,
        accounted_allocation_bytes: observer_owned_allocation,
    }))
}

fn membership_payload_within_limits(
    active: GameScopeResourceUsage,
    prior: GameScopeResourceUsage,
    limits: ObserverV1ResourceLimits,
    prior_lookup_count: usize,
    prior_lookup_allocation_bytes: usize,
) -> Result<bool, ObserverV1QueryError> {
    let Some(estimate) = membership_payload_estimate(
        active,
        prior,
        limits,
        prior_lookup_count,
        prior_lookup_allocation_bytes,
    )?
    else {
        return Ok(false);
    };
    #[cfg(feature = "observer-measurement")]
    publish_observer_measurement_resource_estimate(ObserverMeasurementResourceEstimate {
        response_bytes: estimate.response_bytes,
        accounted_allocation_bytes: estimate.accounted_allocation_bytes,
    });
    Ok(estimate.response_bytes <= limits.max_response_bytes
        && estimate.response_frame_bytes <= limits.max_response_frame_bytes
        && estimate.accounted_allocation_bytes <= limits.max_accounted_allocation_bytes)
}

#[derive(Debug)]
pub enum ObserverV1QueryError {
    /// A requested result exceeded one of its configured limits.
    ResourceLimitExceeded,
    /// The requested JobRun is not retained.
    MissingJob,
    /// The membership chain or a same-view lookup was internally inconsistent.
    InvalidMembershipResult,
    /// The candidate limits cannot form a valid query.
    InvalidLimits,
    /// Android elapsed-realtime could not be read on the database worker.
    ClockUnavailable,
    /// A prior-ID list violates the ObserverV1 uniqueness requirement.
    DuplicatePriorGameId,
    /// A requested direct redirect points outside the complete active membership.
    IncompleteMembership,
    /// The deterministic fixture profile conflicts with data already seeded.
    #[cfg(feature = "observer-measurement")]
    FixtureProfileConflict,
    /// Actual database rows do not match the measurement manifest.
    #[cfg(feature = "observer-measurement")]
    FixtureManifestMismatch,
    /// The requested fixture dimensions are too large to create safely.
    #[cfg(feature = "observer-measurement")]
    InvalidFixtureProfile,
    /// The caller cancelled this operation.
    Cancelled,
    /// The shared SQLite executor could not admit this query while busy.
    Busy,
    /// The application rejected a V2 query.
    Application(ApplicationPortError),
    /// The shared SQLite executor rejected a query.
    Executor(SqliteExecutorError),
    /// The shared ObserverV1 serializer rejected a complete result.
    Serialization(ObserverV1SerializationError),
}

/// Deterministic database workload created inside the measurement app's sandbox.
#[cfg(feature = "observer-measurement")]
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct ObserverMeasurementFixtureProfile {
    profile_id: &'static str,
    game_count: usize,
    retained_job_count: usize,
    prior_lookup_count: usize,
    identities_per_game: usize,
    game_title_length: usize,
    source_location_length: usize,
}

#[cfg(feature = "observer-measurement")]
impl ObserverMeasurementFixtureProfile {
    /// Selects one fixed workload profile; arbitrary sizes are not accepted.
    pub fn named(profile_id: &str) -> Option<Self> {
        match profile_id {
            "correctness-anchor" => Some(Self {
                profile_id: "correctness-anchor",
                game_count: 3,
                retained_job_count: 2,
                prior_lookup_count: 3,
                identities_per_game: 1,
                game_title_length: 32,
                source_location_length: 48,
            }),
            "representative-proposed" => Some(Self {
                profile_id: "representative-proposed",
                game_count: 10_000,
                retained_job_count: 100,
                prior_lookup_count: 64,
                identities_per_game: 2,
                game_title_length: 64,
                source_location_length: 96,
            }),
            "stress-proposed" => Some(Self {
                profile_id: "stress-proposed",
                game_count: 25_000,
                retained_job_count: 512,
                prior_lookup_count: 256,
                identities_per_game: 3,
                game_title_length: 128,
                source_location_length: 192,
            }),
            _ => None,
        }
    }

    /// Small fixed fixture for host integration tests; it is not JNI-selectable.
    #[doc(hidden)]
    pub const fn test_fixture() -> Self {
        Self {
            profile_id: "fixture-test",
            game_count: 2,
            retained_job_count: 2,
            prior_lookup_count: 3,
            identities_per_game: 2,
            game_title_length: 48,
            source_location_length: 64,
        }
    }

    /// Fixed wider lookup fixture for host integration tests; JNI cannot select it.
    #[doc(hidden)]
    pub const fn lookup_fanout_test() -> Self {
        Self {
            profile_id: "lookup-fanout-test",
            game_count: 64,
            retained_job_count: 4,
            prior_lookup_count: 64,
            identities_per_game: 1,
            game_title_length: 48,
            source_location_length: 64,
        }
    }

    /// Returns the profile identifier recorded in the verified manifest.
    pub const fn profile_id(self) -> &'static str {
        self.profile_id
    }

    /// Returns the number of current content identities created for each Game.
    pub const fn identities_per_game(self) -> usize {
        self.identities_per_game
    }

    /// Returns the byte length of each deterministic Game title.
    pub const fn game_title_length(self) -> usize {
        self.game_title_length
    }

    /// Returns the byte length of root location text in member details.
    pub const fn source_location_length(self) -> usize {
        self.source_location_length
    }
}

/// Counts checked against the rows used by one deterministic measurement run.
#[cfg(feature = "observer-measurement")]
#[derive(Clone, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ObserverMeasurementFixtureManifest {
    /// Closed profile name selected by the measurement artifact.
    pub profile_id: String,
    /// Version of the row layout validated by this measurement build.
    pub fixture_version: u32,
    /// Whether all per-record relationship checks passed.
    pub relationships_valid: bool,
    /// Active Game records and current memberships expected in the fixture.
    pub active_game_count: usize,
    /// Current membership rows with one complete identity each.
    pub membership_count: usize,
    /// Current content identity rows bound to those memberships.
    pub identity_count: usize,
    /// Current identities present on each active Game.
    pub identities_per_game: usize,
    /// UTF-8 byte length of deterministic Game title fields.
    pub game_title_length: usize,
    /// UTF-8 byte length of deterministic root location fields.
    pub source_location_length: usize,
    /// Current membership rows that bind exactly one current identity.
    pub membership_identity_binding_count: usize,
    /// Membership rows whose IDs and content identity match the deterministic fixture mapping.
    pub deterministic_membership_identity_count: usize,
    /// Configured roots, including the membership root and refresh targets.
    pub library_root_count: usize,
    /// Retained LibraryRefresh jobs in the deterministic fixture window.
    pub retained_job_count: usize,
    /// Durable scan rows attached to the retained jobs.
    pub scan_run_count: usize,
    /// Requested refresh targets across all fixture jobs.
    pub requested_target_count: usize,
    /// Admitted refresh targets with scans.
    pub admitted_target_count: usize,
    /// Excluded refresh targets with typed exclusion evidence.
    pub excluded_target_count: usize,
    /// Direct Retry relationships between adjacent fixture jobs.
    pub retry_link_count: usize,
    /// Unique prior GameIds supplied to AllActiveLibraryMembership.
    pub prior_lookup_count: usize,
    /// Prior IDs that overlap current membership and are omitted from lookup results.
    pub prior_active_count: usize,
    /// Prior IDs resolved by one direct redirect edge.
    pub prior_redirect_count: usize,
    /// Prior IDs resolved as typed GameNotFound results.
    pub prior_absent_count: usize,
}

/// Stable identities produced by fixture preparation.
#[cfg(feature = "observer-measurement")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ObserverMeasurementFixtureIds {
    /// Game identities inserted for the membership workload.
    pub game_ids: Vec<String>,
    /// Active, direct-redirect, and absent lookup inputs for membership runs.
    pub prior_game_ids: Vec<String>,
    /// One retained refresh job used by the GetJob workload, if requested.
    pub get_job_run_id: Option<String>,
    /// Database counts verified before the fixture is made available.
    pub manifest: ObserverMeasurementFixtureManifest,
}

/// One bounded milestone from measurement fixture setup or validation.
#[cfg(feature = "observer-measurement")]
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ObserverMeasurementFixtureProgressEvent {
    /// Increases once for each event in the current fixture phase.
    pub event_sequence: u64,
    /// Names a fixed stage in fixture setup or validation.
    pub stage: &'static str,
    /// Reports whether a stage started, advanced, completed, or failed.
    pub category: &'static str,
    /// Number of completed items reported for the stage.
    pub completed_count: u64,
    /// Total number of items expected for the stage.
    pub total_count: u64,
    /// Milliseconds since the current fixture phase began.
    pub elapsed_ms: u64,
    /// Milliseconds spent in this stage when the event was recorded.
    pub stage_elapsed_ms: Option<u64>,
    /// Time from executor submission until the transaction callback began.
    pub executor_admission_ms: Option<u64>,
}

// Bump this version when the fixture row shape or content changes.
#[cfg(feature = "observer-measurement")]
const FIXTURE_VERSION: u32 = 4;
#[cfg(feature = "observer-measurement")]
const FIXTURE_KEY: &str = "observer-measurement-v4";
#[cfg(feature = "observer-measurement")]
const CURRENT_FIXTURE_KEY_PREFIX: &str = "observer-measurement-%";
#[cfg(feature = "observer-measurement")]
const LEGACY_FIXTURE_KEY_PREFIX: &str = "issue76-slice-a-%";
#[cfg(feature = "observer-measurement")]
const FIXTURE_SOURCE_ID: &str = "70000000000000000000000000000001";
#[cfg(feature = "observer-measurement")]
const FIXTURE_ROOT_ID: &str = "70000000000000000000000000000002";
#[cfg(feature = "observer-measurement")]
const FIXTURE_REDIRECT_SOURCE_ID: &str = "73000000000000000000000000000001";
#[cfg(all(test, feature = "observer-measurement"))]
const FIXTURE_ABSENT_GAME_ID: &str = "74000000000000000000000000000001";
#[cfg(feature = "observer-measurement")]
const FIXTURE_JOB_BASE_TIME_MS: i64 = 100_000_000_000;
#[cfg(feature = "observer-measurement")]
const MAX_FIXTURE_ROWS: usize = 100_000;
#[cfg(feature = "observer-measurement")]
static FIXTURE_SEED_LOCK: Mutex<()> = Mutex::new(());

#[cfg(feature = "observer-measurement")]
#[derive(Clone)]
struct FixtureProgressReporter {
    phase_started_at: Instant,
    next_sequence: Arc<AtomicU64>,
    callback: Arc<dyn Fn(ObserverMeasurementFixtureProgressEvent) + Send + Sync + 'static>,
}

#[cfg(feature = "observer-measurement")]
impl FixtureProgressReporter {
    fn new(
        callback: impl Fn(ObserverMeasurementFixtureProgressEvent) + Send + Sync + 'static,
    ) -> Self {
        Self {
            phase_started_at: Instant::now(),
            next_sequence: Arc::new(AtomicU64::new(1)),
            callback: Arc::new(callback),
        }
    }

    fn start(&self, stage: &'static str, total_count: usize) -> Instant {
        let started_at = Instant::now();
        self.record(stage, "started", 0, total_count, None, None);
        started_at
    }

    fn progress(
        &self,
        stage: &'static str,
        completed_count: usize,
        total_count: usize,
        started_at: Instant,
    ) {
        self.record(
            stage,
            "progress",
            completed_count,
            total_count,
            Some(started_at.elapsed()),
            None,
        );
    }

    fn complete(
        &self,
        stage: &'static str,
        completed_count: usize,
        total_count: usize,
        started_at: Instant,
    ) {
        self.record(
            stage,
            "completed",
            completed_count,
            total_count,
            Some(started_at.elapsed()),
            None,
        );
    }

    fn fail(
        &self,
        stage: &'static str,
        completed_count: usize,
        total_count: usize,
        started_at: Instant,
    ) {
        self.record(
            stage,
            "failed",
            completed_count,
            total_count,
            Some(started_at.elapsed()),
            None,
        );
    }

    fn complete_executor_admission(
        &self,
        stage: &'static str,
        submitted_at: Instant,
        stage_started_at: Instant,
    ) {
        self.record(
            stage,
            "completed",
            1,
            1,
            Some(stage_started_at.elapsed()),
            Some(submitted_at.elapsed()),
        );
    }

    fn record(
        &self,
        stage: &'static str,
        category: &'static str,
        completed_count: usize,
        total_count: usize,
        stage_elapsed: Option<std::time::Duration>,
        executor_admission: Option<std::time::Duration>,
    ) {
        let event = ObserverMeasurementFixtureProgressEvent {
            event_sequence: self.next_sequence.fetch_add(1, Ordering::Relaxed),
            stage,
            category,
            completed_count: u64::try_from(completed_count).unwrap_or(u64::MAX),
            total_count: u64::try_from(total_count).unwrap_or(u64::MAX),
            elapsed_ms: u64::try_from(self.phase_started_at.elapsed().as_millis())
                .unwrap_or(u64::MAX),
            stage_elapsed_ms: stage_elapsed
                .map(|elapsed| u64::try_from(elapsed.as_millis()).unwrap_or(u64::MAX)),
            executor_admission_ms: executor_admission
                .map(|elapsed| u64::try_from(elapsed.as_millis()).unwrap_or(u64::MAX)),
        };
        (self.callback)(event);
    }
}

#[cfg(feature = "observer-measurement")]
fn observe_fixture_stage<T, E>(
    progress: Option<&FixtureProgressReporter>,
    stage: &'static str,
    operation: impl FnOnce() -> Result<T, E>,
) -> Result<T, E> {
    let started_at = progress.map(|reporter| reporter.start(stage, 1));
    let result = operation();
    if let (Some(reporter), Some(started_at)) = (progress, started_at) {
        match &result {
            Ok(_) => reporter.complete(stage, 1, 1, started_at),
            Err(_) => reporter.fail(stage, 0, 1, started_at),
        }
    }
    result
}

#[cfg(feature = "observer-measurement")]
trait FixtureSqlReader {
    type Error;

    fn scalar_i64(&mut self, sql: &str) -> Result<i64, Self::Error>;
    fn scalar_text(&mut self, sql: &str) -> Result<String, Self::Error>;
}

#[cfg(feature = "observer-measurement")]
impl FixtureSqlReader for super::connection::SqliteConnection<'_> {
    type Error = super::errors::SqliteOperationError;

    fn scalar_i64(&mut self, sql: &str) -> Result<i64, Self::Error> {
        super::connection::SqliteConnection::scalar_i64(self, sql)
    }

    fn scalar_text(&mut self, sql: &str) -> Result<String, Self::Error> {
        super::connection::SqliteConnection::scalar_text(self, sql)
    }
}

#[cfg(feature = "observer-measurement")]
impl FixtureSqlReader for super::unit_of_work::SqliteUnitOfWork<'_> {
    type Error = ApplicationPortError;

    fn scalar_i64(&mut self, sql: &str) -> Result<i64, Self::Error> {
        self.observer_measurement_scalar_i64(sql)
    }

    fn scalar_text(&mut self, sql: &str) -> Result<String, Self::Error> {
        self.observer_measurement_scalar_text(sql)
    }
}

#[cfg(feature = "observer-measurement")]
struct FixtureMembershipCounts {
    active_game_count: i64,
    fixture_game_row_count: i64,
    exact_fixture_game_id_count: i64,
    fixture_redirect_row_count: i64,
    membership_count: i64,
    identity_count: i64,
    membership_identity_binding_count: i64,
    deterministic_membership_identity_count: i64,
}

#[cfg(feature = "observer-measurement")]
struct FixtureRootCounts {
    library_root_count: i64,
    valid_library_source_count: i64,
    valid_base_root_count: i64,
    valid_refresh_root_count: i64,
}

#[cfg(feature = "observer-measurement")]
struct FixtureRefreshCounts {
    retained_job_count: i64,
    scan_run_count: i64,
    requested_target_count: i64,
    admitted_target_count: i64,
    total_admitted_target_count: i64,
    excluded_target_count: i64,
    total_excluded_target_count: i64,
    total_target_count: i64,
    retry_link_count: i64,
    total_retry_link_count: i64,
    job_relationship_count: i64,
    valid_job_relationship_count: i64,
}

/// Bounded ObserverV1 query entry points over the application's SQLite executor.
#[derive(Clone)]
pub struct SqliteObserverV1Queries {
    executor: SqliteDatabaseExecutor,
    limits: ObserverV1ResourceLimits,
    #[cfg(feature = "test-support")]
    membership_preflight_hook: Option<Arc<dyn Fn() + Send + Sync>>,
}

impl SqliteObserverV1Queries {
    /// Creates observer reads over an existing application executor.
    pub const fn new(executor: SqliteDatabaseExecutor, limits: ObserverV1ResourceLimits) -> Self {
        Self {
            executor,
            limits,
            #[cfg(feature = "test-support")]
            membership_preflight_hook: None,
        }
    }

    /// Pauses after request-wide preflight in host-only race regressions.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn with_membership_preflight_hook_for_tests(
        mut self,
        hook: impl Fn() + Send + Sync + 'static,
    ) -> Self {
        self.membership_preflight_hook = Some(Arc::new(hook));
        self
    }

    /// Encodes the ready result after the embedding runtime has admitted this query.
    pub fn readiness(
        &self,
        cancellation: &ObserverCancellationHandle,
    ) -> Result<Vec<u8>, ObserverV1QueryError> {
        let _request = self
            .executor
            .begin_observer_request(cancellation.clone(), READINESS_REQUEST_TIMEOUT)
            .map_err(map_executor_error)?;
        if cancellation.is_cancelled() {
            return Err(ObserverV1QueryError::Cancelled);
        }
        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Serialization);
        let result =
            serialize_readiness_result_v1_bounded(self.limits.max_response_bytes, cancellation);
        map_serialization_result(result, cancellation)
    }

    /// Reads one retained JobRun and encodes its complete LibraryRefresh detail.
    pub fn get_job(
        &self,
        context: OperationContext,
        job_run_id: impl Into<String>,
        cancellation: ObserverCancellationHandle,
    ) -> Result<Vec<u8>, ObserverV1QueryError> {
        let job_run_id = job_run_id.into();
        let callback_cancellation = cancellation.clone();
        let limits = self.limits;
        let request = self
            .executor
            .begin_observer_request(cancellation.clone(), JOB_DETAIL_REQUEST_TIMEOUT)
            .map_err(map_executor_error)?;
        let detail = self
            .executor
            .with_observer_connection_in_request(
                context,
                cancellation.clone(),
                Arc::clone(&request),
                move |connection| {
                    #[cfg(feature = "observer-measurement")]
                    callback_cancellation.mark_measurement_phase(ObserverMeasurementPhase::Sql);
                    let result = with_deferred_read_snapshot(connection, |snapshot| {
                        if callback_cancellation.is_cancelled() {
                            return Err(SqliteOperationError::Failed);
                        }
                        let resource_usage =
                            observer_job_detail_resource_usage(snapshot, &job_run_id)?;
                        if resource_usage.is_some_and(|usage| !usage.within_limits(limits, false)) {
                            return Ok((false, None));
                        }
                        read_job_detail(snapshot, &job_run_id, || {}).map(|detail| (true, detail))
                    })?;
                    if connection.is_autocommit() {
                        #[cfg(feature = "observer-measurement")]
                        callback_cancellation.mark_snapshot_released();
                    }
                    Ok(result)
                },
            )
            .map_err(map_executor_error)?;
        let (within_limits, detail) = detail;
        if !within_limits {
            return Err(ObserverV1QueryError::ResourceLimitExceeded);
        }
        let Some(detail) = detail else {
            return Err(ObserverV1QueryError::MissingJob);
        };
        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Serialization);
        let result =
            serialize_job_detail_v1_bounded(&detail, limits.max_response_bytes, &cancellation);
        map_serialization_result(result, &cancellation)
    }

    /// Reads a complete, bounded snapshot of retained LibraryRefresh jobs.
    pub fn retained_library_refresh_history(
        &self,
        context: OperationContext,
        snapshot_started_elapsed_realtime_ms: u64,
        snapshot_finished_elapsed_realtime_ms: u64,
        cancellation: ObserverCancellationHandle,
    ) -> Result<Vec<u8>, ObserverV1QueryError> {
        self.retained_library_refresh_history_with_clocks(
            context,
            move || Some(snapshot_started_elapsed_realtime_ms),
            move || Some(snapshot_finished_elapsed_realtime_ms),
            cancellation,
        )
    }

    /// Reads the monotonic clock on the database worker around the snapshot.
    pub fn retained_library_refresh_history_with_clocks<Started, Finished>(
        &self,
        context: OperationContext,
        snapshot_started_elapsed_realtime_ms: Started,
        snapshot_finished_elapsed_realtime_ms: Finished,
        cancellation: ObserverCancellationHandle,
    ) -> Result<Vec<u8>, ObserverV1QueryError>
    where
        Started: FnOnce() -> Option<u64> + Send + 'static,
        Finished: FnOnce() -> Option<u64> + Send + 'static,
    {
        self.retained_library_refresh_history_with_clocks_and_hook(
            context,
            snapshot_started_elapsed_realtime_ms,
            snapshot_finished_elapsed_realtime_ms,
            cancellation,
            None,
        )
    }

    /// Holds the verified history snapshot briefly for measurement-only WAL probes.
    #[cfg(feature = "observer-measurement")]
    #[doc(hidden)]
    pub fn retained_library_refresh_history_with_snapshot_hook<Started, Finished, SnapshotHook>(
        &self,
        context: OperationContext,
        snapshot_started_elapsed_realtime_ms: Started,
        snapshot_finished_elapsed_realtime_ms: Finished,
        cancellation: ObserverCancellationHandle,
        snapshot_hook: SnapshotHook,
    ) -> Result<Vec<u8>, ObserverV1QueryError>
    where
        Started: FnOnce() -> Option<u64> + Send + 'static,
        Finished: FnOnce() -> Option<u64> + Send + 'static,
        SnapshotHook: FnOnce() + Send + 'static,
    {
        self.retained_library_refresh_history_with_clocks_and_hook(
            context,
            snapshot_started_elapsed_realtime_ms,
            snapshot_finished_elapsed_realtime_ms,
            cancellation,
            Some(Box::new(snapshot_hook)),
        )
    }

    fn retained_library_refresh_history_with_clocks_and_hook<Started, Finished>(
        &self,
        context: OperationContext,
        snapshot_started_elapsed_realtime_ms: Started,
        snapshot_finished_elapsed_realtime_ms: Finished,
        cancellation: ObserverCancellationHandle,
        snapshot_hook: Option<Box<dyn FnOnce() + Send + 'static>>,
    ) -> Result<Vec<u8>, ObserverV1QueryError>
    where
        Started: FnOnce() -> Option<u64> + Send + 'static,
        Finished: FnOnce() -> Option<u64> + Send + 'static,
    {
        if self.limits.max_response_bytes == 0 {
            return Err(ObserverV1QueryError::InvalidLimits);
        }
        let request = self
            .executor
            .begin_observer_request(cancellation.clone(), HISTORY_REQUEST_TIMEOUT)
            .map_err(map_executor_error)?;
        let callback_cancellation = cancellation.clone();
        let limits = self.limits;
        #[cfg(feature = "observer-measurement")]
        let snapshot_hook_cancellation = callback_cancellation.clone();
        let snapshot = self
            .executor
            .with_observer_read_only_connection_in_request(
                context,
                cancellation.clone(),
                Arc::clone(&request),
                move |connection| {
                    #[cfg(feature = "observer-measurement")]
                    callback_cancellation.mark_measurement_phase(ObserverMeasurementPhase::Sql);
                    let Some(snapshot_started_elapsed_realtime_ms) =
                        snapshot_started_elapsed_realtime_ms()
                    else {
                        return Ok(Err(ObserverV1QueryError::ClockUnavailable));
                    };
                    let details = match read_retained_history_snapshot_resource_bounded(
                        connection,
                        limits,
                        || callback_cancellation.is_cancelled(),
                        move || {
                            #[cfg(feature = "observer-measurement")]
                            snapshot_hook_cancellation
                                .mark_measurement_phase(ObserverMeasurementPhase::Assembly);
                            if let Some(snapshot_hook) = snapshot_hook {
                                snapshot_hook();
                            }
                            #[cfg(feature = "observer-measurement")]
                            snapshot_hook_cancellation.wait_for_measurement_phase_gate(
                                ObserverMeasurementPhase::Assembly,
                            );
                        },
                    )? {
                        Some(details) => details,
                        None => {
                            return Ok(Err(ObserverV1QueryError::ResourceLimitExceeded));
                        }
                    };
                    if callback_cancellation.is_cancelled() {
                        let error = if callback_cancellation.deadline_exceeded() {
                            ObserverV1QueryError::Executor(SqliteExecutorError::ObserverTimedOut)
                        } else {
                            ObserverV1QueryError::Cancelled
                        };
                        return Ok(Err(error));
                    }
                    if connection.is_autocommit() {
                        #[cfg(feature = "observer-measurement")]
                        callback_cancellation.mark_snapshot_released();
                    }
                    let Some(snapshot_finished_elapsed_realtime_ms) =
                        snapshot_finished_elapsed_realtime_ms()
                    else {
                        return Ok(Err(ObserverV1QueryError::ClockUnavailable));
                    };
                    Ok(Ok((
                        details,
                        snapshot_started_elapsed_realtime_ms,
                        snapshot_finished_elapsed_realtime_ms,
                    )))
                },
            )
            .map_err(map_executor_error)??;
        let (details, snapshot_started_elapsed_realtime_ms, snapshot_finished_elapsed_realtime_ms) =
            snapshot;
        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Serialization);
        let result = serialize_retained_library_refresh_history_v1_bounded(
            &details,
            snapshot_started_elapsed_realtime_ms,
            snapshot_finished_elapsed_realtime_ms,
            limits.max_retained_job_count,
            limits.max_response_bytes,
            &cancellation,
        );
        map_serialization_result(result, &cancellation)
    }

    /// Reads the full active Library membership and its same-view identities.
    pub fn all_active_library_membership(
        &self,
        context: OperationContext,
        prior_game_ids: &[GameId],
        cancellation: ObserverCancellationHandle,
    ) -> Result<Vec<u8>, ObserverV1QueryError> {
        #[cfg(feature = "observer-measurement")]
        clear_observer_measurement_resource_estimate();

        if self.limits.max_response_bytes == 0 || self.limits.membership_page_size == 0 {
            return Err(ObserverV1QueryError::InvalidLimits);
        }
        if prior_game_ids.len() > self.limits.max_prior_lookup_count {
            return Err(ObserverV1QueryError::ResourceLimitExceeded);
        }
        let mut distinct_prior_ids = HashSet::new();
        try_reserve_set(&mut distinct_prior_ids, prior_game_ids.len())?;
        for game_id in prior_game_ids {
            if !distinct_prior_ids.insert(game_id) {
                return Err(ObserverV1QueryError::DuplicatePriorGameId);
            }
        }
        if cancellation.is_cancelled() {
            #[cfg(feature = "observer-measurement")]
            cancellation.mark_operation_terminated();
            return Err(ObserverV1QueryError::Cancelled);
        }

        let limits = self.limits;
        let mut owned_prior_game_ids = Vec::new();
        owned_prior_game_ids
            .try_reserve_exact(prior_game_ids.len())
            .map_err(|_| ObserverV1QueryError::ResourceLimitExceeded)?;
        owned_prior_game_ids.extend_from_slice(prior_game_ids);
        let request = self
            .executor
            .begin_observer_request(cancellation.clone(), MEMBERSHIP_REQUEST_TIMEOUT)
            .map_err(map_executor_error)?;
        let trace_id = context.trace_id();
        #[cfg(feature = "test-support")]
        let preflight_hook = self.membership_preflight_hook.clone();
        #[cfg(not(feature = "test-support"))]
        let preflight_hook: Option<Arc<dyn Fn() + Send + Sync>> = None;
        let result = read_all_active_membership(
            &self.executor,
            context,
            request,
            limits,
            &cancellation,
            &owned_prior_game_ids,
            trace_id,
            move || {
                if let Some(hook) = &preflight_hook {
                    hook();
                }
            },
        );
        if cancellation.deadline_exceeded() {
            return Err(ObserverV1QueryError::Executor(
                SqliteExecutorError::ObserverTimedOut,
            ));
        }
        result
    }

    /// Seeds and validates the fixture in one SQLite transaction.
    ///
    /// Existing rows in the reserved fixture scope are rejected.
    #[cfg(feature = "observer-measurement")]
    pub fn prepare_deterministic_fixture(
        &self,
        context: OperationContext,
        profile: ObserverMeasurementFixtureProfile,
    ) -> Result<ObserverMeasurementFixtureIds, ObserverV1QueryError> {
        self.prepare_deterministic_fixture_inner(context, profile, None)
    }

    /// Seeds the fixed workload and reports bounded setup milestones.
    #[cfg(feature = "observer-measurement")]
    pub fn prepare_deterministic_fixture_with_progress<F>(
        &self,
        context: OperationContext,
        profile: ObserverMeasurementFixtureProfile,
        progress: F,
    ) -> Result<ObserverMeasurementFixtureIds, ObserverV1QueryError>
    where
        F: Fn(ObserverMeasurementFixtureProgressEvent) + Send + Sync + 'static,
    {
        self.prepare_deterministic_fixture_inner(
            context,
            profile,
            Some(FixtureProgressReporter::new(progress)),
        )
    }

    #[cfg(feature = "observer-measurement")]
    fn prepare_deterministic_fixture_inner(
        &self,
        context: OperationContext,
        profile: ObserverMeasurementFixtureProfile,
        progress: Option<FixtureProgressReporter>,
    ) -> Result<ObserverMeasurementFixtureIds, ObserverV1QueryError> {
        validate_fixture_profile(profile)?;
        let seed_lock_started = progress
            .as_ref()
            .map(|reporter| reporter.start("fixture_seed_lock", 1));
        let _seed_guard = FIXTURE_SEED_LOCK
            .lock()
            .map_err(|_| ObserverV1QueryError::FixtureProfileConflict)?;
        if let (Some(reporter), Some(started_at)) = (&progress, seed_lock_started) {
            reporter.complete("fixture_seed_lock", 1, 1, started_at);
        }
        let profile_key = fixture_profile_key(profile);
        let preflight_stage_started = progress
            .as_ref()
            .map(|reporter| reporter.start("fixture_preflight_executor", 1));
        let preflight_submitted_at = Instant::now();
        let preflight_progress = progress.clone();
        let fixture_executor = self.executor.clone();
        let already_used = self
            .executor
            .with_connection(context.clone(), move |connection| {
                if let (Some(reporter), Some(started_at)) =
                    (&preflight_progress, preflight_stage_started)
                {
                    reporter.complete_executor_admission(
                        "fixture_preflight_executor",
                        preflight_submitted_at,
                        started_at,
                    );
                }
                observe_fixture_stage(
                    preflight_progress.as_ref(),
                    "fixture_preflight_rows",
                    || {
                        let schema_version_before_marker =
                            connection.scalar_i64("PRAGMA schema_version")?;
                        connection.execute_batch(
                            "CREATE TABLE IF NOT EXISTS observer_measurement_fixture (
                         fixture_key TEXT PRIMARY KEY,
                         profile TEXT NOT NULL
                     )",
                        )?;
                        fixture_executor
                            .refresh_measurement_fixture_schema_identity(
                                connection.connection,
                                schema_version_before_marker,
                            )
                            .map_err(|_| SqliteOperationError::Failed)?;
                        let fixture_records = connection.scalar_i64(&format!(
                            "SELECT COUNT(*) FROM observer_measurement_fixture
                     WHERE fixture_key LIKE '{CURRENT_FIXTURE_KEY_PREFIX}'
                     OR fixture_key LIKE '{LEGACY_FIXTURE_KEY_PREFIX}'",
                        ))?;
                        let reserved_rows = fixture_reserved_row_count(connection)?;
                        Ok(fixture_records != 0 || reserved_rows != 0)
                    },
                )
            })
            .map_err(map_executor_error)?;
        if already_used {
            return Err(ObserverV1QueryError::FixtureProfileConflict);
        }

        let transaction_stage_started = progress
            .as_ref()
            .map(|reporter| reporter.start("fixture_transaction_executor_admission", 1));
        let transaction_submitted_at = Instant::now();
        let worker_progress = progress.clone();
        let execution = self.executor.execute(&context, move |mut work| {
            if let (Some(reporter), Some(started_at)) =
                (&worker_progress, transaction_stage_started)
            {
                reporter.complete_executor_admission(
                    "fixture_transaction_executor_admission",
                    transaction_submitted_at,
                    started_at,
                );
            }
            observe_fixture_stage(worker_progress.as_ref(), "fixture_membership_seed", || {
                Self::seed_membership_fixture(&mut work, profile, worker_progress.as_ref())
            })?;
            observe_fixture_stage(
                worker_progress.as_ref(),
                "fixture_refresh_history_seed",
                || {
                    Self::seed_refresh_job_fixture(
                        &mut work,
                        profile.retained_job_count,
                        worker_progress.as_ref(),
                    )
                },
            )?;
            let manifest =
                Self::verify_fixture_contents_with(&mut work, profile, worker_progress.as_ref())?;
            if manifest != expected_fixture_manifest(profile) {
                observe_fixture_stage(
                    worker_progress.as_ref(),
                    "fixture_transaction_rollback",
                    || work.rollback(),
                )?;
                return Ok((manifest, false));
            }
            observe_fixture_stage(
                worker_progress.as_ref(),
                "fixture_manifest_marker_insert",
                || {
                    work.execute_observer_measurement_batch(&format!(
                        "INSERT INTO observer_measurement_fixture (fixture_key, profile)
                     VALUES ('{FIXTURE_KEY}', '{profile_key}')"
                    ))
                },
            )?;
            observe_fixture_stage(
                worker_progress.as_ref(),
                "fixture_transaction_commit",
                || work.commit(),
            )?;
            Ok((manifest, true))
        });
        let (manifest, manifest_matches_profile) =
            execution.map_err(ObserverV1QueryError::Application)?;
        if !manifest_matches_profile {
            return Err(ObserverV1QueryError::FixtureManifestMismatch);
        }
        observe_fixture_stage(progress.as_ref(), "fixture_post_commit_ids", || {
            self.fixture_ids(context, profile, manifest)
        })
    }

    /// Checks an already seeded fixture without reseeding or accepting changed rows.
    #[cfg(feature = "observer-measurement")]
    pub fn validate_deterministic_fixture(
        &self,
        context: OperationContext,
        profile: ObserverMeasurementFixtureProfile,
    ) -> Result<ObserverMeasurementFixtureIds, ObserverV1QueryError> {
        self.validate_deterministic_fixture_inner(context, profile, None)
    }

    /// Validates a retained workload and reports bounded setup milestones.
    #[cfg(feature = "observer-measurement")]
    pub fn validate_deterministic_fixture_with_progress<F>(
        &self,
        context: OperationContext,
        profile: ObserverMeasurementFixtureProfile,
        progress: F,
    ) -> Result<ObserverMeasurementFixtureIds, ObserverV1QueryError>
    where
        F: Fn(ObserverMeasurementFixtureProgressEvent) + Send + Sync + 'static,
    {
        self.validate_deterministic_fixture_inner(
            context,
            profile,
            Some(FixtureProgressReporter::new(progress)),
        )
    }

    #[cfg(feature = "observer-measurement")]
    fn validate_deterministic_fixture_inner(
        &self,
        context: OperationContext,
        profile: ObserverMeasurementFixtureProfile,
        progress: Option<FixtureProgressReporter>,
    ) -> Result<ObserverMeasurementFixtureIds, ObserverV1QueryError> {
        validate_fixture_profile(profile)?;
        let seed_lock_started = progress
            .as_ref()
            .map(|reporter| reporter.start("fixture_seed_lock", 1));
        let _seed_guard = FIXTURE_SEED_LOCK
            .lock()
            .map_err(|_| ObserverV1QueryError::FixtureProfileConflict)?;
        if let (Some(reporter), Some(started_at)) = (&progress, seed_lock_started) {
            reporter.complete("fixture_seed_lock", 1, 1, started_at);
        }
        let expected_profile = fixture_profile_key(profile);
        let profile_stage_started = progress
            .as_ref()
            .map(|reporter| reporter.start("fixture_profile_executor_admission", 1));
        let profile_submitted_at = Instant::now();
        let profile_progress = progress.clone();
        let stored_profile = self
            .executor
            .with_connection(context.clone(), move |connection| {
                if let (Some(reporter), Some(started_at)) =
                    (&profile_progress, profile_stage_started)
                {
                    reporter.complete_executor_admission(
                        "fixture_profile_executor_admission",
                        profile_submitted_at,
                        started_at,
                    );
                }
                observe_fixture_stage(profile_progress.as_ref(), "fixture_profile_lookup", || {
                    connection
                        .scalar_text(&format!(
                            "SELECT COALESCE((SELECT profile FROM observer_measurement_fixture
                         WHERE fixture_key = '{FIXTURE_KEY}'), '')"
                        ))
                        .map(|profile| (!profile.is_empty()).then_some(profile))
                })
            })
            .map_err(map_executor_error)?;
        if stored_profile.as_deref() != Some(expected_profile.as_str()) {
            return Err(ObserverV1QueryError::FixtureProfileConflict);
        }
        let manifest = self.verify_fixture_contents(context.clone(), profile, progress.as_ref())?;
        if manifest != expected_fixture_manifest(profile) {
            return Err(ObserverV1QueryError::FixtureManifestMismatch);
        }
        observe_fixture_stage(progress.as_ref(), "fixture_post_commit_ids", || {
            self.fixture_ids(context, profile, manifest)
        })
    }

    #[cfg(feature = "observer-measurement")]
    fn fixture_ids(
        &self,
        context: OperationContext,
        profile: ObserverMeasurementFixtureProfile,
        manifest: ObserverMeasurementFixtureManifest,
    ) -> Result<ObserverMeasurementFixtureIds, ObserverV1QueryError> {
        let game_ids = (1..=profile.game_count).map(fixture_game_id).collect();
        let prior_game_ids = fixture_prior_game_ids(profile);
        let first_job_time = FIXTURE_JOB_BASE_TIME_MS;
        let last_job_time = first_job_time + profile.retained_job_count.saturating_sub(1) as i64;
        let get_job_run_id = if profile.retained_job_count == 0 {
            None
        } else {
            self.executor
                .with_connection(context, move |connection| {
                    connection
                        .scalar_text(&format!(
                            "SELECT COALESCE((
                                 SELECT job_run_id FROM job_run
                                 WHERE operation_type = 'library_refresh'
                                   AND CAST(created_at AS INTEGER) BETWEEN {first_job_time} AND {last_job_time}
                                 ORDER BY CAST(created_at AS INTEGER), job_run_id
                                 LIMIT 1
                             ), '')"
                        ))
                        .map(|value| (!value.is_empty()).then_some(value))
                })
                .map_err(map_executor_error)?
        };
        Ok(ObserverMeasurementFixtureIds {
            game_ids,
            prior_game_ids,
            get_job_run_id,
            manifest,
        })
    }

    #[cfg(feature = "observer-measurement")]
    fn verify_fixture_contents(
        &self,
        context: OperationContext,
        profile: ObserverMeasurementFixtureProfile,
        progress: Option<&FixtureProgressReporter>,
    ) -> Result<ObserverMeasurementFixtureManifest, ObserverV1QueryError> {
        let progress = progress.cloned();
        self.executor
            .with_connection(context, move |connection| {
                Self::verify_fixture_contents_with(connection, profile, progress.as_ref())
            })
            .map_err(map_executor_error)
    }

    /// Checks the measurement fixture by invariant group on one database connection.
    #[cfg(feature = "observer-measurement")]
    fn verify_fixture_contents_with<C>(
        connection: &mut C,
        profile: ObserverMeasurementFixtureProfile,
        progress: Option<&FixtureProgressReporter>,
    ) -> Result<ObserverMeasurementFixtureManifest, C::Error>
    where
        C: FixtureSqlReader,
    {
        let expected_prior_ids = fixture_prior_game_ids(profile);
        let memberships = observe_fixture_stage(progress, "fixture_verify_memberships", || {
            Self::fixture_membership_counts_with(connection, profile)
        })?;
        let roots = observe_fixture_stage(progress, "fixture_verify_roots", || {
            Self::fixture_root_counts_with(
                connection,
                profile,
                &expected_fixture_refresh_root_rows(profile),
            )
        })?;
        let refresh = observe_fixture_stage(progress, "fixture_verify_refresh_history", || {
            Self::fixture_refresh_counts_with(
                connection,
                profile,
                &expected_fixture_job_rows(profile),
            )
        })?;
        let active_prior_count = 1;
        let prior_ids_valid = observe_fixture_stage(progress, "fixture_verify_prior_ids", || {
            Self::verify_fixture_prior_game_ids_with(
                connection,
                &expected_prior_ids,
                active_prior_count,
                profile.identities_per_game,
            )
        })?;

        let expected_job_count = i64::try_from(profile.retained_job_count).unwrap_or(i64::MAX);
        let expected_root_count = expected_job_count.saturating_mul(2).saturating_add(1);
        let roots_valid = roots.valid_library_source_count == 1
            && roots.valid_base_root_count == 1
            && roots.valid_refresh_root_count == expected_job_count.saturating_mul(2)
            && roots.library_root_count == expected_root_count;
        let expected_game_count = i64::try_from(profile.game_count).unwrap_or(i64::MAX);
        let expected_membership_count = expected_game_count
            .saturating_mul(i64::try_from(profile.identities_per_game).unwrap_or(i64::MAX));
        let memberships_valid = memberships.active_game_count == expected_game_count
            && memberships.fixture_game_row_count == expected_game_count
            && memberships.exact_fixture_game_id_count == expected_game_count
            && memberships.fixture_redirect_row_count == 0
            && memberships.membership_count == expected_membership_count
            && memberships.identity_count == expected_membership_count
            && memberships.membership_identity_binding_count == expected_game_count
            && memberships.deterministic_membership_identity_count == expected_membership_count;
        let refresh_valid = refresh.job_relationship_count == expected_job_count
            && refresh.valid_job_relationship_count == expected_job_count
            && refresh.retained_job_count == expected_job_count
            && refresh.scan_run_count == expected_job_count
            && refresh.requested_target_count == expected_job_count.saturating_mul(2)
            && refresh.admitted_target_count == expected_job_count
            && refresh.excluded_target_count == expected_job_count
            && refresh.total_target_count == expected_job_count.saturating_mul(4)
            && refresh.retry_link_count
                == i64::try_from(profile.retained_job_count / 2).unwrap_or(i64::MAX)
            && refresh.total_retry_link_count
                == i64::try_from(profile.retained_job_count / 2).unwrap_or(i64::MAX)
            && refresh.total_admitted_target_count == expected_job_count
            && refresh.total_excluded_target_count == expected_job_count;
        let relationships_valid =
            roots_valid && memberships_valid && refresh_valid && prior_ids_valid;

        Ok(ObserverMeasurementFixtureManifest {
            profile_id: profile.profile_id.to_owned(),
            fixture_version: FIXTURE_VERSION,
            relationships_valid,
            active_game_count: usize::try_from(memberships.active_game_count).unwrap_or(usize::MAX),
            membership_count: usize::try_from(memberships.membership_count).unwrap_or(usize::MAX),
            identity_count: usize::try_from(memberships.identity_count).unwrap_or(usize::MAX),
            identities_per_game: profile.identities_per_game,
            game_title_length: profile.game_title_length,
            source_location_length: profile.source_location_length,
            membership_identity_binding_count: usize::try_from(
                memberships.membership_identity_binding_count,
            )
            .unwrap_or(usize::MAX),
            deterministic_membership_identity_count: usize::try_from(
                memberships.deterministic_membership_identity_count,
            )
            .unwrap_or(usize::MAX),
            library_root_count: usize::try_from(roots.library_root_count).unwrap_or(usize::MAX),
            retained_job_count: usize::try_from(refresh.retained_job_count).unwrap_or(usize::MAX),
            scan_run_count: usize::try_from(refresh.scan_run_count).unwrap_or(usize::MAX),
            requested_target_count: usize::try_from(refresh.requested_target_count)
                .unwrap_or(usize::MAX),
            admitted_target_count: usize::try_from(refresh.admitted_target_count)
                .unwrap_or(usize::MAX),
            excluded_target_count: usize::try_from(refresh.excluded_target_count)
                .unwrap_or(usize::MAX),
            retry_link_count: usize::try_from(refresh.retry_link_count).unwrap_or(usize::MAX),
            prior_lookup_count: profile.prior_lookup_count,
            prior_active_count: active_prior_count,
            prior_redirect_count: 1,
            prior_absent_count: profile.prior_lookup_count - 2,
        })
    }

    /// Counts active games, memberships, and deterministic identity bindings.
    #[cfg(feature = "observer-measurement")]
    fn fixture_membership_counts_with<C>(
        connection: &mut C,
        profile: ObserverMeasurementFixtureProfile,
    ) -> Result<FixtureMembershipCounts, C::Error>
    where
        C: FixtureSqlReader,
    {
        let active_game_count = connection.scalar_i64(
            "SELECT COUNT(*) FROM game_library_row WHERE substr(game_id, 1, 2) = '76'",
        )?;
        let fixture_game_row_count = connection
            .scalar_i64("SELECT COUNT(*) FROM game WHERE substr(game_id, 1, 2) = '76'")?;
        let mut exact_fixture_game_id_count = 0_i64;
        for batch_start in (1..=profile.game_count).step_by(128) {
            let batch_end = (batch_start + 127).min(profile.game_count);
            let expected_ids = (batch_start..=batch_end)
                .map(|index| format!("'{}'", fixture_game_id(index)))
                .collect::<Vec<_>>()
                .join(",");
            exact_fixture_game_id_count =
                exact_fixture_game_id_count.saturating_add(connection.scalar_i64(&format!(
                    "SELECT COUNT(*) FROM game WHERE game_id IN ({expected_ids})"
                ))?);
        }
        let fixture_redirect_row_count = connection.scalar_i64(
            "SELECT COUNT(*) FROM game_redirect
             WHERE substr(game_id, 1, 2) = '76'",
        )?;
        let membership_count = connection.scalar_i64(
            "SELECT COUNT(*) FROM game_membership WHERE substr(game_id, 1, 2) = '76'",
        )?;
        let identity_count = connection.scalar_i64(
            "SELECT COUNT(*) FROM content_identity
             WHERE is_current = 1 AND substr(game_content_id, 1, 2) = '77'",
        )?;
        let membership_identity_binding_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM game_library_row r
             WHERE substr(r.game_id, 1, 2) = '76'
               AND (SELECT COUNT(*) FROM game_membership m
                    JOIN content_identity i
                      ON i.game_content_id = m.game_content_id AND i.is_current = 1
                    WHERE m.game_id = r.game_id AND m.is_current = 1)
                   = {}",
            profile.identities_per_game,
        ))?;
        let zero_identity_prefix = "0".repeat(34);
        let root_display_name =
            fixture_field("Observer fixture", profile.source_location_length, 'r');
        let deterministic_membership_identity_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM game g
             JOIN game_library_row r ON r.game_id = g.game_id
             JOIN game_membership m
               ON m.game_id = g.game_id AND m.is_current = 1
             JOIN game_content c ON c.game_content_id = m.game_content_id
             JOIN game_content_source l
               ON l.game_content_id = c.game_content_id AND l.is_current = 1
             JOIN source_entry s ON s.source_entry_id = l.source_entry_id
             JOIN library_root root ON root.library_root_id = s.library_root_id
             JOIN content_identity i
               ON i.game_content_id = c.game_content_id AND i.is_current = 1
             WHERE substr(g.game_id, 1, 2) = '76'
               AND g.lifecycle_state = 'active'
               AND g.platform_id = 'nintendo.gb'
               AND length(g.fallback_title) = {game_title_length}
               AND length(r.display_title) = {game_title_length}
               AND length(r.search_text) = {game_title_length}
               AND r.content_count = {identities_per_game}
               AND r.source_count = {identities_per_game}
               AND substr(c.game_content_id, 3, 21) = substr(g.game_id, 3, 21)
               AND CAST(substr(c.game_content_id, 24, 9) AS INTEGER)
                   BETWEEN 1 AND {identities_per_game}
               AND m.game_membership_id = '79' || substr(c.game_content_id, 3)
               AND m.game_content_id = c.game_content_id
               AND c.platform_id = 'nintendo.gb'
               AND c.content_type = 'CartridgeImage'
               AND c.presence_state = 'available'
               AND c.identification_state = 'identified'
               AND c.grouping_revision = 1
               AND m.relationship = CASE
                   WHEN CAST(substr(c.game_content_id, 24, 9) AS INTEGER) = 1
                   THEN 'primary_content' ELSE 'regional_variant' END
               AND m.grouping_basis = CASE
                   WHEN CAST(substr(c.game_content_id, 24, 9) AS INTEGER) = 1
                   THEN 'provisional' ELSE 'explicit_relationship_evidence' END
               AND m.grouping_revision = 1
               AND l.game_content_source_id = '7a' || substr(c.game_content_id, 3)
               AND l.association_key = CASE
                   WHEN CAST(substr(c.game_content_id, 24, 9) AS INTEGER) = 1
                   THEN 'primary' ELSE 'variant' END
               AND l.game_content_id = c.game_content_id
               AND s.source_entry_id = '78' || substr(c.game_content_id, 3)
               AND s.library_root_id = '{FIXTURE_ROOT_ID}'
               AND length(s.display_name) = {game_title_length}
               AND length(s.display_location) = {source_location_length}
               AND length(s.relative_locator) = {source_location_length}
               AND i.content_identity_id = '7b' || substr(c.game_content_id, 3)
               AND i.scheme_id =
                   'argus.content.identity.nintendo-gb.cartridge.v1'
               AND i.identity_revision = 1
               AND length(i.identity_value) = 64
               AND substr(i.identity_value, 1, 34) = '{zero_identity_prefix}'
               AND substr(i.identity_value, 35, 21) = substr(g.game_id, 3, 21)
               AND substr(i.identity_value, 56, 9) =
                   substr(c.game_content_id, 24, 9)
               AND root.display_name = '{root_display_name}'
               AND root.safe_location_presentation = '{root_display_name}'",
            game_title_length = profile.game_title_length,
            identities_per_game = profile.identities_per_game,
            source_location_length = profile.source_location_length,
        ))?;

        Ok(FixtureMembershipCounts {
            active_game_count,
            fixture_game_row_count,
            exact_fixture_game_id_count,
            fixture_redirect_row_count,
            membership_count,
            identity_count,
            membership_identity_binding_count,
            deterministic_membership_identity_count,
        })
    }

    /// Counts the configured source and its base and per-job roots.
    #[cfg(feature = "observer-measurement")]
    fn fixture_root_counts_with<C>(
        connection: &mut C,
        profile: ObserverMeasurementFixtureProfile,
        expected_refresh_root_rows: &str,
    ) -> Result<FixtureRootCounts, C::Error>
    where
        C: FixtureSqlReader,
    {
        let library_root_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM library_root WHERE library_source_id = '{FIXTURE_SOURCE_ID}'"
        ))?;
        let valid_library_source_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM library_source
             WHERE library_source_id = '{FIXTURE_SOURCE_ID}'
               AND source_provider_type = 'local_filesystem'
               AND display_name = 'Observer measurement fixture'
               AND provider_config = '{{}}' AND config_revision = 1"
        ))?;
        let root_display_name =
            fixture_field("Observer fixture", profile.source_location_length, 'r');
        let valid_base_root_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM library_root
             WHERE library_root_id = '{FIXTURE_ROOT_ID}'
               AND library_source_id = '{FIXTURE_SOURCE_ID}'
               AND root_locator = '/observer/measurement-fixture'
               AND display_name = '{root_display_name}'
               AND safe_location_presentation = '{root_display_name}'
               AND availability_status = 'available' AND config_revision = 1"
        ))?;
        let valid_refresh_root_count = connection.scalar_i64(&format!(
            "WITH expected_roots(job_index, is_excluded) AS (
                 VALUES {expected_refresh_root_rows}
             )
             SELECT COUNT(*) FROM expected_roots e
             JOIN library_root r
               ON r.library_root_id = ('72' || printf(
                   '%030x', e.job_index * 2 + e.is_excluded + 1))
             WHERE r.library_source_id = '{FIXTURE_SOURCE_ID}'
               AND r.root_locator = CASE WHEN e.is_excluded = 1
                   THEN '/observer/measurement-excluded-' || printf('%06d', e.job_index)
                   ELSE '/observer/measurement-refresh-' || printf('%06d', e.job_index)
               END
               AND r.display_name = CASE WHEN e.is_excluded = 1
                   THEN 'Observer excluded ' || printf('%06d', e.job_index)
                   ELSE 'Observer refresh ' || printf('%06d', e.job_index)
               END
               AND r.safe_location_presentation = r.display_name
               AND r.availability_status = 'available' AND r.config_revision = 1"
        ))?;

        Ok(FixtureRootCounts {
            library_root_count,
            valid_library_source_count,
            valid_base_root_count,
            valid_refresh_root_count,
        })
    }

    /// Checks retained jobs, scans, targets, exclusions, and Retry edges.
    #[cfg(feature = "observer-measurement")]
    fn fixture_refresh_counts_with<C>(
        connection: &mut C,
        profile: ObserverMeasurementFixtureProfile,
        expected_job_rows: &str,
    ) -> Result<FixtureRefreshCounts, C::Error>
    where
        C: FixtureSqlReader,
    {
        let start = FIXTURE_JOB_BASE_TIME_MS;
        let end = start + profile.retained_job_count.saturating_sub(1) as i64;
        let retained_job_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM job_run WHERE operation_type = 'library_refresh'
             AND CAST(created_at AS INTEGER) BETWEEN {start} AND {end}"
        ))?;
        let scan_run_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM scan_run s JOIN job_run j USING (job_run_id)
             WHERE j.operation_type = 'library_refresh'
               AND CAST(j.created_at AS INTEGER) BETWEEN {start} AND {end}"
        ))?;
        let requested_target_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM library_scan_target t JOIN job_run j USING (job_run_id)
             WHERE j.operation_type = 'library_refresh'
               AND CAST(j.created_at AS INTEGER) BETWEEN {start} AND {end}
               AND t.target_kind = 'requested'"
        ))?;
        let admitted_target_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM library_scan_target t JOIN job_run j USING (job_run_id)
             WHERE j.operation_type = 'library_refresh'
               AND CAST(j.created_at AS INTEGER) BETWEEN {start} AND {end}
               AND t.target_kind = 'admitted' AND t.scan_run_id IS NOT NULL"
        ))?;
        let total_admitted_target_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM library_scan_target t JOIN job_run j USING (job_run_id)
             WHERE j.operation_type = 'library_refresh'
               AND CAST(j.created_at AS INTEGER) BETWEEN {start} AND {end}
               AND t.target_kind = 'admitted'"
        ))?;
        let excluded_target_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM library_scan_target t JOIN job_run j USING (job_run_id)
             WHERE j.operation_type = 'library_refresh'
               AND CAST(j.created_at AS INTEGER) BETWEEN {start} AND {end}
               AND t.target_kind = 'excluded'
               AND t.exclusion_reason = 'no_longer_configured'
               AND t.scan_run_id IS NULL"
        ))?;
        let total_excluded_target_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM library_scan_target t JOIN job_run j USING (job_run_id)
             WHERE j.operation_type = 'library_refresh'
               AND CAST(j.created_at AS INTEGER) BETWEEN {start} AND {end}
               AND t.target_kind = 'excluded'"
        ))?;
        let total_target_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM library_scan_target t JOIN job_run j USING (job_run_id)
             WHERE j.operation_type = 'library_refresh'
               AND CAST(j.created_at AS INTEGER) BETWEEN {start} AND {end}"
        ))?;
        let retry_link_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM job_retry_link l
             JOIN job_run source ON source.job_run_id = l.source_job_run_id
             JOIN job_run successor ON successor.job_run_id = l.successor_job_run_id
             WHERE CAST(source.created_at AS INTEGER) BETWEEN {start} AND {end}
               AND CAST(successor.created_at AS INTEGER) BETWEEN {start} AND {end}
        AND source.state = 'failed' AND successor.state = 'completed'
               AND CAST(successor.created_at AS INTEGER)
                   = CAST(source.created_at AS INTEGER) + 1
               AND EXISTS (SELECT 1 FROM scan_run s
                           WHERE s.job_run_id = source.job_run_id AND s.status = 'failed')
               AND EXISTS (SELECT 1 FROM scan_run s
                           WHERE s.job_run_id = successor.job_run_id
        AND s.status = 'complete')"
        ))?;
        let total_retry_link_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM job_retry_link l
             JOIN job_run source ON source.job_run_id = l.source_job_run_id
             JOIN job_run successor ON successor.job_run_id = l.successor_job_run_id
             WHERE CAST(source.created_at AS INTEGER) BETWEEN {start} AND {end}
               AND CAST(successor.created_at AS INTEGER) BETWEEN {start} AND {end}"
        ))?;
        let job_relationship_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM job_run j
             WHERE j.operation_type = 'library_refresh'
               AND CAST(j.created_at AS INTEGER) BETWEEN {start} AND {end}
               AND (SELECT COUNT(*) FROM scan_run s WHERE s.job_run_id = j.job_run_id) = 1
               AND (SELECT COUNT(*) FROM library_scan_target t
                    WHERE t.job_run_id = j.job_run_id AND t.target_kind = 'requested') = 2
               AND EXISTS (SELECT 1 FROM library_scan_target a
                           JOIN scan_run s ON s.scan_run_id = a.scan_run_id
                           JOIN library_scan_target r
                             ON r.job_run_id = a.job_run_id
                            AND r.historical_library_root_id = a.historical_library_root_id
                            AND r.target_kind = 'requested'
                           WHERE a.job_run_id = j.job_run_id
                             AND a.target_kind = 'admitted'
                             AND a.historical_library_root_id = s.historical_library_root_id)
               AND (SELECT COUNT(*) FROM library_scan_target a
                    WHERE a.job_run_id = j.job_run_id
                      AND a.target_kind = 'admitted'
                      AND a.scan_run_id IS NOT NULL) = 1
               AND EXISTS (SELECT 1 FROM library_scan_target e
                           JOIN library_scan_target r
                             ON r.job_run_id = e.job_run_id
                            AND r.historical_library_root_id = e.historical_library_root_id
                            AND r.target_kind = 'requested'
                           WHERE e.job_run_id = j.job_run_id
                             AND e.target_kind = 'excluded'
                             AND e.exclusion_reason = 'no_longer_configured'
                             AND e.scan_run_id IS NULL)
               AND (SELECT COUNT(*) FROM library_scan_target e
                    WHERE e.job_run_id = j.job_run_id
                      AND e.target_kind = 'excluded'
                      AND e.exclusion_reason = 'no_longer_configured'
                      AND e.scan_run_id IS NULL) = 1"
        ))?;
        let valid_job_relationship_count = connection.scalar_i64(&format!(
            "WITH expected_jobs(job_index, created_at) AS (
                 VALUES {expected_job_rows}
             )
             SELECT COUNT(*) FROM expected_jobs e
             JOIN job_run j ON CAST(j.created_at AS INTEGER) = e.created_at
             JOIN scan_run s ON s.job_run_id = j.job_run_id
             WHERE j.operation_type = 'library_refresh'
               AND j.state = CASE
                   WHEN e.job_index % 2 = 0
                    AND e.job_index + 1 < {jobs_count} THEN 'failed'
        ELSE 'completed' END
               AND (SELECT COUNT(*) FROM scan_run all_scans
                    WHERE all_scans.job_run_id = j.job_run_id) = 1
               AND s.historical_library_root_id =
                   ('72' || printf('%030x', e.job_index * 2 + 1))
               AND s.root_display_name =
                   ('Observer refresh ' || printf('%06d', e.job_index))
               AND s.safe_location_display =
                   ('/observer/measurement-refresh-' || printf('%06d', e.job_index))
               AND s.status = CASE
                   WHEN e.job_index % 2 = 0
                    AND e.job_index + 1 < {jobs_count} THEN 'failed'
        ELSE 'complete' END
               AND (SELECT COUNT(*) FROM library_scan_target t
                    WHERE t.job_run_id = j.job_run_id) = 4
               AND (SELECT COUNT(*) FROM library_scan_target t
                    WHERE t.job_run_id = j.job_run_id
                      AND t.target_kind = 'requested'
                      AND t.scan_run_id IS NULL
                      AND t.exclusion_reason IS NULL) = 2
               AND EXISTS (SELECT 1 FROM library_scan_target t
                           WHERE t.job_run_id = j.job_run_id
                             AND t.target_kind = 'requested'
                             AND t.historical_library_root_id =
                                 ('72' || printf('%030x', e.job_index * 2 + 1))
                             AND t.display_name =
                                 ('Observer refresh ' || printf('%06d', e.job_index))
                             AND t.safe_location_display =
                                 ('/observer/measurement-refresh-' || printf('%06d', e.job_index)))
               AND EXISTS (SELECT 1 FROM library_scan_target t
                           WHERE t.job_run_id = j.job_run_id
                             AND t.target_kind = 'requested'
                             AND t.historical_library_root_id =
                                 ('72' || printf('%030x', e.job_index * 2 + 2))
                             AND t.display_name =
                                 ('Observer excluded ' || printf('%06d', e.job_index))
                             AND t.safe_location_display =
                                 ('/observer/measurement-excluded-' || printf('%06d', e.job_index)))
               AND EXISTS (SELECT 1 FROM library_scan_target t
                           WHERE t.job_run_id = j.job_run_id
                             AND t.target_kind = 'admitted'
                             AND t.historical_library_root_id =
                                 ('72' || printf('%030x', e.job_index * 2 + 1))
                             AND t.display_name =
                                 ('Observer refresh ' || printf('%06d', e.job_index))
                             AND t.safe_location_display =
                                 ('/observer/measurement-refresh-' || printf('%06d', e.job_index))
                             AND t.scan_run_id = s.scan_run_id
                             AND t.exclusion_reason IS NULL)
               AND EXISTS (SELECT 1 FROM library_scan_target t
                           WHERE t.job_run_id = j.job_run_id
                             AND t.target_kind = 'excluded'
                             AND t.historical_library_root_id =
                                 ('72' || printf('%030x', e.job_index * 2 + 2))
                             AND t.display_name =
                                 ('Observer excluded ' || printf('%06d', e.job_index))
                             AND t.safe_location_display =
                                 ('/observer/measurement-excluded-' || printf('%06d', e.job_index))
                             AND t.exclusion_reason = 'no_longer_configured'
                             AND t.scan_run_id IS NULL)",
            jobs_count = profile.retained_job_count
        ))?;

        Ok(FixtureRefreshCounts {
            retained_job_count,
            scan_run_count,
            requested_target_count,
            admitted_target_count,
            total_admitted_target_count,
            excluded_target_count,
            total_excluded_target_count,
            total_target_count,
            retry_link_count,
            total_retry_link_count,
            job_relationship_count,
            valid_job_relationship_count,
        })
    }

    /// Checks the representative active, direct-redirect, and absent lookup IDs.
    #[cfg(feature = "observer-measurement")]
    fn verify_fixture_prior_game_ids_with<C>(
        connection: &mut C,
        expected_prior_ids: &[String],
        active_prior_count: usize,
        identities_per_game: usize,
    ) -> Result<bool, C::Error>
    where
        C: FixtureSqlReader,
    {
        let mut active_relationships_valid = true;
        for id in expected_prior_ids.iter().take(active_prior_count) {
            let active_row = connection.scalar_i64(&format!(
                "SELECT COUNT(*) FROM game_library_row WHERE game_id = '{id}'"
            ))?;
            let identity_binding = connection.scalar_i64(&format!(
                "SELECT COUNT(*) FROM game_membership m
                 JOIN content_identity i ON i.game_content_id = m.game_content_id
                 WHERE m.game_id = '{id}' AND m.is_current = 1 AND i.is_current = 1"
            ))?;
            active_relationships_valid &= active_row == 1
                && identity_binding == i64::try_from(identities_per_game).unwrap_or(i64::MAX);
        }
        let first_game_id = fixture_game_id(1);
        let direct_target = connection.scalar_text(&format!(
            "SELECT COALESCE((SELECT canonical_game_id FROM game_redirect
             WHERE game_id = '{FIXTURE_REDIRECT_SOURCE_ID}'), '')"
        ))?;
        let redirect_source_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM game WHERE game_id = '{FIXTURE_REDIRECT_SOURCE_ID}'
             AND lifecycle_state = 'redirected'"
        ))?;
        let target_redirect_count = connection.scalar_i64(&format!(
            "SELECT COUNT(*) FROM game_redirect WHERE game_id = '{first_game_id}'"
        ))?;
        let absent_count = connection.scalar_i64(
            "SELECT (SELECT COUNT(*) FROM game WHERE substr(game_id, 1, 2) = '74')
                 + (SELECT COUNT(*) FROM game_redirect
                    WHERE substr(game_id, 1, 2) = '74')",
        )?;
        Ok(active_relationships_valid
            && direct_target == first_game_id
            && redirect_source_count == 1
            && target_redirect_count == 0
            && absent_count == 0)
    }

    #[cfg(feature = "observer-measurement")]
    fn seed_membership_fixture(
        work: &mut super::unit_of_work::SqliteUnitOfWork<'_>,
        profile: ObserverMeasurementFixtureProfile,
        progress: Option<&FixtureProgressReporter>,
    ) -> Result<(), ApplicationPortError> {
        let root_display_name =
            fixture_field("Observer fixture", profile.source_location_length, 'r');
        observe_fixture_stage(progress, "membership_root_rows", || {
            work.execute_observer_measurement_batch(&format!(
                "INSERT INTO library_source (
                 library_source_id, source_provider_type, display_name,
                 provider_config, config_revision, created_at, updated_at
             ) VALUES (
                 '{FIXTURE_SOURCE_ID}', 'local_filesystem',
                 'Observer measurement fixture', '{{}}', 1, '1', '1'
             );
             INSERT INTO library_root (
                 library_root_id, library_source_id, root_locator,
                 display_name, safe_location_presentation,
                 availability_status, config_revision, created_at, updated_at
             ) VALUES (
                 '{FIXTURE_ROOT_ID}', '{FIXTURE_SOURCE_ID}',
                 '/observer/measurement-fixture', '{root_display_name}',
                 '{root_display_name}', 'available', 1, '1', '1'
             );"
            ))
        })?;
        let batch_count = profile.game_count.div_ceil(128);
        let batch_started =
            progress.map(|reporter| reporter.start("membership_insert_batches", batch_count));
        let mut completed_batches = 0;
        for start in (1..=profile.game_count).step_by(128) {
            let end = (start + 127).min(profile.game_count);
            work.execute_observer_measurement_batch(&membership_fixture_batch(
                start, end, profile,
            ))?;
            completed_batches += 1;
            if let (Some(reporter), Some(started_at)) = (progress, batch_started) {
                reporter.progress(
                    "membership_insert_batches",
                    completed_batches,
                    batch_count,
                    started_at,
                );
            }
        }
        if let (Some(reporter), Some(started_at)) = (progress, batch_started) {
            reporter.complete(
                "membership_insert_batches",
                completed_batches,
                batch_count,
                started_at,
            );
        }
        let first_game_id = fixture_game_id(1);
        observe_fixture_stage(progress, "membership_redirect_rows", || {
            work.execute_observer_measurement_batch(&format!(
                "INSERT INTO game (
                 game_id, platform_id, lifecycle_state, grouping_revision,
                 fallback_title, fallback_title_provenance, hydration_state,
                 created_at, updated_at
             ) VALUES (
                 '{FIXTURE_REDIRECT_SOURCE_ID}', 'nintendo.gb', 'redirected', 1,
                 'Observer redirect source', 'local_fallback',
                 'partially_hydrated', '1', '1'
             );
             INSERT INTO game_redirect (game_id, canonical_game_id, created_at)
             VALUES ('{FIXTURE_REDIRECT_SOURCE_ID}', '{first_game_id}', '1');"
            ))
        })?;
        Ok(())
    }

    #[cfg(feature = "observer-measurement")]
    fn seed_refresh_job_fixture(
        work: &mut super::unit_of_work::SqliteUnitOfWork<'_>,
        retained_job_count: usize,
        progress: Option<&FixtureProgressReporter>,
    ) -> Result<(), ApplicationPortError> {
        let root_rows = refresh_fixture_roots(retained_job_count);
        observe_fixture_stage(progress, "retained_refresh_roots", || {
            work.execute_observer_measurement_batch(&root_rows)
        })?;
        let mut jobs = Vec::with_capacity(retained_job_count);
        let jobs_started =
            progress.map(|reporter| reporter.start("retained_refresh_jobs", retained_job_count));
        for index in 0..retained_job_count {
            let created_at = FIXTURE_JOB_BASE_TIME_MS + index as i64;
            let admitted_root_text = fixture_refresh_root_id(index, false);
            let excluded_root_text = fixture_refresh_root_id(index, true);
            let admitted_root_id = LibraryRootId::try_from(admitted_root_text.as_str())
                .expect("the measurement fixture root identity is valid");
            let excluded_root_id = LibraryRootId::try_from(excluded_root_text.as_str())
                .expect("the measurement fixture root identity is valid");
            let admitted_name = format!("Observer refresh {index:06}");
            let excluded_name = format!("Observer excluded {index:06}");
            let admitted_path = format!("/observer/measurement-refresh-{index:06}");
            let excluded_path = format!("/observer/measurement-excluded-{index:06}");
            let job_run_id = work.job_runs().insert(argus_application::NewJobRun::new(
                "library_refresh",
                created_at,
            ))?;
            work.job_runs().insert_library_refresh_intent(
                job_run_id,
                LibraryRefreshTrigger::Manual,
                RefreshMode::EligibleOnly,
                &[admitted_root_id, excluded_root_id],
            )?;
            work.library_scan_admission_context()
                .insert(NewLibraryScanAdmissionContext::new(
                    job_run_id,
                    LibraryScanInvocationKind::InitialLibraryRefresh,
                    None,
                ))?;
            let scan_run_id = work.scan_runs().insert(NewScanRun::new(
                job_run_id,
                admitted_root_id,
                RootLocator::from_provider(admitted_path.clone()),
                admitted_name.clone(),
                admitted_path.clone(),
                1,
                1,
                created_at,
            ))?;
            for (root_id, name, path) in [
                (admitted_root_id, &admitted_name, &admitted_path),
                (excluded_root_id, &excluded_name, &excluded_path),
            ] {
                work.library_scan_targets()
                    .insert(NewLibraryScanTarget::new(
                        job_run_id,
                        LibraryScanTargetKind::Requested,
                        root_id,
                        name.clone(),
                        path.clone(),
                        None,
                        None,
                    ))?;
            }
            work.library_scan_targets()
                .insert(NewLibraryScanTarget::new(
                    job_run_id,
                    LibraryScanTargetKind::Admitted,
                    admitted_root_id,
                    admitted_name,
                    admitted_path,
                    Some(scan_run_id),
                    None,
                ))?;
            work.library_scan_targets()
                .insert(NewLibraryScanTarget::new(
                    job_run_id,
                    LibraryScanTargetKind::Excluded,
                    excluded_root_id,
                    excluded_name,
                    excluded_path,
                    None,
                    Some(argus_application::LibraryScanAdmissionExclusion::new(
                        excluded_root_id,
                        argus_application::LibraryScanTargetExclusionReason::NoLongerConfigured,
                        None,
                        None,
                    )),
                ))?;
            work.job_runs()
                .set_state(job_run_id, JobRunState::Running, created_at + 1)?;
            jobs.push((job_run_id, scan_run_id));
            let completed_jobs = index + 1;
            if let (Some(reporter), Some(started_at)) = (progress, jobs_started) {
                reporter.progress(
                    "retained_refresh_jobs",
                    completed_jobs,
                    retained_job_count,
                    started_at,
                );
            }
        }
        if let (Some(reporter), Some(started_at)) = (progress, jobs_started) {
            reporter.complete(
                "retained_refresh_jobs",
                retained_job_count,
                retained_job_count,
                started_at,
            );
        }
        let retry_pair_count = jobs.len() / 2;
        let retry_pairs_started =
            progress.map(|reporter| reporter.start("retry_link_pairs", retry_pair_count));
        for (pair_index, pair) in jobs.as_chunks::<2>().0.iter().enumerate() {
            let (source_job, source_scan) = pair[0];
            let (successor_job, successor_scan) = pair[1];
            let terminal_at = FIXTURE_JOB_BASE_TIME_MS
                + i64::try_from(pair_index * 2).expect("fixture index fits in i64")
                + 2;
            work.scan_runs().set_status(
                source_scan,
                argus_application::ScanRunStatus::Failed,
                Some(terminal_at),
                None,
            )?;
            work.job_runs().set_terminal_failure(
                source_job,
                JobRunState::Failed,
                Some("ARGUS.V1.RUNTIME.STALE_INSTANCE".to_owned()),
                Some("observer measurement fixture retry source".to_owned()),
                terminal_at + 1,
            )?;
            // Terminal Retry successors stay stable across normal startup recovery.
            // Recovery abandons stale active jobs, which would change a retained fixture.
            let successor_completed_at = terminal_at + 2;
            work.scan_runs().set_status(
                successor_scan,
                argus_application::ScanRunStatus::Complete,
                Some(successor_completed_at),
                None,
            )?;
            work.job_runs().set_state(
                successor_job,
                JobRunState::Completed,
                successor_completed_at,
            )?;
            work.job_runs()
                .insert_retry_link(source_job, successor_job)?;
            let completed_pairs = pair_index + 1;
            if let (Some(reporter), Some(started_at)) = (progress, retry_pairs_started) {
                reporter.progress(
                    "retry_link_pairs",
                    completed_pairs,
                    retry_pair_count,
                    started_at,
                );
            }
        }
        if let (Some(reporter), Some(started_at)) = (progress, retry_pairs_started) {
            reporter.complete(
                "retry_link_pairs",
                retry_pair_count,
                retry_pair_count,
                started_at,
            );
        }
        Ok(())
    }
}

fn map_resource_sqlite_error(error: rusqlite::Error) -> ObserverV1QueryError {
    match super::errors::operation_error(&error) {
        SqliteOperationError::Locked => ObserverV1QueryError::Busy,
        SqliteOperationError::Application(error) => ObserverV1QueryError::Application(error),
        SqliteOperationError::Constraint | SqliteOperationError::Failed => {
            ObserverV1QueryError::Executor(SqliteExecutorError::Internal)
        }
    }
}

enum ObserverSnapshotError {
    Executor(SqliteOperationError),
    Query(ObserverV1QueryError),
}

impl From<ObserverV1QueryError> for ObserverSnapshotError {
    fn from(error: ObserverV1QueryError) -> Self {
        Self::Query(error)
    }
}

fn with_observer_snapshot<T>(
    executor: &SqliteDatabaseExecutor,
    connection: &mut super::connection::SqliteConnection<'_>,
    cancellation: &ObserverCancellationHandle,
    callback: impl for<'work> FnOnce(
        &mut super::unit_of_work::SqliteUnitOfWork<'work>,
    ) -> Result<T, ObserverV1QueryError>,
) -> Result<T, ObserverSnapshotError> {
    let result = executor
        .with_observer_snapshot(connection, cancellation, |mut work| Ok(callback(&mut work)))
        .map_err(ObserverSnapshotError::Executor)?;
    result.map_err(ObserverSnapshotError::Query)
}

pub(super) fn run_observer_snapshot_unit<T, F>(
    executor: &SqliteDatabaseExecutor,
    context: OperationContext,
    request: Arc<ObserverRequestPermit>,
    cancellation: ObserverCancellationHandle,
    callback: F,
) -> Result<T, ObserverV1QueryError>
where
    T: Send + 'static,
    F: for<'work> FnOnce(
            &mut super::unit_of_work::SqliteUnitOfWork<'work>,
        ) -> Result<T, ObserverV1QueryError>
        + Send
        + 'static,
{
    let worker_executor = executor.clone();
    let worker_cancellation = cancellation.clone();
    executor
        .with_observer_connection_in_request(context, cancellation, request, move |connection| {
            match with_observer_snapshot(
                &worker_executor,
                connection,
                &worker_cancellation,
                callback,
            ) {
                Ok(result) => Ok(Ok(result)),
                Err(ObserverSnapshotError::Executor(error)) => Err(error),
                Err(ObserverSnapshotError::Query(error)) => Ok(Err(error)),
            }
        })
        .map_err(map_executor_error)?
}

#[cfg(test)]
fn run_observer_snapshot_unit_diagnostic<T, F>(
    executor: &SqliteDatabaseExecutor,
    context: OperationContext,
    request: Arc<ObserverRequestPermit>,
    cancellation: ObserverCancellationHandle,
    descriptor: FullMembershipExecutionUnitDescriptor,
    callback: F,
) -> Result<T, ObserverV1QueryError>
where
    T: Send + 'static,
    F: for<'work> FnOnce(
            &mut super::unit_of_work::SqliteUnitOfWork<'work>,
        ) -> Result<T, ObserverV1QueryError>
        + Send
        + 'static,
{
    if !cancellation.full_membership_diagnostics_enabled_for_tests() {
        return run_observer_snapshot_unit(executor, context, request, cancellation, callback);
    }
    let Some(event) = begin_full_membership_execution_unit(descriptor) else {
        return run_observer_snapshot_unit(executor, context, request, cancellation, callback);
    };
    let dispatched_at = Instant::now();
    let worker_finished_for_caller = Arc::new(Mutex::new(None));
    let worker_finished_for_worker = Arc::clone(&worker_finished_for_caller);
    let event_for_worker = Arc::clone(&event);
    let worker_executor = executor.clone();
    let worker_cancellation = cancellation.clone();
    let execution_result = executor
        .with_observer_connection_in_request(context, cancellation, request, move |connection| {
            let worker_started_at = Instant::now();
            if let Ok(mut event) = event_for_worker.lock() {
                event.queue_wait_ns =
                    Some(diagnostic_interval_ns(dispatched_at, worker_started_at));
                event.outcome = "running";
            }

            let snapshot_started_at = Instant::now();
            let mut snapshot_ready_at = None;
            let mut callback_finished_at = None;
            let snapshot_result = with_observer_snapshot(
                &worker_executor,
                connection,
                &worker_cancellation,
                |work| {
                    snapshot_ready_at = Some(Instant::now());
                    let result = callback(work);
                    callback_finished_at = Some(Instant::now());
                    result
                },
            );
            let worker_finished_at = Instant::now();
            if let Ok(mut finished_at) = worker_finished_for_worker.lock() {
                *finished_at = Some(worker_finished_at);
            }
            if let Ok(mut event) = event_for_worker.lock() {
                event.worker_execution_ns = Some(diagnostic_interval_ns(
                    worker_started_at,
                    worker_finished_at,
                ));
                event.snapshot_acquisition_ns = snapshot_ready_at
                    .map(|ready_at| diagnostic_interval_ns(snapshot_started_at, ready_at));
                event.callback_work_ns =
                    snapshot_ready_at
                        .zip(callback_finished_at)
                        .map(|(started_at, finished_at)| {
                            diagnostic_interval_ns(started_at, finished_at)
                        });
                event.snapshot_cleanup_ns = callback_finished_at
                    .map(|finished_at| diagnostic_interval_ns(finished_at, worker_finished_at));
                event.sqlite_progress_callbacks =
                    Some(worker_cancellation.sqlite_progress_callback_count_for_tests());
            }

            match snapshot_result {
                Ok(result) => Ok(Ok(result)),
                Err(ObserverSnapshotError::Executor(error)) => Err(error),
                Err(ObserverSnapshotError::Query(error)) => Ok(Err(error)),
            }
        })
        .map_err(map_executor_error);
    let executor_returned_at = Instant::now();
    let result = match execution_result {
        Ok(result) => result,
        Err(error) => Err(error),
    };

    if let Ok(mut event) = event.lock() {
        event.executor_cleanup_ns = worker_finished_for_caller
            .lock()
            .ok()
            .and_then(|finished_at| *finished_at)
            .map(|finished_at| diagnostic_interval_ns(finished_at, executor_returned_at));
        match &result {
            Ok(_) => event.outcome = "success",
            Err(error) => {
                event.outcome = "failure";
                let mut message = format!("{error:?}").chars().take(160).collect::<String>();
                if message.len() == 160 {
                    message.push('…');
                }
                event.error = Some(message);
            }
        }
    }
    finish_full_membership_execution_unit(&event);
    result
}

#[cfg(test)]
macro_rules! run_membership_snapshot_unit {
    ($descriptor:expr, $executor:expr, $context:expr, $request:expr, $cancellation:expr, $callback:expr $(,)?) => {
        run_observer_snapshot_unit_diagnostic(
            $executor,
            $context,
            $request,
            $cancellation,
            $descriptor,
            $callback,
        )
    };
}

#[cfg(not(test))]
macro_rules! run_membership_snapshot_unit {
    ($descriptor:expr, $executor:expr, $context:expr, $request:expr, $cancellation:expr, $callback:expr $(,)?) => {
        run_observer_snapshot_unit($executor, $context, $request, $cancellation, $callback)
    };
}

fn map_bounded_library_page_error(
    error: super::logical::BoundedLibraryPageError,
) -> ObserverV1QueryError {
    match error {
        super::logical::BoundedLibraryPageError::Application(error) => {
            ObserverV1QueryError::Application(error)
        }
        super::logical::BoundedLibraryPageError::Persistence(error) => {
            ObserverV1QueryError::Application(ApplicationPortError::Persistence(error))
        }
        super::logical::BoundedLibraryPageError::ResourceLimitExceeded => {
            ObserverV1QueryError::ResourceLimitExceeded
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn read_all_active_membership(
    executor: &SqliteDatabaseExecutor,
    context: OperationContext,
    request: Arc<ObserverRequestPermit>,
    limits: ObserverV1ResourceLimits,
    cancellation: &ObserverCancellationHandle,
    prior_game_ids: &[GameId],
    trace_id: argus_application::TraceId,
    before_detail_reads: impl Fn(),
) -> Result<Vec<u8>, ObserverV1QueryError> {
    #[cfg(test)]
    let mut diagnostics = FullMembershipPhaseDiagnostics::default();
    #[cfg(feature = "observer-measurement")]
    cancellation.mark_measurement_phase(ObserverMeasurementPhase::Sql);
    let first_query = membership_query(None, limits.membership_page_size)?;
    #[cfg(test)]
    let first_page_started = Instant::now();
    let first = run_membership_snapshot_unit!(
        FullMembershipExecutionUnitDescriptor {
            kind: "initial_membership_page",
            ordinal: 0,
            cardinality: limits.membership_page_size as usize,
            sql_statement_identity: "membership.page.initial.v2",
        },
        executor,
        context.clone(),
        Arc::clone(&request),
        cancellation.clone(),
        move |work| {
            work.logical_content()
                .list_games_identity_revision_fenced_bounded(
                    &first_query,
                    None,
                    limits.max_scalar_field_bytes,
                    MAX_OBSERVER_V1_MEMBERSHIP_PAGE_PROJECTION_BYTES,
                )
                .map_err(map_bounded_library_page_error)
        },
    )?;
    #[cfg(test)]
    {
        diagnostics.page_enumeration_ns = diagnostics
            .page_enumeration_ns
            .saturating_add(elapsed_diagnostic_ns(first_page_started));
        diagnostics.page_query_count += 1;
    }
    let view_token = first.view_token().clone();
    let identity_membership_revision = first.identity_membership_revision();
    let query_contract_version = first.query_contract_version();
    if identity_membership_revision <= 0 || query_contract_version <= 0 {
        return Err(ObserverV1QueryError::InvalidMembershipResult);
    }

    // Enumerate only bounded Game identities before loading any nested detail.
    // This lets the following SQL preflight see the exact V2 result scope.
    let mut page = first;
    let mut active_game_ids = HashSet::new();
    let mut enumerated_game_ids = Vec::new();
    let mut page_count = 0_u64;
    loop {
        if cancellation.is_cancelled() {
            return Err(ObserverV1QueryError::Cancelled);
        }
        if page.view_token() != &view_token
            || page.identity_membership_revision() != identity_membership_revision
            || page.query_contract_version() != query_contract_version
            || page.page().items().len() > limits.membership_page_size as usize
        {
            return Err(ObserverV1QueryError::InvalidMembershipResult);
        }
        page_count = page_count
            .checked_add(1)
            .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
        let next_cursor = page.page().next_cursor().cloned();
        if page.page().items().is_empty() && next_cursor.is_some() {
            return Err(ObserverV1QueryError::InvalidMembershipResult);
        }
        for row in page.page().items() {
            if cancellation.is_cancelled() {
                return Err(ObserverV1QueryError::Cancelled);
            }
            if enumerated_game_ids.len() >= limits.max_membership_game_count {
                return Err(ObserverV1QueryError::ResourceLimitExceeded);
            }
            let game_id = row.game_id();
            try_reserve_set(&mut active_game_ids, 1)?;
            if !active_game_ids.insert(game_id) {
                return Err(ObserverV1QueryError::InvalidMembershipResult);
            }
            try_reserve_vec(&mut enumerated_game_ids, 1)?;
            enumerated_game_ids.push(game_id);
        }
        let Some(cursor) = next_cursor else {
            break;
        };
        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Sql);
        let query = membership_query(Some(cursor), limits.membership_page_size)?;
        let page_view_token = view_token.clone();
        #[cfg(test)]
        let next_page_started = Instant::now();
        page = run_membership_snapshot_unit!(
            FullMembershipExecutionUnitDescriptor {
                kind: "subsequent_membership_page",
                ordinal: page_count as usize,
                cardinality: limits.membership_page_size as usize,
                sql_statement_identity: "membership.page.cursor.v2",
            },
            executor,
            context.clone(),
            Arc::clone(&request),
            cancellation.clone(),
            move |work| {
                work.logical_content()
                    .list_games_identity_revision_fenced_bounded(
                        &query,
                        Some(&page_view_token),
                        limits.max_scalar_field_bytes,
                        MAX_OBSERVER_V1_MEMBERSHIP_PAGE_PROJECTION_BYTES,
                    )
                    .map_err(map_bounded_library_page_error)
            },
        )?;
        #[cfg(test)]
        {
            diagnostics.page_enumeration_ns = diagnostics
                .page_enumeration_ns
                .saturating_add(elapsed_diagnostic_ns(next_page_started));
            diagnostics.page_query_count += 1;
        }
    }
    drop(page);

    let expected_view_token = view_token.clone();
    let verify_query = membership_query(None, limits.membership_page_size)?;
    #[cfg(test)]
    let resource_preflight_started = Instant::now();
    #[cfg(test)]
    let verify_unit_started = Instant::now();
    let verification_page = run_membership_snapshot_unit!(
        FullMembershipExecutionUnitDescriptor {
            kind: "view_verification",
            ordinal: 0,
            cardinality: enumerated_game_ids.len(),
            sql_statement_identity: "membership.view_verification.v2",
        },
        executor,
        context.clone(),
        Arc::clone(&request),
        cancellation.clone(),
        move |work| {
            work.logical_content()
                .list_games_identity_revision_fenced_bounded(
                    &verify_query,
                    None,
                    limits.max_scalar_field_bytes,
                    MAX_OBSERVER_V1_MEMBERSHIP_PAGE_PROJECTION_BYTES,
                )
                .map_err(map_bounded_library_page_error)
        },
    )?;
    if verification_page.view_token() != &expected_view_token
        || verification_page.identity_membership_revision() != identity_membership_revision
        || verification_page.query_contract_version() != query_contract_version
    {
        return Err(ObserverV1QueryError::Application(
            ApplicationPortError::LibraryViewTokenInvalid,
        ));
    }
    drop(verification_page);
    #[cfg(test)]
    {
        diagnostics.resource_preflight_execution_unit_count += 1;
        diagnostics.resource_preflight_max_unit_ns = elapsed_diagnostic_ns(verify_unit_started);
        diagnostics.resource_preflight_max_batch_games = 1;
    }

    let mut active_usage = GameScopeResourceUsage::default();
    for (_batch_ordinal, game_id_batch) in
        (0..).zip(enumerated_game_ids.chunks(RESOURCE_PREFLIGHT_MAX_GAMES_PER_WORK_UNIT))
    {
        if cancellation.is_cancelled() {
            return Err(ObserverV1QueryError::Cancelled);
        }
        let batch = game_id_batch.to_vec();
        #[cfg(test)]
        let preflight_unit_started = Instant::now();
        let usage = run_membership_snapshot_unit!(
            FullMembershipExecutionUnitDescriptor {
                kind: "resource_preflight_batch",
                ordinal: _batch_ordinal,
                cardinality: game_id_batch.len(),
                sql_statement_identity: "membership.resource_preflight_batch.v2",
            },
            executor,
            context.clone(),
            Arc::clone(&request),
            cancellation.clone(),
            move |work| {
                let transaction = work.transaction_mut().map_err(|error| {
                    ObserverV1QueryError::Application(ApplicationPortError::Persistence(error))
                })?;
                preflight_active_membership_batch(transaction, limits, &batch)
            },
        )?;
        #[cfg(test)]
        {
            diagnostics.resource_preflight_execution_unit_count += 1;
            diagnostics.resource_preflight_max_unit_ns = diagnostics
                .resource_preflight_max_unit_ns
                .max(elapsed_diagnostic_ns(preflight_unit_started));
            diagnostics.resource_preflight_max_batch_games = diagnostics
                .resource_preflight_max_batch_games
                .max(game_id_batch.len());
        }
        add_game_scope_usage(&mut active_usage, usage)?;
        if !active_usage.within_membership_limits(limits) {
            return Err(ObserverV1QueryError::ResourceLimitExceeded);
        }
    }
    if active_usage.game_count != enumerated_game_ids.len() {
        return Err(ObserverV1QueryError::InvalidMembershipResult);
    }
    if !membership_payload_within_limits(
        active_usage,
        GameScopeResourceUsage::default(),
        limits,
        prior_game_ids.len(),
        0,
    )? {
        return Err(ObserverV1QueryError::ResourceLimitExceeded);
    }
    #[cfg(test)]
    {
        diagnostics.resource_preflight_ns = diagnostics
            .resource_preflight_ns
            .saturating_add(elapsed_diagnostic_ns(resource_preflight_started));
    }
    before_detail_reads();

    let mut game_ids = Vec::new();
    try_reserve_vec(&mut game_ids, enumerated_game_ids.len())?;
    let mut member_identity_bindings = Vec::new();
    try_reserve_vec(&mut member_identity_bindings, enumerated_game_ids.len())?;
    let mut seen_identity_tuples = HashSet::<ObserverIdentityTuple>::new();
    try_reserve_set(&mut seen_identity_tuples, active_usage.identity_total)?;
    let mut observed_usage = GameScopeResourceUsage::default();
    for (_detail_ordinal, game_id) in (0..).zip(enumerated_game_ids) {
        if cancellation.is_cancelled() {
            return Err(ObserverV1QueryError::Cancelled);
        }
        let requested_game_id = game_id.to_string();
        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Sql);
        #[cfg(test)]
        let detail_started = Instant::now();
        let detail_view_token = view_token.clone();
        let detail_raw_id = requested_game_id.clone();
        let usage_before_detail = observed_usage;
        let prior_lookup_count = prior_game_ids.len();
        #[cfg(feature = "test-support")]
        let detail_read_counter = cancellation.clone();
        let (usage, detail) = run_membership_snapshot_unit!(
            FullMembershipExecutionUnitDescriptor {
                kind: "member_detail",
                ordinal: _detail_ordinal,
                cardinality: 1,
                sql_statement_identity: "membership.member_detail.v2",
            },
            executor,
            context.clone(),
            Arc::clone(&request),
            cancellation.clone(),
            move |work| {
                let usage = {
                    let transaction = work.transaction_mut().map_err(|error| {
                        ObserverV1QueryError::Application(ApplicationPortError::Persistence(error))
                    })?;
                    let usage = read_game_scope_resource_usage(
                        transaction,
                        "SELECT ?1 AS game_id",
                        [&detail_raw_id],
                    )?;
                    if usage.game_count != 1 || !usage.within_game_limits(limits) {
                        return Err(ObserverV1QueryError::ResourceLimitExceeded);
                    }
                    usage
                };
                // The request-wide preflight ran in an earlier snapshot. Recheck
                // this Game and the running aggregate before loading its V2 detail.
                let mut projected_usage = usage_before_detail;
                add_game_scope_usage(&mut projected_usage, usage)?;
                if !projected_usage.within_membership_limits(limits)
                    || !membership_payload_within_limits(
                        projected_usage,
                        GameScopeResourceUsage::default(),
                        limits,
                        prior_lookup_count,
                        0,
                    )?
                {
                    return Err(ObserverV1QueryError::ResourceLimitExceeded);
                }
                #[cfg(feature = "test-support")]
                detail_read_counter.record_membership_detail_read_attempt_for_tests();
                let detail = work
                    .logical_content()
                    .get_game_identity_revision_fenced(game_id, &detail_view_token)
                    .map_err(ObserverV1QueryError::Application)?;
                Ok((usage, detail))
            },
        )?;
        add_game_scope_usage(&mut observed_usage, usage)?;
        if !observed_usage.within_membership_limits(limits)
            || !membership_payload_within_limits(
                observed_usage,
                GameScopeResourceUsage::default(),
                limits,
                prior_game_ids.len(),
                0,
            )?
        {
            return Err(ObserverV1QueryError::ResourceLimitExceeded);
        }
        try_reserve_set(&mut seen_identity_tuples, usage.identity_per_game)?;
        #[cfg(test)]
        {
            diagnostics.detail_retrieval_ns = diagnostics
                .detail_retrieval_ns
                .saturating_add(elapsed_diagnostic_ns(detail_started));
            diagnostics.detail_read_count += 1;
        }
        #[cfg(test)]
        let assembly_started = Instant::now();
        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Assembly);
        #[cfg(feature = "observer-measurement")]
        if cancellation.wait_for_measurement_phase_gate(ObserverMeasurementPhase::Assembly) {
            return Err(ObserverV1QueryError::Cancelled);
        }
        let binding = member_identity_binding(requested_game_id.clone(), detail, trace_id)?;
        if let MemberIdentityResultDto::Found {
            content_identities, ..
        } = &binding.result
        {
            append_unique_member_identity_tuples(content_identities, &mut seen_identity_tuples)?;
        }
        member_identity_bindings.push(binding);
        game_ids.push(requested_game_id);
        #[cfg(test)]
        {
            diagnostics.membership_assembly_ns = diagnostics
                .membership_assembly_ns
                .saturating_add(elapsed_diagnostic_ns(assembly_started));
            diagnostics.membership_assembly_count += 1;
        }
    }

    // The uniqueness check is complete; release its index before prior-ID
    // projection and response serialization begin.
    drop(seen_identity_tuples);

    let mut prior_lookups = Vec::new();
    try_reserve_vec(&mut prior_lookups, prior_game_ids.len())?;
    let mut prior_lookup_allocation_bytes = 0_usize;
    let mut prior_usage_observed = GameScopeResourceUsage::default();
    for (_prior_id_ordinal, requested) in (0..).zip(prior_game_ids.iter()) {
        if cancellation.is_cancelled() {
            return Err(ObserverV1QueryError::Cancelled);
        }
        if active_game_ids.contains(requested) {
            continue;
        }
        let requested_game_id = requested.to_string();
        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Sql);
        #[cfg(test)]
        let prior_lookup_started = Instant::now();
        let requested_for_query = *requested;
        let lookup_view_token = view_token.clone();
        let requested_raw_id = requested_game_id.clone();
        let active_usage_before_lookup = observed_usage;
        let usage_before_lookup = prior_usage_observed;
        let prior_lookup_count = prior_game_ids.len();
        let prior_lookup_allocation_before = prior_lookup_allocation_bytes;
        #[cfg(feature = "test-support")]
        let detail_read_counter = cancellation.clone();
        let (usage, result) = run_membership_snapshot_unit!(
            FullMembershipExecutionUnitDescriptor {
                kind: "prior_id_lookup",
                ordinal: _prior_id_ordinal,
                cardinality: 1,
                sql_statement_identity: "membership.prior_id_resolution.v2",
            },
            executor,
            context.clone(),
            Arc::clone(&request),
            cancellation.clone(),
            move |work| {
                let usage = {
                    let transaction = work.transaction_mut().map_err(|error| {
                        ObserverV1QueryError::Application(ApplicationPortError::Persistence(error))
                    })?;
                    let is_redirect = transaction
                        .query_row(
                            "SELECT EXISTS(SELECT 1 FROM game_redirect WHERE game_id = ?1)",
                            [&requested_raw_id],
                            |row| row.get::<_, bool>(0),
                        )
                        .map_err(map_resource_sqlite_error)?;
                    if is_redirect {
                        GameScopeResourceUsage::default()
                    } else {
                        let exists = transaction
                            .query_row(
                                "SELECT EXISTS(SELECT 1 FROM game WHERE game_id = ?1)",
                                [&requested_raw_id],
                                |row| row.get::<_, bool>(0),
                            )
                            .map_err(map_resource_sqlite_error)?;
                        if exists {
                            let usage = read_game_scope_resource_usage(
                                transaction,
                                "SELECT ?1 AS game_id",
                                [&requested_raw_id],
                            )?;
                            if usage.game_count != 1 || !usage.within_game_limits(limits) {
                                return Err(ObserverV1QueryError::ResourceLimitExceeded);
                            }
                            usage
                        } else {
                            GameScopeResourceUsage::default()
                        }
                    }
                };
                let mut projected_usage = usage_before_lookup;
                add_game_scope_usage(&mut projected_usage, usage)?;
                if !membership_payload_within_limits(
                    active_usage_before_lookup,
                    projected_usage,
                    limits,
                    prior_lookup_count,
                    prior_lookup_allocation_before,
                )? {
                    return Err(ObserverV1QueryError::ResourceLimitExceeded);
                }
                #[cfg(feature = "test-support")]
                detail_read_counter.record_prior_detail_read_attempt_for_tests();
                let result = work
                    .logical_content()
                    .get_game_identity_revision_fenced_direct(
                        requested_for_query,
                        &lookup_view_token,
                    )
                    .map_err(ObserverV1QueryError::Application)?;
                Ok((usage, result))
            },
        )?;
        #[cfg(test)]
        {
            diagnostics.prior_id_resolution_ns = diagnostics
                .prior_id_resolution_ns
                .saturating_add(elapsed_diagnostic_ns(prior_lookup_started));
            diagnostics.prior_id_query_count += 1;
        }
        #[cfg(test)]
        let prior_assembly_started = Instant::now();
        #[cfg(feature = "observer-measurement")]
        cancellation.mark_measurement_phase(ObserverMeasurementPhase::Assembly);
        if matches!(&result, GetGameResult::Found(_)) {
            add_game_scope_usage(&mut prior_usage_observed, usage)?;
            if !membership_payload_within_limits(
                observed_usage,
                prior_usage_observed,
                limits,
                prior_game_ids.len(),
                prior_lookup_allocation_bytes,
            )? {
                return Err(ObserverV1QueryError::ResourceLimitExceeded);
            }
        }
        let result = match result {
            GetGameResult::Found(detail) => {
                if detail.game_id() != *requested || detail.lifecycle() == GameLifecycle::Redirected
                {
                    return Err(ObserverV1QueryError::InvalidMembershipResult);
                }
                let estimate = game_detail_dto_allocation_estimate(&detail, cancellation)?;
                reserve_prior_lookup_allocation(
                    &mut prior_lookup_allocation_bytes,
                    limits.max_accounted_allocation_bytes,
                    estimate.saturating_add(2_048),
                )?;
                if !membership_payload_within_limits(
                    observed_usage,
                    prior_usage_observed,
                    limits,
                    prior_game_ids.len(),
                    prior_lookup_allocation_bytes,
                )? {
                    return Err(ObserverV1QueryError::ResourceLimitExceeded);
                }
                json!({
                    "kind": "Found",
                    "game": observer_game_detail_dto(&detail)?,
                })
            }
            GetGameResult::Redirected(canonical_game_id) => {
                if !active_game_ids.contains(&canonical_game_id) {
                    return Err(ObserverV1QueryError::InvalidMembershipResult);
                }
                reserve_prior_lookup_allocation(
                    &mut prior_lookup_allocation_bytes,
                    limits.max_accounted_allocation_bytes,
                    2_048,
                )?;
                if !membership_payload_within_limits(
                    observed_usage,
                    prior_usage_observed,
                    limits,
                    prior_game_ids.len(),
                    prior_lookup_allocation_bytes,
                )? {
                    return Err(ObserverV1QueryError::ResourceLimitExceeded);
                }
                json!({
                    "kind": "Redirected",
                    "canonicalGameId": canonical_game_id.to_string(),
                })
            }
            GetGameResult::NotFound => {
                reserve_prior_lookup_allocation(
                    &mut prior_lookup_allocation_bytes,
                    limits.max_accounted_allocation_bytes,
                    4_096,
                )?;
                if !membership_payload_within_limits(
                    observed_usage,
                    prior_usage_observed,
                    limits,
                    prior_game_ids.len(),
                    prior_lookup_allocation_bytes,
                )? {
                    return Err(ObserverV1QueryError::ResourceLimitExceeded);
                }
                json!({
                    "kind": "GameNotFound",
                    "applicationError": game_not_found_application_error(trace_id),
                })
            }
        };
        prior_lookups.push(json!({
            "requestedGameId": requested_game_id,
            "result": result,
        }));
        #[cfg(test)]
        {
            diagnostics.prior_result_assembly_ns = diagnostics
                .prior_result_assembly_ns
                .saturating_add(elapsed_diagnostic_ns(prior_assembly_started));
            diagnostics.prior_result_assembly_count += 1;
        }
    }

    drop(active_game_ids);

    #[cfg(any(test, feature = "observer-measurement"))]
    let estimate = membership_payload_estimate(
        observed_usage,
        prior_usage_observed,
        limits,
        prior_game_ids.len(),
        prior_lookup_allocation_bytes,
    )?
    .expect("the accepted payload has a complete accounting estimate");

    #[cfg(feature = "observer-measurement")]
    publish_observer_measurement_resource_estimate(ObserverMeasurementResourceEstimate {
        response_bytes: estimate.response_bytes,
        accounted_allocation_bytes: estimate.accounted_allocation_bytes,
    });

    #[cfg(test)]
    {
        diagnostics.active_identity_response_bytes = estimate.active_identity_response_bytes;
        diagnostics.active_identity_scheme_storage_bytes =
            estimate.active_identity_scheme_storage_bytes;
        diagnostics.active_identity_dto_allocation_bytes =
            estimate.active_identity_dto_allocation_bytes;
        diagnostics.active_identity_index_allocation_bytes =
            estimate.active_identity_index_allocation_bytes;
        diagnostics.active_membership_assembly_peak_bytes =
            estimate.active_membership_assembly_peak_bytes;
        diagnostics.prior_detail_response_bytes = estimate.prior_detail_response_bytes;
        diagnostics.active_projection_peak_bytes = estimate.active_projection_peak_bytes;
        diagnostics.prior_projection_peak_bytes = estimate.prior_projection_peak_bytes;
        diagnostics.prior_lookup_allocation_bytes = estimate.prior_lookup_allocation_bytes;
        diagnostics.prior_lookup_assembly_peak_bytes = estimate.prior_lookup_assembly_peak_bytes;
        diagnostics.estimated_response_bytes = estimate.response_bytes;
        diagnostics.estimated_response_frame_bytes = estimate.response_frame_bytes;
        diagnostics.response_serialization_peak_bytes = estimate.response_serialization_peak_bytes;
        diagnostics.result_serialization_peak_bytes = estimate.result_serialization_peak_bytes;
        diagnostics.response_framing_peak_bytes = estimate.response_framing_peak_bytes;
        diagnostics.jni_dynamic_unicode_bytes_upper_bound =
            estimate.jni_dynamic_unicode_bytes_upper_bound;
        diagnostics.jni_delivery_peak_bytes = estimate.jni_delivery_peak_bytes;
        diagnostics.accounted_observer_allocation_bytes = estimate.accounted_allocation_bytes;
    }

    let result = ObserverMembershipResultDto {
        query: "AllActiveDisplayTitleAscendingV1",
        page_size: limits.membership_page_size,
        page_count,
        identity_membership_revision,
        identity_view_contract_version: 2,
        query_contract_version,
        game_ids,
        member_identity_bindings,
        prior_lookups,
    };
    #[cfg(test)]
    let result_serialization_started = Instant::now();
    let serialized =
        serialize_observer_result_v1_cancellable(&result, limits.max_response_bytes, cancellation);
    #[cfg(test)]
    {
        diagnostics.result_json_serialization_ns =
            elapsed_diagnostic_ns(result_serialization_started);
        publish_full_membership_diagnostics(diagnostics);
    }
    serialized.map_err(map_serialization_error)
}

/// Projects a V2 query result into the reviewed ObserverV1 Game wire shape.
const VALUE_MAP_FIELD_ESTIMATE_BYTES: usize = 256;
const VALUE_ARRAY_ITEM_ESTIMATE_BYTES: usize = 64;
const VALUE_STRING_ESTIMATE_MULTIPLIER: usize = 8;

struct JsonSizeWriter<'a> {
    bytes: usize,
    cancellation: &'a ObserverCancellationHandle,
}

impl std::io::Write for JsonSizeWriter<'_> {
    fn write(&mut self, buffer: &[u8]) -> std::io::Result<usize> {
        if self.cancellation.is_cancelled() {
            return Err(std::io::Error::new(
                std::io::ErrorKind::Interrupted,
                "observer cancellation requested",
            ));
        }
        self.bytes = self
            .bytes
            .checked_add(buffer.len())
            .ok_or_else(|| std::io::Error::other("JSON size counter overflow"))?;
        Ok(buffer.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[derive(Default)]
struct ValueAllocationEstimate {
    bytes: usize,
}

impl ValueAllocationEstimate {
    fn add(&mut self, bytes: usize) {
        self.bytes = self.bytes.saturating_add(bytes);
    }

    fn add_map_fields(&mut self, count: usize) {
        self.add(count.saturating_mul(VALUE_MAP_FIELD_ESTIMATE_BYTES));
    }

    fn add_array_items(&mut self, count: usize) {
        self.add(count.saturating_mul(VALUE_ARRAY_ITEM_ESTIMATE_BYTES));
    }

    fn add_serialized<T: Serialize + ?Sized>(
        &mut self,
        value: &T,
        cancellation: &ObserverCancellationHandle,
    ) -> Result<(), ObserverV1QueryError> {
        if cancellation.is_cancelled() {
            return Err(ObserverV1QueryError::Cancelled);
        }
        let mut writer = JsonSizeWriter {
            bytes: 0,
            cancellation,
        };
        if let Err(error) = serde_json::to_writer(&mut writer, value) {
            return if cancellation.is_cancelled() {
                Err(ObserverV1QueryError::Cancelled)
            } else {
                Err(ObserverV1QueryError::Serialization(
                    ObserverV1SerializationError::Json(error),
                ))
            };
        }
        self.add(
            writer
                .bytes
                .saturating_mul(VALUE_STRING_ESTIMATE_MULTIPLIER)
                .saturating_add(64),
        );
        Ok(())
    }

    fn add_identifier(&mut self) {
        self.add(64 + 32 * VALUE_STRING_ESTIMATE_MULTIPLIER);
    }

    fn add_enum_name(&mut self) {
        self.add(64 + 64 * VALUE_STRING_ESTIMATE_MULTIPLIER);
    }
}

/// Estimates temporary DTO storage before building its nested `Value` rows.
fn game_detail_dto_allocation_estimate(
    detail: &GameDetail,
    cancellation: &ObserverCancellationHandle,
) -> Result<usize, ObserverV1QueryError> {
    let mut estimate = ValueAllocationEstimate::default();
    estimate.add_map_fields(10);
    estimate.add_identifier();
    estimate.add_enum_name();
    estimate.add_enum_name();
    estimate.add_enum_name();
    estimate.add_serialized(detail.fallback_title(), cancellation)?;
    estimate.add_enum_name();

    estimate.add_array_items(detail.memberships().len());
    for _membership in detail.memberships() {
        if cancellation.is_cancelled() {
            return Err(ObserverV1QueryError::Cancelled);
        }
        estimate.add_map_fields(4);
        estimate.add_identifier();
        estimate.add_enum_name();
        estimate.add_enum_name();
    }

    estimate.add_array_items(detail.content().len());
    for summary in detail.content() {
        if cancellation.is_cancelled() {
            return Err(ObserverV1QueryError::Cancelled);
        }
        estimate.add_map_fields(9);
        estimate.add_identifier();
        estimate.add_enum_name();
        estimate.add_enum_name();
        estimate.add_enum_name();
        estimate.add_enum_name();

        if let Some(identity) = summary.identity() {
            estimate.add_map_fields(3);
            estimate.add_serialized(identity.scheme_id(), cancellation)?;
            estimate.add_serialized(&identity.revision(), cancellation)?;
            estimate.add(64 * VALUE_STRING_ESTIMATE_MULTIPLIER + 64);
        }

        if let Some(provenance) = summary.provenance() {
            estimate.add_map_fields(6);
            estimate.add_identifier();
            estimate.add_serialized(provenance.association_key(), cancellation)?;
            estimate.add_serialized(&provenance.source_fingerprint(), cancellation)?;
            estimate.add_serialized(&provenance.derived_fingerprint(), cancellation)?;
            estimate.add_identifier();
            estimate.add_array_items(provenance.members().len());
            for member in provenance.members() {
                if cancellation.is_cancelled() {
                    return Err(ObserverV1QueryError::Cancelled);
                }
                estimate.add_map_fields(6);
                estimate.add_serialized(member.role().as_str(), cancellation)?;
                estimate.add_serialized(&member.association_key(), cancellation)?;
                estimate.add_identifier();
                estimate.add_serialized(&member.source_fingerprint(), cancellation)?;
                estimate.add_serialized(&member.derived_fingerprint(), cancellation)?;
                estimate.add_identifier();
            }
        }

        estimate.add_array_items(summary.sources().len());
        for source in summary.sources() {
            if cancellation.is_cancelled() {
                return Err(ObserverV1QueryError::Cancelled);
            }
            estimate.add_map_fields(6);
            estimate.add_identifier();
            estimate.add_identifier();
            estimate.add_serialized(source.source_display_name(), cancellation)?;
            estimate.add_identifier();
            estimate.add_serialized(source.root_display_name(), cancellation)?;
            estimate.add_serialized(source.safe_location_presentation(), cancellation)?;
        }
    }

    if let Some(metadata) = detail.resolved_metadata() {
        estimate.add_map_fields(13);
        estimate.add_serialized(&metadata.display_title(), cancellation)?;
        estimate.add_serialized(&metadata.sort_title(), cancellation)?;
        estimate.add_serialized(&metadata.description(), cancellation)?;
        estimate.add_serialized(&metadata.release_date(), cancellation)?;
        estimate.add_array_items(metadata.developers().len());
        estimate.add_serialized(metadata.developers(), cancellation)?;
        estimate.add_array_items(metadata.publishers().len());
        estimate.add_serialized(metadata.publishers(), cancellation)?;
        estimate.add_array_items(metadata.genres().len());
        estimate.add_serialized(metadata.genres(), cancellation)?;
        estimate.add_serialized(&metadata.presentation_region(), cancellation)?;
        estimate.add_array_items(metadata.presentation_languages().len());
        estimate.add_serialized(metadata.presentation_languages(), cancellation)?;
        estimate.add_array_items(metadata.field_provenance().len());
        for field in metadata.field_provenance() {
            if cancellation.is_cancelled() {
                return Err(ObserverV1QueryError::Cancelled);
            }
            estimate.add_map_fields(4);
            estimate.add_serialized(field.field(), cancellation)?;
            estimate.add_serialized(&field.provider_id().map(|id| id.as_str()), cancellation)?;
            estimate.add_serialized(&field.external_game_id(), cancellation)?;
            estimate.add_serialized(field.source(), cancellation)?;
        }
        estimate.add_serialized(&metadata.resolution_revision(), cancellation)?;
        estimate.add_serialized(&metadata.resolved_at(), cancellation)?;
        estimate.add_serialized(&metadata.provider_id().map(|id| id.as_str()), cancellation)?;
    }

    estimate.add_array_items(detail.resolved_artwork().len());
    for artwork in detail.resolved_artwork() {
        if cancellation.is_cancelled() {
            return Err(ObserverV1QueryError::Cancelled);
        }
        estimate.add_map_fields(7);
        estimate.add_serialized(artwork.artwork_type().as_str(), cancellation)?;
        estimate.add_serialized(artwork.reference_id(), cancellation)?;
        estimate.add_serialized(
            &artwork.asset_id().map(|asset_id| asset_id.to_string()),
            cancellation,
        )?;
        estimate.add_serialized(&artwork.ordering(), cancellation)?;
        estimate.add_serialized(artwork.selection_reason(), cancellation)?;
        estimate.add_serialized(&artwork.resolution_revision(), cancellation)?;
        estimate.add_serialized(&artwork.resolved_at(), cancellation)?;
    }

    Ok(estimate.bytes)
}

fn reserve_prior_lookup_allocation(
    used_bytes: &mut usize,
    max_bytes: usize,
    additional_bytes: usize,
) -> Result<(), ObserverV1QueryError> {
    let next = used_bytes
        .checked_add(additional_bytes)
        .ok_or(ObserverV1QueryError::ResourceLimitExceeded)?;
    if next > max_bytes {
        return Err(ObserverV1QueryError::ResourceLimitExceeded);
    }
    *used_bytes = next;
    Ok(())
}

fn try_reserve_vec<T>(values: &mut Vec<T>, additional: usize) -> Result<(), ObserverV1QueryError> {
    values
        .try_reserve(additional)
        .map_err(|_| ObserverV1QueryError::ResourceLimitExceeded)
}

fn try_map_vec<I, T, F>(items: I, mut map: F) -> Result<Vec<T>, ObserverV1QueryError>
where
    I: ExactSizeIterator,
    F: FnMut(I::Item) -> Result<T, ObserverV1QueryError>,
{
    let mut values = Vec::new();
    try_reserve_vec(&mut values, items.len())?;
    for item in items {
        values.push(map(item)?);
    }
    Ok(values)
}

fn try_reserve_set<T: Eq + std::hash::Hash>(
    values: &mut HashSet<T>,
    additional: usize,
) -> Result<(), ObserverV1QueryError> {
    values
        .try_reserve(additional)
        .map_err(|_| ObserverV1QueryError::ResourceLimitExceeded)
}

fn observer_game_detail_dto(detail: &GameDetail) -> Result<Value, ObserverV1QueryError> {
    if detail.lifecycle() == GameLifecycle::Redirected {
        return Err(ObserverV1QueryError::InvalidMembershipResult);
    }
    let memberships = try_map_vec(detail.memberships().iter(), |membership| {
        Ok(json!({
            "gameContentId": membership.game_content_id().to_string(),
            "relationship": observer_wire_enum_name(membership.relationship()),
            "groupingBasis": observer_wire_enum_name(membership.grouping_basis()),
            "groupingRevision": membership.grouping_revision(),
        }))
    })?;
    let content = try_map_vec(detail.content().iter(), |summary| {
        let identity = if let Some(identity) = summary.identity() {
            let mut digest = String::new();
            digest
                .try_reserve_exact(64)
                .map_err(|_| ObserverV1QueryError::ResourceLimitExceeded)?;
            for byte in identity.digest().as_bytes() {
                write!(&mut digest, "{byte:02x}")
                    .map_err(|_| ObserverV1QueryError::ResourceLimitExceeded)?;
            }
            Some(json!({
                "schemeId": identity.scheme_id(),
                "revision": identity.revision(),
                "digest": digest,
            }))
        } else {
            None
        };
        let provenance = summary
            .provenance()
            .map(|provenance| {
                let members = try_map_vec(provenance.members().iter(), |member| {
                    Ok(json!({
                        "role": member.role().as_str(),
                        "associationKey": member.association_key(),
                        "sourceEntryId": member.source_entry_id().to_string(),
                        "sourceFingerprint": member.source_fingerprint(),
                        "derivedFingerprint": member.derived_fingerprint(),
                        "lastObservedScanId": member.last_observed_scan_id().to_string(),
                    }))
                })?;
                Ok::<_, ObserverV1QueryError>(json!({
                    "sourceEntryId": provenance.source_entry_id().to_string(),
                    "associationKey": provenance.association_key(),
                    "sourceFingerprint": provenance.source_fingerprint(),
                    "derivedFingerprint": provenance.derived_fingerprint(),
                    "lastObservedScanId": provenance.last_observed_scan_id().to_string(),
                    "members": members,
                }))
            })
            .transpose()?;
        let sources = try_map_vec(summary.sources().iter(), |source| {
            Ok(json!({
                "sourceEntryId": source.source_entry_id().to_string(),
                "librarySourceId": source.library_source_id().to_string(),
                "sourceDisplayName": source.source_display_name(),
                "libraryRootId": source.library_root_id().to_string(),
                "rootDisplayName": source.root_display_name(),
                "safeLocationPresentation": source.safe_location_presentation(),
            }))
        })?;
        Ok(json!({
            "gameContentId": summary.game_content_id().to_string(),
            "platformId": observer_wire_enum_name(summary.platform_id()),
            "contentType": observer_wire_enum_name(summary.content_type()),
            "presence": observer_wire_enum_name(summary.presence()),
            "identification": observer_wire_enum_name(summary.identification()),
            "sourceCount": summary.source_count(),
            "identity": identity,
            "provenance": provenance,
            "sources": sources,
        }))
    })?;
    let resolved_metadata = detail
        .resolved_metadata()
        .map(|metadata| {
            let field_provenance = try_map_vec(metadata.field_provenance().iter(), |field| {
                Ok(json!({
                    "field": field.field(),
                    "providerId": field.provider_id().map(|id| id.as_str()),
                    "externalGameId": field.external_game_id(),
                    "source": field.source(),
                }))
            })?;
            Ok::<_, ObserverV1QueryError>(json!({
            "displayTitle": metadata.display_title(),
            "sortTitle": metadata.sort_title(),
            "description": metadata.description(),
            "releaseDate": metadata.release_date(),
            "developers": metadata.developers(),
            "publishers": metadata.publishers(),
            "genres": metadata.genres(),
            "presentationRegion": metadata.presentation_region(),
            "presentationLanguages": metadata.presentation_languages(),
            "fieldProvenance": field_provenance,
            "resolutionRevision": metadata.resolution_revision(),
            "resolvedAt": metadata.resolved_at(),
            "providerId": metadata.provider_id().map(|id| id.as_str()),
            }))
        })
        .transpose()?;
    let resolved_artwork = try_map_vec(detail.resolved_artwork().iter(), |artwork| {
        Ok(json!({
            "artworkType": artwork.artwork_type().as_str(),
            "referenceId": artwork.reference_id(),
            "assetId": artwork.asset_id().map(|asset_id| asset_id.to_string()),
            "ordering": artwork.ordering(),
            "selectionReason": artwork.selection_reason(),
            "resolutionRevision": artwork.resolution_revision(),
            "resolvedAt": artwork.resolved_at(),
        }))
    })?;
    Ok(json!({
        "gameId": detail.game_id().to_string(),
        "platformId": observer_wire_enum_name(detail.platform_id()),
        "lifecycle": observer_wire_enum_name(detail.lifecycle()),
        "hydrationState": observer_wire_enum_name(detail.hydration_state()),
        "fallbackTitle": detail.fallback_title(),
        "memberships": memberships,
        "content": content,
        "availabilityState": observer_wire_enum_name(detail.availability_state()),
        "resolvedMetadata": resolved_metadata,
        "resolvedArtwork": resolved_artwork,
    }))
}

fn observer_wire_enum_name(value: impl Debug) -> String {
    format!("{value:?}")
}

fn game_not_found_application_error(trace_id: argus_application::TraceId) -> Value {
    json!({
        "code": "ARGUS.V1.CONFIGURATION.GAME_NOT_FOUND",
        "category": "configuration",
        "severity": "Warning",
        "recoverability": "UserAction",
        "retryPolicy": "Never",
        "messageKey": "errors.library.game_not_found",
        "traceId": trace_id.to_string(),
        "safeContext": [],
    })
}

fn membership_query(
    cursor: Option<argus_application::GameListCursor>,
    page_size: u32,
) -> Result<ListGamesQuery, ObserverV1QueryError> {
    ListGamesQuery::builder()
        .scope(LibraryScope::All)
        .search(None)
        .filters_empty(true)
        .sort(LibrarySort::DisplayTitleAscending)
        .cursor(cursor)
        .page_size(page_size)
        .build()
        .map_err(|_| ObserverV1QueryError::InvalidLimits)
}

fn member_identity_binding(
    requested_game_id: String,
    result: GetGameResult,
    trace_id: argus_application::TraceId,
) -> Result<MemberIdentityBindingDto, ObserverV1QueryError> {
    let result = match result {
        GetGameResult::Found(detail) => member_detail_binding(&requested_game_id, detail)?,
        GetGameResult::Redirected(canonical_game_id) => MemberIdentityResultDto::Redirected {
            canonical_game_id: canonical_game_id.to_string(),
        },
        GetGameResult::NotFound => MemberIdentityResultDto::GameNotFound {
            application_error: game_not_found_application_error(trace_id),
        },
    };
    Ok(MemberIdentityBindingDto {
        requested_game_id,
        result,
    })
}

type ObserverIdentityTuple = (String, String, String, u32, String);

fn append_unique_member_identity_tuples(
    content_identities: &[ObserverContentIdentityDto],
    seen_identity_tuples: &mut HashSet<ObserverIdentityTuple>,
) -> Result<(), ObserverV1QueryError> {
    for identity in content_identities {
        try_reserve_set(seen_identity_tuples, 1)?;
        if !seen_identity_tuples.insert((
            identity.platform_id.clone(),
            identity.content_type.clone(),
            identity.scheme_id.clone(),
            identity.revision,
            identity.digest.clone(),
        )) {
            return Err(ObserverV1QueryError::InvalidMembershipResult);
        }
    }
    Ok(())
}

fn member_detail_binding(
    requested_game_id: &str,
    detail: GameDetail,
) -> Result<MemberIdentityResultDto, ObserverV1QueryError> {
    if detail.game_id().to_string() != requested_game_id {
        return Err(ObserverV1QueryError::InvalidMembershipResult);
    }

    match detail.lifecycle() {
        GameLifecycle::Redirected => Err(ObserverV1QueryError::InvalidMembershipResult),
        GameLifecycle::InactiveOrphan => Ok(MemberIdentityResultDto::FoundNonActive {
            game_id: detail.game_id().to_string(),
            lifecycle: "InactiveOrphan",
        }),
        GameLifecycle::Active => {
            let mut membership_ids = HashSet::new();
            try_reserve_set(&mut membership_ids, detail.memberships().len())?;
            for membership in detail.memberships() {
                membership_ids.insert(membership.game_content_id());
            }
            let mut content_ids = HashSet::new();
            try_reserve_set(&mut content_ids, detail.content().len())?;
            for content in detail.content() {
                content_ids.insert(content.game_content_id());
            }
            if membership_ids.len() != detail.memberships().len()
                || content_ids.len() != detail.content().len()
                || membership_ids != content_ids
            {
                return Err(ObserverV1QueryError::InvalidMembershipResult);
            }

            let mut content_identities = Vec::new();
            try_reserve_vec(&mut content_identities, detail.content().len())?;
            let mut seen_identity_tuples = HashSet::new();
            try_reserve_set(&mut seen_identity_tuples, detail.content().len())?;
            for content in detail.content() {
                if content.identification() != argus_application::IdentificationState::Identified {
                    return Err(ObserverV1QueryError::InvalidMembershipResult);
                }
                let identity = content
                    .identity()
                    .ok_or(ObserverV1QueryError::InvalidMembershipResult)?;
                let digest = identity
                    .digest()
                    .as_bytes()
                    .iter()
                    .map(|byte| format!("{byte:02x}"))
                    .collect::<String>();
                let platform_id = observer_platform_id_name(content.platform_id()).to_owned();
                let content_type = content.content_type().as_str().to_owned();
                if !seen_identity_tuples.insert((
                    platform_id.clone(),
                    content_type.clone(),
                    identity.scheme_id().to_owned(),
                    identity.revision(),
                    digest.clone(),
                )) {
                    return Err(ObserverV1QueryError::InvalidMembershipResult);
                }
                content_identities.push(ObserverContentIdentityDto {
                    platform_id,
                    content_type,
                    scheme_id: identity.scheme_id().to_owned(),
                    revision: identity.revision(),
                    digest,
                });
            }
            if content_identities.is_empty() {
                return Err(ObserverV1QueryError::InvalidMembershipResult);
            }
            Ok(MemberIdentityResultDto::Found {
                game_id: detail.game_id().to_string(),
                lifecycle: "Active",
                content_identities,
            })
        }
    }
}

fn observer_platform_id_name(platform_id: argus_domain::PlatformId) -> &'static str {
    match platform_id {
        argus_domain::PlatformId::NintendoNes => "NintendoNes",
        argus_domain::PlatformId::NintendoFds => "NintendoFds",
        argus_domain::PlatformId::NintendoSnes => "NintendoSnes",
        argus_domain::PlatformId::NintendoGb => "NintendoGb",
        argus_domain::PlatformId::NintendoGbc => "NintendoGbc",
        argus_domain::PlatformId::NintendoGba => "NintendoGba",
        argus_domain::PlatformId::NintendoN64 => "NintendoN64",
        argus_domain::PlatformId::NintendoNds => "NintendoNds",
        argus_domain::PlatformId::Nintendo3ds => "Nintendo3ds",
        argus_domain::PlatformId::SegaSms => "SegaSms",
        argus_domain::PlatformId::SegaGameGear => "SegaGameGear",
        argus_domain::PlatformId::SegaGenesis => "SegaGenesis",
        argus_domain::PlatformId::Sega32x => "Sega32x",
        argus_domain::PlatformId::NintendoGameCube => "NintendoGameCube",
        argus_domain::PlatformId::NintendoWii => "NintendoWii",
        argus_domain::PlatformId::SegaCd => "SegaCd",
        argus_domain::PlatformId::SegaSaturn => "SegaSaturn",
        argus_domain::PlatformId::SegaDreamcast => "SegaDreamcast",
        argus_domain::PlatformId::SonyPlaystation => "SonyPlaystation",
        argus_domain::PlatformId::SonyPlaystation2 => "SonyPlaystation2",
        argus_domain::PlatformId::SonyPsp => "SonyPsp",
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct ObserverMembershipResultDto {
    query: &'static str,
    page_size: u32,
    page_count: u64,
    identity_membership_revision: i64,
    identity_view_contract_version: u32,
    query_contract_version: i64,
    game_ids: Vec<String>,
    member_identity_bindings: Vec<MemberIdentityBindingDto>,
    prior_lookups: Vec<Value>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct MemberIdentityBindingDto {
    requested_game_id: String,
    result: MemberIdentityResultDto,
}

#[derive(Serialize)]
#[serde(
    tag = "kind",
    rename_all = "PascalCase",
    rename_all_fields = "camelCase"
)]
enum MemberIdentityResultDto {
    Found {
        game_id: String,
        lifecycle: &'static str,
        content_identities: Vec<ObserverContentIdentityDto>,
    },
    FoundNonActive {
        game_id: String,
        lifecycle: &'static str,
    },
    Redirected {
        canonical_game_id: String,
    },
    GameNotFound {
        application_error: Value,
    },
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct ObserverContentIdentityDto {
    platform_id: String,
    content_type: String,
    scheme_id: String,
    revision: u32,
    digest: String,
}

fn map_executor_error(error: SqliteExecutorError) -> ObserverV1QueryError {
    match error {
        SqliteExecutorError::ObserverCancelled => ObserverV1QueryError::Cancelled,
        SqliteExecutorError::ObserverBusy | SqliteExecutorError::DatabaseLocked => {
            ObserverV1QueryError::Busy
        }
        other => ObserverV1QueryError::Executor(other),
    }
}

fn map_serialization_result<T>(
    result: Result<T, ObserverV1SerializationError>,
    cancellation: &ObserverCancellationHandle,
) -> Result<T, ObserverV1QueryError> {
    if cancellation.deadline_exceeded() {
        return Err(ObserverV1QueryError::Executor(
            SqliteExecutorError::ObserverTimedOut,
        ));
    }
    result.map_err(map_serialization_error)
}

fn map_serialization_error(error: ObserverV1SerializationError) -> ObserverV1QueryError {
    match error {
        ObserverV1SerializationError::ResourceLimitExceeded
        | ObserverV1SerializationError::FrameTooLarge => {
            ObserverV1QueryError::ResourceLimitExceeded
        }
        ObserverV1SerializationError::Cancelled => ObserverV1QueryError::Cancelled,
        other => ObserverV1QueryError::Serialization(other),
    }
}

#[cfg(feature = "observer-measurement")]
fn fixture_id(prefix: u8, index: usize) -> String {
    format!("{:032x}", (u128::from(prefix) << 120) | index as u128)
}

#[cfg(feature = "observer-measurement")]
fn validate_fixture_profile(
    profile: ObserverMeasurementFixtureProfile,
) -> Result<(), ObserverV1QueryError> {
    if profile.game_count == 0
        || profile.retained_job_count == 0
        || profile.game_count > MAX_FIXTURE_ROWS
        || profile
            .game_count
            .saturating_mul(profile.identities_per_game)
            > MAX_FIXTURE_ROWS
        || profile.retained_job_count > MAX_FIXTURE_ROWS
        || profile.retained_job_count > (i64::MAX - FIXTURE_JOB_BASE_TIME_MS) as usize
        || profile.prior_lookup_count < 3
        || profile.prior_lookup_count > 256
        || !(1..=3).contains(&profile.identities_per_game)
        || !(32..=128).contains(&profile.game_title_length)
        || !(48..=192).contains(&profile.source_location_length)
    {
        return Err(ObserverV1QueryError::InvalidFixtureProfile);
    }
    Ok(())
}

#[cfg(feature = "observer-measurement")]
fn fixture_profile_key(profile: ObserverMeasurementFixtureProfile) -> String {
    format!(
        "{FIXTURE_VERSION}:{}:{}:{}:{}:{}:{}:{}",
        profile.profile_id,
        profile.game_count,
        profile.retained_job_count,
        profile.prior_lookup_count,
        profile.identities_per_game,
        profile.game_title_length,
        profile.source_location_length
    )
}

#[cfg(feature = "observer-measurement")]
fn expected_fixture_manifest(
    profile: ObserverMeasurementFixtureProfile,
) -> ObserverMeasurementFixtureManifest {
    ObserverMeasurementFixtureManifest {
        profile_id: profile.profile_id.to_owned(),
        fixture_version: FIXTURE_VERSION,
        relationships_valid: true,
        active_game_count: profile.game_count,
        membership_count: profile.game_count * profile.identities_per_game,
        identity_count: profile.game_count * profile.identities_per_game,
        identities_per_game: profile.identities_per_game,
        game_title_length: profile.game_title_length,
        source_location_length: profile.source_location_length,
        membership_identity_binding_count: profile.game_count,
        deterministic_membership_identity_count: profile.game_count * profile.identities_per_game,
        library_root_count: 1 + 2 * profile.retained_job_count,
        retained_job_count: profile.retained_job_count,
        scan_run_count: profile.retained_job_count,
        requested_target_count: 2 * profile.retained_job_count,
        admitted_target_count: profile.retained_job_count,
        excluded_target_count: profile.retained_job_count,
        retry_link_count: profile.retained_job_count / 2,
        prior_lookup_count: profile.prior_lookup_count,
        prior_active_count: 1,
        prior_redirect_count: 1,
        prior_absent_count: profile.prior_lookup_count - 2,
    }
}

#[cfg(feature = "observer-measurement")]
fn fixture_prior_game_ids(profile: ObserverMeasurementFixtureProfile) -> Vec<String> {
    let mut ids = vec![fixture_game_id(1)];
    ids.push(FIXTURE_REDIRECT_SOURCE_ID.to_owned());
    ids.extend((1..=profile.prior_lookup_count - 2).map(|index| fixture_id(0x74, index)));
    ids
}

#[cfg(feature = "observer-measurement")]
fn fixture_reserved_row_count(
    connection: &mut super::connection::SqliteConnection<'_>,
) -> Result<i64, SqliteOperationError> {
    connection.scalar_i64(&format!(
        "SELECT
             (SELECT COUNT(*) FROM library_source WHERE library_source_id = '{FIXTURE_SOURCE_ID}')
             + (SELECT COUNT(*) FROM library_root WHERE library_source_id = '{FIXTURE_SOURCE_ID}')
             + (SELECT COUNT(*) FROM game WHERE substr(game_id, 1, 2) = '76')
             + (SELECT COUNT(*) FROM game_redirect
                WHERE substr(game_id, 1, 2) = '76')
             + (SELECT COUNT(*) FROM game WHERE game_id = '{FIXTURE_REDIRECT_SOURCE_ID}')
             + (SELECT COUNT(*) FROM game_redirect
                WHERE game_id = '{FIXTURE_REDIRECT_SOURCE_ID}')
             + (SELECT COUNT(*) FROM game WHERE substr(game_id, 1, 2) = '74')
             + (SELECT COUNT(*) FROM game_redirect
                WHERE substr(game_id, 1, 2) = '74')
             + (SELECT COUNT(*) FROM job_run
                WHERE CAST(created_at AS INTEGER) BETWEEN {FIXTURE_JOB_BASE_TIME_MS}
                AND {FIXTURE_JOB_BASE_TIME_MS} + {MAX_FIXTURE_ROWS})"
    ))
}

#[cfg(feature = "observer-measurement")]
fn expected_fixture_job_rows(profile: ObserverMeasurementFixtureProfile) -> String {
    let mut rows = String::with_capacity(profile.retained_job_count * 24);
    for index in 0..profile.retained_job_count {
        if index > 0 {
            rows.push(',');
        }
        let created_at = FIXTURE_JOB_BASE_TIME_MS
            + i64::try_from(index).expect("validated fixture job index fits in i64");
        write!(&mut rows, "({index},{created_at})").expect("append expected job values");
    }
    rows
}

#[cfg(feature = "observer-measurement")]
fn expected_fixture_refresh_root_rows(profile: ObserverMeasurementFixtureProfile) -> String {
    let mut rows = String::with_capacity(profile.retained_job_count * 20);
    for index in 0..profile.retained_job_count {
        for is_excluded in [0, 1] {
            if !rows.is_empty() {
                rows.push(',');
            }
            write!(&mut rows, "({index},{is_excluded})")
                .expect("append expected refresh-root values");
        }
    }
    rows
}

#[cfg(feature = "observer-measurement")]
fn refresh_fixture_roots(root_count: usize) -> String {
    let mut sql = String::with_capacity(root_count * 600);
    for index in 0..root_count {
        for excluded in [false, true] {
            let root_id = fixture_refresh_root_id(index, excluded);
            let display_name = if excluded {
                format!("Observer excluded {index:06}")
            } else {
                format!("Observer refresh {index:06}")
            };
            let path = if excluded {
                format!("/observer/measurement-excluded-{index:06}")
            } else {
                format!("/observer/measurement-refresh-{index:06}")
            };
            writeln!(
                sql,
                "INSERT INTO library_root (
                     library_root_id, library_source_id, root_locator, display_name,
                     safe_location_presentation, availability_status, config_revision,
                     created_at, updated_at
                 ) VALUES (
                     '{root_id}', '{FIXTURE_SOURCE_ID}', '{path}', '{display_name}',
                     '{display_name}', 'available', 1, '1', '1'
                 );"
            )
            .expect("append a deterministic refresh root");
        }
    }
    sql
}

#[cfg(feature = "observer-measurement")]
fn fixture_refresh_root_id(job_index: usize, excluded: bool) -> String {
    fixture_id(0x72, job_index * 2 + usize::from(excluded) + 1)
}

#[cfg(feature = "observer-measurement")]
fn membership_fixture_batch(
    start: usize,
    end: usize,
    profile: ObserverMeasurementFixtureProfile,
) -> String {
    let estimated_rows = (end - start + 1).saturating_mul(profile.identities_per_game);
    let mut sql = String::with_capacity(estimated_rows.saturating_mul(1100));
    for index in start..=end {
        let game_id = fixture_game_id(index);
        let name = fixture_field(
            &format!("Observer Game {index:06}"),
            profile.game_title_length,
            'g',
        );
        writeln!(
            sql,
            "INSERT INTO game (
                 game_id, platform_id, lifecycle_state, grouping_revision,
                 fallback_title, fallback_title_provenance, hydration_state,
                 created_at, updated_at
             ) VALUES (
                 '{game_id}', 'nintendo.gb', 'active', 1, '{name}',
                 'local_fallback', 'partially_hydrated', '1', '1'
             );
             INSERT INTO game_library_row (
                 game_id, display_title, display_title_provenance, platform_id,
                 presentation_region, selected_cover_asset_id, release_date,
                 search_text, hydration_state, availability_state, content_count,
                 source_count, updated_at
             ) VALUES (
                 '{game_id}', '{name}', 'local_fallback', 'nintendo.gb',
                 NULL, NULL, NULL, '{name}', 'partially_hydrated', 'available',
                 {identities_per_game}, {identities_per_game}, '1'
             );",
            identities_per_game = profile.identities_per_game,
        )
        .expect("append one deterministic Game row");

        for identity_index in 1..=profile.identities_per_game {
            let source_entry_id = fixture_component_id(0x78, index, identity_index);
            let content_id = fixture_component_id(0x77, index, identity_index);
            let membership_id = fixture_component_id(0x79, index, identity_index);
            let source_link_id = fixture_component_id(0x7a, index, identity_index);
            let identity_id = fixture_component_id(0x7b, index, identity_index);
            let locator = fixture_field(
                &format!("game-{index:06}-{identity_index}.gb"),
                profile.source_location_length,
                'l',
            );
            let identity_value = format!("{}{:021}{identity_index:09}", "0".repeat(34), index);
            let (relationship, grouping_basis, association_key) = if identity_index == 1 {
                ("primary_content", "provisional", "primary")
            } else {
                (
                    "regional_variant",
                    "explicit_relationship_evidence",
                    "variant",
                )
            };
            writeln!(
                sql,
                "INSERT INTO source_entry (
                     source_entry_id, library_root_id, parent_source_entry_id,
                     coordinate_kind, relative_locator, locator_key, display_name,
                     display_location, kind, classification, provider_native_identity,
                     source_fingerprint, derived_locator, derived_entry_key,
                     derived_fingerprint, derivation_transformation_id,
                     derivation_revision, last_observed_scan_id, created_at, updated_at
                 ) VALUES (
                     '{source_entry_id}', '{FIXTURE_ROOT_ID}', NULL, 'provider',
                     '{locator}', '{locator}', '{name}', '{locator}', 'file',
                     'content_candidate', NULL, NULL, NULL, NULL, NULL, NULL, NULL,
                     '', 1, 1
                 );
                 INSERT INTO game_content (
                     game_content_id, platform_id, content_type, presence_state,
                     identification_state, grouping_revision, created_at, updated_at
                 ) VALUES (
                     '{content_id}', 'nintendo.gb', 'CartridgeImage', 'available',
                     'identified', 1, '1', '1'
                 );
                 INSERT INTO game_content_source (
                     game_content_source_id, game_content_id, source_entry_id,
                     association_key, source_fingerprint, last_observed_scan_id,
                     is_current, created_at, updated_at
                 ) VALUES (
                     '{source_link_id}', '{content_id}', '{source_entry_id}',
                     '{association_key}', NULL, NULL, 1, '1', '1'
                 );
                 INSERT INTO game_membership (
                     game_membership_id, game_id, game_content_id, relationship,
                     grouping_basis, grouping_revision, is_current, created_at, updated_at
                 ) VALUES (
                     '{membership_id}', '{game_id}', '{content_id}',
                     '{relationship}', '{grouping_basis}', 1, 1, '1', '1'
                 );
                 INSERT INTO content_identity (
                     content_identity_id, game_content_id, scheme_id, identity_revision,
                     identity_value, is_current, created_at, updated_at
                 ) VALUES (
                     '{identity_id}', '{content_id}',
                     'argus.content.identity.nintendo-gb.cartridge.v1', 1,
                     '{identity_value}', 1, '1', '1'
                 );"
            )
            .expect("append one deterministic content identity");
        }
    }
    sql
}

#[cfg(feature = "observer-measurement")]
fn fixture_field(base: &str, length: usize, fill: char) -> String {
    let mut value = base.to_owned();
    if value.len() < length {
        value.extend(std::iter::repeat_n(fill, length - value.len()));
    }
    value
}

#[cfg(feature = "observer-measurement")]
fn fixture_game_id(index: usize) -> String {
    format!("76{:021}000000000", index)
}

#[cfg(feature = "observer-measurement")]
fn fixture_component_id(prefix: u8, game_index: usize, component_index: usize) -> String {
    format!("{prefix:02x}{game_index:021}{component_index:09}")
}

#[cfg(all(test, feature = "observer-measurement"))]
mod measurement_lookup_tests {
    use super::*;
    use argus_application::{
        ApplicationPortError, AvailabilityState, ContentIdentitySummary, ContentType,
        GameContentId, GameContentPresence, GameContentSummary, GameDetail, GameMembershipSummary,
        GroupingBasis, HydrationState, IdentificationState, IdentityDigest,
        LogicalContentUnitOfWork, MembershipRelationship, OperationName,
    };
    use tempfile::tempdir;

    fn context(operation: &str) -> OperationContext {
        OperationContext::new(
            argus_application::TraceId::try_from(76_u128).expect("trace ID"),
            argus_application::SubsystemName::try_from("observer_measurement").expect("subsystem"),
            OperationName::try_from(operation).expect("operation"),
        )
    }

    fn synthetic_detail(
        game_id: GameId,
        memberships: Vec<GameMembershipSummary>,
        content: Vec<GameContentSummary>,
    ) -> GameDetail {
        GameDetail::new(
            game_id,
            argus_domain::PlatformId::NintendoGb,
            GameLifecycle::Active,
            HydrationState::PartiallyHydrated,
            "Observer binding fixture",
            memberships,
            content,
            AvailabilityState::Available,
        )
    }

    fn content_identity() -> ContentIdentitySummary {
        ContentIdentitySummary::new(
            "argus.content.identity.observer-test.v1",
            1,
            IdentityDigest::from_bytes([0x76; 32]),
        )
    }

    fn content_id(value: u8) -> GameContentId {
        GameContentId::from_bytes([value; 16]).expect("non-zero content ID")
    }

    fn membership(id: GameContentId) -> GameMembershipSummary {
        GameMembershipSummary::new(
            id,
            MembershipRelationship::PrimaryContent,
            GroupingBasis::Provisional,
            1,
        )
    }

    fn content(
        id: GameContentId,
        identification: IdentificationState,
        identity: Option<ContentIdentitySummary>,
    ) -> GameContentSummary {
        GameContentSummary::with_identity(
            id,
            argus_domain::PlatformId::NintendoGb,
            ContentType::CartridgeImage,
            GameContentPresence::Available,
            identification,
            1,
            identity,
            None,
        )
    }

    fn bind(
        requested_game_id: GameId,
        detail: GameDetail,
    ) -> Result<MemberIdentityBindingDto, ObserverV1QueryError> {
        member_identity_binding(
            requested_game_id.to_string(),
            GetGameResult::Found(detail),
            argus_application::TraceId::try_from(77_u128).expect("non-zero trace ID"),
        )
    }

    fn fixture() -> (
        tempfile::TempDir,
        SqliteDatabaseExecutor,
        ObserverMeasurementFixtureIds,
    ) {
        let directory = tempdir().expect("temporary directory");
        let executor = SqliteDatabaseExecutor::open_with_capacity_and_view_key(
            directory.path().join("library.sqlite3"),
            16,
            [0x76; 32],
        )
        .expect("database opens");
        let fixture = SqliteObserverV1Queries::new(
            executor.clone(),
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .prepare_deterministic_fixture(
            context("prepare_lookup_fixture"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        )
        .expect("fixture is created");
        (directory, executor, fixture)
    }

    #[test]
    fn resource_accounting_join_orders_match_fixture_and_malformed_source_data() {
        let (_directory, executor, fixture) = fixture();
        let game_ids = fixture.game_ids.clone();
        executor
            .with_connection(
                context("compare_fixture_resource_join_orders"),
                move |connection| {
                    let transaction = connection
                        .connection
                        .transaction()
                        .map_err(|_| SqliteOperationError::Failed)?;
                    for game_id in &game_ids {
                        let reference = read_game_scope_resource_usage_with_join_order(
                            &transaction,
                            "SELECT ?1 AS game_id",
                            [game_id.as_str()],
                            ResourceSourceJoinOrder::Reference,
                        )
                        .map_err(|_| SqliteOperationError::Failed)?;
                        let scoped = read_game_scope_resource_usage_with_join_order(
                            &transaction,
                            "SELECT ?1 AS game_id",
                            [game_id.as_str()],
                            ResourceSourceJoinOrder::RequestScopeFirst,
                        )
                        .map_err(|_| SqliteOperationError::Failed)?;
                        assert_eq!(reference, scoped, "resource usage for Game {game_id}");
                    }
                    transaction
                        .commit()
                        .map_err(|_| SqliteOperationError::Failed)
                },
            )
            .expect("all fixture Game results are equivalent");

        let (game_id, source_association_id) = executor
            .with_connection(context("find_fixture_source_association"), |connection| {
                connection
                    .connection
                    .query_row(
                        "SELECT gm.game_id, gcs.game_content_source_id
                         FROM game_membership gm
                         JOIN game_content_source gcs
                           ON gcs.game_content_id = gm.game_content_id
                         WHERE gm.is_current = 1 AND gcs.is_current = 1
                         ORDER BY gm.game_id, gcs.game_content_source_id LIMIT 1",
                        [],
                        |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
                    )
                    .map_err(|_| SqliteOperationError::Failed)
            })
            .expect("correctness fixture has a current source association");
        let malformed_source_entry_id =
            "missing-source-entry-for-resource-join-order-test".to_owned();
        let updated_rows = executor
            .with_connection(
                context("inject_malformed_source_entry_reference"),
                move |connection| {
                    connection
                        .connection
                        .execute_batch("PRAGMA foreign_keys = OFF")
                        .map_err(|_| SqliteOperationError::Failed)?;
                    let updated = connection
                        .connection
                        .execute(
                            "UPDATE game_content_source SET source_entry_id = ?1
                         WHERE game_content_source_id = ?2",
                            rusqlite::params![malformed_source_entry_id, source_association_id],
                        )
                        .map_err(|_| SqliteOperationError::Failed)?;
                    connection
                        .connection
                        .execute_batch("PRAGMA foreign_keys = ON")
                        .map_err(|_| SqliteOperationError::Failed)?;
                    Ok(updated)
                },
            )
            .expect("foreign-key-disabled test fixture update succeeds");
        assert_eq!(updated_rows, 1);

        let malformed_pair = executor
            .with_connection(
                context("compare_malformed_source_resource_join_orders"),
                move |connection| {
                    let transaction = connection
                        .connection
                        .transaction()
                        .map_err(|_| SqliteOperationError::Failed)?;
                    let reference = read_game_scope_resource_usage_with_join_order(
                        &transaction,
                        "SELECT ?1 AS game_id",
                        [game_id.as_str()],
                        ResourceSourceJoinOrder::Reference,
                    )
                    .map_err(|_| SqliteOperationError::Failed)?;
                    let scoped = read_game_scope_resource_usage_with_join_order(
                        &transaction,
                        "SELECT ?1 AS game_id",
                        [game_id.as_str()],
                        ResourceSourceJoinOrder::RequestScopeFirst,
                    )
                    .map_err(|_| SqliteOperationError::Failed)?;
                    transaction
                        .commit()
                        .map_err(|_| SqliteOperationError::Failed)?;
                    Ok((reference, scoped))
                },
            )
            .expect("both query orders handle malformed persisted data");
        assert_eq!(malformed_pair.0, malformed_pair.1);
    }

    fn explain_query_plan(
        connection: &mut rusqlite::Connection,
        sql: &str,
    ) -> Result<Vec<String>, SqliteOperationError> {
        let mut statement = connection
            .prepare(&format!("EXPLAIN QUERY PLAN {sql}"))
            .map_err(|_| SqliteOperationError::Failed)?;
        let rows = statement
            .query_map([], |row| row.get::<_, String>(3))
            .map_err(|_| SqliteOperationError::Failed)?;
        rows.collect::<Result<Vec<_>, _>>()
            .map_err(|_| SqliteOperationError::Failed)
    }

    fn summarize_diagnostic_samples(samples: &[u64]) -> serde_json::Value {
        let mut ordered = samples.to_vec();
        ordered.sort_unstable();
        let p95_index = (ordered.len() * 95).div_ceil(100).saturating_sub(1);
        serde_json::json!({
            "count": ordered.len(),
            "min": ordered.first(),
            "median": ordered.get((ordered.len().saturating_sub(1)) / 2),
            "p95NearestRank": ordered.get(p95_index),
            "max": ordered.last(),
        })
    }

    #[test]
    #[ignore = "explicit Release-mode resource-accounting baseline against the retained representative fixture"]
    fn representative_resource_accounting_join_order_diagnostics() {
        use std::sync::{
            Arc,
            atomic::{AtomicU64, Ordering},
        };

        let profile = ObserverMeasurementFixtureProfile::named("representative-proposed")
            .expect("representative workload profile");
        let database_path = std::env::temp_dir()
            .join("argus-issue-76-slice-b-host-scale-v1")
            .join("representative-proposed")
            .join("library.sqlite3");
        assert!(database_path.is_file(), "the retained fixture must exist");
        let executor =
            SqliteDatabaseExecutor::open_with_capacity_and_view_key(&database_path, 16, [0x76; 32])
                .expect("database opens with the application SQLite configuration");
        let queries = SqliteObserverV1Queries::new(
            executor.clone(),
            ObserverV1ResourceLimits::new(32 * 1024 * 1024, 4_096, 100_000, 256, 128),
        );
        let fixture = queries
            .validate_deterministic_fixture(context("verify_resource_accounting_baseline"), profile)
            .expect("retained representative fixture matches its manifest");
        assert_eq!(fixture.game_ids.len(), profile.game_count);

        let build_started = Instant::now();
        let single_game_sql = build_game_scope_resource_usage_query(
            "SELECT ?1 AS game_id",
            ResourceSourceJoinOrder::RequestScopeFirst,
        );
        let reference_single_game_sql = build_game_scope_resource_usage_query(
            "SELECT ?1 AS game_id",
            ResourceSourceJoinOrder::Reference,
        );
        let batch_scope_sql = format!(
            "VALUES {}",
            (1..=RESOURCE_PREFLIGHT_MAX_GAMES_PER_WORK_UNIT)
                .map(|index| format!("(?{index})"))
                .collect::<Vec<_>>()
                .join(",")
        );
        let batch_sql = build_game_scope_resource_usage_query(
            &batch_scope_sql,
            ResourceSourceJoinOrder::RequestScopeFirst,
        );
        let plan_single_game_sql =
            single_game_sql.replace("?1", &format!("'{}'", fixture.game_ids[0]));
        let plan_reference_single_game_sql =
            reference_single_game_sql.replace("?1", &format!("'{}'", fixture.game_ids[0]));
        let plan_batch_scope_sql = format!(
            "VALUES {}",
            fixture.game_ids[..RESOURCE_PREFLIGHT_MAX_GAMES_PER_WORK_UNIT]
                .iter()
                .map(|game_id| format!("('{game_id}')"))
                .collect::<Vec<_>>()
                .join(",")
        );
        let plan_batch_sql = build_game_scope_resource_usage_query(
            &plan_batch_scope_sql,
            ResourceSourceJoinOrder::RequestScopeFirst,
        );
        let plan_reference_batch_sql = build_game_scope_resource_usage_query(
            &plan_batch_scope_sql,
            ResourceSourceJoinOrder::Reference,
        );
        let sql_build_ns = elapsed_diagnostic_ns(build_started);
        let (single_plan, reference_single_plan, batch_plan, reference_batch_plan) = executor
            .with_connection(
                context("explain_resource_accounting_baseline"),
                move |connection| {
                    Ok((
                        explain_query_plan(connection.connection, &plan_single_game_sql)?,
                        explain_query_plan(connection.connection, &plan_reference_single_game_sql)?,
                        explain_query_plan(connection.connection, &plan_batch_sql)?,
                        explain_query_plan(connection.connection, &plan_reference_batch_sql)?,
                    ))
                },
            )
            .expect("query plans are collected from the configured SQLite connection");
        assert!(
            reference_batch_plan
                .iter()
                .any(|step| step.contains("AUTOMATIC PARTIAL COVERING INDEX (is_current=?)")),
            "reference plan retains the captured current-source scan"
        );
        assert!(
            !batch_plan
                .iter()
                .any(|step| step.contains("AUTOMATIC PARTIAL COVERING INDEX (is_current=?)")),
            "scoped plan does not index current sources across unrelated Games"
        );
        assert!(
            batch_plan.iter().any(|step| {
                step.contains("SEARCH gm USING INDEX sqlite_autoindex_game_membership_2")
            }) && batch_plan.iter().any(|step| step
                .contains("SEARCH gcs USING COVERING INDEX idx_game_content_source_content")),
            "scoped plan uses the existing membership and content-source indexes"
        );
        eprintln!(
            "RESOURCE_ACCOUNTING_JOIN_ORDER_PLAN {}",
            serde_json::json!({
                "sqliteVersion": rusqlite::version(),
                "singleGameScoped": single_plan,
                "singleGameReference": reference_single_plan,
                "preflightBatch16Scoped": batch_plan,
                "preflightBatch16Reference": reference_batch_plan,
            })
        );

        let batch_ids = fixture.game_ids[..RESOURCE_PREFLIGHT_MAX_GAMES_PER_WORK_UNIT].to_vec();
        let phase_batch_sql = batch_sql.clone();
        let phase_batch_ids = batch_ids.clone();
        let phase_sample = executor
            .with_connection(
                context("measure_resource_accounting_phases"),
                move |connection| {
                    let prepare_started = Instant::now();
                    let mut statement = connection
                        .connection
                        .prepare(&phase_batch_sql)
                        .map_err(|_| SqliteOperationError::Failed)?;
                    let statement_prepare_ns = elapsed_diagnostic_ns(prepare_started);

                    let mut rows = statement
                        .query(rusqlite::params_from_iter(phase_batch_ids.iter()))
                        .map_err(|_| SqliteOperationError::Failed)?;
                    let execution_started = Instant::now();
                    let row = rows
                        .next()
                        .map_err(|_| SqliteOperationError::Failed)?
                        .expect("resource query returns one aggregate row");
                    let sqlite_execution_ns = elapsed_diagnostic_ns(execution_started);

                    let decode_started = Instant::now();
                    let raw_values = [
                        row.get::<_, i64>(0)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(1)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(2)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(3)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(4)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(5)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(6)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(7)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(8)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(9)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(10)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(11)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(12)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(13)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(14)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(15)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(16)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(17)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(18)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(19)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(20)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(21)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(22)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(23)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(24)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(25)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(26)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(27)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(28)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(29)
                            .map_err(|_| SqliteOperationError::Failed)?,
                        row.get::<_, i64>(30)
                            .map_err(|_| SqliteOperationError::Failed)?,
                    ];
                    let result_decode_ns = elapsed_diagnostic_ns(decode_started);

                    let conversion_started = Instant::now();
                    let converted = raw_values
                        .iter()
                        .map(|value| {
                            usize::try_from(*value).map_err(|_| SqliteOperationError::Failed)
                        })
                        .collect::<Result<Vec<_>, _>>()?;
                    let resource_result_conversion_ns = elapsed_diagnostic_ns(conversion_started);
                    assert_eq!(converted[0], RESOURCE_PREFLIGHT_MAX_GAMES_PER_WORK_UNIT);
                    Ok(serde_json::json!({
                        "statementPrepareNs": statement_prepare_ns,
                        "sqliteExecutionNs": sqlite_execution_ns,
                        "resultDecodeNs": result_decode_ns,
                        "resourceResultConversionNs": resource_result_conversion_ns,
                    }))
                },
            )
            .expect("resource-accounting phase sample completes");

        let single_ids = fixture.game_ids.clone();
        let batches = fixture.game_ids[..128]
            .chunks(RESOURCE_PREFLIGHT_MAX_GAMES_PER_WORK_UNIT)
            .map(|chunk| chunk.to_vec())
            .collect::<Vec<_>>();
        let (
            reference_single_game_samples,
            scoped_single_game_samples,
            reference_batch_samples,
            scoped_batch_samples,
        ) = executor
            .with_connection(
                context("compare_resource_accounting_join_orders"),
                move |connection| {
                    let transaction = connection
                        .connection
                        .transaction()
                        .map_err(|_| SqliteOperationError::Failed)?;
                    let mut reference_single = Vec::with_capacity(single_ids.len());
                    let mut scoped_single = Vec::with_capacity(single_ids.len());
                    for game_id in &single_ids {
                        let started = Instant::now();
                        let reference = read_game_scope_resource_usage_with_join_order(
                            &transaction,
                            "SELECT ?1 AS game_id",
                            [game_id.as_str()],
                            ResourceSourceJoinOrder::Reference,
                        )
                        .map_err(|_| SqliteOperationError::Failed)?;
                        reference_single.push(elapsed_diagnostic_ns(started));
                        let started = Instant::now();
                        let scoped = read_game_scope_resource_usage_with_join_order(
                            &transaction,
                            "SELECT ?1 AS game_id",
                            [game_id.as_str()],
                            ResourceSourceJoinOrder::RequestScopeFirst,
                        )
                        .map_err(|_| SqliteOperationError::Failed)?;
                        assert_eq!(reference, scoped);
                        assert_eq!(scoped.game_count, 1);
                        scoped_single.push(elapsed_diagnostic_ns(started));
                    }

                    let mut reference_batches = Vec::with_capacity(batches.len());
                    let mut scoped_batches = Vec::with_capacity(batches.len());
                    for game_ids in &batches {
                        let started = Instant::now();
                        let reference = read_game_id_batch_resource_usage_with_join_order(
                            &transaction,
                            game_ids,
                            ResourceSourceJoinOrder::Reference,
                        )
                        .map_err(|_| SqliteOperationError::Failed)?;
                        reference_batches.push(elapsed_diagnostic_ns(started));
                        let started = Instant::now();
                        let scoped = read_game_id_batch_resource_usage_with_join_order(
                            &transaction,
                            game_ids,
                            ResourceSourceJoinOrder::RequestScopeFirst,
                        )
                        .map_err(|_| SqliteOperationError::Failed)?;
                        assert_eq!(reference, scoped);
                        assert_eq!(scoped.game_count, game_ids.len());
                        scoped_batches.push(elapsed_diagnostic_ns(started));
                    }
                    transaction
                        .commit()
                        .map_err(|_| SqliteOperationError::Failed)?;
                    Ok::<_, SqliteOperationError>((
                        reference_single,
                        scoped_single,
                        reference_batches,
                        scoped_batches,
                    ))
                },
            )
            .expect("reference and scoped resource queries return equivalent results");

        let vm_batch_ids = fixture.game_ids[..RESOURCE_PREFLIGHT_MAX_GAMES_PER_WORK_UNIT].to_vec();
        let vm_steps = Arc::new(AtomicU64::new(0));
        let callback_steps = Arc::clone(&vm_steps);
        let (reference_vm_steps, scoped_vm_steps) = executor
            .with_connection(
                context("measure_resource_accounting_vm_steps"),
                move |connection| {
                    connection
                        .connection
                        .progress_handler(
                            1_000,
                            Some(move || {
                                callback_steps.fetch_add(1_000, Ordering::Relaxed);
                                false
                            }),
                        )
                        .map_err(|_| SqliteOperationError::Failed)?;
                    let measurements = (|| {
                        vm_steps.store(0, Ordering::Relaxed);
                        read_game_id_batch_resource_usage_with_join_order(
                            connection.connection,
                            &vm_batch_ids,
                            ResourceSourceJoinOrder::Reference,
                        )
                        .map_err(|_| SqliteOperationError::Failed)?;
                        let reference_steps = vm_steps.load(Ordering::Relaxed);
                        vm_steps.store(0, Ordering::Relaxed);
                        read_game_id_batch_resource_usage_with_join_order(
                            connection.connection,
                            &vm_batch_ids,
                            ResourceSourceJoinOrder::RequestScopeFirst,
                        )
                        .map_err(|_| SqliteOperationError::Failed)?;
                        let scoped_steps = vm_steps.load(Ordering::Relaxed);
                        Ok::<_, SqliteOperationError>((reference_steps, scoped_steps))
                    })();
                    connection
                        .connection
                        .progress_handler(0, None::<fn() -> bool>)
                        .map_err(|_| SqliteOperationError::Failed)?;
                    measurements
                },
            )
            .expect("SQLite VM counters are collected for both query plans");
        let post_validation = queries
            .validate_deterministic_fixture(
                context("verify_resource_accounting_baseline_after"),
                profile,
            )
            .expect("read-only diagnostics leave the verified fixture unchanged");
        assert_eq!(post_validation.game_ids, fixture.game_ids);
        eprintln!(
            "RESOURCE_ACCOUNTING_JOIN_ORDER {}",
            serde_json::json!({
                "profileId": "representative-proposed",
                "gameCount": fixture.game_ids.len(),
                "sqlBuildNs": sql_build_ns,
                "phaseSample": phase_sample,
                "singleGame": {
                    "referenceElapsedNs": summarize_diagnostic_samples(&reference_single_game_samples),
                    "scopedElapsedNs": summarize_diagnostic_samples(&scoped_single_game_samples),
                },
                "preflightBatch16": {
                    "referenceElapsedNs": summarize_diagnostic_samples(&reference_batch_samples),
                    "scopedElapsedNs": summarize_diagnostic_samples(&scoped_batch_samples),
                    "referenceApproximateVmSteps": reference_vm_steps,
                    "scopedApproximateVmSteps": scoped_vm_steps,
                },
            })
        );
    }

    #[test]
    #[ignore = "explicit Release-mode host-scale characterization"]
    fn full_scale_membership_query_phase_diagnostics() {
        full_scale_membership_query_phase_diagnostic("representative-proposed");
    }

    #[test]
    #[ignore = "explicit Release-mode stress characterization after representative admission"]
    fn full_scale_stress_membership_query_phase_diagnostics() {
        full_scale_membership_query_phase_diagnostic("stress-proposed");
    }

    #[test]
    #[ignore = "read-only analysis of a retained stress fixture's resource admission"]
    fn stress_membership_resource_admission_diagnostics() {
        let profile = ObserverMeasurementFixtureProfile::named("stress-proposed")
            .expect("stress workload profile");
        let database_path = std::env::temp_dir()
            .join("argus-issue-76-slice-b-host-scale-v1")
            .join("stress-proposed")
            .join("library.sqlite3");
        assert!(
            database_path.is_file(),
            "the retained stress fixture is required"
        );
        let limits = ObserverV1ResourceLimits::new(32 * 1024 * 1024, 4_096, 100_000, 256, 128);
        let executor =
            SqliteDatabaseExecutor::open_with_capacity_and_view_key(&database_path, 16, [0x76; 32])
                .expect("retained stress fixture opens for supported validation");
        let queries = SqliteObserverV1Queries::new(executor, limits);
        let fixture_before = queries
            .validate_deterministic_fixture(
                context("verify_stress_resource_admission_before"),
                profile,
            )
            .expect("the complete retained stress fixture manifest verifies");
        assert_eq!(fixture_before.game_ids.len(), profile.game_count);
        assert_eq!(fixture_before.prior_game_ids.len(), 256);
        let game_ids = fixture_before
            .game_ids
            .iter()
            .map(ToString::to_string)
            .collect::<Vec<_>>();
        let connection = rusqlite::Connection::open_with_flags(
            &database_path,
            rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_NO_MUTEX,
        )
        .expect("retained stress fixture opens read-only");
        let transaction = connection
            .unchecked_transaction()
            .expect("resource admission uses one coherent read snapshot");
        assert_eq!(game_ids.len(), profile.game_count);

        let mut active_usage = GameScopeResourceUsage::default();
        for batch in game_ids.chunks(RESOURCE_PREFLIGHT_MAX_GAMES_PER_WORK_UNIT) {
            let usage = read_game_id_batch_resource_usage(&transaction, batch)
                .expect("bounded resource batch is measurable");
            assert_eq!(usage.game_count, batch.len());
            assert!(usage.within_membership_limits(limits));
            add_game_scope_usage(&mut active_usage, usage)
                .expect("aggregate resource counters fit in usize");
            assert!(active_usage.within_membership_limits(limits));
        }

        let estimate = membership_payload_estimate(
            active_usage,
            GameScopeResourceUsage::default(),
            limits,
            fixture_before.prior_game_ids.len(),
            0,
        )
        .expect("resource estimate arithmetic is representable")
        .expect("membership cardinality and aggregate limits pass");
        eprintln!(
            "STRESS_MEMBERSHIP_RESOURCE_ADMISSION {}",
            serde_json::json!({
                "profileId": "stress-proposed",
                "gameCount": active_usage.game_count,
                "identityCount": active_usage.identity_total,
                "identitySchemeBytes": active_usage.identity_scheme_bytes_total,
                "identitySchemeJsonBytes": active_usage.identity_scheme_json_bytes_total,
                "projectionPeakBytes": active_usage.projection_peak_bytes,
                "responseBytes": estimate.response_bytes,
                "responseFrameBytes": estimate.response_frame_bytes,
                "responseSerializationPeakBytes": estimate.response_serialization_peak_bytes,
                "responseFramingPeakBytes": estimate.response_framing_peak_bytes,
                "jniDynamicUnicodeBytesUpperBound": active_usage
                    .identity_scheme_json_bytes_total
                    .saturating_add(estimate.prior_detail_response_bytes),
                "jniDeliveryPeakBytes": estimate.jni_delivery_peak_bytes,
                "maxResponseBytes": limits.max_response_bytes,
                "accountedAllocationBytes": estimate.accounted_allocation_bytes,
                "maxAccountedAllocationBytes": limits.max_accounted_allocation_bytes,
                "responseLimitExceeded": estimate.response_bytes > limits.max_response_bytes,
                "allocationLimitExceeded": estimate.accounted_allocation_bytes
                    > limits.max_accounted_allocation_bytes,
                "verifiedPriorIdInputCount": fixture_before.prior_game_ids.len(),
            })
        );
        transaction
            .commit()
            .expect("read-only diagnostic transaction ends cleanly");
        drop(connection);
        let fixture_after = queries
            .validate_deterministic_fixture(
                context("verify_stress_resource_admission_after"),
                profile,
            )
            .expect("the complete retained stress fixture manifest remains valid");
        assert_eq!(fixture_after.game_ids, fixture_before.game_ids);
        assert_eq!(fixture_after.prior_game_ids, fixture_before.prior_game_ids);
    }

    fn full_scale_membership_query_phase_diagnostic(profile_id: &str) {
        let profile = ObserverMeasurementFixtureProfile::named(profile_id)
            .expect("representative workload profile");
        assert!(matches!(
            profile_id,
            "representative-proposed" | "stress-proposed"
        ));
        let fixture_directory = std::env::temp_dir()
            .join("argus-issue-76-slice-b-host-scale-v1")
            .join(profile_id);
        std::fs::create_dir_all(&fixture_directory)
            .expect("host-scale fixture directory is available");
        let database_path = fixture_directory.join("library.sqlite3");
        let fixture_reused = database_path.is_file();
        if !fixture_reused {
            for sidecar in ["library.sqlite3-wal", "library.sqlite3-shm"] {
                assert!(
                    !fixture_directory.join(sidecar).exists(),
                    "stale SQLite sidecar without a database must not be reused"
                );
            }
        }
        let executor =
            SqliteDatabaseExecutor::open_with_capacity_and_view_key(&database_path, 16, [0x76; 32])
                .expect("database opens");
        let limits = ObserverV1ResourceLimits::new(32 * 1024 * 1024, 4_096, 100_000, 256, 128);
        let queries = SqliteObserverV1Queries::new(executor.clone(), limits);

        let preparation_started = Instant::now();
        if !fixture_reused {
            queries
                .prepare_deterministic_fixture(context("prepare_full_scale_diagnostic"), profile)
                .expect("representative fixture prepares and verifies");
        }
        let preparation_ns = if fixture_reused {
            0
        } else {
            elapsed_diagnostic_ns(preparation_started)
        };
        eprintln!(
            "HOST_SCALE_FIXTURE_PREPARED {}",
            serde_json::json!({"profileId": profile_id, "preparationNs": preparation_ns, "fixtureReused": fixture_reused})
        );

        let validation_started = Instant::now();
        let fixture = queries
            .validate_deterministic_fixture(context("verify_full_scale_diagnostic"), profile)
            .expect("existing representative fixture verifies");
        let existing_validation_ns = elapsed_diagnostic_ns(validation_started);
        eprintln!(
            "HOST_SCALE_FIXTURE_VERIFIED {}",
            serde_json::json!({"profileId": profile_id, "validationNs": existing_validation_ns})
        );

        let game_id = fixture
            .game_ids
            .first()
            .expect("fixture GameId")
            .to_string();
        let game_key = format!("'{game_id}'");
        let plans_to_collect = vec![
            (
                "membership_page_first".to_owned(),
                "SELECT r.game_id, r.display_title, r.platform_id,
                        r.presentation_region, r.selected_cover_asset_id,
                        r.release_date, library_view.effective_hydration_state,
                        r.availability_state, r.content_count, r.source_count,
                        COALESCE(CAST(strftime('%s', r.updated_at) AS INTEGER) * 1000,
                                 CAST(r.updated_at AS INTEGER) * 1000, 0)
                 FROM game_library_row r
                 CROSS JOIN game g ON g.game_id = r.game_id
                 CROSS JOIN temp.library_view_current AS library_view
                   ON library_view.game_id = r.game_id
                 WHERE g.lifecycle_state = 'active'
                   AND NOT EXISTS (
                       SELECT 1 FROM game_redirect redirect
                       WHERE redirect.game_id = r.game_id
                   )
                 ORDER BY r.display_title COLLATE NOCASE ASC, r.game_id ASC
                 LIMIT 129"
                    .to_owned(),
            ),
            (
                "identity_view_state".to_owned(),
                "SELECT generation_id, identity_membership_revision, query_contract_version
                 FROM library_view_state WHERE singleton_key = 1"
                    .to_owned(),
            ),
            (
                "detail_game_row".to_owned(),
                format!(
                    "SELECT platform_id, lifecycle_state,
                            COALESCE((SELECT effective_hydration_state
                                      FROM temp.library_view_current
                                      WHERE game_id = game.game_id), game.hydration_state),
                            fallback_title,
                            (SELECT availability_state FROM game_library_row
                             WHERE game_id = game.game_id)
                     FROM game WHERE game_id = {game_key}"
                ),
            ),
            (
                "detail_memberships".to_owned(),
                format!(
                    "SELECT game_content_id, relationship, grouping_basis, grouping_revision
                     FROM game_membership
                     WHERE game_id = {game_key} AND is_current = 1
                     ORDER BY CASE relationship WHEN 'primary_content' THEN 0 ELSE 1 END,
                              game_content_id ASC"
                ),
            ),
            (
                "detail_identity_join".to_owned(),
                format!(
                    "SELECT gc.game_content_id, gc.platform_id, gc.content_type,
                            gc.presence_state, gc.identification_state,
                            COUNT(DISTINCT CASE WHEN gcs.is_current = 1
                              THEN gcs.game_content_source_id END),
                            ci.scheme_id, ci.identity_revision, ci.identity_value,
                            ci.proving_source_entry_id, ci.proving_association_key,
                            ci.proving_source_fingerprint, ci.proving_derived_fingerprint,
                            ci.proving_scan_run_id,
                            (SELECT coordinate_kind FROM source_entry
                             WHERE source_entry_id = ci.proving_source_entry_id)
                     FROM game_membership gm
                     JOIN game_content gc ON gc.game_content_id = gm.game_content_id
                     LEFT JOIN game_content_source gcs
                       ON gcs.game_content_id = gc.game_content_id
                     LEFT JOIN content_identity ci
                       ON ci.game_content_id = gc.game_content_id AND ci.is_current = 1
                     WHERE gm.game_id = {game_key} AND gm.is_current = 1
                     GROUP BY gc.game_content_id, gc.platform_id, gc.content_type,
                              gc.presence_state, gc.identification_state,
                              ci.content_identity_id
                     ORDER BY gc.game_content_id ASC"
                ),
            ),
            (
                "direct_redirect".to_owned(),
                format!("SELECT canonical_game_id FROM game_redirect WHERE game_id = {game_key}"),
            ),
        ];
        let query_plans = executor
            .with_connection(
                context("explain_full_scale_membership"),
                move |connection| {
                    plans_to_collect
                        .into_iter()
                        .map(|(name, sql)| {
                            let plan = explain_query_plan(connection.connection, &sql)?;
                            Ok((name, plan))
                        })
                        .collect::<Result<Vec<_>, SqliteOperationError>>()
                },
            )
            .expect("query plans are collected on the configured executor connection");
        eprintln!(
            "MEMBERSHIP_QUERY_PLANS {}",
            serde_json::json!({"profileId": profile_id, "queryPlans": &query_plans})
        );

        *FULL_MEMBERSHIP_PHASE_DIAGNOSTICS
            .lock()
            .expect("full membership diagnostics lock") = None;
        super::super::executor::reset_observer_snapshot_diagnostics();
        let prior_game_ids = fixture
            .prior_game_ids
            .iter()
            .map(|id| GameId::try_from(id.as_str()).expect("fixture prior GameId"))
            .collect::<Vec<_>>();
        begin_full_membership_execution_unit_capture();
        let query_started = Instant::now();
        let query_cancellation = ObserverCancellationHandle::new();
        query_cancellation.enable_full_membership_diagnostics_for_tests();
        let query_result = queries.all_active_library_membership(
            context("full_scale_membership_diagnostic"),
            &prior_game_ids,
            query_cancellation.clone(),
        );
        let query_ns = elapsed_diagnostic_ns(query_started);
        let (unit_capture_ns, dropped_unit_events, unit_aggregates, unit_events) =
            take_full_membership_execution_unit_capture();
        eprintln!(
            "FULL_MEMBERSHIP_EXECUTION_UNITS {}",
            full_membership_execution_unit_trace_json(
                profile_id,
                unit_capture_ns,
                dropped_unit_events,
                &unit_aggregates,
                &unit_events,
            )
        );
        let oversized_resource_preflight_batches = unit_events
            .iter()
            .filter(|event| event.kind == "resource_preflight_batch" && event.cardinality > 16)
            .map(|event| event.cardinality)
            .collect::<Vec<_>>();
        let post_query_validation_started = Instant::now();
        let post_query_validation = queries.validate_deterministic_fixture(
            context("verify_full_scale_diagnostic_after_query"),
            profile,
        );
        let post_query_validation_ns = elapsed_diagnostic_ns(post_query_validation_started);
        let (snapshot_begin_ns, snapshot_begin_count) =
            super::super::executor::stop_observer_snapshot_diagnostics();
        eprintln!(
            "HOST_SCALE_FIXTURE_POST_QUERY_VERIFIED {}",
            serde_json::json!({
                "profileId": profile_id,
                "validationNs": post_query_validation_ns,
                "validated": post_query_validation.is_ok()
            })
        );
        assert!(
            oversized_resource_preflight_batches.is_empty(),
            "resource-preflight work units exceeded 16 Games: {oversized_resource_preflight_batches:?}"
        );
        post_query_validation.expect("observer query leaves the retained fixture unchanged");
        let result = match query_result {
            Ok(result) => result,
            Err(error) => {
                eprintln!(
                    "FULL_MEMBERSHIP_FAILURE {}",
                    serde_json::json!({
                        "profileId": profile_id,
                        "error": format!("{error:?}"),
                        "queryElapsedNs": query_ns,
                        "requestDeadlineNs": MEMBERSHIP_REQUEST_TIMEOUT.as_nanos(),
                        "requestDeadlineExceeded": query_cancellation
                            .effective_request_deadline()
                            .is_some_and(|deadline| Instant::now() >= deadline),
                        "anyDeadlineExceeded": query_cancellation.deadline_exceeded(),
                        "terminalPhase": format!("{:?}", query_cancellation.measurement_phase()),
                        "membershipDetailAttempts": query_cancellation.membership_detail_read_attempt_count_for_tests(),
                        "measurement": format!("{:?}", query_cancellation.measurement_snapshot()),
                    })
                );
                panic!("host-scale membership failed: {error:?}");
            }
        };
        let diagnostics = FULL_MEMBERSHIP_PHASE_DIAGNOSTICS
            .lock()
            .expect("full membership diagnostics lock")
            .expect("query phase diagnostics were published");
        assert!(
            result.len() <= diagnostics.estimated_response_bytes,
            "serialized membership body {} exceeds preflight estimate {}",
            result.len(),
            diagnostics.estimated_response_bytes
        );

        let result_value: Value = serde_json::from_slice(&result).expect("result JSON");
        assert_eq!(
            result_value["gameIds"].as_array().expect("Game IDs").len(),
            profile.game_count
        );
        assert_eq!(
            result_value["priorLookups"]
                .as_array()
                .expect("prior lookups")
                .len(),
            fixture.prior_game_ids.len() - 1
        );
        let returned_identity_count = result_value["memberIdentityBindings"]
            .as_array()
            .expect("membership identity bindings")
            .iter()
            .map(|binding| {
                binding["result"]["contentIdentities"]
                    .as_array()
                    .map_or(0, Vec::len)
            })
            .sum::<usize>();
        assert_eq!(returned_identity_count, fixture.manifest.identity_count);
        let prior_redirect_count = result_value["priorLookups"]
            .as_array()
            .expect("prior lookups")
            .iter()
            .filter(|lookup| lookup["result"]["kind"] == "Redirected")
            .count();
        let prior_absent_count = result_value["priorLookups"]
            .as_array()
            .expect("prior lookups")
            .iter()
            .filter(|lookup| lookup["result"]["kind"] == "GameNotFound")
            .count();
        assert_eq!(prior_redirect_count, 1);
        assert_eq!(prior_absent_count, profile.prior_lookup_count - 2);

        let history_started = Instant::now();
        let history_result = queries
            .retained_library_refresh_history(
                context("full_scale_retained_history_diagnostic"),
                1,
                2,
                ObserverCancellationHandle::new(),
            )
            .expect("complete retained history fits the supported boundary");
        let history_query_ns = elapsed_diagnostic_ns(history_started);
        let history_value: Value =
            serde_json::from_slice(&history_result).expect("retained history JSON");
        assert_eq!(
            history_value["retainedJobCount"].as_u64(),
            Some(profile.retained_job_count as u64)
        );
        assert_eq!(
            history_value["jobs"]
                .as_array()
                .expect("retained jobs")
                .len(),
            profile.retained_job_count
        );
        if profile_id == "stress-proposed" {
            let boundary_queries = SqliteObserverV1Queries::new(
                executor.clone(),
                ObserverV1ResourceLimits::new(32 * 1024 * 1024, 512, 100_000, 256, 128),
            );
            let boundary_history = boundary_queries
                .retained_library_refresh_history(
                    context("full_scale_retained_history_511_boundary"),
                    1,
                    2,
                    ObserverCancellationHandle::new(),
                )
                .expect("all 512 retained jobs fit at the configured boundary");
            let boundary_value: Value =
                serde_json::from_slice(&boundary_history).expect("512-job history JSON");
            assert_eq!(boundary_value["retainedJobCount"].as_u64(), Some(512));
            assert_eq!(boundary_value["jobs"].as_array().unwrap().len(), 512);
            let below_boundary_queries = SqliteObserverV1Queries::new(
                executor.clone(),
                ObserverV1ResourceLimits::new(32 * 1024 * 1024, 511, 100_000, 256, 128),
            );
            assert!(matches!(
                below_boundary_queries.retained_library_refresh_history(
                    context("full_scale_retained_history_below_512_boundary"),
                    1,
                    2,
                    ObserverCancellationHandle::new(),
                ),
                Err(ObserverV1QueryError::ResourceLimitExceeded)
            ));
        }

        let history_envelope_started = Instant::now();
        let history_response_body =
            super::super::observer_v1::serialize_observer_success_response_v1_from_json_bounded(
                &history_result,
                super::super::observer_v1::ObserverV1SuccessResponseMetadata {
                    request_id: "00000000000000000000000000000001",
                    connection_id: "00000000000000000000000000000002",
                    attempt_id: "00000000000000000000000000000003",
                    observer_started_elapsed_realtime_ms: 1,
                    observer_finished_elapsed_realtime_ms: 2,
                },
                limits.max_response_bytes,
                &ObserverCancellationHandle::new(),
            )
            .expect("retained history response envelope serializes");
        let history_envelope_ns = elapsed_diagnostic_ns(history_envelope_started);
        let history_frame_started = Instant::now();
        let history_response_frame = super::super::observer_v1::frame_observer_message_v1_bounded(
            &history_response_body,
            limits.max_response_bytes + 4,
            &ObserverCancellationHandle::new(),
        )
        .expect("retained history response frame serializes");
        let history_frame_ns = elapsed_diagnostic_ns(history_frame_started);

        let envelope_started = Instant::now();
        let response_body =
            super::super::observer_v1::serialize_observer_success_response_v1_from_json_bounded(
                &result,
                super::super::observer_v1::ObserverV1SuccessResponseMetadata {
                    request_id: "00000000000000000000000000000001",
                    connection_id: "00000000000000000000000000000002",
                    attempt_id: "00000000000000000000000000000003",
                    observer_started_elapsed_realtime_ms: 1,
                    observer_finished_elapsed_realtime_ms: 2,
                },
                limits.max_response_bytes,
                &ObserverCancellationHandle::new(),
            )
            .expect("success response envelope serializes");
        let response_envelope_ns = elapsed_diagnostic_ns(envelope_started);
        let frame_started = Instant::now();
        let response_frame = super::super::observer_v1::frame_observer_message_v1_bounded(
            &response_body,
            limits.max_response_bytes + 4,
            &ObserverCancellationHandle::new(),
        )
        .expect("response frame serializes");
        let response_frame_ns = elapsed_diagnostic_ns(frame_started);

        eprintln!(
            "FULL_MEMBERSHIP_DIAGNOSTIC {}",
            serde_json::json!({
                "profileId": profile_id,
                "gameCount": profile.game_count,
                "membershipCount": fixture.manifest.membership_count,
                "identityCount": fixture.manifest.identity_count,
                "returnedIdentityCount": returned_identity_count,
                "priorInputCount": fixture.prior_game_ids.len(),
                "priorRedirectCount": prior_redirect_count,
                "priorAbsentCount": prior_absent_count,
                "preparationNs": preparation_ns,
                "existingFixtureValidationNs": existing_validation_ns,
                "pageEnumerationNs": diagnostics.page_enumeration_ns,
                "pageQueryCount": diagnostics.page_query_count,
                "resourcePreflightNs": diagnostics.resource_preflight_ns,
                "revisionFencedDetailRetrievalNs": diagnostics.detail_retrieval_ns,
                "detailReadCount": diagnostics.detail_read_count,
                "priorIdResolutionNs": diagnostics.prior_id_resolution_ns,
                "priorIdQueryCount": diagnostics.prior_id_query_count,
                "membershipAssemblyNs": diagnostics.membership_assembly_ns,
                "membershipAssemblyCount": diagnostics.membership_assembly_count,
                "priorResultAssemblyNs": diagnostics.prior_result_assembly_ns,
                "priorResultAssemblyCount": diagnostics.prior_result_assembly_count,
                "resultJsonSerializationNs": diagnostics.result_json_serialization_ns,
                "completeQueryNs": query_ns,
                "snapshotBeginNs": snapshot_begin_ns,
                "snapshotBeginCount": snapshot_begin_count,
                "resultJsonBytes": result.len(),
                "membershipEstimateUpperBoundBytes": diagnostics.estimated_response_bytes,
                "membershipEstimateMarginBytes": diagnostics
                    .estimated_response_bytes
                    .checked_sub(result.len())
                    .expect("preflight estimate covers serialized membership JSON"),
                "responseEnvelopeSerializationNs": response_envelope_ns,
                "responseBodyBytes": response_body.len(),
                "responseFrameSerializationNs": response_frame_ns,
                "responseFrameBytes": response_frame.len(),
                "queryPlans": query_plans,
            })
        );
        eprintln!(
            "MEMBERSHIP_RESOURCE_ACCOUNTING {}",
            serde_json::json!({
                "profileId": profile_id,
                "resourcePreflightExecutionUnitCount": diagnostics.resource_preflight_execution_unit_count,
                "resourcePreflightMaxUnitNs": diagnostics.resource_preflight_max_unit_ns,
                "resourcePreflightMaxBatchGames": diagnostics.resource_preflight_max_batch_games,
                "activeIdentityResponseEstimateBytes": diagnostics.active_identity_response_bytes,
                "activeIdentitySchemeStorageReserveBytes": diagnostics
                    .active_identity_scheme_storage_bytes,
                "activeIdentityDtoAllocationBytes": diagnostics
                    .active_identity_dto_allocation_bytes,
                "activeIdentityIndexAllocationBytes": diagnostics
                    .active_identity_index_allocation_bytes,
                "activeMembershipAssemblyPeakBytes": diagnostics
                    .active_membership_assembly_peak_bytes,
                "priorDetailResponseEstimateBytes": diagnostics.prior_detail_response_bytes,
                "activeProjectionPeakBytes": diagnostics.active_projection_peak_bytes,
                "priorProjectionPeakBytes": diagnostics.prior_projection_peak_bytes,
                "priorLookupOwnedAllocationBytes": diagnostics.prior_lookup_allocation_bytes,
                "priorLookupAssemblyPeakBytes": diagnostics
                    .prior_lookup_assembly_peak_bytes,
                "totalResponseEstimateBytes": diagnostics.estimated_response_bytes,
                "totalResponseFrameEstimateBytes": diagnostics.estimated_response_frame_bytes,
                "responseSerializationPeakBytes": diagnostics.response_serialization_peak_bytes,
                "resultSerializationPeakBytes": diagnostics.result_serialization_peak_bytes,
                "responseFramingPeakBytes": diagnostics.response_framing_peak_bytes,
                "jniDynamicUnicodeBytesUpperBound": diagnostics
                    .jni_dynamic_unicode_bytes_upper_bound,
                "jniDeliveryPeakBytes": diagnostics.jni_delivery_peak_bytes,
                "accountedObserverAllocationBytes": diagnostics.accounted_observer_allocation_bytes,
            })
        );
        eprintln!(
            "RETAINED_HISTORY_DIAGNOSTIC {}",
            serde_json::json!({
                "profileId": profile_id,
                "retainedJobCount": profile.retained_job_count,
                "retainedHistoryQueryNs": history_query_ns,
                "retainedHistoryJsonBytes": history_result.len(),
                "retainedHistoryEnvelopeSerializationNs": history_envelope_ns,
                "retainedHistoryResponseBodyBytes": history_response_body.len(),
                "retainedHistoryFrameSerializationNs": history_frame_ns,
                "retainedHistoryResponseFrameBytes": history_response_frame.len(),
            })
        );

        #[cfg(all(feature = "observer-measurement", feature = "test-support"))]
        if profile_id == "stress-proposed" {
            full_scale_stress_overlap_and_cancellation_diagnostic(&database_path);
        }
    }

    /// Checks ordinary executor work during a stress membership query, then
    /// verifies cancellation cleanup and ordinary executor reuse on the same fixture.
    #[cfg(all(feature = "observer-measurement", feature = "test-support"))]
    fn full_scale_stress_overlap_and_cancellation_diagnostic(database_path: &std::path::Path) {
        let profile = ObserverMeasurementFixtureProfile::named("stress-proposed")
            .expect("stress workload profile");
        assert!(
            database_path.is_file(),
            "the retained stress fixture is required; this diagnostic never seeds it"
        );
        let limits = ObserverV1ResourceLimits::new(32 * 1024 * 1024, 4_096, 100_000, 256, 128);
        let executor =
            SqliteDatabaseExecutor::open_with_capacity_and_view_key(database_path, 16, [0x76; 32])
                .expect("retained stress fixture opens for supported validation");
        let queries = SqliteObserverV1Queries::new(executor.clone(), limits);
        let fixture_before = queries
            .validate_deterministic_fixture(
                context("verify_stress_overlap_and_cancellation_before"),
                profile,
            )
            .expect("the complete retained stress fixture manifest verifies");
        assert_eq!(fixture_before.game_ids.len(), profile.game_count);
        assert_eq!(fixture_before.manifest.identity_count, 75_000);
        assert_eq!(
            fixture_before.prior_game_ids.len(),
            profile.prior_lookup_count
        );
        let baseline_ordinary_game_count = executor
            .with_connection(
                context("host_scale_ordinary_overlap_baseline"),
                |connection| {
                    let game_count = connection
                        .connection
                        .query_row("SELECT COUNT(*) FROM game", [], |row| row.get::<_, i64>(0))
                        .map_err(|_| SqliteOperationError::Failed)?;
                    Ok(game_count)
                },
            )
            .expect("baseline ordinary executor read completes");
        let prior_game_ids = fixture_before
            .prior_game_ids
            .iter()
            .map(|id| GameId::try_from(id.as_str()).expect("fixture prior GameId"))
            .collect::<Vec<_>>();

        let overlap_cancellation = ObserverCancellationHandle::new();
        let overlap_cancel_for_cleanup = overlap_cancellation.clone();
        let (progress_tx, progress_rx) = std::sync::mpsc::channel();
        let progress_reported = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let report_once = Arc::clone(&progress_reported);
        overlap_cancellation.with_progress_hook_for_tests(move || {
            if !report_once.swap(true, Ordering::AcqRel) {
                let _ = progress_tx.send(Instant::now());
            }
        });
        let overlap_queries = SqliteObserverV1Queries::new(executor.clone(), limits);
        let membership_active = Arc::new(std::sync::atomic::AtomicBool::new(true));
        let membership_active_for_worker = Arc::clone(&membership_active);
        let overlap_started = Instant::now();
        let overlap_worker = std::thread::spawn(move || {
            let result = overlap_queries.all_active_library_membership(
                context("host_scale_membership_overlap"),
                &prior_game_ids,
                overlap_cancellation,
            );
            membership_active_for_worker.store(false, Ordering::Release);
            result
        });
        let first_progress_at = progress_rx.recv_timeout(Duration::from_secs(10));

        let ordinary_worker_started = Arc::new(Mutex::new(None));
        let ordinary_worker_started_for_query = Arc::clone(&ordinary_worker_started);
        let ordinary_submitted = Instant::now();
        let ordinary_result = if first_progress_at.is_ok() {
            Some(executor.with_connection(
                context("host_scale_ordinary_overlap_read"),
                move |connection| {
                    if let Ok(mut started) = ordinary_worker_started_for_query.lock() {
                        *started = Some(Instant::now());
                    }
                    let game_count = connection
                        .connection
                        .query_row("SELECT COUNT(*) FROM game", [], |row| row.get::<_, i64>(0))
                        .map_err(|_| SqliteOperationError::Failed)?;
                    Ok(game_count)
                },
            ))
        } else {
            let _ = overlap_cancel_for_cleanup.cancel();
            None
        };
        let ordinary_finished = Instant::now();
        let ordinary_worker_started = ordinary_worker_started
            .lock()
            .ok()
            .and_then(|started| *started);
        let ordinary_overlap_observed = membership_active.load(Ordering::Acquire);
        let overlap_result = overlap_worker.join();
        let overlap_finished = Instant::now();
        let fixture_after_overlap_result =
            queries.validate_deterministic_fixture(context("verify_stress_overlap_after"), profile);
        let ordinary_game_count = ordinary_result
            .as_ref()
            .and_then(|result| result.as_ref().ok())
            .copied();
        let overlap_result_bytes = overlap_result
            .as_ref()
            .ok()
            .and_then(|result| result.as_ref().ok())
            .map(Vec::len);
        let fixture_matches_after_overlap = fixture_after_overlap_result
            .as_ref()
            .is_ok_and(|fixture_after| fixture_after.manifest == fixture_before.manifest);
        eprintln!(
            "STRESS_ORDINARY_OVERLAP_ATTEMPT {}",
            serde_json::json!({
                "ordinaryGameCount": ordinary_game_count,
                "baselineOrdinaryGameCount": baseline_ordinary_game_count,
                "ordinaryOverlapObserved": ordinary_overlap_observed,
                "membershipResultJsonBytes": overlap_result_bytes,
                "membershipDurationNs": overlap_finished
                    .duration_since(overlap_started)
                    .as_nanos(),
                "fixtureManifestVerifiedAfter": fixture_matches_after_overlap,
            })
        );
        assert!(
            first_progress_at.is_ok(),
            "stress membership did not reach SQLite work within the bounded setup interval: {first_progress_at:?}"
        );
        let ordinary_game_count = ordinary_result
            .expect("ordinary overlap read was started")
            .expect("ordinary shared-executor read completes");
        let overlap_result = overlap_result
            .expect("full stress membership worker remains joinable")
            .expect("full stress membership query completes during ordinary work");
        let overlap_value: Value =
            serde_json::from_slice(&overlap_result).expect("complete overlap membership JSON");
        assert_eq!(ordinary_game_count, baseline_ordinary_game_count);
        assert_eq!(
            overlap_value["gameIds"].as_array().expect("Game IDs").len(),
            profile.game_count
        );
        assert!(
            ordinary_overlap_observed,
            "ordinary work completed after the membership request had already ended"
        );
        let fixture_after_overlap = fixture_after_overlap_result
            .expect("ordinary overlap leaves the retained fixture unchanged");
        assert_eq!(fixture_after_overlap.manifest, fixture_before.manifest);
        eprintln!(
            "STRESS_ORDINARY_OVERLAP_DIAGNOSTIC {}",
            serde_json::json!({
                "profileId": "stress-proposed",
                "gameCount": profile.game_count,
                "identityCount": fixture_before.manifest.identity_count,
                "firstSqlProgressNs": first_progress_at
                    .as_ref()
                    .ok()
                    .map(|started| started.duration_since(overlap_started).as_nanos()),
                "ordinaryOverlapObserved": ordinary_overlap_observed,
                "ordinaryGameCount": ordinary_game_count,
                "baselineOrdinaryGameCount": baseline_ordinary_game_count,
                "ordinaryQueueWaitNs": ordinary_worker_started
                    .map(|started| started.duration_since(ordinary_submitted).as_nanos()),
                "ordinaryWorkerExecutionNs": ordinary_worker_started
                    .map(|started| ordinary_finished.duration_since(started).as_nanos()),
                "membershipResultJsonBytes": overlap_result.len(),
                "membershipDurationNs": overlap_finished
                    .duration_since(overlap_started)
                    .as_nanos(),
            })
        );

        let cancellation = ObserverCancellationHandle::new();
        let (cancel_progress_tx, cancel_progress_rx) = std::sync::mpsc::channel();
        let cancel_progress_reported = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let report_cancel_progress_once = Arc::clone(&cancel_progress_reported);
        cancellation.with_progress_hook_for_tests(move || {
            if !report_cancel_progress_once.swap(true, Ordering::AcqRel) {
                let _ = cancel_progress_tx.send(());
            }
        });
        let cancellation_queries = SqliteObserverV1Queries::new(executor.clone(), limits);
        let cancellation_for_worker = cancellation.clone();
        let cancellation_prior_game_ids = fixture_before
            .prior_game_ids
            .iter()
            .map(|id| GameId::try_from(id.as_str()).expect("fixture prior GameId"))
            .collect::<Vec<_>>();
        let cancellation_worker = std::thread::spawn(move || {
            cancellation_queries.all_active_library_membership(
                context("host_scale_membership_cancellation"),
                &cancellation_prior_game_ids,
                cancellation_for_worker,
            )
        });
        let cancel_progress = cancel_progress_rx.recv_timeout(Duration::from_secs(10));
        let cancellation_started = Instant::now();
        let cancellation_requested = cancellation.cancel();
        let cancelled_result = cancellation_worker.join();
        let cancellation_terminal = Instant::now();
        let cancellation_measurement = cancellation.measurement_snapshot();
        let reuse_started = Instant::now();
        let reuse_result = executor.with_connection(
            context("host_scale_post_cancel_executor_reuse"),
            |connection| {
                let game_count = connection
                    .connection
                    .query_row("SELECT COUNT(*) FROM game", [], |row| row.get::<_, i64>(0))
                    .map_err(|_| SqliteOperationError::Failed)?;
                Ok(game_count)
            },
        );
        let reuse_finished = Instant::now();
        let fixture_after_result = queries.validate_deterministic_fixture(
            context("verify_stress_overlap_and_cancellation_after"),
            profile,
        );
        let cancellation_phase = cancellation_measurement.cancellation_phase;
        let reused_game_count = reuse_result.as_ref().ok().copied();
        let fixture_manifest_matches = fixture_after_result
            .as_ref()
            .is_ok_and(|fixture_after| fixture_after.manifest == fixture_before.manifest);
        let cancellation_completed_with_reuse =
            cancellation_measurement.cancellation_completed_with_reuse(reuse_result.is_ok());
        eprintln!(
            "STRESS_CANCELLATION_TERMINAL_ATTEMPT {}",
            serde_json::json!({
                "profileId": "stress-proposed",
                "outcome": "Cancelled",
                "cancellationPhase": format!("{:?}", cancellation_measurement.cancellation_phase),
                "operationStartedNs": cancellation_measurement.operation_started_ns,
                "cancelInitiatedNs": cancellation_measurement.cancel_initiated_ns,
                "snapshotReleasedNs": cancellation_measurement.snapshot_released_ns,
                "interruptRetiredNs": cancellation_measurement.interrupt_retired_ns,
                "operationTerminatedNs": cancellation_measurement.operation_terminated_ns,
                "phaseGateWaitNs": cancellation_measurement.phase_gate_wait_ns,
                "phaseGateTimedOut": cancellation_measurement.phase_gate_timed_out,
                "terminalObservationNs": cancellation_terminal
                    .duration_since(cancellation_started)
                    .as_nanos(),
                "ordinaryExecutorReuse": reuse_result.is_ok(),
                "lifecycleAccepted": cancellation_completed_with_reuse,
                "ordinaryReuseGameCount": reused_game_count,
                "ordinaryReuseDurationNs": reuse_finished
                    .duration_since(reuse_started)
                    .as_nanos(),
                "fixtureManifestVerifiedBeforeAndAfter": fixture_manifest_matches,
            })
        );
        assert!(
            cancel_progress.is_ok(),
            "cancellable stress membership did not reach SQLite work: {cancel_progress:?}"
        );
        assert!(
            cancellation_requested
                .as_ref()
                .is_ok_and(|recorded| *recorded),
            "stress membership was no longer active when cancellation was requested: {cancellation_requested:?}"
        );
        assert!(
            matches!(&cancelled_result, Ok(Err(ObserverV1QueryError::Cancelled))),
            "unexpected stress cancellation result: {cancelled_result:?}"
        );
        let cancellation_phase =
            cancellation_phase.expect("stress cancellation records its observed phase");
        assert!(
            matches!(
                cancellation_phase,
                ObserverMeasurementPhase::Sql | ObserverMeasurementPhase::Assembly
            ),
            "stress cancellation reached an unexpected phase: {cancellation_phase:?}"
        );
        assert!(cancellation_measurement.cancel_initiated_ns.is_some());
        assert!(cancellation_measurement.snapshot_released_ns.is_some());
        assert!(cancellation_measurement.interrupt_retired_ns.is_some());
        assert!(cancellation_measurement.operation_terminated_ns.is_some());
        assert!(!cancellation_measurement.phase_gate_timed_out);
        let reused_game_count =
            reuse_result.expect("ordinary executor operation succeeds after cancellation cleanup");
        assert_eq!(reused_game_count, baseline_ordinary_game_count);
        let fixture_after = fixture_after_result
            .expect("overlap and cancellation leave the retained fixture unchanged");
        assert_eq!(fixture_after.manifest, fixture_before.manifest);
        assert!(
            cancellation_completed_with_reuse,
            "stress cancellation cleanup milestones were not accepted: {cancellation_measurement:?}"
        );
        eprintln!(
            "STRESS_CANCELLATION_DIAGNOSTIC {}",
            serde_json::json!({
                "profileId": "stress-proposed",
                "outcome": "Cancelled",
                "cancellationPhase": format!("{:?}", cancellation_measurement.cancellation_phase),
                "cancelInitiatedNs": cancellation_measurement.cancel_initiated_ns,
                "snapshotReleasedNs": cancellation_measurement.snapshot_released_ns,
                "interruptRetiredNs": cancellation_measurement.interrupt_retired_ns,
                "operationTerminatedNs": cancellation_measurement.operation_terminated_ns,
                "terminalObservationNs": cancellation_terminal
                    .duration_since(cancellation_started)
                    .as_nanos(),
                "ordinaryExecutorReuse": true,
                "ordinaryReuseGameCount": reused_game_count,
                "ordinaryReuseDurationNs": reuse_finished
                    .duration_since(reuse_started)
                    .as_nanos(),
                "fixtureManifestVerifiedBeforeAndAfter": true,
            })
        );
    }

    #[test]
    fn game_scope_resource_limits_accept_the_boundary_and_reject_one_over() {
        let limits = ObserverV1ResourceLimits::candidate();

        macro_rules! assert_boundary {
            ($method:ident, $usage_field:ident, $limit_field:ident) => {{
                let limit = limits.$limit_field;
                assert!(limit > 0);
                for (value, expected) in [(limit - 1, true), (limit, true), (limit + 1, false)] {
                    let mut usage = GameScopeResourceUsage::default();
                    usage.$usage_field = value;
                    assert_eq!(
                        usage.$method(limits),
                        expected,
                        "{} at value {value}",
                        stringify!($usage_field)
                    );
                }
            }};
        }

        assert_boundary!(
            within_game_limits,
            content_per_game,
            max_content_rows_per_game
        );
        assert_boundary!(
            within_game_limits,
            identity_per_game,
            max_identities_per_game
        );
        assert_boundary!(
            within_game_limits,
            provenance_per_game,
            max_provenance_members_per_game
        );
        assert_boundary!(within_game_limits, source_per_game, max_sources_per_game);
        assert_boundary!(
            within_game_limits,
            developers_per_game,
            max_metadata_items_per_game
        );
        assert_boundary!(
            within_game_limits,
            publishers_per_game,
            max_metadata_items_per_game
        );
        assert_boundary!(
            within_game_limits,
            genres_per_game,
            max_metadata_items_per_game
        );
        assert_boundary!(
            within_game_limits,
            languages_per_game,
            max_metadata_items_per_game
        );
        assert_boundary!(within_game_limits, artwork_per_game, max_artwork_per_game);
        assert_boundary!(
            within_game_limits,
            metadata_container_per_game_bytes,
            max_metadata_container_per_game_bytes
        );
        assert_boundary!(
            within_game_limits,
            scalar_per_game_bytes,
            max_scalar_parent_bytes
        );
        assert_boundary!(
            within_game_limits,
            scalar_field_bytes,
            max_scalar_field_bytes
        );

        assert_boundary!(
            within_membership_limits,
            game_count,
            max_membership_game_count
        );
        assert_boundary!(
            within_membership_limits,
            content_total,
            max_content_rows_total
        );
        assert_boundary!(
            within_membership_limits,
            identity_total,
            max_identities_total
        );
        assert_boundary!(
            within_membership_limits,
            provenance_total,
            max_provenance_members_total
        );
        assert_boundary!(within_membership_limits, source_total, max_sources_total);
        assert_boundary!(
            within_membership_limits,
            developers_total,
            max_metadata_items_total
        );
        assert_boundary!(
            within_membership_limits,
            publishers_total,
            max_metadata_items_total
        );
        assert_boundary!(
            within_membership_limits,
            genres_total,
            max_metadata_items_total
        );
        assert_boundary!(
            within_membership_limits,
            languages_total,
            max_metadata_items_total
        );
        assert_boundary!(within_membership_limits, artwork_total, max_artwork_total);
        assert_boundary!(
            within_prior_detail_aggregate_limits,
            metadata_container_total_bytes,
            max_nested_total_bytes
        );
        assert_boundary!(
            within_prior_detail_aggregate_limits,
            scalar_total_bytes,
            max_scalar_total_bytes
        );
    }

    #[test]
    fn game_scope_usage_accumulates_metadata_dimensions_across_batches() {
        let first = GameScopeResourceUsage {
            developers_total: 1,
            developers_per_game: 4,
            publishers_total: 2,
            publishers_per_game: 5,
            genres_total: 3,
            genres_per_game: 6,
            languages_total: 4,
            languages_per_game: 7,
            artwork_total: 5,
            artwork_per_game: 8,
            metadata_container_total_bytes: 9,
            metadata_container_per_game_bytes: 10,
            ..GameScopeResourceUsage::default()
        };
        let second = GameScopeResourceUsage {
            developers_total: 11,
            developers_per_game: 3,
            publishers_total: 12,
            publishers_per_game: 4,
            genres_total: 13,
            genres_per_game: 5,
            languages_total: 14,
            languages_per_game: 6,
            artwork_total: 15,
            artwork_per_game: 7,
            metadata_container_total_bytes: 16,
            metadata_container_per_game_bytes: 8,
            ..GameScopeResourceUsage::default()
        };
        let mut total = GameScopeResourceUsage::default();

        add_game_scope_usage(&mut total, first).expect("first resource batch fits");
        add_game_scope_usage(&mut total, second).expect("second resource batch fits");

        assert_eq!(total.developers_total, 12);
        assert_eq!(total.developers_per_game, 4);
        assert_eq!(total.publishers_total, 14);
        assert_eq!(total.publishers_per_game, 5);
        assert_eq!(total.genres_total, 16);
        assert_eq!(total.genres_per_game, 6);
        assert_eq!(total.languages_total, 18);
        assert_eq!(total.languages_per_game, 7);
        assert_eq!(total.artwork_total, 20);
        assert_eq!(total.artwork_per_game, 8);
        assert_eq!(total.metadata_container_total_bytes, 25);
        assert_eq!(total.metadata_container_per_game_bytes, 10);

        total.developers_total = usize::MAX;
        assert!(matches!(
            add_game_scope_usage(
                &mut total,
                GameScopeResourceUsage {
                    developers_total: 1,
                    ..GameScopeResourceUsage::default()
                }
            ),
            Err(ObserverV1QueryError::ResourceLimitExceeded)
        ));
    }

    #[test]
    fn active_membership_enforces_cumulative_metadata_container_bytes() {
        let mut limits = ObserverV1ResourceLimits::candidate();
        limits.max_metadata_container_total_bytes = 64;

        let at_limit = GameScopeResourceUsage {
            game_count: 1,
            metadata_container_total_bytes: 64,
            ..GameScopeResourceUsage::default()
        };
        assert!(at_limit.within_membership_limits(limits));

        let above_limit = GameScopeResourceUsage {
            metadata_container_total_bytes: 65,
            ..at_limit
        };
        assert!(!above_limit.within_membership_limits(limits));
    }

    #[test]
    fn active_membership_uses_the_adopted_ninety_second_deadline() {
        assert_eq!(MEMBERSHIP_REQUEST_TIMEOUT, Duration::from_secs(90));
    }

    #[test]
    fn game_detail_allocation_estimate_covers_encoded_dto_and_budget_boundary() {
        let (_directory, executor, _) = fixture();
        let query = ListGamesQuery::builder()
            .page_size(1)
            .build()
            .expect("valid membership query");
        let game_result = executor
            .with_unit_of_work(context("load_detail_for_budget"), move |mut work| {
                let mut logical = work.logical_content();
                let page = logical.list_games_identity_revision_fenced(&query, None)?;
                let game_id = page.page().items()[0].game_id();
                logical.get_game_identity_revision_fenced(game_id, page.view_token())
            })
            .expect("same-token GameDetail lookup succeeds");
        let GetGameResult::Found(detail) = game_result else {
            panic!("the fixture membership returns a complete GameDetail");
        };

        let cancellation = ObserverCancellationHandle::new();
        let estimated_bytes = game_detail_dto_allocation_estimate(&detail, &cancellation)
            .expect("the estimate completes before cancellation");
        let dto = observer_game_detail_dto(&detail).expect("reviewed GameDetail DTO");
        let encoded = serde_json::to_vec(&dto).expect("DTO JSON");
        assert!(estimated_bytes >= encoded.len());

        let mut used_bytes = 0;
        reserve_prior_lookup_allocation(&mut used_bytes, estimated_bytes, estimated_bytes)
            .expect("the allocation limit is inclusive");
        assert_eq!(used_bytes, estimated_bytes);
        assert!(matches!(
            reserve_prior_lookup_allocation(&mut used_bytes, estimated_bytes, 1),
            Err(ObserverV1QueryError::ResourceLimitExceeded)
        ));
        assert_eq!(used_bytes, estimated_bytes);
    }

    #[test]
    fn observer_busy_is_preserved_as_a_typed_query_failure() {
        assert!(matches!(
            map_executor_error(SqliteExecutorError::ObserverBusy),
            ObserverV1QueryError::Busy
        ));
    }

    #[test]
    fn sqlite_database_lock_is_preserved_as_a_typed_busy_query_failure() {
        assert!(matches!(
            map_executor_error(SqliteExecutorError::DatabaseLocked),
            ObserverV1QueryError::Busy
        ));
    }

    #[test]
    fn fixture_preflight_rejects_reserved_absent_id_without_partial_seed() {
        let directory = tempdir().expect("temporary directory");
        let executor = SqliteDatabaseExecutor::open_with_capacity_and_view_key(
            directory.path().join("library.sqlite3"),
            16,
            [0x76; 32],
        )
        .expect("database opens");
        executor
            .with_connection(context("insert_reserved_absent_id"), |connection| {
                connection.execute_batch(&format!(
                    "INSERT INTO game (
                         game_id, platform_id, lifecycle_state, grouping_revision,
                         fallback_title, fallback_title_provenance, hydration_state,
                         created_at, updated_at
                     ) VALUES (
                         '{FIXTURE_ABSENT_GAME_ID}', 'nintendo.gb', 'active', 1,
                         'Reserved absent identity', 'local_fallback',
                         'partially_hydrated', '1', '1'
                     );"
                ))
            })
            .expect("reserved absent identity is inserted");

        let result = SqliteObserverV1Queries::new(
            executor.clone(),
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .prepare_deterministic_fixture(
            context("reject_reserved_absent_id"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );

        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureProfileConflict)
        ));
        let seeded_rows = executor
            .with_connection(context("check_no_partial_fixture_seed"), |connection| {
                Ok((
                    connection.scalar_i64(&format!(
                        "SELECT COUNT(*) FROM library_source
                         WHERE library_source_id = '{FIXTURE_SOURCE_ID}'"
                    ))?,
                    connection.scalar_i64(
                        "SELECT COUNT(*) FROM game WHERE substr(game_id, 1, 2) = '76'",
                    )?,
                    connection.scalar_i64(&format!(
                        "SELECT COUNT(*) FROM job_run
                         WHERE CAST(created_at AS INTEGER) BETWEEN {FIXTURE_JOB_BASE_TIME_MS}
                         AND {FIXTURE_JOB_BASE_TIME_MS} + {MAX_FIXTURE_ROWS}"
                    ))?,
                ))
            })
            .expect("fixture tables remain queryable");
        assert_eq!(seeded_rows, (0, 0, 0));
    }

    #[test]
    fn fixture_preflight_rejects_legacy_measurement_key_without_migration() {
        let directory = tempdir().expect("temporary directory");
        let database_path = directory.path().join("library.sqlite3");
        let bootstrap =
            SqliteDatabaseExecutor::open_with_capacity_and_view_key(&database_path, 16, [0x76; 32])
                .expect("database migrations complete");
        bootstrap
            .shutdown()
            .expect("bootstrap runtime shuts down before legacy fixture setup");
        rusqlite::Connection::open(&database_path)
            .expect("database file opens before runtime initialization")
            .execute_batch(
                "CREATE TABLE observer_measurement_fixture (
                     fixture_key TEXT PRIMARY KEY,
                     profile TEXT NOT NULL
                 );
                 INSERT INTO observer_measurement_fixture
                     (fixture_key, profile)
                 VALUES ('issue76-slice-a-v4', 'correctness-anchor');",
            )
            .expect("legacy marker is installed before runtime initialization");
        let executor =
            SqliteDatabaseExecutor::open_with_capacity_and_view_key(&database_path, 16, [0x76; 32])
                .expect("database opens");

        let result = SqliteObserverV1Queries::new(
            executor.clone(),
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .prepare_deterministic_fixture(
            context("reject_legacy_fixture_marker"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );

        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureProfileConflict)
        ));
        let marker_count = executor
            .with_connection(
                context("verify_legacy_fixture_marker_preserved"),
                |connection| {
                    connection.scalar_i64(
                        "SELECT COUNT(*) FROM observer_measurement_fixture
                     WHERE fixture_key = 'issue76-slice-a-v4'",
                    )
                },
            )
            .expect("legacy marker remains queryable");
        assert_eq!(marker_count, 1);
        executor
            .shutdown()
            .expect("runtime executor shuts down after preserving the legacy marker");
    }

    #[test]
    fn direct_lookup_rejects_a_stale_identity_view_token() {
        let (_directory, executor, fixture) = fixture();
        let query = ListGamesQuery::builder()
            .page_size(1)
            .build()
            .expect("valid membership query");
        let token = executor
            .with_unit_of_work(context("capture_lookup_token"), move |mut work| {
                let page = work
                    .logical_content()
                    .list_games_identity_revision_fenced(&query, None)?;
                Ok(page.view_token().clone())
            })
            .expect("membership token is captured");

        executor
            .with_connection(context("advance_membership_revision"), |connection| {
                connection.execute_batch(
                    "UPDATE library_view_state
                     SET identity_membership_revision = identity_membership_revision + 1",
                )
            })
            .expect("membership revision is advanced");

        let game_id = GameId::try_from(fixture.game_ids[0].as_str()).expect("fixture GameId");
        let result = executor
            .with_unit_of_work(context("reject_stale_lookup"), move |mut work| {
                let result = work
                    .logical_content()
                    .get_game_identity_revision_fenced_direct(game_id, &token);
                Ok(result.err())
            })
            .expect("lookup callback completes");
        assert!(matches!(
            result,
            Some(ApplicationPortError::LibraryViewStale)
        ));
    }

    #[test]
    fn fixture_validation_rejects_a_mismatched_unprobed_identity() {
        let (_directory, executor, _) = fixture();
        let non_probed_content_id = fixture_component_id(0x77, 3, 1);
        executor
            .with_connection(context("corrupt_unprobed_identity"), move |connection| {
                connection.execute_batch(&format!(
                    "UPDATE content_identity SET identity_value = '{}'
                     WHERE game_content_id = '{non_probed_content_id}'",
                    "f".repeat(64),
                ))
            })
            .expect("identity value is changed without changing fixture cardinality");

        let result = SqliteObserverV1Queries::new(
            executor,
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .validate_deterministic_fixture(
            context("reject_unprobed_identity_mismatch"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );

        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureManifestMismatch)
        ));
    }

    #[test]
    fn fixture_validation_rejects_a_target_display_name_mismatch() {
        let (_directory, executor, _) = fixture();
        executor
            .with_connection(context("corrupt_target_display_name"), |connection| {
                connection.execute_batch(
                    "UPDATE library_scan_target
                     SET display_name = 'Observer altered fixture target'
                     WHERE target_kind = 'admitted'",
                )
            })
            .expect("one target value changes without changing cardinality");

        let result = SqliteObserverV1Queries::new(
            executor,
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .validate_deterministic_fixture(
            context("reject_target_value_mismatch"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );

        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureManifestMismatch)
        ));
    }

    #[test]
    fn fixture_validation_rejects_a_refresh_root_value_mismatch() {
        let (_directory, executor, _) = fixture();
        let root_id = fixture_refresh_root_id(0, false);
        executor
            .with_connection(context("corrupt_refresh_root"), move |connection| {
                connection.execute_batch(&format!(
                    "UPDATE library_root SET root_locator = '/observer/changed'
                     WHERE library_root_id = '{root_id}'"
                ))
            })
            .expect("refresh root path changes without changing row count");

        let result = SqliteObserverV1Queries::new(
            executor,
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .validate_deterministic_fixture(
            context("reject_root_value_mismatch"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );

        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureManifestMismatch)
        ));
    }

    #[test]
    fn fixture_validation_rejects_a_scan_value_mismatch() {
        let (_directory, executor, _) = fixture();
        executor
            .with_connection(context("corrupt_scan_path"), |connection| {
                connection.execute_batch(&format!(
                    "UPDATE scan_run SET safe_location_display = '/observer/changed'
                     WHERE job_run_id IN (
                         SELECT job_run_id FROM job_run
                         WHERE CAST(created_at AS INTEGER) = {FIXTURE_JOB_BASE_TIME_MS}
                     )"
                ))
            })
            .expect("scan path changes without changing row count");

        let result = SqliteObserverV1Queries::new(
            executor,
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .validate_deterministic_fixture(
            context("reject_scan_value_mismatch"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );

        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureManifestMismatch)
        ));
    }

    #[test]
    fn fixture_validation_rejects_a_changed_exclusion() {
        let (_directory, executor, _) = fixture();
        executor
            .with_connection(context("corrupt_exclusion"), |connection| {
                connection.execute_batch(
                    "UPDATE library_scan_target SET exclusion_reason = NULL
                     WHERE target_kind = 'excluded'",
                )
            })
            .expect("exclusion changes without changing target count");

        let result = SqliteObserverV1Queries::new(
            executor,
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .validate_deterministic_fixture(
            context("reject_exclusion_mismatch"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );

        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureManifestMismatch)
        ));
    }

    #[test]
    fn fixture_validation_rejects_a_missing_retry_edge() {
        let directory = tempdir().expect("temporary directory");
        let executor = SqliteDatabaseExecutor::open_with_capacity_and_view_key(
            directory.path().join("library.sqlite3"),
            16,
            [0x76; 32],
        )
        .expect("database opens");
        SqliteObserverV1Queries::new(
            executor.clone(),
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .prepare_deterministic_fixture(
            context("prepare_retry_fixture"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        )
        .expect("fixture with a Retry edge is created");
        executor
            .with_connection(context("remove_retry_edge"), |connection| {
                connection.execute_batch("DELETE FROM job_retry_link")
            })
            .expect("Retry edge is removed");

        let result = SqliteObserverV1Queries::new(
            executor,
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .validate_deterministic_fixture(
            context("reject_missing_retry_edge"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );

        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureManifestMismatch)
        ));
    }

    #[test]
    fn fixture_validation_rejects_a_partial_reserved_game_row() {
        let (_directory, executor, _) = fixture();
        let extra_game_id = fixture_game_id(99);
        executor
            .with_connection(context("insert_partial_fixture_game"), move |connection| {
                connection.execute_batch(&format!(
                    "INSERT INTO game (
                         game_id, platform_id, lifecycle_state, grouping_revision,
                         fallback_title, fallback_title_provenance, hydration_state,
                         created_at, updated_at
                     ) VALUES (
                         '{extra_game_id}', 'nintendo.gb', 'active', 1,
                         'Partial fixture game', 'local_fallback',
                         'partially_hydrated', '1', '1'
                     )"
                ))
            })
            .expect("partial game row is inserted without membership data");

        let result = SqliteObserverV1Queries::new(
            executor,
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .validate_deterministic_fixture(
            context("reject_partial_fixture_game"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );

        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureManifestMismatch)
        ));
    }

    #[test]
    fn fixture_validation_rejects_a_consistently_linked_out_of_range_game_id() {
        let (_directory, executor, fixture) = fixture();
        let old_game_id = fixture.game_ids[2].clone();
        let old_membership_id = fixture_component_id(0x79, 3, 1);
        let new_membership_id = fixture_component_id(0x79, 99, 1);
        let old_content_id = fixture_component_id(0x77, 3, 1);
        let new_content_id = fixture_component_id(0x77, 99, 1);
        let old_source_entry_id = fixture_component_id(0x78, 3, 1);
        let new_source_entry_id = fixture_component_id(0x78, 99, 1);
        let old_content_source_id = fixture_component_id(0x7a, 3, 1);
        let new_content_source_id = fixture_component_id(0x7a, 99, 1);
        let old_identity_id = fixture_component_id(0x7b, 3, 1);
        let new_identity_id = fixture_component_id(0x7b, 99, 1);
        let new_game_id = fixture_game_id(99);
        let new_identity_value = format!("{}{:021}{:09}", "0".repeat(34), 99, 1);
        executor
            .with_connection(context("replace_fixture_game_id"), move |connection| {
                connection.execute_batch(&format!(
                    "PRAGMA defer_foreign_keys = ON;
                     BEGIN IMMEDIATE;
                     UPDATE game_library_row SET game_id = '{new_game_id}'
                       WHERE game_id = '{old_game_id}';
                     UPDATE game_membership
                       SET game_id = '{new_game_id}',
                           game_membership_id = '{new_membership_id}',
                           game_content_id = '{new_content_id}'
                   WHERE game_membership_id = '{old_membership_id}';
                     UPDATE game_content_source
                       SET game_content_source_id = '{new_content_source_id}',
                           game_content_id = '{new_content_id}',
                           source_entry_id = '{new_source_entry_id}'
                   WHERE game_content_source_id = '{old_content_source_id}';
                     UPDATE content_identity
                       SET content_identity_id = '{new_identity_id}',
                           game_content_id = '{new_content_id}',
                           identity_value = '{new_identity_value}'
                       WHERE content_identity_id = '{old_identity_id}';
                     UPDATE source_entry SET source_entry_id = '{new_source_entry_id}'
                       WHERE source_entry_id = '{old_source_entry_id}';
                     UPDATE game_content SET game_content_id = '{new_content_id}'
                       WHERE game_content_id = '{old_content_id}';
                     UPDATE game SET game_id = '{new_game_id}'
                       WHERE game_id = '{old_game_id}';
                     COMMIT;"
                ))
            })
            .expect("fixture rows retain their relationships after the ID change");

        let result = SqliteObserverV1Queries::new(
            executor,
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .validate_deterministic_fixture(
            context("reject_out_of_range_fixture_game_id"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );
        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureManifestMismatch)
        ));
    }

    #[test]
    fn failed_fixture_seed_rolls_back_and_allows_a_clean_retry() {
        let directory = tempdir().expect("temporary directory");
        let database_path = directory.path().join("library.sqlite3");
        let migrator =
            SqliteDatabaseExecutor::open_with_capacity_and_view_key(&database_path, 16, [0x76; 32])
                .expect("database migrations complete");
        migrator
            .shutdown()
            .expect("migration runtime stops before installing the test trigger");
        rusqlite::Connection::open(&database_path)
            .expect("database file opens for test setup")
            .execute_batch(
                "CREATE TABLE observer_fixture_seed_fault (enabled INTEGER NOT NULL);
                 INSERT INTO observer_fixture_seed_fault (enabled) VALUES (1);
                 CREATE TRIGGER reject_fixture_job_insert
                 BEFORE INSERT ON job_run
                 WHEN (SELECT enabled FROM observer_fixture_seed_fault) = 1
                 BEGIN SELECT RAISE(ABORT, 'fixture seed failure'); END;",
            )
            .expect("test trigger is installed before runtime initialization");
        let executor =
            SqliteDatabaseExecutor::open_with_capacity_and_view_key(&database_path, 16, [0x76; 32])
                .expect("database opens");
        let profile = ObserverMeasurementFixtureProfile::test_fixture();
        let fixture_queries = SqliteObserverV1Queries::new(
            executor.clone(),
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        );
        assert!(
            fixture_queries
                .prepare_deterministic_fixture(context("fail_fixture_seed"), profile)
                .is_err()
        );

        let remaining_rows = executor
            .with_connection(context("remove_fixture_seed_failure"), |connection| {
                connection.execute_batch("UPDATE observer_fixture_seed_fault SET enabled = 0")?;
                Ok((
                    connection.scalar_i64(
                        "SELECT COUNT(*) FROM game WHERE substr(game_id, 1, 2) = '76'",
                    )?,
                    connection.scalar_i64(
                        "SELECT COUNT(*) FROM library_source
                         WHERE library_source_id = '70000000000000000000000000000001'",
                    )?,
                    connection.scalar_i64(
                        "SELECT COUNT(*) FROM library_root
                         WHERE library_source_id = '70000000000000000000000000000001'",
                    )?,
                    connection.scalar_i64(
                        "SELECT COUNT(*) FROM job_run
                         WHERE CAST(created_at AS INTEGER) = 100000000000",
                    )?,
                ))
            })
            .expect("failure trigger is removed and fixture rows are counted");
        assert_eq!(remaining_rows, (0, 0, 0, 0));

        fixture_queries
            .prepare_deterministic_fixture(context("retry_fixture_seed"), profile)
            .expect("the fixture can be seeded after the failed attempt");
        executor
            .shutdown()
            .expect("runtime executor shuts down after the successful retry");
    }

    #[test]
    fn member_binding_preserves_game_not_found_as_typed_application_error() {
        let requested_game_id = fixture_game_id(1);
        let binding = member_identity_binding(
            requested_game_id.clone(),
            GetGameResult::NotFound,
            context("member_binding_game_not_found").trace_id(),
        )
        .expect("a missing listed Game remains a complete typed binding result");
        let encoded = serde_json::to_value(binding).expect("binding serializes");

        assert_eq!(encoded["requestedGameId"], requested_game_id);
        assert_eq!(encoded["result"]["kind"], "GameNotFound");
        assert_eq!(
            encoded["result"]["applicationError"],
            json!({
                "code": "ARGUS.V1.CONFIGURATION.GAME_NOT_FOUND",
                "category": "configuration",
                "severity": "Warning",
                "recoverability": "UserAction",
                "retryPolicy": "Never",
                "messageKey": "errors.library.game_not_found",
                "traceId": "0000000000000000000000000000004c",
                "safeContext": [],
            })
        );
    }

    #[test]
    fn member_binding_rejects_a_detail_for_another_game_id() {
        let requested = GameId::from_bytes([1; 16]).expect("requested GameId");
        let returned = GameId::from_bytes([2; 16]).expect("returned GameId");
        let id = content_id(3);
        let detail = synthetic_detail(
            returned,
            vec![membership(id)],
            vec![content(
                id,
                IdentificationState::Identified,
                Some(content_identity()),
            )],
        );

        assert!(matches!(
            bind(requested, detail),
            Err(ObserverV1QueryError::InvalidMembershipResult)
        ));
    }

    #[test]
    fn member_binding_requires_exact_membership_and_content_identity_sets() {
        let game_id = GameId::from_bytes([4; 16]).expect("GameId");
        let member_id = content_id(5);
        let content_id = content_id(6);
        let detail = synthetic_detail(
            game_id,
            vec![membership(member_id)],
            vec![content(
                content_id,
                IdentificationState::Identified,
                Some(content_identity()),
            )],
        );

        assert!(matches!(
            bind(game_id, detail),
            Err(ObserverV1QueryError::InvalidMembershipResult)
        ));
    }

    #[test]
    fn member_binding_rejects_duplicate_membership_identities() {
        let game_id = GameId::from_bytes([7; 16]).expect("GameId");
        let id = content_id(8);
        let detail = synthetic_detail(
            game_id,
            vec![membership(id), membership(id)],
            vec![content(
                id,
                IdentificationState::Identified,
                Some(content_identity()),
            )],
        );

        assert!(matches!(
            bind(game_id, detail),
            Err(ObserverV1QueryError::InvalidMembershipResult)
        ));
    }

    #[test]
    fn member_binding_requires_identified_content_with_a_current_identity() {
        let game_id = GameId::from_bytes([9; 16]).expect("GameId");
        let id = content_id(10);
        let unidentified = synthetic_detail(
            game_id,
            vec![membership(id)],
            vec![content(
                id,
                IdentificationState::Unidentified,
                Some(content_identity()),
            )],
        );
        assert!(matches!(
            bind(game_id, unidentified),
            Err(ObserverV1QueryError::InvalidMembershipResult)
        ));

        let missing_identity = synthetic_detail(
            game_id,
            vec![membership(id)],
            vec![content(id, IdentificationState::Identified, None)],
        );
        assert!(matches!(
            bind(game_id, missing_identity),
            Err(ObserverV1QueryError::InvalidMembershipResult)
        ));
    }

    #[test]
    fn member_binding_rejects_duplicate_identity_tuples() {
        let game_id = GameId::from_bytes([11; 16]).expect("GameId");
        let first = content_id(12);
        let second = content_id(13);
        let duplicate_identity = content_identity();
        let detail = synthetic_detail(
            game_id,
            vec![membership(first), membership(second)],
            vec![
                content(
                    first,
                    IdentificationState::Identified,
                    Some(duplicate_identity.clone()),
                ),
                content(
                    second,
                    IdentificationState::Identified,
                    Some(duplicate_identity),
                ),
            ],
        );

        assert!(matches!(
            bind(game_id, detail),
            Err(ObserverV1QueryError::InvalidMembershipResult)
        ));
    }

    #[test]
    fn member_bindings_reject_duplicate_identity_tuples_across_games() {
        let first_game = GameId::from_bytes([16; 16]).expect("first GameId");
        let second_game = GameId::from_bytes([17; 16]).expect("second GameId");
        let first_content = content_id(18);
        let second_content = content_id(19);
        let identity = content_identity();
        let first = bind(
            first_game,
            synthetic_detail(
                first_game,
                vec![membership(first_content)],
                vec![content(
                    first_content,
                    IdentificationState::Identified,
                    Some(identity.clone()),
                )],
            ),
        )
        .expect("first complete identity binding");
        let second = bind(
            second_game,
            synthetic_detail(
                second_game,
                vec![membership(second_content)],
                vec![content(
                    second_content,
                    IdentificationState::Identified,
                    Some(identity),
                )],
            ),
        )
        .expect("second complete identity binding");

        let MemberIdentityResultDto::Found {
            content_identities: first_identities,
            ..
        } = first.result
        else {
            panic!("active GameId returns an identity binding");
        };
        let MemberIdentityResultDto::Found {
            content_identities: second_identities,
            ..
        } = second.result
        else {
            panic!("active GameId returns an identity binding");
        };
        let mut seen = HashSet::new();
        append_unique_member_identity_tuples(&first_identities, &mut seen)
            .expect("first runtime group has a unique identity tuple");

        assert!(matches!(
            append_unique_member_identity_tuples(&second_identities, &mut seen),
            Err(ObserverV1QueryError::InvalidMembershipResult)
        ));
    }

    #[test]
    fn member_binding_uses_observer_wire_enum_names() {
        let game_id = GameId::from_bytes([14; 16]).expect("GameId");
        let id = content_id(15);
        let detail = synthetic_detail(
            game_id,
            vec![membership(id)],
            vec![content(
                id,
                IdentificationState::Identified,
                Some(content_identity()),
            )],
        );
        let binding = bind(game_id, detail).expect("complete identity binding");
        let encoded = serde_json::to_value(binding).expect("binding JSON");

        assert_eq!(
            encoded["result"]["contentIdentities"][0]["platformId"],
            "NintendoGb"
        );
        assert_eq!(
            encoded["result"]["contentIdentities"][0]["contentType"],
            "CartridgeImage"
        );
    }

    #[test]
    fn prior_lookup_rejects_a_redirect_chain_target_outside_membership() {
        let (_directory, executor, fixture) = fixture();
        const CHAIN_SOURCE_ID: &str = "75000000000000000000000000000001";
        executor
            .with_connection(context("insert_redirect_chain"), |connection| {
                connection.execute_batch(&format!(
                    "INSERT INTO game (
                         game_id, platform_id, lifecycle_state, grouping_revision,
                         fallback_title, fallback_title_provenance, hydration_state,
                         created_at, updated_at
                     ) VALUES (
                         '{CHAIN_SOURCE_ID}', 'nintendo.gb', 'redirected', 1,
                         'Observer redirect chain source', 'local_fallback',
                         'partially_hydrated', '1', '1'
                     );
                     INSERT INTO game_redirect (game_id, canonical_game_id, created_at)
                     VALUES ('{CHAIN_SOURCE_ID}', '{FIXTURE_REDIRECT_SOURCE_ID}', '1');"
                ))
            })
            .expect("second redirect edge is inserted");

        let mut prior_ids = fixture
            .prior_game_ids
            .iter()
            .map(|id| GameId::try_from(id.as_str()).expect("fixture GameId"))
            .collect::<Vec<_>>();
        prior_ids.push(GameId::try_from(CHAIN_SOURCE_ID).expect("chain GameId"));
        let result = SqliteObserverV1Queries::new(
            executor,
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .all_active_library_membership(
            context("report_direct_redirect_target"),
            &prior_ids,
            ObserverCancellationHandle::new(),
        );
        assert!(matches!(
            result,
            Err(ObserverV1QueryError::InvalidMembershipResult)
        ));
    }

    #[test]
    fn active_membership_does_not_accumulate_transient_full_detail_bytes() {
        let limits = ObserverV1ResourceLimits::candidate();
        let usage = GameScopeResourceUsage {
            game_count: 25_000,
            content_total: 50_000,
            identity_total: 75_000,
            provenance_total: 75_000,
            source_total: 50_000,
            metadata_container_total_bytes: 16_000_000,
            metadata_container_per_game_bytes: 640,
            scalar_total_bytes: 20_000_000,
            scalar_per_game_bytes: 800,
            scalar_field_bytes: 4_096,
            nested_total_bytes: 70_400_000,
            nested_per_game_bytes: 2_816,
            allocation_bytes: limits.max_accounted_allocation_bytes + 1,
            projection_peak_bytes: 2_816,
            response_bytes: 18_000_000,
            ..GameScopeResourceUsage::default()
        };

        assert!(
            membership_payload_within_limits(
                usage,
                GameScopeResourceUsage::default(),
                limits,
                0,
                0,
            )
            .expect("the checked byte totals remain representable"),
            "active identity output fits even when full Game projections are transient"
        );
    }

    #[test]
    fn active_membership_estimate_charges_scheme_dto_and_uniqueness_strings() {
        let active = GameScopeResourceUsage {
            game_count: 1,
            identity_total: 1,
            identity_scheme_bytes_total: 1,
            identity_scheme_json_bytes_total: 6,
            identity_scheme_bytes_per_game: 1,
            ..GameScopeResourceUsage::default()
        };
        let estimate = membership_payload_estimate(
            active,
            GameScopeResourceUsage::default(),
            ObserverV1ResourceLimits::candidate(),
            0,
            0,
        )
        .expect("encoded-size estimate arithmetic is representable")
        .expect("one bounded identity is admitted");

        assert_eq!(estimate.active_identity_response_bytes, 1_427);
        assert_eq!(estimate.active_identity_scheme_storage_bytes, 2);
    }

    #[test]
    fn membership_allocation_model_covers_stress_vectors_and_identity_indexes() {
        let active = GameScopeResourceUsage {
            game_count: 25_000,
            content_total: 75_000,
            content_per_game: 3,
            identity_total: 75_000,
            identity_per_game: 3,
            identity_scheme_bytes_total: 3_525_000,
            identity_scheme_json_bytes_total: 3_675_000,
            identity_scheme_bytes_per_game: 141,
            projection_peak_bytes: 13_724,
            ..GameScopeResourceUsage::default()
        };
        let estimate = membership_payload_estimate(
            active,
            GameScopeResourceUsage::default(),
            ObserverV1ResourceLimits::candidate(),
            256,
            1_042_432,
        )
        .expect("stress allocation arithmetic remains checked")
        .expect("the approved stress response remains within candidate limits");
        let active_vector_bytes = active.game_count
            * (std::mem::size_of::<String>() + std::mem::size_of::<MemberIdentityBindingDto>())
            + active.content_total * std::mem::size_of::<ObserverContentIdentityDto>();
        let expected_identity_payload = active_identity_string_payload_bytes(active)
            .expect("identity string storage is representable");
        let minimum_index_bytes =
            hash_set_storage_bytes::<ObserverIdentityTuple>(active.identity_total)
                .expect("identity set capacity is representable")
                + expected_identity_payload;

        assert!(estimate.active_identity_dto_allocation_bytes >= active_vector_bytes);
        assert!(estimate.active_identity_dto_allocation_bytes >= expected_identity_payload);
        assert!(estimate.active_identity_index_allocation_bytes >= minimum_index_bytes);
        assert!(estimate.active_membership_assembly_peak_bytes > 0);
        assert!(estimate.prior_lookup_assembly_peak_bytes > 0);
        assert!(
            estimate.result_serialization_peak_bytes > estimate.response_serialization_peak_bytes
        );
        assert_eq!(estimate.jni_delivery_peak_bytes, 132_032_185);
        assert_eq!(
            estimate.accounted_allocation_bytes,
            estimate.jni_delivery_peak_bytes
        );
        assert!(estimate.accounted_allocation_bytes <= 134_217_728);
    }

    #[test]
    fn hash_set_storage_bound_covers_supported_reserve_capacities() {
        for item_count in [1, 3, 16, 128, 10_000, MAX_OBSERVER_V1_IDENTITIES_TOTAL] {
            let mut index = HashSet::<ObserverIdentityTuple>::new();
            index
                .try_reserve(item_count)
                .expect("the bounded identity index fits host memory");
            let estimated_bytes = hash_set_storage_bytes::<ObserverIdentityTuple>(item_count)
                .expect("hash table estimate arithmetic is representable");
            let observed_payload_bytes = index
                .capacity()
                .checked_mul(std::mem::size_of::<ObserverIdentityTuple>() + 1)
                .and_then(|value| value.checked_add(HASH_SET_CONTROL_GROUP_BYTES))
                .expect("observed hash table size is representable");

            assert!(
                estimated_bytes >= observed_payload_bytes,
                "reserve for {item_count} items needs at least {observed_payload_bytes} bytes, estimated {estimated_bytes}"
            );
        }
    }

    #[test]
    fn hash_set_storage_bound_rejects_capacity_overflow() {
        assert_eq!(
            hash_set_storage_bytes::<ObserverIdentityTuple>(usize::MAX),
            None
        );
    }

    #[test]
    fn identity_label_limits_cover_the_closed_wire_names() {
        for platform in [
            argus_domain::PlatformId::NintendoNes,
            argus_domain::PlatformId::NintendoFds,
            argus_domain::PlatformId::NintendoSnes,
            argus_domain::PlatformId::NintendoGb,
            argus_domain::PlatformId::NintendoGbc,
            argus_domain::PlatformId::NintendoGba,
            argus_domain::PlatformId::NintendoN64,
            argus_domain::PlatformId::NintendoNds,
            argus_domain::PlatformId::Nintendo3ds,
            argus_domain::PlatformId::SegaSms,
            argus_domain::PlatformId::SegaGameGear,
            argus_domain::PlatformId::SegaGenesis,
            argus_domain::PlatformId::Sega32x,
            argus_domain::PlatformId::NintendoGameCube,
            argus_domain::PlatformId::NintendoWii,
            argus_domain::PlatformId::SegaCd,
            argus_domain::PlatformId::SegaSaturn,
            argus_domain::PlatformId::SegaDreamcast,
            argus_domain::PlatformId::SonyPlaystation,
            argus_domain::PlatformId::SonyPlaystation2,
            argus_domain::PlatformId::SonyPsp,
        ] {
            assert!(observer_platform_id_name(platform).len() <= MAX_IDENTITY_LABEL_BYTES);
        }
        for content_type in [
            argus_domain::ContentType::CartridgeImage,
            argus_domain::ContentType::MagneticDiskImage,
            argus_domain::ContentType::OpticalDiscCd,
            argus_domain::ContentType::OpticalDiscGd,
            argus_domain::ContentType::OpticalDiscDvd,
            argus_domain::ContentType::OpticalDiscGameCube,
            argus_domain::ContentType::OpticalDiscWii,
            argus_domain::ContentType::OpticalDiscUmd,
        ] {
            assert!(content_type.as_str().len() <= MAX_IDENTITY_LABEL_BYTES);
        }
        assert_eq!(GAME_ID_CANONICAL_TEXT_BYTES, 36);
        assert_eq!(IDENTITY_DIGEST_HEX_BYTES, 64);
    }

    #[test]
    fn membership_fixed_dto_allowances_cover_the_authoritative_serializer() {
        let game_id = "00000000-0000-0000-0000-000000000000".to_owned();
        let scheme_id = "quoted\"\\scheme\n".to_owned();
        let dto = ObserverMembershipResultDto {
            query: "allActiveLibraryMembership",
            page_size: 256,
            page_count: 1,
            identity_membership_revision: i64::MAX,
            identity_view_contract_version: u32::MAX,
            query_contract_version: i64::MAX,
            game_ids: vec![game_id.clone()],
            member_identity_bindings: vec![MemberIdentityBindingDto {
                requested_game_id: game_id.clone(),
                result: MemberIdentityResultDto::Found {
                    game_id,
                    lifecycle: "Active",
                    content_identities: vec![ObserverContentIdentityDto {
                        platform_id: "NintendoGameCube".to_owned(),
                        content_type: "OpticalDiscGameCube".to_owned(),
                        scheme_id: scheme_id.clone(),
                        revision: u32::MAX,
                        digest: "00".repeat(32),
                    }],
                },
            }],
            prior_lookups: Vec::new(),
        };
        let actual_bytes = serde_json::to_vec(&dto)
            .expect("the authoritative membership DTO serializes")
            .len();
        let scheme_json_bytes = serde_json::to_vec(&scheme_id)
            .expect("the scheme string serializes")
            .len();
        let fixed_allowance = MEMBERSHIP_FIXED_RESPONSE_BYTES
            + MEMBERSHIP_GAME_FIXED_RESPONSE_BYTES
            + MEMBERSHIP_IDENTITY_FIXED_RESPONSE_BYTES
            + scheme_json_bytes;

        let empty_dto = ObserverMembershipResultDto {
            query: "allActiveLibraryMembership",
            page_size: 256,
            page_count: 1,
            identity_membership_revision: i64::MAX,
            identity_view_contract_version: u32::MAX,
            query_contract_version: i64::MAX,
            game_ids: Vec::new(),
            member_identity_bindings: Vec::new(),
            prior_lookups: Vec::new(),
        };
        let empty_bytes = serde_json::to_vec(&empty_dto).unwrap().len();
        let game_only_dto = ObserverMembershipResultDto {
            query: "allActiveLibraryMembership",
            page_size: 256,
            page_count: 1,
            identity_membership_revision: i64::MAX,
            identity_view_contract_version: u32::MAX,
            query_contract_version: i64::MAX,
            game_ids: vec!["00000000-0000-0000-0000-000000000000".to_owned()],
            member_identity_bindings: vec![MemberIdentityBindingDto {
                requested_game_id: "00000000-0000-0000-0000-000000000000".to_owned(),
                result: MemberIdentityResultDto::Found {
                    game_id: "00000000-0000-0000-0000-000000000000".to_owned(),
                    lifecycle: "Active",
                    content_identities: Vec::new(),
                },
            }],
            prior_lookups: Vec::new(),
        };
        let game_only_bytes = serde_json::to_vec(&game_only_dto).unwrap().len();
        let game_fixed_bytes = game_only_bytes - empty_bytes;
        let identity_fixed_bytes = actual_bytes - game_only_bytes - scheme_json_bytes;

        assert!(empty_bytes <= MEMBERSHIP_FIXED_RESPONSE_BYTES);
        assert!(game_fixed_bytes + 2 <= MEMBERSHIP_GAME_FIXED_RESPONSE_BYTES);
        assert!(identity_fixed_bytes < MEMBERSHIP_IDENTITY_FIXED_RESPONSE_BYTES);

        assert!(
            actual_bytes <= fixed_allowance,
            "serialized DTO size {actual_bytes} exceeds fixed allowance {fixed_allowance}"
        );
    }

    #[test]
    fn membership_scheme_json_byte_count_matches_sqlite_and_serde_for_unicode() {
        let connection = rusqlite::Connection::open_in_memory()
            .expect("an in-memory connection is available for JSON length checks");
        for scheme_id in [
            "plain/identifier",
            "quoted\"\\scheme\nwith\tcontrols",
            "BMP-é-界",
            "supplementary-🧭",
            "embedded-\0-nul",
        ] {
            let sqlite_bytes = connection
                .query_row(
                    "SELECT length(CAST(json_quote(?1) AS BLOB))",
                    [scheme_id],
                    |row| row.get::<_, i64>(0),
                )
                .expect("SQLite can report the quoted JSON byte length");
            let serde_bytes = serde_json::to_vec(scheme_id)
                .expect("the authoritative serializer accepts the valid UTF-8 string")
                .len();

            assert_eq!(usize::try_from(sqlite_bytes).unwrap(), serde_bytes);
        }
    }

    #[test]
    fn membership_estimate_includes_nested_prior_id_results() {
        let prior = GameScopeResourceUsage {
            game_count: 1,
            nested_total_bytes: 500,
            response_bytes: 700,
            projection_peak_bytes: 300,
            ..GameScopeResourceUsage::default()
        };
        let estimate = membership_payload_estimate(
            GameScopeResourceUsage::default(),
            prior,
            ObserverV1ResourceLimits::candidate(),
            1,
            900,
        )
        .expect("nested prior-result arithmetic is representable")
        .expect("the bounded prior result is admitted");

        assert_eq!(estimate.prior_detail_response_bytes, 1_200);
        assert_eq!(estimate.response_bytes, 7_344);
        assert_eq!(estimate.prior_projection_peak_bytes, 300);
        assert_eq!(estimate.prior_lookup_allocation_bytes, 900);
    }

    #[test]
    fn membership_estimate_admits_256_found_prior_details_and_rejects_257_inputs() {
        let limits = ObserverV1ResourceLimits::candidate();
        let prior = GameScopeResourceUsage {
            game_count: 256,
            content_total: 256,
            content_per_game: 1,
            identity_total: 256,
            identity_per_game: 1,
            identity_scheme_bytes_total: 16_384,
            identity_scheme_bytes_per_game: 64,
            identity_scheme_json_bytes_total: 17_920,
            provenance_total: 256,
            provenance_per_game: 1,
            source_total: 256,
            source_per_game: 1,
            metadata_container_total_bytes: 32_768,
            metadata_container_per_game_bytes: 128,
            scalar_total_bytes: 131_072,
            scalar_per_game_bytes: 512,
            scalar_field_bytes: 128,
            nested_total_bytes: 1_048_576,
            nested_per_game_bytes: 4_096,
            allocation_bytes: 2_097_152,
            projection_peak_bytes: 8_192,
            response_bytes: 524_288,
            ..GameScopeResourceUsage::default()
        };
        let estimate = membership_payload_estimate(
            GameScopeResourceUsage::default(),
            prior,
            limits,
            256,
            2_097_152,
        )
        .expect("all-found fan-out arithmetic is representable")
        .expect("256 bounded prior details fit the approved envelope");

        assert_eq!(estimate.prior_detail_response_bytes, 1_572_864);
        assert!(estimate.response_bytes <= limits.max_response_bytes);
        assert!(estimate.accounted_allocation_bytes <= limits.max_accounted_allocation_bytes);
        assert!(
            membership_payload_estimate(
                GameScopeResourceUsage::default(),
                prior,
                limits,
                257,
                2_097_152,
            )
            .expect("over-limit fan-out is representable")
            .is_none()
        );
    }

    #[test]
    fn encoded_response_limit_rejects_large_scheme_payloads() {
        let limits = ObserverV1ResourceLimits::candidate();
        let active = GameScopeResourceUsage {
            game_count: 1,
            identity_total: 1,
            identity_scheme_json_bytes_total: limits.max_response_bytes,
            ..GameScopeResourceUsage::default()
        };

        let result = membership_payload_within_limits(
            active,
            GameScopeResourceUsage::default(),
            limits,
            0,
            0,
        );
        assert!(
            matches!(result, Ok(false)),
            "unexpected admission result: {result:?}"
        );
    }

    #[test]
    fn sqlite_json_quoted_lengths_match_the_response_serializer() {
        let connection = rusqlite::Connection::open_in_memory().expect("in-memory SQLite");
        let mut cases = vec![
            "plain scheme".to_owned(),
            "quoted\"scheme".to_owned(),
            "backslash\\scheme".to_owned(),
            "line\nfeed\tand\u{0001}".to_owned(),
            "caf\u{00e9}-\u{1f3ae}".to_owned(),
        ];
        let maximum_field_bytes = ObserverV1ResourceLimits::candidate().max_scalar_field_bytes;
        cases.push("\u{0001}".repeat(maximum_field_bytes));

        for value in cases {
            let sqlite_length: i64 = connection
                .query_row(
                    "SELECT length(CAST(json_quote(?1) AS BLOB))",
                    [&value],
                    |row| row.get(0),
                )
                .expect("SQLite JSON quoting succeeds");
            let serializer_length = serde_json::to_vec(&value)
                .expect("the DTO serializer accepts a Rust string")
                .len();

            assert_eq!(
                usize::try_from(sqlite_length).expect("encoded size is nonnegative"),
                serializer_length,
                "JSON length differs for {value:?}"
            );
        }
    }

    #[test]
    fn malformed_persisted_scheme_text_stays_fail_closed() {
        let connection = rusqlite::Connection::open_in_memory().expect("in-memory SQLite");
        connection
            .execute_batch("CREATE TABLE identity_fixture (scheme_id TEXT);")
            .expect("fixture table is created");
        connection
            .execute(
                "INSERT INTO identity_fixture (scheme_id) VALUES (CAST(X'80' AS TEXT))",
                [],
            )
            .expect("malformed persisted text is inserted for the regression");

        let encoded_length = connection.query_row(
            "SELECT length(CAST(json_quote(scheme_id) AS BLOB)) FROM identity_fixture",
            [],
            |row| row.get::<_, i64>(0),
        );
        let decoded_text =
            connection.query_row("SELECT scheme_id FROM identity_fixture", [], |row| {
                row.get::<_, String>(0)
            });

        assert!(
            encoded_length.is_err() || decoded_text.is_err(),
            "malformed persisted UTF-8 must fail in preflight or DTO loading"
        );
    }

    #[test]
    fn active_membership_accounts_all_live_response_copies_and_frame_prefix() {
        let mut limits = ObserverV1ResourceLimits::candidate();
        limits.max_response_bytes = 2_048;
        limits.max_response_frame_bytes = 2_052;
        limits.max_accounted_allocation_bytes = 5_000;

        assert!(
            !membership_payload_within_limits(
                GameScopeResourceUsage::default(),
                GameScopeResourceUsage::default(),
                limits,
                0,
                0,
            )
            .expect("small response-copy accounting is representable"),
            "three live response-sized buffers and the frame prefix exceed this cap"
        );
    }

    #[test]
    fn vector_reservation_capacity_failure_is_a_typed_resource_limit() {
        let mut values = Vec::<u8>::new();
        assert!(matches!(
            try_reserve_vec(&mut values, usize::MAX),
            Err(ObserverV1QueryError::ResourceLimitExceeded)
        ));
    }

    #[test]
    fn game_scope_usage_rejects_integer_overflow() {
        let mut total = GameScopeResourceUsage {
            content_total: usize::MAX,
            ..GameScopeResourceUsage::default()
        };
        let additional = GameScopeResourceUsage {
            content_total: 1,
            ..GameScopeResourceUsage::default()
        };

        assert!(add_game_scope_usage(&mut total, additional).is_err());

        let mut scheme_total = GameScopeResourceUsage {
            identity_scheme_json_bytes_total: usize::MAX,
            ..GameScopeResourceUsage::default()
        };
        let additional_scheme = GameScopeResourceUsage {
            identity_scheme_json_bytes_total: 1,
            ..GameScopeResourceUsage::default()
        };
        assert!(add_game_scope_usage(&mut scheme_total, additional_scheme).is_err());
    }

    #[test]
    fn combined_membership_limits_cover_all_active_and_prior_totals() {
        macro_rules! rejects_combined_overflow {
            ($resource:ident, $maximum:ident) => {{
                let mut active = GameScopeResourceUsage::default();
                let mut prior = GameScopeResourceUsage::default();
                active.$resource = 1;
                prior.$resource = 1;
                add_game_scope_usage(&mut active, prior)
                    .expect("combined resource counters stay representable");

                let mut limits = ObserverV1ResourceLimits::candidate();
                limits.$maximum = 1;
                assert!(
                    !active.within_prior_detail_aggregate_limits(limits),
                    "combined {} exceeds its aggregate limit",
                    stringify!($resource)
                );
            }};
        }

        rejects_combined_overflow!(content_total, max_content_rows_total);
        rejects_combined_overflow!(identity_total, max_identities_total);
        rejects_combined_overflow!(provenance_total, max_provenance_members_total);
        rejects_combined_overflow!(source_total, max_sources_total);
        rejects_combined_overflow!(developers_total, max_metadata_items_total);
        rejects_combined_overflow!(publishers_total, max_metadata_items_total);
        rejects_combined_overflow!(genres_total, max_metadata_items_total);
        rejects_combined_overflow!(languages_total, max_metadata_items_total);
        rejects_combined_overflow!(artwork_total, max_artwork_total);
        rejects_combined_overflow!(
            metadata_container_total_bytes,
            max_metadata_container_total_bytes
        );
        rejects_combined_overflow!(scalar_total_bytes, max_scalar_total_bytes);
        rejects_combined_overflow!(nested_total_bytes, max_nested_total_bytes);

        let mut limits = ObserverV1ResourceLimits::candidate();
        limits.max_nested_parent_bytes = 1;
        let usage = GameScopeResourceUsage {
            nested_per_game_bytes: 2,
            ..GameScopeResourceUsage::default()
        };
        assert!(!usage.within_membership_aggregate_limits(limits));

        let mut measuring_limits = ObserverV1ResourceLimits::candidate();
        measuring_limits.max_accounted_allocation_bytes = usize::MAX;
        let allocation_usage = GameScopeResourceUsage {
            game_count: 16,
            content_total: 48,
            content_per_game: 3,
            identity_total: 48,
            identity_per_game: 3,
            identity_scheme_bytes_total: 2_256,
            identity_scheme_json_bytes_total: 2_352,
            identity_scheme_bytes_per_game: 141,
            ..GameScopeResourceUsage::default()
        };
        let prior_usage = GameScopeResourceUsage {
            game_count: 1,
            nested_total_bytes: 500,
            response_bytes: 700,
            projection_peak_bytes: 300,
            ..GameScopeResourceUsage::default()
        };
        let active_peak = membership_payload_estimate(
            allocation_usage,
            GameScopeResourceUsage::default(),
            measuring_limits,
            0,
            0,
        )
        .expect("active allocation arithmetic is representable")
        .expect("active allocation is under the generous limit")
        .accounted_allocation_bytes;
        let combined_estimate =
            membership_payload_estimate(allocation_usage, prior_usage, measuring_limits, 1, 7_000)
                .expect("combined allocation arithmetic is representable")
                .expect("combined allocation is under the generous limit");
        let combined_peak = combined_estimate.accounted_allocation_bytes;
        assert!(combined_peak > active_peak);
        assert!(combined_estimate.response_bytes > 0);
        assert!(combined_estimate.prior_detail_response_bytes > 0);
        assert!(combined_estimate.active_identity_index_allocation_bytes > 0);
        assert!(combined_estimate.active_membership_assembly_peak_bytes > 0);
        assert!(combined_estimate.prior_lookup_assembly_peak_bytes > 0);
        assert!(combined_estimate.result_serialization_peak_bytes > 0);
        assert!(combined_estimate.jni_delivery_peak_bytes > 0);

        for (allocation_limit, expected) in [
            (combined_peak - 1, false),
            (combined_peak, true),
            (combined_peak + 1, true),
        ] {
            let mut boundary_limits = ObserverV1ResourceLimits::candidate();
            boundary_limits.max_accounted_allocation_bytes = allocation_limit;
            assert_eq!(
                membership_payload_within_limits(
                    allocation_usage,
                    prior_usage,
                    boundary_limits,
                    1,
                    7_000,
                )
                .expect("overlapping membership and prior-result model is representable"),
                expected,
                "membership retained allocations plus populated response at limit {allocation_limit}"
            );
        }
    }

    #[test]
    fn fixture_validation_rejects_missing_membership_rows() {
        let (_directory, executor, fixture) = fixture();
        let game_id = fixture.game_ids[0].clone();
        executor
            .with_connection(context("remove_fixture_membership"), move |connection| {
                connection.execute_batch(&format!(
                    "DELETE FROM game_membership WHERE game_id = '{game_id}'"
                ))
            })
            .expect("one fixture membership is removed");

        let result = SqliteObserverV1Queries::new(
            executor,
            ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1),
        )
        .validate_deterministic_fixture(
            context("reject_incomplete_fixture"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        );
        assert!(matches!(
            result,
            Err(ObserverV1QueryError::FixtureManifestMismatch)
        ));
    }
}
