#![cfg(feature = "test-support")]

use argus_application::{
    ApplicationPortError, OperationContext, OperationName, PersistenceError, SubsystemName,
    TraceId, UnitOfWorkFactory,
};
use argus_infrastructure::sqlite::{
    Migration, MigrationRegistry, ObserverCancellationHandle, SqliteDatabaseExecutor,
    SqliteExecutorError,
};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Barrier, mpsc};
use std::thread;
use std::time::{Duration, Instant};
use tempfile::tempdir;

#[path = "common/mod.rs"]
mod migration_test_support;

const TEST_WAIT_TIMEOUT: Duration = Duration::from_secs(2);

fn context() -> OperationContext {
    OperationContext::new(
        TraceId::try_from(1).expect("non-zero trace"),
        SubsystemName::try_from("test").expect("valid subsystem"),
        OperationName::try_from("sqlite").expect("valid operation"),
    )
}

#[cfg(feature = "test-support")]
fn wait_for_admitted(executor: &SqliteDatabaseExecutor, expected: usize) {
    assert!(
        executor.wait_for_admitted_for_tests(expected, TEST_WAIT_TIMEOUT),
        "timed out waiting for {expected} admitted work items"
    );
}

#[cfg(feature = "test-support")]
fn wait_for_attempted(executor: &SqliteDatabaseExecutor, expected: usize) {
    assert!(
        executor.wait_for_attempted_for_tests(expected, TEST_WAIT_TIMEOUT),
        "timed out waiting for {expected} attempted work items"
    );
}

#[cfg(feature = "test-support")]
fn wait_for_admission_closed(executor: &SqliteDatabaseExecutor) {
    assert!(
        executor.wait_for_admission_closed_for_tests(TEST_WAIT_TIMEOUT),
        "timed out waiting for shutdown admission closure"
    );
}

#[test]
fn fresh_database_configures_pragmas_and_seeds_one_system_row() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("argus.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");

    let values = executor
        .with_connection_for_tests(context(), |connection| {
            Ok::<_, _>((
                connection.scalar_i64("PRAGMA foreign_keys")?,
                connection.scalar_text("PRAGMA journal_mode")?,
                connection.scalar_i64("PRAGMA busy_timeout")?,
                connection.scalar_i64("SELECT COUNT(*) FROM appearance_settings")?,
                connection.scalar_text(
                    "SELECT theme_mode FROM appearance_settings WHERE singleton_key = 1",
                )?,
            ))
        })
        .expect("query configured database");

    assert_eq!(values.0, 1);
    assert_eq!(values.1.to_ascii_lowercase(), "wal");
    assert_eq!(values.2, 5_000);
    assert_eq!(values.3, 1);
    assert_eq!(values.4, "system");
    executor.shutdown().expect("shutdown");
}

#[test]
fn reopening_current_database_preserves_migration_and_default() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("argus.sqlite3");
    let first = SqliteDatabaseExecutor::open(&path).expect("first open");
    first
        .with_connection_for_tests(context(), |connection| {
            connection.execute(
                "UPDATE appearance_settings SET theme_mode = 'dark' WHERE singleton_key = 1",
            )
        })
        .expect("update setting");
    first.shutdown().expect("first shutdown");

    let second = SqliteDatabaseExecutor::open(&path).expect("second open");
    let values = second
        .with_connection_for_tests(context(), |connection| {
            Ok::<_, _>((
                connection.scalar_i64("SELECT COUNT(*) FROM schema_migrations")?,
                connection.scalar_i64("SELECT COUNT(*) FROM appearance_settings")?,
                connection.scalar_text(
                    "SELECT theme_mode FROM appearance_settings WHERE singleton_key = 1",
                )?,
            ))
        })
        .expect("query reopened database");
    assert_eq!(values, (22, 1, "dark".to_owned()));
    second.shutdown().expect("second shutdown");
}

#[test]
fn production_open_rejects_schema_1_through_7_while_custom_registries_keep_their_own_floor() {
    let directory = tempdir().expect("temporary directory");

    for version in 1..=7 {
        let path = directory
            .path()
            .join(format!("schema-floor-v{version}.sqlite3"));
        let legacy = SqliteDatabaseExecutor::open_with_registry(
            &path,
            migration_test_support::registry_through(version),
        )
        .expect("legacy database");
        legacy
            .with_connection_for_tests(context(), |connection| {
                connection.execute(
                    "UPDATE appearance_settings SET theme_mode = 'dark' WHERE singleton_key = 1",
                )?;
                Ok::<_, argus_infrastructure::sqlite::SqliteOperationError>(())
            })
            .expect("seed legacy row");
        legacy.shutdown().expect("legacy shutdown");

        assert!(
            matches!(
                SqliteDatabaseExecutor::open(&path),
                Err(SqliteExecutorError::IncompatibleSchema)
            ),
            "production open should reject schema version {version}"
        );

        let rejected_state = rusqlite::Connection::open(&path).expect("reopen rejected database");
        assert_eq!(
            rejected_state
                .query_row("SELECT COUNT(*) FROM schema_migrations", [], |row| {
                    row.get::<_, i64>(0)
                })
                .expect("legacy history count"),
            version as i64
        );
        assert_eq!(
            rejected_state
                .query_row("SELECT MAX(version) FROM schema_migrations", [], |row| {
                    row.get::<_, i64>(0)
                })
                .expect("legacy max version"),
            version as i64
        );
        assert!(
            !rejected_state
                .query_row(
                    "SELECT EXISTS(
                        SELECT 1 FROM sqlite_master
                        WHERE type = 'table' AND name = 'game_content'
                    )",
                    [],
                    |row| row.get::<_, bool>(0),
                )
                .expect("schema 8 table should not exist")
        );
        assert_eq!(
            rejected_state
                .query_row(
                    "SELECT theme_mode FROM appearance_settings WHERE singleton_key = 1",
                    [],
                    |row| row.get::<_, String>(0),
                )
                .expect("preserved theme mode"),
            "dark"
        );
        drop(rejected_state);

        let custom = SqliteDatabaseExecutor::open_with_registry(
            &path,
            migration_test_support::registry_through(version),
        )
        .expect("custom registry should still accept legacy schema");
        assert_eq!(custom.migration_summary().current_version, version as u32);
        assert_eq!(custom.migration_summary().applied_count, 0);
        custom.shutdown().expect("custom shutdown");
    }
}

