#![cfg(feature = "observer-measurement")]

use argus_application::{
    AppearanceSettings, AppearanceSettingsQueries, AppearanceSettingsRepository, ListGamesQuery,
    LogicalContentUnitOfWork, LogicalLibraryQueries, OperationContext, OperationName,
    StaleOperationRecoveryHandler, SubsystemName, ThemeMode, TraceId, UnitOfWork,
};
use argus_infrastructure::sqlite::observer_v1::{
    ObserverV1FailureCode, ObserverV1FailureResponseMetadata, ObserverV1FailureStage,
    ObserverV1RequestMetadata, ObserverV1RequestOperation, ObserverV1SuccessResponseMetadata,
    frame_observer_message_v1_bounded, serialize_observer_cancel_v1_bounded,
    serialize_observer_failure_response_v1_bounded, serialize_observer_request_v1_bounded,
    serialize_observer_success_response_v1_from_json_bounded,
};
use argus_infrastructure::sqlite::{
    ObserverCancellationHandle, ObserverCancellationMeasurement, ObserverMeasurementFixtureIds,
    ObserverMeasurementFixtureProfile, ObserverMeasurementFixtureProgressEvent,
    ObserverMeasurementPhase, ObserverMeasurementWalCheckpoint, ObserverV1QueryError,
    ObserverV1ResourceLimits, SqliteAppearanceSettingsQueries, SqliteDatabaseExecutor,
    SqliteJobsQueries, SqliteObserverV1Queries, take_observer_measurement_resource_estimate,
};
use serde_json::Value;
use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, Ordering},
};
use std::time::{Duration, Instant};
use tempfile::tempdir;

fn context(operation: &str) -> OperationContext {
    OperationContext::new(
        TraceId::try_from(76_u128).expect("trace"),
        SubsystemName::try_from("observer_measurement").expect("subsystem"),
        OperationName::try_from(operation).expect("operation"),
    )
}

fn queries(
    executor: SqliteDatabaseExecutor,
    max_retained_job_count: usize,
    max_membership_game_count: usize,
) -> SqliteObserverV1Queries {
    SqliteObserverV1Queries::new(
        executor,
        ObserverV1ResourceLimits::new(
            2 * 1024 * 1024,
            max_retained_job_count,
            max_membership_game_count,
            64,
            1,
        ),
    )
}

fn membership_query_result_summary(result: &Result<Vec<u8>, ObserverV1QueryError>) -> String {
    match result {
        Ok(response) => format!("Ok(response_bytes={})", response.len()),
        Err(error) => format!("Err({error:?})"),
    }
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
    let fixture = queries(executor.clone(), 4, 4)
        .prepare_deterministic_fixture(
            context("prepare_fixture"),
            ObserverMeasurementFixtureProfile::test_fixture(),
        )
        .expect("fixture is created");
    (directory, executor, fixture)
}

#[test]
#[cfg(not(windows))]
fn scoped_wal_reader_rejects_a_replaced_runtime_database_file() {
    let (directory, executor, _) = fixture();
    let (replacement_directory, replacement_executor, _) = fixture();
    replacement_executor
        .shutdown()
        .expect("replacement database closes after seeding");

    let runtime_path = directory.path().join("library.sqlite3");
    let replacement_path = replacement_directory.path().join("library.sqlite3");
    let displaced_path = directory.path().join("library.displaced.sqlite3");
    std::fs::rename(&runtime_path, &displaced_path).expect("runtime database is displaced");
    for suffix in ["-wal", "-shm"] {
        let sidecar = format!("{}{}", runtime_path.display(), suffix);
        let displaced_sidecar = format!("{}{}", displaced_path.display(), suffix);
        if std::path::Path::new(&sidecar).exists() {
            std::fs::rename(&sidecar, displaced_sidecar)
                .expect("runtime database sidecar is displaced");
        }
        let replacement_sidecar = format!("{}{}", replacement_path.display(), suffix);
        if std::path::Path::new(&replacement_sidecar).exists() {
            std::fs::copy(&replacement_sidecar, &sidecar)
                .expect("replacement database sidecar is installed");
        }
    }
    std::fs::copy(&replacement_path, &runtime_path)
        .expect("a distinct database file replaces the runtime path");

    let result = queries(executor.clone(), 512, 4).retained_library_refresh_history(
        context("history_rejects_replaced_database"),
        100,
        110,
        ObserverCancellationHandle::new(),
    );

    assert!(
        result.is_err(),
        "a reader bound to another file must not publish retained-history facts"
    );
    executor
        .shutdown()
        .expect("runtime executor shuts down after identity rejection");
}

#[test]
fn scoped_wal_reader_accepts_fixture_marker_schema_and_rejects_unregistered_ddl() {
    let (_directory, executor, _) = fixture();
    let history_queries = queries(executor.clone(), 512, 4);
    let accepted = history_queries.retained_library_refresh_history(
        context("history_accepts_fixture_marker_schema"),
        100,
        110,
        ObserverCancellationHandle::new(),
    );
    assert!(
        accepted.is_ok(),
        "the known measurement fixture marker schema change is part of this runtime: {accepted:?}"
    );

    executor
        .with_connection_for_tests(context("unregistered_schema_change"), |connection| {
            connection.execute_batch(
                "CREATE TABLE unregistered_observer_schema_change (value INTEGER)",
            )?;
            Ok(())
        })
        .expect("the test adds an unrelated schema change");
    let rejected = history_queries.retained_library_refresh_history(
        context("history_rejects_unregistered_schema_change"),
        100,
        110,
        ObserverCancellationHandle::new(),
    );
    assert!(
        rejected.is_err(),
        "an unrelated schema change must remain outside the registered runtime identity"
    );
    executor
        .shutdown()
        .expect("runtime executor shuts down after schema validation");
}

fn seed_unrelated_job_runs_for_wal_probe(executor: &SqliteDatabaseExecutor, count: usize) {
    let sql = format!(
        "WITH RECURSIVE sequence(value) AS (
             SELECT 1
             UNION ALL
             SELECT value + 1 FROM sequence WHERE value < {count}
         )
         INSERT INTO job_run(job_run_id, operation_type, state, created_at)
         SELECT printf('aaaaaaaa-aaaa-4aaa-8aaa-%012x', value),
                'wal_probe', 'completed', value
         FROM sequence;"
    );
    executor
        .with_connection_for_tests(context("seed_wal_probe_rows"), move |connection| {
            connection.execute_batch(&sql)
        })
        .expect("unrelated WAL probe rows are committed");
}

fn wait_for_measurement_phase_gate(cancellation: &ObserverCancellationHandle) -> bool {
    let deadline = Instant::now() + Duration::from_secs(5);
    while Instant::now() < deadline {
        if cancellation.measurement_phase_gate_waiting() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(1));
    }
    cancellation.measurement_phase_gate_waiting()
}

struct MeasurementPhaseGateRelease(ObserverCancellationHandle);

impl Drop for MeasurementPhaseGateRelease {
    fn drop(&mut self) {
        self.0.release_measurement_phase_gate();
    }
}

/// Cancels and releases the membership test worker during stack unwinding.
struct MembershipPreflightCleanup {
    cancellation: ObserverCancellationHandle,
    release_sender: Option<std::sync::mpsc::SyncSender<()>>,
}

impl MembershipPreflightCleanup {
    fn new(
        cancellation: ObserverCancellationHandle,
        release_sender: std::sync::mpsc::SyncSender<()>,
    ) -> Self {
        Self {
            cancellation,
            release_sender: Some(release_sender),
        }
    }

    fn release(&mut self) {
        if let Some(sender) = self.release_sender.take() {
            let _ = sender.send(());
        }
    }
}

impl Drop for MembershipPreflightCleanup {
    fn drop(&mut self) {
        if self.release_sender.is_some() {
            let _ = self.cancellation.cancel();
            self.release();
        }
    }
}

/// Joins a test worker during normal completion and stack unwinding.
struct JoinOnDrop<T>(Option<std::thread::JoinHandle<T>>);

impl<T> JoinOnDrop<T> {
    fn new(handle: std::thread::JoinHandle<T>) -> Self {
        Self(Some(handle))
    }

    fn join(mut self) -> std::thread::Result<T> {
        self.0
            .take()
            .expect("worker handle is present before join")
            .join()
    }
}

impl<T> Drop for JoinOnDrop<T> {
    fn drop(&mut self) {
        if let Some(handle) = self.0.take() {
            let _ = handle.join();
        }
    }
}

fn wal_checkpoint_state(connection: &rusqlite::Connection, mode: &str) -> (i64, i64, i64) {
    connection
        .query_row(&format!("PRAGMA wal_checkpoint({mode})"), [], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get(2)?))
        })
        .expect("WAL checkpoint status is available")
}

#[test]
fn fixture_preparation_reports_native_work_milestones() {
    let directory = tempdir().expect("temporary directory");
    let executor = SqliteDatabaseExecutor::open_with_capacity_and_view_key(
        directory.path().join("library.sqlite3"),
        16,
        [0x76; 32],
    )
    .expect("database opens");
    let events = Arc::new(Mutex::new(
        Vec::<ObserverMeasurementFixtureProgressEvent>::new(),
    ));
    let collected_events = Arc::clone(&events);

    queries(executor, 4, 4)
        .prepare_deterministic_fixture_with_progress(
            context("prepare_fixture_with_progress"),
            ObserverMeasurementFixtureProfile::test_fixture(),
            move |event| {
                collected_events
                    .lock()
                    .expect("progress event lock")
                    .push(event);
            },
        )
        .expect("fixture is created");

    let events = events.lock().expect("progress event lock");
    assert!(events.len() >= 12, "fixture stages produce progress events");
    assert!(
        events
            .windows(2)
            .all(|pair| pair[0].event_sequence < pair[1].event_sequence)
    );

    let completed = |stage: &str| {
        events
            .iter()
            .find(|event| event.stage == stage && event.category == "completed")
            .unwrap_or_else(|| panic!("missing completed fixture stage {stage}"))
    };
    for stage in [
        "fixture_seed_lock",
        "fixture_preflight_executor",
        "fixture_transaction_executor_admission",
        "membership_insert_batches",
        "retained_refresh_jobs",
        "retry_link_pairs",
        "fixture_verify_memberships",
        "fixture_verify_roots",
        "fixture_verify_refresh_history",
        "fixture_verify_prior_ids",
        "fixture_transaction_commit",
        "fixture_post_commit_ids",
    ] {
        completed(stage);
    }

    assert_eq!(completed("membership_insert_batches").completed_count, 1);
    assert_eq!(completed("membership_insert_batches").total_count, 1);
    assert_eq!(completed("retained_refresh_jobs").completed_count, 2);
    assert_eq!(completed("retained_refresh_jobs").total_count, 2);
    assert_eq!(completed("retry_link_pairs").completed_count, 1);
    assert_eq!(completed("retry_link_pairs").total_count, 1);
    assert!(
        completed("fixture_transaction_executor_admission")
            .executor_admission_ms
            .is_some()
    );
    assert!(
        completed("fixture_transaction_commit")
            .stage_elapsed_ms
            .is_some()
    );
}

