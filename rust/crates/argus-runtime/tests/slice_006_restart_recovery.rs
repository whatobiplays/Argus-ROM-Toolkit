//! Slice 006 recovery tests: mandatory persistence-only startup reconciliation.

use std::path::Path;

use argus_application::{
    JobRunId, JobRunRepository, JobRunState, JobsQueries, LibraryRefreshTrigger,
    LibraryRootAvailability, LibraryRootId, LibraryRootLastScanStatus, LibraryRootQueries,
    LibraryRootRepository, LibraryScanAdmissionContextRepository, LibraryScanAllRequestIdentity,
    LibraryScanInvocationKind, LibraryScanRecoveryHandler, LibraryScanTargetKind,
    LibraryScanTargetRepository, LibrarySourceRepository, NewJobRun, NewLibraryRoot,
    NewLibraryScanAdmissionContext, NewLibraryScanTarget, NewScanRun, OPERATION_TYPE_GAME_REFRESH,
    OPERATION_TYPE_LIBRARY_REFRESH, OPERATION_TYPE_LIBRARY_RESOLUTION_REFRESH,
    OPERATION_TYPE_LIBRARY_SCAN, OperationContext, OperationDetail, OperationName, RefreshMode,
    RootLocator, ScanRunId, ScanRunRepository, ScanRunStatus, StaleLibraryScanQueries,
    StaleOperationQueries, StaleOperationRecoveryHandler, SubsystemName, TraceId, UnitOfWork,
    UnitOfWorkFactory,
};
use argus_infrastructure::sqlite::{
    SqliteDatabaseExecutor, SqliteJobsQueries, SqliteLibraryRootQueries,
};
use argus_runtime::{ApplicationHost, KernelBootstrapOptions, RuntimeLifecycle};

fn context() -> OperationContext {
    OperationContext::new(
        TraceId::try_from(1).expect("trace"),
        SubsystemName::try_from("test").expect("subsystem"),
        OperationName::try_from("recovery").expect("operation"),
    )
}

fn request_identity(value: &str) -> LibraryScanAllRequestIdentity {
    LibraryScanAllRequestIdentity::try_from(value).expect("request identity")
}

fn open_host(directory: &Path) -> ApplicationHost {
    ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
        directory.to_path_buf(),
    ))
}

fn make_active_job(
    executor: &SqliteDatabaseExecutor,
    cancellation: bool,
) -> (LibraryRootId, JobRunId, ScanRunId) {
    make_active_operation(executor, OPERATION_TYPE_LIBRARY_SCAN, cancellation)
}

fn make_active_operation(
    executor: &SqliteDatabaseExecutor,
    operation_type: &str,
    cancellation: bool,
) -> (LibraryRootId, JobRunId, ScanRunId) {
    let operation_type = operation_type.to_owned();
    executor
        .execute(&context(), move |mut scope| {
            let source = scope.library_source().ensure_local_filesystem_source()?;
            let root = scope.library_roots().insert(NewLibraryRoot::new(
                source,
                RootLocator::from_provider("/library/A".to_owned()),
                "A".to_owned(),
                "/library/A".to_owned(),
                LibraryRootAvailability::Available,
                1,
            ))?;
            let is_library_refresh = operation_type == OPERATION_TYPE_LIBRARY_REFRESH;
            let invocation_kind = if is_library_refresh {
                LibraryScanInvocationKind::InitialLibraryRefresh
            } else {
                LibraryScanInvocationKind::InitialScanAll
            };
            let job = scope
                .job_runs()
                .insert(NewJobRun::new(operation_type.clone(), 1_000))?;
            if is_library_refresh {
                scope.job_runs().insert_library_refresh_intent(
                    job,
                    LibraryRefreshTrigger::Manual,
                    RefreshMode::EligibleOnly,
                    &[root],
                )?;
            }
            scope
                .job_runs()
                .set_state(job, JobRunState::Running, 1_001)?;
            let admission_context = if is_library_refresh {
                NewLibraryScanAdmissionContext::new(job, invocation_kind, None)
            } else {
                NewLibraryScanAdmissionContext::with_scan_all_request_identity(
                    job,
                    invocation_kind,
                    None,
                    request_identity(&format!("recovery-{job}")),
                )
            };
            scope
                .library_scan_admission_context()
                .insert(admission_context)?;
            let scan = scope.scan_runs().insert(NewScanRun::new(
                job,
                root,
                RootLocator::from_provider("/library/A".to_owned()),
                "A",
                "/library/A",
                1,
                1,
                1_001,
            ))?;
            scope
                .library_scan_targets()
                .insert(NewLibraryScanTarget::new(
                    job,
                    LibraryScanTargetKind::Requested,
                    root,
                    "A",
                    "/library/A",
                    None,
                    None,
                ))?;
            scope
                .library_scan_targets()
                .insert(NewLibraryScanTarget::new(
                    job,
                    LibraryScanTargetKind::Admitted,
                    root,
                    "A",
                    "/library/A",
                    Some(scan),
                    None,
                ))?;
            if cancellation {
                scope.job_runs().request_cancellation(job)?;
            }
            scope.commit()?;
            Ok::<_, argus_application::ApplicationPortError>((root, job, scan))
        })
        .expect("seed active job")
}