#[test]
fn production_open_migrates_schema_8_and_preserves_existing_rows() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("schema-8.sqlite3");
    let schema_8 = SqliteDatabaseExecutor::open_with_registry(
        &path,
        migration_test_support::registry_through(8),
    )
    .expect("schema 8 database");
    schema_8
        .with_connection_for_tests(context(), |connection| {
            connection.execute(
                "UPDATE appearance_settings SET theme_mode = 'dark' WHERE singleton_key = 1",
            )?;
            connection.execute_batch(
                "
                INSERT INTO game_content
                    (game_content_id, platform_id, content_type, presence_state,
                     identification_state, grouping_revision, created_at, updated_at)
                VALUES ('content-schema-8', 'nintendo.gb', 'CartridgeImage', 'available',
                        'identified', 1, '1', '1');
                INSERT INTO game
                    (game_id, platform_id, lifecycle_state, grouping_revision, fallback_title,
                     fallback_title_provenance, hydration_state, created_at, updated_at)
                VALUES ('game-schema-8', 'nintendo.gb', 'active', 1, 'Schema 8 Fixture',
                        'local_fallback', 'hydrated', '1', '1');
                INSERT INTO game_library_row
                    (game_id, display_title, display_title_provenance, platform_id,
                     hydration_state, availability_state, content_count, source_count, updated_at)
                VALUES ('game-schema-8', 'Schema 8 Fixture', 'local_fallback', 'nintendo.gb',
                        'hydrated', 'available', 1, 1, '1');
                ",
            )?;
            Ok::<_, argus_infrastructure::sqlite::SqliteOperationError>(())
        })
        .expect("seed schema 8 rows");
    schema_8.shutdown().expect("schema 8 shutdown");

    let current = SqliteDatabaseExecutor::open(&path).expect("schema 8 upgrade");
    assert_eq!(current.migration_summary().current_version, 22);
    assert_eq!(current.migration_summary().applied_count, 14);
    current
        .with_connection_for_tests(context(), |connection| {
            Ok::<_, argus_infrastructure::sqlite::SqliteOperationError>((
                connection.scalar_text(
                    "SELECT theme_mode FROM appearance_settings WHERE singleton_key = 1",
                )?,
                connection.scalar_i64(
                    "SELECT COUNT(*) FROM game_content WHERE game_content_id = 'content-schema-8'",
                )?,
                connection.scalar_i64(
                    "SELECT COUNT(*) FROM game_library_row WHERE game_id = 'game-schema-8'",
                )?,
            ))
        })
        .map(|values| {
            assert_eq!(values.0, "dark");
            assert_eq!(values.1, 1);
            assert_eq!(values.2, 1);
        })
        .expect("verify schema 8 preservation");
    current.shutdown().expect("current shutdown");
}

#[test]
fn custom_registry_can_opt_into_an_explicit_compatibility_floor() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("custom-floor.sqlite3");
    let legacy = SqliteDatabaseExecutor::open_with_registry(
        &path,
        migration_test_support::registry_through(1),
    )
    .expect("schema 1 database");
    legacy.shutdown().expect("legacy shutdown");

    let explicit_floor =
        migration_test_support::registry_through(8).with_minimum_compatible_version(2);
    assert!(matches!(
        SqliteDatabaseExecutor::open_with_registry(&path, explicit_floor),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));

    let unchanged = rusqlite::Connection::open(&path).expect("reopen rejected database");
    assert_eq!(
        unchanged
            .query_row("SELECT COUNT(*) FROM schema_migrations", [], |row| {
                row.get::<_, i64>(0)
            })
            .expect("history count"),
        1
    );
}

#[test]
fn custom_registry_rejects_floor_above_final_migration() {
    let result = std::panic::catch_unwind(|| {
        migration_test_support::registry_through(1).with_minimum_compatible_version(2);
    });

    assert!(
        result.is_err(),
        "a compatibility floor above the registry's final migration must be rejected"
    );
}

#[test]
fn serialized_work_runs_on_one_worker_and_reentrant_submission_is_rejected() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("argus.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    let executor_for_callback = executor.clone();
    let expected_trace = context().trace_id();
    let nested = executor
        .with_connection_for_tests(context(), move |connection| {
            assert_eq!(connection.operation_context().trace_id(), expected_trace);
            executor_for_callback
                .with_connection_for_tests(context(), |_connection| Ok::<_, _>(()))
                .expect_err("worker re-entry must be rejected");
            assert_eq!(
                executor_for_callback.shutdown(),
                Err(SqliteExecutorError::ReentrantSubmission)
            );
            Ok::<_, _>(thread::current().id())
        })
        .expect("outer work");
    let later = executor
        .with_connection_for_tests(context(), |_connection| Ok::<_, _>(thread::current().id()))
        .expect("later work");
    assert_eq!(nested, later);
    executor.shutdown().expect("shutdown");
}