#[test]
fn retained_fixture_manifest_survives_executor_shutdown_and_reopen() {
    let directory = tempdir().expect("temporary directory");
    let database_path = directory.path().join("library.sqlite3");
    let profile = ObserverMeasurementFixtureProfile::test_fixture();
    let prepared = {
        let executor =
            SqliteDatabaseExecutor::open_with_capacity_and_view_key(&database_path, 16, [0x76; 32])
                .expect("database opens");
        queries(executor, 4, 4)
            .prepare_deterministic_fixture(context("prepare_before_reopen"), profile)
            .expect("fixture is created")
    };

    let reopened =
        SqliteDatabaseExecutor::open_with_capacity_and_view_key(&database_path, 16, [0x76; 32])
            .expect("database reopens after executor shutdown");
    StaleOperationRecoveryHandler::new(SqliteJobsQueries::new(reopened.clone()), reopened.clone())
        .handle(&context("startup_recovery_after_reopen"))
        .expect("normal stale-operation recovery completes");
    let validated = queries(reopened, 4, 4)
        .validate_deterministic_fixture(context("validate_after_reopen"), profile)
        .expect("retained fixture remains valid after executor reopen");

    assert_eq!(validated.manifest, prepared.manifest);
    assert_eq!(validated.manifest.retry_link_count, 1,);
}

#[test]
fn closed_profile_catalog_and_fixture_manifest_cover_nested_content_and_field_lengths() {
    let correctness = ObserverMeasurementFixtureProfile::named("correctness-anchor")
        .expect("correctness profile is available");
    let representative = ObserverMeasurementFixtureProfile::named("representative-proposed")
        .expect("representative proposal is available");
    let stress = ObserverMeasurementFixtureProfile::named("stress-proposed")
        .expect("stress proposal is available");
    assert!(ObserverMeasurementFixtureProfile::named("100000,4096,256").is_none());
    assert!(ObserverMeasurementFixtureProfile::named("custom").is_none());
    assert_eq!(correctness.identities_per_game(), 1);
    assert_eq!(representative.identities_per_game(), 2);
    assert_eq!(stress.identities_per_game(), 3);
    assert!(correctness.game_title_length() < representative.game_title_length());
    assert!(representative.source_location_length() < stress.source_location_length());

    let directory = tempdir().expect("temporary directory");
    let executor = SqliteDatabaseExecutor::open_with_capacity_and_view_key(
        directory.path().join("library.sqlite3"),
        16,
        [0x76; 32],
    )
    .expect("database opens");
    let fixture = queries(executor, 4, 4)
        .prepare_deterministic_fixture(
            context("profile_manifest"),
            ObserverMeasurementFixtureProfile::test_fixture(),
        )
        .expect("multi-content fixture is created and verified");
    assert_eq!(fixture.manifest.active_game_count, 2);
    assert_eq!(fixture.manifest.membership_count, 4);
    assert_eq!(fixture.manifest.identity_count, 4);
    assert_eq!(fixture.manifest.identities_per_game, 2);
    assert_eq!(fixture.manifest.membership_identity_binding_count, 2);
    assert_eq!(fixture.manifest.deterministic_membership_identity_count, 4);
    assert_eq!(fixture.manifest.game_title_length, 48);
    assert_eq!(fixture.manifest.source_location_length, 64);
    assert_eq!(fixture.manifest.scan_run_count, 2);
    assert_eq!(fixture.manifest.excluded_target_count, 2);
    assert_eq!(fixture.manifest.retry_link_count, 1);
}

#[test]
fn membership_limit_is_inclusive_and_overflow_returns_no_partial_result() {
    let (_directory, executor, _) = fixture();
    let cancellation = ObserverCancellationHandle::new();
    let exact = queries(executor.clone(), 4, 2)
        .all_active_library_membership(context("membership_exact"), &[], cancellation.clone())
        .expect("membership at its limit succeeds");
    let result: Value = serde_json::from_slice(&exact).expect("complete membership JSON");
    assert_eq!(result["gameIds"].as_array().expect("game IDs").len(), 2);
    assert_eq!(
        result["memberIdentityBindings"]
            .as_array()
            .expect("identity bindings")
            .len(),
        2
    );

    let over_limit = queries(executor, 4, 1)
        .all_active_library_membership(
            context("membership_over_limit"),
            &[],
            ObserverCancellationHandle::new(),
        )
        .expect_err("membership above its limit is rejected");
    assert!(
        matches!(over_limit, ObserverV1QueryError::ResourceLimitExceeded),
        "unexpected membership limit error: {over_limit:?}"
    );
}

#[test]
fn membership_rejects_overlong_page_text_before_owning_the_projection() {
    let (_directory, executor, fixture) = fixture();
    let game_id = fixture.game_ids[0].clone();
    let display_title = "x".repeat(4_097);
    executor
        .with_connection_for_tests(context("oversized_membership_page"), move |connection| {
            connection.execute_batch(&format!(
                "UPDATE game_library_row SET display_title = '{display_title}' WHERE game_id = '{game_id}'"
            ))
        })
        .expect("stored page projection is expanded");

    let error = queries(executor, 4, 4)
        .all_active_library_membership(
            context("reject_oversized_membership_page"),
            &[],
            ObserverCancellationHandle::new(),
        )
        .expect_err("oversized text is rejected before owned row conversion");
    assert!(matches!(error, ObserverV1QueryError::ResourceLimitExceeded));
}

#[test]
fn retained_history_limit_is_inclusive_and_overflow_returns_no_partial_result() {
    let (_directory, executor, _) = fixture();
    let cancellation = ObserverCancellationHandle::new();
    let exact = queries(executor.clone(), 2, 4)
        .retained_library_refresh_history(context("history_exact"), 100, 110, cancellation.clone())
        .expect("history at its limit succeeds");
    let result: Value = serde_json::from_slice(&exact).expect("complete history JSON");
    assert_eq!(result["retainedJobCount"], 2);
    assert_eq!(result["jobs"].as_array().expect("jobs").len(), 2);

    let over_limit = queries(executor, 1, 4)
        .retained_library_refresh_history(
            context("history_over_limit"),
            100,
            110,
            ObserverCancellationHandle::new(),
        )
        .expect_err("history above its limit is rejected");
    assert!(
        matches!(over_limit, ObserverV1QueryError::ResourceLimitExceeded),
        "unexpected retained history limit error: {over_limit:?}"
    );
}

#[test]
fn retained_history_snapshot_allows_writes_and_releases_checkpoint_after_read() {
    let (directory, executor, _) = fixture();
    seed_unrelated_job_runs_for_wal_probe(&executor, 512);

    let release_ordinary = Arc::new(std::sync::Barrier::new(2));
    let ordinary_release = Arc::clone(&release_ordinary);
    let ordinary_executor = executor.clone();
    let (ordinary_started_sender, ordinary_started_receiver) = std::sync::mpsc::sync_channel(1);
    let ordinary = std::thread::spawn(move || {
        ordinary_executor.with_connection_for_tests(
            context("ordinary_work_before_history"),
            move |_connection| {
                ordinary_started_sender
                    .send(())
                    .expect("ordinary work start receiver remains available");
                ordinary_release.wait();
                Ok::<_, _>(())
            },
        )
    });
    ordinary_started_receiver
        .recv_timeout(Duration::from_secs(5))
        .expect("ordinary work starts before the history request");
    let history_executor = executor.clone();
    let history_cancellation = ObserverCancellationHandle::new();
    let reader_cancellation = history_cancellation.clone();
    let (history_result_sender, history_result_receiver) = std::sync::mpsc::sync_channel(1);
    let history_request = std::thread::spawn(move || {
        let result = queries(history_executor, 512, 4).readiness(&reader_cancellation);
        history_result_sender
            .send(result)
            .expect("history admission result receiver remains available");
    });
    let immediate_result = history_result_receiver.recv_timeout(Duration::from_millis(100));
    release_ordinary.wait();
    let ordinary_result = ordinary.join();
    let history_result = match immediate_result {
        Ok(result) => Some(result),
        Err(std::sync::mpsc::RecvTimeoutError::Timeout) => history_result_receiver
            .recv_timeout(Duration::from_secs(5))
            .ok(),
        Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => None,
    };
    if history_result.is_none() {
        let _ = history_cancellation.cancel();
    }
    let history_join = history_request.join();
    ordinary_result
        .expect("ordinary worker thread joins")
        .expect("ordinary work completes after release");
    history_join.expect("history request thread joins");
    let history_result = history_result.expect("history request reports a terminal outcome");
    assert!(
        history_result.is_ok(),
        "history request waits behind and then follows ordinary work: {history_result:?}"
    );

    let history_queries = queries(executor.clone(), 512, 4);
    let before = history_queries
        .retained_library_refresh_history(
            context("wal_history_before_write"),
            100,
            110,
            ObserverCancellationHandle::new(),
        )
        .expect("initial retained history is readable");
    let before_value: Value = serde_json::from_slice(&before).expect("initial history JSON");
    assert_eq!(before_value["retainedJobCount"], 2);

    let cancellation = ObserverCancellationHandle::with_measurement_cancel_phase(Some(
        ObserverMeasurementPhase::Sql,
    ));
    let reader_cancellation = cancellation.clone();
    let reader_queries = queries(executor.clone(), 512, 4);
    let (result_sender, result_receiver) = std::sync::mpsc::sync_channel(1);
    let reader = JoinOnDrop::new(std::thread::spawn(move || {
        let result = reader_queries.retained_library_refresh_history(
            context("wal_history_snapshot"),
            100,
            110,
            reader_cancellation,
        );
        result_sender
            .send(result)
            .expect("history result receiver remains available");
    }));
    let _release_gate = MeasurementPhaseGateRelease(cancellation.clone());
    assert!(
        wait_for_measurement_phase_gate(&cancellation),
        "history SQL did not pause after opening its read snapshot"
    );

    executor
        .with_connection_for_tests(context("write_during_history_snapshot"), |connection| {
            connection.execute_batch(
                "UPDATE job_run
                 SET created_at = created_at + 1000
                 WHERE operation_type = 'library_refresh';",
            )
        })
        .expect("ordinary executor update completes during the history read");

    let checkpoint = rusqlite::Connection::open(directory.path().join("library.sqlite3"))
        .expect("checkpoint connection opens");
    let (busy, log_frames, checkpointed_frames) = wal_checkpoint_state(&checkpoint, "PASSIVE");
    assert_eq!(busy, 0, "PASSIVE checkpoint does not block the writer");
    assert!(log_frames > 0, "the concurrent write generated WAL frames");
    assert!(
        checkpointed_frames < log_frames,
        "active snapshot checkpoint state: log={log_frames}, checkpointed={checkpointed_frames}"
    );

    cancellation.release_measurement_phase_gate();
    let response = result_receiver
        .recv_timeout(Duration::from_secs(5))
        .expect("history completes after the test releases its SQL gate")
        .expect("retained history response is complete");
    reader.join().expect("history reader thread completes");
    let value: Value = serde_json::from_slice(&response).expect("complete history JSON");
    assert_eq!(
        value, before_value,
        "the history read sees the pre-write Job details from its coherent snapshot"
    );
    let after = history_queries
        .retained_library_refresh_history(
            context("wal_history_after_write"),
            100,
            110,
            ObserverCancellationHandle::new(),
        )
        .expect("post-write retained history is readable");
    let after_value: Value = serde_json::from_slice(&after).expect("post-write history JSON");
    assert_ne!(
        after_value, before_value,
        "later requests see the committed write"
    );

    let (busy, _, _) = wal_checkpoint_state(&checkpoint, "TRUNCATE");
    assert_eq!(busy, 0, "checkpoint completes after snapshot disposal");
    let wal_path = directory.path().join("library.sqlite3-wal");
    assert!(
        std::fs::metadata(wal_path).map_or(true, |metadata| metadata.len() == 0),
        "TRUNCATE checkpoint clears the WAL after the history connection is disposed"
    );
}