fn add_completed_child(executor: &SqliteDatabaseExecutor, job: JobRunId) -> ScanRunId {
    executor
        .execute(&context(), move |mut scope| {
            let source = scope.library_source().ensure_local_filesystem_source()?;
            let completed_root = scope.library_roots().insert(NewLibraryRoot::new(
                source,
                RootLocator::from_provider("/library/B".to_owned()),
                "B".to_owned(),
                "/library/B".to_owned(),
                LibraryRootAvailability::Available,
                1,
            ))?;
            let completed = scope.scan_runs().insert(NewScanRun::new(
                job,
                completed_root,
                RootLocator::from_provider("/library/B".to_owned()),
                "B",
                "/library/B",
                1,
                1,
                1_002,
            ))?;
            scope
                .scan_runs()
                .set_status(completed, ScanRunStatus::Complete, Some(1_003), None)?;
            scope
                .library_scan_targets()
                .insert(NewLibraryScanTarget::new(
                    job,
                    LibraryScanTargetKind::Requested,
                    completed_root,
                    "B",
                    "/library/B",
                    None,
                    None,
                ))?;
            scope
                .library_scan_targets()
                .insert(NewLibraryScanTarget::new(
                    job,
                    LibraryScanTargetKind::Admitted,
                    completed_root,
                    "B",
                    "/library/B",
                    Some(completed),
                    None,
                ))?;
            scope.commit()?;
            Ok::<_, argus_application::ApplicationPortError>(completed)
        })
        .expect("seed completed child")
}

#[test]
fn recovery_abandons_running_children_without_cancellation_and_preserves_completed_work() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor =
        SqliteDatabaseExecutor::open(directory.path().join("argus.sqlite3")).expect("database");
    let (root, job, _running) = make_active_job(&executor, false);
    add_completed_child(&executor, job);

    LibraryScanRecoveryHandler::new(SqliteJobsQueries::new(executor.clone()), executor.clone())
        .handle(&context())
        .expect("recovery");

    let detail = SqliteJobsQueries::new(executor.clone())
        .get_job(&context(), job)
        .expect("get job")
        .expect("known job");
    assert_eq!(detail.job().state(), JobRunState::Abandoned);
    let OperationDetail::LibraryScan(operation) = detail.operation_detail() else {
        panic!("expected library scan operation detail");
    };
    let statuses: Vec<ScanRunStatus> = operation
        .scan_runs()
        .iter()
        .map(|run| run.status())
        .collect();
    assert!(statuses.contains(&ScanRunStatus::Abandoned));
    assert!(statuses.contains(&ScanRunStatus::Complete));

    let root_projection = SqliteLibraryRootQueries::new(executor.clone())
        .get(&context(), root)
        .expect("root query")
        .expect("known root");
    assert_eq!(
        root_projection.last_scan().expect("last scan").status(),
        LibraryRootLastScanStatus::Abandoned
    );
    executor.shutdown().expect("shutdown");
}

