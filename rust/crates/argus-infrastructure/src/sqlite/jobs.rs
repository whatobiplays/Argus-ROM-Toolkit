//! Typed SQLite adapters for Slice 002 job, scan, admission-target, and
//! source-entry state.

use argus_application::BackgroundOperationStopReason;
use argus_application::{
    ActiveScanOwnership, ApplicationError, ApplicationPortError, ArchitectureClass,
    DiagnosticStage, ErrorCode, FailureRole, GameId, JobControlAvailability, JobDetail,
    JobProgress, JobRunId, JobRunProjection, JobRunRepository, JobRunState, JobSummary,
    JobSummaryPage, JobsQueries, LibraryRefreshHistoryError, LibraryRefreshJobDetail,
    LibraryRefreshTrigger, LibraryRootId, LibraryRootLastScanStatus, LibraryRootLastScanSummary,
    LibraryScanAdmissionContext, LibraryScanAdmissionContextRepository,
    LibraryScanAdmissionExclusion, LibraryScanAllRequestIdentity, LibraryScanAllRequestLookup,
    LibraryScanInvocationKind, LibraryScanJobDetail, LibraryScanRootSummary, LibraryScanTarget,
    LibraryScanTargetEligibility, LibraryScanTargetExclusionReason, LibraryScanTargetKind,
    LibraryScanTargetRepository, MigrationOutcome, NativeIdentityMatch, NewJobRun,
    NewLibraryScanAdmissionContext, NewLibraryScanTarget, NewScanRun, NewSourceEntry,
    OPERATION_TYPE_GAME_REFRESH, OPERATION_TYPE_LIBRARY_REFRESH,
    OPERATION_TYPE_LIBRARY_RESOLUTION_REFRESH, OPERATION_TYPE_LIBRARY_SCAN, OperationContext,
    OperationHandle, PathClass, PersistedSettingsReason, PersistenceError, PlatformClass,
    RefreshMode, RefreshProgressFacts, RelativeSourceLocator, SafeContext, SafeContextField,
    SafeContextValue, ScanAdmissionReference, ScanProgressFacts, ScanRunId, ScanRunProjection,
    ScanRunRepository, ScanRunStatus, SettingsDomain, SourceEntryClassification,
    SourceEntryCoordinates, SourceEntryId, SourceEntryKind, SourceEntryRecord,
    SourceEntryRepository, SourceLocatorKey, StaleLibraryScanJob, StaleLibraryScanQueries,
    StaleLibraryScanRun, StaleOperationJob, StaleOperationQueries, StartLibraryScanAllResult,
    TechnicalClass, TraceId, Version, evaluate_retry_eligibility,
};
#[cfg(feature = "test-support")]
use std::sync::Arc;

use rusqlite::OptionalExtension;

use super::appearance::map_executor_error;
use super::connection::SqliteConnection;
use super::errors::SqliteOperationError;
#[cfg(feature = "test-support")]
use super::executor::ObserverCancellationHandle;
use super::executor::SqliteDatabaseExecutor;
use super::logical::finalize_sources;
#[cfg(any(feature = "observer-measurement", feature = "observer-v1"))]
use super::observer::ObserverV1ResourceLimits;
use super::unit_of_work::SqliteUnitOfWork;

type RootLastScanRaw = (
    Option<String>,
    Option<String>,
    Option<String>,
    Option<i64>,
    Option<i64>,
);

use argus_application::{
    ProviderId, RefreshIssueFact, RefreshIssueKind, RefreshIssueReason, RefreshIssueRepository,
    RefreshIssueSummary,
};

/// Transaction-scoped durable Library-refresh issue repository.
pub struct SqliteRefreshIssueRepository<'scope, 'connection> {
    work: &'scope mut SqliteUnitOfWork<'connection>,
}

impl<'scope, 'connection> SqliteRefreshIssueRepository<'scope, 'connection> {
    pub(crate) fn new(work: &'scope mut SqliteUnitOfWork<'connection>) -> Self {
        Self { work }
    }
}

impl RefreshIssueRepository for SqliteRefreshIssueRepository<'_, '_> {
    fn replace_for_job(
        &mut self,
        job_run_id: JobRunId,
        summary: &RefreshIssueSummary,
    ) -> Result<(), PersistenceError> {
        let facts = summary.facts();
        if facts.len() > RefreshIssueSummary::MAX_FACTS {
            return Err(PersistenceError::CorruptOrIncompatible);
        }
        // Encode and validate the complete projection before mutating durable
        // state so a rejected summary never leaves a partial replacement.
        let mut encoded = Vec::with_capacity(facts.len());
        let mut checked_total = 0_u64;
        for fact in facts {
            let occurrences = i64::try_from(fact.occurrences())
                .map_err(|_| PersistenceError::CorruptOrIncompatible)?;
            checked_total = checked_total
                .checked_add(fact.occurrences())
                .ok_or(PersistenceError::CorruptOrIncompatible)?;
            encoded.push((
                fact.kind().as_str().to_owned(),
                fact.reason().as_str().to_owned(),
                fact.provider_id()
                    .map(|provider| provider.as_str().to_owned()),
                occurrences,
            ));
        }
        if checked_total != summary.issue_count() {
            return Err(PersistenceError::CorruptOrIncompatible);
        }
        let issue_count = i64::try_from(summary.issue_count())
            .map_err(|_| PersistenceError::CorruptOrIncompatible)?;
        let job_run_id_text = job_run_id.to_string();
        let transaction = self.work.transaction_mut()?;
        transaction
            .execute(
                "DELETE FROM library_refresh_issue_fact WHERE job_run_id = ?1",
                [&job_run_id_text],
            )
            .map_err(map_persistence_operation_error)?;
        transaction
            .execute(
                "DELETE FROM library_refresh_issue_summary WHERE job_run_id = ?1",
                [&job_run_id_text],
            )
            .map_err(map_persistence_operation_error)?;
        transaction
            .execute(
                "INSERT INTO library_refresh_issue_summary (job_run_id, issue_count)
                 VALUES (?1, ?2)",
                rusqlite::params![job_run_id_text, issue_count],
            )
            .map_err(map_persistence_operation_error)?;
        for (ordinal, (kind, reason, provider, occurrences)) in encoded.iter().enumerate() {
            let ordinal =
                i64::try_from(ordinal).map_err(|_| PersistenceError::CorruptOrIncompatible)?;
            transaction
                .execute(
                    "INSERT INTO library_refresh_issue_fact
                        (job_run_id, issue_ordinal, issue_kind, issue_reason, provider_id, occurrences)
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                    rusqlite::params![job_run_id_text, ordinal, kind, reason, provider, occurrences],
                )
                .map_err(map_persistence_operation_error)?;
        }
        Ok(())
    }
}

/// Transaction-scoped generic job-run repository.
pub struct SqliteJobRunRepository<'scope, 'connection> {
    work: &'scope mut SqliteUnitOfWork<'connection>,
}

impl<'scope, 'connection> SqliteJobRunRepository<'scope, 'connection> {
    pub(crate) fn new(work: &'scope mut SqliteUnitOfWork<'connection>) -> Self {
        Self { work }
    }
}

impl JobRunRepository for SqliteJobRunRepository<'_, '_> {
    fn insert(&mut self, new: NewJobRun) -> Result<JobRunId, PersistenceError> {
        let transaction = self.work.transaction_mut()?;
        // Non-refresh jobs use the schema's default scope version `0`. Refresh
        // admissions explicitly write `1` so their requested-scope manifest is required.
        let created: String = (if new.operation_type() == OPERATION_TYPE_LIBRARY_REFRESH {
            transaction.query_row(
                "INSERT INTO job_run
                    (job_run_id, operation_type, state, created_at, queued_at,
                     library_refresh_scope_version)
                 VALUES (lower(hex(randomblob(16))), ?1, 'queued', ?2, ?2, 1)
                 RETURNING job_run_id",
                rusqlite::params![new.operation_type(), new.created_at_ms()],
                |row| row.get(0),
            )
        } else {
            transaction.query_row(
                "INSERT INTO job_run
                    (job_run_id, operation_type, state, created_at, queued_at)
                 VALUES (lower(hex(randomblob(16))), ?1, 'queued', ?2, ?2)
                 RETURNING job_run_id",
                rusqlite::params![new.operation_type(), new.created_at_ms()],
                |row| row.get(0),
            )
        })
        .map_err(map_persistence_operation_error)?;
        parse_job_run_id(created)
    }