#[test]
fn retained_history_cancellation_releases_snapshot_before_ordinary_reuse() {
    let (directory, executor, _) = fixture();
    seed_unrelated_job_runs_for_wal_probe(&executor, 512);
    let cancellation = ObserverCancellationHandle::with_measurement_cancel_phase(Some(
        ObserverMeasurementPhase::Sql,
    ));
    let reader_cancellation = cancellation.clone();
    let history_queries = queries(executor.clone(), 512, 4);
    let (result_sender, result_receiver) = std::sync::mpsc::sync_channel(1);
    let reader = std::thread::spawn(move || {
        let result = history_queries.retained_library_refresh_history(
            context("wal_history_cancel"),
            100,
            110,
            reader_cancellation,
        );
        result_sender
            .send(result)
            .expect("history result receiver remains available");
    });
    let _release_gate = MeasurementPhaseGateRelease(cancellation.clone());
    assert!(
        wait_for_measurement_phase_gate(&cancellation),
        "history SQL did not pause before cancellation"
    );
    assert!(cancellation.cancel().expect("cancellation is accepted"));
    let result = result_receiver
        .recv_timeout(Duration::from_secs(5))
        .expect("cancelled history operation reaches a terminal result");
    assert!(
        matches!(result, Err(ObserverV1QueryError::Cancelled)),
        "history cancellation is reported as a typed outcome: {result:?}"
    );
    reader.join().expect("history reader thread completes");
    assert!(
        cancellation
            .measurement_snapshot()
            .snapshot_released_ns
            .is_some(),
        "cancellation retires the read snapshot before completion"
    );

    executor
        .with_connection_for_tests(
            context("ordinary_reuse_after_history_cancel"),
            |connection| {
                connection.execute_batch(
                    "UPDATE job_run
                 SET created_at = created_at + 1
                 WHERE operation_type = 'library_refresh';",
                )
            },
        )
        .expect("ordinary executor operation completes after cancellation cleanup");
    let checkpoint = rusqlite::Connection::open(directory.path().join("library.sqlite3"))
        .expect("checkpoint connection opens after cancellation");
    let (busy, _, _) = wal_checkpoint_state(&checkpoint, "TRUNCATE");
    assert_eq!(busy, 0, "cancellation releases the WAL reader mark");
}

#[test]
fn executor_shutdown_cancels_history_reader_and_releases_wal_snapshot() {
    let (directory, executor, _) = fixture();
    seed_unrelated_job_runs_for_wal_probe(&executor, 512);
    let cancellation = ObserverCancellationHandle::with_measurement_cancel_phase(Some(
        ObserverMeasurementPhase::Sql,
    ));
    let reader_cancellation = cancellation.clone();
    let history_queries = queries(executor.clone(), 512, 4);
    let (result_sender, result_receiver) = std::sync::mpsc::sync_channel(1);
    let reader = std::thread::spawn(move || {
        let result = history_queries.retained_library_refresh_history(
            context("wal_history_shutdown"),
            100,
            110,
            reader_cancellation,
        );
        result_sender
            .send(result)
            .expect("history result receiver remains available");
    });
    let _release_gate = MeasurementPhaseGateRelease(cancellation.clone());
    assert!(
        wait_for_measurement_phase_gate(&cancellation),
        "history SQL did not pause before shutdown"
    );

    let shutdown_executor = executor.clone();
    let (shutdown_sender, shutdown_receiver) = std::sync::mpsc::sync_channel(1);
    let shutdown = std::thread::spawn(move || {
        shutdown_sender
            .send(shutdown_executor.shutdown())
            .expect("shutdown result receiver remains available");
    });
    let result = result_receiver
        .recv_timeout(Duration::from_secs(5))
        .expect("shutdown interrupts and reaps the history request");
    assert!(
        matches!(result, Err(ObserverV1QueryError::Cancelled)),
        "shutdown returns a typed cancellation result: {result:?}"
    );
    reader.join().expect("history reader thread completes");
    shutdown_receiver
        .recv_timeout(Duration::from_secs(5))
        .expect("shutdown completes after the read connection is disposed")
        .expect("executor shutdown succeeds");
    shutdown.join().expect("shutdown thread completes");

    let checkpoint = rusqlite::Connection::open(directory.path().join("library.sqlite3"))
        .expect("checkpoint connection opens after executor shutdown");
    let (busy, _, _) = wal_checkpoint_state(&checkpoint, "TRUNCATE");
    assert_eq!(
        busy, 0,
        "shutdown releases the read transaction and WAL lease"
    );
    let wal_path = directory.path().join("library.sqlite3-wal");
    assert!(
        std::fs::metadata(wal_path).map_or(true, |metadata| metadata.len() == 0),
        "the WAL can be truncated after shutdown has reaped the reader"
    );
}

#[test]
fn get_job_preflights_the_authoritative_detail_before_loading_it() {
    let (_directory, executor, fixture) = fixture();
    let job_run_id = fixture
        .get_job_run_id
        .expect("the fixed fixture includes a GetJob target");
    let complete = queries(executor.clone(), 4, 4)
        .get_job(
            context("get_job_resource_preflight_complete"),
            job_run_id.clone(),
            ObserverCancellationHandle::new(),
        )
        .expect("a complete bounded JobDetail is returned");
    let result: Value = serde_json::from_slice(&complete).expect("complete GetJob JSON");
    assert_eq!(result["operationDetail"]["kind"], "LibraryRefresh");

    let tiny_response =
        SqliteObserverV1Queries::new(executor, ObserverV1ResourceLimits::new(32, 4, 4, 64, 1))
            .get_job(
                context("get_job_resource_preflight_over_limit"),
                job_run_id,
                ObserverCancellationHandle::new(),
            )
            .expect_err("resource preflight rejects before materializing an oversized response");
    assert!(matches!(
        tiny_response,
        ObserverV1QueryError::ResourceLimitExceeded
    ));
}

#[cfg(feature = "test-support")]
#[test]
fn membership_rechecks_resource_preflight_in_the_detail_snapshot() {
    let (_directory, executor, fixture_ids) = fixture();
    let game_id = fixture_ids.game_ids[0].clone();
    let (entered_sender, entered_receiver) = std::sync::mpsc::sync_channel(1);
    let (release_sender, release_receiver) = std::sync::mpsc::sync_channel(1);
    let release_receiver = Arc::new(Mutex::new(release_receiver));
    let hook_receiver = Arc::clone(&release_receiver);
    let cancellation = ObserverCancellationHandle::new();
    let reader_cancellation = cancellation.clone();
    let queries =
        queries(executor.clone(), 4, 4).with_membership_preflight_hook_for_tests(move || {
            entered_sender
                .send(())
                .expect("preflight hook observer remains available");
            hook_receiver
                .lock()
                .expect("preflight hook release lock")
                .recv_timeout(Duration::from_secs(5))
                .expect("test releases preflight hook");
        });
    let (result_sender, result_receiver) = std::sync::mpsc::sync_channel(1);
    let reader = std::thread::spawn(move || {
        let result = queries.all_active_library_membership(
            context("membership_metadata_race"),
            &[],
            reader_cancellation,
        );
        result_sender
            .send(result)
            .expect("membership result receiver remains available");
    });

    entered_receiver
        .recv_timeout(Duration::from_secs(5))
        .expect("request-wide resource preflight completes");
    let developers = (0..17)
        .map(|index| format!("developer-{index}"))
        .collect::<Vec<_>>()
        .join("|");
    let metadata_sql = format!(
        "INSERT OR REPLACE INTO resolved_metadata (
             game_id, display_title, developers, publishers, genres, languages,
             field_provenance, resolution_revision, resolved_at
         ) VALUES (
             '{game_id}', 'Observer metadata race', '{developers}', '', '', '', '[]', 1, '1'
         );"
    );
    let write_result = executor.with_connection_for_tests(
        context("grow_metadata_after_preflight"),
        move |connection| connection.execute_batch(&metadata_sql),
    );
    let release_result = release_sender.send(());
    assert!(
        write_result.is_ok(),
        "concurrent metadata update commits: {write_result:?}"
    );
    release_result.expect("membership reader was paused at the preflight boundary");

    let result = result_receiver
        .recv_timeout(Duration::from_secs(5))
        .expect("membership request reaches a terminal outcome");
    reader.join().expect("membership reader thread completes");
    assert!(
        matches!(result, Err(ObserverV1QueryError::ResourceLimitExceeded)),
        "the detail snapshot catches metadata growth before loading the Game: {result:?}"
    );
    assert_eq!(
        cancellation.membership_detail_read_attempt_count_for_tests(),
        0,
        "resource growth is rejected before the affected Game detail read"
    );
}