#[test]
fn recovery_honors_accepted_cancellation_and_derives_parent_from_terminal_children() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor =
        SqliteDatabaseExecutor::open(directory.path().join("argus.sqlite3")).expect("database");
    let (_root, job, _running) = make_active_job(&executor, true);

    LibraryScanRecoveryHandler::new(SqliteJobsQueries::new(executor.clone()), executor.clone())
        .handle(&context())
        .expect("recovery");

    let detail = SqliteJobsQueries::new(executor.clone())
        .get_job(&context(), job)
        .expect("get job")
        .expect("known job");
    assert_eq!(detail.job().state(), JobRunState::Cancelled);
    let OperationDetail::LibraryScan(operation) = detail.operation_detail() else {
        panic!("expected library scan operation detail");
    };
    assert!(
        operation
            .scan_runs()
            .iter()
            .all(|run| run.status() == ScanRunStatus::Cancelled)
    );
    executor.shutdown().expect("shutdown");
}

#[test]
fn startup_reconciles_stale_scan_all_before_ready_without_provider_work() {
    let directory = tempfile::tempdir().expect("tempdir");
    let host = open_host(&directory.path().join("data"));
    host.initialize().expect("initial ready");
    host.general_shutdown().expect("initial shutdown");

    let executor =
        SqliteDatabaseExecutor::open(directory.path().join("data").join("argus.sqlite3"))
            .expect("database");
    let (root, job, _scan) = make_active_job(&executor, false);
    executor.shutdown().expect("seed shutdown");

    let replacement = open_host(&directory.path().join("data"));
    assert_eq!(
        replacement.initialize().expect("ready").lifecycle(),
        RuntimeLifecycle::Ready
    );
    let detail = replacement.get_job(job).expect("recovered job");
    assert_eq!(detail.job().state(), JobRunState::Abandoned);
    let root_projection = replacement.get_library_root(root).expect("root");
    assert_eq!(
        root_projection.last_scan().expect("last scan").status(),
        LibraryRootLastScanStatus::Abandoned
    );
    replacement
        .general_shutdown()
        .expect("replacement shutdown");
}

#[test]
fn startup_repairs_only_running_children_of_a_terminal_scan_once() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("argus.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).unwrap();
    let (root, job, running) = make_active_job(&executor, true);
    let completed = add_completed_child(&executor, job);
    executor
        .execute(&context(), move |mut scope| {
            scope
                .job_runs()
                .set_state(job, JobRunState::Cancelled, 1_004)?;
            scope.commit()
        })
        .unwrap();
    executor.shutdown().unwrap();

    let restart = || {
        let host = open_host(directory.path());
        assert_eq!(
            host.initialize().unwrap().lifecycle(),
            RuntimeLifecycle::Ready
        );
        let detail = host.get_job(job).unwrap();
        let summary = host
            .get_library_root(root)
            .unwrap()
            .last_scan()
            .unwrap()
            .clone();
        host.general_shutdown().unwrap();
        (detail, summary)
    };
    let (detail, summary) = restart();
    assert_eq!(detail.job().state(), JobRunState::Cancelled);
    assert_eq!(detail.job().terminal_at_ms(), Some(1_004));
    assert!(detail.job().cancellation_requested());
    let OperationDetail::LibraryScan(operation) = detail.operation_detail() else {
        panic!("expected library scan");
    };
    let child = |id| {
        operation
            .scan_runs()
            .iter()
            .find(|run| run.scan_run_id() == id)
            .unwrap()
    };
    assert_eq!(child(completed).status(), ScanRunStatus::Complete);
    assert_eq!(child(completed).completed_at_ms(), Some(1_003));
    assert_eq!(child(running).status(), ScanRunStatus::Cancelled);
    assert_eq!(summary.status(), LibraryRootLastScanStatus::Cancelled);
    assert_eq!(restart(), (detail, summary));

    let reopened = SqliteDatabaseExecutor::open(&path).unwrap();
    assert!(
        SqliteJobsQueries::new(reopened.clone())
            .list_stale_operation_jobs(&context())
            .unwrap()
            .is_empty()
    );
    reopened.shutdown().unwrap();
}