    fn insert_library_refresh_intent(
        &mut self,
        job_run_id: JobRunId,
        trigger: LibraryRefreshTrigger,
        mode: RefreshMode,
        requested_root_ids: &[LibraryRootId],
    ) -> Result<(), PersistenceError> {
        let mut requested_ids = requested_root_ids
            .iter()
            .map(ToString::to_string)
            .collect::<Vec<_>>();
        requested_ids.sort();
        if requested_ids.is_empty() || requested_ids.windows(2).any(|pair| pair[0] == pair[1]) {
            return Err(PersistenceError::ConstraintViolation);
        }
        let requested_root_ids_json =
            serde_json::to_string(&requested_ids).map_err(|_| PersistenceError::Internal)?;
        self.work
            .transaction_mut()?
            .execute(
                "INSERT INTO library_refresh_intent
                    (job_run_id, trigger_kind, trigger_root_id, mode,
                     requested_root_ids_json)
                 VALUES (?1, ?2, ?3, ?4, ?5)",
                rusqlite::params![
                    job_run_id.to_string(),
                    trigger.kind(),
                    trigger.root_id().map(|root_id| root_id.to_string()),
                    mode.as_str(),
                    requested_root_ids_json,
                ],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(())
    }

    fn insert_game_refresh_intent(
        &mut self,
        job_run_id: JobRunId,
        game_ids: &[GameId],
        mode: RefreshMode,
    ) -> Result<(), PersistenceError> {
        let game_ids = game_ids
            .iter()
            .map(ToString::to_string)
            .collect::<Vec<_>>()
            .join(",");
        self.work
            .transaction_mut()?
            .execute(
                "INSERT INTO game_refresh_intent (job_run_id, game_ids, mode)
                 VALUES (?1, ?2, ?3)",
                rusqlite::params![job_run_id.to_string(), game_ids, mode.as_str()],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(())
    }

    fn insert_library_resolution_refresh_intent(
        &mut self,
        job_run_id: JobRunId,
        settings_revision: u64,
    ) -> Result<(), PersistenceError> {
        self.work
            .transaction_mut()?
            .execute(
                "INSERT INTO library_resolution_refresh_intent
                    (job_run_id, settings_revision)
                 VALUES (?1, ?2)",
                rusqlite::params![job_run_id.to_string(), settings_revision as i64],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(())
    }

    fn insert_retry_link(
        &mut self,
        source_job_run_id: JobRunId,
        successor_job_run_id: JobRunId,
    ) -> Result<(), PersistenceError> {
        self.work
            .transaction_mut()?
            .execute(
                "INSERT INTO job_retry_link (source_job_run_id, successor_job_run_id)
                 VALUES (?1, ?2)",
                rusqlite::params![
                    source_job_run_id.to_string(),
                    successor_job_run_id.to_string(),
                ],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(())
    }

    fn request_cancellation(
        &mut self,
        job_run_id: JobRunId,
    ) -> Result<Option<bool>, PersistenceError> {
        let transaction = self.work.transaction_mut()?;
        let current: Option<(String, i64)> = transaction
            .query_row(
                "SELECT state, cancellation_requested
                 FROM job_run WHERE job_run_id = ?1",
                [job_run_id.to_string()],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()
            .map_err(map_persistence_operation_error)?;
        let Some((state, cancellation_requested)) = current else {
            return Ok(None);
        };
        let state = JobRunState::try_from(state.as_str())
            .map_err(|_| PersistenceError::CorruptOrIncompatible)?;
        if state.is_terminal() || cancellation_requested != 0 {
            return Ok(Some(false));
        }
        let changed = transaction
            .execute(
                "UPDATE job_run SET cancellation_requested = 1 WHERE job_run_id = ?1",
                [job_run_id.to_string()],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(Some(changed == 1))
    }

    fn finish_queued_before_execution(
        &mut self,
        job_run_id: JobRunId,
        reason: BackgroundOperationStopReason,
        timestamp_ms: i64,
    ) -> Result<Option<BackgroundOperationStopReason>, PersistenceError> {
        use BackgroundOperationStopReason::CancellationRequested;

        // A cancellation may have committed before its notification reached
        // the manager. Shutdown can also request a stop without setting the flag.
        self.work
            .transaction_mut()?
            .query_row(
                "UPDATE job_run
                 SET state = CASE WHEN cancellation_requested = 1 OR ?1
                                  THEN 'cancelled' ELSE 'failed' END,
                     completed_at = ?2,
                     terminal_error_code = NULL,
                     terminal_safe_context = NULL
                 WHERE job_run_id = ?3 AND state = 'queued'
                 RETURNING state = 'cancelled'",
                rusqlite::params![
                    reason == CancellationRequested,
                    timestamp_ms,
                    job_run_id.to_string()
                ],
                |row| {
                    Ok(if row.get::<_, bool>(0)? {
                        CancellationRequested
                    } else {
                        reason
                    })
                },
            )
            .optional()
            .map_err(map_persistence_operation_error)
    }

    fn set_state(
        &mut self,
        job_run_id: JobRunId,
        state: JobRunState,
        timestamp_ms: i64,
    ) -> Result<bool, PersistenceError> {
        let transaction = self.work.transaction_mut()?;
        let changed = transaction
            .execute(
                "UPDATE job_run
                 SET state = ?1,
                     queued_at = COALESCE(queued_at, ?2),
                     started_at = COALESCE(started_at, CASE WHEN ?3 = 1 THEN ?2 END),
                     completed_at = CASE WHEN ?4 = 1 THEN ?2 ELSE completed_at END
                 WHERE job_run_id = ?5",
                rusqlite::params![
                    state.as_str(),
                    timestamp_ms,
                    i64::from(state == JobRunState::Running || state == JobRunState::Preparing),
                    i64::from(state.is_terminal()),
                    job_run_id.to_string(),
                ],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(changed == 1)
    }

    fn set_progress(
        &mut self,
        _job_run_id: JobRunId,
        progress: &JobProgress,
    ) -> Result<bool, PersistenceError> {
        let transaction = self.work.transaction_mut()?;
        let changed = transaction
            .execute(
                "UPDATE job_run
                 SET current_phase = ?1,
                     completed_units = ?2,
                     total_units = ?3,
                     status_key = ?4
                 WHERE job_run_id = ?5",
                rusqlite::params![
                    progress.phase(),
                    progress.completed_units().map(|value| value as i64),
                    progress.total_units().map(|value| value as i64),
                    progress.status_key(),
                    progress.job_run_id().to_string(),
                ],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(changed == 1)
    }

    fn set_terminal_failure(
        &mut self,
        job_run_id: JobRunId,
        state: JobRunState,
        terminal_error_code: Option<String>,
        terminal_safe_context: Option<String>,
        timestamp_ms: i64,
    ) -> Result<bool, PersistenceError> {
        let transaction = self.work.transaction_mut()?;
        let changed = transaction
            .execute(
                "UPDATE job_run
                 SET state = ?1,
                     completed_at = ?2,
                     terminal_error_code = ?3,
                     terminal_safe_context = ?4
                 WHERE job_run_id = ?5",
                rusqlite::params![
                    state.as_str(),
                    timestamp_ms,
                    terminal_error_code,
                    terminal_safe_context,
                    job_run_id.to_string(),
                ],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(changed == 1)
    }
}

/// Transaction-scoped per-root scan-run repository.
pub struct SqliteScanRunRepository<'scope, 'connection> {
    work: &'scope mut SqliteUnitOfWork<'connection>,
}

impl<'scope, 'connection> SqliteScanRunRepository<'scope, 'connection> {
    pub(crate) fn new(work: &'scope mut SqliteUnitOfWork<'connection>) -> Self {
        Self { work }
    }
}

impl ScanRunRepository for SqliteScanRunRepository<'_, '_> {
    fn insert(&mut self, new: NewScanRun) -> Result<ScanRunId, PersistenceError> {
        let transaction = self.work.transaction_mut()?;
        let created: String = transaction
            .query_row(
                "INSERT INTO scan_run
                    (scan_run_id, job_run_id, historical_library_root_id, root_locator,
                     root_display_name, safe_location_display, source_config_revision,
                     root_config_revision, status, started_at)
                 VALUES (lower(hex(randomblob(16))), ?1, ?2, ?3, ?4, ?5, ?6, ?7, 'running', ?8)
                 RETURNING scan_run_id",
                rusqlite::params![
                    new.job_run_id().to_string(),
                    new.library_root_id().to_string(),
                    new.root_locator().as_provider_value(),
                    new.display_name(),
                    new.safe_location_display(),
                    i64::from(new.source_config_revision()),
                    i64::from(new.root_config_revision()),
                    new.started_at_ms(),
                ],
                |row| row.get(0),
            )
            .map_err(map_persistence_operation_error)?;
        parse_scan_run_id(created)
    }

    fn set_status(
        &mut self,
        scan_run_id: ScanRunId,
        status: ScanRunStatus,
        completed_at_ms: Option<i64>,
        failure_reason: Option<String>,
    ) -> Result<bool, PersistenceError> {
        let transaction = self.work.transaction_mut()?;
        let changed = transaction
            .execute(
                "UPDATE scan_run
                 SET status = ?1, completed_at = ?2, failure_reason = ?3
                 WHERE scan_run_id = ?4",
                rusqlite::params![
                    status.as_str(),
                    completed_at_ms,
                    failure_reason,
                    scan_run_id.to_string(),
                ],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(changed == 1)
    }

    fn set_progress_facts(
        &mut self,
        scan_run_id: ScanRunId,
        entries_observed: u64,
        entries_committed: u64,
        issue_count: u64,
    ) -> Result<bool, PersistenceError> {
        let changed = self
            .work
            .transaction_mut()?
            .execute(
                "UPDATE scan_run
                 SET entries_observed = ?1, entries_committed = ?2, issue_count = ?3
                 WHERE scan_run_id = ?4",
                rusqlite::params![
                    entries_observed as i64,
                    entries_committed as i64,
                    issue_count as i64,
                    scan_run_id.to_string(),
                ],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(changed == 1)
    }

    fn find_active_ownership(
        &mut self,
        library_root_id: LibraryRootId,
    ) -> Result<Option<ActiveScanOwnership>, PersistenceError> {
        let transaction = self.work.transaction_mut()?;
        let row: Option<(String, String, i64)> = transaction
            .query_row(
                "SELECT s.job_run_id, s.scan_run_id,
                        (SELECT COUNT(*) FROM scan_run s2
                          WHERE s2.job_run_id = s.job_run_id AND s2.status = 'running')
                 FROM scan_run s
                 WHERE s.historical_library_root_id = ?1 AND s.status = 'running'
                 ORDER BY s.started_at ASC, s.scan_run_id ASC
                 LIMIT 1",
                [library_root_id.to_string()],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .optional()
            .map_err(map_persistence_operation_error)?;
        row.map(|(job_run_id, scan_run_id, count)| {
            Ok(ActiveScanOwnership::new(
                parse_job_run_id(job_run_id)?,
                parse_scan_run_id(scan_run_id)?,
                count as u32,
            ))
        })
        .transpose()
    }

    fn find_last_scan(
        &mut self,
        library_root_id: LibraryRootId,
    ) -> Result<Option<LibraryRootLastScanSummary>, PersistenceError> {
        let transaction = self.work.transaction_mut()?;
        let raw: Option<RootLastScanRaw> = transaction
            .query_row(
                "SELECT last_scan_scan_run_id, last_scan_job_run_id, last_scan_status,
                        last_scan_started_at, last_scan_completed_at
                 FROM library_root WHERE library_root_id = ?1",
                [library_root_id.to_string()],
                |row| {
                    Ok((
                        row.get(0)?,
                        row.get(1)?,
                        row.get(2)?,
                        row.get(3)?,
                        row.get(4)?,
                    ))
                },
            )
            .optional()
            .map_err(map_persistence_operation_error)?;
        let Some((scan_run_id, job_run_id, status, started_at, completed_at)) = raw else {
            return Ok(None);
        };
        let (Some(scan_run_id), Some(job_run_id), Some(status), Some(started_at)) =
            (scan_run_id, job_run_id, status, started_at)
        else {
            return Ok(None);
        };
        let status = match status.as_str() {
            "complete" => LibraryRootLastScanStatus::Complete,
            "partial" => LibraryRootLastScanStatus::Partial,
            "unavailable" => LibraryRootLastScanStatus::Unavailable,
            "cancelled" => LibraryRootLastScanStatus::Cancelled,
            "failed" => LibraryRootLastScanStatus::Failed,
            "abandoned" => LibraryRootLastScanStatus::Abandoned,
            _ => return Err(PersistenceError::CorruptOrIncompatible),
        };
        Ok(Some(LibraryRootLastScanSummary::new(
            scan_run_id,
            job_run_id,
            status,
            started_at,
            completed_at,
        )))
    }

    fn list_by_job(
        &mut self,
        job_run_id: JobRunId,
    ) -> Result<Vec<ScanRunProjection>, PersistenceError> {
        let transaction = self.work.transaction_mut()?;
        let mut statement = transaction
            .prepare(
                "SELECT scan_run_id, job_run_id, historical_library_root_id,
                        root_display_name, safe_location_display, status,
                        started_at, completed_at, failure_reason
                 FROM scan_run WHERE job_run_id = ?1
                 ORDER BY historical_library_root_id ASC",
            )
            .map_err(map_persistence_operation_error)?;
        let rows = statement
            .query_map([job_run_id.to_string()], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, String>(4)?,
                    row.get::<_, String>(5)?,
                    row.get::<_, i64>(6)?,
                    row.get::<_, Option<i64>>(7)?,
                    row.get::<_, Option<String>>(8)?,
                ))
            })
            .map_err(map_persistence_operation_error)?;
        let raw = rows
            .collect::<Result<Vec<_>, _>>()
            .map_err(map_persistence_operation_error)?;
        raw.into_iter()
            .map(
                |(scan_run_id, job, root, display, safe, status, started, completed, reason)| {
                    Ok(ScanRunProjection::new(
                        parse_scan_run_id(scan_run_id)?,
                        parse_job_run_id(job)?,
                        parse_root_id(root)?,
                        display,
                        safe,
                        parse_scan_status(&status)?,
                        started,
                        completed,
                        reason,
                    ))
                },
            )
            .collect()
    }
}

/// Transaction-scoped source-entry repository.
pub struct SqliteSourceEntryRepository<'scope, 'connection> {
    work: &'scope mut SqliteUnitOfWork<'connection>,
}

impl<'scope, 'connection> SqliteSourceEntryRepository<'scope, 'connection> {
    pub(crate) fn new(work: &'scope mut SqliteUnitOfWork<'connection>) -> Self {
        Self { work }
    }

    fn parse_source_ids(raw: Vec<String>) -> Result<Vec<SourceEntryId>, PersistenceError> {
        raw.into_iter().map(parse_source_entry_id).collect()
    }
}

impl SourceEntryRepository for SqliteSourceEntryRepository<'_, '_> {
    fn upsert(&mut self, entry: NewSourceEntry) -> Result<SourceEntryId, PersistenceError> {
        let (relative_locator, locator_key, provider_native_identity, source_fingerprint) =
            match entry.coordinates() {
                SourceEntryCoordinates::Provider {
                    relative_locator,
                    locator_key,
                    provider_native_identity,
                    source_fingerprint,
                } => (
                    relative_locator,
                    locator_key,
                    provider_native_identity.as_deref(),
                    source_fingerprint.as_deref(),
                ),
                SourceEntryCoordinates::Derived { .. } => {
                    return Err(PersistenceError::ConstraintViolation);
                }
            };
        let transaction = self.work.transaction_mut()?;
        let created: String = transaction
            .query_row(
                "INSERT INTO source_entry
                    (source_entry_id, library_root_id, parent_source_entry_id,
                     coordinate_kind, relative_locator, locator_key,
                     display_name, display_location,
                     kind, classification, provider_native_identity, source_fingerprint,
                     derived_locator, derived_entry_key, derived_fingerprint,
                     derivation_transformation_id, derivation_revision,
                     last_observed_scan_id, created_at, updated_at)
                 VALUES (lower(hex(randomblob(16))), ?1, ?2, 'provider', ?3, ?4, ?5, ?6, ?7, ?8,
                         ?9, ?10, NULL, NULL, NULL, NULL, NULL, ?11, ?12, ?12)
                 ON CONFLICT(library_root_id, locator_key)
                     WHERE coordinate_kind = 'provider' DO UPDATE SET
                     parent_source_entry_id = excluded.parent_source_entry_id,
                     coordinate_kind = excluded.coordinate_kind,
                     relative_locator = excluded.relative_locator,
                     display_name = excluded.display_name,
                     display_location = excluded.display_location,
                     kind = excluded.kind,
                     classification = excluded.classification,
                     provider_native_identity = excluded.provider_native_identity,
                     source_fingerprint = excluded.source_fingerprint,
                     derived_locator = NULL,
                     derived_entry_key = NULL,
                     derived_fingerprint = NULL,
                     derivation_transformation_id = NULL,
                     derivation_revision = NULL,
                     last_observed_scan_id = excluded.last_observed_scan_id,
                     updated_at = excluded.updated_at
                 RETURNING source_entry_id",
                rusqlite::params![
                    entry.library_root_id().to_string(),
                    entry.parent_source_entry_id().map(|id| id.to_string()),
                    relative_locator.as_provider_value(),
                    locator_key.as_provider_value(),
                    entry.display_name(),
                    entry.display_location(),
                    entry.kind().as_str(),
                    entry.classification().as_str(),
                    provider_native_identity,
                    source_fingerprint,
                    entry.last_observed_scan_id().to_string(),
                    crate::sqlite::migrations::timestamp(),
                ],
                |row| row.get(0),
            )
            .map_err(map_persistence_operation_error)?;
        parse_source_entry_id(created)
    }

    fn upsert_derived(&mut self, entry: NewSourceEntry) -> Result<SourceEntryId, PersistenceError> {
        let (
            derived_locator,
            derived_entry_key,
            derived_fingerprint,
            transformation_id,
            transformation_revision,
        ) = match entry.coordinates() {
            SourceEntryCoordinates::Derived {
                derived_locator,
                derived_entry_key,
                derived_fingerprint,
                transformation_id,
                transformation_revision,
            } => (
                derived_locator,
                derived_entry_key,
                derived_fingerprint,
                transformation_id,
                *transformation_revision,
            ),
            SourceEntryCoordinates::Provider { .. } => {
                return Err(PersistenceError::ConstraintViolation);
            }
        };
        let source_entry_id = entry
            .source_entry_id()
            .ok_or(PersistenceError::ConstraintViolation)?;
        let parent_source_entry_id = entry
            .parent_source_entry_id()
            .ok_or(PersistenceError::ConstraintViolation)?;
        if transformation_revision == 0 {
            return Err(PersistenceError::ConstraintViolation);
        }

        let transaction = self.work.transaction_mut()?;
        let created: String = transaction
            .query_row(
                "INSERT INTO source_entry
                    (source_entry_id, library_root_id, parent_source_entry_id,
                     coordinate_kind, relative_locator, locator_key,
                     display_name, display_location, kind, classification,
                     provider_native_identity, source_fingerprint,
                     derived_locator, derived_entry_key, derived_fingerprint,
                     derivation_transformation_id, derivation_revision,
                     last_observed_scan_id, created_at, updated_at)
                 VALUES (?1, ?2, ?3, 'derived', NULL, NULL, ?4, ?5, ?6, ?7,
                         NULL, NULL, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15)
                 ON CONFLICT(
                     parent_source_entry_id,
                     derivation_transformation_id,
                     derivation_revision,
                     derived_entry_key
                 ) WHERE coordinate_kind = 'derived' DO UPDATE SET
                     relative_locator = NULL,
                     locator_key = NULL,
                     provider_native_identity = NULL,
                     source_fingerprint = NULL,
                     derived_locator = excluded.derived_locator,
                     derived_fingerprint = excluded.derived_fingerprint,
                     display_name = excluded.display_name,
                     display_location = excluded.display_location,
                     kind = excluded.kind,
                     classification = excluded.classification,
                     last_observed_scan_id = excluded.last_observed_scan_id,
                     updated_at = excluded.updated_at
                 RETURNING source_entry_id",
                rusqlite::params![
                    source_entry_id.to_string(),
                    entry.library_root_id().to_string(),
                    parent_source_entry_id.to_string(),
                    entry.display_name(),
                    entry.display_location(),
                    entry.kind().as_str(),
                    entry.classification().as_str(),
                    derived_locator.as_transformation_value(),
                    derived_entry_key.as_transformation_value(),
                    derived_fingerprint.as_transformation_value(),
                    transformation_id,
                    transformation_revision,
                    entry.last_observed_scan_id().to_string(),
                    entry.created_at(),
                    entry.updated_at(),
                ],
                |row| row.get(0),
            )
            .map_err(map_persistence_operation_error)?;
        parse_source_entry_id(created)
    }

    fn library_root_id_for_entry(
        &mut self,
        source_entry_id: SourceEntryId,
    ) -> Result<LibraryRootId, PersistenceError> {
        let raw: Option<String> = self
            .work
            .transaction_mut()?
            .query_row(
                "SELECT library_root_id FROM source_entry WHERE source_entry_id = ?1",
                rusqlite::params![source_entry_id.to_string()],
                |row| row.get(0),
            )
            .optional()
            .map_err(map_persistence_operation_error)?;
        let raw = raw.ok_or(PersistenceError::CorruptOrIncompatible)?;
        LibraryRootId::try_from(raw.as_str()).map_err(|_| PersistenceError::CorruptOrIncompatible)
    }

    fn find_by_locator_key(
        &mut self,
        library_root_id: LibraryRootId,
        locator_key: &SourceLocatorKey,
    ) -> Result<Option<SourceEntryRecord>, PersistenceError> {
        let raw = self
            .work
            .transaction_mut()?
            .query_row(
                "SELECT source_entry_id, parent_source_entry_id, coordinate_kind,
                        relative_locator, locator_key, display_name, display_location,
                        kind, classification, provider_native_identity, source_fingerprint,
                        derived_locator, derived_entry_key, derived_fingerprint,
                        derivation_transformation_id, derivation_revision,
                        last_observed_scan_id
                 FROM source_entry
                 WHERE library_root_id = ?1
                   AND coordinate_kind = 'provider'
                   AND locator_key = ?2",
                rusqlite::params![library_root_id.to_string(), locator_key.as_provider_value(),],
                source_entry_record_raw,
            )
            .optional()
            .map_err(map_persistence_operation_error)?;
        raw.map(source_entry_record_from_raw).transpose()
    }

    fn find_derived_child(
        &mut self,
        parent: SourceEntryId,
        transformation_id: &str,
        revision: u32,
        key: &argus_application::DerivedEntryKey,
    ) -> Result<Option<SourceEntryRecord>, PersistenceError> {
        let raw = self
            .work
            .transaction_mut()?
            .query_row(
                "SELECT source_entry_id, parent_source_entry_id, coordinate_kind,
                        relative_locator, locator_key, display_name, display_location,
                        kind, classification, provider_native_identity, source_fingerprint,
                        derived_locator, derived_entry_key, derived_fingerprint,
                        derivation_transformation_id, derivation_revision,
                        last_observed_scan_id
                 FROM source_entry
                 WHERE parent_source_entry_id = ?1
                   AND coordinate_kind = 'derived'
                   AND derivation_transformation_id = ?2
                   AND derivation_revision = ?3
                   AND derived_entry_key = ?4",
                rusqlite::params![
                    parent.to_string(),
                    transformation_id,
                    revision,
                    key.as_transformation_value(),
                ],
                source_entry_record_raw,
            )
            .optional()
            .map_err(map_persistence_operation_error)?;
        raw.map(source_entry_record_from_raw).transpose()
    }

    fn find_native_identity(
        &mut self,
        library_root_id: LibraryRootId,
        provider_native_identity: &str,
    ) -> Result<NativeIdentityMatch, PersistenceError> {
        let mut statement = self
            .work
            .transaction_mut()?
            .prepare(
                "SELECT source_entry_id, parent_source_entry_id, coordinate_kind,
                        relative_locator, locator_key, display_name, display_location,
                        kind, classification, provider_native_identity, source_fingerprint,
                        derived_locator, derived_entry_key, derived_fingerprint,
                        derivation_transformation_id, derivation_revision,
                        last_observed_scan_id
                 FROM source_entry
                 WHERE library_root_id = ?1
                   AND coordinate_kind = 'provider'
                   AND provider_native_identity = ?2
                 ORDER BY created_at ASC, source_entry_id ASC
                 LIMIT 2",
            )
            .map_err(map_persistence_operation_error)?;
        let rows = statement
            .query_map(
                rusqlite::params![library_root_id.to_string(), provider_native_identity],
                source_entry_record_raw,
            )
            .map_err(map_persistence_operation_error)?;
        let raw = rows
            .collect::<Result<Vec<_>, _>>()
            .map_err(map_persistence_operation_error)?;
        match raw.len() {
            0 => Ok(NativeIdentityMatch::None),
            1 => Ok(NativeIdentityMatch::Unique(source_entry_record_from_raw(
                raw.into_iter().next().expect("one row"),
            )?)),
            _ => Ok(NativeIdentityMatch::Ambiguous),
        }
    }

    fn reconcile_move(
        &mut self,
        entry: NewSourceEntry,
        existing_source_entry_id: SourceEntryId,
    ) -> Result<SourceEntryId, PersistenceError> {
        let (relative_locator, locator_key, provider_native_identity, source_fingerprint) =
            match entry.coordinates() {
                SourceEntryCoordinates::Provider {
                    relative_locator,
                    locator_key,
                    provider_native_identity,
                    source_fingerprint,
                } => (
                    relative_locator,
                    locator_key,
                    provider_native_identity.as_deref(),
                    source_fingerprint.as_deref(),
                ),
                SourceEntryCoordinates::Derived { .. } => {
                    return Err(PersistenceError::ConstraintViolation);
                }
            };
        let changed = self
            .work
            .transaction_mut()?
            .execute(
                "UPDATE source_entry
                 SET parent_source_entry_id = ?1,
                     coordinate_kind = 'provider',
                     relative_locator = ?2,
                     locator_key = ?3,
                     display_name = ?4,
                     display_location = ?5,
                     kind = ?6,
                     classification = ?7,
                     provider_native_identity = ?8,
                     source_fingerprint = ?9,
                     derived_locator = NULL,
                     derived_entry_key = NULL,
                     derived_fingerprint = NULL,
                     derivation_transformation_id = NULL,
                     derivation_revision = NULL,
                     last_observed_scan_id = ?10,
                     updated_at = ?11
                 WHERE source_entry_id = ?12 AND library_root_id = ?13",
                rusqlite::params![
                    entry.parent_source_entry_id().map(|id| id.to_string()),
                    relative_locator.as_provider_value(),
                    locator_key.as_provider_value(),
                    entry.display_name(),
                    entry.display_location(),
                    entry.kind().as_str(),
                    entry.classification().as_str(),
                    provider_native_identity,
                    source_fingerprint,
                    entry.last_observed_scan_id().to_string(),
                    crate::sqlite::migrations::timestamp(),
                    existing_source_entry_id.to_string(),
                    entry.library_root_id().to_string(),
                ],
            )
            .map_err(map_persistence_operation_error)?;
        match changed {
            1 => Ok(existing_source_entry_id),
            0 => Err(PersistenceError::Conflict),
            _ => Err(PersistenceError::CorruptOrIncompatible),
        }
    }

    fn list_children(
        &mut self,
        library_root_id: LibraryRootId,
        parent_source_entry_id: Option<SourceEntryId>,
        offset: u32,
        limit: u32,
    ) -> Result<Vec<SourceEntryRecord>, PersistenceError> {
        let mut statement = self
            .work
            .transaction_mut()?
            .prepare(
                "SELECT source_entry_id, parent_source_entry_id, coordinate_kind,
                        relative_locator, locator_key, display_name, display_location,
                        kind, classification, provider_native_identity, source_fingerprint,
                        derived_locator, derived_entry_key, derived_fingerprint,
                        derivation_transformation_id, derivation_revision,
                        last_observed_scan_id
                 FROM source_entry
                 WHERE library_root_id = ?1 AND parent_source_entry_id IS ?2
                 ORDER BY created_at ASC, source_entry_id ASC
                 LIMIT ?3 OFFSET ?4",
            )
            .map_err(map_persistence_operation_error)?;
        let rows = statement
            .query_map(
                rusqlite::params![
                    library_root_id.to_string(),
                    parent_source_entry_id.map(|id| id.to_string()),
                    i64::from(limit),
                    i64::from(offset),
                ],
                source_entry_record_raw,
            )
            .map_err(map_persistence_operation_error)?;
        let raw = rows
            .collect::<Result<Vec<_>, _>>()
            .map_err(map_persistence_operation_error)?;
        raw.into_iter().map(source_entry_record_from_raw).collect()
    }

    fn delete_subtree(
        &mut self,
        library_root_id: LibraryRootId,
        source_entry_id: SourceEntryId,
    ) -> Result<bool, PersistenceError> {
        let raw_ids: Vec<String> = {
            let mut statement = self
                .work
                .transaction_mut()?
                .prepare(
                    "WITH RECURSIVE subtree(source_entry_id) AS (
                         SELECT source_entry_id FROM source_entry
                         WHERE source_entry_id = ?2 AND library_root_id = ?1
                         UNION ALL
                         SELECT child.source_entry_id
                         FROM source_entry child
                         JOIN subtree ON child.parent_source_entry_id = subtree.source_entry_id
                         WHERE child.library_root_id = ?1
                     )
                     SELECT source_entry_id FROM subtree",
                )
                .map_err(map_persistence_operation_error)?;
            let rows = statement
                .query_map(
                    rusqlite::params![library_root_id.to_string(), source_entry_id.to_string()],
                    |row| row.get(0),
                )
                .map_err(map_persistence_operation_error)?;
            rows.collect::<Result<Vec<_>, _>>()
                .map_err(map_persistence_operation_error)?
        };
        let ids = Self::parse_source_ids(raw_ids)?;
        if ids.is_empty() {
            return Ok(false);
        }
        finalize_sources(self.work, &ids)?;
        let changed = self
            .work
            .transaction_mut()?
            .execute(
                "WITH RECURSIVE subtree(source_entry_id) AS (
                     SELECT source_entry_id FROM source_entry
                     WHERE source_entry_id = ?2 AND library_root_id = ?1
                     UNION ALL
                     SELECT child.source_entry_id
                     FROM source_entry child
                     JOIN subtree ON child.parent_source_entry_id = subtree.source_entry_id
                     WHERE child.library_root_id = ?1
                 )
                 DELETE FROM source_entry
                 WHERE source_entry_id IN (SELECT source_entry_id FROM subtree)
                   AND library_root_id = ?1",
                rusqlite::params![library_root_id.to_string(), source_entry_id.to_string()],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(changed > 0)
    }

    fn finalize_absent_scope(
        &mut self,
        library_root_id: LibraryRootId,
        parent_source_entry_id: Option<SourceEntryId>,
        observed_scan_id: ScanRunId,
    ) -> Result<u64, PersistenceError> {
        let raw_ids: Vec<String> = {
            let mut statement = self
                .work
                .transaction_mut()?
                .prepare(
                    "WITH RECURSIVE absent_root(source_entry_id) AS (
                         SELECT source_entry_id FROM source_entry
                         WHERE library_root_id = ?1
                           AND parent_source_entry_id IS ?2
                           AND last_observed_scan_id != ?3
                     ),
                     subtree(source_entry_id) AS (
                         SELECT source_entry_id FROM absent_root
                         UNION ALL
                         SELECT child.source_entry_id
                         FROM source_entry child
                         JOIN subtree ON child.parent_source_entry_id = subtree.source_entry_id
                         WHERE child.library_root_id = ?1
                     )
                     SELECT source_entry_id FROM subtree",
                )
                .map_err(map_persistence_operation_error)?;
            let rows = statement
                .query_map(
                    rusqlite::params![
                        library_root_id.to_string(),
                        parent_source_entry_id.map(|id| id.to_string()),
                        observed_scan_id.to_string(),
                    ],
                    |row| row.get(0),
                )
                .map_err(map_persistence_operation_error)?;
            rows.collect::<Result<Vec<_>, _>>()
                .map_err(map_persistence_operation_error)?
        };
        let ids = Self::parse_source_ids(raw_ids)?;
        if ids.is_empty() {
            return Ok(0);
        }
        finalize_sources(self.work, &ids)?;
        let changed = self
            .work
            .transaction_mut()?
            .execute(
                "WITH RECURSIVE absent_root(source_entry_id) AS (
                     SELECT source_entry_id FROM source_entry
                     WHERE library_root_id = ?1
                       AND parent_source_entry_id IS ?2
                       AND last_observed_scan_id != ?3
                 ),
                 subtree(source_entry_id) AS (
                     SELECT source_entry_id FROM absent_root
                     UNION ALL
                     SELECT child.source_entry_id
                     FROM source_entry child
                     JOIN subtree ON child.parent_source_entry_id = subtree.source_entry_id
                     WHERE child.library_root_id = ?1
                 )
                 DELETE FROM source_entry
                 WHERE source_entry_id IN (SELECT source_entry_id FROM subtree)
                   AND library_root_id = ?1",
                rusqlite::params![
                    library_root_id.to_string(),
                    parent_source_entry_id.map(|id| id.to_string()),
                    observed_scan_id.to_string(),
                ],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(changed as u64)
    }

    fn finalize_absent_derived_scope(
        &mut self,
        parent: SourceEntryId,
        transformation_id: &str,
        revision: u32,
        observation_run_id: argus_application::ScanRunId,
    ) -> Result<u64, PersistenceError> {
        let raw_ids: Vec<String> = {
            let mut statement = self
                .work
                .transaction_mut()?
                .prepare(
                    "WITH RECURSIVE stale_root(source_entry_id, library_root_id) AS (
                         SELECT source_entry_id, library_root_id
                         FROM source_entry
                         WHERE parent_source_entry_id = ?1
                           AND library_root_id = (
                               SELECT library_root_id
                               FROM source_entry
                               WHERE source_entry_id = ?1
                           )
                           AND coordinate_kind = 'derived'
                           AND derivation_transformation_id = ?2
                           AND derivation_revision = ?3
                           AND last_observed_scan_id != ?4
                     ),
                     subtree(source_entry_id, library_root_id) AS (
                         SELECT source_entry_id, library_root_id FROM stale_root
                         UNION ALL
                         SELECT child.source_entry_id, child.library_root_id
                         FROM source_entry child
                         JOIN subtree ON child.parent_source_entry_id = subtree.source_entry_id
                         WHERE child.library_root_id = subtree.library_root_id
                     )
                     SELECT source_entry_id FROM subtree",
                )
                .map_err(map_persistence_operation_error)?;
            let rows = statement
                .query_map(
                    rusqlite::params![
                        parent.to_string(),
                        transformation_id,
                        revision,
                        observation_run_id.to_string(),
                    ],
                    |row| row.get(0),
                )
                .map_err(map_persistence_operation_error)?;
            rows.collect::<Result<Vec<_>, _>>()
                .map_err(map_persistence_operation_error)?
        };
        let ids = Self::parse_source_ids(raw_ids)?;
        if ids.is_empty() {
            return Ok(0);
        }
        finalize_sources(self.work, &ids)?;
        // Delete the exact subtree snapshot that was finalized above. Keeping
        // one materialized ID list for both operations prevents a later query
        // edit from making persistence finalize one set of rows and delete a
        // different set.
        let changed = {
            let transaction = self.work.transaction_mut()?;
            let mut statement = transaction
                .prepare("DELETE FROM source_entry WHERE source_entry_id = ?1")
                .map_err(map_persistence_operation_error)?;
            let mut changed = 0_u64;
            for source_entry_id in &ids {
                changed += statement
                    .execute([source_entry_id.to_string()])
                    .map_err(map_persistence_operation_error)? as u64;
            }
            changed
        };
        Ok(changed)
    }

    fn delete_for_root(&mut self, library_root_id: LibraryRootId) -> Result<(), PersistenceError> {
        let raw_ids: Vec<String> = {
            let mut statement = self
                .work
                .transaction_mut()?
                .prepare("SELECT source_entry_id FROM source_entry WHERE library_root_id = ?1")
                .map_err(map_persistence_operation_error)?;
            let rows = statement
                .query_map([library_root_id.to_string()], |row| row.get(0))
                .map_err(map_persistence_operation_error)?;
            rows.collect::<Result<Vec<_>, _>>()
                .map_err(map_persistence_operation_error)?
        };
        let ids = Self::parse_source_ids(raw_ids)?;
        finalize_sources(self.work, &ids)?;
        self.work
            .transaction_mut()?
            .execute(
                "DELETE FROM source_entry WHERE library_root_id = ?1",
                [library_root_id.to_string()],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(())
    }
}

type SourceEntryRecordRaw = (
    String,
    Option<String>,
    String,
    Option<String>,
    Option<String>,
    String,
    String,
    String,
    String,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<String>,
    Option<i64>,
    String,
);

fn source_entry_record_raw(row: &rusqlite::Row<'_>) -> rusqlite::Result<SourceEntryRecordRaw> {
    Ok((
        row.get(0)?,
        row.get(1)?,
        row.get(2)?,
        row.get(3)?,
        row.get(4)?,
        row.get(5)?,
        row.get(6)?,
        row.get(7)?,
        row.get(8)?,
        row.get(9)?,
        row.get(10)?,
        row.get(11)?,
        row.get(12)?,
        row.get(13)?,
        row.get(14)?,
        row.get(15)?,
        row.get(16)?,
    ))
}

fn source_entry_record_from_raw(
    raw: SourceEntryRecordRaw,
) -> Result<SourceEntryRecord, PersistenceError> {
    let (
        id,
        parent,
        coordinate_kind,
        relative,
        key,
        display,
        location,
        kind,
        classification,
        native,
        fingerprint,
        derived_locator,
        derived_entry_key,
        derived_fingerprint,
        transformation_id,
        transformation_revision,
        observed,
    ) = raw;
    let source_entry_id = parse_source_entry_id(id)?;
    let parent_source_entry_id = parent.map(parse_source_entry_id).transpose()?;
    let kind = match kind.as_str() {
        "directory" => SourceEntryKind::Directory,
        "file" => SourceEntryKind::File,
        "link_like" => SourceEntryKind::LinkLike,
        "unknown" => SourceEntryKind::Unknown,
        _ => return Err(PersistenceError::CorruptOrIncompatible),
    };
    let classification = match classification.as_str() {
        "container" => SourceEntryClassification::Container,
        "content_candidate" => SourceEntryClassification::ContentCandidate,
        "supporting_entry" => SourceEntryClassification::SupportingEntry,
        "ignored" => SourceEntryClassification::Ignored,
        "unknown" => SourceEntryClassification::Unknown,
        _ => return Err(PersistenceError::CorruptOrIncompatible),
    };
    let coordinates = match coordinate_kind.as_str() {
        "provider" => {
            if derived_locator.is_some()
                || derived_entry_key.is_some()
                || derived_fingerprint.is_some()
                || transformation_id.is_some()
                || transformation_revision.is_some()
            {
                return Err(PersistenceError::CorruptOrIncompatible);
            }
            SourceEntryCoordinates::Provider {
                relative_locator: RelativeSourceLocator::from_provider(
                    relative.ok_or(PersistenceError::CorruptOrIncompatible)?,
                ),
                locator_key: SourceLocatorKey::from_provider(
                    key.ok_or(PersistenceError::CorruptOrIncompatible)?,
                ),
                provider_native_identity: native,
                source_fingerprint: fingerprint,
            }
        }
        "derived" => {
            if relative.is_some() || key.is_some() || native.is_some() || fingerprint.is_some() {
                return Err(PersistenceError::CorruptOrIncompatible);
            }
            let transformation_revision = transformation_revision
                .filter(|revision| *revision > 0)
                .and_then(|revision| u32::try_from(revision).ok())
                .ok_or(PersistenceError::CorruptOrIncompatible)?;
            SourceEntryCoordinates::Derived {
                derived_locator: argus_application::DerivedLocator::from_transformation(
                    derived_locator.ok_or(PersistenceError::CorruptOrIncompatible)?,
                ),
                derived_entry_key: argus_application::DerivedEntryKey::from_transformation(
                    derived_entry_key.ok_or(PersistenceError::CorruptOrIncompatible)?,
                ),
                derived_fingerprint: argus_application::DerivedFingerprint::from_transformation(
                    derived_fingerprint.ok_or(PersistenceError::CorruptOrIncompatible)?,
                ),
                transformation_id: transformation_id
                    .ok_or(PersistenceError::CorruptOrIncompatible)?,
                transformation_revision,
            }
        }
        _ => return Err(PersistenceError::CorruptOrIncompatible),
    };
    Ok(SourceEntryRecord::from_coordinates(
        source_entry_id,
        parent_source_entry_id,
        display,
        location,
        kind,
        classification,
        coordinates,
        parse_scan_run_id(observed)?,
    ))
}

/// Transaction-scoped library-scan admission-target repository.
pub struct SqliteLibraryScanTargetRepository<'scope, 'connection> {
    work: &'scope mut SqliteUnitOfWork<'connection>,
}

impl<'scope, 'connection> SqliteLibraryScanTargetRepository<'scope, 'connection> {
    pub(crate) fn new(work: &'scope mut SqliteUnitOfWork<'connection>) -> Self {
        Self { work }
    }
}

impl LibraryScanTargetRepository for SqliteLibraryScanTargetRepository<'_, '_> {
    fn insert(&mut self, target: NewLibraryScanTarget) -> Result<(), PersistenceError> {
        let exclusion = target.exclusion();
        let exclusion_error = exclusion
            .and_then(|exclusion| exclusion.application_error())
            .map(encode_exclusion_error)
            .transpose()?;
        self.work
            .transaction_mut()?
            .execute(
                "INSERT INTO library_scan_target
                    (job_run_id, target_kind, historical_library_root_id, display_name,
                     safe_location_display, scan_run_id, exclusion_reason,
                     related_job_run_id, related_scan_run_id,
                     exclusion_error_code, exclusion_error_trace_id,
                     exclusion_error_safe_context)
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)",
                rusqlite::params![
                    target.job_run_id().to_string(),
                    target.kind().as_str(),
                    target.library_root_id().to_string(),
                    target.display_name(),
                    target.safe_location_display(),
                    target.scan_run_id().map(|id| id.to_string()),
                    exclusion.map(|exclusion| exclusion.reason().as_str()),
                    exclusion.and_then(|exclusion| exclusion
                        .active_job_run_id()
                        .map(|id| id.to_string())),
                    exclusion.and_then(|exclusion| exclusion
                        .active_scan_run_id()
                        .map(|id| id.to_string())),
                    exclusion_error.as_ref().map(|error| error.0.as_str()),
                    exclusion_error.as_ref().map(|error| error.1.as_str()),
                    exclusion_error.as_ref().map(|error| error.2.as_str()),
                ],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(())
    }

    fn list_by_job(
        &mut self,
        job_run_id: JobRunId,
    ) -> Result<Vec<LibraryScanTarget>, PersistenceError> {
        let job_run_id = job_run_id.to_string();
        read_library_scan_targets(self.work.transaction_mut()?, &job_run_id)
    }
}

/// Transaction-scoped immutable LibraryScan admission-context repository.
pub struct SqliteLibraryScanAdmissionContextRepository<'scope, 'connection> {
    work: &'scope mut SqliteUnitOfWork<'connection>,
}

impl<'scope, 'connection> SqliteLibraryScanAdmissionContextRepository<'scope, 'connection> {
    pub(crate) fn new(work: &'scope mut SqliteUnitOfWork<'connection>) -> Self {
        Self { work }
    }
}

impl LibraryScanAdmissionContextRepository for SqliteLibraryScanAdmissionContextRepository<'_, '_> {
    fn insert(&mut self, new: NewLibraryScanAdmissionContext) -> Result<(), PersistenceError> {
        self.work
            .transaction_mut()?
            .execute(
                "INSERT INTO library_scan_admission_context
                    (job_run_id, invocation_kind, retry_source_job_run_id,
                     scan_all_request_identity)
                 VALUES (?1, ?2, ?3, ?4)",
                rusqlite::params![
                    new.job_run_id().to_string(),
                    new.invocation_kind().as_str(),
                    new.retry_source_job_run_id().map(|id| id.to_string()),
                    new.scan_all_request_identity().map(|id| id.as_str()),
                ],
            )
            .map_err(map_persistence_operation_error)?;
        Ok(())
    }

    fn get_by_job(
        &mut self,
        job_run_id: JobRunId,
    ) -> Result<Option<LibraryScanAdmissionContext>, PersistenceError> {
        let raw: Option<(String, Option<String>, Option<String>)> = self
            .work
            .transaction_mut()?
            .query_row(
                "SELECT invocation_kind, retry_source_job_run_id,
                        scan_all_request_identity
                 FROM library_scan_admission_context WHERE job_run_id = ?1",
                [job_run_id.to_string()],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .optional()
            .map_err(map_persistence_operation_error)?;
        let Some((invocation_kind, retry_source, scan_all_request_identity)) = raw else {
            return Ok(None);
        };
        let invocation_kind = match invocation_kind.as_str() {
            "initial_single_root" => LibraryScanInvocationKind::InitialSingleRoot,
            "retry_single_root" => LibraryScanInvocationKind::RetrySingleRoot,
            "initial_scan_all" => LibraryScanInvocationKind::InitialScanAll,
            "retry_scan_all" => LibraryScanInvocationKind::RetryScanAll,
            "initial_library_refresh" => LibraryScanInvocationKind::InitialLibraryRefresh,
            "retry_library_refresh" => LibraryScanInvocationKind::RetryLibraryRefresh,
            _ => return Err(PersistenceError::CorruptOrIncompatible),
        };
        let retry_source = retry_source.map(parse_job_run_id).transpose()?;
        let scan_all_request_identity = scan_all_request_identity
            .map(|value| {
                LibraryScanAllRequestIdentity::try_from(value.as_str())
                    .map_err(|_| PersistenceError::CorruptOrIncompatible)
            })
            .transpose()?;
        Ok(Some(match scan_all_request_identity {
            Some(identity) => LibraryScanAdmissionContext::with_scan_all_request_identity(
                job_run_id,
                invocation_kind,
                retry_source,
                identity,
            ),
            None => LibraryScanAdmissionContext::new(job_run_id, invocation_kind, retry_source),
        }))
    }
}

/// Loads all durable admission targets for one job from any live connection.
fn read_library_scan_targets(
    connection: &rusqlite::Connection,
    job_run_id: &str,
) -> Result<Vec<LibraryScanTarget>, PersistenceError> {
    let mut statement = connection
        .prepare(
            "SELECT target_kind, historical_library_root_id, display_name,
                    safe_location_display, scan_run_id, exclusion_reason,
                    related_job_run_id, related_scan_run_id,
                    exclusion_error_code, exclusion_error_trace_id,
                    exclusion_error_safe_context
             FROM library_scan_target WHERE job_run_id = ?1
             ORDER BY target_kind ASC, historical_library_root_id ASC",
        )
        .map_err(map_persistence_operation_error)?;
    let rows = statement
        .query_map([job_run_id.to_string()], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
                row.get::<_, Option<String>>(4)?,
                row.get::<_, Option<String>>(5)?,
                row.get::<_, Option<String>>(6)?,
                row.get::<_, Option<String>>(7)?,
                row.get::<_, Option<String>>(8)?,
                row.get::<_, Option<String>>(9)?,
                row.get::<_, Option<String>>(10)?,
            ))
        })
        .map_err(map_persistence_operation_error)?;
    let raw = rows
        .collect::<Result<Vec<_>, _>>()
        .map_err(map_persistence_operation_error)?;
    raw.into_iter()
        .map(
            |(
                kind,
                root,
                display,
                safe,
                scan_run_id,
                exclusion_reason,
                related_job_run_id,
                related_scan_run_id,
                exclusion_error_code,
                exclusion_error_trace_id,
                exclusion_error_safe_context,
            )| {
                let kind = match kind.as_str() {
                    "requested" => LibraryScanTargetKind::Requested,
                    "admitted" => LibraryScanTargetKind::Admitted,
                    "excluded" => LibraryScanTargetKind::Excluded,
                    _ => return Err(PersistenceError::CorruptOrIncompatible),
                };
                let exclusion = match (
                    exclusion_reason,
                    related_job_run_id,
                    related_scan_run_id,
                    exclusion_error_code,
                    exclusion_error_trace_id,
                    exclusion_error_safe_context,
                ) {
                    (Some(reason), job, scan, error_code, error_trace, error_safe) => {
                        let reason = match reason.as_str() {
                            "already_scanning" => LibraryScanTargetExclusionReason::AlreadyScanning,
                            "no_longer_configured" => {
                                LibraryScanTargetExclusionReason::NoLongerConfigured
                            }
                            "invalid_configuration" => {
                                LibraryScanTargetExclusionReason::InvalidConfiguration
                            }
                            _ => return Err(PersistenceError::CorruptOrIncompatible),
                        };
                        if reason == LibraryScanTargetExclusionReason::InvalidConfiguration {
                            let error = decode_exclusion_error(
                                error_code.as_deref(),
                                error_trace.as_deref(),
                                error_safe.as_deref(),
                            )?;
                            Some(LibraryScanAdmissionExclusion::invalid_configuration(
                                parse_root_id(root.clone())?,
                                error,
                            ))
                        } else {
                            Some(LibraryScanAdmissionExclusion::new(
                                parse_root_id(root.clone())?,
                                reason,
                                job.map(parse_job_run_id).transpose()?,
                                scan.map(parse_scan_run_id).transpose()?,
                            ))
                        }
                    }
                    (None, None, None, None, None, None) => None,
                    _ => return Err(PersistenceError::CorruptOrIncompatible),
                };
                Ok(LibraryScanTarget::new(
                    kind,
                    parse_root_id(root)?,
                    display,
                    safe,
                    scan_run_id.map(parse_scan_run_id).transpose()?,
                    exclusion,
                ))
            },
        )
        .collect()
}

/// Independent authoritative jobs query adapter.
#[derive(Clone)]
pub struct SqliteJobsQueries {
    executor: SqliteDatabaseExecutor,
    #[cfg(feature = "test-support")]
    get_job_after_parent_read_hook: Option<Arc<dyn Fn() + Send + Sync>>,
    #[cfg(feature = "test-support")]
    history_after_detail_read_hook: Option<Arc<dyn Fn() + Send + Sync>>,
}

impl SqliteJobsQueries {
    /// Creates a query adapter over an existing shared SQLite executor.
    pub const fn new(executor: SqliteDatabaseExecutor) -> Self {
        Self {
            executor,
            #[cfg(feature = "test-support")]
            get_job_after_parent_read_hook: None,
            #[cfg(feature = "test-support")]
            history_after_detail_read_hook: None,
        }
    }

    /// Installs a bounded interleaving hook for GetJob snapshot tests.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn with_get_job_after_parent_read_hook_for_tests(
        mut self,
        hook: impl Fn() + Send + Sync + 'static,
    ) -> Self {
        self.get_job_after_parent_read_hook = Some(Arc::new(hook));
        self
    }

    /// Installs a hook after one retained history detail has been assembled.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn with_history_after_detail_read_hook_for_tests(
        mut self,
        hook: impl Fn() + Send + Sync + 'static,
    ) -> Self {
        self.history_after_detail_read_hook = Some(Arc::new(hook));
        self
    }

    /// Reads complete retained history through observer-scoped cancellation.
    ///
    /// This method shares the deferred snapshot and detail projection used by
    /// the application query; its cancellation seam is available to tests.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn list_retained_library_refresh_history_for_observer_tests(
        &self,
        context: &OperationContext,
        cancellation: ObserverCancellationHandle,
    ) -> Result<Vec<JobDetail>, super::errors::SqliteExecutorError> {
        let callback_cancellation = cancellation.clone();
        let after_detail_read = self.history_after_detail_read_hook.clone();
        self.executor.with_observer_connection_for_tests(
            context.clone(),
            cancellation,
            move |connection| {
                let details = read_retained_history_snapshot(
                    connection,
                    || callback_cancellation.is_cancelled_for_tests(),
                    || {
                        if let Some(hook) = &after_detail_read {
                            hook();
                        }
                    },
                )?;
                if retained_history_has_unavailable_facts(&details) {
                    return Err(SqliteOperationError::Failed);
                }
                Ok(details)
            },
        )
    }
}

impl JobsQueries for SqliteJobsQueries {
    fn get_job(
        &self,
        context: &OperationContext,
        job_run_id: JobRunId,
    ) -> Result<Option<JobDetail>, PersistenceError> {
        #[cfg(feature = "test-support")]
        let after_parent_read = self.get_job_after_parent_read_hook.clone();

        self.executor
            .with_connection(context.clone(), move |connection| {
                #[cfg(feature = "test-support")]
                let result = with_deferred_read_snapshot(connection, |snapshot_connection| {
                    read_job_detail(snapshot_connection, &job_run_id.to_string(), move || {
                        if let Some(hook) = after_parent_read {
                            hook();
                        }
                    })
                });
                #[cfg(not(feature = "test-support"))]
                let result = with_deferred_read_snapshot(connection, |snapshot_connection| {
                    read_job_detail(snapshot_connection, &job_run_id.to_string(), || {})
                });
                result
            })
            .map_err(map_executor_error)
    }

    fn list_retained_library_refresh_history(
        &self,
        context: &OperationContext,
    ) -> Result<Vec<JobDetail>, LibraryRefreshHistoryError> {
        let details = self
            .executor
            .with_connection(context.clone(), |connection| {
                read_retained_history_snapshot(connection, || false, || {})
            })
            .map_err(map_executor_error)
            .map_err(map_library_refresh_history_error)?;

        if retained_history_has_unavailable_facts(&details) {
            return Err(LibraryRefreshHistoryError::HistoricalUnavailable);
        }
        Ok(details)
    }

    fn list_active(&self, context: &OperationContext) -> Result<Vec<JobSummary>, PersistenceError> {
        self.executor
            .with_connection(context.clone(), |connection| {
                read_job_summaries(
                    connection,
                    "SELECT job_run_id, operation_type, state, current_phase, created_at,
                            started_at, completed_at, cancellation_requested
                     FROM job_run
                     WHERE state IN ('queued', 'preparing', 'running')
                     ORDER BY created_at ASC, job_run_id ASC",
                    Vec::new(),
                )
            })
            .map_err(map_executor_error)
    }

    fn list_recent_terminal(
        &self,
        context: &OperationContext,
        offset: u32,
        page_size: u32,
    ) -> Result<JobSummaryPage, PersistenceError> {
        self.executor
            .with_connection(context.clone(), move |connection| {
                let total = connection.scalar_i64(
                    "SELECT COUNT(*) FROM job_run
                     WHERE state IN ('completed', 'completed_with_issues', 'failed',
                                     'cancelled', 'interrupted', 'abandoned')",
                )?;
                let items = read_job_summaries(
                    connection,
                    "SELECT job_run_id, operation_type, state, current_phase, created_at,
                            started_at, completed_at, cancellation_requested
                     FROM job_run
                     WHERE state IN ('completed', 'completed_with_issues', 'failed',
                                     'cancelled', 'interrupted', 'abandoned')
                     ORDER BY completed_at DESC, job_run_id DESC
                     LIMIT ?1 OFFSET ?2",
                    vec![
                        rusqlite::types::Value::Integer(i64::from(page_size)),
                        rusqlite::types::Value::Integer(i64::from(offset)),
                    ],
                )?;
                let next_offset = ((offset as u64 + items.len() as u64) < total as u64)
                    .then_some(offset + items.len() as u32);
                Ok(JobSummaryPage::new(items, total as u32, next_offset))
            })
            .map_err(map_executor_error)
    }

    fn find_retry_successor(
        &self,
        context: &OperationContext,
        job_run_id: JobRunId,
    ) -> Result<Option<JobRunId>, PersistenceError> {
        self.executor
            .with_connection(context.clone(), move |connection| {
                let raw: Option<String> = connection
                    .connection
                    .query_row(
                        "SELECT successor_job_run_id
                         FROM job_retry_link WHERE source_job_run_id = ?1",
                        [job_run_id.to_string()],
                        |row| row.get::<_, Option<String>>(0),
                    )
                    .optional()
                    .map_err(|error| super::errors::operation_error(&error))?
                    .flatten();
                raw.map(parse_job_run_id)
                    .transpose()
                    .map_err(corrupt_sqlite)
            })
            .map_err(map_executor_error)
    }

    fn list_requested_library_scan_targets(
        &self,
        context: &OperationContext,
        job_run_id: JobRunId,
    ) -> Result<Option<Vec<LibraryScanTarget>>, PersistenceError> {
        self.executor
            .with_connection(context.clone(), move |connection| {
                let operation: Option<String> = connection
                    .connection
                    .query_row(
                        "SELECT operation_type FROM job_run WHERE job_run_id = ?1",
                        [job_run_id.to_string()],
                        |row| row.get(0),
                    )
                    .optional()
                    .map_err(|error| super::errors::operation_error(&error))?;
                if operation.as_deref() != Some(argus_application::OPERATION_TYPE_LIBRARY_SCAN) {
                    return Ok(None);
                }
                let targets =
                    read_library_scan_targets(connection.connection, &job_run_id.to_string())
                        .map_err(corrupt_sqlite)?;
                let requested = targets
                    .into_iter()
                    .filter(|target| target.kind() == LibraryScanTargetKind::Requested)
                    .collect();
                Ok(Some(requested))
            })
            .map_err(map_executor_error)
    }

    fn find_library_scan_invocation_kind(
        &self,
        context: &OperationContext,
        job_run_id: JobRunId,
    ) -> Result<Option<LibraryScanInvocationKind>, PersistenceError> {
        self.executor
            .with_connection(context.clone(), move |connection| {
                let raw: Option<String> = connection
                    .connection
                    .query_row(
                        "SELECT c.invocation_kind
                         FROM library_scan_admission_context c
                         JOIN job_run j ON j.job_run_id = c.job_run_id
                         WHERE c.job_run_id = ?1
                           AND j.operation_type IN ('library_scan', 'library_refresh')",
                        [job_run_id.to_string()],
                        |row| row.get(0),
                    )
                    .optional()
                    .map_err(|error| corrupt_sqlite(map_persistence_operation_error(error)))?;
                raw.map(|value| match value.as_str() {
                    "initial_single_root" => Ok(LibraryScanInvocationKind::InitialSingleRoot),
                    "retry_single_root" => Ok(LibraryScanInvocationKind::RetrySingleRoot),
                    "initial_scan_all" => Ok(LibraryScanInvocationKind::InitialScanAll),
                    "retry_scan_all" => Ok(LibraryScanInvocationKind::RetryScanAll),
                    "initial_library_refresh" => {
                        Ok(LibraryScanInvocationKind::InitialLibraryRefresh)
                    }
                    "retry_library_refresh" => Ok(LibraryScanInvocationKind::RetryLibraryRefresh),
                    _ => Err(PersistenceError::CorruptOrIncompatible),
                })
                .transpose()
                .map_err(corrupt_sqlite)
            })
            .map_err(map_executor_error)
    }

    fn find_scan_admission_for_root(
        &self,
        context: &OperationContext,
        library_root_id: LibraryRootId,
    ) -> Result<Option<ScanAdmissionReference>, PersistenceError> {
        self.executor
            .with_connection(context.clone(), move |connection| {
                let raw: Option<(String, String)> = connection
                    .connection
                    .query_row(
                        "SELECT job_run_id, scan_run_id
                         FROM scan_run
                         WHERE historical_library_root_id = ?1
                         ORDER BY started_at DESC, scan_run_id DESC
                         LIMIT 1",
                        [library_root_id.to_string()],
                        |row| Ok((row.get(0)?, row.get(1)?)),
                    )
                    .optional()
                    .map_err(|error| super::errors::operation_error(&error))?;
                raw.map(|(job_run_id, scan_run_id)| {
                    Ok(ScanAdmissionReference::new(
                        parse_job_run_id(job_run_id)?,
                        parse_scan_run_id(scan_run_id)?,
                    ))
                })
                .transpose()
                .map_err(corrupt_sqlite)
            })
            .map_err(map_executor_error)
    }
}

impl LibraryScanAllRequestLookup for SqliteJobsQueries {
    fn find_existing(
        &self,
        context: &OperationContext,
        request_identity: &LibraryScanAllRequestIdentity,
    ) -> Result<Option<StartLibraryScanAllResult>, ApplicationError> {
        let request_identity = request_identity.as_str().to_owned();
        let existing = self
            .executor
            .with_connection(context.clone(), move |connection| {
                let raw: Option<String> = connection
                    .connection
                    .query_row(
                        "SELECT job_run_id
                         FROM library_scan_admission_context
                         WHERE scan_all_request_identity = ?1",
                        [request_identity.as_str()],
                        |row| row.get(0),
                    )
                    .optional()
                    .map_err(|error| corrupt_sqlite(map_persistence_operation_error(error)))?;
                let Some(raw) = raw else {
                    return Ok(None);
                };
                let job_run_id = parse_job_run_id(raw).map_err(corrupt_sqlite)?;
                let targets =
                    read_library_scan_targets(connection.connection, &job_run_id.to_string())
                        .map_err(corrupt_sqlite)?;
                Ok(Some((job_run_id, targets)))
            })
            .map_err(map_executor_error)
            .map_err(|error| application_error_from_persistence(context.trace_id(), error))?;

        let Some((job_run_id, targets)) = existing else {
            return Ok(None);
        };
        let admitted_roots: Vec<LibraryRootId> = targets
            .iter()
            .filter(|target| target.kind() == LibraryScanTargetKind::Admitted)
            .map(|target| target.library_root_id())
            .collect();
        if admitted_roots.is_empty() {
            return Ok(None);
        }
        let exclusions = targets
            .iter()
            .filter(|target| target.kind() == LibraryScanTargetKind::Excluded)
            .filter_map(|target| target.exclusion().cloned())
            .collect();
        Ok(Some(StartLibraryScanAllResult::Admitted {
            operation_handle: OperationHandle::new(job_run_id, OPERATION_TYPE_LIBRARY_SCAN),
            admitted_roots,
            exclusions,
        }))
    }
}

impl StaleLibraryScanQueries for SqliteJobsQueries {
    fn list_stale_library_scan_jobs(
        &self,
        context: &OperationContext,
    ) -> Result<Vec<StaleLibraryScanJob>, PersistenceError> {
        self.executor
            .with_connection(context.clone(), |connection| {
                read_stale_library_scan_jobs(connection).map_err(corrupt_sqlite)
            })
            .map_err(map_executor_error)
    }
}

impl StaleOperationQueries for SqliteJobsQueries {
    fn list_stale_operation_jobs(
        &self,
        context: &OperationContext,
    ) -> Result<Vec<StaleOperationJob>, PersistenceError> {
        self.executor
            .with_connection(context.clone(), |connection| {
                read_stale_operation_jobs(connection).map_err(corrupt_sqlite)
            })
            .map_err(map_executor_error)
    }
}

fn read_stale_operation_jobs(
    connection: &mut SqliteConnection<'_>,
) -> Result<Vec<StaleOperationJob>, PersistenceError> {
    let mut jobs = Vec::new();
    let mut statement = connection
        .connection
        .prepare(
            "SELECT job_run_id, operation_type, state, cancellation_requested
             FROM job_run
             WHERE (state IN ('queued', 'preparing', 'running')
                    AND operation_type IN (
                        'library_scan', 'library_refresh', 'game_refresh',
                        'library_resolution_refresh'
                    ))
                OR (operation_type IN ('library_scan', 'library_refresh')
                    AND job_run_id IN (
                        SELECT job_run_id FROM scan_run WHERE status = 'running'
                    ))
             ORDER BY created_at ASC, job_run_id ASC",
        )
        .map_err(map_persistence_operation_error)?;
    let rows = statement
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, i64>(3)?,
            ))
        })
        .map_err(map_persistence_operation_error)?
        .collect::<Result<Vec<_>, _>>()
        .map_err(map_persistence_operation_error)?;
    drop(statement);

    for (job_run_id, operation_type, state, cancellation_requested) in rows {
        let job_run_id = parse_job_run_id(job_run_id)?;
        let state = parse_job_state(&state)?;
        let scan_runs = read_stale_scan_runs(connection, job_run_id)?;
        let exclusions = read_stale_exclusions(connection, job_run_id)?;
        jobs.push(StaleOperationJob::new(
            operation_type,
            job_run_id,
            state,
            cancellation_requested != 0,
            scan_runs,
            exclusions,
        ));
    }
    Ok(jobs)
}