#[cfg(feature = "test-support")]
#[test]
fn prior_lookup_rechecks_resource_growth_after_request_preflight() {
    let (_directory, executor, _fixture) = fixture();
    let prior_id = "75000000000000000000000000000002";
    let seed_game = format!(
        "INSERT INTO game (
             game_id, platform_id, lifecycle_state, grouping_revision,
             fallback_title, fallback_title_provenance, hydration_state,
             created_at, updated_at
         ) VALUES (
             '{prior_id}', 'nintendo.gb', 'active', 1,
             'Observer prior target', 'local_fallback',
             'partially_hydrated', '1', '1'
         );"
    );
    executor
        .with_connection_for_tests(context("seed_prior_lookup_target"), move |connection| {
            connection.execute_batch(&seed_game)
        })
        .expect("nonmember Game exists for direct prior lookup");

    let prior_id = argus_domain::GameId::try_from(prior_id).expect("prior GameId");
    let (entered_sender, entered_receiver) = std::sync::mpsc::sync_channel(1);
    let (release_sender, release_receiver) = std::sync::mpsc::sync_channel(1);
    let release_receiver = Arc::new(Mutex::new(release_receiver));
    let hook_receiver = Arc::clone(&release_receiver);
    let cancellation = ObserverCancellationHandle::new();
    let reader_cancellation = cancellation.clone();
    let queries =
        queries(executor.clone(), 4, 4).with_membership_preflight_hook_for_tests(move || {
            entered_sender
                .send(())
                .expect("preflight hook observer remains available");
            hook_receiver
                .lock()
                .expect("preflight hook release lock")
                .recv_timeout(Duration::from_secs(5))
                .expect("test releases preflight hook");
        });
    let (result_sender, result_receiver) = std::sync::mpsc::sync_channel(1);
    let reader = std::thread::spawn(move || {
        let result = queries.all_active_library_membership(
            context("prior_lookup_metadata_race"),
            &[prior_id],
            reader_cancellation,
        );
        result_sender
            .send(result)
            .expect("prior lookup result receiver remains available");
    });

    entered_receiver
        .recv_timeout(Duration::from_secs(5))
        .expect("request-wide resource preflight completes");
    let developers = (0..17)
        .map(|index| format!("prior-developer-{index}"))
        .collect::<Vec<_>>()
        .join("|");
    let metadata_sql = format!(
        "INSERT OR REPLACE INTO resolved_metadata (
             game_id, display_title, developers, publishers, genres, languages,
             field_provenance, resolution_revision, resolved_at
         ) VALUES (
             '{prior_id}', 'Observer prior metadata race', '{developers}', '', '', '', '[]', 1, '1'
         );"
    );
    let write_result = executor.with_connection_for_tests(
        context("grow_prior_metadata_after_preflight"),
        move |connection| connection.execute_batch(&metadata_sql),
    );
    let release_result = release_sender.send(());
    assert!(
        write_result.is_ok(),
        "concurrent prior metadata update commits: {write_result:?}"
    );
    release_result.expect("prior lookup reader was paused at preflight boundary");

    let result = result_receiver
        .recv_timeout(Duration::from_secs(5))
        .expect("prior lookup reaches a terminal outcome");
    reader.join().expect("prior lookup reader thread completes");
    assert!(matches!(
        result,
        Err(ObserverV1QueryError::ResourceLimitExceeded)
    ));
    assert_eq!(
        cancellation.prior_detail_read_attempt_count_for_tests(),
        0,
        "resource growth is rejected before the prior Game detail read"
    );
}

#[cfg(feature = "test-support")]
#[test]
fn membership_preflights_metadata_lists_and_provenance_before_materializing_details() {
    let (_directory, executor, fixture) = fixture();
    let target_game_id = fixture.game_ids[0].clone();
    let store_metadata = |list_column: &str, list_value: &str, provenance: &str| {
        let list_column = match list_column {
            "developers" => "developers",
            "publishers" => "publishers",
            "genres" => "genres",
            "languages" => "languages",
            _ => panic!("test uses a fixed metadata list column"),
        };
        let sql = format!(
            "INSERT OR REPLACE INTO resolved_metadata (
                 game_id, display_title, developers, publishers, genres, languages,
                 field_provenance, resolution_revision, resolved_at
             ) VALUES (
                 '{target_game_id}', 'Observer fixture title',
                 '{}', '{}', '{}', '{}', '{provenance}', 1, '1'
             )",
            if list_column == "developers" {
                list_value
            } else {
                ""
            },
            if list_column == "publishers" {
                list_value
            } else {
                ""
            },
            if list_column == "genres" {
                list_value
            } else {
                ""
            },
            if list_column == "languages" {
                list_value
            } else {
                ""
            },
        );
        let verify_sql = format!(
            "SELECT length({list_column}) FROM resolved_metadata WHERE game_id = '{target_game_id}'"
        );
        let stored_length = executor
            .with_connection_for_tests(
                context("seed_metadata_resource_boundary"),
                move |connection| {
                    connection.execute_batch(&format!("BEGIN IMMEDIATE; {sql}; COMMIT;"))?;
                    connection.scalar_i64(&verify_sql)
                },
            )
            .expect("controlled fixture metadata is stored");
        assert_eq!(stored_length, list_value.len() as i64);
    };
    let measure = |tag: &'static str| {
        queries(executor.clone(), 4, 4).all_active_library_membership(
            context(tag),
            &[],
            ObserverCancellationHandle::new(),
        )
    };

    for column in ["developers", "publishers", "genres", "languages"] {
        let encode_values = |count: usize| {
            format!(
                "||{}||",
                (0..count)
                    .map(|index| format!("{column}-{index}"))
                    .collect::<Vec<_>>()
                    .join("||")
            )
        };

        store_metadata(column, &encode_values(16), "[]");
        measure("metadata_list_at_limit")
            .expect("sixteen non-empty values pass even when empty delimiters are present");

        store_metadata(column, &encode_values(17), "[]");
        let over_limit = measure("metadata_list_over_limit");
        assert!(
            matches!(
                &over_limit,
                Err(ObserverV1QueryError::ResourceLimitExceeded)
            ),
            "{column} over-limit result: {over_limit:?}"
        );
    }

    let provenance_entry =
        r#"{"field":"title","provider_id":null,"external_game_id":null,"source":"local"}"#;
    let encode_provenance = |count: usize| {
        format!(
            "[{}]",
            (0..count)
                .map(|_| provenance_entry)
                .collect::<Vec<_>>()
                .join(",")
        )
    };
    store_metadata("developers", "", &encode_provenance(32));
    measure("metadata_provenance_at_limit")
        .expect("thirty-two provenance members pass the per-Game limit");

    store_metadata("developers", "", &encode_provenance(33));
    assert!(matches!(
        measure("metadata_provenance_over_limit"),
        Err(ObserverV1QueryError::ResourceLimitExceeded)
    ));

    for malformed in ["{", "[\"not-an-object\"]"] {
        store_metadata("developers", "", malformed);
        let result = measure("metadata_provenance_malformed");
        assert!(
            result.is_err(),
            "malformed metadata provenance must fail closed"
        );
    }
}

#[cfg(feature = "test-support")]
#[test]
fn membership_preflights_selected_artwork_count_before_loading_game_details() {
    let (_directory, executor, fixture) = fixture();
    let game_id = fixture.game_ids[0].clone();
    let artwork_types = [
        "cover_front",
        "cover_back",
        "cover_spine",
        "screenshot",
        "title_screen",
        "logo",
        "icon",
        "background",
        "banner",
    ];
    let mut sql = String::new();
    for (index, artwork_type) in artwork_types.iter().enumerate() {
        let reference_id = format!("observer_art_reference_{index}");
        sql.push_str(&format!(
            "INSERT INTO artwork_reference (
                 reference_id, provider_id, external_game_id, artwork_type,
                 source_kind, source_value, discovered_at, provider_revision
             ) VALUES (
                 '{reference_id}', 'playmatch', 'observer-external-{index}',
                 '{artwork_type}', 'credential_free_url',
                 'https://observer.test/{index}.png', '1', 1
             );
             INSERT INTO resolved_artwork (
                 game_id, artwork_type, reference_id, asset_id, ordering,
                 selection_reason, resolution_revision, resolved_at
             ) VALUES (
                 '{game_id}', '{artwork_type}', '{reference_id}', NULL, 0,
                 'observer_fixture', 1, '1'
             );"
        ));
    }
    executor
        .with_connection_for_tests(
            context("seed_artwork_resource_boundary"),
            move |connection| connection.execute_batch(&format!("BEGIN IMMEDIATE; {sql}; COMMIT;")),
        )
        .expect("nine controlled artwork rows are stored");

    queries(executor.clone(), 4, 4)
        .all_active_library_membership(
            context("artwork_limit_exact"),
            &[],
            ObserverCancellationHandle::new(),
        )
        .expect("nine artwork rows pass the per-Game boundary");

    let extra_reference_id = "observer_art_reference_extra";
    let extra_artwork = format!(
        "INSERT INTO artwork_reference (
             reference_id, provider_id, external_game_id, artwork_type,
             source_kind, source_value, discovered_at, provider_revision
         ) VALUES (
             '{extra_reference_id}', 'playmatch', 'observer-external-extra',
             'manual', 'credential_free_url',
             'https://observer.test/extra.png', '1', 1
         );
         INSERT INTO resolved_artwork (
             game_id, artwork_type, reference_id, asset_id, ordering,
             selection_reason, resolution_revision, resolved_at
         ) VALUES (
             '{game_id}', 'manual', '{extra_reference_id}', NULL, 0,
             'observer_fixture', 1, '1'
         );"
    );
    executor
        .with_connection_for_tests(context("seed_over_limit_artwork"), move |connection| {
            connection.execute_batch(&format!("BEGIN IMMEDIATE; {extra_artwork}; COMMIT;"))
        })
        .expect("the tenth artwork row is stored for the rejection case");

    assert!(matches!(
        queries(executor, 4, 4).all_active_library_membership(
            context("artwork_limit_over"),
            &[],
            ObserverCancellationHandle::new(),
        ),
        Err(ObserverV1QueryError::ResourceLimitExceeded)
    ));
}

