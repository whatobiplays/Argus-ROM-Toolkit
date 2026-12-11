#![cfg(feature = "test-support")]

use std::path::Path;
use std::sync::Arc;

use argus_application::{
    GetObserverDiagnosticsSettingsQuery, OperationContext, OperationName, SettingsService,
    SubsystemName, TraceId, UpdateObserverDiagnosticsSettingsCommand,
};
use argus_infrastructure::sqlite::{SqliteAppearanceSettingsQueries, SqliteDatabaseExecutor};
use tempfile::tempdir;

fn context(operation: &str) -> OperationContext {
    OperationContext::new(
        TraceId::try_from(91_u128).expect("trace"),
        SubsystemName::try_from("settings").expect("subsystem"),
        OperationName::try_from(operation).expect("operation"),
    )
}

fn open(path: &Path) -> SqliteDatabaseExecutor {
    SqliteDatabaseExecutor::open(path).expect("database")
}

fn service(
    executor: &SqliteDatabaseExecutor,
) -> SettingsService<SqliteAppearanceSettingsQueries, SqliteDatabaseExecutor> {
    SettingsService::new(
        SqliteAppearanceSettingsQueries::new(executor.clone()),
        executor.clone(),
    )
}

#[test]
fn migrated_preference_defaults_off_and_round_trips_after_commit() {
    let directory = tempdir().expect("temporary directory");
    let path = directory.path().join("observer-settings.sqlite3");
    let executor = open(&path);
    let settings = service(&executor);

    assert!(
        !settings
            .get_observer_diagnostics_enabled(GetObserverDiagnosticsSettingsQuery, context("read"))
            .expect("default preference")
    );
    settings
        .update_observer_diagnostics_enabled(
            UpdateObserverDiagnosticsSettingsCommand { enabled: true },
            context("update"),
            Arc::new(|| false),
        )
        .expect("committed preference update");
    assert!(
        settings
            .get_observer_diagnostics_enabled(GetObserverDiagnosticsSettingsQuery, context("read"))
            .expect("updated preference")
    );
    executor.shutdown().expect("shutdown");

    let reopened = open(&path);
    assert!(
        service(&reopened)
            .get_observer_diagnostics_enabled(GetObserverDiagnosticsSettingsQuery, context("read"))
            .expect("preference survives reopen")
    );
    reopened.shutdown().expect("reopened shutdown");
}

#[test]
fn cancelled_update_rolls_back_before_endpoint_preference_changes() {
    let directory = tempdir().expect("temporary directory");
    let executor = open(&directory.path().join("observer-settings.sqlite3"));
    let settings = service(&executor);

    let result = settings.update_observer_diagnostics_enabled(
        UpdateObserverDiagnosticsSettingsCommand { enabled: true },
        context("update"),
        Arc::new(|| true),
    );

    assert!(result.is_err());
    assert!(
        !settings
            .get_observer_diagnostics_enabled(GetObserverDiagnosticsSettingsQuery, context("read"))
            .expect("cancelled update leaves default")
    );
    executor.shutdown().expect("shutdown");
}

#[test]
fn missing_preference_row_fails_closed_without_repair() {
    let directory = tempdir().expect("temporary directory");
    let executor = open(&directory.path().join("observer-settings.sqlite3"));
    executor
        .with_connection_for_tests(context("corrupt"), |connection| {
            connection.execute("DELETE FROM observer_diagnostics_settings")
        })
        .expect("remove preference row");

    let error = service(&executor)
        .get_observer_diagnostics_enabled(GetObserverDiagnosticsSettingsQuery, context("read"))
        .expect_err("missing preference must not enable or repair endpoint");
    assert!(format!("{error:?}").contains("ConfigurationPersistedSettingsInvalid"));
    let rows = executor
        .with_connection_for_tests(context("verify"), |connection| {
            connection.scalar_i64("SELECT COUNT(*) FROM observer_diagnostics_settings")
        })
        .expect("verify absent row");
    assert_eq!(rows, 0);
    executor.shutdown().expect("shutdown");
}