fn read_stale_library_scan_jobs(
    connection: &mut SqliteConnection<'_>,
) -> Result<Vec<StaleLibraryScanJob>, PersistenceError> {
    let mut jobs = Vec::new();
    let mut statement = connection
        .connection
        .prepare(
            "SELECT job_run_id, state, cancellation_requested
             FROM job_run
             WHERE operation_type = 'library_scan'
               AND state IN ('queued', 'preparing', 'running')
             ORDER BY created_at ASC, job_run_id ASC",
        )
        .map_err(map_persistence_operation_error)?;
    let rows = statement
        .query_map([], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, i64>(2)?,
            ))
        })
        .map_err(map_persistence_operation_error)?
        .collect::<Result<Vec<_>, _>>()
        .map_err(map_persistence_operation_error)?;
    drop(statement);

    for (job_run_id, state, cancellation_requested) in rows {
        let job_run_id = parse_job_run_id(job_run_id)?;
        let state = parse_job_state(&state)?;
        let scan_runs = read_stale_scan_runs(connection, job_run_id)?;
        let exclusions = read_stale_exclusions(connection, job_run_id)?;
        jobs.push(StaleLibraryScanJob::new(
            job_run_id,
            state,
            cancellation_requested != 0,
            scan_runs,
            exclusions,
        ));
    }
    Ok(jobs)
}