#[test]
fn prior_lookup_omits_current_members_and_covers_redirect_and_absent_results() {
    let (_directory, executor, fixture) = fixture();
    let encoded = queries(executor, 4, 4)
        .all_active_library_membership(
            context("membership_prior_lookups"),
            &fixture
                .prior_game_ids
                .iter()
                .map(|id| argus_domain::GameId::try_from(id.as_str()).expect("fixture GameId"))
                .collect::<Vec<_>>(),
            ObserverCancellationHandle::new(),
        )
        .expect("same-token prior lookups complete");
    let result: Value = serde_json::from_slice(&encoded).expect("complete membership JSON");
    let lookups = result["priorLookups"].as_array().expect("prior lookups");
    assert_eq!(result["gameIds"][0], fixture.game_ids[0]);
    assert_eq!(lookups.len(), 2);
    assert_eq!(lookups[0]["requestedGameId"], fixture.prior_game_ids[1]);
    assert_eq!(lookups[0]["result"]["kind"], "Redirected");
    assert_eq!(lookups[0]["result"]["canonicalGameId"], fixture.game_ids[0]);

    assert_eq!(lookups[1]["requestedGameId"], fixture.prior_game_ids[2]);
    assert_eq!(lookups[1]["result"]["kind"], "GameNotFound");
    assert_eq!(
        lookups[1]["result"]["applicationError"]["code"],
        "ARGUS.V1.CONFIGURATION.GAME_NOT_FOUND"
    );
    assert_eq!(
        lookups[1]["result"]["applicationError"]["traceId"],
        "0000000000000000000000000000004c"
    );
}

#[test]
fn prior_redirect_does_not_chase_a_target_into_active_membership() {
    let (_directory, executor, fixture) = fixture();
    let inactive_target = "75000000000000000000000000000001";
    let active_target = fixture.game_ids[0].clone();
    let seed = format!(
        "INSERT INTO game (
             game_id, platform_id, lifecycle_state, grouping_revision,
             fallback_title, fallback_title_provenance, hydration_state,
             created_at, updated_at
         ) VALUES (
             '{inactive_target}', 'nintendo.gb', 'active', 1,
             'Observer inactive target', 'local_fallback',
             'partially_hydrated', '1', '1'
         );
         UPDATE game_redirect SET canonical_game_id = '{inactive_target}'
         WHERE game_id = '{}';
         INSERT INTO game_redirect (game_id, canonical_game_id, created_at)
         VALUES ('{inactive_target}', '{}', '2');",
        fixture.prior_game_ids[1], active_target
    );
    executor
        .with_connection_for_tests(context("seed_unbound_redirect_target"), move |connection| {
            connection.execute_batch(&seed)
        })
        .expect("redirect target exists but is outside active membership");

    let redirect_source =
        argus_domain::GameId::try_from(fixture.prior_game_ids[1].as_str()).expect("redirect ID");
    let result = queries(executor, 4, 4).all_active_library_membership(
        context("unbound_prior_redirect_target"),
        &[redirect_source],
        ObserverCancellationHandle::new(),
    );
    assert!(matches!(
        result,
        Err(ObserverV1QueryError::InvalidMembershipResult)
    ));
}

#[cfg(feature = "test-support")]
#[test]
fn membership_query_rejects_a_revision_change_between_page_reads() {
    let (directory, executor, _) = fixture();
    let cancellation = ObserverCancellationHandle::new();
    let (preflight_sender, preflight_receiver) = std::sync::mpsc::sync_channel(1);
    let (release_sender, release_receiver) = std::sync::mpsc::sync_channel(1);
    let release_receiver = Arc::new(Mutex::new(release_receiver));
    let hook_release_receiver = Arc::clone(&release_receiver);
    // Pause after page enumeration and view verification, before detail reads, so the writer
    // changes the identity revision before the query reuses its stale view token.
    let queries = queries(executor, 4, 4).with_membership_preflight_hook_for_tests(move || {
        preflight_sender
            .send(())
            .expect("membership preflight observer remains available");
        hook_release_receiver
            .lock()
            .expect("membership preflight release lock")
            .recv()
            .expect("membership test releases the preflight hook");
    });
    let query_cancellation = cancellation.clone();
    let (query_result_sender, query_result_receiver) = std::sync::mpsc::sync_channel(1);
    let query_started = Instant::now();
    let query = JoinOnDrop::new(std::thread::spawn(move || {
        let result = queries.all_active_library_membership(
            context("membership_stale_between_pages"),
            &[],
            query_cancellation,
        );
        let _ = query_result_sender.send(membership_query_result_summary(&result));
        result
    }));
    let mut cleanup = MembershipPreflightCleanup::new(cancellation.clone(), release_sender);

    if let Err(wait_error) = preflight_receiver.recv_timeout(Duration::from_secs(5)) {
        let query_result_before_cancellation = query_result_receiver.try_recv().ok();
        let phase_before_cancellation = cancellation.measurement_phase();
        let gate_waiting_before_cancellation = cancellation.measurement_phase_gate_waiting();
        let elapsed_before_cancellation = query_started.elapsed();
        let _ = cancellation.cancel();
        cleanup.release();
        let query_result_after_cancellation = query
            .join()
            .expect("membership query thread completes after cancellation");
        panic!(
            "membership query did not reach request-wide preflight before cancellation \
             ({wait_error:?}): \
             query_result={query_result_before_cancellation:?}, \
             phase={phase_before_cancellation:?}, \
             gate_waiting={gate_waiting_before_cancellation}, \
             elapsed={elapsed_before_cancellation:?}; after cancellation: {}",
            membership_query_result_summary(&query_result_after_cancellation),
        );
    }

    let writer = rusqlite::Connection::open(directory.path().join("library.sqlite3"))
        .expect("independent writer connection opens");
    writer
        .execute_batch(
            "UPDATE library_view_state
             SET identity_membership_revision = identity_membership_revision + 1",
        )
        .expect("the independent writer commits a new identity revision");
    drop(writer);
    cleanup.release();

    let result = query.join().expect("membership query thread completes");
    assert!(matches!(
        result,
        Err(ObserverV1QueryError::Application(
            argus_application::ApplicationPortError::LibraryViewStale
        ))
    ));
}

#[test]
fn successful_measurement_query_records_result_json_serialization_time() {
    let (_directory, executor, _) = fixture();
    let cancellation = ObserverCancellationHandle::new();
    queries(executor, 4, 4)
        .all_active_library_membership(
            context("membership_serialization_time"),
            &[],
            cancellation.clone(),
        )
        .expect("membership query serializes a complete result");

    let measurement = cancellation.measurement_snapshot();
    assert!(measurement.result_json_serialization_ns.is_some());
}

#[test]
fn prior_lookup_fanout_limit_is_inclusive_and_fixture_reuse_is_rejected() {
    let directory = tempdir().expect("temporary directory");
    let executor = SqliteDatabaseExecutor::open_with_capacity_and_view_key(
        directory.path().join("library.sqlite3"),
        16,
        [0x76; 32],
    )
    .expect("database opens");
    let fixture_profile = ObserverMeasurementFixtureProfile::lookup_fanout_test();
    let fixture = queries(executor.clone(), 8, 64)
        .prepare_deterministic_fixture(context("prepare_fanout_fixture"), fixture_profile)
        .expect("64-case fixture is created and validated");
    assert_eq!(fixture.manifest.prior_active_count, 1);
    assert_eq!(fixture.manifest.prior_redirect_count, 1);
    assert_eq!(fixture.manifest.prior_absent_count, 62);

    let ids = fixture
        .prior_game_ids
        .iter()
        .map(|id| argus_domain::GameId::try_from(id.as_str()).expect("fixture GameId"))
        .collect::<Vec<_>>();
    let exact = queries(executor.clone(), 8, 64)
        .all_active_library_membership(
            context("membership_fanout_exact"),
            &ids,
            ObserverCancellationHandle::new(),
        )
        .expect("fanout at its configured maximum succeeds");
    let result: Value = serde_json::from_slice(&exact).expect("complete membership JSON");
    assert_eq!(
        result["priorLookups"].as_array().expect("lookups").len(),
        63
    );

    let over_limit = SqliteObserverV1Queries::new(
        executor.clone(),
        ObserverV1ResourceLimits::new(2 * 1024 * 1024, 8, 64, 63, 1),
    )
    .all_active_library_membership(
        context("membership_fanout_over_limit"),
        &ids,
        ObserverCancellationHandle::new(),
    )
    .expect_err("fanout above the configured maximum returns no result");
    assert!(matches!(
        over_limit,
        ObserverV1QueryError::ResourceLimitExceeded
    ));

    let validated = queries(executor.clone(), 8, 64)
        .validate_deterministic_fixture(context("validate_reused_fixture"), fixture_profile)
        .expect("existing rows pass explicit manifest verification");
    assert_eq!(validated.manifest, fixture.manifest);
    let reused = queries(executor, 8, 64)
        .prepare_deterministic_fixture(context("reject_reused_fixture"), fixture_profile)
        .expect_err("prepare refuses to silently reuse fixture state");
    assert!(matches!(
        reused,
        ObserverV1QueryError::FixtureProfileConflict
    ));
}

#[test]
fn mismatched_fixture_profile_is_rejected_before_lookup() {
    let (_directory, executor, _) = fixture();
    let mismatch = queries(executor, 4, 4)
        .validate_deterministic_fixture(
            context("validate_wrong_profile"),
            ObserverMeasurementFixtureProfile::named("correctness-anchor").expect("fixed profile"),
        )
        .expect_err("manifest profile mismatch is rejected");
    assert!(matches!(
        mismatch,
        ObserverV1QueryError::FixtureProfileConflict
    ));
}