#[test]
fn failed_terminal_refresh_summary_rolls_back_child_and_prevents_ready() {
    let directory = tempfile::tempdir().unwrap();
    let path = directory.path().join("argus.sqlite3");
    let executor = SqliteDatabaseExecutor::open(&path).unwrap();
    let (root, job, scan) = make_active_operation(&executor, OPERATION_TYPE_LIBRARY_REFRESH, false);
    executor
        .execute(&context(), move |mut scope| {
            // Shutdown can cancel a parent without a durable user request.
            scope
                .job_runs()
                .set_state(job, JobRunState::Cancelled, 1_002)?;
            scope.execute_batch_for_tests(
                "CREATE TRIGGER reject_summary BEFORE UPDATE OF last_scan_status ON library_root
                 BEGIN SELECT RAISE(ABORT, 'synthetic summary failure'); END;",
            )?;
            scope.commit()
        })
        .unwrap();
    executor.shutdown().unwrap();
    let host = open_host(directory.path());
    assert_eq!(
        host.initialize().unwrap().lifecycle(),
        RuntimeLifecycle::StartupFailed
    );
    drop(host);

    let reopened = SqliteDatabaseExecutor::open(&path).unwrap();
    reopened
        .execute(&context(), move |mut scope| {
            let owner = scope
                .scan_runs()
                .find_active_ownership(root)?
                .expect("child update must roll back");
            assert_eq!(owner.scan_run_id(), scan);
            scope.execute_batch_for_tests("DROP TRIGGER reject_summary")?;
            scope.commit()
        })
        .unwrap();
    reopened.shutdown().unwrap();

    let replacement = open_host(directory.path());
    assert_eq!(
        replacement.initialize().unwrap().lifecycle(),
        RuntimeLifecycle::Ready
    );
    let detail = replacement.get_job(job).unwrap();
    assert_eq!(detail.job().state(), JobRunState::Cancelled);
    assert_eq!(detail.job().terminal_at_ms(), Some(1_002));
    assert!(!detail.job().cancellation_requested());
    let OperationDetail::LibraryRefresh(operation) = detail.operation_detail() else {
        panic!("expected library refresh");
    };
    assert_eq!(operation.scan_runs()[0].scan_run_id(), scan);
    assert_eq!(operation.scan_runs()[0].status(), ScanRunStatus::Abandoned);
    assert_eq!(
        replacement
            .get_library_root(root)
            .unwrap()
            .last_scan()
            .unwrap()
            .status(),
        LibraryRootLastScanStatus::Abandoned
    );
    replacement.general_shutdown().unwrap();
}