fn read_stale_scan_runs(
    connection: &mut SqliteConnection<'_>,
    job_run_id: JobRunId,
) -> Result<Vec<StaleLibraryScanRun>, PersistenceError> {
    let mut statement = connection
        .connection
        .prepare(
            "SELECT scan_run_id, job_run_id, historical_library_root_id, status, started_at
             FROM scan_run
             WHERE job_run_id = ?1
             ORDER BY historical_library_root_id ASC",
        )
        .map_err(map_persistence_operation_error)?;
    let rows = statement
        .query_map([job_run_id.to_string()], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
                row.get::<_, i64>(4)?,
            ))
        })
        .map_err(map_persistence_operation_error)?
        .collect::<Result<Vec<_>, _>>()
        .map_err(map_persistence_operation_error)?;
    rows.into_iter()
        .map(|(scan_run_id, job, root, status, started_at)| {
            Ok(StaleLibraryScanRun::new(
                parse_scan_run_id(scan_run_id)?,
                parse_job_run_id(job)?,
                parse_root_id(root)?,
                parse_scan_status(&status)?,
                started_at,
            ))
        })
        .collect()
}

fn read_stale_exclusions(
    connection: &mut SqliteConnection<'_>,
    job_run_id: JobRunId,
) -> Result<Vec<LibraryScanAdmissionExclusion>, PersistenceError> {
    let targets = read_library_scan_targets(connection.connection, &job_run_id.to_string())?;
    Ok(targets
        .into_iter()
        .filter(|target| target.kind() == LibraryScanTargetKind::Excluded)
        .filter_map(|target| target.exclusion().cloned())
        .collect())
}

