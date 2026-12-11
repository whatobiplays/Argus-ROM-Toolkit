//! Transaction-scoped SQLite persistence for ObserverV1 settings.

use argus_application::{ObserverDiagnosticsSettingsRepository, PersistenceError};

use super::appearance::map_observer_diagnostics_enabled;
use super::unit_of_work::SqliteUnitOfWork;

/// Repository view over the ObserverV1 diagnostics preference in one transaction.
pub struct SqliteObserverDiagnosticsSettingsRepository<'scope, 'connection> {
    work: &'scope mut SqliteUnitOfWork<'connection>,
}

impl<'scope, 'connection> SqliteObserverDiagnosticsSettingsRepository<'scope, 'connection> {
    pub(crate) fn new(work: &'scope mut SqliteUnitOfWork<'connection>) -> Self {
        Self { work }
    }
}

impl ObserverDiagnosticsSettingsRepository for SqliteObserverDiagnosticsSettingsRepository<'_, '_> {
    fn get_enabled(&mut self) -> Result<bool, PersistenceError> {
        let value = self.work.observer_diagnostics_enabled()?;
        map_observer_diagnostics_enabled(value)
    }

    fn set_enabled(&mut self, enabled: bool) -> Result<(), PersistenceError> {
        self.work.save_observer_diagnostics_enabled(enabled)
    }
}