#[test]
fn startup_recovery_failure_prevents_ready() {
    let directory = tempfile::tempdir().expect("tempdir");
    let host = open_host(&directory.path().join("data"));
    host.initialize().expect("initial ready");
    host.general_shutdown().expect("initial shutdown");

    let connection =
        rusqlite::Connection::open(directory.path().join("data").join("argus.sqlite3"))
            .expect("raw database");
    connection
        .execute_batch(
            "INSERT INTO library_source
                (library_source_id, source_provider_type, display_name, provider_config,
                 config_revision, created_at, updated_at)
             VALUES
                ('33333333333333333333333333333333', 'local_filesystem', 'Local Filesystem',
                 '{\"schema_version\":1,\"config\":{}}', 1, 'now', 'now');
             INSERT INTO library_root
                (library_root_id, library_source_id, root_locator, display_name,
                 safe_location_presentation, availability_status, config_revision,
                 created_at, updated_at)
             VALUES
                ('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', '33333333333333333333333333333333',
                 '/library/A', 'A', '/library/A', 'available', 1, 'now', 'now');
             INSERT INTO job_run
                (job_run_id, operation_type, state, created_at, cancellation_requested)
             VALUES ('11111111111111111111111111111111', 'library_scan', 'running', 1000, 0);
             INSERT INTO library_scan_admission_context
                (job_run_id, invocation_kind, retry_source_job_run_id, scan_all_request_identity)
             VALUES ('11111111111111111111111111111111', 'initial_scan_all', NULL, 'startup-failure');
             INSERT INTO scan_run
                (scan_run_id, job_run_id, historical_library_root_id, root_locator,
                 root_display_name, safe_location_display, source_config_revision,
                 root_config_revision, status, started_at)
             VALUES ('22222222222222222222222222222222', '11111111111111111111111111111111',
                 'not-a-root-id', '/library/A', 'A', '/library/A', 1, 1, 'running', 1000);",
        )
        .expect("seed corrupt stale job");
    drop(connection);

    let executor =
        SqliteDatabaseExecutor::open(directory.path().join("data").join("argus.sqlite3"))
            .expect("database");
    assert!(
        SqliteJobsQueries::new(executor.clone())
            .list_stale_library_scan_jobs(&context())
            .is_err(),
        "malformed root id must fail the stale query"
    );
    executor.shutdown().expect("shutdown");

    let replacement = open_host(&directory.path().join("data"));
    assert_eq!(
        replacement
            .initialize()
            .expect("startup result")
            .lifecycle(),
        RuntimeLifecycle::StartupFailed
    );
}

#[test]
fn generic_startup_recovery_terminalizes_every_supported_operation_type() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor =
        SqliteDatabaseExecutor::open(directory.path().join("argus.sqlite3")).expect("database");
    let operation_types = [
        OPERATION_TYPE_LIBRARY_SCAN,
        OPERATION_TYPE_LIBRARY_REFRESH,
        OPERATION_TYPE_GAME_REFRESH,
        OPERATION_TYPE_LIBRARY_RESOLUTION_REFRESH,
    ];
    let job_ids = executor
        .execute(&context(), move |mut scope| {
            let mut job_ids = Vec::new();
            for (index, operation_type) in operation_types.iter().enumerate() {
                let job = scope
                    .job_runs()
                    .insert(NewJobRun::new(*operation_type, 2_000 + index as i64))?;
                scope
                    .job_runs()
                    .set_state(job, JobRunState::Running, 2_001 + index as i64)?;
                job_ids.push(job);
            }
            scope.commit()?;
            Ok::<_, argus_application::ApplicationPortError>(job_ids)
        })
        .expect("seed supported operation types");

    let queries = SqliteJobsQueries::new(executor.clone());
    let stale = queries
        .list_stale_operation_jobs(&context())
        .expect("list generic stale jobs");
    assert_eq!(stale.len(), operation_types.len());
    assert_eq!(
        stale
            .iter()
            .map(|job| job.operation_type())
            .collect::<Vec<_>>(),
        operation_types.to_vec()
    );

    StaleOperationRecoveryHandler::new(queries, executor.clone())
        .handle(&context())
        .expect("generic recovery");

    let connection = rusqlite::Connection::open(directory.path().join("argus.sqlite3"))
        .expect("inspect database");
    for job_id in job_ids {
        let state: String = connection
            .query_row(
                "SELECT state FROM job_run WHERE job_run_id = ?1",
                [job_id.to_string()],
                |row| row.get(0),
            )
            .expect("read recovered state");
        assert_eq!(state, "abandoned");
    }
    drop(connection);
    executor.shutdown().expect("shutdown");
}