fn read_job_summaries(
    connection: &mut SqliteConnection<'_>,
    sql: &str,
    values: Vec<rusqlite::types::Value>,
) -> Result<Vec<JobSummary>, SqliteOperationError> {
    let mut statement = connection
        .connection
        .prepare(sql)
        .map_err(|error| super::errors::operation_error(&error))?;
    let params: Vec<&dyn rusqlite::ToSql> = values
        .iter()
        .map(|value| value as &dyn rusqlite::ToSql)
        .collect();
    let rows = statement
        .query_map(params.as_slice(), |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, Option<String>>(3)?,
                row.get::<_, i64>(4)?,
                row.get::<_, Option<i64>>(5)?,
                row.get::<_, Option<i64>>(6)?,
                row.get::<_, i64>(7)?,
            ))
        })
        .map_err(|error| super::errors::operation_error(&error))?;
    let raw = rows
        .collect::<Result<Vec<_>, _>>()
        .map_err(|error| super::errors::operation_error(&error))?;
    raw.into_iter()
        .map(
            |(job, operation, state, phase, created, started, terminal, cancellation)| {
                Ok(JobSummary::new(
                    parse_job_run_id(job).map_err(corrupt_sqlite)?,
                    operation,
                    parse_job_state(&state).map_err(corrupt_sqlite)?,
                    phase,
                    created,
                    started,
                    terminal,
                    cancellation != 0,
                    None,
                ))
            },
        )
        .collect()
}

#[cfg(any(feature = "observer-measurement", feature = "observer-v1"))]
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub(super) struct ObserverJobDetailResourceUsage {
    pub(super) scan_runs: usize,
    pub(super) requested_roots: usize,
    pub(super) root_outcomes: usize,
    pub(super) exclusions: usize,
    pub(super) refresh_issues: usize,
    pub(super) retry_endpoints: usize,
    pub(super) game_refresh_ids: usize,
    pub(super) game_refresh_id_bytes: usize,
    pub(super) requested_root_bytes: usize,
    pub(super) scalar_bytes: usize,
    pub(super) scalar_field_bytes: usize,
    pub(super) error_context_bytes: usize,
    pub(super) error_context_field_bytes: usize,
    pub(super) nested_bytes: usize,
    pub(super) allocation_bytes: usize,
    pub(super) response_bytes: usize,
}

#[cfg(any(feature = "observer-measurement", feature = "observer-v1"))]
impl ObserverJobDetailResourceUsage {
    pub(super) fn within_limits(
        self,
        limits: ObserverV1ResourceLimits,
        retained_history: bool,
    ) -> bool {
        self.scan_runs <= limits.max_scan_runs_per_job
            && self.requested_roots <= limits.max_roots_per_job
            && self.root_outcomes <= limits.max_roots_per_job
            && self.exclusions <= limits.max_exclusions_per_job
            && self.refresh_issues <= limits.max_issues_per_job
            && self.retry_endpoints <= limits.max_retry_endpoints_per_job
            && self.game_refresh_ids <= limits.max_game_refresh_ids
            && self.game_refresh_id_bytes <= limits.max_game_refresh_id_bytes
            && self.requested_root_bytes <= limits.max_nested_parent_bytes
            && self.scalar_bytes <= limits.max_scalar_parent_bytes
            && self.scalar_field_bytes <= limits.max_scalar_field_bytes
            && self.error_context_bytes <= limits.max_scalar_parent_bytes
            && self.error_context_field_bytes <= limits.max_error_context_bytes
            && (!retained_history || self.nested_bytes <= limits.max_nested_parent_bytes)
            && self.response_bytes <= limits.max_response_bytes
            && self.response_bytes.saturating_add(4) <= limits.max_response_frame_bytes
            && super::observer_v1::accounted_response_allocation_bytes(self.response_bytes)
                .and_then(|response_allocation| {
                    self.allocation_bytes.checked_add(response_allocation)
                })
                .is_some_and(|total| total <= limits.max_accounted_allocation_bytes)
    }
}

#[cfg(any(feature = "observer-measurement", feature = "observer-v1"))]
pub(super) fn observer_job_detail_resource_usage(
    connection: &mut SqliteConnection<'_>,
    job_run_id: &str,
) -> Result<Option<ObserverJobDetailResourceUsage>, SqliteOperationError> {
    let query = r#"
        WITH scalar_values(byte_count) AS (
            SELECT length(CAST(operation_type AS BLOB)) FROM job_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(current_phase AS BLOB)) FROM job_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(status_key AS BLOB)) FROM job_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(terminal_error_code AS BLOB)) FROM job_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(scan_run_id AS BLOB)) FROM scan_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(job_run_id AS BLOB)) FROM scan_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(historical_library_root_id AS BLOB)) FROM scan_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(root_display_name AS BLOB)) FROM scan_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(safe_location_display AS BLOB)) FROM scan_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(status AS BLOB)) FROM scan_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(failure_reason AS BLOB)) FROM scan_run WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(target_kind AS BLOB)) FROM library_scan_target WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(historical_library_root_id AS BLOB)) FROM library_scan_target WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(display_name AS BLOB)) FROM library_scan_target WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(safe_location_display AS BLOB)) FROM library_scan_target WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(scan_run_id AS BLOB)) FROM library_scan_target WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(exclusion_reason AS BLOB)) FROM library_scan_target WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(related_job_run_id AS BLOB)) FROM library_scan_target WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(related_scan_run_id AS BLOB)) FROM library_scan_target WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(exclusion_error_code AS BLOB)) FROM library_scan_target WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(exclusion_error_trace_id AS BLOB)) FROM library_scan_target WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(retry_source_job_run_id AS BLOB))
              FROM library_scan_admission_context WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(successor_job_run_id AS BLOB))
              FROM job_retry_link WHERE source_job_run_id = ?1
            UNION ALL SELECT length(CAST(issue_kind AS BLOB)) FROM library_refresh_issue_fact WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(issue_reason AS BLOB)) FROM library_refresh_issue_fact WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(provider_id AS BLOB)) FROM library_refresh_issue_fact WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(trigger_kind AS BLOB)) FROM library_refresh_intent WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(trigger_root_id AS BLOB)) FROM library_refresh_intent WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(mode AS BLOB)) FROM library_refresh_intent WHERE job_run_id = ?1
            UNION ALL SELECT length(CAST(mode AS BLOB)) FROM game_refresh_intent WHERE job_run_id = ?1
        )
        SELECT job.operation_type,
               (SELECT COUNT(*) FROM scan_run WHERE job_run_id = ?1),
               (SELECT COUNT(*) FROM library_scan_target
                WHERE job_run_id = ?1 AND target_kind = 'requested'),
               (SELECT COUNT(*) FROM library_scan_target
                WHERE job_run_id = ?1 AND target_kind = 'admitted'),
               (SELECT COUNT(*) FROM library_scan_target
                WHERE job_run_id = ?1 AND target_kind = 'excluded'),
               (SELECT COUNT(*) FROM library_refresh_issue_fact WHERE job_run_id = ?1),
               (SELECT COUNT(*) FROM library_scan_admission_context
                WHERE job_run_id = ?1 AND retry_source_job_run_id IS NOT NULL)
                 + (SELECT COUNT(*) FROM job_retry_link
                    WHERE source_job_run_id = ?1 AND successor_job_run_id IS NOT NULL),
               COALESCE((SELECT length(CAST(game_ids AS BLOB))
                         FROM game_refresh_intent WHERE job_run_id = ?1), 0),
               COALESCE((SELECT CASE WHEN game_ids = '' THEN 0
                                     ELSE length(game_ids) - length(replace(game_ids, ',', '')) + 1 END
                         FROM game_refresh_intent WHERE job_run_id = ?1), 0),
               COALESCE((SELECT length(CAST(requested_root_ids_json AS BLOB))
                         FROM library_refresh_intent WHERE job_run_id = ?1), 0),
               COALESCE((SELECT CASE WHEN requested_root_ids_json = '[]' THEN 0
                                     ELSE length(requested_root_ids_json)
                                          - length(replace(requested_root_ids_json, ',', '')) + 1 END
                         FROM library_refresh_intent WHERE job_run_id = ?1), 0),
               COALESCE((SELECT SUM(byte_count) FROM scalar_values), 0),
               COALESCE((SELECT MAX(byte_count) FROM scalar_values), 0),
               COALESCE((SELECT SUM(length(CAST(terminal_safe_context AS BLOB)))
                         FROM job_run WHERE job_run_id = ?1), 0)
                 + COALESCE((SELECT SUM(length(CAST(exclusion_error_safe_context AS BLOB)))
                             FROM library_scan_target WHERE job_run_id = ?1), 0),
               MAX(COALESCE((SELECT MAX(length(CAST(terminal_safe_context AS BLOB)))
                             FROM job_run WHERE job_run_id = ?1), 0),
                   COALESCE((SELECT MAX(length(CAST(exclusion_error_safe_context AS BLOB)))
                             FROM library_scan_target WHERE job_run_id = ?1), 0))
        FROM job_run AS job WHERE job.job_run_id = ?1
    "#;
    type Raw = (
        String,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
        i64,
    );
    let raw = connection
        .connection
        .query_row(query, [job_run_id], |row| {
            Ok((
                row.get(0)?,
                row.get(1)?,
                row.get(2)?,
                row.get(3)?,
                row.get(4)?,
                row.get(5)?,
                row.get(6)?,
                row.get(7)?,
                row.get(8)?,
                row.get(9)?,
                row.get(10)?,
                row.get(11)?,
                row.get(12)?,
                row.get(13)?,
                row.get(14)?,
            ))
        })
        .optional()
        .map_err(|error| super::errors::operation_error(&error))?;
    let Some(raw): Option<Raw> = raw else {
        return Ok(None);
    };
    let values = [
        raw.1, raw.2, raw.3, raw.4, raw.5, raw.6, raw.7, raw.8, raw.9, raw.10, raw.11, raw.12,
        raw.13, raw.14,
    ];
    let mut values = values.into_iter().map(usize::try_from);
    let mut next = || {
        values
            .next()
            .and_then(Result::ok)
            .ok_or(SqliteOperationError::Failed)
    };
    let scan_runs = next()?;
    let requested_targets = next()?;
    let admitted_targets = next()?;
    let exclusions = next()?;
    let refresh_issues = next()?;
    let retry_endpoints = next()?;
    let game_refresh_id_bytes = next()?;
    let game_refresh_ids = next()?;
    let requested_root_bytes = next()?;
    let requested_root_list_count = next()?;
    let scalar_bytes = next()?;
    let scalar_field_bytes = next()?;
    let error_context_bytes = next()?;
    let error_context_field_bytes = next()?;
    let requested_roots = requested_targets.max(requested_root_list_count);
    let root_outcomes = admitted_targets
        .checked_add(exclusions)
        .ok_or(SqliteOperationError::Failed)?;
    let nested_bytes = 1_024_usize
        .checked_add(
            scalar_bytes
                .checked_mul(6)
                .ok_or(SqliteOperationError::Failed)?,
        )
        .and_then(|value| value.checked_add(error_context_bytes.checked_mul(6)?))
        .and_then(|value| value.checked_add(scan_runs.checked_mul(512)?))
        .and_then(|value| value.checked_add(requested_roots.checked_mul(256)?))
        .and_then(|value| value.checked_add(root_outcomes.checked_mul(512)?))
        .and_then(|value| value.checked_add(refresh_issues.checked_mul(512)?))
        .ok_or(SqliteOperationError::Failed)?;
    let allocation_bytes = scalar_bytes
        .checked_mul(4)
        .and_then(|value| value.checked_add(error_context_bytes.checked_mul(4)?))
        .and_then(|value| value.checked_add(game_refresh_id_bytes.checked_mul(3)?))
        .and_then(|value| value.checked_add(requested_root_bytes.checked_mul(3)?))
        .and_then(|value| value.checked_add(nested_bytes.checked_mul(2)?))
        .and_then(|value| {
            let collection_count = scan_runs
                .checked_add(root_outcomes)?
                .checked_add(refresh_issues)?;
            value.checked_add(collection_count.checked_mul(256)?)
        })
        .ok_or(SqliteOperationError::Failed)?;
    let response_bytes = nested_bytes
        .checked_add(
            game_refresh_id_bytes
                .checked_mul(2)
                .ok_or(SqliteOperationError::Failed)?,
        )
        .and_then(|value| value.checked_add(requested_root_bytes))
        .ok_or(SqliteOperationError::Failed)?;
    Ok(Some(ObserverJobDetailResourceUsage {
        scan_runs,
        requested_roots,
        root_outcomes,
        exclusions,
        refresh_issues,
        retry_endpoints,
        game_refresh_ids,
        game_refresh_id_bytes,
        requested_root_bytes,
        scalar_bytes,
        scalar_field_bytes,
        error_context_bytes,
        error_context_field_bytes,
        nested_bytes,
        allocation_bytes,
        response_bytes,
    }))
}