#[test]
fn request_success_failure_and_cancel_frames_match_observer_v1_envelopes() {
    let cancellation = ObserverCancellationHandle::new();
    let request_ids = [
        "00000000000000000000000000000001",
        "00000000000000000000000000000002",
        "00000000000000000000000000000003",
    ];
    let prior_game_ids = vec!["76000000000000000000000000000001".to_owned()];
    let request = serialize_observer_request_v1_bounded(
        ObserverV1RequestMetadata {
            request_id: request_ids[0],
            connection_id: request_ids[1],
            attempt_id: request_ids[2],
            remaining_budget_ms: 5_000,
        },
        ObserverV1RequestOperation::AllActiveLibraryMembership {
            prior_game_ids: &prior_game_ids,
        },
        8_192,
        &cancellation,
    )
    .expect("complete request envelope");
    let request_text = std::str::from_utf8(&request).expect("UTF-8 request");
    assert!(request_text.starts_with(
        "{\"protocol_id\":\"argus.product-observer\",\"protocol_version\":1,\"request_id\":"
    ));
    let request_value: Value = serde_json::from_slice(&request).expect("request JSON");
    assert_eq!(
        request_value["operation"]["kind"],
        "AllActiveLibraryMembership"
    );
    assert_eq!(
        request_value["operation"]["prior_game_ids"][0],
        prior_game_ids[0]
    );
    assert_eq!(request_value["remaining_budget_ms"], 5_000);
    let request_frame =
        frame_observer_message_v1_bounded(&request, request.len() + 4, &cancellation)
            .expect("complete request frame");
    assert_eq!(
        &request_frame[..4],
        &u32::try_from(request.len()).unwrap().to_be_bytes()
    );
    assert_eq!(&request_frame[4..], request);

    let cancel = serialize_observer_cancel_v1_bounded(
        request_ids[0],
        request_ids[1],
        request_ids[2],
        1_024,
        &cancellation,
    )
    .expect("complete cancel request");
    let cancel_value: Value = serde_json::from_slice(&cancel).expect("cancel JSON");
    assert_eq!(cancel_value["control"], "Cancel");
    assert_eq!(cancel_value["attempt_id"], request_ids[2]);

    let success = serialize_observer_success_response_v1_from_json_bounded(
        br#"{"state":"Ready"}"#,
        ObserverV1SuccessResponseMetadata {
            request_id: request_ids[0],
            connection_id: request_ids[1],
            attempt_id: request_ids[2],
            observer_started_elapsed_realtime_ms: 100,
            observer_finished_elapsed_realtime_ms: 101,
        },
        8_192,
        &cancellation,
    )
    .expect("complete success response");
    let success_value: Value = serde_json::from_slice(&success).expect("success JSON");
    assert_eq!(success_value["outcome"]["kind"], "CompleteSuccess");
    assert_eq!(success_value["outcome"]["result"]["state"], "Ready");
    assert_eq!(success_value["observer_started_elapsed_realtime_ms"], 100);

    let failure = serialize_observer_failure_response_v1_bounded(
        ObserverV1FailureResponseMetadata {
            request_id: request_ids[0],
            connection_id: request_ids[1],
            attempt_id: request_ids[2],
            code: ObserverV1FailureCode::NotReady,
            stage: ObserverV1FailureStage::Read,
            application_error: None,
        },
        8_192,
        &cancellation,
    )
    .expect("complete typed failure response");
    let failure_value: Value = serde_json::from_slice(&failure).expect("failure JSON");
    assert_eq!(failure_value["outcome"]["kind"], "Failure");
    assert_eq!(failure_value["outcome"]["code"], "NotReady");
    assert_eq!(failure_value["outcome"]["stage"], "Read");
    assert!(failure_value.get("result").is_none());
    assert!(
        failure_value
            .get("observer_started_elapsed_realtime_ms")
            .is_none()
    );
    let failure_frame =
        frame_observer_message_v1_bounded(&failure, failure.len() + 4, &cancellation)
            .expect("complete failure frame");
    assert_eq!(
        &failure_frame[..4],
        &u32::try_from(failure.len()).unwrap().to_be_bytes()
    );
    assert_eq!(&failure_frame[4..], failure);

    let framed = frame_observer_message_v1_bounded(&success, success.len() + 4, &cancellation)
        .expect("success frame at exact boundary");
    assert_eq!(
        &framed[..4],
        &u32::try_from(success.len()).unwrap().to_be_bytes()
    );
    assert_eq!(&framed[4..], success);
    assert!(frame_observer_message_v1_bounded(&success, success.len() + 3, &cancellation).is_err());
}

#[test]
fn cancellation_terminates_inside_each_measurement_phase_and_reuses_executor() {
    for phase in [
        ObserverMeasurementPhase::Sql,
        ObserverMeasurementPhase::Assembly,
        ObserverMeasurementPhase::Serialization,
    ] {
        let (_directory, executor, _) = fixture();
        let cancellation = ObserverCancellationHandle::with_measurement_cancel_phase(Some(phase));
        let monitor_cancellation = cancellation.clone();
        let monitor = std::thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(3);
            while !monitor_cancellation.measurement_phase_gate_waiting()
                && Instant::now() < deadline
            {
                std::thread::sleep(Duration::from_millis(1));
            }
            let entered_gate = monitor_cancellation.measurement_phase_gate_waiting();
            let cancel_recorded = monitor_cancellation
                .cancel()
                .expect("cancel request is accepted");
            (entered_gate, cancel_recorded)
        });

        let result = queries(executor.clone(), 4, 4).all_active_library_membership(
            context("cancel_in_measurement_phase"),
            &[],
            cancellation.clone(),
        );
        let (entered_gate, cancel_recorded) = monitor.join().expect("cancel monitor completes");
        assert!(entered_gate, "did not enter {phase:?} cancellation gate");
        assert!(
            cancel_recorded,
            "cancellation was not recorded in {phase:?}"
        );
        assert!(
            matches!(&result, Err(ObserverV1QueryError::Cancelled)),
            "unexpected {phase:?} cancellation result: {result:?}"
        );

        let failure = serialize_observer_failure_response_v1_bounded(
            ObserverV1FailureResponseMetadata {
                request_id: "00000000000000000000000000000001",
                connection_id: "00000000000000000000000000000002",
                attempt_id: "00000000000000000000000000000003",
                code: ObserverV1FailureCode::Cancelled,
                stage: ObserverV1FailureStage::Cancel,
                application_error: None,
            },
            2 * 1024 * 1024,
            &ObserverCancellationHandle::new(),
        )
        .expect("complete typed cancellation response");
        let failure_value: Value = serde_json::from_slice(&failure).expect("failure JSON");
        assert_eq!(failure_value["outcome"]["kind"], "Failure");
        assert_eq!(failure_value["outcome"]["code"], "Cancelled");
        assert_eq!(failure_value["outcome"]["stage"], "Cancel");
        let failure_frame = frame_observer_message_v1_bounded(
            &failure,
            failure.len() + 4,
            &ObserverCancellationHandle::new(),
        )
        .expect("complete cancellation failure frame");
        assert_eq!(
            &failure_frame[..4],
            &u32::try_from(failure.len()).unwrap().to_be_bytes()
        );
        assert_eq!(&failure_frame[4..], failure);

        let measurement = cancellation.measurement_snapshot();
        assert_eq!(measurement.cancellation_phase, Some(phase));
        let operation_started = measurement.operation_started_ns.expect("worker started");
        let cancel_initiated = measurement.cancel_initiated_ns.expect("cancel timestamp");
        let snapshot_released = measurement.snapshot_released_ns.unwrap_or_else(|| {
            panic!("snapshot release missing during {phase:?}: {measurement:?}")
        });
        let interrupt_retired = measurement.interrupt_retired_ns.expect("interrupt retired");
        let operation_terminated = measurement
            .operation_terminated_ns
            .expect("operation terminated");
        assert!(operation_started <= cancel_initiated);
        if phase == ObserverMeasurementPhase::Sql {
            assert!(cancel_initiated <= snapshot_released);
            assert!(cancel_initiated <= interrupt_retired);
        } else {
            assert!(snapshot_released <= cancel_initiated);
            assert!(interrupt_retired <= cancel_initiated);
        }
        assert!(snapshot_released <= operation_terminated);
        assert!(interrupt_retired <= operation_terminated);
        assert!(measurement.phase_gate_wait_ns.is_some());
        assert!(!measurement.phase_gate_timed_out);
        assert!(
            measurement.cancellation_completed_with_reuse(true),
            "cancellation completion was not recognized during {phase:?}: {measurement:?}"
        );

        let ordinary_query = ListGamesQuery::builder()
            .page_size(1)
            .build()
            .expect("valid ordinary membership query");
        let ordinary_rows = executor
            .with_unit_of_work(context("ordinary_reuse_after_cancel"), move |mut work| {
                let page = work
                    .logical_content()
                    .list_games_identity_revision_fenced(&ordinary_query, None)?;
                Ok(page.page().items().len())
            })
            .expect("ordinary library query runs after cancellation retirement");
        assert_eq!(ordinary_rows, 1);
    }
}