#[test]
fn generic_recovery_reconciles_running_library_refresh_children() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor =
        SqliteDatabaseExecutor::open(directory.path().join("argus.sqlite3")).expect("database");
    let (root, job, scan) = make_active_operation(&executor, OPERATION_TYPE_LIBRARY_REFRESH, false);

    StaleOperationRecoveryHandler::new(SqliteJobsQueries::new(executor.clone()), executor.clone())
        .handle(&context())
        .expect("generic recovery");

    let detail = SqliteJobsQueries::new(executor.clone())
        .get_job(&context(), job)
        .expect("get job")
        .expect("known job");
    assert_eq!(detail.job().state(), JobRunState::Abandoned);
    let OperationDetail::LibraryRefresh(operation) = detail.operation_detail() else {
        panic!("expected library refresh operation detail");
    };
    assert_eq!(
        operation
            .scan_runs()
            .iter()
            .find(|run| run.scan_run_id() == scan)
            .expect("recovered child")
            .status(),
        ScanRunStatus::Abandoned
    );

    let root_projection = SqliteLibraryRootQueries::new(executor.clone())
        .get(&context(), root)
        .expect("root query")
        .expect("known root");
    assert_eq!(
        root_projection.last_scan().expect("last scan").status(),
        LibraryRootLastScanStatus::Abandoned
    );
    executor.shutdown().expect("shutdown");
}

#[test]
fn generic_recovery_derives_library_refresh_from_terminal_children() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor =
        SqliteDatabaseExecutor::open(directory.path().join("argus.sqlite3")).expect("database");
    let (_root, job, scan) =
        make_active_operation(&executor, OPERATION_TYPE_LIBRARY_REFRESH, false);
    executor
        .execute(&context(), move |mut scope| {
            scope
                .scan_runs()
                .set_status(scan, ScanRunStatus::Complete, Some(1_002), None)?;
            scope.commit()?;
            Ok::<_, argus_application::ApplicationPortError>(())
        })
        .expect("complete child before recovery");

    StaleOperationRecoveryHandler::new(SqliteJobsQueries::new(executor.clone()), executor.clone())
        .handle(&context())
        .expect("generic recovery");

    let detail = SqliteJobsQueries::new(executor.clone())
        .get_job(&context(), job)
        .expect("get job")
        .expect("known job");
    assert_eq!(detail.job().state(), JobRunState::Completed);
    executor.shutdown().expect("shutdown");
}

#[test]
fn generic_recovery_honors_cancellation_for_library_refresh_children() {
    let directory = tempfile::tempdir().expect("tempdir");
    let executor =
        SqliteDatabaseExecutor::open(directory.path().join("argus.sqlite3")).expect("database");
    let (root, job, scan) = make_active_operation(&executor, OPERATION_TYPE_LIBRARY_REFRESH, true);

    StaleOperationRecoveryHandler::new(SqliteJobsQueries::new(executor.clone()), executor.clone())
        .handle(&context())
        .expect("generic recovery");

    let detail = SqliteJobsQueries::new(executor.clone())
        .get_job(&context(), job)
        .expect("get job")
        .expect("known job");
    assert_eq!(detail.job().state(), JobRunState::Cancelled);
    let OperationDetail::LibraryRefresh(operation) = detail.operation_detail() else {
        panic!("expected library refresh operation detail");
    };
    assert_eq!(
        operation
            .scan_runs()
            .iter()
            .find(|run| run.scan_run_id() == scan)
            .expect("recovered child")
            .status(),
        ScanRunStatus::Cancelled
    );

    let root_projection = SqliteLibraryRootQueries::new(executor.clone())
        .get(&context(), root)
        .expect("root query")
        .expect("known root");
    assert_eq!(
        root_projection.last_scan().expect("last scan").status(),
        LibraryRootLastScanStatus::Cancelled
    );
    executor.shutdown().expect("shutdown");
}