pub(super) fn read_job_detail(
    connection: &mut SqliteConnection<'_>,
    job_run_id: &str,
    after_parent_read: impl FnOnce(),
) -> Result<Option<JobDetail>, SqliteOperationError> {
    let raw = connection
        .connection
        .query_row(
            "SELECT job_run_id, operation_type, state, current_phase, completed_units,
                    total_units, status_key, created_at, queued_at, started_at, completed_at,
                    cancellation_requested, terminal_error_code, terminal_safe_context,
                    library_refresh_scope_version
             FROM job_run WHERE job_run_id = ?1",
            [job_run_id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, Option<String>>(3)?,
                    row.get::<_, Option<i64>>(4)?,
                    row.get::<_, Option<i64>>(5)?,
                    row.get::<_, Option<String>>(6)?,
                    row.get::<_, i64>(7)?,
                    row.get::<_, Option<i64>>(8)?,
                    row.get::<_, Option<i64>>(9)?,
                    row.get::<_, Option<i64>>(10)?,
                    row.get::<_, i64>(11)?,
                    row.get::<_, Option<String>>(12)?,
                    row.get::<_, Option<String>>(13)?,
                    row.get::<_, i64>(14)?,
                ))
            },
        )
        .optional()
        .map_err(|error| super::errors::operation_error(&error))?;
    after_parent_read();
    let Some((
        job,
        operation,
        state,
        phase,
        completed,
        total,
        status_key,
        created,
        queued,
        started,
        terminal,
        cancellation,
        error_code,
        safe_context,
        library_refresh_scope_version,
    )) = raw
    else {
        return Ok(None);
    };
    let job_run_id = parse_job_run_id(job).map_err(corrupt_sqlite)?;
    let state = parse_job_state(&state).map_err(corrupt_sqlite)?;
    let cancellation_requested = cancellation != 0;
    let is_library_scan = operation == OPERATION_TYPE_LIBRARY_SCAN;
    let is_library_refresh = operation == OPERATION_TYPE_LIBRARY_REFRESH;
    let is_game_refresh = operation == OPERATION_TYPE_GAME_REFRESH;
    let is_library_resolution_refresh = operation == OPERATION_TYPE_LIBRARY_RESOLUTION_REFRESH;
    if !(0..=1).contains(&library_refresh_scope_version)
        || (!is_library_refresh && library_refresh_scope_version != 0)
    {
        return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible));
    }
    if !is_library_scan && !is_library_refresh && !is_game_refresh && !is_library_resolution_refresh
    {
        return Ok(None);
    }

    let admission_context: Option<Option<String>> = connection
        .connection
        .query_row(
            "SELECT retry_source_job_run_id
             FROM library_scan_admission_context WHERE job_run_id = ?1",
            [job_run_id.to_string()],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()
        .map_err(|error| super::errors::operation_error(&error))?;
    let has_admission_context = admission_context.is_some();
    let retry_source = admission_context.flatten();
    let retry_source = retry_source
        .map(parse_job_run_id)
        .transpose()
        .map_err(corrupt_sqlite)?;
    let successor: Option<String> = connection
        .connection
        .query_row(
            "SELECT successor_job_run_id
             FROM job_retry_link WHERE source_job_run_id = ?1",
            [job_run_id.to_string()],
            |row| row.get::<_, Option<String>>(0),
        )
        .optional()
        .map_err(|error| super::errors::operation_error(&error))?
        .flatten();
    let successor = successor
        .map(parse_job_run_id)
        .transpose()
        .map_err(corrupt_sqlite)?;

    // Refresh operations that do not embed a LibraryScan keep their bounded
    // intent in a focused table. Read those rows before the scan-specific
    // projection below so they cannot accidentally inherit scan authority.
    if is_game_refresh || is_library_resolution_refresh {
        let controls = JobControlAvailability::new(
            state.is_active() && !cancellation_requested,
            matches!(
                state,
                JobRunState::CompletedWithIssues
                    | JobRunState::Failed
                    | JobRunState::Cancelled
                    | JobRunState::Abandoned
            ) && successor.is_none(),
        );
        let job_projection = JobRunProjection::new(
            job_run_id,
            operation.clone(),
            state,
            phase.clone(),
            completed.map(|value| value as u64),
            total.map(|value| value as u64),
            status_key.clone(),
            created,
            queued,
            started,
            terminal,
            cancellation_requested,
            controls,
            error_code,
            safe_context,
        );
        let progress = RefreshProgressFacts::new(
            phase,
            completed.map(|value| value as u64),
            total.map(|value| value as u64),
            status_key,
            None,
        )
        .map_err(|_| {
            SqliteOperationError::Application(ApplicationPortError::Persistence(
                PersistenceError::CorruptOrIncompatible,
            ))
        })?;
        let detail = if is_game_refresh {
            let raw: Option<(String, String)> = connection
                .connection
                .query_row(
                    "SELECT game_ids, mode FROM game_refresh_intent WHERE job_run_id = ?1",
                    [job_run_id.to_string()],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )
                .optional()
                .map_err(|error| super::errors::operation_error(&error))?;
            let Some((game_ids, mode)) = raw else {
                return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible));
            };
            let game_ids = game_ids
                .split(',')
                .filter(|value| !value.is_empty())
                .map(|value| {
                    GameId::try_from(value)
                        .map_err(|_| corrupt_sqlite(PersistenceError::CorruptOrIncompatible))
                })
                .collect::<Result<Vec<_>, _>>()?;
            if game_ids.is_empty() {
                return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible));
            }
            let mode = parse_refresh_mode(&mode).map_err(corrupt_sqlite)?;
            argus_application::OperationDetail::GameRefresh(
                argus_application::GameRefreshJobDetail::new(
                    game_ids,
                    mode,
                    progress,
                    retry_source,
                    successor,
                ),
            )
        } else {
            let settings_revision: i64 = connection
                .connection
                .query_row(
                    "SELECT settings_revision
                     FROM library_resolution_refresh_intent WHERE job_run_id = ?1",
                    [job_run_id.to_string()],
                    |row| row.get(0),
                )
                .optional()
                .map_err(|error| super::errors::operation_error(&error))?
                .ok_or_else(|| corrupt_sqlite(PersistenceError::CorruptOrIncompatible))?;
            let settings_revision = u64::try_from(settings_revision)
                .map_err(|_| corrupt_sqlite(PersistenceError::CorruptOrIncompatible))?;
            argus_application::OperationDetail::LibraryResolutionRefresh(
                argus_application::LibraryResolutionRefreshJobDetail::new(
                    job_run_id,
                    settings_revision,
                    progress,
                    retry_source,
                    successor,
                ),
            )
        };
        return Ok(Some(JobDetail::new(job_projection, detail)));
    }

    let mut scan_runs = Vec::new();
    let mut observed_counts = Vec::new();
    let mut committed_counts = Vec::new();
    let mut issue_counts = Vec::new();
    {
        let mut statement = connection
            .connection
            .prepare(
                "SELECT scan_run_id, job_run_id, historical_library_root_id,
                        root_display_name, safe_location_display, status,
                        started_at, completed_at, entries_observed,
                        entries_committed, issue_count, failure_reason
                 FROM scan_run WHERE job_run_id = ?1
                 ORDER BY historical_library_root_id ASC",
            )
            .map_err(|error| super::errors::operation_error(&error))?;
        let rows = statement
            .query_map([job_run_id.to_string()], |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, String>(4)?,
                    row.get::<_, String>(5)?,
                    row.get::<_, i64>(6)?,
                    row.get::<_, Option<i64>>(7)?,
                    row.get::<_, Option<i64>>(8)?,
                    row.get::<_, Option<i64>>(9)?,
                    row.get::<_, Option<i64>>(10)?,
                    row.get::<_, Option<String>>(11)?,
                ))
            })
            .map_err(|error| super::errors::operation_error(&error))?;
        for row in rows {
            let (
                scan_run_id,
                job,
                root,
                display,
                safe,
                status,
                started_at,
                completed_at,
                entries_observed,
                entries_committed,
                issue_count,
                failure_reason,
            ) = row.map_err(|error| super::errors::operation_error(&error))?;
            scan_runs.push(ScanRunProjection::new(
                parse_scan_run_id(scan_run_id).map_err(corrupt_sqlite)?,
                parse_job_run_id(job).map_err(corrupt_sqlite)?,
                parse_root_id(root).map_err(corrupt_sqlite)?,
                display,
                safe,
                parse_scan_status(&status).map_err(corrupt_sqlite)?,
                started_at,
                completed_at,
                failure_reason,
            ));
            observed_counts.push(entries_observed.map(|value| value as u64));
            committed_counts.push(entries_committed.map(|value| value as u64));
            issue_counts.push(issue_count.map(|value| value as u64));
        }
    }
    let mut requested_roots = Vec::new();
    let mut admitted_roots = Vec::new();
    let mut exclusions = Vec::new();
    let targets = read_library_scan_targets(connection.connection, &job_run_id.to_string())
        .map_err(corrupt_sqlite)?;
    validate_library_scan_target_projection(
        job_run_id,
        has_admission_context,
        &targets,
        &scan_runs,
    )?;
    let mut requested_targets = Vec::new();
    for target in &targets {
        match target.kind() {
            LibraryScanTargetKind::Requested => {
                requested_targets.push(target.clone());
                requested_roots.push(LibraryScanRootSummary::new(
                    target.library_root_id(),
                    target.display_name().to_owned(),
                    target.safe_location_display().to_owned(),
                ));
            }
            LibraryScanTargetKind::Admitted => admitted_roots.push(LibraryScanRootSummary::new(
                target.library_root_id(),
                target.display_name().to_owned(),
                target.safe_location_display().to_owned(),
            )),
            LibraryScanTargetKind::Excluded => {
                let exclusion =
                    target
                        .exclusion()
                        .cloned()
                        .ok_or(SqliteOperationError::Application(
                            ApplicationPortError::Persistence(
                                PersistenceError::CorruptOrIncompatible,
                            ),
                        ))?;
                exclusions.push(exclusion);
            }
        }
    }

    let mut eligibility_input = Vec::with_capacity(requested_targets.len());
    for target in &requested_targets {
        let root_id = target.library_root_id().to_string();
        let facts: (i64, i64, Option<String>, Option<String>) = connection
            .connection
            .query_row(
                "SELECT
                    EXISTS(SELECT 1 FROM library_root r WHERE r.library_root_id = ?1),
                    EXISTS(SELECT 1 FROM library_root r
                            JOIN library_source s
                              ON s.library_source_id = r.library_source_id
                           WHERE r.library_root_id = ?1),
                    (SELECT s.job_run_id FROM scan_run s
                      WHERE s.historical_library_root_id = ?1 AND s.status = 'running'
                      ORDER BY s.started_at ASC, s.scan_run_id ASC LIMIT 1),
                    (SELECT s.scan_run_id FROM scan_run s
                      WHERE s.historical_library_root_id = ?1 AND s.status = 'running'
                      ORDER BY s.started_at ASC, s.scan_run_id ASC LIMIT 1)",
                [root_id],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .map_err(|error| super::errors::operation_error(&error))?;
        let active_owner = match facts {
            (_, _, Some(job), Some(scan)) => Some(ActiveScanOwnership::new(
                parse_job_run_id(job).map_err(corrupt_sqlite)?,
                parse_scan_run_id(scan).map_err(corrupt_sqlite)?,
                1,
            )),
            (_, _, None, None) => None,
            _ => return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible)),
        };
        eligibility_input.push((
            target.clone(),
            LibraryScanTargetEligibility {
                configured: facts.0 != 0,
                configuration_valid: facts.1 != 0,
                active_owner,
            },
        ));
    }
    let evaluation = evaluate_retry_eligibility(state, successor.is_some(), &eligibility_input);
    // The SQLite retry target query supports LibraryScan jobs only.
    let can_retry = is_library_scan && evaluation.can_retry();
    let controls =
        JobControlAvailability::new(state.is_active() && !cancellation_requested, can_retry);
    let job_projection = JobRunProjection::new(
        job_run_id,
        operation.clone(),
        state,
        phase.clone(),
        completed.map(|value| value as u64),
        total.map(|value| value as u64),
        status_key,
        created,
        queued,
        started,
        terminal,
        cancellation_requested,
        controls,
        error_code,
        safe_context,
    );
    let progress = ScanProgressFacts::new(
        phase,
        completed.map(|value| value as u64),
        total.map(|value| value as u64),
        job_projection.status_key().map(str::to_owned),
        requested_roots.len() as u32,
        admitted_roots.len() as u32,
        scan_runs
            .iter()
            .filter(|run| run.status().is_terminal())
            .count() as u32,
        aggregate_scan_counter(&observed_counts),
        aggregate_scan_counter(&committed_counts),
        aggregate_scan_counter(&issue_counts),
    );
    let detail = if is_library_scan {
        argus_application::OperationDetail::LibraryScan(LibraryScanJobDetail::new(
            requested_roots,
            admitted_roots,
            exclusions,
            scan_runs,
            progress,
            retry_source,
            successor,
        ))
    } else {
        let target_requested_root_ids: Vec<LibraryRootId> = requested_targets
            .iter()
            .map(LibraryScanTarget::library_root_id)
            .collect();
        let persisted_intent: Option<(String, Option<String>, String, Option<String>)> = connection
            .connection
            .query_row(
                "SELECT trigger_kind, trigger_root_id, mode, requested_root_ids_json
                 FROM library_refresh_intent WHERE job_run_id = ?1",
                [job_run_id.to_string()],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?)),
            )
            .optional()
            .map_err(|error| super::errors::operation_error(&error))?;
        let (trigger, mode, scope_manifest_json) = match persisted_intent {
            Some((kind, root_id, mode, scope_manifest_json)) => {
                let trigger = match kind.as_str() {
                    "manual" => LibraryRefreshTrigger::Manual,
                    "initial_onboarding" => LibraryRefreshTrigger::InitialOnboarding,
                    "added_root" => LibraryRefreshTrigger::AddedRoot(
                        root_id
                            .ok_or_else(|| corrupt_sqlite(PersistenceError::CorruptOrIncompatible))
                            .and_then(|value| {
                                LibraryRootId::try_from(value.as_str()).map_err(|_| {
                                    corrupt_sqlite(PersistenceError::CorruptOrIncompatible)
                                })
                            })?,
                    ),
                    _ => return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible)),
                };
                (
                    trigger,
                    parse_refresh_mode(&mode).map_err(corrupt_sqlite)?,
                    scope_manifest_json,
                )
            }
            None if library_refresh_scope_version == 0 => {
                let trigger = if target_requested_root_ids.len() == 1 {
                    LibraryRefreshTrigger::AddedRoot(target_requested_root_ids[0])
                } else {
                    LibraryRefreshTrigger::Manual
                };
                (trigger, RefreshMode::EligibleOnly, None)
            }
            None => return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible)),
        };

        let (requested_root_ids, root_outcome_coverage) = if library_refresh_scope_version == 1 {
            let Some(scope_manifest_json) = scope_manifest_json else {
                return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible));
            };
            let requested_root_ids = parse_library_refresh_scope_manifest(&scope_manifest_json)
                .map_err(corrupt_sqlite)?;
            validate_library_refresh_scope_projection(
                job_run_id,
                &requested_root_ids,
                &targets,
                &scan_runs,
                trigger,
            )?;
            (
                requested_root_ids,
                argus_application::LibraryRefreshRootOutcomeCoverage::Complete,
            )
        } else {
            if scope_manifest_json.is_some() {
                return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible));
            }
            (
                target_requested_root_ids,
                argus_application::LibraryRefreshRootOutcomeCoverage::HistoricalUnavailable,
            )
        };

        // Refresh issue summaries become authoritative only after a successful
        // terminal transition. A process can persist the refresh-owned summary
        // before the generic JobRun lifecycle commit, so non-success states
        // must ignore any stale summary row without attempting to validate it.
        // Historical successful runs without a summary remain unknown.
        let refresh_issue_summary = if matches!(
            state,
            JobRunState::Completed | JobRunState::CompletedWithIssues
        ) {
            read_refresh_issue_summary(connection, &job_run_id.to_string())?
        } else {
            None
        };

        let refresh_progress = RefreshProgressFacts::new(
            progress.phase().map(str::to_owned),
            progress.completed_units(),
            progress.total_units(),
            progress.status_key().map(str::to_owned),
            refresh_issue_summary,
        )
        .map_err(|_| {
            SqliteOperationError::Application(ApplicationPortError::Persistence(
                PersistenceError::CorruptOrIncompatible,
            ))
        })?;
        argus_application::OperationDetail::LibraryRefresh(
            LibraryRefreshJobDetail::new(
                trigger,
                mode,
                requested_root_ids,
                refresh_progress,
                retry_source,
                successor,
            )
            .with_scan_runs(scan_runs)
            .with_exclusions(exclusions)
            .with_root_outcome_coverage(root_outcome_coverage),
        )
    };
    Ok(Some(JobDetail::new(job_projection, detail)))
}

pub(super) fn retained_history_has_unavailable_facts(details: &[JobDetail]) -> bool {
    details.iter().any(|detail| {
        matches!(
            detail.operation_detail(),
            argus_application::OperationDetail::LibraryRefresh(refresh)
                if refresh.root_outcome_coverage()
                    == argus_application::LibraryRefreshRootOutcomeCoverage::HistoricalUnavailable
        )
    })
}

pub(super) fn read_retained_history_snapshot<'connection>(
    connection: &mut SqliteConnection<'connection>,
    is_cancelled: impl Fn() -> bool,
    after_detail_read: impl Fn(),
) -> Result<Vec<JobDetail>, SqliteOperationError> {
    with_deferred_read_snapshot(connection, |snapshot_connection| {
        read_retained_history_details_in_snapshot(
            snapshot_connection,
            is_cancelled,
            after_detail_read,
        )
    })
}

#[cfg(any(feature = "observer-measurement", feature = "observer-v1"))]
pub(super) fn read_retained_history_snapshot_resource_bounded<'connection>(
    connection: &mut SqliteConnection<'connection>,
    limits: ObserverV1ResourceLimits,
    is_cancelled: impl Fn() -> bool,
    snapshot_hook: impl FnOnce(),
) -> Result<Option<Vec<JobDetail>>, SqliteOperationError> {
    with_deferred_read_snapshot(connection, move |snapshot_connection| {
        if is_cancelled() {
            return Err(SqliteOperationError::Failed);
        }
        let count = snapshot_connection
            .connection
            .query_row(
                "SELECT COUNT(*) FROM job_run WHERE operation_type = 'library_refresh'",
                [],
                |row| row.get::<_, i64>(0),
            )
            .map_err(|error| corrupt_sqlite(map_persistence_operation_error(error)))?;
        let count = usize::try_from(count)
            .map_err(|_| corrupt_sqlite(PersistenceError::CorruptOrIncompatible))?;
        if count > limits.max_retained_job_count {
            return Ok(None);
        }

        let job_run_ids =
            retained_history_job_run_ids_in_snapshot(snapshot_connection, &is_cancelled)?;
        let mut totals = ObserverHistoryResourceTotals::default();
        for job_run_id in &job_run_ids {
            if is_cancelled() {
                return Err(SqliteOperationError::Failed);
            }
            let usage = observer_job_detail_resource_usage(snapshot_connection, job_run_id)?
                .ok_or_else(|| corrupt_sqlite(PersistenceError::CorruptOrIncompatible))?;
            if !usage.within_limits(limits, true) {
                return Ok(None);
            }
            if !totals.add(usage, limits) {
                return Ok(None);
            }
        }
        if !totals.within_limits(limits) {
            return Ok(None);
        }
        let details = read_retained_history_details_for_ids(
            snapshot_connection,
            &job_run_ids,
            &is_cancelled,
            || {},
        )?;
        snapshot_hook();
        Ok(Some(details))
    })
}

#[cfg(any(feature = "observer-measurement", feature = "observer-v1"))]
#[derive(Default)]
struct ObserverHistoryResourceTotals {
    scan_runs: usize,
    requested_roots: usize,
    root_outcomes: usize,
    exclusions: usize,
    refresh_issues: usize,
    scalar_bytes: usize,
    error_context_bytes: usize,
    nested_bytes: usize,
    allocation_bytes: usize,
    response_bytes: usize,
}

#[cfg(any(feature = "observer-measurement", feature = "observer-v1"))]
impl ObserverHistoryResourceTotals {
    fn add(
        &mut self,
        usage: ObserverJobDetailResourceUsage,
        limits: ObserverV1ResourceLimits,
    ) -> bool {
        let Some(scan_runs) = self.scan_runs.checked_add(usage.scan_runs) else {
            return false;
        };
        let Some(requested_roots) = self.requested_roots.checked_add(usage.requested_roots) else {
            return false;
        };
        let Some(root_outcomes) = self.root_outcomes.checked_add(usage.root_outcomes) else {
            return false;
        };
        let Some(exclusions) = self.exclusions.checked_add(usage.exclusions) else {
            return false;
        };
        let Some(refresh_issues) = self.refresh_issues.checked_add(usage.refresh_issues) else {
            return false;
        };
        let Some(scalar_bytes) = self.scalar_bytes.checked_add(usage.scalar_bytes) else {
            return false;
        };
        let Some(error_context_bytes) = self
            .error_context_bytes
            .checked_add(usage.error_context_bytes)
        else {
            return false;
        };
        let Some(nested_bytes) = self.nested_bytes.checked_add(usage.nested_bytes) else {
            return false;
        };
        let Some(allocation_bytes) = self.allocation_bytes.checked_add(usage.allocation_bytes)
        else {
            return false;
        };
        let Some(response_bytes) = self.response_bytes.checked_add(usage.response_bytes) else {
            return false;
        };
        self.scan_runs = scan_runs;
        self.requested_roots = requested_roots;
        self.root_outcomes = root_outcomes;
        self.exclusions = exclusions;
        self.refresh_issues = refresh_issues;
        self.scalar_bytes = scalar_bytes;
        self.error_context_bytes = error_context_bytes;
        self.nested_bytes = nested_bytes;
        self.allocation_bytes = allocation_bytes;
        self.response_bytes = response_bytes;
        self.within_limits(limits)
    }