#[test]
fn nested_top_level_unit_of_work_is_rejected() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("nested-uow.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    let nested_executor = executor.clone();
    executor
        .with_unit_of_work(context(), move |_work| {
            assert_eq!(
                nested_executor
                    .with_unit_of_work(context(), |_nested| { Ok::<_, ApplicationPortError>(()) }),
                Err(SqliteExecutorError::ReentrantSubmission)
            );
            Ok::<_, ApplicationPortError>(())
        })
        .expect("outer unit of work");
    executor.shutdown().expect("shutdown");
}

#[test]
fn panic_poison_and_shutdown_reject_later_work() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("argus.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    let panic_result = executor
        .with_connection_for_tests(context(), |_connection| -> Result<(), _> {
            panic!("test callback panic")
        });
    assert_eq!(panic_result, Err(SqliteExecutorError::Poisoned));
    assert_eq!(
        executor.with_connection_for_tests(context(), |_connection| Ok::<_, _>(())),
        Err(SqliteExecutorError::Poisoned)
    );
    executor.shutdown().expect("poisoned shutdown");
    assert_eq!(
        executor.with_connection_for_tests(context(), |_connection| Ok::<_, _>(())),
        Err(SqliteExecutorError::Poisoned)
    );
}

#[test]
fn queued_work_receives_stable_poison_result_after_worker_panic() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("queued-poison.sqlite3");
    let executor = SqliteDatabaseExecutor::open_with_capacity(&path, 1).expect("open database");
    let release = Arc::new(Barrier::new(2));
    let (first_started_sender, first_started_receiver) = mpsc::channel();
    let first = executor.clone();
    let release_first = release.clone();
    let first_thread = thread::spawn(move || {
        first.with_connection_for_tests::<(), _>(context(), move |_connection| {
            first_started_sender.send(()).expect("first started");
            release_first.wait();
            panic!("poison worker")
        })
    });
    first_started_receiver
        .recv()
        .expect("first callback started");

    let (second_started_sender, second_started_receiver) = mpsc::channel();
    let callback_ran = Arc::new(AtomicBool::new(false));
    let callback_ran_for_second = callback_ran.clone();
    let second = executor.clone();
    let second_thread = thread::spawn(move || {
        second_started_sender.send(()).expect("second submitted");
        second.with_connection_for_tests(context(), move |_connection| {
            callback_ran_for_second.store(true, Ordering::Release);
            Ok::<_, _>(())
        })
    });
    second_started_receiver
        .recv()
        .expect("second caller started");
    release.wait();

    assert_eq!(
        first_thread.join().expect("first caller"),
        Err(SqliteExecutorError::Poisoned)
    );
    assert_eq!(
        second_thread.join().expect("second caller"),
        Err(SqliteExecutorError::Poisoned)
    );
    assert!(!callback_ran.load(Ordering::Acquire));
    executor.shutdown().expect("poisoned shutdown");
}

#[test]
fn pending_migrations_are_atomic_when_a_later_migration_fails() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("atomic.sqlite3");
    let registry = MigrationRegistry::new(vec![
        Migration::sql(1, "first", b"CREATE TABLE first (id INTEGER PRIMARY KEY);"),
        Migration::sql(2, "fails", b"CREATE TABLE first (id INTEGER PRIMARY KEY);"),
    ])
    .expect("valid registry");
    let error = match SqliteDatabaseExecutor::open_with_registry(&path, registry) {
        Ok(executor) => {
            let _ = executor.shutdown();
            panic!("duplicate table unexpectedly opened")
        }
        Err(error) => error,
    };
    assert!(matches!(error, SqliteExecutorError::MigrationFailed { .. }));

    let check = rusqlite::Connection::open(&path).expect("reopen failed database");
    assert!(
        check
            .prepare("SELECT 1 FROM sqlite_master WHERE type='table' AND name='first'")
            .expect("prepare")
            .query([])
            .expect("query")
            .next()
            .expect("row result")
            .is_none()
    );
}

