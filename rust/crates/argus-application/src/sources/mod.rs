//! Phase 001 library-source and library-root configuration capabilities.

mod derived;
mod events;
mod hierarchy;
mod library;
mod provider;
mod scan;

pub use derived::{
    ArchiveAdmissionError, ArchiveEligibility, DerivedScopeIdentity, evaluate_archive_eligibility,
    reconcile_derived_scope,
};
pub use events::{LibraryRootChanged, LibraryRootsChanged, LibraryRootsSubscriber};
pub use hierarchy::{
    GetSourceEntryHandler, GetSourceEntryQuery, ListSourceEntryChildrenHandler,
    ListSourceEntryChildrenQuery,
};
pub use hierarchy::{
    SourceEntryChildrenPage, SourceEntryCursor, SourceEntryCursorError,
    SourceEntryDetailProjection, SourceEntryProjection, SourceEntryQueries,
};
pub use library::{
    AddLocalLibraryRootAndScanCommand, AddLocalLibraryRootAndScanHandler,
    AddLocalLibraryRootAndScanResult, AddLocalLibraryRootCommand, AddLocalLibraryRootHandler,
    AddLocalLibraryRootResult, GetLibraryRootHandler, GetLibraryRootQuery,
    LibraryRootActiveScanSummary, LibraryRootAvailability, LibraryRootConfiguration,
    LibraryRootLastScanStatus, LibraryRootLastScanSummary, LibraryRootPage, LibraryRootProjection,
    LibraryRootQueries, LibraryRootRepository, LibraryRootScanConfiguration,
    LibraryScanChildAdmission, LibraryScanChildAdmissionIssue, LibraryService,
    LibrarySourceRepository, ListLibraryRootsHandler, ListLibraryRootsQuery, NewLibraryRoot,
    RefreshLibraryCommand, RemoveLibraryRootCommand, RemoveLibraryRootHandler,
    RemoveLibraryRootResult, StartLibraryScanAllCommand, StartLibraryScanAllHandler,
    StartLibraryScanCommand, StartLibraryScanHandler, SyncLocalFilesystemMountedVolumesCommand,
};
pub use provider::{
    DiscoveryPath, DiscoverySegment, EnumerationOutcome, EnumerationResult, LibrarySourceAccess,
    LocalFilesystemBrowseBreadcrumb, LocalFilesystemBrowseCursor, LocalFilesystemBrowseDirectory,
    LocalFilesystemBrowseLocation, LocalFilesystemBrowsePage, LocalFilesystemBrowseProvider,
    LocalFilesystemBrowseRoot, LocalFilesystemProvider, LocalFilesystemRootSelection,
    MAX_LOCAL_FILESYSTEM_BROWSE_PAGE_SIZE, MAX_MOUNTED_LOCAL_FILESYSTEM_VOLUMES,
    MountedLocalFilesystemVolume, ObservedEntryKind, ProviderError, RelativeSourceLocator,
    ResolvedRoot, RootLocator, RootRelationship, SourceAccessError, SourceEntryClassification,
    SourceEntryKind, SourceLocatorKey, SourceObservation, SourceProviderType,
    SourceProviderTypeError, SourceReadHandle, ValidatedLocalRoot,
};
#[cfg(feature = "test-support")]
pub use provider::{
    RootResolutionDiagnostic, RootResolutionDiagnosticBranch, RootResolutionDiagnosticOutcome,
    RootResolutionDiagnosticPhase,
};
pub use scan::LibraryScanOperationHandler;
#[cfg(feature = "test-support")]
pub use scan::{
    LibraryScanDiagnosticEvent, LibraryScanDiagnosticOutcome, LibraryScanDiagnosticStopReason,
};
