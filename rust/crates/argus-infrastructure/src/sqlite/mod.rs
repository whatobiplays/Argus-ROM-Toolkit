//! Single-threaded SQLite persistence kernel.
//!
//! The executor is deliberately synchronous at the SQLite boundary. Work is
//! serialized through one bounded standard-library channel and one worker-owned
//! connection. This keeps transaction lifetimes and SQLite values on the worker
//! thread while the application-facing API remains callback based.

mod appearance;
mod artwork;
mod connection;
mod errors;
mod executor;
mod jobs;
mod library_view;
mod logical;
mod metadata;
mod migrations;
#[cfg(feature = "observer-v1")]
mod observer;
mod observer_settings;
#[cfg(any(feature = "test-support", feature = "observer-v1"))]
pub mod observer_v1;
mod source_entries;
mod sources;
mod unit_of_work;

pub use appearance::{SqliteAppearanceSettingsQueries, SqliteAppearanceSettingsRepository};
pub use artwork::SqliteArtworkRepository;
#[cfg(feature = "test-support")]
#[doc(hidden)]
pub use connection::{SqliteConnection, SqliteQueryMetrics, SqliteValue};
pub use errors::{MigrationError, SqliteExecutorError, SqliteOperationError};
#[cfg(any(feature = "test-support", feature = "observer-v1"))]
#[doc(hidden)]
pub use executor::ObserverCancellationHandle;
pub use executor::{DEFAULT_QUEUE_CAPACITY, SqliteDatabaseExecutor};
#[cfg(feature = "observer-measurement")]
pub use executor::{
    MeasurementWorkTimingSnapshot, ObserverCancellationMeasurement, ObserverMeasurementPhase,
    ObserverMeasurementWalCheckpoint,
};
pub use jobs::{
    SqliteJobRunRepository, SqliteJobsQueries, SqliteLibraryScanAdmissionContextRepository,
    SqliteLibraryScanTargetRepository, SqliteRefreshIssueRepository, SqliteScanRunRepository,
    SqliteSourceEntryRepository,
};
pub use logical::SqliteLogicalContentRepository;
pub use metadata::SqliteMetadataRepository;
pub use migrations::{
    Migration, MigrationKind, MigrationOutcome, MigrationRegistry, MigrationSummary,
};
#[cfg(feature = "observer-measurement")]
pub use observer::{
    ObserverMeasurementFixtureIds, ObserverMeasurementFixtureManifest,
    ObserverMeasurementFixtureProfile, ObserverMeasurementFixtureProgressEvent,
    ObserverMeasurementResourceEstimate, take_observer_measurement_resource_estimate,
};
#[cfg(feature = "observer-v1")]
pub use observer::{ObserverV1QueryError, ObserverV1ResourceLimits, SqliteObserverV1Queries};
pub use observer_settings::SqliteObserverDiagnosticsSettingsRepository;
pub use source_entries::SqliteSourceEntryQueries;
pub use sources::{
    SqliteLibraryRootQueries, SqliteLibraryRootRepository, SqliteLibrarySourceRepository,
};
pub use unit_of_work::SqliteUnitOfWork;