#[cfg(feature = "test-support")]
#[test]
fn bounded_queue_uses_blocking_backpressure_and_drains_in_order() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("queue.sqlite3");
    let executor = SqliteDatabaseExecutor::open_with_capacity(&path, 1).expect("open database");
    let release = Arc::new(Barrier::new(2));
    let (started_sender, started_receiver) = mpsc::channel();
    let order = Arc::new(std::sync::Mutex::new(Vec::new()));
    let first = executor.clone();
    let release_first = release.clone();
    let order_first = order.clone();
    let first_thread = thread::spawn(move || {
        first.with_connection_for_tests(context(), move |_connection| {
            started_sender.send(()).expect("started receiver");
            release_first.wait();
            order_first.lock().expect("order lock").push(1_u8);
            Ok::<_, _>(())
        })
    });
    started_receiver.recv().expect("first callback started");
    wait_for_admitted(&executor, 1);

    let second_finished = Arc::new(AtomicBool::new(false));
    let third_finished = Arc::new(AtomicBool::new(false));
    let second = executor.clone();
    let second_finished_flag = second_finished.clone();
    let order_second = order.clone();
    let second_thread = thread::spawn(move || {
        let result = second.with_connection_for_tests(context(), move |_connection| {
            order_second.lock().expect("order lock").push(2_u8);
            Ok::<_, _>(2_u8)
        });
        second_finished_flag.store(true, Ordering::Release);
        result
    });
    wait_for_admitted(&executor, 2);

    let (third_started_sender, third_started_receiver) = mpsc::channel();
    let third = executor.clone();
    let third_finished_flag = third_finished.clone();
    let order_third = order.clone();
    let third_thread = thread::spawn(move || {
        third_started_sender.send(()).expect("third caller started");
        let result = third.with_connection_for_tests(context(), move |_connection| {
            order_third.lock().expect("order lock").push(3_u8);
            Ok::<_, _>(3_u8)
        });
        third_finished_flag.store(true, Ordering::Release);
        result
    });
    third_started_receiver.recv().expect("third caller started");
    wait_for_attempted(&executor, 3);
    assert!(!second_finished.load(Ordering::Acquire));
    assert!(!third_finished.load(Ordering::Acquire));

    release.wait();
    first_thread
        .join()
        .expect("first caller")
        .expect("first work");
    assert_eq!(
        second_thread
            .join()
            .expect("second caller")
            .expect("second work"),
        2
    );
    assert_eq!(
        third_thread
            .join()
            .expect("third caller")
            .expect("third work"),
        3
    );
    assert_eq!(*order.lock().expect("order lock"), vec![1, 2, 3]);
    executor.shutdown().expect("shutdown");
}

#[cfg(feature = "test-support")]
#[test]
fn observer_cancellation_interrupts_only_its_query() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("observer-cancellation.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    let cancellation = ObserverCancellationHandle::new();
    let progress_entered = Arc::new(Barrier::new(2));
    let release_progress = Arc::new(Barrier::new(2));
    let progress_hook_once = Arc::new(AtomicBool::new(false));
    let hook_entered = progress_entered.clone();
    let hook_release = release_progress.clone();
    let hook_once = progress_hook_once.clone();
    cancellation.with_progress_hook_for_tests(move || {
        if !hook_once.swap(true, Ordering::AcqRel) {
            hook_entered.wait();
            hook_release.wait();
        }
    });
    let query_executor = executor.clone();
    let query_cancellation = cancellation.clone();
    let (started_sender, started_receiver) = mpsc::channel();
    let (result_sender, result_receiver) = mpsc::channel();
    let query_thread = thread::spawn(move || {
        let result = query_executor.with_observer_connection_for_tests(
            context(),
            query_cancellation,
            move |connection| {
                started_sender.send(()).expect("query start receiver");
                connection.scalar_i64(
                    "WITH RECURSIVE numbers(value) AS (
                         VALUES(0)
                         UNION ALL
                         SELECT value + 1 FROM numbers WHERE value < 1000000
                     )
                     SELECT sum(value) FROM numbers",
                )
            },
        );
        result_sender.send(result).expect("query result receiver");
    });

    started_receiver
        .recv_timeout(TEST_WAIT_TIMEOUT)
        .expect("observer query started");
    progress_entered.wait();
    let cancel_started = Instant::now();
    assert!(cancellation.cancel().expect("cancel running query"));
    release_progress.wait();
    assert_eq!(
        result_receiver
            .recv_timeout(TEST_WAIT_TIMEOUT)
            .expect("cancelled query completed"),
        Err(SqliteExecutorError::ObserverCancelled)
    );
    let cancel_elapsed = cancel_started.elapsed();
    eprintln!(
        "host_observer_cancel_to_completion_us={}",
        cancel_elapsed.as_micros()
    );
    assert!(cancel_elapsed < TEST_WAIT_TIMEOUT);
    assert!(!cancellation.cancel().expect("repeat cancellation"));
    query_thread.join().expect("observer query thread");

    let completed_cancellation = ObserverCancellationHandle::new();
    assert_eq!(
        executor
            .with_observer_connection_for_tests(
                context(),
                completed_cancellation.clone(),
                |connection| connection.scalar_i64("SELECT 42"),
            )
            .expect("completed observer query"),
        42
    );
    assert!(!cancellation.cancel().expect("retired cancellation handle"));

    assert_eq!(
        executor
            .with_connection_for_tests(context(), |connection| {
                connection.scalar_i64("SELECT 43")
            })
            .expect("ordinary operation after observer cancellation"),
        43
    );
    executor.shutdown().expect("shutdown");
}

#[cfg(feature = "test-support")]
#[test]
fn observer_cleanup_failure_rolls_back_and_quarantines_worker() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("observer-cleanup-failure.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    let cancellation = ObserverCancellationHandle::new();
    cancellation.fail_observer_cleanup_for_tests();

    let result =
        executor.with_observer_connection_for_tests(context(), cancellation, |connection| {
            connection.execute_batch("BEGIN IMMEDIATE")?;
            connection.scalar_i64("SELECT 42")
        });

    assert!(matches!(result, Err(SqliteExecutorError::Poisoned)));
    assert!(matches!(
        executor.with_connection_for_tests(context(), |connection| {
            connection.scalar_i64("SELECT 43")
        }),
        Err(SqliteExecutorError::Poisoned)
    ));
}