#[test]
fn cancellation_completion_requires_full_ordered_lifecycle_and_executor_reuse() {
    let complete = ObserverCancellationMeasurement {
        operation_started_ns: Some(10),
        cancel_initiated_ns: Some(20),
        cancellation_phase: Some(ObserverMeasurementPhase::Sql),
        snapshot_released_ns: Some(30),
        interrupt_retired_ns: Some(35),
        operation_terminated_ns: Some(40),
        phase_gate_wait_ns: Some(5),
        phase_gate_timed_out: false,
        result_json_serialization_ns: Some(2),
    };
    assert!(complete.cancellation_completed_with_reuse(true));
    assert!(!complete.cancellation_completed_with_reuse(false));

    let mut missing_cancellation_initiation = complete;
    missing_cancellation_initiation.cancel_initiated_ns = None;
    assert!(!missing_cancellation_initiation.cancellation_completed_with_reuse(true));

    let mut missing_operation_start = complete;
    missing_operation_start.operation_started_ns = None;
    assert!(!missing_operation_start.cancellation_completed_with_reuse(true));

    let mut natural_cancellation_without_phase_gate = complete;
    natural_cancellation_without_phase_gate.phase_gate_wait_ns = None;
    assert!(natural_cancellation_without_phase_gate.cancellation_completed_with_reuse(true));

    let mut missing_operation_termination = complete;
    missing_operation_termination.operation_terminated_ns = None;
    assert!(!missing_operation_termination.cancellation_completed_with_reuse(true));

    let mut missing_snapshot = complete;
    missing_snapshot.snapshot_released_ns = None;
    assert!(!missing_snapshot.cancellation_completed_with_reuse(true));

    let mut missing_interrupt_retirement = complete;
    missing_interrupt_retirement.interrupt_retired_ns = None;
    assert!(!missing_interrupt_retirement.cancellation_completed_with_reuse(true));

    let mut gate_timed_out = complete;
    gate_timed_out.phase_gate_timed_out = true;
    assert!(!gate_timed_out.cancellation_completed_with_reuse(true));

    let mut termination_before_release = complete;
    termination_before_release.operation_terminated_ns = Some(25);
    assert!(!termination_before_release.cancellation_completed_with_reuse(true));

    let mut snapshot_released_before_cancellation = complete;
    snapshot_released_before_cancellation.snapshot_released_ns = Some(15);
    assert!(!snapshot_released_before_cancellation.cancellation_completed_with_reuse(true));

    let mut missing_cancellation_phase = complete;
    missing_cancellation_phase.cancellation_phase = None;
    assert!(!missing_cancellation_phase.cancellation_completed_with_reuse(true));

    for phase in [
        ObserverMeasurementPhase::Assembly,
        ObserverMeasurementPhase::Serialization,
    ] {
        let mut non_sql_phase_complete = complete;
        non_sql_phase_complete.cancellation_phase = Some(phase);
        non_sql_phase_complete.snapshot_released_ns = Some(15);
        non_sql_phase_complete.interrupt_retired_ns = Some(15);
        assert!(non_sql_phase_complete.cancellation_completed_with_reuse(true));

        let mut natural_non_sql_phase = non_sql_phase_complete;
        natural_non_sql_phase.phase_gate_wait_ns = None;
        assert!(natural_non_sql_phase.cancellation_completed_with_reuse(true));

        let mut interrupt_retired_before_operation_start = non_sql_phase_complete;
        interrupt_retired_before_operation_start.interrupt_retired_ns = Some(9);
        assert!(!interrupt_retired_before_operation_start.cancellation_completed_with_reuse(true));

        let mut snapshot_released_after_cancellation = non_sql_phase_complete;
        snapshot_released_after_cancellation.snapshot_released_ns = Some(25);
        assert!(!snapshot_released_after_cancellation.cancellation_completed_with_reuse(true));

        let mut cancellation_after_termination = non_sql_phase_complete;
        cancellation_after_termination.cancel_initiated_ns = Some(20);
        cancellation_after_termination.operation_terminated_ns = Some(18);
        assert!(!cancellation_after_termination.cancellation_completed_with_reuse(true));
    }

    let mut interrupt_retired_before_cancellation = complete;
    interrupt_retired_before_cancellation.interrupt_retired_ns = Some(15);
    assert!(!interrupt_retired_before_cancellation.cancellation_completed_with_reuse(true));

    let mut terminated_before_interrupt_retirement = complete;
    terminated_before_interrupt_retirement.interrupt_retired_ns = Some(45);
    assert!(!terminated_before_interrupt_retirement.cancellation_completed_with_reuse(true));
}

#[test]
fn cancellation_before_executor_admission_records_completion_and_allows_reuse() {
    let (_directory, executor, _) = fixture();
    let cancellation = ObserverCancellationHandle::new();
    assert!(cancellation.cancel().expect("queued cancel is accepted"));

    let result = queries(executor.clone(), 4, 4).all_active_library_membership(
        context("cancel_before_executor_admission"),
        &[],
        cancellation.clone(),
    );
    assert!(matches!(result, Err(ObserverV1QueryError::Cancelled)));

    let measurement = cancellation.measurement_snapshot();
    let cancel_initiated = measurement.cancel_initiated_ns.expect("cancel timestamp");
    let operation_terminated = measurement
        .operation_terminated_ns
        .expect("cancelled operation termination");
    assert!(measurement.operation_started_ns.is_none());
    assert!(measurement.snapshot_released_ns.is_none());
    assert!(measurement.interrupt_retired_ns.is_none());
    assert!(cancel_initiated <= operation_terminated);

    let ordinary_query = ListGamesQuery::builder()
        .page_size(1)
        .build()
        .expect("valid ordinary membership query");
    let ordinary_rows = executor
        .with_unit_of_work(
            context("reuse_after_pre_admission_cancel"),
            move |mut work| {
                let page = work
                    .logical_content()
                    .list_games_identity_revision_fenced(&ordinary_query, None)?;
                Ok(page.page().items().len())
            },
        )
        .expect("ordinary query runs after pre-admission cancellation");
    assert_eq!(ordinary_rows, 1);
}

#[test]
fn ordinary_executor_work_runs_while_measurement_query_holds_sql_phase() {
    let (_directory, executor, _) = fixture();
    let cancellation = ObserverCancellationHandle::with_measurement_cancel_phase(Some(
        ObserverMeasurementPhase::Sql,
    ));
    let query_cancellation = cancellation.clone();
    let query_executor = executor.clone();
    let observer_query = std::thread::spawn(move || {
        queries(query_executor, 4, 4).all_active_library_membership(
            context("membership_with_executor_contention"),
            &[],
            query_cancellation,
        )
    });

    let wait_deadline = Instant::now() + Duration::from_secs(5);
    while !cancellation.measurement_phase_gate_waiting() && Instant::now() < wait_deadline {
        std::thread::sleep(Duration::from_millis(1));
    }
    if !cancellation.measurement_phase_gate_waiting() {
        cancellation.release_measurement_phase_gate();
        let _ = observer_query.join();
        panic!("observer query did not reach the SQL phase gate");
    }

    let probe_accepted = Arc::new(AtomicBool::new(false));
    let accepted_signal = Arc::clone(&probe_accepted);
    let probe_executor = executor.clone();
    let ordinary_probe = std::thread::spawn(move || {
        let ordinary_query = ListGamesQuery::builder()
            .page_size(1)
            .build()
            .expect("valid ordinary membership query");
        probe_executor.with_unit_of_work_for_measurement(
            context("ordinary_query_during_observer_sql"),
            move |mut work| {
                let page = work
                    .logical_content()
                    .list_games_identity_revision_fenced(&ordinary_query, None)?;
                Ok(page.page().items().len())
            },
            accepted_signal,
        )
    });
    let queue_deadline = Instant::now() + Duration::from_secs(5);
    while !probe_accepted.load(Ordering::Acquire) && Instant::now() < queue_deadline {
        std::thread::sleep(Duration::from_millis(1));
    }
    let overlapped =
        cancellation.measurement_phase_gate_waiting() && probe_accepted.load(Ordering::Acquire);
    cancellation.release_measurement_phase_gate();

    let ordinary_rows = ordinary_probe
        .join()
        .expect("ordinary query thread completes")
        .expect("ordinary query runs on the shared executor");

    let observer_result = observer_query
        .join()
        .expect("observer query thread completes");
    assert!(
        overlapped,
        "ordinary query was not queued during the SQL phase"
    );
    assert!(
        observer_result.is_ok(),
        "observer query completes after probe"
    );
    assert_eq!(ordinary_rows, 1);
    let measurement = cancellation.measurement_snapshot();
    assert!(measurement.phase_gate_wait_ns.is_some());
    assert!(!measurement.phase_gate_timed_out);
}

#[test]
fn measurement_phase_gate_does_not_consume_caller_useful_work_deadline() {
    let (_directory, executor, _) = fixture();
    let cancellation = ObserverCancellationHandle::with_measurement_cancel_phase(Some(
        ObserverMeasurementPhase::Sql,
    ));
    let query_cancellation = cancellation.clone();
    let query_executor = executor.clone();
    let observer_query = std::thread::spawn(move || {
        queries(query_executor, 4, 4).all_active_library_membership(
            context("membership_with_extended_phase_gate"),
            &[],
            query_cancellation,
        )
    });

    let wait_deadline = Instant::now() + Duration::from_secs(5);
    while !cancellation.measurement_phase_gate_waiting() && Instant::now() < wait_deadline {
        std::thread::sleep(Duration::from_millis(1));
    }
    if !cancellation.measurement_phase_gate_waiting() {
        cancellation.release_measurement_phase_gate();
        let _ = observer_query.join();
        panic!("observer query did not reach the SQL phase gate");
    }

    // Hold the test-only phase gate beyond the 150 ms useful-work budget.
    std::thread::sleep(Duration::from_millis(200));
    cancellation.release_measurement_phase_gate();

    let observer_result = observer_query
        .join()
        .expect("observer query thread completes");
    assert!(
        observer_result.is_ok(),
        "the caller must retain the useful-work window after phase coordination"
    );
    let measurement = cancellation.measurement_snapshot();
    assert!(measurement.phase_gate_wait_ns.unwrap_or_default() >= 150_000_000);
    assert!(!measurement.phase_gate_timed_out);
}

#[test]
fn membership_resource_limits_admit_exact_and_reject_one_byte_below() {
    let (_directory, executor, _) = fixture();
    let limits = ObserverV1ResourceLimits::new(2 * 1024 * 1024, 4, 4, 64, 1);
    let baseline = SqliteObserverV1Queries::new(executor.clone(), limits)
        .all_active_library_membership(
            context("resource_boundary_baseline"),
            &[],
            ObserverCancellationHandle::default(),
        )
        .expect("fixture membership succeeds under the candidate envelope");
    let estimate = take_observer_measurement_resource_estimate()
        .expect("measurement build publishes the same-snapshot admission estimate");
    assert!(estimate.response_bytes > 1);
    assert!(estimate.accounted_allocation_bytes > 1);
    assert!(baseline.len() <= estimate.response_bytes);

    for (name, response_limit, expected_success) in [
        ("below", estimate.response_bytes - 1, false),
        ("at", estimate.response_bytes, true),
        ("above", estimate.response_bytes + 1, true),
    ] {
        let result = SqliteObserverV1Queries::new(
            executor.clone(),
            limits.with_measurement_response_limit(response_limit),
        )
        .all_active_library_membership(
            context(&format!("response_boundary_{name}")),
            &[],
            ObserverCancellationHandle::default(),
        );
        assert_eq!(
            result.is_ok(),
            expected_success,
            "response boundary {name} returns the expected complete outcome"
        );
        if !expected_success {
            assert!(matches!(
                result,
                Err(ObserverV1QueryError::ResourceLimitExceeded)
            ));
        }
    }

    for (name, allocation_limit, expected_success) in [
        ("below", estimate.accounted_allocation_bytes - 1, false),
        ("at", estimate.accounted_allocation_bytes, true),
        ("above", estimate.accounted_allocation_bytes + 1, true),
    ] {
        let result = SqliteObserverV1Queries::new(
            executor.clone(),
            limits.with_measurement_allocation_limit(allocation_limit),
        )
        .all_active_library_membership(
            context(&format!("allocation_boundary_{name}")),
            &[],
            ObserverCancellationHandle::default(),
        );
        assert_eq!(
            result.is_ok(),
            expected_success,
            "allocation boundary {name} returns the expected complete outcome"
        );
        if !expected_success {
            assert!(matches!(
                result,
                Err(ObserverV1QueryError::ResourceLimitExceeded)
            ));
        }
    }
}