    fn within_limits(&self, limits: ObserverV1ResourceLimits) -> bool {
        self.scan_runs <= limits.max_scan_runs_total
            && self.requested_roots <= limits.max_roots_total
            && self.root_outcomes <= limits.max_roots_total
            && self.exclusions <= limits.max_exclusions_total
            && self.refresh_issues <= limits.max_issues_total
            && self.scalar_bytes <= limits.max_scalar_total_bytes
            && self.error_context_bytes <= limits.max_scalar_total_bytes
            && self.nested_bytes <= limits.max_nested_total_bytes
            && self.response_bytes <= limits.max_response_bytes
            && self.response_bytes.saturating_add(4) <= limits.max_response_frame_bytes
            && super::observer_v1::accounted_response_allocation_bytes(self.response_bytes)
                .and_then(|response_allocation| {
                    self.allocation_bytes.checked_add(response_allocation)
                })
                .is_some_and(|total| total <= limits.max_accounted_allocation_bytes)
    }
}

fn read_retained_history_details_in_snapshot(
    snapshot_connection: &mut SqliteConnection<'_>,
    is_cancelled: impl Fn() -> bool,
    after_detail_read: impl Fn(),
) -> Result<Vec<JobDetail>, SqliteOperationError> {
    let job_run_ids = retained_history_job_run_ids_in_snapshot(snapshot_connection, &is_cancelled)?;
    read_retained_history_details_for_ids(
        snapshot_connection,
        &job_run_ids,
        is_cancelled,
        after_detail_read,
    )
}

fn retained_history_job_run_ids_in_snapshot(
    snapshot_connection: &mut SqliteConnection<'_>,
    is_cancelled: impl Fn() -> bool,
) -> Result<Vec<String>, SqliteOperationError> {
    if is_cancelled() {
        return Err(SqliteOperationError::Failed);
    }
    let mut statement = snapshot_connection
        .connection
        .prepare(
            "SELECT job_run_id FROM job_run
             WHERE operation_type = 'library_refresh'
             ORDER BY created_at ASC, job_run_id ASC",
        )
        .map_err(|error| corrupt_sqlite(map_persistence_operation_error(error)))?;
    let rows = statement
        .query_map([], |row| row.get::<_, String>(0))
        .map_err(|error| corrupt_sqlite(map_persistence_operation_error(error)))?;
    let mut job_run_ids = Vec::new();
    for row in rows {
        if is_cancelled() {
            return Err(SqliteOperationError::Failed);
        }
        job_run_ids
            .try_reserve(1)
            .map_err(|_| SqliteOperationError::Failed)?;
        job_run_ids
            .push(row.map_err(|error| corrupt_sqlite(map_persistence_operation_error(error)))?);
    }
    Ok(job_run_ids)
}

fn read_retained_history_details_for_ids(
    snapshot_connection: &mut SqliteConnection<'_>,
    job_run_ids: &[String],
    is_cancelled: impl Fn() -> bool,
    after_detail_read: impl Fn(),
) -> Result<Vec<JobDetail>, SqliteOperationError> {
    let mut details = Vec::new();
    details
        .try_reserve(job_run_ids.len())
        .map_err(|_| SqliteOperationError::Failed)?;
    for job_run_id in job_run_ids {
        if is_cancelled() {
            return Err(SqliteOperationError::Failed);
        }
        let detail = read_job_detail(snapshot_connection, job_run_id, || {})?
            .ok_or_else(|| corrupt_sqlite(PersistenceError::CorruptOrIncompatible))?;
        if !matches!(
            detail.operation_detail(),
            argus_application::OperationDetail::LibraryRefresh(_)
        ) {
            return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible));
        }
        details.push(detail);
        after_detail_read();
        if is_cancelled() {
            return Err(SqliteOperationError::Failed);
        }
    }
    Ok(details)
}

pub(super) fn with_deferred_read_snapshot<'connection, T>(
    connection: &mut SqliteConnection<'connection>,
    read: impl FnOnce(&mut SqliteConnection<'connection>) -> Result<T, SqliteOperationError>,
) -> Result<T, SqliteOperationError> {
    connection.execute_batch("BEGIN DEFERRED TRANSACTION")?;
    match read(connection) {
        Ok(value) => {
            if let Err(commit_error) = connection.execute_batch("COMMIT") {
                return match connection.execute_batch("ROLLBACK") {
                    Ok(()) => Err(commit_error),
                    Err(rollback_error) => Err(rollback_error),
                };
            }
            Ok(value)
        }
        Err(read_error) => match connection.execute_batch("ROLLBACK") {
            Ok(()) => Err(read_error),
            Err(rollback_error) => Err(rollback_error),
        },
    }
}

fn validate_library_scan_target_projection(
    job_run_id: JobRunId,
    has_admission_context: bool,
    targets: &[LibraryScanTarget],
    scan_runs: &[ScanRunProjection],
) -> Result<(), SqliteOperationError> {
    let invalid = || corrupt_sqlite(PersistenceError::CorruptOrIncompatible);
    if targets.is_empty() {
        return if has_admission_context {
            Err(invalid())
        } else {
            Ok(())
        };
    }

    for outcome in targets
        .iter()
        .filter(|target| target.kind() != LibraryScanTargetKind::Requested)
    {
        let requested_count = targets
            .iter()
            .filter(|target| {
                target.kind() == LibraryScanTargetKind::Requested
                    && target.library_root_id() == outcome.library_root_id()
            })
            .count();
        let outcome_count = targets
            .iter()
            .filter(|target| {
                target.kind() != LibraryScanTargetKind::Requested
                    && target.library_root_id() == outcome.library_root_id()
            })
            .count();
        if requested_count != 1 || outcome_count != 1 {
            return Err(invalid());
        }
    }

    for admitted in targets
        .iter()
        .filter(|target| target.kind() == LibraryScanTargetKind::Admitted)
    {
        let Some(scan_run_id) = admitted.scan_run_id() else {
            return Err(invalid());
        };
        let matching_scan_runs = scan_runs
            .iter()
            .filter(|scan_run| {
                scan_run.job_run_id() == job_run_id
                    && scan_run.library_root_id() == admitted.library_root_id()
                    && scan_run.scan_run_id() == scan_run_id
            })
            .count();
        if matching_scan_runs != 1 {
            return Err(invalid());
        }
    }

    for scan_run in scan_runs {
        if scan_run.job_run_id() != job_run_id {
            return Err(invalid());
        }
        let matching_admitted_targets = targets
            .iter()
            .filter(|target| {
                target.kind() == LibraryScanTargetKind::Admitted
                    && target.library_root_id() == scan_run.library_root_id()
                    && target.scan_run_id() == Some(scan_run.scan_run_id())
            })
            .count();
        if matching_admitted_targets != 1 {
            return Err(invalid());
        }
    }

    if has_admission_context {
        let requested_targets: Vec<_> = targets
            .iter()
            .filter(|target| target.kind() == LibraryScanTargetKind::Requested)
            .collect();
        if requested_targets.is_empty() {
            return Err(invalid());
        }
        for requested in requested_targets {
            let outcome_count = targets
                .iter()
                .filter(|target| {
                    target.kind() != LibraryScanTargetKind::Requested
                        && target.library_root_id() == requested.library_root_id()
                })
                .count();
            if outcome_count != 1 {
                return Err(invalid());
            }
        }
    }
    Ok(())
}

fn validate_library_refresh_scope_projection(
    job_run_id: JobRunId,
    requested_root_ids: &[LibraryRootId],
    targets: &[LibraryScanTarget],
    scan_runs: &[ScanRunProjection],
    trigger: LibraryRefreshTrigger,
) -> Result<(), SqliteOperationError> {
    let invalid = || corrupt_sqlite(PersistenceError::CorruptOrIncompatible);
    if requested_root_ids.is_empty() {
        return Err(invalid());
    }

    let expected_ids: Vec<_> = requested_root_ids.iter().map(ToString::to_string).collect();
    let mut requested_ids: Vec<_> = targets
        .iter()
        .filter(|target| target.kind() == LibraryScanTargetKind::Requested)
        .map(|target| target.library_root_id().to_string())
        .collect();
    requested_ids.sort();
    if requested_ids != expected_ids {
        return Err(invalid());
    }

    let mut outcome_ids: Vec<_> = targets
        .iter()
        .filter(|target| target.kind() != LibraryScanTargetKind::Requested)
        .map(|target| target.library_root_id().to_string())
        .collect();
    outcome_ids.sort();
    if outcome_ids != expected_ids
        || scan_runs
            .iter()
            .any(|scan_run| scan_run.job_run_id() != job_run_id)
    {
        return Err(invalid());
    }
    if let Some(trigger_root_id) = trigger.root_id()
        && (!requested_root_ids.contains(&trigger_root_id)
            || !targets.iter().any(|target| {
                target.kind() == LibraryScanTargetKind::Admitted
                    && target.library_root_id() == trigger_root_id
            }))
    {
        return Err(invalid());
    }
    Ok(())
}

fn parse_library_refresh_scope_manifest(
    value: &str,
) -> Result<Vec<LibraryRootId>, PersistenceError> {
    let raw_ids = serde_json::from_str::<Vec<String>>(value)
        .map_err(|_| PersistenceError::CorruptOrIncompatible)?;
    if raw_ids.is_empty()
        || serde_json::to_string(&raw_ids).map_err(|_| PersistenceError::CorruptOrIncompatible)?
            != value
    {
        return Err(PersistenceError::CorruptOrIncompatible);
    }

    let mut requested_root_ids = Vec::with_capacity(raw_ids.len());
    for raw_id in raw_ids {
        let root_id = LibraryRootId::try_from(raw_id.as_str())
            .map_err(|_| PersistenceError::CorruptOrIncompatible)?;
        if root_id.to_string() != raw_id {
            return Err(PersistenceError::CorruptOrIncompatible);
        }
        requested_root_ids.push(root_id);
    }
    if requested_root_ids
        .windows(2)
        .any(|pair| pair[0].to_string() >= pair[1].to_string())
    {
        return Err(PersistenceError::CorruptOrIncompatible);
    }
    Ok(requested_root_ids)
}

/// Reads and validates the durable refresh issue projection for one job.
///
/// A missing summary row means the execution never persisted a refresh issue
/// projection, which is the truthful state for pre-v18 history, but only when
/// the execution also persisted no fact rows: facts without their owning
/// summary are contradictory v18 persistence rather than a readable detail.
/// Any present but contradictory representation is corrupt/incompatible
/// persistence rather than a valid job detail: the fact count, deterministic
/// ordinals, positive occurrences, typed decoding, signed-domain
/// representation, and the agreement between the summary total and the
/// checked fact sum are all enforced here.
fn read_refresh_issue_summary(
    connection: &mut SqliteConnection<'_>,
    job_run_id: &str,
) -> Result<Option<RefreshIssueSummary>, SqliteOperationError> {
    let persisted_count: Option<i64> = connection
        .connection
        .query_row(
            "SELECT issue_count FROM library_refresh_issue_summary WHERE job_run_id = ?1",
            [job_run_id],
            |row| row.get(0),
        )
        .optional()
        .map_err(|error| super::errors::operation_error(&error))?;
    let Some(persisted_count) = persisted_count else {
        // Historical executions legitimately have neither a summary nor
        // facts. An orphaned fact row is the only contradiction that can be
        // observed without a summary, so it is checked here instead of
        // reconstructing a summary the execution never wrote.
        let orphan_fact: Option<i64> = connection
            .connection
            .query_row(
                "SELECT 1 FROM library_refresh_issue_fact WHERE job_run_id = ?1 LIMIT 1",
                [job_run_id],
                |row| row.get(0),
            )
            .optional()
            .map_err(|error| super::errors::operation_error(&error))?;
        if orphan_fact.is_some() {
            return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible));
        }
        return Ok(None);
    };
    let mut statement = connection
        .connection
        .prepare(
            "SELECT issue_ordinal, issue_kind, issue_reason, provider_id, occurrences
             FROM library_refresh_issue_fact
             WHERE job_run_id = ?1
             ORDER BY issue_ordinal ASC",
        )
        .map_err(|error| super::errors::operation_error(&error))?;
    let rows = statement
        .query_map([job_run_id], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, Option<String>>(3)?,
                row.get::<_, i64>(4)?,
            ))
        })
        .map_err(|error| super::errors::operation_error(&error))?;
    let mut facts = Vec::new();
    for row in rows {
        let (ordinal, kind, reason, provider, occurrences) =
            row.map_err(|error| super::errors::operation_error(&error))?;
        if ordinal != facts.len() as i64 || facts.len() >= RefreshIssueSummary::MAX_FACTS {
            return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible));
        }
        let corrupt = || corrupt_sqlite(PersistenceError::CorruptOrIncompatible);
        let kind = RefreshIssueKind::from_persisted(&kind).map_err(|_| corrupt())?;
        let reason = RefreshIssueReason::from_persisted(&reason).map_err(|_| corrupt())?;
        let provider = match provider {
            Some(value) => Some(ProviderId::try_from(value.as_str()).map_err(|_| corrupt())?),
            None => None,
        };
        let occurrences = u64::try_from(occurrences).map_err(|_| corrupt())?;
        facts.push(
            RefreshIssueFact::new(kind, reason, provider, occurrences).map_err(|_| corrupt())?,
        );
    }
    let persisted_count = u64::try_from(persisted_count)
        .map_err(|_| corrupt_sqlite(PersistenceError::CorruptOrIncompatible))?;
    let summary = RefreshIssueSummary::from_facts(facts)
        .map_err(|_| corrupt_sqlite(PersistenceError::CorruptOrIncompatible))?;
    if summary.issue_count() != persisted_count {
        return Err(corrupt_sqlite(PersistenceError::CorruptOrIncompatible));
    }
    Ok(Some(summary))
}

/// Aggregates nullable scan-run counters into one truthful projection.
///
/// Any contributing scan run with an unknown counter makes the aggregate
/// unknown; an empty scan-run set is also unknown rather than fabricated zero.
fn aggregate_scan_counter(values: &[Option<u64>]) -> Option<u64> {
    if values.is_empty() {
        return None;
    }
    let mut total = 0_u64;
    for value in values {
        total = total.checked_add((*value)?)?;
    }
    Some(total)
}

fn parse_refresh_mode(value: &str) -> Result<RefreshMode, PersistenceError> {
    match value {
        "eligible_only" => Ok(RefreshMode::EligibleOnly),
        "force" => Ok(RefreshMode::Force),
        _ => Err(PersistenceError::CorruptOrIncompatible),
    }
}

/// Encodes one bounded application error into its durable column tuple.
fn encode_exclusion_error(
    error: &ApplicationError,
) -> Result<(String, String, String), PersistenceError> {
    Ok((
        error.code.as_str().to_owned(),
        error.trace_id.to_string(),
        encode_safe_context(&error.safe_context),
    ))
}

/// Reconstructs one bounded application error from its durable columns.
fn decode_exclusion_error(
    code: Option<&str>,
    trace_id: Option<&str>,
    safe_context: Option<&str>,
) -> Result<ApplicationError, PersistenceError> {
    let (Some(code), Some(trace_id), Some(safe_context)) = (code, trace_id, safe_context) else {
        return Err(PersistenceError::CorruptOrIncompatible);
    };
    let code = parse_error_code(code)?;
    let trace_bytes = hex_decode(trace_id)?;
    let trace_bytes: [u8; 16] = trace_bytes
        .try_into()
        .map_err(|_| PersistenceError::CorruptOrIncompatible)?;
    let trace_id =
        TraceId::try_from(trace_bytes).map_err(|_| PersistenceError::CorruptOrIncompatible)?;
    let safe_context = decode_safe_context(safe_context)?;
    ApplicationError::from_code(code, trace_id, safe_context)
        .map_err(|_| PersistenceError::CorruptOrIncompatible)
}

/// Encodes a typed safe context as order-independent `field:hex` entries.
fn encode_safe_context(context: &SafeContext) -> String {
    context
        .iter()
        .map(|(field, value)| {
            let field = safe_context_field_name(*field);
            let value = safe_context_value_name(value).into_bytes();
            let mut hex = String::with_capacity(value.len() * 2);
            for byte in value {
                use std::fmt::Write;
                let _ = write!(hex, "{byte:02x}");
            }
            format!("{field}:{hex}")
        })
        .collect::<Vec<_>>()
        .join(";")
}

/// Decodes a typed safe context from order-independent `field:hex` entries.
fn decode_safe_context(encoded: &str) -> Result<SafeContext, PersistenceError> {
    let mut context = SafeContext::new();
    for entry in encoded.split(';') {
        if entry.is_empty() {
            continue;
        }
        let (field, hex) = entry
            .split_once(':')
            .ok_or(PersistenceError::CorruptOrIncompatible)?;
        let field = safe_context_field_from_str(field)?;
        let bytes = hex_decode(hex)?;
        let value =
            std::str::from_utf8(&bytes).map_err(|_| PersistenceError::CorruptOrIncompatible)?;
        let value = safe_context_value_from_str(field, value)?;
        context
            .try_insert(field, value)
            .map_err(|_| PersistenceError::CorruptOrIncompatible)?;
    }
    Ok(context)
}

fn hex_decode(hex: &str) -> Result<Vec<u8>, PersistenceError> {
    if !hex.len().is_multiple_of(2) {
        return Err(PersistenceError::CorruptOrIncompatible);
    }
    let mut bytes = Vec::with_capacity(hex.len() / 2);
    for index in (0..hex.len()).step_by(2) {
        let high = hex
            .as_bytes()
            .get(index)
            .and_then(|byte| hex_digit(*byte))
            .ok_or(PersistenceError::CorruptOrIncompatible)?;
        let low = hex
            .as_bytes()
            .get(index + 1)
            .and_then(|byte| hex_digit(*byte))
            .ok_or(PersistenceError::CorruptOrIncompatible)?;
        bytes.push((high << 4) | low);
    }
    Ok(bytes)
}