#[cfg(feature = "test-support")]
#[test]
fn observer_cancellation_before_first_statement_stops_active_callback() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("observer-pre-query-cancel.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    let cancellation = ObserverCancellationHandle::new();
    let release_query = Arc::new(Barrier::new(2));
    let query_executor = executor.clone();
    let query_cancellation = cancellation.clone();
    let query_release = release_query.clone();
    let (callback_started_sender, callback_started_receiver) = mpsc::channel();
    let (result_sender, result_receiver) = mpsc::channel();
    let query_thread = thread::spawn(move || {
        let result = query_executor.with_observer_connection_for_tests(
            context(),
            query_cancellation,
            move |connection| {
                callback_started_sender
                    .send(())
                    .expect("callback start receiver");
                query_release.wait();
                connection.scalar_i64(
                    "WITH RECURSIVE numbers(value) AS (
                         VALUES(0)
                         UNION ALL
                         SELECT value + 1 FROM numbers WHERE value < 10000000
                     )
                     SELECT sum(value) FROM numbers",
                )
            },
        );
        result_sender.send(result).expect("query result receiver");
    });

    callback_started_receiver
        .recv_timeout(TEST_WAIT_TIMEOUT)
        .expect("observer callback started");
    let cancel_started = Instant::now();
    assert!(cancellation.cancel().expect("cancel before SQL starts"));
    release_query.wait();
    assert_eq!(
        result_receiver
            .recv_timeout(TEST_WAIT_TIMEOUT)
            .expect("cancelled SQL completed"),
        Err(SqliteExecutorError::ObserverCancelled)
    );
    let cancel_elapsed = cancel_started.elapsed();
    eprintln!(
        "host_observer_prequery_cancel_to_completion_us={}",
        cancel_elapsed.as_micros()
    );
    assert!(cancel_elapsed < TEST_WAIT_TIMEOUT);
    query_thread.join().expect("observer query thread");
    executor.shutdown().expect("shutdown");
}

#[cfg(feature = "test-support")]
#[test]
fn observer_admission_waits_for_running_ordinary_work_when_capacity_remains() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("observer-queue.sqlite3");
    let executor = SqliteDatabaseExecutor::open_with_capacity(&path, 2).expect("open database");
    let release_first = Arc::new(Barrier::new(2));
    let (first_started_sender, first_started_receiver) = mpsc::channel();
    let first_executor = executor.clone();
    let first_release = release_first.clone();
    let first_thread = thread::spawn(move || {
        first_executor.with_connection_for_tests(context(), move |_connection| {
            first_started_sender
                .send(())
                .expect("first query start receiver");
            first_release.wait();
            Ok::<_, _>(())
        })
    });
    first_started_receiver
        .recv_timeout(TEST_WAIT_TIMEOUT)
        .expect("first operation started");
    wait_for_admitted(&executor, 1);

    let observer_cancellation = ObserverCancellationHandle::default();
    let observer_executed = Arc::new(AtomicBool::new(false));
    let observer_executor = executor.clone();
    let observer_cancellation_for_thread = observer_cancellation.clone();
    let observer_executed_flag = observer_executed.clone();
    let (observer_result_sender, observer_result_receiver) = mpsc::channel();
    let observer_thread = thread::spawn(move || {
        let result = observer_executor.with_observer_connection_for_tests(
            context(),
            observer_cancellation_for_thread,
            move |_connection| {
                observer_executed_flag.store(true, Ordering::Release);
                Ok::<_, _>(())
            },
        );
        observer_result_sender
            .send(result)
            .expect("observer result receiver");
    });
    let result_before_release = observer_result_receiver.recv_timeout(Duration::from_millis(100));
    assert!(
        matches!(result_before_release, Err(mpsc::RecvTimeoutError::Timeout)),
        "observer waits while the admitted ordinary operation is running"
    );
    release_first.wait();
    first_thread
        .join()
        .expect("first worker thread")
        .expect("first operation");
    let result = observer_result_receiver
        .recv_timeout(TEST_WAIT_TIMEOUT)
        .expect("observer result after releasing ordinary work");
    observer_thread.join().expect("observer worker thread");
    assert_eq!(result, Ok(()));
    assert!(observer_executed.load(Ordering::Acquire));
    assert!(
        !observer_cancellation
            .cancel()
            .expect("completed observer request")
    );
    assert_eq!(
        executor
            .with_connection_for_tests(context(), |connection| {
                connection.scalar_i64("SELECT 42")
            })
            .expect("ordinary operation after observer work"),
        42
    );
    executor.shutdown().expect("shutdown");
}