#[test]
fn scoped_history_snapshot_hook_can_sample_wal_state_before_release() {
    let (_directory, executor, _) = fixture();
    let limits = ObserverV1ResourceLimits::new(2 * 1024 * 1024, 512, 4, 64, 1);
    let queries = SqliteObserverV1Queries::new(executor.clone(), limits);
    let settings_queries = SqliteAppearanceSettingsQueries::new(executor.clone());
    let original = settings_queries
        .get(&context("wal_probe_original_settings"))
        .expect("original setting is readable");
    let before = executor
        .observer_measurement_wal_checkpoint(context("wal_checkpoint_before_snapshot"))
        .expect("pre-snapshot passive checkpoint probe succeeds");
    let during = Arc::new(Mutex::new(None::<ObserverMeasurementWalCheckpoint>));
    let hook_executor = executor.clone();
    let hook_context = context("wal_checkpoint_during_scoped_snapshot");
    let hook_during = Arc::clone(&during);
    let hook_original = original;
    let hook_expected = original;
    let body = queries
        .retained_library_refresh_history_with_snapshot_hook(
            context("wal_snapshot_hook"),
            || Some(100),
            || Some(110),
            ObserverCancellationHandle::default(),
            move || {
                for mode in [ThemeMode::Light, ThemeMode::Dark, ThemeMode::Light] {
                    let requested = AppearanceSettings::new(mode);
                    let expected = requested;
                    hook_executor
                        .with_unit_of_work(hook_context.clone(), move |mut work| {
                            {
                                let mut repository = work.appearance_settings();
                                repository.save(&requested)?;
                            }
                            work.commit()
                        })
                        .expect("ordinary settings write commits while snapshot is held");
                    assert_eq!(
                        SqliteAppearanceSettingsQueries::new(hook_executor.clone())
                            .get(&context("wal_probe_verify_write"))
                            .expect("ordinary settings write is readable"),
                        expected
                    );
                }
                let state = hook_executor
                    .observer_measurement_wal_checkpoint(hook_context.clone())
                    .expect("passive checkpoint probe runs while the read snapshot is held");
                *hook_during.lock().expect("WAL sample lock") = Some(state);
                hook_executor
                    .with_unit_of_work(hook_context.clone(), move |mut work| {
                        {
                            let mut repository = work.appearance_settings();
                            repository.save(&hook_original)?;
                        }
                        work.commit()
                    })
                    .expect("original setting is restored while snapshot is held");
                assert_eq!(
                    SqliteAppearanceSettingsQueries::new(hook_executor.clone())
                        .get(&context("wal_probe_verify_restore"))
                        .expect("restored setting is readable"),
                    hook_expected
                );
            },
        )
        .expect("retained history completes and disposes its scoped snapshot");
    assert!(!body.is_empty());
    let held = during
        .lock()
        .expect("WAL sample lock")
        .expect("held checkpoint sample exists");
    assert_eq!(before.busy, 0);
    assert_eq!(before.log_frames, before.checkpointed_frames);
    assert!(
        held.log_frames > held.checkpointed_frames,
        "passive checkpoint is limited by the held read snapshot: before={before:?}, held={held:?}"
    );
    assert_eq!(
        SqliteAppearanceSettingsQueries::new(executor.clone())
            .get(&context("wal_probe_final_settings"))
            .expect("restored setting remains readable"),
        original
    );

    let after = executor
        .observer_measurement_wal_checkpoint(context("wal_checkpoint_after_snapshot"))
        .expect("checkpoint progress can be inspected after snapshot release");
    assert_eq!(after.busy, 0);
    assert_eq!(after.log_frames, after.checkpointed_frames);
    assert!(
        after.checkpointed_frames > held.checkpointed_frames,
        "checkpoint frame evidence: before={before:?}, held={held:?}, after={after:?}"
    );
    assert!(after.wal_file_bytes.is_some());
}

#[test]
fn retained_history_snapshot_cancellation_releases_reader_and_executor() {
    let (_directory, executor, _) = fixture();
    let cancellation = ObserverCancellationHandle::with_measurement_cancel_phase(Some(
        ObserverMeasurementPhase::Assembly,
    ));
    let query_cancellation = cancellation.clone();
    let query_executor = executor.clone();
    let reader = std::thread::spawn(move || {
        queries(query_executor, 4, 4).retained_library_refresh_history_with_clocks(
            context("history_snapshot_cancellation"),
            || Some(100),
            || Some(110),
            query_cancellation,
        )
    });

    let gate_deadline = Instant::now() + Duration::from_secs(5);
    while !cancellation.measurement_phase_gate_waiting() && Instant::now() < gate_deadline {
        std::thread::sleep(Duration::from_millis(1));
    }
    assert!(cancellation.measurement_phase_gate_waiting());
    cancellation
        .cancel()
        .expect("snapshot cancellation is dispatched");
    assert!(matches!(
        reader.join().expect("history reader thread joins"),
        Err(ObserverV1QueryError::Cancelled)
    ));
    let measurements = cancellation.measurement_snapshot();
    assert!(measurements.snapshot_released_ns.is_some());
    assert!(measurements.interrupt_retired_ns.is_some());
    assert!(measurements.operation_terminated_ns.is_some());
    let (Some(cancelled), Some(interrupt_retired), Some(snapshot_released), Some(terminated)) = (
        measurements.cancel_initiated_ns,
        measurements.interrupt_retired_ns,
        measurements.snapshot_released_ns,
        measurements.operation_terminated_ns,
    ) else {
        panic!("snapshot cancellation cleanup milestones are complete: {measurements:?}");
    };
    assert!(cancelled <= interrupt_retired);
    assert!(interrupt_retired <= snapshot_released);
    assert!(snapshot_released <= terminated);

    let ordinary_query = ListGamesQuery::builder()
        .page_size(1)
        .build()
        .expect("bounded ordinary query");
    let ordinary_count = executor
        .with_unit_of_work(
            context("history_snapshot_executor_reuse"),
            move |mut work| {
                let page = work
                    .logical_content()
                    .list_games_identity_revision_fenced(&ordinary_query, None)?;
                Ok(page.page().items().len())
            },
        )
        .expect("ordinary executor reuse succeeds after reader cancellation");
    assert_eq!(ordinary_count, 1);
    executor
        .shutdown()
        .expect("runtime database executor shuts down after reader retirement");
}

#[test]
fn ordinary_executor_work_completes_while_membership_assembly_is_paused() {
    let (_directory, executor, _) = fixture();
    let cancellation = ObserverCancellationHandle::with_measurement_cancel_phase(Some(
        ObserverMeasurementPhase::Assembly,
    ));
    let query_cancellation = cancellation.clone();
    let query_executor = executor.clone();
    let observer_query = std::thread::spawn(move || {
        queries(query_executor, 4, 4).all_active_library_membership(
            context("membership_with_assembly_contention"),
            &[],
            query_cancellation,
        )
    });

    let wait_deadline = Instant::now() + Duration::from_secs(5);
    while !cancellation.measurement_phase_gate_waiting() && Instant::now() < wait_deadline {
        std::thread::sleep(Duration::from_millis(1));
    }
    let assembly_gate_reached = cancellation.measurement_phase_gate_waiting();

    let (ordinary_sender, ordinary_receiver) = std::sync::mpsc::channel();
    let ordinary_executor = executor.clone();
    let ordinary_query = std::thread::spawn(move || {
        let ordinary_query = ListGamesQuery::builder()
            .page_size(1)
            .build()
            .expect("valid ordinary membership query");
        let result = ordinary_executor.with_unit_of_work_for_measurement(
            context("ordinary_query_during_observer_assembly"),
            move |mut work| {
                let page = work
                    .logical_content()
                    .list_games_identity_revision_fenced(&ordinary_query, None)?;
                Ok(page.page().items().len())
            },
            Arc::new(AtomicBool::new(false)),
        );
        let _ = ordinary_sender.send(result.is_ok());
        result
    });
    let ordinary_completed_before_release = ordinary_receiver
        .recv_timeout(Duration::from_millis(250))
        .unwrap_or(false);

    cancellation.release_measurement_phase_gate();
    let ordinary_result = ordinary_query
        .join()
        .expect("ordinary query thread completes");
    let observer_result = observer_query
        .join()
        .expect("observer query thread completes");

    assert!(
        assembly_gate_reached,
        "observer query reaches assembly gate"
    );
    assert!(
        ordinary_completed_before_release,
        "ordinary query completes while observer assembly is paused"
    );
    assert!(ordinary_result.is_ok());
    assert!(observer_result.is_ok());
}

#[test]
fn operation_duration_excludes_only_measured_phase_gate_wait() {
    let gated = ObserverCancellationMeasurement {
        operation_started_ns: Some(100),
        operation_terminated_ns: Some(900),
        phase_gate_wait_ns: Some(250),
        ..ObserverCancellationMeasurement::default()
    };
    assert_eq!(
        Some(550),
        gated.operation_duration_excluding_phase_gate_ns()
    );

    let ungated = ObserverCancellationMeasurement {
        phase_gate_wait_ns: None,
        ..gated
    };
    assert_eq!(
        Some(800),
        ungated.operation_duration_excluding_phase_gate_ns()
    );

    let inconsistent = ObserverCancellationMeasurement {
        phase_gate_wait_ns: Some(801),
        ..gated
    };
    assert_eq!(
        None,
        inconsistent.operation_duration_excluding_phase_gate_ns()
    );
}