fn hex_digit(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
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

fn safe_context_field_from_str(value: &str) -> Result<SafeContextField, PersistenceError> {
    match value {
        "stage" => Ok(SafeContextField::Stage),
        "path_class" => Ok(SafeContextField::PathClass),
        "migration_count" => Ok(SafeContextField::MigrationCount),
        "schema_version" => Ok(SafeContextField::SchemaVersion),
        "migration_outcome" => Ok(SafeContextField::MigrationOutcome),
        "application_version" => Ok(SafeContextField::ApplicationVersion),
        "backend_version" => Ok(SafeContextField::BackendVersion),
        "platform" => Ok(SafeContextField::Platform),
        "architecture" => Ok(SafeContextField::Architecture),
        "technical_class" => Ok(SafeContextField::TechnicalClass),
        "failure_role" => Ok(SafeContextField::FailureRole),
        "settings_domain" => Ok(SafeContextField::SettingsDomain),
        "persisted_settings_reason" => Ok(SafeContextField::PersistedSettingsReason),
        _ => Err(PersistenceError::CorruptOrIncompatible),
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

fn safe_context_value_from_str(
    field: SafeContextField,
    value: &str,
) -> Result<SafeContextValue, PersistenceError> {
    let invalid = || PersistenceError::CorruptOrIncompatible;
    Ok(match field {
        SafeContextField::Stage => SafeContextValue::Stage(match value {
            "environment" => DiagnosticStage::Environment,
            "observability" => DiagnosticStage::Observability,
            "persistence" => DiagnosticStage::Persistence,
            _ => return Err(invalid()),
        }),
        SafeContextField::PathClass => SafeContextValue::PathClass(match value {
            "standard_application_data" => PathClass::StandardApplicationData,
            "explicit_override" => PathClass::ExplicitOverride,
            _ => return Err(invalid()),
        }),
        SafeContextField::MigrationCount => {
            SafeContextValue::MigrationCount(value.parse().map_err(|_| invalid())?)
        }
        SafeContextField::SchemaVersion => {
            SafeContextValue::SchemaVersion(value.parse().map_err(|_| invalid())?)
        }
        SafeContextField::MigrationOutcome => SafeContextValue::MigrationOutcome(match value {
            "applied" => MigrationOutcome::Applied,
            "already_current" => MigrationOutcome::AlreadyCurrent,
            _ => return Err(invalid()),
        }),
        SafeContextField::ApplicationVersion => {
            SafeContextValue::ApplicationVersion(Version::try_from(value).map_err(|_| invalid())?)
        }
        SafeContextField::BackendVersion => {
            SafeContextValue::BackendVersion(Version::try_from(value).map_err(|_| invalid())?)
        }
        SafeContextField::Platform => SafeContextValue::Platform(match value {
            "windows" => PlatformClass::Windows,
            "macos" => PlatformClass::MacOs,
            "unix" => PlatformClass::Unix,
            "android" => PlatformClass::Android,
            _ => return Err(invalid()),
        }),
        SafeContextField::Architecture => SafeContextValue::Architecture(match value {
            "x86_64" => ArchitectureClass::X8664,
            "aarch64" => ArchitectureClass::Aarch64,
            "x86" => ArchitectureClass::X86,
            "arm" => ArchitectureClass::Arm,
            "unknown" => ArchitectureClass::Unknown,
            _ => return Err(invalid()),
        }),
        SafeContextField::TechnicalClass => SafeContextValue::TechnicalClass(match value {
            "configuration_invalid" => TechnicalClass::ConfigurationInvalid,
            "filesystem_permission_denied" => TechnicalClass::FilesystemPermissionDenied,
            "database_open_failed" => TechnicalClass::DatabaseOpenFailed,
            "database_locked" => TechnicalClass::DatabaseLocked,
            "migration_failed" => TechnicalClass::MigrationFailed,
            "incompatible_schema" => TechnicalClass::IncompatibleSchema,
            "internal" => TechnicalClass::Internal,
            _ => return Err(invalid()),
        }),
        SafeContextField::FailureRole => SafeContextValue::FailureRole(match value {
            "primary" => FailureRole::Primary,
            "secondary" => FailureRole::Secondary,
            _ => return Err(invalid()),
        }),
        SafeContextField::SettingsDomain => SafeContextValue::SettingsDomain(match value {
            "appearance" => SettingsDomain::Appearance,
            "observer_diagnostics" => SettingsDomain::ObserverDiagnostics,
            _ => return Err(invalid()),
        }),
        SafeContextField::PersistedSettingsReason => {
            SafeContextValue::PersistedSettingsReason(match value {
                "missing" => PersistedSettingsReason::Missing,
                "invalid_value" => PersistedSettingsReason::InvalidValue,
                "mapping_failed" => PersistedSettingsReason::MappingFailed,
                _ => return Err(invalid()),
            })
        }
    })
}

fn parse_error_code(value: &str) -> Result<ErrorCode, PersistenceError> {
    match value {
        "ARGUS.V1.VALIDATION.INVALID_ARGUMENT" => Ok(ErrorCode::ValidationInvalidArgument),
        "ARGUS.V1.CONFIGURATION.INVALID" => Ok(ErrorCode::ConfigurationInvalid),
        "ARGUS.V1.CONFIGURATION.LIBRARY_ROOT_NOT_FOUND" => {
            Ok(ErrorCode::ConfigurationLibraryRootNotFound)
        }
        "ARGUS.V1.CONFIGURATION.PERSISTED_SETTINGS_INVALID" => {
            Ok(ErrorCode::ConfigurationPersistedSettingsInvalid)
        }
        "ARGUS.V1.FILESYSTEM.PERMISSION_DENIED" => Ok(ErrorCode::FilesystemPermissionDenied),
        "ARGUS.V1.FILESYSTEM.INVALID_ROOT_SELECTION" => {
            Ok(ErrorCode::FilesystemInvalidRootSelection)
        }
        "ARGUS.V1.PERSISTENCE.DATABASE_OPEN_FAILED" => Ok(ErrorCode::PersistenceDatabaseOpenFailed),
        "ARGUS.V1.PERSISTENCE.DATABASE_LOCKED" => Ok(ErrorCode::PersistenceDatabaseLocked),
        "ARGUS.V1.PERSISTENCE.MIGRATION_FAILED" => Ok(ErrorCode::PersistenceMigrationFailed),
        "ARGUS.V1.PERSISTENCE.INCOMPATIBLE_SCHEMA" => Ok(ErrorCode::PersistenceIncompatibleSchema),
        "ARGUS.V1.INTERNAL.UNEXPECTED" => Ok(ErrorCode::InternalUnexpected),
        "ARGUS.V1.RUNTIME.NOT_READY" => Ok(ErrorCode::RuntimeNotReady),
        "ARGUS.V1.RUNTIME.STARTUP_FAILED" => Ok(ErrorCode::RuntimeStartupFailed),
        "ARGUS.V1.RUNTIME.SHUTTING_DOWN" => Ok(ErrorCode::RuntimeShuttingDown),
        "ARGUS.V1.RUNTIME.STOPPED" => Ok(ErrorCode::RuntimeStopped),
        "ARGUS.V1.RUNTIME.STALE_INSTANCE" => Ok(ErrorCode::RuntimeStaleInstance),
        "ARGUS.V1.RUNTIME.BRIDGE_INITIALIZATION_FAILED" => {
            Ok(ErrorCode::RuntimeBridgeInitializationFailed)
        }
        "ARGUS.V1.RUNTIME.CORE_SERVICE_INITIALIZATION_FAILED" => {
            Ok(ErrorCode::RuntimeCoreServiceInitializationFailed)
        }
        "ARGUS.V1.OPERATION.CANCELLED" => Ok(ErrorCode::OperationCancelled),
        "ARGUS.V1.INTERNAL.INVARIANT_VIOLATION" => Ok(ErrorCode::InternalInvariantViolation),
        "ARGUS.V1.JOBS.JOB_RUN_NOT_FOUND" => Ok(ErrorCode::JobRunNotFound),
        "ARGUS.V1.OPERATION.CAPACITY_UNAVAILABLE" => Ok(ErrorCode::OperationCapacityUnavailable),
        "ARGUS.V1.CONFIGURATION.SOURCE_ENTRY_NOT_FOUND" => {
            Ok(ErrorCode::ConfigurationSourceEntryNotFound)
        }
        _ => Err(PersistenceError::CorruptOrIncompatible),
    }
}

fn application_error_from_persistence(
    trace_id: TraceId,
    _error: PersistenceError,
) -> ApplicationError {
    ApplicationError::from_code(ErrorCode::InternalUnexpected, trace_id, SafeContext::new())
        .expect("internal request-identity lookup failure uses an allowlisted empty context")
}

fn parse_job_state(value: &str) -> Result<JobRunState, PersistenceError> {
    JobRunState::try_from(value).map_err(|_| PersistenceError::CorruptOrIncompatible)
}

fn parse_scan_status(value: &str) -> Result<ScanRunStatus, PersistenceError> {
    ScanRunStatus::try_from(value).map_err(|_| PersistenceError::CorruptOrIncompatible)
}

fn parse_job_run_id(value: String) -> Result<JobRunId, PersistenceError> {
    JobRunId::try_from(value.as_str()).map_err(|_| PersistenceError::CorruptOrIncompatible)
}

fn parse_scan_run_id(value: String) -> Result<ScanRunId, PersistenceError> {
    ScanRunId::try_from(value.as_str()).map_err(|_| PersistenceError::CorruptOrIncompatible)
}

fn parse_source_entry_id(value: String) -> Result<SourceEntryId, PersistenceError> {
    SourceEntryId::try_from(value.as_str()).map_err(|_| PersistenceError::CorruptOrIncompatible)
}

fn parse_root_id(value: String) -> Result<LibraryRootId, PersistenceError> {
    LibraryRootId::try_from(value.as_str()).map_err(|_| PersistenceError::CorruptOrIncompatible)
}

pub(crate) fn map_persistence_operation_error(error: rusqlite::Error) -> PersistenceError {
    match super::errors::operation_error(&error) {
        SqliteOperationError::Constraint => PersistenceError::ConstraintViolation,
        SqliteOperationError::Locked => PersistenceError::DatabaseLocked,
        SqliteOperationError::Failed => PersistenceError::Internal,
        SqliteOperationError::Application(_) => PersistenceError::Internal,
    }
}

fn map_library_refresh_history_error(error: PersistenceError) -> LibraryRefreshHistoryError {
    if error == PersistenceError::CorruptOrIncompatible {
        LibraryRefreshHistoryError::IntegrityConflict
    } else {
        LibraryRefreshHistoryError::Persistence(error)
    }
}

fn corrupt_sqlite(error: PersistenceError) -> SqliteOperationError {
    SqliteOperationError::Application(ApplicationPortError::Persistence(error))
}

#[cfg(all(test, feature = "observer-measurement"))]
mod observer_resource_limit_tests {
    use super::{ObserverHistoryResourceTotals, ObserverJobDetailResourceUsage};
    use crate::sqlite::observer::ObserverV1ResourceLimits;

    #[test]
    fn job_detail_resource_limits_accept_each_boundary_and_reject_one_over() {
        let mut limits = ObserverV1ResourceLimits::candidate();

        macro_rules! assert_job_boundary {
            ($usage_field:ident, $limit_field:ident, $retained_history:expr) => {{
                let limit = limits.$limit_field;
                assert!(limit > 0);
                for (value, expected) in [(limit - 1, true), (limit, true), (limit + 1, false)] {
                    let mut usage = ObserverJobDetailResourceUsage::default();
                    usage.$usage_field = value;
                    assert_eq!(
                        usage.within_limits(limits, $retained_history),
                        expected,
                        "{} at value {value}",
                        stringify!($usage_field)
                    );
                }
            }};
        }

        assert_job_boundary!(scan_runs, max_scan_runs_per_job, false);
        assert_job_boundary!(requested_roots, max_roots_per_job, false);
        assert_job_boundary!(root_outcomes, max_roots_per_job, false);
        assert_job_boundary!(exclusions, max_exclusions_per_job, false);
        assert_job_boundary!(refresh_issues, max_issues_per_job, false);
        assert_job_boundary!(retry_endpoints, max_retry_endpoints_per_job, false);
        assert_job_boundary!(game_refresh_ids, max_game_refresh_ids, false);
        assert_job_boundary!(game_refresh_id_bytes, max_game_refresh_id_bytes, false);
        assert_job_boundary!(requested_root_bytes, max_nested_parent_bytes, false);
        assert_job_boundary!(scalar_bytes, max_scalar_parent_bytes, false);
        assert_job_boundary!(scalar_field_bytes, max_scalar_field_bytes, false);
        assert_job_boundary!(error_context_bytes, max_scalar_parent_bytes, false);
        assert_job_boundary!(error_context_field_bytes, max_error_context_bytes, false);
        assert_job_boundary!(nested_bytes, max_nested_parent_bytes, true);
        let candidate_allocation_limit = limits.max_accounted_allocation_bytes;
        limits.max_accounted_allocation_bytes = usize::MAX;
        assert_job_boundary!(response_bytes, max_response_bytes, false);
        limits.max_accounted_allocation_bytes = candidate_allocation_limit;
        let response_bytes = 1_024;
        let retained_query_allocation_bytes = 2_048;
        let response_peak =
            super::super::observer_v1::accounted_response_allocation_bytes(response_bytes)
                .expect("populated response phase peak is representable");
        let modeled_total = retained_query_allocation_bytes + response_peak;
        limits.max_response_bytes = response_bytes;
        limits.max_response_frame_bytes = response_bytes + 4;
        for (allocation_limit, expected) in [
            (modeled_total - 1, false),
            (modeled_total, true),
            (modeled_total + 1, true),
        ] {
            limits.max_accounted_allocation_bytes = allocation_limit;
            let usage = ObserverJobDetailResourceUsage {
                allocation_bytes: retained_query_allocation_bytes,
                response_bytes,
                ..ObserverJobDetailResourceUsage::default()
            };
            assert_eq!(
                usage.within_limits(limits, false),
                expected,
                "GetJob query allocations plus a populated response at limit {allocation_limit}"
            );
        }
        assert!(
            !ObserverJobDetailResourceUsage {
                allocation_bytes: usize::MAX,
                response_bytes: 1,
                ..ObserverJobDetailResourceUsage::default()
            }
            .within_limits(limits, false),
            "query and response allocation addition rejects overflow"
        );
    }

    #[test]
    fn retained_history_aggregate_limits_accept_each_boundary_and_reject_one_over() {
        let mut limits = ObserverV1ResourceLimits::candidate();

        macro_rules! assert_total_boundary {
            ($usage_field:ident, $total_field:ident, $limit_field:ident) => {{
                let limit = limits.$limit_field;
                assert!(limit > 0);
                for (value, expected) in [(limit - 1, true), (limit, true), (limit + 1, false)] {
                    let mut totals = ObserverHistoryResourceTotals::default();
                    let mut usage = ObserverJobDetailResourceUsage::default();
                    usage.$usage_field = value;
                    assert_eq!(
                        totals.add(usage, limits),
                        expected,
                        "{} at value {value}",
                        stringify!($total_field)
                    );
                }
            }};
        }

        assert_total_boundary!(scan_runs, scan_runs, max_scan_runs_total);
        assert_total_boundary!(requested_roots, requested_roots, max_roots_total);
        assert_total_boundary!(root_outcomes, root_outcomes, max_roots_total);
        assert_total_boundary!(exclusions, exclusions, max_exclusions_total);
        assert_total_boundary!(refresh_issues, refresh_issues, max_issues_total);
        assert_total_boundary!(scalar_bytes, scalar_bytes, max_scalar_total_bytes);
        assert_total_boundary!(
            error_context_bytes,
            error_context_bytes,
            max_scalar_total_bytes
        );
        assert_total_boundary!(nested_bytes, nested_bytes, max_nested_total_bytes);
        let candidate_allocation_limit = limits.max_accounted_allocation_bytes;
        limits.max_accounted_allocation_bytes = usize::MAX;
        assert_total_boundary!(response_bytes, response_bytes, max_response_bytes);
        limits.max_accounted_allocation_bytes = candidate_allocation_limit;
        let response_bytes_per_job = 32;
        let retained_query_allocation_bytes_per_job = 64;
        let aggregate_response_bytes = response_bytes_per_job * 2;
        let aggregate_query_allocation_bytes = retained_query_allocation_bytes_per_job * 2;
        let response_peak = super::super::observer_v1::accounted_response_allocation_bytes(
            aggregate_response_bytes,
        )
        .expect("populated aggregate response phase peak is representable");
        let modeled_total = aggregate_query_allocation_bytes + response_peak;
        limits.max_response_bytes = aggregate_response_bytes;
        limits.max_response_frame_bytes = aggregate_response_bytes + 4;
        for (allocation_limit, expected) in [
            (modeled_total - 1, false),
            (modeled_total, true),
            (modeled_total + 1, true),
        ] {
            limits.max_accounted_allocation_bytes = allocation_limit;
            let mut totals = ObserverHistoryResourceTotals::default();
            let first_usage = ObserverJobDetailResourceUsage {
                allocation_bytes: retained_query_allocation_bytes_per_job,
                response_bytes: response_bytes_per_job,
                ..ObserverJobDetailResourceUsage::default()
            };
            let second_usage = first_usage;
            assert!(
                totals.add(first_usage, limits),
                "first retained detail fits at limit {allocation_limit}"
            );
            assert_eq!(
                totals.add(second_usage, limits),
                expected,
                "retained detail allocations plus the aggregate response at limit {allocation_limit}"
            );
        }
    }

    #[test]
    fn response_copy_allocation_is_charged_for_individual_and_aggregate_history() {
        let mut limits = ObserverV1ResourceLimits::candidate();
        limits.max_response_bytes = 32;
        limits.max_response_frame_bytes = 36;
        limits.max_accounted_allocation_bytes = 99;
        let usage = ObserverJobDetailResourceUsage {
            response_bytes: 32,
            ..ObserverJobDetailResourceUsage::default()
        };

        assert!(
            !usage.within_limits(limits, false),
            "the individual detail path must charge three live response copies"
        );
        assert!(
            !ObserverHistoryResourceTotals::default().add(usage, limits),
            "the cumulative history path must use the same response-copy allowance"
        );
    }

    #[test]
    fn resource_checks_reject_overflow_and_nested_limit_is_history_specific() {
        let limits = ObserverV1ResourceLimits::candidate();
        let mut totals = ObserverHistoryResourceTotals::default();
        assert!(totals.add(
            ObserverJobDetailResourceUsage {
                scan_runs: 1,
                ..ObserverJobDetailResourceUsage::default()
            },
            limits,
        ));
        assert!(!totals.add(
            ObserverJobDetailResourceUsage {
                scan_runs: usize::MAX,
                ..ObserverJobDetailResourceUsage::default()
            },
            limits,
        ));

        let oversized_nested = ObserverJobDetailResourceUsage {
            nested_bytes: limits.max_nested_parent_bytes + 1,
            ..ObserverJobDetailResourceUsage::default()
        };
        assert!(oversized_nested.within_limits(limits, false));
        assert!(!oversized_nested.within_limits(limits, true));

        let overflowing_response = ObserverJobDetailResourceUsage {
            response_bytes: usize::MAX,
            ..ObserverJobDetailResourceUsage::default()
        };
        assert!(!overflowing_response.within_limits(limits, false));
    }
}