#[cfg(feature = "test-support")]
#[test]
fn observer_admission_waits_behind_previously_admitted_ordinary_work() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("observer-admission-race.sqlite3");
    let executor = SqliteDatabaseExecutor::open_with_capacity(&path, 3).expect("open database");
    let release_first = Arc::new(Barrier::new(2));
    let (first_started_sender, first_started_receiver) = mpsc::channel();
    let first_executor = executor.clone();
    let first_release = release_first.clone();
    let first_thread = thread::spawn(move || {
        first_executor.with_connection_for_tests(context(), move |_connection| {
            first_started_sender
                .send(())
                .expect("first operation started");
            first_release.wait();
            Ok::<_, _>(1_u8)
        })
    });
    first_started_receiver
        .recv_timeout(TEST_WAIT_TIMEOUT)
        .expect("first operation started");

    let second_completed = Arc::new(AtomicBool::new(false));
    let second_executor = executor.clone();
    let second_completed_in_worker = second_completed.clone();
    let second_thread = thread::spawn(move || {
        second_executor.with_connection_for_tests(context(), move |_connection| {
            second_completed_in_worker.store(true, Ordering::Release);
            Ok::<_, _>(2_u8)
        })
    });
    wait_for_admitted(&executor, 2);

    let observer_executor = executor.clone();
    let second_completed_before_observer = second_completed.clone();
    let observer_started_after_ordinary = Arc::new(AtomicBool::new(false));
    let observer_started_after_ordinary_in_thread = observer_started_after_ordinary.clone();
    let (observer_result_sender, observer_result_receiver) = mpsc::channel();
    let observer_thread = thread::spawn(move || {
        let result = observer_executor.with_observer_connection_for_tests(
            context(),
            ObserverCancellationHandle::new(),
            move |_connection| {
                observer_started_after_ordinary_in_thread.store(
                    second_completed_before_observer.load(Ordering::Acquire),
                    Ordering::Release,
                );
                Ok::<_, _>(())
            },
        );
        observer_result_sender
            .send(result)
            .expect("observer result receiver");
    });
    let result_before_release = observer_result_receiver.recv_timeout(Duration::from_millis(100));
    assert!(
        matches!(result_before_release, Err(mpsc::RecvTimeoutError::Timeout)),
        "observer does not overtake ordinary work already admitted to the queue"
    );
    assert!(!second_thread.is_finished());

    release_first.wait();
    assert_eq!(
        first_thread
            .join()
            .expect("first worker thread")
            .expect("first operation"),
        1
    );
    assert_eq!(
        second_thread
            .join()
            .expect("second worker thread")
            .expect("second operation"),
        2
    );
    assert_eq!(
        observer_result_receiver
            .recv_timeout(TEST_WAIT_TIMEOUT)
            .expect("observer completes after queued ordinary work"),
        Ok(())
    );
    observer_thread.join().expect("observer worker thread");
    assert!(second_completed.load(Ordering::Acquire));
    assert!(observer_started_after_ordinary.load(Ordering::Acquire));
    assert_eq!(
        executor
            .with_connection_for_tests(context(), |connection| {
                connection.scalar_i64("SELECT 42")
            })
            .expect("ordinary operation after admission race"),
        42
    );
    executor.shutdown().expect("shutdown");
}

#[cfg(feature = "test-support")]
#[test]
fn second_observer_request_is_rejected_while_one_request_is_in_flight() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("one-observer-request.sqlite3");
    let executor = SqliteDatabaseExecutor::open_with_capacity(&path, 3).expect("open database");
    let entered = Arc::new(Barrier::new(2));
    let release = Arc::new(Barrier::new(2));
    let first_executor = executor.clone();
    let first_entered = entered.clone();
    let first_release = release.clone();
    let first = thread::spawn(move || {
        first_executor.with_observer_connection_for_tests(
            context(),
            ObserverCancellationHandle::new(),
            move |_connection| {
                first_entered.wait();
                first_release.wait();
                Ok::<_, _>(())
            },
        )
    });

    entered.wait();
    let started = Instant::now();
    let second = executor.with_observer_connection_for_tests(
        context(),
        ObserverCancellationHandle::new(),
        |_connection| Ok::<_, _>(()),
    );
    assert_eq!(second, Err(SqliteExecutorError::ObserverBusy));
    assert!(started.elapsed() < TEST_WAIT_TIMEOUT);

    release.wait();
    first
        .join()
        .expect("first observer worker joins")
        .expect("first observer completes");
    executor
        .with_connection_for_tests(context(), |connection| connection.scalar_i64("SELECT 42"))
        .expect("ordinary work resumes after the observer request");
    executor.shutdown().expect("shutdown");
}

#[cfg(feature = "test-support")]
#[test]
fn observer_busy_timeout_is_temporary_and_normal_timeout_is_restored() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("observer-busy-timeout.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    let lock_owner = rusqlite::Connection::open(&path).expect("open lock owner");
    lock_owner
        .execute_batch("BEGIN IMMEDIATE")
        .expect("acquire write lock");

    let started = Instant::now();
    let result = executor.with_observer_connection_for_tests(
        context(),
        ObserverCancellationHandle::new(),
        |connection| {
            connection.execute(
                "UPDATE appearance_settings SET theme_mode = 'dark' WHERE singleton_key = 1",
            )?;
            Ok::<_, _>(())
        },
    );
    let busy_elapsed = started.elapsed();
    assert_eq!(result, Err(SqliteExecutorError::ObserverBusy));
    assert!(busy_elapsed < TEST_WAIT_TIMEOUT);
    eprintln!(
        "host_observer_busy_result_elapsed_us={}",
        busy_elapsed.as_micros()
    );
    lock_owner
        .execute_batch("ROLLBACK")
        .expect("release write lock");

    assert_eq!(
        executor
            .with_connection_for_tests(context(), |connection| {
                connection.scalar_i64("PRAGMA busy_timeout")
            })
            .expect("read normal busy timeout"),
        5_000
    );
    executor.shutdown().expect("shutdown");
}

