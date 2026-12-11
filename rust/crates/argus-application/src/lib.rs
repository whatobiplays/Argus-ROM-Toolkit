//! Technology-neutral contracts for Argus application use cases and ports.
//!
//! This crate defines the stable vocabulary shared by runtime composition,
//! application handlers, and infrastructure adapters. It intentionally does not
//! expose persistence-driver, bridge, filesystem, or asynchronous-runtime types.

mod artwork;
mod content;
mod diagnostics;
mod errors;
mod events;
mod grouping;
mod hydration;
mod jobs;
mod library;
mod logical;
mod metadata;
mod observability;
mod optical;
mod phase_003;
mod settings;
mod sources;
mod transformation;
mod unit_of_work;

pub use argus_domain::{
    AppearanceSettings, ArtworkAssetId, ArtworkAssetIdError, AvailabilityState,
    ContentProvenanceRole, ContentType, Game, GameContent, GameContentId, GameContentIdError,
    GameContentPresence, GameContentSource, GameId, GameIdError, GameLifecycle, GameMembership,
    GameRedirect, GroupingBasis, HydrationState, IdentificationState, InvalidContentType,
    InvalidPlatformId, JobRunId, JobRunIdError, LibraryRootId, LibraryRootIdError, LibrarySourceId,
    LibrarySourceIdError, MembershipRelationship, PlatformId, ScanRunId, ScanRunIdError,
    SourceEntryId, SourceEntryIdError, ThemeMode, ThemeModeParseError,
};
pub use artwork::{
    ArtworkAsset, ArtworkCandidate, ArtworkReference, ArtworkRepository, ArtworkResolutionPolicy,
    ArtworkSource, ArtworkType, ResolvedArtwork, ResolvedArtworkSet, resolve_artwork,
};
pub use content::{
    IdentityDigest, IdentitySchemeCatalog, IdentitySchemeDescriptor, TransformationDescriptor,
    TransformationRegistry,
};
pub use diagnostics::{
    DiagnosticArtifact, DiagnosticContributor, DiagnosticContributorError, HealthSnapshot,
    SubsystemHealthState,
};
pub use errors::{
    ApplicationError, ApplicationErrorError, ApplicationPortError, ApplicationSeverity,
    ErrorCategory, ErrorCode, ErrorPolicy, MessageKey, PersistenceError, Recoverability,
    RetryPolicy,
};
pub use events::{
    AppearanceSettingsChanged, AppearanceSettingsSubscriber, ApplicationEvent, EventRecorder,
    EventRecordingError, EventSubscriberError, JobProgressChanged, JobStateChanged, JobsSubscriber,
    SourceEntriesChangeScope, SourceEntriesChanged, SourceEntriesSubscriber,
};
pub use grouping::{
    GroupingValidationError, RedirectGraph, validate_continuity_anchor, validate_memberships,
};
pub use hydration::{
    ArtworkAssetStore, ArtworkAssetStoreError, EnrichmentProviderSession, HydrationCoordinator,
    HydrationIssue, HydrationIssueKind, HydrationIssueSource, HydrationMappingCandidate,
    HydrationPlanner, HydrationProviderError, HydrationReport, HydrationTarget,
    HydrationTargetValidationError,
};
pub use jobs::{
    ActiveScanOwnership, AdmittedLibraryScanJob, AdmittedScan, ApplicationEventSink,
    BackgroundOperationHandler, BackgroundOperationStopReason, CancelJobResult,
    GameRefreshJobDetail, JobControlAvailability, JobDetail, JobProgress, JobProgressError,
    JobProgressReporter, JobRunProjection, JobRunRepository, JobRunState, JobRunStateParseError,
    JobSummary, JobSummaryPage, JobsQueries, JobsService, LibraryRefreshAdmissionOutcome,
    LibraryRefreshAdmissionResult, LibraryRefreshHistoryError, LibraryRefreshJobDetail,
    LibraryRefreshRootOutcomeCoverage, LibraryRefreshTrigger, LibraryResolutionRefreshJobDetail,
    LibraryScanAdmissionContext, LibraryScanAdmissionContextRepository,
    LibraryScanAdmissionExclusion, LibraryScanAdmissionResult, LibraryScanAllAdmissionResult,
    LibraryScanAllRequestIdentity, LibraryScanAllRequestIdentityError, LibraryScanAllRequestLookup,
    LibraryScanChildCompletion, LibraryScanExecutionPlan, LibraryScanInvocationKind,
    LibraryScanInvocationKindParseError, LibraryScanJobDetail, LibraryScanRecoveryHandler,
    LibraryScanRetryEvaluation, LibraryScanRootSummary, LibraryScanTarget,
    LibraryScanTargetEligibility, LibraryScanTargetExclusionReason, LibraryScanTargetKind,
    LibraryScanTargetRepository, ListJobsQuery, ListJobsScope, NativeIdentityMatch, NewJobRun,
    NewLibraryScanAdmissionContext, NewLibraryScanTarget, NewScanRun, NewSourceEntry,
    OPERATION_TYPE_GAME_REFRESH, OPERATION_TYPE_LIBRARY_REFRESH,
    OPERATION_TYPE_LIBRARY_RESOLUTION_REFRESH, OPERATION_TYPE_LIBRARY_SCAN, OperationCompletion,
    OperationDetail, OperationHandle, RefreshIssueAccumulator, RefreshIssueError, RefreshIssueFact,
    RefreshIssueKind, RefreshIssueReason, RefreshIssueRepository, RefreshIssueSummary, RefreshMode,
    RefreshProgressFacts, RetryJobAdmissionResult, RetryJobCommand, RetryJobHandler,
    RetryJobResult, RetryNotAdmittedReason, ScanAdmissionReference, ScanProgressFacts,
    ScanRunProjection, ScanRunRepository, ScanRunStatus, ScanRunStatusParseError,
    SourceEntryCoordinates, SourceEntryRecord, SourceEntryRepository, StaleLibraryScanJob,
    StaleLibraryScanQueries, StaleLibraryScanRun, StaleOperationJob, StaleOperationQueries,
    StaleOperationRecoveryHandler, StartLibraryScanAllResult, StartLibraryScanResult,
    aggregate_library_scan_state, evaluate_retry_eligibility,
    evaluate_retry_eligibility_with_trace,
};
pub use library::{
    AvailabilityStateFacetBucket, ContentIdentitySummary, ContentProvenanceMemberSummary,
    ContentProvenanceSummary, GameContentSourceSummary, GameContentSummary, GameDetail,
    GameLibraryPage, GameLibraryRow, GameListCursor, GameMembershipSummary, GetGameResult,
    HydrationStateFacetBucket, IdentityRevisionFencedGameLibraryPage, LibraryFacetQuery,
    LibraryFacets, LibraryFilter, LibraryIdentityViewTokenV2, LibraryScope, LibrarySort,
    LibrarySortDirection, LibrarySortField, LibraryViewToken, ListGamesQuery,
    ListGamesQueryBuilder, LogicalLibraryQueries, MAX_LIBRARY_DISPLAY_TITLE_BYTES,
    MAX_LIBRARY_RELEASE_DATE_BYTES, PlatformFacetBucket, ProvenanceVersionError,
    QueryValidationError, RegionFacetBucket, RevisionFencedGameLibraryPage,
    bounded_library_display_title, bounded_library_release_date,
};
pub use logical::{
    ContentIdentity, ConvergenceOutcome, IdentificationService, IdentityConvergenceStore,
    LogicalContentRepository, LogicalContentUnitOfWork, M3uGroupingError, M3uGroupingMember,
    ProvenanceBasisError, ProvenanceMember, SourceVersionEvidence, SourceVersionKind,
    ValidatedContentDerivation, ValidatedM3uGrouping,
};
pub use metadata::{
    CredentialMutationError, CredentialValidationError, CredentialValidator, ExactMatchEvidence,
    ExternalIdentityMapping, MappingState, MatchBasis, MetadataCandidate, MetadataFieldProvenance,
    MetadataProviderReadiness, MetadataProviderReadinessProjection, MetadataProviderRegistry,
    MetadataProviderService, MetadataProviderSettings, MetadataRepository,
    MetadataResolutionPolicy, MetadataSettings, ProviderCapability, ProviderCapabilityReadiness,
    ProviderDescriptor, ProviderId, ProviderMetadata, ProviderPlatformMapping,
    ProviderReadinessState, ResolvedMetadata, SecureCredentialStore, accept_exact_mapping,
    accept_exact_mappings, resolve_metadata, resolve_provider_metadata,
};
pub use observability::{
    ArchitectureClass, DiagnosticStage, EventName, FailureRole, LogEvent, LogLevel,
    MigrationOutcome, NameError, ObservabilitySink, ObservabilitySinkError, OperationContext,
    OperationName, PathClass, PersistedSettingsReason, PlatformClass, SafeContext,
    SafeContextError, SafeContextField, SafeContextValue, SettingsDomain, StartupCollector,
    SubsystemName, TechnicalClass, TraceEvent, TraceEventPhase, TraceId, TraceIdError, Version,
};
pub use optical::{
    ContentDependencyCandidate, MAX_OPTICAL_DEPENDENCIES, OpticalDependencyError,
    resolve_content_dependencies, resolve_optical_dependencies,
};
pub use phase_003::{
    AddLibraryRootAndRefreshResult, CURRENT_PRIVACY_TERMS_VERSION,
    CompleteLibraryOnboardingAndRefreshResult, LibraryOnboardingProgress, LibraryOnboardingState,
    LibraryProviderSetupDecision, LibraryProviderSetupOutcome, LibraryRefreshCoordinator,
    MetadataProviderSettingsUpdateResult, MetadataSettingsUpdateResult, PrivacyConsent,
    map_transformation_failure,
};
pub use settings::{
    AppearanceSettingsQueries, AppearanceSettingsRepository, GetAppearanceSettingsHandler,
    GetAppearanceSettingsQuery, GetObserverDiagnosticsSettingsQuery, ObserverDiagnosticsSettings,
    ObserverDiagnosticsSettingsQueries, ObserverDiagnosticsSettingsRepository, SettingsService,
    UpdateAppearanceSettingsCommand, UpdateAppearanceSettingsHandler,
    UpdateObserverDiagnosticsSettingsCommand,
};
pub use sources::{
    AddLocalLibraryRootAndScanCommand, AddLocalLibraryRootAndScanHandler,
    AddLocalLibraryRootAndScanResult, AddLocalLibraryRootCommand, AddLocalLibraryRootHandler,
    AddLocalLibraryRootResult, DiscoveryPath, DiscoverySegment, EnumerationOutcome,
    EnumerationResult, GetLibraryRootHandler, GetLibraryRootQuery, GetSourceEntryHandler,
    GetSourceEntryQuery, LibraryRootActiveScanSummary, LibraryRootAvailability, LibraryRootChanged,
    LibraryRootConfiguration, LibraryRootLastScanStatus, LibraryRootLastScanSummary,
    LibraryRootPage, LibraryRootProjection, LibraryRootQueries, LibraryRootRepository,
    LibraryRootScanConfiguration, LibraryRootsChanged, LibraryRootsSubscriber,
    LibraryScanChildAdmission, LibraryScanChildAdmissionIssue, LibraryScanOperationHandler,
    LibraryService, LibrarySourceAccess, LibrarySourceRepository, ListLibraryRootsHandler,
    ListLibraryRootsQuery, ListSourceEntryChildrenHandler, ListSourceEntryChildrenQuery,
    LocalFilesystemBrowseBreadcrumb, LocalFilesystemBrowseCursor, LocalFilesystemBrowseDirectory,
    LocalFilesystemBrowseLocation, LocalFilesystemBrowsePage, LocalFilesystemBrowseProvider,
    LocalFilesystemBrowseRoot, LocalFilesystemProvider, LocalFilesystemRootSelection,
    MAX_LOCAL_FILESYSTEM_BROWSE_PAGE_SIZE, MAX_MOUNTED_LOCAL_FILESYSTEM_VOLUMES,
    MountedLocalFilesystemVolume, NewLibraryRoot, ObservedEntryKind, ProviderError,
    RefreshLibraryCommand, RelativeSourceLocator, RemoveLibraryRootCommand,
    RemoveLibraryRootHandler, RemoveLibraryRootResult, ResolvedRoot, RootLocator, RootRelationship,
    SourceAccessError, SourceEntryChildrenPage, SourceEntryClassification, SourceEntryCursor,
    SourceEntryCursorError, SourceEntryDetailProjection, SourceEntryKind, SourceEntryProjection,
    SourceEntryQueries, SourceLocatorKey, SourceObservation, SourceProviderType,
    SourceProviderTypeError, SourceReadHandle, StartLibraryScanAllCommand,
    StartLibraryScanAllHandler, StartLibraryScanCommand, StartLibraryScanHandler,
    SyncLocalFilesystemMountedVolumesCommand, ValidatedLocalRoot,
};
pub use sources::{
    ArchiveAdmissionError, ArchiveEligibility, DerivedScopeIdentity, evaluate_archive_eligibility,
    reconcile_derived_scope,
};
#[cfg(feature = "test-support")]
pub use sources::{
    LibraryScanDiagnosticEvent, LibraryScanDiagnosticOutcome, LibraryScanDiagnosticStopReason,
    RootResolutionDiagnostic, RootResolutionDiagnosticBranch, RootResolutionDiagnosticOutcome,
    RootResolutionDiagnosticPhase,
};
pub use transformation::{
    DerivedEntryKey, DerivedEntryObservation, DerivedFingerprint, DerivedLocator,
    DerivedScopeOutcome, TransformationBudget, TransformationFailure, TransformationOutput,
};
pub use unit_of_work::{
    EnrichmentUnitOfWork, ObserverDiagnosticsUnitOfWork, RefreshUnitOfWork, UnitOfWork,
    UnitOfWorkFactory,
};