#[cfg(feature = "test-support")]
#[test]
fn shutdown_drains_accepted_work_in_order_and_rejects_new_submissions() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("shutdown-drain.sqlite3");
    let executor = SqliteDatabaseExecutor::open_with_capacity(&path, 1).expect("open database");
    let release = Arc::new(Barrier::new(2));
    let (started_sender, started_receiver) = mpsc::channel();
    let order = Arc::new(std::sync::Mutex::new(Vec::new()));
    let first = executor.clone();
    let release_first = release.clone();
    let order_first = order.clone();
    let first_thread = thread::spawn(move || {
        first.with_connection_for_tests(context(), move |_connection| {
            started_sender.send(()).expect("first started");
            release_first.wait();
            order_first.lock().expect("order lock").push(1_u8);
            Ok::<_, _>(1_u8)
        })
    });
    started_receiver.recv().expect("first callback started");
    wait_for_admitted(&executor, 1);

    let second = executor.clone();
    let order_second = order.clone();
    let second_thread = thread::spawn(move || {
        second.with_connection_for_tests(context(), move |_connection| {
            order_second.lock().expect("order lock").push(2_u8);
            Ok::<_, _>(2_u8)
        })
    });
    wait_for_admitted(&executor, 2);

    let shutdown_executor = executor.clone();
    let shutdown_thread = thread::spawn(move || shutdown_executor.shutdown());
    wait_for_admission_closed(&executor);
    assert_eq!(
        executor.with_connection_for_tests(context(), |_connection| Ok::<_, _>(3_u8)),
        Err(SqliteExecutorError::Shutdown)
    );
    release.wait();

    assert_eq!(
        first_thread
            .join()
            .expect("first caller")
            .expect("first work"),
        1
    );
    assert_eq!(
        second_thread
            .join()
            .expect("second caller")
            .expect("second work"),
        2
    );
    shutdown_thread
        .join()
        .expect("shutdown caller")
        .expect("shutdown");
    executor.shutdown().expect("repeated shutdown");
    assert_eq!(*order.lock().expect("order lock"), vec![1, 2]);
    assert_eq!(
        executor.with_connection_for_tests(context(), |_connection| Ok::<_, _>(())),
        Err(SqliteExecutorError::Shutdown)
    );
}

#[test]
fn unit_of_work_commit_consumes_scope_and_preserves_context() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("uow.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    executor
        .with_unit_of_work(context(), |work| {
            assert_eq!(work.operation_context().trace_id(), context().trace_id());
            work.commit()?;
            Ok::<_, ApplicationPortError>(())
        })
        .expect("committed unit of work");
    executor.shutdown().expect("shutdown");
}

#[test]
fn unit_of_work_explicit_rollback_and_ok_without_commit_are_terminally_safe() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("uow-rollback.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    executor
        .with_unit_of_work(context(), |work| {
            work.rollback()?;
            Ok::<_, ApplicationPortError>(())
        })
        .expect("explicit rollback");
    executor
        .with_unit_of_work(context(), |_work| Ok::<_, ApplicationPortError>(()))
        .expect("uncommitted callback result");
    executor.shutdown().expect("shutdown");
}

#[test]
fn unit_of_work_callback_error_is_returned_without_implicit_commit() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("uow-error.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    let result = executor.with_unit_of_work(context(), |_work| {
        Err::<(), _>(ApplicationPortError::Persistence(
            PersistenceError::Conflict,
        ))
    });
    assert_eq!(
        result,
        Err(SqliteExecutorError::ApplicationCallback(
            ApplicationPortError::Persistence(PersistenceError::Conflict)
        ))
    );
    executor.shutdown().expect("shutdown");
}

#[test]
fn checksum_mismatch_unknown_version_and_malformed_history_are_rejected() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("history.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("initial open");
    executor.shutdown().expect("initial shutdown");
    let connection = rusqlite::Connection::open(&path).expect("reopen database");
    connection
        .execute(
            "UPDATE schema_migrations SET checksum = 'bad' WHERE version = 1",
            [],
        )
        .expect("tamper checksum");
    drop(connection);
    assert!(matches!(
        SqliteDatabaseExecutor::open(&path),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));

    let unknown_path = directory.path().join("unknown.sqlite3");
    let connection = rusqlite::Connection::open(&unknown_path).expect("unknown database");
    connection
        .execute_batch("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, checksum TEXT NOT NULL, applied_at TEXT NOT NULL, app_version TEXT NOT NULL); INSERT INTO schema_migrations VALUES (99, 'unknown', 'sql', 'bad', 'now', '0.1.0');")
        .expect("unknown history");
    drop(connection);
    assert!(matches!(
        SqliteDatabaseExecutor::open(&unknown_path),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));

    let malformed_path = directory.path().join("malformed.sqlite3");
    let connection = rusqlite::Connection::open(&malformed_path).expect("malformed database");
    connection
        .execute_batch("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, checksum TEXT NOT NULL, applied_at TEXT NOT NULL, app_version TEXT NOT NULL);")
        .expect("malformed history");
    drop(connection);
    assert!(matches!(
        SqliteDatabaseExecutor::open(&malformed_path),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));
}

#[test]
fn missing_historical_migration_is_rejected() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("missing.sqlite3");
    let connection = rusqlite::Connection::open(&path).expect("missing database");
    connection
        .execute_batch("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL, checksum TEXT NOT NULL, applied_at TEXT NOT NULL, app_version TEXT NOT NULL); INSERT INTO schema_migrations VALUES (2, 'second', 'sql', 'bad', 'now', '0.1.0');")
        .expect("history row");
    drop(connection);
    let registry = MigrationRegistry::new(vec![
        Migration::sql(1, "first", b"CREATE TABLE first (id INTEGER PRIMARY KEY);"),
        Migration::sql(
            2,
            "second",
            b"CREATE TABLE second (id INTEGER PRIMARY KEY);",
        ),
    ])
    .expect("registry");
    assert!(matches!(
        SqliteDatabaseExecutor::open_with_registry(&path, registry),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));
}

#[test]
fn migration_kind_mismatch_is_rejected() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("kind-mismatch.sqlite3");
    let sql_registry = MigrationRegistry::new(vec![Migration::sql(
        1,
        "first",
        b"CREATE TABLE first (id INTEGER PRIMARY KEY);",
    )])
    .expect("sql registry");
    let first = SqliteDatabaseExecutor::open_with_registry(&path, sql_registry).expect("open");
    first.shutdown().expect("first shutdown");
    let rust_registry = MigrationRegistry::new(vec![Migration::rust(
        1,
        "first",
        b"CREATE TABLE first (id INTEGER PRIMARY KEY);",
    )])
    .expect("rust registry");
    assert!(matches!(
        SqliteDatabaseExecutor::open_with_registry(&path, rust_registry),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));
}

#[test]
fn migration_name_mismatch_and_invalid_history_metadata_are_rejected() {
    let directory = tempdir().expect("temporary directory");
    let name_path = directory.path().join("name-mismatch.sqlite3");
    let registry = MigrationRegistry::new(vec![Migration::sql(
        1,
        "first",
        b"CREATE TABLE first (id INTEGER PRIMARY KEY);",
    )])
    .expect("registry");
    let executor = SqliteDatabaseExecutor::open_with_registry(&name_path, registry).expect("open");
    executor.shutdown().expect("shutdown");
    let connection = rusqlite::Connection::open(&name_path).expect("reopen");
    connection
        .execute(
            "UPDATE schema_migrations SET name = 'renamed' WHERE version = 1",
            [],
        )
        .expect("tamper name");
    drop(connection);
    assert!(matches!(
        SqliteDatabaseExecutor::open(&name_path),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));

    let metadata_path = directory.path().join("metadata.sqlite3");
    let initial = SqliteDatabaseExecutor::open(&metadata_path).expect("database");
    initial.shutdown().expect("shutdown");
    let connection = rusqlite::Connection::open(&metadata_path).expect("reopen");
    connection
        .execute_batch(
            "UPDATE schema_migrations SET applied_at = '', app_version = '' WHERE version = 1;",
        )
        .expect("tamper metadata");
    drop(connection);
    assert!(matches!(
        SqliteDatabaseExecutor::open(&metadata_path),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));
}

#[test]
fn infrastructure_implements_application_unit_of_work_factory() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("factory.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    let value = executor
        .execute(&context(), |work| {
            work.commit()?;
            Ok::<_, ApplicationPortError>(42_u32)
        })
        .expect("application callback");
    assert_eq!(value, 42);
    let failure = executor.execute(&context(), |_work| {
        Err::<(), _>(ApplicationPortError::Persistence(
            PersistenceError::Conflict,
        ))
    });
    assert_eq!(
        failure,
        Err(ApplicationPortError::Persistence(
            PersistenceError::Conflict
        ))
    );
    executor.shutdown().expect("shutdown");
}

#[test]
fn fresh_database_rejects_non_table_schema_objects() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("foreign-schema.sqlite3");
    let connection = rusqlite::Connection::open(&path).expect("database");
    connection
        .execute_batch(
            "CREATE TABLE foreign_table (id INTEGER PRIMARY KEY); CREATE VIEW foreign_view AS SELECT id FROM foreign_table; CREATE TRIGGER foreign_trigger AFTER INSERT ON foreign_table BEGIN SELECT 1; END;",
        )
        .expect("schema objects");
    drop(connection);
    assert!(matches!(
        SqliteDatabaseExecutor::open(&path),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));
}

#[test]
fn fresh_database_rejects_standalone_view_without_user_table() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("standalone-view.sqlite3");
    let connection = rusqlite::Connection::open(&path).expect("database");
    connection
        .execute_batch("CREATE VIEW foreign_view AS SELECT 1;")
        .expect("standalone view");
    drop(connection);
    assert!(matches!(
        SqliteDatabaseExecutor::open(&path),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));
}

#[cfg(feature = "test-support")]
#[test]
fn unexpected_worker_disconnect_maps_to_disconnected() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("disconnected.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).expect("open database");
    executor.disconnect_worker_for_tests();
    assert_eq!(
        executor.with_connection_for_tests(context(), |_connection| Ok::<_, _>(())),
        Err(SqliteExecutorError::Disconnected)
    );
    assert!(executor.wait_for_disconnected_for_tests(TEST_WAIT_TIMEOUT));
    assert_eq!(
        executor.with_connection_for_tests(context(), |_connection| Ok::<_, _>(())),
        Err(SqliteExecutorError::Disconnected)
    );
    executor.shutdown().expect("shutdown disconnected worker");
    assert_eq!(
        executor.with_connection_for_tests(context(), |_connection| Ok::<_, _>(())),
        Err(SqliteExecutorError::Shutdown)
    );
}

#[cfg(feature = "test-support")]
#[test]
fn final_migration_validation_failure_rolls_back_schema_and_history() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("final-validation.sqlite3");
    let registry = MigrationRegistry::new(vec![Migration::sql(
        1,
        "pending",
        b"CREATE TABLE pending_table (id INTEGER PRIMARY KEY);",
    )])
    .expect("registry")
    .with_final_validation_failure_for_tests();
    assert!(matches!(
        SqliteDatabaseExecutor::open_with_registry(&path, registry),
        Err(SqliteExecutorError::IncompatibleSchema)
    ));
    let connection = rusqlite::Connection::open(&path).expect("reopen database");
    assert!(!connection
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pending_table')",
            [],
            |row| row.get::<_, bool>(0),
        )
        .expect("pending table check"));
    assert!(!connection
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations')",
            [],
            |row| row.get::<_, bool>(0),
        )
        .expect("history table check"));
}
