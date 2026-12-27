//! Phase 000 runtime lifecycle, startup, recovery, and outward event boundary.
//!
//! `KernelBootstrap` remains the compatibility surface for Slice 002/003
//! callers. `ApplicationHost` is the only production owner that constructs
//! and replaces runtime generations; it delegates persistence construction to
//! that existing kernel rather than opening a second database path.

use std::collections::VecDeque;
use std::fmt;
use std::fs;
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, Weak, mpsc};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use argus_application::{
    AddLibraryRootAndRefreshResult, AddLocalLibraryRootAndScanCommand,
    AddLocalLibraryRootAndScanResult, AddLocalLibraryRootResult, AdmittedLibraryScanJob,
    AdmittedScan, AppearanceSettingsSubscriber, ApplicationError, ApplicationPortError,
    BackgroundOperationHandler, BackgroundOperationStopReason, CancelJobResult,
    CompleteLibraryOnboardingAndRefreshResult, ErrorCode, EventSubscriberError, GameId,
    GameLibraryPage, GetGameResult, HydrationReport, HydrationTarget, JobDetail, JobProgress,
    JobProgressChanged, JobProgressReporter, JobRunId, JobRunRepository, JobRunState,
    JobStateChanged, JobSummaryPage, LibraryFacetQuery, LibraryFacets, LibraryOnboardingState,
    LibraryProviderSetupDecision, LibraryRefreshAdmissionOutcome, LibraryRefreshTrigger,
    LibraryRootId, LibraryRootPage, LibraryRootProjection, LibraryScanAdmissionResult,
    LibraryScanAllRequestIdentity, LibraryScanChildAdmission, LibraryScanChildCompletion,
    LibraryScanExecutionPlan, LibraryViewToken, ListGamesQuery, ListJobsQuery,
    ListLibraryRootsQuery, ListSourceEntryChildrenQuery, LocalFilesystemBrowseCursor,
    LocalFilesystemBrowseLocation, LocalFilesystemBrowsePage, LocalFilesystemBrowseRoot,
    LocalFilesystemRootSelection, MetadataProviderSettings, MetadataProviderSettingsUpdateResult,
    MetadataSettings, MetadataSettingsUpdateResult, OperationCompletion, OperationContext,
    OperationName, PrivacyConsent, RefreshIssueAccumulator, RefreshIssueKind, RefreshIssueReason,
    RefreshIssueRepository, RefreshIssueSummary, RefreshMode, RefreshUnitOfWork,
    RemoveLibraryRootResult, RetryJobAdmissionResult, RetryJobCommand,
    RevisionFencedGameLibraryPage, ScanAdmissionReference, SourceEntriesChangeScope,
    SourceEntriesChanged, SourceEntryChildrenPage, SourceEntryDetailProjection, SourceEntryId,
    StartLibraryScanAllResult, StartLibraryScanResult, SubsystemName,
    SyncLocalFilesystemMountedVolumesCommand, TraceId, TransformationBudget, UnitOfWork,
    UnitOfWorkFactory, aggregate_library_scan_state,
};

use crate::{
    FailedRuntimeRecoveryContext, InProcessNotificationSink, KernelBootstrap,
    KernelBootstrapOptions, KernelUnitOfWorkFactory, LibraryExecutionContext, RecoveryCoordinator,
    RuntimeNotificationSink, StartupCoordinator, StartupPhaseObserver, StartupResult, SystemClock,
    background::BackgroundOperationManager,
    events::{PendingEventCollector, finalize_library_roots_update},
    map_application_port_error, new_trace_id,
    operations::{OperationClass, OperationGuard, OperationTracker, ResourceClass},
    record_content_issue, refresh_issue_reason_for_content_error,
    startup::SettingsReadPort,
};
use argus_application::LocalFilesystemProvider;
use argus_application::{LibraryScanOperationHandler, OperationHandle};
use argus_infrastructure::content::ParsingSession;
use argus_infrastructure::local_filesystem::LocalFilesystemProvider as InfraLocalFilesystemProvider;
use argus_infrastructure::local_filesystem::LocalFilesystemSourceAccess;
#[cfg(any(feature = "observer-measurement", feature = "observer-v1"))]
use argus_infrastructure::sqlite::SqliteDatabaseExecutor;

/// Removes only recognized abandoned transformation staging directories.
///
/// Startup treats this cleanup as best effort: an inaccessible stale
/// directory must not prevent the runtime from opening its durable stores.
pub(crate) fn cleanup_transformation_staging(data_directory: &Path) -> std::io::Result<u64> {
    let staging_root =
        data_directory.join(argus_infrastructure::content::TRANSFORMATION_STAGING_DIRECTORY);
    argus_infrastructure::content::cleanup_abandoned_staging(&staging_root)
}

/// Opaque identity for one runtime generation.
#[derive(Clone, Copy, Debug, Eq, Hash, Ord, PartialEq, PartialOrd)]
pub struct RuntimeInstanceId([u8; 16]);

impl RuntimeInstanceId {
    /// Creates a non-zero runtime identity.
    pub fn new() -> Self {
        static COUNTER: AtomicU64 = AtomicU64::new(1);
        let counter = COUNTER.fetch_add(1, Ordering::Relaxed);
        let mut bytes = [0_u8; 16];
        bytes[..8].copy_from_slice(b"ARGUS-RI");
        bytes[8..].copy_from_slice(&counter.to_be_bytes());
        Self(bytes)
    }

    /// Returns whether the identity is non-zero.
    pub fn is_nonzero(self) -> bool {
        self.0 != [0; 16]
    }

    /// Returns the fixed-width wire representation.
    pub fn as_bytes(self) -> [u8; 16] {
        self.0
    }

    /// Parses the fixed-width canonical lowercase hexadecimal identity.
    pub fn from_hex(value: &str) -> Result<Self, RuntimeInstanceIdError> {
        if value.len() != 32 {
            return Err(RuntimeInstanceIdError::InvalidLength);
        }
        let mut bytes = [0_u8; 16];
        for (index, pair) in value.as_bytes().chunks_exact(2).enumerate() {
            bytes[index] = (hex(pair[0])? << 4) | hex(pair[1])?;
        }
        let id = Self(bytes);
        if !id.is_nonzero() {
            return Err(RuntimeInstanceIdError::Zero);
        }
        Ok(id)
    }
}

impl Default for RuntimeInstanceId {
    fn default() -> Self {
        Self::new()
    }
}

impl fmt::Display for RuntimeInstanceId {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        for byte in self.0 {
            write!(formatter, "{byte:02x}")?;
        }
        Ok(())
    }
}

fn hex(value: u8) -> Result<u8, RuntimeInstanceIdError> {
    match value {
        b'0'..=b'9' => Ok(value - b'0'),
        b'a'..=b'f' => Ok(value - b'a' + 10),
        _ => Err(RuntimeInstanceIdError::InvalidHex),
    }
}

/// Failure while decoding a runtime identity.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum RuntimeInstanceIdError {
    InvalidLength,
    InvalidHex,
    Zero,
}

impl fmt::Display for RuntimeInstanceIdError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(match self {
            Self::InvalidLength => "runtime instance id must contain 32 hexadecimal characters",
            Self::InvalidHex => "runtime instance id contains a non-hexadecimal character",
            Self::Zero => "runtime instance id must be non-zero",
        })
    }
}

impl std::error::Error for RuntimeInstanceIdError {}

/// Authoritative runtime lifecycle vocabulary.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum RuntimeLifecycle {
    Uninitialized,
    Starting,
    Ready,
    StartupFailed,
    ShuttingDown,
    Stopped,
}

impl RuntimeLifecycle {
    /// Returns the stable serialized lifecycle value.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Uninitialized => "Uninitialized",
            Self::Starting => "Starting",
            Self::Ready => "Ready",
            Self::StartupFailed => "StartupFailed",
            Self::ShuttingDown => "ShuttingDown",
            Self::Stopped => "Stopped",
        }
    }
}

/// Responsibility-oriented startup phase identity.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum StartupPhase {
    EnvironmentInitialization,
    ObservabilityInitialization,
    ConfigurationInitialization,
    PersistenceInitialization,
    SettingsInitialization,
    CoreServicesInitialization,
    EventInfrastructureInitialization,
    ReadinessValidation,
}

/// Outcome for one mandatory startup phase.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum StartupPhaseOutcome {
    Succeeded,
    Failed,
}

/// Typed observability record for one startup phase.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct StartupPhaseRecord {
    pub phase: StartupPhase,
    pub outcome: StartupPhaseOutcome,
    pub duration_ms: u64,
}

impl StartupPhase {
    /// Returns the fixed mandatory Phase 000 order.
    pub const fn phase_000() -> &'static [Self; 8] {
        &[
            Self::EnvironmentInitialization,
            Self::ObservabilityInitialization,
            Self::ConfigurationInitialization,
            Self::PersistenceInitialization,
            Self::SettingsInitialization,
            Self::CoreServicesInitialization,
            Self::EventInfrastructureInitialization,
            Self::ReadinessValidation,
        ]
    }

    /// Returns the stable serialized phase value.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::EnvironmentInitialization => "EnvironmentInitialization",
            Self::ObservabilityInitialization => "ObservabilityInitialization",
            Self::ConfigurationInitialization => "ConfigurationInitialization",
            Self::PersistenceInitialization => "PersistenceInitialization",
            Self::SettingsInitialization => "SettingsInitialization",
            Self::CoreServicesInitialization => "CoreServicesInitialization",
            Self::EventInfrastructureInitialization => "EventInfrastructureInitialization",
            Self::ReadinessValidation => "ReadinessValidation",
        }
    }
}

/// Declarative failed-startup recovery capability.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum RecoveryActionKind {
    RetryStartup,
    ResetAppearanceSettings,
    ExportDiagnostics,
    CopyTechnicalDetails,
    OpenDataDirectory,
    Exit,
}

/// One generation-bound declarative recovery action.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct RecoveryAction {
    pub kind: RecoveryActionKind,
}

/// Authoritative startup failure context.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct StartupFailure {
    pub phase: StartupPhase,
    pub error: ApplicationError,
    pub recovery_actions: Vec<RecoveryAction>,
    /// Whether sanitized diagnostic contributors were initialized safely.
    pub diagnostics_available: bool,
    /// Whether a safe known data-directory location exists.
    pub data_directory_available: bool,
}

/// Immutable snapshot of one runtime generation.
#[derive(Clone, Debug, Eq, PartialEq)]
pub enum RuntimeState {
    Uninitialized {
        runtime_instance_id: RuntimeInstanceId,
    },
    Starting {
        runtime_instance_id: RuntimeInstanceId,
        phase: Option<StartupPhase>,
    },
    Ready {
        runtime_instance_id: RuntimeInstanceId,
    },
    StartupFailed {
        runtime_instance_id: RuntimeInstanceId,
        failure: StartupFailure,
    },
    ShuttingDown {
        runtime_instance_id: RuntimeInstanceId,
    },
    Stopped {
        runtime_instance_id: RuntimeInstanceId,
    },
}

impl RuntimeState {
    /// Returns the lifecycle discriminator.
    pub const fn lifecycle(&self) -> RuntimeLifecycle {
        match self {
            Self::Uninitialized { .. } => RuntimeLifecycle::Uninitialized,
            Self::Starting { .. } => RuntimeLifecycle::Starting,
            Self::Ready { .. } => RuntimeLifecycle::Ready,
            Self::StartupFailed { .. } => RuntimeLifecycle::StartupFailed,
            Self::ShuttingDown { .. } => RuntimeLifecycle::ShuttingDown,
            Self::Stopped { .. } => RuntimeLifecycle::Stopped,
        }
    }

    /// Returns the generation identity.
    pub const fn runtime_instance_id(&self) -> RuntimeInstanceId {
        match self {
            Self::Uninitialized {
                runtime_instance_id,
            }
            | Self::Starting {
                runtime_instance_id,
                ..
            }
            | Self::Ready {
                runtime_instance_id,
            }
            | Self::StartupFailed {
                runtime_instance_id,
                ..
            }
            | Self::ShuttingDown {
                runtime_instance_id,
            }
            | Self::Stopped {
                runtime_instance_id,
            } => *runtime_instance_id,
        }
    }

    /// Returns the currently attributed startup phase, if any.
    pub const fn startup_phase(&self) -> Option<StartupPhase> {
        match self {
            Self::Starting { phase, .. } => *phase,
            Self::StartupFailed { failure, .. } => Some(failure.phase),
            _ => None,
        }
    }

    /// Returns failed-startup context, if this is a failed snapshot.
    pub const fn startup_failure(&self) -> Option<&StartupFailure> {
        match self {
            Self::StartupFailed { failure, .. } => Some(failure),
            _ => None,
        }
    }
}

/// Typed outward event payloads active in Phase 000.
#[derive(Clone, Debug, Eq, PartialEq)]
pub enum RuntimeEventPayload {
    RuntimeStateChanged {
        lifecycle: RuntimeLifecycle,
    },
    StartupFailed {
        phase: StartupPhase,
    },
    AppearanceSettingsChanged,
    LibraryRootsChanged,
    LibraryRootChanged {
        library_root_id: argus_application::LibraryRootId,
    },
    JobStateChanged {
        job_run_id: JobRunId,
    },
    JobProgress {
        job_run_id: JobRunId,
        phase: String,
        completed_units: Option<u64>,
        total_units: Option<u64>,
        status_key: Option<String>,
    },
    SourceEntriesChanged {
        library_root_id: LibraryRootId,
        scope: SourceEntriesChangeScope,
    },
}

/// Generation and sequence metadata surrounding one notification.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct RuntimeEvent {
    pub runtime_instance_id: RuntimeInstanceId,
    pub sequence: u64,
    pub occurred_at_ms: u64,
    pub payload: RuntimeEventPayload,
}

struct EventStreamState {
    queue: Mutex<VecDeque<RuntimeEvent>>,
    closed: Mutex<bool>,
    wake: Condvar,
}

impl EventStreamState {
    fn new() -> Arc<Self> {
        Arc::new(Self {
            queue: Mutex::new(VecDeque::new()),
            closed: Mutex::new(false),
            wake: Condvar::new(),
        })
    }

    pub(crate) fn close(&self) {
        if let Ok(mut closed) = self.closed.lock() {
            *closed = true;
            self.wake.notify_all();
        }
    }
}

/// One logical native event connection. Reconnecting replaces the previous
/// connection for the same generation and closes its receiver.
pub struct RuntimeEventSubscription {
    state: Arc<EventStreamState>,
    host: Weak<HostInner>,
    connection_id: u64,
}

impl RuntimeEventSubscription {
    /// Waits for the next event or returns an error when the connection closes.
    pub fn recv(&self) -> Result<RuntimeEvent, RuntimeEventStreamError> {
        let mut queue = self
            .state
            .queue
            .lock()
            .map_err(|_| RuntimeEventStreamError::Internal)?;
        loop {
            if let Some(event) = queue.pop_front() {
                return Ok(event);
            }
            let closed = *self
                .state
                .closed
                .lock()
                .map_err(|_| RuntimeEventStreamError::Internal)?;
            if closed {
                return Err(RuntimeEventStreamError::Closed);
            }
            queue = self
                .state
                .wake
                .wait(queue)
                .map_err(|_| RuntimeEventStreamError::Internal)?;
        }
    }

    /// Attempts to retrieve an event without blocking.
    pub fn try_recv(&self) -> Result<Option<RuntimeEvent>, RuntimeEventStreamError> {
        let mut queue = self
            .state
            .queue
            .lock()
            .map_err(|_| RuntimeEventStreamError::Internal)?;
        if let Some(event) = queue.pop_front() {
            return Ok(Some(event));
        }
        if *self
            .state
            .closed
            .lock()
            .map_err(|_| RuntimeEventStreamError::Internal)?
        {
            return Err(RuntimeEventStreamError::Closed);
        }
        Ok(None)
    }
}

impl Drop for RuntimeEventSubscription {
    fn drop(&mut self) {
        if let Some(host) = self.host.upgrade()
            && let Ok(mut active) = host.active_event.lock()
            && active
                .as_ref()
                .is_some_and(|connection| connection.connection_id == self.connection_id)
        {
            active.take();
            self.state.close();
        }
    }
}

/// Failure returned after a native event connection is no longer usable.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum RuntimeEventStreamError {
    /// Expected lifecycle closure (shutdown, generation replacement, or
    /// client-teardown admission invalidation).
    Closed,
    /// Internal synchronization failure (poisoned mutex/condvar) that must
    /// remain observable as a transport failure.
    Internal,
}

pub struct EventBoundary {
    next_sequence: AtomicU64,
    active: Mutex<Option<Arc<EventStreamState>>>,
    closed: AtomicBool,
    attach_epoch: AtomicU64,
}

impl EventBoundary {
    pub(crate) fn new() -> Arc<Self> {
        Arc::new(Self {
            next_sequence: AtomicU64::new(0),
            active: Mutex::new(None),
            closed: AtomicBool::new(false),
            attach_epoch: AtomicU64::new(0),
        })
    }

    fn attach(
        &self,
        expected_attach_epoch: u64,
    ) -> Result<Arc<EventStreamState>, RuntimeEventStreamError> {
        let mut active = match self.active.lock() {
            Ok(guard) => guard,
            Err(poison) => {
                let mut guard = poison.into_inner();
                if let Some(state) = guard.take() {
                    state.close();
                }
                self.active.clear_poison();
                return Err(RuntimeEventStreamError::Internal);
            }
        };
        // The active lock serializes attach against close: either attach sees
        // the boundary closed and fails, or close later takes and closes the
        // freshly attached state. Teardown invalidates the admission epoch so
        // a delayed attach from the retiring client is rejected while a fresh
        // client with the current epoch is still admitted.
        if self.closed.load(Ordering::SeqCst)
            || expected_attach_epoch != self.attach_epoch.load(Ordering::SeqCst)
        {
            return Err(RuntimeEventStreamError::Closed);
        }
        let state = EventStreamState::new();
        if let Some(previous) = active.replace(Arc::clone(&state)) {
            previous.close();
        }
        Ok(state)
    }

    pub(crate) fn emit(
        &self,
        runtime_instance_id: RuntimeInstanceId,
        payload: RuntimeEventPayload,
    ) {
        let sequence = self.next_sequence.fetch_add(1, Ordering::SeqCst) + 1;
        let event = RuntimeEvent {
            runtime_instance_id,
            sequence,
            occurred_at_ms: SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map(|duration| duration.as_millis() as u64)
                .unwrap_or_default(),
            payload,
        };
        if let Ok(active) = self.active.lock()
            && let Some(state) = active.as_ref()
            && let Ok(mut queue) = state.queue.lock()
        {
            if queue.len() == 64 {
                queue.pop_front();
            }
            queue.push_back(event);
            state.wake.notify_one();
        }
    }

    pub(crate) fn close(&self) {
        self.closed.store(true, Ordering::SeqCst);
        if let Ok(mut active) = self.active.lock()
            && let Some(state) = active.take()
        {
            state.close();
        }
    }

    /// Returns the current admission epoch for fresh subscriptions.
    pub(crate) fn attach_epoch(&self) -> u64 {
        self.attach_epoch.load(Ordering::SeqCst)
    }

    /// Invalidates outstanding subscription admission without closing the
    /// boundary: the admission epoch advances and the active connection is
    /// closed/released. A delayed attach carrying the old epoch is rejected,
    /// while a fresh attach reading the new epoch is admitted. A poisoned
    /// active lock is recovered so the physical connection is still released,
    /// but the teardown failure remains observable.
    pub(crate) fn invalidate(&self) -> Result<(), RuntimeEventStreamError> {
        self.attach_epoch.fetch_add(1, Ordering::SeqCst);
        let mut active = match self.active.lock() {
            Ok(guard) => guard,
            Err(poison) => {
                let mut guard = poison.into_inner();
                if let Some(state) = guard.take() {
                    state.close();
                }
                self.active.clear_poison();
                return Err(RuntimeEventStreamError::Internal);
            }
        };
        if let Some(state) = active.take() {
            state.close();
        }
        Ok(())
    }

    /// Returns whether this boundary can still deliver notifications.
    pub fn is_open(&self) -> bool {
        !self.closed.load(Ordering::SeqCst)
    }
}

#[derive(Clone)]
pub(crate) struct RuntimeEventSubscriber {
    pub(crate) outward: Option<Arc<dyn RuntimeNotificationSink>>,
}

/// Publishes startup phase transitions into the owning runtime state.
struct StartupPhasePublisher<'a> {
    host: &'a ApplicationHost,
    generation_id: RuntimeInstanceId,
}

impl StartupPhaseObserver for StartupPhasePublisher<'_> {
    fn phase_started(&self, phase: StartupPhase) {
        if let Ok(mut generation) = self.host.lock_generation()
            && generation.state.lifecycle() == RuntimeLifecycle::Starting
            && generation.id == self.generation_id
        {
            generation.state = RuntimeState::Starting {
                runtime_instance_id: generation.id,
                phase: Some(phase),
            };
        }
    }
}

/// Marks startup activity and clears it on drop.
struct StartupActivityGuard<'a> {
    host: &'a ApplicationHost,
}

impl Drop for StartupActivityGuard<'_> {
    fn drop(&mut self) {
        if let Ok(mut active) = self.host.inner.startup_active.lock() {
            *active = false;
            self.host.inner.startup_condvar.notify_all();
        }
    }
}

impl AppearanceSettingsSubscriber for RuntimeEventSubscriber {
    fn appearance_settings_changed(
        &self,
        _event: argus_application::AppearanceSettingsChanged,
    ) -> Result<(), EventSubscriberError> {
        if let Some(sink) = &self.outward
            && sink
                .publish(RuntimeEventPayload::AppearanceSettingsChanged)
                .is_err()
        {
            return Err(EventSubscriberError::Failed);
        }
        Ok(())
    }
}

impl argus_application::LibraryRootsSubscriber for RuntimeEventSubscriber {
    fn library_roots_changed(
        &self,
        _event: argus_application::LibraryRootsChanged,
    ) -> Result<(), EventSubscriberError> {
        if let Some(sink) = &self.outward
            && sink
                .publish(RuntimeEventPayload::LibraryRootsChanged)
                .is_err()
        {
            return Err(EventSubscriberError::Failed);
        }
        Ok(())
    }

    fn library_root_changed(
        &self,
        event: argus_application::LibraryRootChanged,
    ) -> Result<(), EventSubscriberError> {
        if let Some(sink) = &self.outward
            && sink
                .publish(RuntimeEventPayload::LibraryRootChanged {
                    library_root_id: event.library_root_id,
                })
                .is_err()
        {
            return Err(EventSubscriberError::Failed);
        }
        Ok(())
    }
}

impl argus_application::JobsSubscriber for RuntimeEventSubscriber {
    fn job_state_changed(&self, event: JobStateChanged) -> Result<(), EventSubscriberError> {
        if let Some(sink) = &self.outward
            && sink
                .publish(RuntimeEventPayload::JobStateChanged {
                    job_run_id: event.job_run_id,
                })
                .is_err()
        {
            return Err(EventSubscriberError::Failed);
        }
        Ok(())
    }

    fn job_progress_changed(&self, event: JobProgressChanged) -> Result<(), EventSubscriberError> {
        if let Some(sink) = &self.outward
            && sink
                .publish(RuntimeEventPayload::JobProgress {
                    job_run_id: event.progress.job_run_id(),
                    phase: event.progress.phase().to_owned(),
                    completed_units: event.progress.completed_units(),
                    total_units: event.progress.total_units(),
                    status_key: event.progress.status_key().map(str::to_owned),
                })
                .is_err()
        {
            return Err(EventSubscriberError::Failed);
        }
        Ok(())
    }
}

impl argus_application::SourceEntriesSubscriber for RuntimeEventSubscriber {
    fn source_entries_changed(
        &self,
        event: SourceEntriesChanged,
    ) -> Result<(), EventSubscriberError> {
        if let Some(sink) = &self.outward
            && sink
                .publish(RuntimeEventPayload::SourceEntriesChanged {
                    library_root_id: event.library_root_id,
                    scope: event.scope,
                })
                .is_err()
        {
            return Err(EventSubscriberError::Failed);
        }
        Ok(())
    }
}

/// One concrete runtime generation owned by `ApplicationHost`.
pub struct ApplicationRuntime {
    pub(crate) id: RuntimeInstanceId,
    pub(crate) state: RuntimeState,
    kernel: Option<Arc<Mutex<Option<KernelBootstrap>>>>,
    pub(crate) events: Arc<EventBoundary>,
    operations: Arc<Mutex<OperationTracker>>,
    pub(crate) recovery_context: Option<Arc<FailedRuntimeRecoveryContext>>,
    pub(crate) background: Option<Arc<BackgroundOperationManager<crate::KernelUnitOfWorkFactory>>>,
}

impl ApplicationRuntime {
    fn new() -> Self {
        let id = RuntimeInstanceId::new();
        Self {
            id,
            state: RuntimeState::Uninitialized {
                runtime_instance_id: id,
            },
            kernel: None,
            events: EventBoundary::new(),
            operations: Arc::new(Mutex::new(OperationTracker::new())),
            recovery_context: None,
            background: None,
        }
    }

    /// Returns this generation's opaque identity.
    pub fn runtime_instance_id(&self) -> RuntimeInstanceId {
        self.id
    }

    /// Returns the authoritative lifecycle snapshot owned by this runtime.
    pub fn state(&self) -> &RuntimeState {
        &self.state
    }

    /// Returns the lifecycle discriminator without exposing implementation
    /// details of persistence or event delivery.
    pub fn lifecycle(&self) -> RuntimeLifecycle {
        self.state.lifecycle()
    }

    /// Returns a shared handle to the generation kernel, if present.
    fn kernel_handle(&self) -> Option<Arc<Mutex<Option<KernelBootstrap>>>> {
        self.kernel.clone()
    }

    /// Removes the kernel from shared storage for consumption.
    pub(crate) fn take_kernel(&mut self) -> Option<KernelBootstrap> {
        self.kernel
            .as_ref()
            .and_then(|handle| handle.lock().ok())
            .and_then(|mut guard| guard.take())
    }

    /// Takes the kernel only when its lock is immediately available.
    pub(crate) fn try_take_kernel(&self) -> Option<KernelBootstrap> {
        self.kernel
            .as_ref()
            .and_then(|handle| handle.try_lock().ok().and_then(|mut guard| guard.take()))
    }

    /// Evaluates the single centralized admission gate for one operation.
    pub fn admit_operation(
        &self,
        class: OperationClass,
        subsystem: &'static str,
        operation: &'static str,
    ) -> Result<(OperationContext, OperationGuard), ApplicationError> {
        let context = OperationContext::new(
            new_trace_id(),
            SubsystemName::try_from(subsystem).expect("static subsystem is valid"),
            OperationName::try_from(operation).expect("static operation is valid"),
        );
        let guard = self.admit_operation_with_context(&context, class)?;
        Ok((context, guard))
    }

    /// Admits one operation under an already-created top-level context.
    pub fn admit_operation_with_context(
        &self,
        context: &OperationContext,
        class: OperationClass,
    ) -> Result<OperationGuard, ApplicationError> {
        let mut tracker = self.operations.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        if tracker.is_cancellation_requested() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        match self.state.lifecycle() {
            RuntimeLifecycle::Ready => {}
            RuntimeLifecycle::Uninitialized | RuntimeLifecycle::Starting => {
                return Err(runtime_error_with_trace(
                    ErrorCode::RuntimeNotReady,
                    context.trace_id(),
                ));
            }
            RuntimeLifecycle::StartupFailed => {
                return Err(runtime_error_with_trace(
                    ErrorCode::RuntimeStartupFailed,
                    context.trace_id(),
                ));
            }
            RuntimeLifecycle::ShuttingDown => {
                return Err(runtime_error_with_trace(
                    ErrorCode::RuntimeShuttingDown,
                    context.trace_id(),
                ));
            }
            RuntimeLifecycle::Stopped => {
                return Err(runtime_error_with_trace(
                    ErrorCode::RuntimeStopped,
                    context.trace_id(),
                ));
            }
        }
        let _ = class;
        let Some(token) = tracker.admit() else {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        };
        Ok(OperationGuard::new(token, Arc::clone(&self.operations)))
    }
}

struct ActiveEventConnection {
    connection_id: u64,
    state: Arc<EventStreamState>,
}

/// Terminal result of a user-selected diagnostics export.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum DiagnosticsExportOutcome {
    Created,
    Partial,
}

/// Safe summary returned after diagnostics have been written locally.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct DiagnosticsExport {
    pub outcome: DiagnosticsExportOutcome,
    pub destination_classification: &'static str,
}

/// Stable backend/platform-relative location for the completed Android
/// diagnostics artifact. The absolute application-data root is supplied by
/// the host and is intentionally not part of the bridge contract.
pub const STARTUP_DIAGNOSTICS_ARTIFACT_RELATIVE_PATH: &str =
    "diagnostics/startup-diagnostics-v1.zip";

/// Copy-safe technical details for a failed startup generation.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct TechnicalDetails {
    pub text: String,
}

pub(crate) struct HostInner {
    options: KernelBootstrapOptions,
    #[cfg(feature = "test-support")]
    test_credential_store_mode: Option<crate::TestCredentialStoreMode>,
    notification_sink: Arc<dyn RuntimeNotificationSink>,
    _recovery_coordinator: RecoveryCoordinator,
    current: Mutex<ApplicationRuntime>,
    startup_history: Mutex<Vec<StartupPhaseRecord>>,
    active_event: Mutex<Option<ActiveEventConnection>>,
    next_connection_id: AtomicU64,
    shutdown_incomplete: AtomicBool,
    #[cfg(test)]
    fail_shutdown_reaper_spawn: AtomicBool,
    top_level_operations: Arc<Mutex<OperationTracker>>,
    startup_active: Mutex<bool>,
    startup_condvar: Condvar,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum ShutdownLeaseDecision {
    Normal,
    ReaperOwns,
    ReleaseKernel,
}

/// Application-lifetime owner of one current runtime generation.
#[derive(Clone)]
pub struct ApplicationHost {
    inner: Arc<HostInner>,
}

impl ApplicationHost {
    /// Installs a fresh generation under an existing recovery request trace.
    pub(crate) fn install_fresh_generation_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<RuntimeState, ApplicationError> {
        self.replace_with_new_generation_with_context(expected_runtime_instance_id, context)?;
        self.initialize()
    }

    /// Creates an uninitialized host with the supplied embedding options.
    pub fn new(options: KernelBootstrapOptions) -> Self {
        Self::with_notification_sink(options, Arc::new(InProcessNotificationSink::new()))
    }

    /// Creates a host with an explicit outward notification sink.
    pub fn with_notification_sink(
        options: KernelBootstrapOptions,
        notification_sink: Arc<dyn RuntimeNotificationSink>,
    ) -> Self {
        #[cfg(feature = "test-support")]
        {
            Self::with_notification_sink_inner(options, notification_sink, None)
        }
        #[cfg(not(feature = "test-support"))]
        {
            Self::with_notification_sink_inner(options, notification_sink)
        }
    }

    /// Creates a host with an explicitly selected test-only credential store.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn new_with_test_credential_store_for_tests(
        options: KernelBootstrapOptions,
        mode: crate::TestCredentialStoreMode,
    ) -> Self {
        Self::with_notification_sink_inner(
            options,
            Arc::new(InProcessNotificationSink::new()),
            Some(mode),
        )
    }

    fn with_notification_sink_inner(
        options: KernelBootstrapOptions,
        notification_sink: Arc<dyn RuntimeNotificationSink>,
        #[cfg(feature = "test-support")] test_credential_store_mode: Option<
            crate::TestCredentialStoreMode,
        >,
    ) -> Self {
        Self {
            inner: Arc::new(HostInner {
                options,
                #[cfg(feature = "test-support")]
                test_credential_store_mode,
                notification_sink,
                _recovery_coordinator: RecoveryCoordinator,
                current: Mutex::new(ApplicationRuntime::new()),
                startup_history: Mutex::new(Vec::new()),
                active_event: Mutex::new(None),
                next_connection_id: AtomicU64::new(1),
                shutdown_incomplete: AtomicBool::new(false),
                #[cfg(test)]
                fail_shutdown_reaper_spawn: AtomicBool::new(false),
                top_level_operations: Arc::new(Mutex::new(OperationTracker::new())),
                startup_active: Mutex::new(false),
                startup_condvar: Condvar::new(),
            }),
        }
    }

    /// Returns whether the last bounded shutdown drain timed out.
    pub fn shutdown_was_incomplete(&self) -> bool {
        self.inner.shutdown_incomplete.load(Ordering::SeqCst)
    }

    /// Test-only seam to exercise the no-new-thread shutdown lease path.
    #[cfg(test)]
    fn fail_next_shutdown_reaper_spawn_for_tests(&self) {
        self.inner
            .fail_shutdown_reaper_spawn
            .store(true, Ordering::SeqCst);
    }

    /// Test-only startup activity accessor.
    #[cfg(test)]
    pub(crate) fn startup_active_for_tests(&self) -> bool {
        *self
            .inner
            .startup_active
            .lock()
            .expect("startup activity lock")
    }

    /// Test-only poison seam for the top-level operation tracker.
    #[cfg(test)]
    pub(crate) fn poison_top_level_tracker_for_tests(&self) {
        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = self
                .inner
                .top_level_operations
                .lock()
                .expect("tracker lock");
            panic!("poison for shutdown trace test");
        }));
    }

    /// Test-only failed generation whose retained kernel fails shutdown.
    #[cfg(test)]
    pub(crate) fn install_failing_shutdown_generation_for_tests(&self) -> RuntimeInstanceId {
        let directory = Box::leak(Box::new(tempfile::tempdir().expect("tempdir")));
        let kernel = crate::KernelBootstrap::failing_shutdown_kernel_for_tests(directory.path());
        let mut generation = self.lock_generation().expect("generation");
        generation.kernel = Some(Arc::new(Mutex::new(Some(kernel))));
        let id = generation.id;
        generation.state = RuntimeState::StartupFailed {
            runtime_instance_id: id,
            failure: StartupFailure {
                phase: StartupPhase::SettingsInitialization,
                error: ApplicationError::from_code(
                    ErrorCode::ConfigurationPersistedSettingsInvalid,
                    new_trace_id(),
                    argus_application::SafeContext::new(),
                )
                .expect("error"),
                recovery_actions: vec![
                    RecoveryAction {
                        kind: RecoveryActionKind::RetryStartup,
                    },
                    RecoveryAction {
                        kind: RecoveryActionKind::Exit,
                    },
                ],
                diagnostics_available: true,
                data_directory_available: true,
            },
        };
        id
    }

    /// Test-only access to the current generation's background manager.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn background_manager_for_tests(
        &self,
    ) -> Option<Arc<BackgroundOperationManager<crate::KernelUnitOfWorkFactory>>> {
        let generation = self.lock_generation().ok()?;
        generation.background.clone()
    }

    /// Test-only: forces the next execution-scoped source access open to
    /// return the supplied error once.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn fail_next_source_open_for_tests(
        &self,
        error: argus_application::SourceAccessError,
    ) -> bool {
        let Ok(generation) = self.lock_generation() else {
            return false;
        };
        let Some(handle) = generation.kernel_handle() else {
            return false;
        };
        let Ok(kernel_guard) = handle.lock() else {
            return false;
        };
        let Some(kernel) = kernel_guard.as_ref() else {
            return false;
        };
        kernel
            .local_filesystem_provider()
            .fail_next_open_for_tests(error);
        true
    }

    /// Begins one top-level request/response bridge operation.
    pub fn begin_operation(
        &self,
        subsystem: &'static str,
        operation: &'static str,
    ) -> Result<(OperationContext, OperationGuard), ApplicationError> {
        let mut tracker = self
            .inner
            .top_level_operations
            .lock()
            .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
        if tracker.is_cancellation_requested() {
            return Err(crate::operations::cancelled_error());
        }
        let Some(token) = tracker.admit() else {
            return Err(crate::operations::cancelled_error());
        };
        let context = OperationContext::new(
            new_trace_id(),
            SubsystemName::try_from(subsystem).expect("static subsystem is valid"),
            OperationName::try_from(operation).expect("static operation is valid"),
        );
        Ok((
            context,
            OperationGuard::new(token, Arc::clone(&self.inner.top_level_operations)),
        ))
    }

    /// Runs one operation against the ready generation's kernel.
    fn with_ready_kernel<T>(
        &self,
        context: &OperationContext,
        operation: impl FnOnce(&KernelBootstrap) -> Result<T, ApplicationError>,
    ) -> Result<T, ApplicationError> {
        let handle = {
            let generation = self.lock_generation_with_context(context)?;
            generation.kernel_handle().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?
        };
        let kernel_guard = handle.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel = kernel_guard.as_ref().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        operation(kernel)
    }

    fn with_admitted_kernel<T>(
        &self,
        context: &OperationContext,
        class: OperationClass,
        operation: impl FnOnce(&KernelBootstrap) -> Result<T, ApplicationError>,
    ) -> Result<T, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, class)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, operation)
    }

    /// Runs one ObserverV1 request only on the endpoint's runtime generation.
    ///
    /// The generation check and operation admission share the runtime lock.
    /// The lifecycle lease remains active for the full closure, while the
    /// kernel lock is released before request work begins so ordinary
    /// application operations can use their normal admission path.
    #[cfg(feature = "observer-v1")]
    #[doc(hidden)]
    pub fn with_observer_v1_executor<T>(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        operation: impl FnOnce(SqliteDatabaseExecutor, OperationContext) -> T,
    ) -> Result<T, ApplicationError> {
        let (context, _lifecycle_lease) = self.begin_operation("observer", "request")?;
        let (kernel_handle, _admission_guard) = {
            let generation = self.lock_generation_with_context(&context)?;
            if generation.id != expected_runtime_instance_id {
                return Err(runtime_error_with_trace(
                    ErrorCode::RuntimeStaleInstance,
                    context.trace_id(),
                ));
            }
            let admission =
                generation.admit_operation_with_context(&context, OperationClass::Query)?;
            if admission.token().is_cancelled() {
                return Err(crate::operations::cancelled_error_with_trace(
                    context.trace_id(),
                ));
            }
            let handle = generation.kernel_handle().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            (handle, admission)
        };
        let executor = {
            let kernel_guard = kernel_handle.lock().map_err(|_| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let kernel = kernel_guard.as_ref().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            kernel.executor.clone().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?
        };
        Ok(operation(executor, context))
    }

    /// Runs a measurement closure on the executor owned by the ready generation.
    ///
    /// The lifecycle lease stays active until the closure returns. The kernel
    /// lock is released before the measurement runs, so normal application and
    /// background work can contend on the same SQLite worker.
    #[cfg(feature = "observer-measurement")]
    #[doc(hidden)]
    pub fn with_observer_measurement_executor<T>(
        &self,
        operation: impl FnOnce(SqliteDatabaseExecutor, OperationContext) -> T,
    ) -> Result<T, ApplicationError> {
        let (context, _lifecycle_lease) = self.begin_operation("observer", "measurement")?;
        let executor = self.with_admitted_kernel(&context, OperationClass::Query, |kernel| {
            kernel.executor.clone().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })
        })?;
        Ok(operation(executor, context))
    }

    /// Runs a transport response only while its owning runtime generation is current.
    ///
    /// This path does not reserve SQLite query capacity. The lifecycle lease
    /// stays active through the response write so a replaced runtime cannot
    /// inherit an older endpoint's terminal response.
    #[cfg(feature = "observer-v1")]
    #[doc(hidden)]
    pub fn with_observer_v1_generation<T>(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        operation: impl FnOnce() -> T,
    ) -> Result<T, ApplicationError> {
        let (context, _lifecycle_lease) = self.begin_operation("observer", "response")?;
        let generation = self.lock_generation_with_context(&context)?;
        if generation.id != expected_runtime_instance_id {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStaleInstance,
                context.trace_id(),
            ));
        }
        if generation.state.lifecycle() != RuntimeLifecycle::Ready {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        }
        drop(generation);
        Ok(operation())
    }

    /// Publishes one outward runtime payload through the injected sink route.
    pub(crate) fn publish_outward(&self, payload: RuntimeEventPayload) {
        let _ = self.inner.notification_sink.publish(payload);
    }

    /// Starts the current generation. A reported startup failure is returned
    /// as an inspectable `StartupFailed` snapshot, not as a transport error.
    pub fn initialize(&self) -> Result<RuntimeState, ApplicationError> {
        let generation_id = {
            let generation = self.lock_generation()?;
            generation.id
        };
        self.initialize_inner(
            &StartupPhasePublisher {
                host: self,
                generation_id,
            },
            None,
        )
    }

    fn initialize_inner(
        &self,
        observer: &dyn StartupPhaseObserver,
        settings_read: Option<Box<dyn SettingsReadPort>>,
    ) -> Result<RuntimeState, ApplicationError> {
        let (generation_id, boundary) = {
            let mut generation = self.lock_generation()?;
            if generation.state.lifecycle() != RuntimeLifecycle::Uninitialized {
                return Ok(generation.state.clone());
            }
            {
                let mut active = self
                    .inner
                    .startup_active
                    .lock()
                    .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
                *active = true;
            }
            generation.state = RuntimeState::Starting {
                runtime_instance_id: generation.id,
                phase: Some(StartupPhase::EnvironmentInitialization),
            };
            (generation.id, Arc::clone(&generation.events))
        };
        let _activity = StartupActivityGuard { host: self };
        let should_cancel = || {
            self.lock_generation()
                .map(|generation| {
                    generation.state.lifecycle() != RuntimeLifecycle::Starting
                        || generation.id != generation_id
                })
                .unwrap_or(true)
        };
        #[cfg(feature = "test-support")]
        let result = match self.inner.test_credential_store_mode {
            Some(mode) => StartupCoordinator::run_with_test_credential_store(
                self.inner.options.clone(),
                mode,
                generation_id,
                boundary,
                &SystemClock,
                observer,
                &should_cancel,
                settings_read,
                Some(Arc::clone(&self.inner.notification_sink)),
            ),
            None => StartupCoordinator::run(
                self.inner.options.clone(),
                generation_id,
                boundary,
                &SystemClock,
                observer,
                &should_cancel,
                settings_read,
                Some(Arc::clone(&self.inner.notification_sink)),
            ),
        };
        #[cfg(not(feature = "test-support"))]
        let result = StartupCoordinator::run(
            self.inner.options.clone(),
            generation_id,
            boundary,
            &SystemClock,
            observer,
            &should_cancel,
            settings_read,
            Some(Arc::clone(&self.inner.notification_sink)),
        );
        self.apply_startup_result(result)
    }

    /// Test-only entry point with an injectable phase observer.
    #[cfg(test)]
    pub(crate) fn initialize_for_tests(
        &self,
        observer: &dyn StartupPhaseObserver,
    ) -> Result<RuntimeState, ApplicationError> {
        self.initialize_inner(observer, None)
    }

    /// Test-only startup with an injectable settings-read port.
    #[cfg(test)]
    pub(crate) fn initialize_with_settings_read_for_tests(
        &self,
        settings_read: Box<dyn SettingsReadPort>,
    ) -> Result<RuntimeState, ApplicationError> {
        self.initialize_inner(
            &StartupPhasePublisher {
                host: self,
                generation_id: self.current_state().runtime_instance_id(),
            },
            Some(settings_read),
        )
    }

    /// Returns the authoritative current snapshot.
    pub fn current_state(&self) -> RuntimeState {
        self.inner
            .current
            .lock()
            .expect("runtime generation lock")
            .state
            .clone()
    }

    /// Returns the authoritative current snapshot without panicking on poison.
    /// Reports the active manager stage for a background job in tests.
    #[cfg(feature = "test-support")]
    #[doc(hidden)]
    pub fn background_execution_stage_for_tests(&self, job_run_id: JobRunId) -> String {
        let current = self.inner.current.lock().expect("runtime generation lock");
        current.background.as_ref().map_or_else(
            || "manager=unavailable".to_owned(),
            |manager| manager.execution_stage_for_tests(job_run_id),
        )
    }

    pub fn try_current_state(&self) -> Result<RuntimeState, ApplicationError> {
        Ok(self.lock_generation()?.state.clone())
    }

    /// Returns the current snapshot under an existing top-level context.
    pub fn try_current_state_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<RuntimeState, ApplicationError> {
        Ok(self.lock_generation_with_context(context)?.state.clone())
    }

    /// Returns the fixed startup phase order.
    pub fn startup_phases(&self) -> &'static [StartupPhase; 8] {
        StartupPhase::phase_000()
    }

    /// Returns the most recent sequential phase outcome records.
    pub fn startup_phase_history(&self) -> Vec<StartupPhaseRecord> {
        self.inner
            .startup_history
            .lock()
            .expect("startup history lock")
            .clone()
    }

    /// Retries a failed generation by constructing a fresh generation.
    pub fn retry_startup(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
    ) -> Result<RuntimeState, ApplicationError> {
        let (context, _guard) = self.begin_operation("runtime", "retry_startup")?;
        self.retry_startup_with_context(expected_runtime_instance_id, &context)
    }

    /// Retries startup under an existing top-level recovery context.
    pub fn retry_startup_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<RuntimeState, ApplicationError> {
        RecoveryCoordinator::retry_startup(self, expected_runtime_instance_id, context)
    }

    /// Resets only appearance settings, then starts a fresh generation.
    pub fn reset_appearance_settings(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
    ) -> Result<RuntimeState, ApplicationError> {
        let (context, _guard) = self.begin_operation("runtime", "reset_appearance_settings")?;
        self.reset_appearance_settings_with_context(expected_runtime_instance_id, &context)
    }

    /// Resets appearance settings under an existing recovery context.
    pub fn reset_appearance_settings_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<RuntimeState, ApplicationError> {
        RecoveryCoordinator::reset_appearance_settings(self, expected_runtime_instance_id, context)
    }

    /// Exits a failed generation without starting a replacement.
    pub fn exit_failed_runtime(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
    ) -> Result<RuntimeState, ApplicationError> {
        let (context, _guard) = self.begin_operation("runtime", "exit_failed_runtime")?;
        self.exit_failed_runtime_with_context(expected_runtime_instance_id, &context)
    }

    /// Exits a failed runtime under an existing recovery context.
    pub fn exit_failed_runtime_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<RuntimeState, ApplicationError> {
        RecoveryCoordinator::exit_failed_runtime(self, expected_runtime_instance_id, context)
    }

    /// Shuts down the current generation and closes normal admission.
    pub fn general_shutdown(&self) -> Result<(), ApplicationError> {
        let (context, guard) = self.begin_operation("runtime", "general_shutdown")?;
        self.general_shutdown_with_context(&context, &guard)
    }

    /// Shuts down with an explicit bounded drain deadline.
    #[cfg(test)]
    pub(crate) fn general_shutdown_bounded(
        &self,
        drain_deadline: Duration,
        excluded: Option<&crate::operations::CancellationToken>,
    ) -> Result<(), ApplicationError> {
        let context = OperationContext::new(
            new_trace_id(),
            SubsystemName::try_from("runtime").expect("static subsystem is valid"),
            OperationName::try_from("shutdown").expect("static operation is valid"),
        );
        self.general_shutdown_bounded_with_context(drain_deadline, excluded, &context)
    }

    /// Bounded shutdown carrying a concrete shutdown request trace.
    fn general_shutdown_bounded_with_context(
        &self,
        drain_deadline: Duration,
        excluded: Option<&crate::operations::CancellationToken>,
        context: &OperationContext,
    ) -> Result<(), ApplicationError> {
        let tracker = {
            let mut generation = self.lock_generation_with_context(context)?;
            match generation.state.lifecycle() {
                RuntimeLifecycle::Stopped => return Ok(()),
                RuntimeLifecycle::ShuttingDown => return Ok(()),
                _ => {}
            }
            generation.state = RuntimeState::ShuttingDown {
                runtime_instance_id: generation.id,
            };
            self.publish_outward(RuntimeEventPayload::RuntimeStateChanged {
                lifecycle: RuntimeLifecycle::ShuttingDown,
            });
            generation
                .operations
                .lock()
                .map_err(|_| {
                    runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
                })?
                .request_cancellation();
            Arc::clone(&generation.operations)
        };
        {
            let mut top_level = self.inner.top_level_operations.lock().map_err(|_| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            top_level.request_cancellation();
        }
        let deadline = Instant::now() + drain_deadline;
        let drained = crate::operations::wait_until_empty_until(&tracker, deadline);
        let top_level_drained = crate::operations::wait_until_empty_excluding(
            &self.inner.top_level_operations,
            deadline,
            excluded,
        );
        if !drained || !top_level_drained {
            self.inner.shutdown_incomplete.store(true, Ordering::SeqCst);
        }
        {
            let mut active = self.inner.startup_active.lock().map_err(|_| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            while *active {
                let now = Instant::now();
                if now >= deadline {
                    break;
                }
                let (guard, wait_result) = self
                    .inner
                    .startup_condvar
                    .wait_timeout(active, deadline.saturating_duration_since(now))
                    .map_err(|_| {
                        runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
                    })?;
                active = guard;
                if wait_result.timed_out() {
                    break;
                }
            }
            if *active {
                self.inner.shutdown_incomplete.store(true, Ordering::SeqCst);
            }
        }
        let (manager, kernel_handle) = {
            let mut generation = self.lock_generation_with_context(context)?;
            (generation.background.take(), generation.kernel_handle())
        };
        let (cleanup_decision_tx, cleanup_decision_rx) = mpsc::channel::<ShutdownLeaseDecision>();
        let cleanup_installed =
            if let (Some(manager), Some(kernel_handle)) = (&manager, &kernel_handle) {
                let callback_kernel_handle = Arc::clone(kernel_handle);
                manager.install_idle_cleanup(move || {
                    if matches!(
                        cleanup_decision_rx.recv(),
                        Ok(ShutdownLeaseDecision::ReleaseKernel)
                    ) {
                        Self::release_kernel_lease(callback_kernel_handle);
                    }
                })
            } else {
                false
            };
        let manager_drained = match manager.as_ref() {
            Some(manager) => manager.shutdown_until(deadline),
            None => true,
        };
        if !manager_drained {
            self.inner.shutdown_incomplete.store(true, Ordering::SeqCst);
        }
        let kernel = if manager_drained {
            if cleanup_installed {
                let _ = cleanup_decision_tx.send(ShutdownLeaseDecision::Normal);
            }
            let generation = self.lock_generation_with_context(context)?;
            if generation.kernel_handle().is_some() {
                match generation.try_take_kernel() {
                    Some(kernel) => Some(kernel),
                    None => {
                        self.inner.shutdown_incomplete.store(true, Ordering::SeqCst);
                        None
                    }
                }
            } else {
                None
            }
        } else {
            if let (Some(manager), Some(kernel_handle)) = (manager, kernel_handle) {
                let reaper_manager = manager.clone();
                let reaper_kernel_handle = Arc::clone(&kernel_handle);
                #[cfg(test)]
                let force_reaper_spawn_failure = self
                    .inner
                    .fail_shutdown_reaper_spawn
                    .swap(false, Ordering::SeqCst);
                #[cfg(not(test))]
                let force_reaper_spawn_failure = false;
                let reaper = if force_reaper_spawn_failure {
                    Err(std::io::Error::other("test shutdown reaper spawn failure"))
                } else {
                    std::thread::Builder::new()
                        .name("argus-runtime-shutdown-reaper".to_owned())
                        .spawn(move || {
                            Self::release_shutdown_lease(reaper_manager, reaper_kernel_handle);
                        })
                };
                if cleanup_installed {
                    let decision = if reaper.is_ok() {
                        ShutdownLeaseDecision::ReaperOwns
                    } else {
                        // Thread creation can fail under host resource pressure.
                        // Transfer the lease to the existing manager instead of
                        // making bounded shutdown wait for the active worker.
                        ShutdownLeaseDecision::ReleaseKernel
                    };
                    let _ = cleanup_decision_tx.send(decision);
                }
            }
            None
        };
        if let Some(kernel) = kernel
            && kernel.shutdown().is_err()
        {
            self.inner.shutdown_incomplete.store(true, Ordering::SeqCst);
        }
        let mut generation = self.lock_generation_with_context(context)?;
        generation.state = RuntimeState::Stopped {
            runtime_instance_id: generation.id,
        };
        self.publish_outward(RuntimeEventPayload::RuntimeStateChanged {
            lifecycle: RuntimeLifecycle::Stopped,
        });
        generation.events.close();
        self.clear_active_event();
        Ok(())
    }

    /// Waits for a timed-out background manager and releases its retained kernel.
    ///
    /// A bounded shutdown normally transfers this lease to a detached reaper.
    /// The manager-owned fallback uses the same cleanup path when the host
    /// cannot create that reaper thread.
    fn release_shutdown_lease(
        manager: Arc<BackgroundOperationManager<KernelUnitOfWorkFactory>>,
        kernel_handle: Arc<Mutex<Option<KernelBootstrap>>>,
    ) {
        manager.wait_until_idle();
        Self::release_kernel_lease(kernel_handle);
    }

    /// Releases a kernel lease after its owning background work is idle.
    fn release_kernel_lease(kernel_handle: Arc<Mutex<Option<KernelBootstrap>>>) {
        if let Ok(mut kernel_guard) = kernel_handle.lock()
            && let Some(kernel) = kernel_guard.take()
        {
            let _ = kernel.shutdown();
        }
    }

    /// Shuts down under an existing top-level context, excluding its own token.
    pub fn general_shutdown_with_context(
        &self,
        context: &OperationContext,
        guard: &OperationGuard,
    ) -> Result<(), ApplicationError> {
        self.general_shutdown_bounded_with_context(
            Duration::from_secs(5),
            Some(guard.token()),
            context,
        )
    }

    /// Exports sanitized startup diagnostics as a ZIP archive selected by the
    /// embedding layer. Raw paths, SQL, and unbounded logs never cross this
    /// API; the archive contains only classified, bounded text.
    pub fn export_startup_diagnostics(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        destination: &Path,
    ) -> Result<DiagnosticsExport, ApplicationError> {
        let (context, _guard) = self.begin_operation("runtime", "export_startup_diagnostics")?;
        self.export_startup_diagnostics_with_context(
            expected_runtime_instance_id,
            destination,
            &context,
        )
    }

    /// Exports diagnostics under an existing top-level context.
    pub fn export_startup_diagnostics_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        destination: &Path,
        context: &OperationContext,
    ) -> Result<DiagnosticsExport, ApplicationError> {
        let (recovery_context, generation_id) =
            self.diagnostics_export_context_with_context(expected_runtime_instance_id, context)?;
        let Some(diagnostics) = recovery_context.diagnostics.as_ref() else {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        };
        crate::diagnostics::export_with_contributors(
            diagnostics,
            generation_id,
            destination,
            context.trace_id(),
            Vec::new(),
        )
    }

    /// Creates and atomically publishes the backend-owned diagnostics archive
    /// at the stable relative artifact contract used by Android publication.
    /// No absolute path or archive bytes cross the embedding boundary.
    pub fn export_startup_diagnostics_for_sharing(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
    ) -> Result<DiagnosticsExport, ApplicationError> {
        let (context, _guard) =
            self.begin_operation("runtime", "export_startup_diagnostics_for_sharing")?;
        self.export_startup_diagnostics_for_sharing_with_context(
            expected_runtime_instance_id,
            &context,
        )
    }

    /// Performs backend-owned diagnostics publication under an existing
    /// top-level operation context.
    pub fn export_startup_diagnostics_for_sharing_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<DiagnosticsExport, ApplicationError> {
        let (recovery_context, generation_id) =
            self.diagnostics_export_context_with_context(expected_runtime_instance_id, context)?;
        let Some(directory) = recovery_context.data_directory.as_ref() else {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        };
        if !directory.is_dir() {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        }
        let Some(diagnostics) = recovery_context.diagnostics.as_ref() else {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        };

        let publication_directory = directory.join("diagnostics");
        fs::create_dir_all(&publication_directory).map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let artifact = directory.join(STARTUP_DIAGNOSTICS_ARTIFACT_RELATIVE_PATH);
        let temporary_artifact = publication_directory.join(format!(
            ".startup-diagnostics-v1.zip.{}.tmp",
            context.trace_id()
        ));
        let export = crate::diagnostics::export_with_contributors_classified(
            diagnostics,
            generation_id,
            &temporary_artifact,
            context.trace_id(),
            "backend_owned_diagnostics",
            Vec::new(),
        );
        match export {
            Ok(export) => {
                if fs::rename(&temporary_artifact, &artifact).is_err() {
                    let _ = fs::remove_file(&temporary_artifact);
                    return Err(runtime_error_with_trace(
                        ErrorCode::InternalUnexpected,
                        context.trace_id(),
                    ));
                }
                Ok(export)
            }
            Err(error) => {
                let _ = fs::remove_file(&temporary_artifact);
                Err(error)
            }
        }
    }

    fn diagnostics_export_context_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<(Arc<FailedRuntimeRecoveryContext>, RuntimeInstanceId), ApplicationError> {
        let (recovery_context, generation_id) = {
            let generation = self.lock_generation_with_context(context)?;
            self.validate_failed_generation_with_context(
                &generation,
                expected_runtime_instance_id,
                context,
            )?;
            let failure = generation.state.startup_failure().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::RuntimeStartupFailed, context.trace_id())
            })?;
            if !failure
                .recovery_actions
                .iter()
                .any(|action| action.kind == RecoveryActionKind::ExportDiagnostics)
            {
                return Err(runtime_error_with_trace(
                    ErrorCode::RuntimeStartupFailed,
                    context.trace_id(),
                ));
            }
            (generation.recovery_context.clone(), generation.id)
        };
        let Some(recovery_context) = recovery_context else {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        };
        if recovery_context.diagnostics.is_none() {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        }
        Ok((recovery_context, generation_id))
    }

    /// Returns safe, copyable startup details without revealing local paths.
    pub fn startup_technical_details(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
    ) -> Result<TechnicalDetails, ApplicationError> {
        let (context, _guard) = self.begin_operation("runtime", "startup_technical_details")?;
        self.startup_technical_details_with_context(expected_runtime_instance_id, &context)
    }

    /// Returns technical details under an existing top-level context.
    pub fn startup_technical_details_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<TechnicalDetails, ApplicationError> {
        let recovery_context = {
            let generation = self.lock_generation_with_context(context)?;
            self.validate_failed_generation_with_context(
                &generation,
                expected_runtime_instance_id,
                context,
            )?;
            let failure = generation.state.startup_failure().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::RuntimeStartupFailed, context.trace_id())
            })?;
            if !failure
                .recovery_actions
                .iter()
                .any(|action| action.kind == RecoveryActionKind::CopyTechnicalDetails)
            {
                return Err(runtime_error_with_trace(
                    ErrorCode::RuntimeStartupFailed,
                    context.trace_id(),
                ));
            }
            generation.recovery_context.clone()
        };
        let Some(recovery_context) = recovery_context else {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        };
        let Some(diagnostics) = recovery_context.diagnostics.as_ref() else {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        };
        let failure = &diagnostics.failure;
        Ok(TechnicalDetails {
            text: technical_details_text(
                expected_runtime_instance_id,
                failure,
                failure.data_directory_available,
            ),
        })
    }

    /// Opens the failed generation's data directory with the host desktop
    /// shell when a trusted local path is available.
    pub fn open_startup_data_directory(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
    ) -> Result<(), ApplicationError> {
        let (context, _guard) = self.begin_operation("runtime", "open_startup_data_directory")?;
        self.open_startup_data_directory_with_context(expected_runtime_instance_id, &context)
    }

    /// Opens the data directory under an existing top-level context.
    pub fn open_startup_data_directory_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<(), ApplicationError> {
        let directory = {
            let generation = self.lock_generation_with_context(context)?;
            self.validate_failed_generation_with_context(
                &generation,
                expected_runtime_instance_id,
                context,
            )?;
            let failure = generation.state.startup_failure().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::RuntimeStartupFailed, context.trace_id())
            })?;
            if !failure
                .recovery_actions
                .iter()
                .any(|action| action.kind == RecoveryActionKind::OpenDataDirectory)
            {
                return Err(runtime_error_with_trace(
                    ErrorCode::RuntimeStartupFailed,
                    context.trace_id(),
                ));
            }
            generation
                .recovery_context
                .as_ref()
                .and_then(|context| context.data_directory.clone())
                .ok_or_else(|| {
                    runtime_error_with_trace(ErrorCode::RuntimeStartupFailed, context.trace_id())
                })?
        };
        if !directory.is_dir() {
            return Err(runtime_error_with_trace(
                ErrorCode::InternalUnexpected,
                context.trace_id(),
            ));
        }
        argus_infrastructure::diagnostics::open_data_directory(&directory).map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })
    }

    /// Executes the authoritative appearance query through the admitted ready
    /// generation.
    pub fn get_appearance_settings(
        &self,
    ) -> Result<argus_application::AppearanceSettings, ApplicationError> {
        let (context, _guard) = self.begin_operation("settings", "read")?;
        self.get_appearance_settings_with_context(&context)
    }

    /// Executes the appearance query under an existing top-level context.
    pub fn get_appearance_settings_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<argus_application::AppearanceSettings, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let handle = {
            let generation = self.lock_generation_with_context(context)?;
            generation.kernel_handle().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?
        };
        let kernel_guard = handle.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel = kernel_guard.as_ref().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        kernel.get_appearance_settings_with_context(context)
    }

    /// Reads the persisted ObserverV1 preference only from the expected ready
    /// runtime generation. A stale identity is rejected before the query runs.
    pub fn get_observer_diagnostics_enabled_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<bool, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            if generation.id != expected_runtime_instance_id {
                return Err(runtime_error_with_trace(
                    ErrorCode::RuntimeStaleInstance,
                    context.trace_id(),
                ));
            }
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let handle = {
            let generation = self.lock_generation_with_context(context)?;
            generation.kernel_handle().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?
        };
        let kernel_guard = handle.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel = kernel_guard.as_ref().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        kernel.get_observer_diagnostics_enabled_with_context(context)
    }

    /// Executes the complete-aggregate appearance command through the admitted
    /// ready generation. No authoritative state is echoed on success.
    pub fn update_appearance_settings(
        &self,
        settings: argus_application::AppearanceSettings,
    ) -> Result<(), ApplicationError> {
        let (context, _guard) = self.begin_operation("settings", "update")?;
        self.update_appearance_settings_with_context(&context, settings)
    }

    /// Executes the appearance command under an existing top-level context.
    pub fn update_appearance_settings_with_context(
        &self,
        context: &OperationContext,
        settings: argus_application::AppearanceSettings,
    ) -> Result<(), ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let handle = {
            let generation = self.lock_generation_with_context(context)?;
            generation.kernel_handle().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?
        };
        let kernel_guard = handle.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel = kernel_guard.as_ref().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let token = guard.token().clone();
        let pre_dispatch_token = token.clone();
        let pre_commit_token = token.clone();
        kernel.update_appearance_settings_with_context(
            context,
            settings,
            Arc::new(move || pre_dispatch_token.is_cancelled()),
            Arc::new(move || pre_commit_token.is_cancelled()),
        )
    }

    /// Persists the ObserverV1 preference only for the expected ready runtime
    /// generation, under a lifecycle operation lease.
    pub fn update_observer_diagnostics_enabled_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
        enabled: bool,
    ) -> Result<(), ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            if generation.id != expected_runtime_instance_id {
                return Err(runtime_error_with_trace(
                    ErrorCode::RuntimeStaleInstance,
                    context.trace_id(),
                ));
            }
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let handle = {
            let generation = self.lock_generation_with_context(context)?;
            generation.kernel_handle().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?
        };
        let kernel_guard = handle.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel = kernel_guard.as_ref().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let token = guard.token().clone();
        let before_dispatch = token.clone();
        let before_commit = token.clone();
        kernel.update_observer_diagnostics_enabled_with_context(
            context,
            enabled,
            Arc::new(move || before_dispatch.is_cancelled()),
            Arc::new(move || before_commit.is_cancelled()),
        )
    }

    /// Executes the authoritative configured-root list through the admitted
    /// ready generation.
    pub fn list_library_roots(
        &self,
        query: ListLibraryRootsQuery,
    ) -> Result<LibraryRootPage, ApplicationError> {
        let (context, _guard) = self.begin_operation("sources", "list_library_roots")?;
        self.list_library_roots_with_context(&query, &context)
    }

    /// Executes the root list under an existing top-level context.
    pub fn list_library_roots_with_context(
        &self,
        query: &ListLibraryRootsQuery,
        context: &OperationContext,
    ) -> Result<LibraryRootPage, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.list_library_roots_with_context(query, context)
        })
    }

    /// Executes the bounded baseline logical-library list through the ready
    /// generation.
    pub fn list_games(&self, query: ListGamesQuery) -> Result<GameLibraryPage, ApplicationError> {
        let (context, _guard) = self.begin_operation("library", "list_games")?;
        self.list_games_with_context(query, &context)
    }

    /// Executes the baseline logical-library list under an existing context.
    pub fn list_games_with_context(
        &self,
        query: ListGamesQuery,
        context: &OperationContext,
    ) -> Result<GameLibraryPage, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, move |kernel| {
            kernel.list_games_with_context(&query, context)
        })
    }

    /// Executes one bounded page from a revision-fenced Library view.
    pub fn list_games_revision_fenced(
        &self,
        query: ListGamesQuery,
        token: Option<LibraryViewToken>,
    ) -> Result<RevisionFencedGameLibraryPage, ApplicationError> {
        let (context, _guard) = self.begin_operation("library", "list_games_revision_fenced")?;
        self.list_games_revision_fenced_with_context(query, token, &context)
    }

    /// Executes a revision-fenced Library page under an existing context.
    pub fn list_games_revision_fenced_with_context(
        &self,
        query: ListGamesQuery,
        token: Option<LibraryViewToken>,
        context: &OperationContext,
    ) -> Result<RevisionFencedGameLibraryPage, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, move |kernel| {
            kernel.list_games_revision_fenced_with_context(&query, token.as_ref(), context)
        })
    }

    /// Executes the backend-owned facet query for one logical-library shape.
    pub fn get_library_facets(
        &self,
        query: LibraryFacetQuery,
    ) -> Result<LibraryFacets, ApplicationError> {
        let (context, _guard) = self.begin_operation("library", "get_library_facets")?;
        self.get_library_facets_with_context(query, &context)
    }

    /// Executes the backend-owned facet query under an existing context.
    pub fn get_library_facets_with_context(
        &self,
        query: LibraryFacetQuery,
        context: &OperationContext,
    ) -> Result<LibraryFacets, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, move |kernel| {
            kernel.get_library_facets_with_context(&query, context)
        })
    }

    /// Executes one focused logical-game lookup through the ready generation.
    pub fn get_game(&self, game_id: GameId) -> Result<GetGameResult, ApplicationError> {
        let (context, _guard) = self.begin_operation("library", "get_game")?;
        self.get_game_with_context(game_id, &context)
    }

    /// Executes one focused logical-game lookup under an existing context.
    pub fn get_game_with_context(
        &self,
        game_id: GameId,
        context: &OperationContext,
    ) -> Result<GetGameResult, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, move |kernel| {
            kernel.get_game_with_context(game_id, context)
        })
    }

    /// Executes one focused game lookup fenced to a committed Library view.
    pub fn get_game_revision_fenced(
        &self,
        game_id: GameId,
        token: LibraryViewToken,
    ) -> Result<GetGameResult, ApplicationError> {
        let (context, _guard) = self.begin_operation("library", "get_game_revision_fenced")?;
        self.get_game_revision_fenced_with_context(game_id, token, &context)
    }

    /// Executes a fenced game lookup under an existing context.
    pub fn get_game_revision_fenced_with_context(
        &self,
        game_id: GameId,
        token: LibraryViewToken,
        context: &OperationContext,
    ) -> Result<GetGameResult, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, move |kernel| {
            kernel.get_game_revision_fenced_with_context(game_id, &token, context)
        })
    }

    /// Reads the durable onboarding projection under a query admission.
    pub fn library_onboarding_state_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<LibraryOnboardingState, ApplicationError> {
        self.with_admitted_kernel(context, OperationClass::Query, |kernel| {
            kernel.library_onboarding_state_with_context(context)
        })
    }

    /// Reads the Settings-owned privacy-consent projection.
    pub fn privacy_consent_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<PrivacyConsent, ApplicationError> {
        self.with_admitted_kernel(context, OperationClass::Query, |kernel| {
            kernel.privacy_consent_with_context(context)
        })
    }

    /// Accepts the backend-advertised current privacy-terms version.
    pub fn accept_privacy_terms_with_context(
        &self,
        context: &OperationContext,
        terms_version: String,
    ) -> Result<PrivacyConsent, ApplicationError> {
        self.with_admitted_kernel(context, OperationClass::ImmediateCommand, |kernel| {
            kernel.accept_privacy_terms_with_context(context, terms_version, crate::now_millis())
        })
    }

    /// Commits onboarding metadata preferences without admitting refresh work.
    pub fn confirm_library_metadata_preferences_with_context(
        &self,
        context: &OperationContext,
        settings: MetadataSettings,
    ) -> Result<LibraryOnboardingState, ApplicationError> {
        self.with_admitted_kernel(context, OperationClass::ImmediateCommand, |kernel| {
            kernel.confirm_library_metadata_preferences_with_context(context, settings)
        })
    }

    /// Records the provider setup decision after the kernel validates readiness.
    pub fn record_library_provider_setup_with_context(
        &self,
        context: &OperationContext,
        decision: LibraryProviderSetupDecision,
    ) -> Result<LibraryOnboardingState, ApplicationError> {
        self.with_admitted_kernel(context, OperationClass::ImmediateCommand, |kernel| {
            kernel.record_library_provider_setup_with_context(context, decision)
        })
    }

    /// Commits onboarding completion, then independently admits the initial
    /// refresh. A committed completion is retained when child admission fails.
    pub fn complete_library_onboarding_and_refresh_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<CompleteLibraryOnboardingAndRefreshResult, ApplicationError> {
        let state =
            self.with_admitted_kernel(context, OperationClass::ImmediateCommand, |kernel| {
                kernel.complete_library_onboarding_with_context(context)
            })?;
        match self.refresh_library_with_trigger_with_context(
            context,
            LibraryRefreshTrigger::InitialOnboarding,
        ) {
            Ok(operation_handle) => Ok(
                CompleteLibraryOnboardingAndRefreshResult::OnboardingCompletedAndRefreshAdmitted(
                    state,
                    operation_handle,
                ),
            ),
            Err(error) => Ok(
                CompleteLibraryOnboardingAndRefreshResult::OnboardingCompletedButRefreshNotAdmitted(
                    state, error,
                ),
            ),
        }
    }

    /// Reads local metadata preferences without starting resolution.
    pub fn metadata_settings_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<MetadataSettings, ApplicationError> {
        self.with_admitted_kernel(context, OperationClass::Query, |kernel| {
            kernel.metadata_settings_with_context(context)
        })
    }

    /// Commits metadata preferences and admits local-only resolution when the
    /// durable value changed. The commit is never rolled back by admission.
    pub fn update_metadata_settings_with_context(
        &self,
        context: &OperationContext,
        settings: MetadataSettings,
    ) -> Result<MetadataSettingsUpdateResult, ApplicationError> {
        let (settings, changed) =
            self.with_admitted_kernel(context, OperationClass::ImmediateCommand, |kernel| {
                kernel.update_metadata_settings_with_context(context, settings)
            })?;
        if !changed {
            return Ok(MetadataSettingsUpdateResult::CommittedNoResolutionWork(
                settings,
            ));
        }
        let revision = self.with_admitted_kernel(context, OperationClass::Query, |kernel| {
            kernel.metadata_settings_revision_with_context(context)
        })?;
        match self.start_library_resolution_refresh_with_context(revision, context) {
            Ok(handle) => {
                Ok(MetadataSettingsUpdateResult::CommittedAndResolutionAdmitted(settings, handle))
            }
            Err(error) => Ok(
                MetadataSettingsUpdateResult::CommittedButResolutionNotAdmitted(settings, error),
            ),
        }
    }

    /// Reads provider enablement without starting resolution.
    pub fn metadata_provider_settings_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<MetadataProviderSettings, ApplicationError> {
        self.with_admitted_kernel(context, OperationClass::Query, |kernel| {
            kernel.metadata_provider_settings_with_context(context)
        })
    }

    /// Commits provider enablement and independently admits local resolution.
    pub fn update_metadata_provider_settings_with_context(
        &self,
        context: &OperationContext,
        settings: MetadataProviderSettings,
    ) -> Result<MetadataProviderSettingsUpdateResult, ApplicationError> {
        let (settings, changed) =
            self.with_admitted_kernel(context, OperationClass::ImmediateCommand, |kernel| {
                kernel.update_metadata_provider_settings_with_context(context, settings)
            })?;
        if !changed {
            return Ok(MetadataProviderSettingsUpdateResult::CommittedNoResolutionWork(settings));
        }
        let revision = self.with_admitted_kernel(context, OperationClass::Query, |kernel| {
            kernel.metadata_settings_revision_with_context(context)
        })?;
        match self.start_library_resolution_refresh_with_context(revision, context) {
            Ok(handle) => Ok(
                MetadataProviderSettingsUpdateResult::CommittedAndResolutionAdmitted(
                    settings, handle,
                ),
            ),
            Err(error) => Ok(
                MetadataProviderSettingsUpdateResult::CommittedButResolutionNotAdmitted(
                    settings, error,
                ),
            ),
        }
    }

    /// Reads provider readiness through the currently ready generation.
    pub fn metadata_provider_readiness(
        &self,
    ) -> Result<Vec<argus_application::MetadataProviderReadinessProjection>, ApplicationError> {
        let (context, _guard) = self.begin_operation("metadata", "provider_readiness")?;
        self.metadata_provider_readiness_with_context(&context)
    }

    /// Reads provider readiness under an existing query context.
    pub fn metadata_provider_readiness_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<Vec<argus_application::MetadataProviderReadinessProjection>, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.metadata_provider_readiness_with_context(context)
        })
    }

    /// Hydrates one already identified content target through the reusable
    /// enrichment capability without admitting a JobRun or reacting to a
    /// settings mutation. This runtime entry point is intentionally internal
    /// to the backend composition surface; no bridge command exposes it.
    pub fn hydrate_game_content_with_context(
        &self,
        target: HydrationTarget,
        context: &OperationContext,
        now: i64,
    ) -> Result<HydrationReport, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.hydrate_game_content_with_context(target, context, now)
        })
    }

    /// Writes and validates a provider credential without returning secret
    /// bytes or activating any enrichment work.
    pub fn set_metadata_provider_credential(
        &self,
        provider_id: argus_application::ProviderId,
        secret: Vec<u8>,
    ) -> Result<argus_application::MetadataProviderReadiness, ApplicationError> {
        let (context, _guard) = self.begin_operation("metadata", "set_provider_credential")?;
        self.set_metadata_provider_credential_with_context(provider_id, secret, &context)
    }

    /// Writes and validates a provider credential under an admitted command.
    pub fn set_metadata_provider_credential_with_context(
        &self,
        provider_id: argus_application::ProviderId,
        secret: Vec<u8>,
        context: &OperationContext,
    ) -> Result<argus_application::MetadataProviderReadiness, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, move |kernel| {
            kernel.set_metadata_provider_credential_with_context(provider_id, secret, context)
        })
    }

    /// Writes and validates a SteamGridDB credential without returning secret
    /// bytes. Kept as a typed convenience for existing in-process callers.
    pub fn set_steamgriddb_credential(
        &self,
        secret: Vec<u8>,
    ) -> Result<argus_application::MetadataProviderReadiness, ApplicationError> {
        self.set_metadata_provider_credential(argus_application::ProviderId::SteamGridDb, secret)
    }

    /// Removes a provider credential without exposing prior secret state.
    pub fn remove_metadata_provider_credential(
        &self,
        provider_id: argus_application::ProviderId,
    ) -> Result<argus_application::MetadataProviderReadiness, ApplicationError> {
        let (context, _guard) = self.begin_operation("metadata", "remove_provider_credential")?;
        self.remove_metadata_provider_credential_with_context(provider_id, &context)
    }

    /// Removes a provider credential under an admitted command.
    pub fn remove_metadata_provider_credential_with_context(
        &self,
        provider_id: argus_application::ProviderId,
        context: &OperationContext,
    ) -> Result<argus_application::MetadataProviderReadiness, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.remove_metadata_provider_credential_with_context(provider_id, context)
        })
    }

    /// Removes the SteamGridDB credential without exposing prior secret state.
    /// Kept as a typed convenience for existing in-process callers.
    pub fn remove_steamgriddb_credential(
        &self,
    ) -> Result<argus_application::MetadataProviderReadiness, ApplicationError> {
        self.remove_metadata_provider_credential(argus_application::ProviderId::SteamGridDb)
    }

    /// Reads bounded artwork bytes through the backend worker.
    pub fn get_artwork_asset_bytes(
        &self,
        asset_id: argus_domain::ArtworkAssetId,
    ) -> Result<crate::ArtworkAssetBytes, ApplicationError> {
        let (context, _guard) = self.begin_operation("artwork", "get_asset_bytes")?;
        self.get_artwork_asset_bytes_with_context(asset_id, &context)
    }

    /// Reads one artwork asset under an admitted query context.
    pub fn get_artwork_asset_bytes_with_context(
        &self,
        asset_id: argus_domain::ArtworkAssetId,
        context: &OperationContext,
    ) -> Result<crate::ArtworkAssetBytes, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.get_artwork_asset_bytes_with_context(asset_id, context)
        })
    }

    /// Executes the authoritative root-detail query through the admitted
    /// ready generation.
    pub fn get_library_root(
        &self,
        root_id: LibraryRootId,
    ) -> Result<LibraryRootProjection, ApplicationError> {
        let (context, _guard) = self.begin_operation("sources", "get_library_root")?;
        self.get_library_root_with_context(root_id, &context)
    }

    /// Executes the root-detail query under an existing top-level context.
    pub fn get_library_root_with_context(
        &self,
        root_id: LibraryRootId,
        context: &OperationContext,
    ) -> Result<LibraryRootProjection, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.get_library_root_with_context(root_id, context)
        })
    }

    /// Synchronizes current native LocalFilesystem mounts and reconciles root
    /// availability through the ready generation.
    pub fn sync_local_filesystem_mounted_volumes(
        &self,
        command: SyncLocalFilesystemMountedVolumesCommand,
    ) -> Result<(), ApplicationError> {
        let (context, _guard) =
            self.begin_operation("sources", "sync_local_filesystem_mounted_volumes")?;
        self.sync_local_filesystem_mounted_volumes_with_context(&context, command)
    }

    /// Synchronizes mounts under an existing top-level operation context.
    pub fn sync_local_filesystem_mounted_volumes_with_context(
        &self,
        context: &OperationContext,
        command: SyncLocalFilesystemMountedVolumesCommand,
    ) -> Result<(), ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.sync_local_filesystem_mounted_volumes_with_context(command, context)
        })
    }

    /// Lists currently mounted safe browse roots.
    pub fn list_local_filesystem_browse_roots(
        &self,
    ) -> Result<Vec<LocalFilesystemBrowseRoot>, ApplicationError> {
        let (context, _guard) =
            self.begin_operation("sources", "list_local_filesystem_browse_roots")?;
        self.list_local_filesystem_browse_roots_with_context(&context)
    }

    /// Lists mounted browse roots under an existing top-level context.
    pub fn list_local_filesystem_browse_roots_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<Vec<LocalFilesystemBrowseRoot>, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.list_local_filesystem_browse_roots_with_context(context)
        })
    }

    /// Lists one bounded mounted browse directory page.
    pub fn list_local_filesystem_browse_directories(
        &self,
        location: LocalFilesystemBrowseLocation,
        cursor: Option<LocalFilesystemBrowseCursor>,
        page_size: u32,
    ) -> Result<LocalFilesystemBrowsePage, ApplicationError> {
        let (context, _guard) =
            self.begin_operation("sources", "list_local_filesystem_browse_directories")?;
        self.list_local_filesystem_browse_directories_with_context(
            &context,
            &location,
            cursor.as_ref(),
            page_size,
        )
    }

    /// Lists one browse page under an existing top-level context.
    pub fn list_local_filesystem_browse_directories_with_context(
        &self,
        context: &OperationContext,
        location: &LocalFilesystemBrowseLocation,
        cursor: Option<&LocalFilesystemBrowseCursor>,
        page_size: u32,
    ) -> Result<LocalFilesystemBrowsePage, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.list_local_filesystem_browse_directories_with_context(
                location, cursor, page_size, context,
            )
        })
    }

    /// Executes the bounded authoritative direct-child page through the
    /// admitted ready generation.
    pub fn list_source_entry_children(
        &self,
        query: ListSourceEntryChildrenQuery,
    ) -> Result<SourceEntryChildrenPage, ApplicationError> {
        let (context, _guard) = self.begin_operation("sources", "list_source_entry_children")?;
        self.list_source_entry_children_with_context(&query, &context)
    }

    /// Executes the direct-child page under an existing top-level context.
    pub fn list_source_entry_children_with_context(
        &self,
        query: &ListSourceEntryChildrenQuery,
        context: &OperationContext,
    ) -> Result<SourceEntryChildrenPage, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.list_source_entry_children_with_context(query, context)
        })
    }

    /// Executes the authoritative source-entry detail through the admitted
    /// ready generation.
    pub fn get_source_entry(
        &self,
        source_entry_id: SourceEntryId,
    ) -> Result<SourceEntryDetailProjection, ApplicationError> {
        let (context, _guard) = self.begin_operation("sources", "get_source_entry")?;
        self.get_source_entry_with_context(source_entry_id, &context)
    }

    /// Executes the source-entry detail under an existing top-level context.
    pub fn get_source_entry_with_context(
        &self,
        source_entry_id: SourceEntryId,
        context: &OperationContext,
    ) -> Result<SourceEntryDetailProjection, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, |kernel| {
            kernel.get_source_entry_with_context(source_entry_id, context)
        })
    }

    /// Configures one root-only local library folder through the admitted
    /// ready generation.
    pub fn add_local_library_root(
        &self,
        selection: LocalFilesystemRootSelection,
    ) -> Result<AddLocalLibraryRootResult, ApplicationError> {
        let (context, _guard) = self.begin_operation("sources", "add_local_library_root")?;
        self.add_local_library_root_with_context(&context, selection)
    }

    /// Executes the root-only add under an existing top-level context.
    pub fn add_local_library_root_with_context(
        &self,
        context: &OperationContext,
        selection: LocalFilesystemRootSelection,
    ) -> Result<AddLocalLibraryRootResult, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let token = guard.token().clone();
        let pre_dispatch_token = token;
        self.with_ready_kernel(context, move |kernel| {
            kernel.add_local_library_root_with_context(
                context,
                selection,
                Arc::new(move || pre_dispatch_token.is_cancelled()),
            )
        })
    }

    /// Removes one configured root through the admitted ready generation.
    pub fn remove_library_root(
        &self,
        root_id: LibraryRootId,
    ) -> Result<RemoveLibraryRootResult, ApplicationError> {
        let (context, _guard) = self.begin_operation("sources", "remove_library_root")?;
        self.remove_library_root_with_context(&context, root_id)
    }

    /// Executes the root removal under an existing top-level context.
    pub fn remove_library_root_with_context(
        &self,
        context: &OperationContext,
        root_id: LibraryRootId,
    ) -> Result<RemoveLibraryRootResult, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let token = guard.token().clone();
        let pre_dispatch_token = token;
        self.with_ready_kernel(context, move |kernel| {
            kernel.remove_library_root_with_context(
                context,
                root_id,
                Arc::new(move || pre_dispatch_token.is_cancelled()),
            )
        })
    }

    /// Admits one durable single-root library scan through the ready
    /// generation and hands the run to the background manager.
    pub fn start_library_scan(
        &self,
        root_id: LibraryRootId,
    ) -> Result<StartLibraryScanResult, ApplicationError> {
        let (context, _guard) = self.begin_operation("sources", "start_library_scan")?;
        self.start_library_scan_with_context(root_id, &context)
    }

    /// Admits one normal user-requested Library refresh.
    pub fn refresh_library(&self) -> Result<OperationHandle, ApplicationError> {
        let (context, _guard) = self.begin_operation("library", "refresh_library")?;
        self.refresh_library_with_context(&context)
    }

    /// Admits one durable multi-root Scan All and registers one job-level
    /// background operation for every admitted child plan.
    pub fn start_library_scan_all(
        &self,
        request_identity: LibraryScanAllRequestIdentity,
    ) -> Result<StartLibraryScanAllResult, ApplicationError> {
        let (context, _guard) = self.begin_operation("sources", "start_library_scan_all")?;
        self.start_library_scan_all_with_context(request_identity, &context)
    }

    /// Executes the Add & Scan composite workflow through the ready kernel.
    pub fn add_local_library_root_and_scan(
        &self,
        selection: LocalFilesystemRootSelection,
    ) -> Result<AddLocalLibraryRootAndScanResult, ApplicationError> {
        let (context, _guard) =
            self.begin_operation("sources", "add_local_library_root_and_scan")?;
        self.add_local_library_root_and_scan_with_context(&context, selection)
    }

    /// Retries one eligible historical LibraryScan into a new durable run.
    pub fn retry_job(
        &self,
        job_run_id: JobRunId,
    ) -> Result<RetryJobAdmissionResult, ApplicationError> {
        let (context, _guard) = self.begin_operation("jobs", "retry_job")?;
        self.retry_job_with_context(job_run_id, &context)
    }

    /// Reads the newest scan-run admission (active or terminal) for one root.
    pub fn get_root_scan_admission(
        &self,
        library_root_id: LibraryRootId,
    ) -> Result<Option<ScanAdmissionReference>, ApplicationError> {
        let (context, _guard) = self.begin_operation("jobs", "get_root_scan_admission")?;
        self.get_root_scan_admission_with_context(library_root_id, &context)
    }

    /// Admits one library scan under an existing top-level context.
    pub fn start_library_scan_with_context(
        &self,
        root_id: LibraryRootId,
        context: &OperationContext,
    ) -> Result<StartLibraryScanResult, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::BackgroundOperation)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let admission = {
            let generation = self.lock_generation_with_context(context)?;
            let manager = generation.background.clone().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let handle = generation.kernel_handle().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let kernel_guard = handle.lock().map_err(|_| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let kernel = kernel_guard.as_ref().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let admission = kernel.start_library_scan_with_context(
                context,
                root_id,
                Arc::new(move || guard.token().is_cancelled()),
            )?;
            if let Some(admitted) = admission.admitted_scan() {
                register_library_scan(&manager, kernel, context, admitted)?;
            }
            admission
        };
        Ok(admission.outcome().clone())
    }

    /// Admits one normal Library refresh under an existing top-level context.
    pub fn refresh_library_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<OperationHandle, ApplicationError> {
        self.refresh_library_with_trigger_with_context(context, LibraryRefreshTrigger::Manual)
    }

    /// Admits a composed Library refresh with its product-owned trigger.
    ///
    /// The root-plan admission and operation registration remain delegated to
    /// the focused scan capabilities. This method only owns the top-level
    /// operation boundary and maps the canonical admission to its handle.
    pub fn refresh_library_with_trigger_with_context(
        &self,
        context: &OperationContext,
        trigger: LibraryRefreshTrigger,
    ) -> Result<OperationHandle, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::BackgroundOperation)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        {
            let generation = self.lock_generation_with_context(context)?;
            let manager = generation.background.clone().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let handle = generation.kernel_handle().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let kernel_guard = handle.lock().map_err(|_| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let kernel = kernel_guard.as_ref().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let execution = kernel.library_execution_context();
            let admission = kernel.start_library_refresh_with_context(
                context,
                Arc::new(move || guard.token().is_cancelled()),
                trigger,
            )?;
            if let Some(admitted) = admission.admitted_job() {
                register_library_refresh(
                    &manager,
                    execution,
                    kernel,
                    context,
                    admitted,
                    admission.admitted_job_exclusion_count(),
                )?;
            }
            match admission.outcome() {
                LibraryRefreshAdmissionOutcome::Admitted(handle) => Ok(handle.clone()),
                LibraryRefreshAdmissionOutcome::NothingEligible { .. } => {
                    Err(runtime_error_with_trace(
                        ErrorCode::OperationCapacityUnavailable,
                        context.trace_id(),
                    ))
                }
            }
        }
    }

    /// Admits one multi-root Scan All under an existing top-level context and
    /// registers one job-level background operation for its admitted payload.
    pub fn start_library_scan_all_with_context(
        &self,
        request_identity: LibraryScanAllRequestIdentity,
        context: &OperationContext,
    ) -> Result<StartLibraryScanAllResult, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::BackgroundOperation)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let admission = {
            let generation = self.lock_generation_with_context(context)?;
            let manager = generation.background.clone().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let handle = generation.kernel_handle().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let kernel_guard = handle.lock().map_err(|_| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let kernel = kernel_guard.as_ref().ok_or_else(|| {
                runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
            })?;
            let admission = kernel.start_library_scan_all_with_context(
                context,
                request_identity,
                Arc::new(move || guard.token().is_cancelled()),
            )?;
            if let Some(admitted) = admission.admitted_job() {
                register_library_scan_all(
                    &manager,
                    kernel,
                    context,
                    admitted,
                    admission.outcome().exclusions().len(),
                )?;
            }
            admission
        };
        Ok(admission.outcome().clone())
    }

    /// Admits one bounded Game refresh and registers its focused handler.
    pub fn start_game_refresh_with_context(
        &self,
        game_ids: Vec<GameId>,
        mode: RefreshMode,
        context: &OperationContext,
    ) -> Result<OperationHandle, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::BackgroundOperation)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let generation = self.lock_generation_with_context(context)?;
        let manager = generation.background.clone().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel_handle = generation.kernel_handle().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel_guard = kernel_handle.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel = kernel_guard.as_ref().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let execution = kernel.library_execution_context();
        let operation_handle =
            kernel.admit_game_refresh_with_context(context, game_ids.clone(), mode)?;
        register_library_focused_refresh(
            &manager,
            execution,
            kernel,
            context,
            operation_handle.clone(),
            LibraryFocusedRefreshKind::Game { game_ids },
        )?;
        Ok(operation_handle)
    }

    /// Admits one local-only metadata-resolution refresh.
    pub fn start_library_resolution_refresh_with_context(
        &self,
        settings_revision: u64,
        context: &OperationContext,
    ) -> Result<OperationHandle, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::BackgroundOperation)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let generation = self.lock_generation_with_context(context)?;
        let manager = generation.background.clone().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel_handle = generation.kernel_handle().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel_guard = kernel_handle.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel = kernel_guard.as_ref().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let execution = kernel.library_execution_context();
        let operation_handle =
            kernel.admit_library_resolution_refresh_with_context(context, settings_revision)?;
        register_library_focused_refresh(
            &manager,
            execution,
            kernel,
            context,
            operation_handle.clone(),
            LibraryFocusedRefreshKind::LibraryResolution { settings_revision },
        )?;
        Ok(operation_handle)
    }

    /// Executes the Add & Scan composite workflow through the ready kernel.
    ///
    /// The application `LibraryService` workflow owns the committed-root then
    /// child-admission sequencing; this method only supplies the narrow
    /// runtime child-admission capability (durable admission plus background
    /// registration) and publishes collected events.
    pub fn add_local_library_root_and_scan_with_context(
        &self,
        context: &OperationContext,
        selection: LocalFilesystemRootSelection,
    ) -> Result<AddLocalLibraryRootAndScanResult, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let collector = PendingEventCollector::new();
        let recorder = collector.recorder();
        let generation = self.lock_generation_with_context(context)?;
        let manager = generation.background.clone().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let handle = generation.kernel_handle().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel_guard = handle.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel = kernel_guard.as_ref().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let capability = HostLibraryScanChildAdmission {
            kernel,
            manager: manager.clone(),
        };
        let result = kernel.library_service.add_local_library_root_and_scan(
            AddLocalLibraryRootAndScanCommand::new(selection),
            context.clone(),
            &capability,
            recorder,
        );
        finalize_library_roots_update(
            result,
            context,
            collector,
            &kernel.event_bus,
            &kernel.publication_diagnostics,
        )
    }

    /// Adds the first onboarding root, then independently admits its composed
    /// Adds one configured root through the existing Sources authority and
    /// admits its composed Library refresh independently. Product onboarding
    /// uses root-only admission followed by its own completion command.
    pub fn add_library_root_and_refresh_with_context(
        &self,
        context: &OperationContext,
        selection: LocalFilesystemRootSelection,
    ) -> Result<AddLibraryRootAndRefreshResult, ApplicationError> {
        let added = self.add_local_library_root_with_context(context, selection)?;
        match added {
            AddLocalLibraryRootResult::Added(root) => {
                let refresh = self.refresh_library_with_trigger_with_context(
                    context,
                    LibraryRefreshTrigger::AddedRoot(root.root_id()),
                );
                match refresh {
                    Ok(handle) => Ok(AddLibraryRootAndRefreshResult::AddedAndRefreshAdmitted(
                        root, handle,
                    )),
                    Err(error) => Ok(AddLibraryRootAndRefreshResult::AddedButRefreshNotAdmitted(
                        root, error,
                    )),
                }
            }
            AddLocalLibraryRootResult::AlreadyConfigured(root_id) => {
                Ok(AddLibraryRootAndRefreshResult::AlreadyConfigured(root_id))
            }
            AddLocalLibraryRootResult::OverlapsExisting(root_id, relationship) => Ok(
                AddLibraryRootAndRefreshResult::OverlapsExisting(root_id, relationship),
            ),
        }
    }

    /// Retries one eligible historical LibraryScan into a new durable run.
    ///
    /// A registration failure after durable application admission preserves
    /// the new execution identity, terminalizes it coherently through the
    /// existing `fail_unregistered_scan` contract, and returns a definite
    /// application error — never `NotAdmitted`, which would falsely imply no
    /// new execution was created.
    pub fn retry_job_with_context(
        &self,
        job_run_id: JobRunId,
        context: &OperationContext,
    ) -> Result<RetryJobAdmissionResult, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let collector = PendingEventCollector::new();
        let recorder = collector.recorder();
        let generation = self.lock_generation_with_context(context)?;
        let manager = generation.background.clone().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let handle = generation.kernel_handle().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel_guard = handle.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let kernel = kernel_guard.as_ref().ok_or_else(|| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })?;
        let execution = kernel.library_execution_context();
        let result = (|| {
            let admission = kernel.jobs_service.retry_job(
                RetryJobCommand::new(job_run_id),
                context.clone(),
                recorder.clone(),
            )?;
            let retry_operation_type = match admission.outcome() {
                argus_application::RetryJobResult::Admitted(handle)
                    if handle.operation_type()
                        == argus_application::OPERATION_TYPE_LIBRARY_REFRESH =>
                {
                    argus_application::OPERATION_TYPE_LIBRARY_REFRESH
                }
                _ => argus_application::OPERATION_TYPE_LIBRARY_SCAN,
            };
            if let Some(admitted) = admission.admitted_scan() {
                register_library_scan_with_operation_type(
                    &manager,
                    kernel,
                    context,
                    admitted,
                    retry_operation_type,
                )?;
            } else if let Some(admitted_job) = admission.admitted_job() {
                if retry_operation_type == argus_application::OPERATION_TYPE_LIBRARY_REFRESH {
                    register_library_refresh(
                        &manager,
                        execution,
                        kernel,
                        context,
                        admitted_job,
                        admission.admitted_job_exclusion_count(),
                    )?;
                } else {
                    register_library_scan_all_with_operation_type(
                        &manager,
                        kernel,
                        context,
                        admitted_job,
                        admission.admitted_job_exclusion_count(),
                        retry_operation_type,
                    )?;
                }
            }
            Ok::<_, ApplicationError>(admission)
        })();
        finalize_library_roots_update(
            result,
            context,
            collector,
            &kernel.event_bus,
            &kernel.publication_diagnostics,
        )
    }

    /// Reads the newest scan-run admission (active or terminal) for one root.
    pub fn get_root_scan_admission_with_context(
        &self,
        library_root_id: LibraryRootId,
        context: &OperationContext,
    ) -> Result<Option<ScanAdmissionReference>, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, move |kernel| {
            kernel
                .jobs_service
                .get_root_scan_admission(library_root_id, context.clone())
        })
    }

    /// Resolves one durable Scan All request identity after transport
    /// ambiguity.
    pub fn resolve_scan_all_request(
        &self,
        request_identity: LibraryScanAllRequestIdentity,
    ) -> Result<Option<StartLibraryScanAllResult>, ApplicationError> {
        let (context, _guard) = self.begin_operation("jobs", "resolve_scan_all_request")?;
        self.resolve_scan_all_request_with_context(request_identity, &context)
    }

    /// Resolves one durable Scan All request identity under an existing
    /// context.
    pub fn resolve_scan_all_request_with_context(
        &self,
        request_identity: LibraryScanAllRequestIdentity,
        context: &OperationContext,
    ) -> Result<Option<StartLibraryScanAllResult>, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, move |kernel| {
            kernel.resolve_scan_all_request_with_context(context, request_identity)
        })
    }

    /// Reads one authoritative job detail through the ready generation.
    pub fn get_job(&self, job_run_id: JobRunId) -> Result<JobDetail, ApplicationError> {
        let (context, _guard) = self.begin_operation("jobs", "get_job")?;
        self.get_job_with_context(job_run_id, &context)
    }

    /// Reads one authoritative job detail under an existing context.
    pub fn get_job_with_context(
        &self,
        job_run_id: JobRunId,
        context: &OperationContext,
    ) -> Result<JobDetail, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, move |kernel| {
            kernel.get_job_with_context(context, job_run_id)
        })
    }

    /// Lists one closed Jobs scope through the ready generation.
    pub fn list_jobs(&self, query: ListJobsQuery) -> Result<JobSummaryPage, ApplicationError> {
        let (context, _guard) = self.begin_operation("jobs", "list_jobs")?;
        self.list_jobs_with_context(query, &context)
    }

    /// Lists one closed Jobs scope under an existing context.
    pub fn list_jobs_with_context(
        &self,
        query: ListJobsQuery,
        context: &OperationContext,
    ) -> Result<JobSummaryPage, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::Query)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        self.with_ready_kernel(context, move |kernel| {
            kernel.list_jobs_with_context(context, query)
        })
    }

    /// Requests durable cancellation through the ready generation.
    pub fn cancel_job(&self, job_run_id: JobRunId) -> Result<CancelJobResult, ApplicationError> {
        let (context, _guard) = self.begin_operation("jobs", "cancel_job")?;
        self.cancel_job_with_context(job_run_id, &context)
    }

    /// Requests durable cancellation under an existing top-level context.
    pub fn cancel_job_with_context(
        &self,
        job_run_id: JobRunId,
        context: &OperationContext,
    ) -> Result<CancelJobResult, ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let result = self.with_ready_kernel(context, move |kernel| {
            kernel.cancel_job_with_context(context, job_run_id)
        })?;
        if result == CancelJobResult::CancellationRequested {
            let generation = self.lock_generation_with_context(context)?;
            if let Some(manager) = &generation.background {
                manager.notify_cancellation(job_run_id);
            }
        }
        Ok(result)
    }

    /// Reports a live execution-host stop for already-admitted background runs.
    ///
    /// This control path deliberately does not inspect or mutate durable Jobs
    /// state. The foreground host only reports that execution stopped; the
    /// operation handler owns the durable Partial/Failed completion policy.
    pub fn report_execution_host_stop_with_context(
        &self,
        job_run_ids: &[JobRunId],
        reason: BackgroundOperationStopReason,
        context: &OperationContext,
    ) -> Result<(), ApplicationError> {
        let guard = {
            let generation = self.lock_generation_with_context(context)?;
            generation.admit_operation_with_context(context, OperationClass::ImmediateCommand)?
        };
        if guard.token().is_cancelled() {
            return Err(crate::operations::cancelled_error_with_trace(
                context.trace_id(),
            ));
        }
        let generation = self.lock_generation_with_context(context)?;
        if let Some(manager) = &generation.background {
            for job_run_id in job_run_ids {
                manager.notify_execution_host_stop(*job_run_id, reason);
            }
        }
        Ok(())
    }

    /// Opens the one active logical event connection for the current generation.
    pub fn subscribe_events(&self) -> Result<RuntimeEventSubscription, ApplicationError> {
        let id = self.current_state().runtime_instance_id();
        self.subscribe_events_for_generation(id)
    }

    /// Opens the event connection for the current generation with an explicit
    /// admission epoch supplied by the embedding client.
    pub fn subscribe_events_with_epoch(
        &self,
        expected_attach_epoch: u64,
    ) -> Result<RuntimeEventSubscription, ApplicationError> {
        let id = self.current_state().runtime_instance_id();
        self.subscribe_events_for_generation_with_epoch(id, expected_attach_epoch)
    }

    /// Returns the current event-connection admission epoch for the active
    /// generation. Fresh clients must re-read this after any teardown.
    pub fn event_attach_epoch(&self) -> Result<u64, ApplicationError> {
        let generation = self.lock_generation()?;
        Ok(generation.events.attach_epoch())
    }

    /// Reconnects the active event connection for the expected generation.
    pub fn subscribe_events_for_generation(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
    ) -> Result<RuntimeEventSubscription, ApplicationError> {
        let epoch = {
            let generation = self.lock_generation()?;
            generation.events.attach_epoch()
        };
        self.subscribe_events_for_generation_with_epoch(expected_runtime_instance_id, epoch)
    }

    /// Reconnects the active event connection for the expected generation and
    /// admission epoch.
    pub fn subscribe_events_for_generation_with_epoch(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        expected_attach_epoch: u64,
    ) -> Result<RuntimeEventSubscription, ApplicationError> {
        let boundary = {
            let generation = self.lock_generation()?;
            if generation.id != expected_runtime_instance_id {
                return Err(runtime_error(ErrorCode::RuntimeStaleInstance));
            }
            Arc::clone(&generation.events)
        };
        let state = match boundary.attach(expected_attach_epoch) {
            Ok(state) => state,
            Err(RuntimeEventStreamError::Closed) => {
                return Err(runtime_error(ErrorCode::RuntimeStaleInstance));
            }
            Err(RuntimeEventStreamError::Internal) => {
                return Err(runtime_error(ErrorCode::InternalUnexpected));
            }
        };
        let connection_id = self
            .inner
            .next_connection_id
            .fetch_add(1, Ordering::Relaxed);
        let mut active = self
            .inner
            .active_event
            .lock()
            .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
        if let Some(previous) = active.replace(ActiveEventConnection {
            connection_id,
            state: Arc::clone(&state),
        }) {
            previous.state.close();
        }
        Ok(RuntimeEventSubscription {
            state,
            host: Arc::downgrade(&self.inner),
            connection_id,
        })
    }

    /// Returns the number of active logical native connections.
    pub fn active_event_subscription_count(&self) -> usize {
        usize::from(
            self.inner
                .active_event
                .lock()
                .expect("active event lock")
                .is_some(),
        )
    }

    fn apply_startup_result(
        &self,
        result: StartupResult,
    ) -> Result<RuntimeState, ApplicationError> {
        let mut generation = self.lock_generation()?;
        if generation.state.lifecycle() != RuntimeLifecycle::Starting
            || generation.id != result.state.runtime_instance_id()
        {
            return Ok(generation.state.clone());
        }
        generation.state = result.state.clone();
        if let Some(kernel) = result.kernel {
            generation.kernel = Some(Arc::new(Mutex::new(Some(kernel))));
        }
        generation.background = result.background;
        generation.recovery_context = result.recovery_context.map(Arc::new);
        self.record_history(result.history);
        match &generation.state {
            RuntimeState::Ready {
                runtime_instance_id,
            } => {
                let _ = runtime_instance_id;
                self.publish_outward(RuntimeEventPayload::RuntimeStateChanged {
                    lifecycle: RuntimeLifecycle::Ready,
                });
            }
            RuntimeState::StartupFailed {
                runtime_instance_id,
                failure,
            } => {
                let _ = runtime_instance_id;
                self.publish_outward(RuntimeEventPayload::StartupFailed {
                    phase: failure.phase,
                });
            }
            _ => {}
        }
        Ok(generation.state.clone())
    }

    fn record_history(&self, records: impl IntoIterator<Item = StartupPhaseRecord>) {
        if let Ok(mut history) = self.inner.startup_history.lock() {
            history.clear();
            history.extend(records);
        }
    }

    fn replace_with_new_generation_with_context(
        &self,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<(), ApplicationError> {
        let mut generation = self.lock_generation_with_context(context)?;
        if generation.id != expected_runtime_instance_id {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStaleInstance,
                context.trace_id(),
            ));
        }
        if !matches!(
            generation.state.lifecycle(),
            RuntimeLifecycle::StartupFailed | RuntimeLifecycle::Stopped
        ) {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        }
        generation.events.close();
        self.clear_active_event();
        *generation = ApplicationRuntime::new();
        Ok(())
    }

    pub(crate) fn clear_active_event(&self) {
        if let Ok(mut active) = self.inner.active_event.lock()
            && let Some(connection) = active.take()
        {
            connection.state.close();
        }
    }

    /// Invalidates the current generation's event-connection admission and
    /// releases its active connection without changing lifecycle state.
    /// Embedding teardown uses this so a parked or late-attaching FRB
    /// subscription carrying the old admission epoch is rejected, while a
    /// fresh client that re-reads the current epoch can still subscribe to the
    /// same authoritative generation. Poisoned internal locks are recovered so
    /// the physical connection is still released, but the teardown failure is
    /// reported as a typed error.
    pub fn close_active_event_connection(&self) -> Result<(), ApplicationError> {
        let generation_guard = self.inner.current.lock();
        let (generation, generation_poisoned) = match generation_guard {
            Ok(guard) => (guard, false),
            Err(poison) => {
                let guard = poison.into_inner();
                self.inner.current.clear_poison();
                (guard, true)
            }
        };
        let boundary_result = generation.events.invalidate();
        let host_poisoned = match self.inner.active_event.lock() {
            Ok(mut active) => {
                if let Some(connection) = active.take() {
                    connection.state.close();
                }
                false
            }
            Err(poison) => {
                let mut active = poison.into_inner();
                if let Some(connection) = active.take() {
                    connection.state.close();
                }
                self.inner.active_event.clear_poison();
                true
            }
        };
        if generation_poisoned || boundary_result.is_err() || host_poisoned {
            Err(runtime_error(ErrorCode::InternalUnexpected))
        } else {
            Ok(())
        }
    }

    pub(crate) fn lock_generation(
        &self,
    ) -> Result<std::sync::MutexGuard<'_, ApplicationRuntime>, ApplicationError> {
        self.inner
            .current
            .lock()
            .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))
    }

    /// Locks the generation and maps poison to the request trace.
    pub(crate) fn lock_generation_with_context(
        &self,
        context: &OperationContext,
    ) -> Result<std::sync::MutexGuard<'_, ApplicationRuntime>, ApplicationError> {
        self.inner.current.lock().map_err(|_| {
            runtime_error_with_trace(ErrorCode::InternalUnexpected, context.trace_id())
        })
    }

    /// Validates a failed generation and maps errors to the request trace.
    pub(crate) fn validate_failed_generation_with_context(
        &self,
        generation: &ApplicationRuntime,
        expected_runtime_instance_id: RuntimeInstanceId,
        context: &OperationContext,
    ) -> Result<(), ApplicationError> {
        if generation.id != expected_runtime_instance_id {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStaleInstance,
                context.trace_id(),
            ));
        }
        if generation.state.lifecycle() != RuntimeLifecycle::StartupFailed {
            return Err(runtime_error_with_trace(
                ErrorCode::RuntimeStartupFailed,
                context.trace_id(),
            ));
        }
        Ok(())
    }
}

fn runtime_error(code: ErrorCode) -> ApplicationError {
    let trace = new_trace_id();
    runtime_error_with_trace(code, trace)
}

/// Records one refresh issue owned by the composed operation rather than by
/// local content processing.
///
/// The bounded issue projection only rejects an occurrence its durable
/// representation cannot hold, so a rejection fails the run instead of
/// silently dropping scope the lifecycle already reports as unsatisfied.
fn record_scope_issue(
    issues: &mut RefreshIssueAccumulator,
    reason: RefreshIssueReason,
    trace_id: TraceId,
) -> Result<(), ApplicationError> {
    issues
        .record(RefreshIssueKind::Scope, reason, None)
        .map_err(|_| runtime_error_with_trace(ErrorCode::InternalUnexpected, trace_id))
}

/// Records the refresh-level scope issue owned by one terminal child scan.
///
/// A child that reached a safe terminal boundary with unsatisfied scope is
/// part of this operation's issue projection, so the parent has to identify it
/// instead of leaving the `CompletedWithIssues` lifecycle unexplained. A child
/// that completed, was cancelled, or was abandoned owns no refresh-level scope
/// issue here: its outcome is already carried by the aggregated lifecycle and
/// by the child's own durable detail.
fn record_refresh_child_scope_issue(
    issues: &mut RefreshIssueAccumulator,
    child_state: LibraryScanChildCompletion,
    trace_id: TraceId,
) -> Result<(), ApplicationError> {
    match child_state {
        LibraryScanChildCompletion::Partial => record_scope_issue(
            issues,
            RefreshIssueReason::ScopeRootScanIncomplete,
            trace_id,
        ),
        LibraryScanChildCompletion::Failed => {
            record_scope_issue(issues, RefreshIssueReason::ScopeRootScanFailed, trace_id)
        }
        LibraryScanChildCompletion::Complete
        | LibraryScanChildCompletion::Cancelled
        | LibraryScanChildCompletion::Abandoned => Ok(()),
    }
}

/// Returns the transient hydrating status key for one refresh accumulator.
///
/// The key is derived from the same bounded projection that decides the
/// terminal lifecycle, so a refresh can never report clean progress for scope
/// it has already recorded as unsatisfied and then terminate with issues.
fn refresh_hydrating_status_key(
    issues: &RefreshIssueAccumulator,
) -> Result<&'static str, ApplicationError> {
    if issues
        .issue_count()
        .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?
        == 0
    {
        Ok("refreshing_committed_content")
    } else {
        Ok("refreshing_with_issues")
    }
}

fn runtime_error_with_trace(code: ErrorCode, trace: TraceId) -> ApplicationError {
    ApplicationError::from_code(code, trace, argus_application::SafeContext::new())
        .expect("runtime lifecycle error uses an allowlisted empty context")
}

/// Registers one durably admitted LibraryScan with the background manager.
///
/// On registration failure the admitted execution identity is preserved and
/// terminalized coherently through the existing `fail_unregistered_scan`
/// contract; the caller receives a definite application error rather than a
/// non-admission outcome.
fn register_library_scan(
    manager: &BackgroundOperationManager<KernelUnitOfWorkFactory>,
    kernel: &KernelBootstrap,
    context: &OperationContext,
    admitted: &AdmittedScan,
) -> Result<(), ApplicationError> {
    register_library_scan_with_operation_type(
        manager,
        kernel,
        context,
        admitted,
        argus_application::OPERATION_TYPE_LIBRARY_SCAN,
    )
}

fn register_library_scan_with_operation_type(
    manager: &BackgroundOperationManager<KernelUnitOfWorkFactory>,
    kernel: &KernelBootstrap,
    context: &OperationContext,
    admitted: &AdmittedScan,
    operation_type: &'static str,
) -> Result<(), ApplicationError> {
    let provider = kernel.local_filesystem_provider();
    let access = provider.open_access(admitted.plan().root_locator());
    let handler = LibraryScanOperationHandler::new_with_access_result(
        admitted.plan().clone(),
        access,
        kernel.unit_of_work_factory().clone(),
        crate::events::EventBusSink::new(kernel.event_bus().clone()),
        100,
    );
    let handle = OperationHandle::new(admitted.job_run_id(), operation_type);
    match manager.register(
        &handle,
        Arc::new(handler),
        &[
            ResourceClass::FilesystemRead,
            ResourceClass::PersistenceWrite,
        ],
    ) {
        Ok(()) => Ok(()),
        Err(registration_error) => {
            let _ = kernel.fail_unregistered_scan_with_context(
                context,
                admitted.plan().library_root_id(),
                admitted.job_run_id(),
            );
            let code = match registration_error {
                crate::background::ManagerAdmissionError::Internal
                | crate::background::ManagerAdmissionError::InvalidOperationType => {
                    ErrorCode::InternalUnexpected
                }
                crate::background::ManagerAdmissionError::ShuttingDown
                | crate::background::ManagerAdmissionError::CapacityExceeded => {
                    ErrorCode::OperationCapacityUnavailable
                }
            };
            Err(ApplicationError::from_code(
                code,
                context.trace_id(),
                argus_application::SafeContext::new(),
            )
            .expect("background admission error follows the published catalog"))
        }
    }
}

/// Registers one durably admitted multi-root Scan All job with one handler.
///
/// A registration failure terminalizes every admitted child plus the parent
/// coherently and returns a definite application error.
fn register_library_refresh(
    manager: &BackgroundOperationManager<KernelUnitOfWorkFactory>,
    execution: LibraryExecutionContext,
    kernel: &KernelBootstrap,
    context: &OperationContext,
    admitted: &AdmittedLibraryScanJob,
    exclusion_count: usize,
) -> Result<(), ApplicationError> {
    let handler = LibraryRefreshOperationHandler::new(
        admitted.plans().to_vec(),
        kernel.unit_of_work_factory().clone(),
        crate::events::EventBusSink::new(kernel.event_bus().clone()),
        execution,
        admitted.job_run_id(),
        100,
        exclusion_count,
    );
    let handle = OperationHandle::new(
        admitted.job_run_id(),
        argus_application::OPERATION_TYPE_LIBRARY_REFRESH,
    );
    match manager.register(
        &handle,
        Arc::new(handler),
        &[
            ResourceClass::FilesystemRead,
            ResourceClass::MetadataProviderNetwork,
            ResourceClass::PersistenceWrite,
        ],
    ) {
        Ok(()) => Ok(()),
        Err(registration_error) => {
            terminalize_unregistered_scan_all(kernel, context, admitted);
            let code = match registration_error {
                crate::background::ManagerAdmissionError::Internal
                | crate::background::ManagerAdmissionError::InvalidOperationType => {
                    ErrorCode::InternalUnexpected
                }
                crate::background::ManagerAdmissionError::ShuttingDown
                | crate::background::ManagerAdmissionError::CapacityExceeded => {
                    ErrorCode::OperationCapacityUnavailable
                }
            };
            Err(ApplicationError::from_code(
                code,
                context.trace_id(),
                argus_application::SafeContext::new(),
            )
            .expect("background admission error follows the published catalog"))
        }
    }
}

fn register_library_scan_all(
    manager: &BackgroundOperationManager<KernelUnitOfWorkFactory>,
    kernel: &KernelBootstrap,
    context: &OperationContext,
    admitted: &AdmittedLibraryScanJob,
    exclusion_count: usize,
) -> Result<(), ApplicationError> {
    register_library_scan_all_with_operation_type(
        manager,
        kernel,
        context,
        admitted,
        exclusion_count,
        argus_application::OPERATION_TYPE_LIBRARY_SCAN,
    )
}

fn register_library_scan_all_with_operation_type(
    manager: &BackgroundOperationManager<KernelUnitOfWorkFactory>,
    kernel: &KernelBootstrap,
    context: &OperationContext,
    admitted: &AdmittedLibraryScanJob,
    exclusion_count: usize,
    operation_type: &'static str,
) -> Result<(), ApplicationError> {
    let handler = LibraryScanAllOperationHandler::new(
        admitted.plans().to_vec(),
        kernel.unit_of_work_factory().clone(),
        crate::events::EventBusSink::new(kernel.event_bus().clone()),
        kernel.local_filesystem_provider().clone(),
        100,
        exclusion_count,
        Arc::clone(&kernel.publication_diagnostics),
    );
    let handle = OperationHandle::new(admitted.job_run_id(), operation_type);
    match manager.register(
        &handle,
        Arc::new(handler),
        &[
            ResourceClass::FilesystemRead,
            ResourceClass::PersistenceWrite,
        ],
    ) {
        Ok(()) => Ok(()),
        Err(registration_error) => {
            terminalize_unregistered_scan_all(kernel, context, admitted);
            let code = match registration_error {
                crate::background::ManagerAdmissionError::Internal
                | crate::background::ManagerAdmissionError::InvalidOperationType => {
                    ErrorCode::InternalUnexpected
                }
                crate::background::ManagerAdmissionError::ShuttingDown
                | crate::background::ManagerAdmissionError::CapacityExceeded => {
                    ErrorCode::OperationCapacityUnavailable
                }
            };
            Err(ApplicationError::from_code(
                code,
                context.trace_id(),
                argus_application::SafeContext::new(),
            )
            .expect("background admission error follows the published catalog"))
        }
    }
}

fn terminalize_unregistered_scan_all(
    kernel: &KernelBootstrap,
    context: &OperationContext,
    admitted: &AdmittedLibraryScanJob,
) {
    for plan in admitted.plans() {
        let handler = LibraryScanOperationHandler::new(
            plan.clone(),
            LocalFilesystemSourceAccess::new(plan.root_locator()),
            kernel.unit_of_work_factory().clone(),
            crate::events::EventBusSink::new(kernel.event_bus().clone()),
            100,
        );
        let _ = handler.fail_without_execution(context);
    }
    let job_run_id = admitted.job_run_id();
    let operation_context = context.clone();
    let _ = kernel
        .unit_of_work_factory()
        .clone()
        .execute(&operation_context, move |mut scope| {
            scope.job_runs().set_terminal_failure(
                job_run_id,
                JobRunState::Failed,
                Some(ErrorCode::OperationCapacityUnavailable.as_str().to_owned()),
                None,
                crate::now_millis(),
            )?;
            scope.commit()?;
            Ok::<_, argus_application::ApplicationPortError>(())
        });
}

/// Composes the existing scan executor with committed identification and
/// hydration while retaining one parent `library_refresh` JobRun.
struct LibraryRefreshOperationHandler {
    plans: Vec<LibraryScanExecutionPlan>,
    unit_of_work: KernelUnitOfWorkFactory,
    event_sink: crate::events::EventBusSink,
    execution: LibraryExecutionContext,
    job_run_id: JobRunId,
    checkpoint_size: usize,
    exclusion_count: usize,
}

impl LibraryRefreshOperationHandler {
    fn new(
        plans: Vec<LibraryScanExecutionPlan>,
        unit_of_work: KernelUnitOfWorkFactory,
        event_sink: crate::events::EventBusSink,
        execution: LibraryExecutionContext,
        job_run_id: JobRunId,
        checkpoint_size: usize,
        exclusion_count: usize,
    ) -> Self {
        Self {
            plans,
            unit_of_work,
            event_sink,
            execution,
            job_run_id,
            checkpoint_size: checkpoint_size.max(1),
            exclusion_count,
        }
    }

    fn child_completion_state(completion: &OperationCompletion) -> LibraryScanChildCompletion {
        match completion.state() {
            JobRunState::Completed => LibraryScanChildCompletion::Complete,
            JobRunState::CompletedWithIssues => LibraryScanChildCompletion::Partial,
            JobRunState::Failed | JobRunState::Interrupted => LibraryScanChildCompletion::Failed,
            JobRunState::Cancelled => LibraryScanChildCompletion::Cancelled,
            JobRunState::Abandoned => LibraryScanChildCompletion::Abandoned,
            JobRunState::Queued | JobRunState::Preparing | JobRunState::Running => {
                LibraryScanChildCompletion::Failed
            }
        }
    }

    /// Persists the bounded refresh issue projection for this execution.
    ///
    /// The projection is refresh-owned durable state rather than enrichment
    /// state, so the write uses the focused refresh transaction capability on
    /// the owning operation instead of the shared enrichment scope.
    fn persist_refresh_issues(
        &self,
        context: &OperationContext,
        summary: &RefreshIssueSummary,
    ) -> Result<(), ApplicationError> {
        let job_run_id = self.job_run_id;
        let summary = summary.clone();
        self.unit_of_work
            .clone()
            .execute(context, move |mut scope| {
                scope
                    .refresh_issues()
                    .replace_for_job(job_run_id, &summary)
                    .map_err(ApplicationPortError::Persistence)?;
                scope.commit()?;
                Ok(())
            })
            .map_err(|error| map_application_port_error(context.trace_id(), error))
    }
}

/// Returns whether a refresh reached a terminal boundary whose issue summary
/// is authoritative. Non-success lifecycle states leave the issue projection
/// unknown because their requested scope did not reach refresh finalization.
fn refresh_issue_summary_is_finalized(state: JobRunState) -> bool {
    matches!(
        state,
        JobRunState::Completed | JobRunState::CompletedWithIssues
    )
}

impl BackgroundOperationHandler for LibraryRefreshOperationHandler {
    fn execute(
        &self,
        context: &OperationContext,
        stop_reason: &dyn Fn() -> Option<BackgroundOperationStopReason>,
        progress: &dyn JobProgressReporter,
    ) -> Result<OperationCompletion, ApplicationError> {
        let total = u64::try_from(self.plans.len()).unwrap_or(u64::MAX);
        let initial = JobProgress::new(
            self.job_run_id,
            "library_refresh.scanning",
            Some(0),
            Some(total),
            Some("scanning_committed_roots"),
            crate::now_millis(),
        )
        .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
        progress.report(initial)?;

        #[cfg(feature = "test-support")]
        self.execution.call_refresh_execution_hook(
            crate::RefreshExecutionCheckpoint::EnrichmentSessionsStarting,
        );
        let mut sessions = self.execution.create_enrichment_sessions();
        #[cfg(feature = "test-support")]
        self.execution.call_refresh_execution_hook(
            crate::RefreshExecutionCheckpoint::EnrichmentSessionsCreated {
                session_count: sessions.len(),
            },
        );
        #[cfg(feature = "test-support")]
        self.execution
            .call_refresh_execution_hook(crate::RefreshExecutionCheckpoint::ParsingSessionStarted);
        let parsing_session_result = ParsingSession::new(
            TransformationBudget::production(),
            self.execution.transformation_staging_root(),
            || stop_reason().is_some(),
        );
        #[cfg(feature = "test-support")]
        self.execution.call_refresh_execution_hook(
            crate::RefreshExecutionCheckpoint::ParsingSessionFinished {
                succeeded: parsing_session_result.is_ok(),
            },
        );
        let mut parsing_session = parsing_session_result.map_err(|failure| {
            ApplicationError::from_code(
                argus_application::map_transformation_failure(failure),
                context.trace_id(),
                argus_application::SafeContext::new(),
            )
            .expect("transformation failure uses an allowlisted empty context")
        })?;
        let mut child_states = Vec::with_capacity(self.plans.len());
        let mut issues = RefreshIssueAccumulator::new();

        // Requested scope that never reached this refresh is part of the
        // operation's issue projection. It is recorded before the first
        // progress report so the transient status already reflects every
        // scope fact known at that point, matching the terminal summary.
        if self.exclusion_count > 0 {
            let excluded = u64::try_from(self.exclusion_count)
                .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
            issues
                .record_count(
                    RefreshIssueKind::Scope,
                    RefreshIssueReason::ScopeRootNotAdmitted,
                    None,
                    excluded,
                )
                .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
        }

        for (index, plan) in self.plans.iter().enumerate() {
            let provider = self.execution.local_filesystem_provider();
            let child = LibraryScanOperationHandler::new_with_access_result(
                plan.clone(),
                provider.open_access(plan.root_locator()),
                self.unit_of_work.clone(),
                self.event_sink.clone(),
                self.checkpoint_size,
            );
            #[cfg(feature = "test-support")]
            let child = if let Some(hook) = self.execution.refresh_execution_hook_for_tests() {
                let root_ordinal = u32::try_from(index + 1).unwrap_or(u32::MAX);
                child.with_diagnostic_hook_for_tests(move |event| {
                    hook(crate::RefreshExecutionCheckpoint::LibraryScan {
                        root_ordinal,
                        event,
                    });
                })
            } else {
                child
            };
            let completion = if let Some(reason) = stop_reason() {
                #[cfg(feature = "test-support")]
                self.execution.call_refresh_execution_hook(
                    crate::RefreshExecutionCheckpoint::RootScanSkipped {
                        root_ordinal: u32::try_from(index + 1).unwrap_or(u32::MAX),
                    },
                );
                child.stopped_before_execution(context, reason)?;
                OperationCompletion::new(
                    match reason {
                        BackgroundOperationStopReason::CancellationRequested => {
                            JobRunState::Cancelled
                        }
                        BackgroundOperationStopReason::ExecutionHostTimeout
                        | BackgroundOperationStopReason::ExecutionHostLost => JobRunState::Failed,
                    },
                    None,
                    None,
                )
            } else {
                #[cfg(feature = "test-support")]
                self.execution.call_refresh_execution_hook(
                    crate::RefreshExecutionCheckpoint::RootScanStarted {
                        root_ordinal: u32::try_from(index + 1).unwrap_or(u32::MAX),
                    },
                );
                let result = child.execute(context, stop_reason, progress);
                #[cfg(feature = "test-support")]
                self.execution.call_refresh_execution_hook(
                    crate::RefreshExecutionCheckpoint::RootScanFinished {
                        root_ordinal: u32::try_from(index + 1).unwrap_or(u32::MAX),
                        returned: result.is_ok(),
                    },
                );
                result?
            };
            let child_state = Self::child_completion_state(&completion);
            child_states.push(child_state);
            // Requested scope that never reached safe terminal completion is
            // part of this operation's issue projection. The generic lifecycle
            // already reports CompletedWithIssues for it, so the bounded detail
            // has to identify it instead of leaving that state unexplained.
            // Child scan intake counters are deliberately not reused here:
            // they carry no refresh-level typed reason and reusing them would
            // fabricate provider or content facts the child never classified.
            // Recording the fact here keeps the hydrating progress consistent
            // with the terminal summary built from the same accumulator.
            record_refresh_child_scope_issue(&mut issues, child_state, context.trace_id())?;
            if !matches!(completion.state(), JobRunState::Cancelled) && stop_reason().is_none() {
                let is_cancelled = || stop_reason().is_some();
                let timestamps = crate::ContentRefreshTimestamps::from_millis(crate::now_millis());
                match self.execution.refresh_committed_root_with_context(
                    plan,
                    context,
                    &mut sessions,
                    &mut parsing_session,
                    timestamps,
                    &is_cancelled,
                ) {
                    Ok((_, root_issues)) => {
                        issues
                            .merge(&root_issues)
                            .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
                    }
                    Err(error) if stop_reason().is_some() => return Err(error),
                    Err(error) => {
                        record_content_issue(
                            &mut issues,
                            refresh_issue_reason_for_content_error(error.code),
                            context.trace_id(),
                        )?;
                    }
                }
            }

            let completed = u64::try_from(index + 1).unwrap_or(u64::MAX);
            let facts = JobProgress::new(
                self.job_run_id,
                "library_refresh.hydrating",
                Some(completed),
                Some(total),
                Some(refresh_hydrating_status_key(&issues)?),
                crate::now_millis(),
            )
            .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
            progress.report(facts)?;
        }

        let scan_state = aggregate_library_scan_state(
            self.plans.len() + self.exclusion_count,
            self.plans.len(),
            &child_states,
        );

        let summary = issues
            .finish()
            .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
        let state = match scan_state {
            JobRunState::Completed if summary.issue_count() > 0 => JobRunState::CompletedWithIssues,
            JobRunState::CompletedWithIssues => JobRunState::CompletedWithIssues,
            other => other,
        };
        // Completed and CompletedWithIssues refreshes persist their bounded
        // issue summary before terminal progress is reported. Cancelled,
        // Failed, Interrupted, and Abandoned refreshes intentionally do not
        // synthesize a finalized summary; without an authoritative summary,
        // their refresh issue projection remains unknown.
        if refresh_issue_summary_is_finalized(state) {
            self.persist_refresh_issues(context, &summary)?;
        }
        let status_key = match state {
            JobRunState::Completed => "completed",
            JobRunState::CompletedWithIssues => "completed_with_issues",
            JobRunState::Cancelled => "cancelled",
            JobRunState::Failed | JobRunState::Interrupted | JobRunState::Abandoned => "failed",
            JobRunState::Queued | JobRunState::Preparing | JobRunState::Running => "failed",
        };
        let terminal = JobProgress::new(
            self.job_run_id,
            "library_refresh.completed",
            Some(total),
            Some(total),
            Some(status_key),
            crate::now_millis(),
        )
        .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
        progress.report(terminal)?;
        Ok(OperationCompletion::new(state, None, None))
    }

    fn stopped_before_execution(
        &self,
        context: &OperationContext,
        reason: BackgroundOperationStopReason,
    ) -> Result<(), ApplicationError> {
        for plan in &self.plans {
            let child = LibraryScanOperationHandler::new(
                plan.clone(),
                LocalFilesystemSourceAccess::new(plan.root_locator()),
                self.unit_of_work.clone(),
                self.event_sink.clone(),
                self.checkpoint_size,
            );
            child.stopped_before_execution(context, reason)?;
        }
        Ok(())
    }
}

enum LibraryFocusedRefreshKind {
    Game { game_ids: Vec<GameId> },
    LibraryResolution { settings_revision: u64 },
}

struct LibraryFocusedRefreshHandler {
    execution: LibraryExecutionContext,
    job_run_id: JobRunId,
    kind: LibraryFocusedRefreshKind,
}

impl LibraryFocusedRefreshHandler {
    fn new(
        execution: LibraryExecutionContext,
        job_run_id: JobRunId,
        kind: LibraryFocusedRefreshKind,
    ) -> Self {
        Self {
            execution,
            job_run_id,
            kind,
        }
    }

    fn execute_game_refresh(
        &self,
        context: &OperationContext,
        game_ids: &[GameId],
        stop_reason: &dyn Fn() -> Option<BackgroundOperationStopReason>,
        progress: &dyn JobProgressReporter,
    ) -> Result<OperationCompletion, ApplicationError> {
        let total = u64::try_from(game_ids.len()).unwrap_or(u64::MAX);
        let mut issue_count = 0_u64;
        let mut committed_units = 0_u64;
        for (index, game_id) in game_ids.iter().copied().enumerate() {
            if let Some(reason) = stop_reason() {
                let completion = refresh_stop_completion(reason, committed_units > 0);
                self.report_terminal_progress_best_effort(
                    progress,
                    "game_refresh.completed",
                    total,
                    committed_units,
                    completion.state(),
                );
                return Ok(completion);
            }
            let completed = u64::try_from(index).unwrap_or(u64::MAX);
            let facts = JobProgress::new(
                self.job_run_id,
                "game_refresh.hydrating",
                Some(completed),
                Some(total),
                Some("refreshing"),
                crate::now_millis(),
            )
            .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
            progress.report(facts)?;
            let unit_issues =
                self.execution
                    .refresh_game_with_context(game_id, context, crate::now_millis())?;
            committed_units = committed_units.saturating_add(1);
            issue_count = issue_count.saturating_add(unit_issues);
        }
        let completion = OperationCompletion::new(
            if issue_count == 0 {
                JobRunState::Completed
            } else {
                JobRunState::CompletedWithIssues
            },
            None,
            None,
        );
        self.report_terminal_progress(
            progress,
            "game_refresh.completed",
            total,
            committed_units,
            completion.state(),
        )?;
        Ok(completion)
    }

    fn execute_library_resolution(
        &self,
        context: &OperationContext,
        settings_revision: u64,
        stop_reason: &dyn Fn() -> Option<BackgroundOperationStopReason>,
        progress: &dyn JobProgressReporter,
    ) -> Result<OperationCompletion, ApplicationError> {
        if let Some(reason) = stop_reason() {
            let completion = refresh_stop_completion(reason, false);
            self.report_terminal_progress_best_effort(
                progress,
                "library_resolution_refresh.completed",
                0,
                0,
                completion.state(),
            );
            return Ok(completion);
        }
        let game_ids = self.execution.list_game_ids_with_context(context)?;
        let current_settings_revision = self
            .execution
            .metadata_settings_revision_with_context(context)?;
        let total = u64::try_from(game_ids.len()).unwrap_or(u64::MAX);
        let status_key = if current_settings_revision == settings_revision {
            "resolving_committed_records"
        } else {
            "resolving_latest_committed_records"
        };
        let mut issue_count = 0_u64;
        let mut committed_units = 0_u64;
        for (index, game_id) in game_ids.into_iter().enumerate() {
            if let Some(reason) = stop_reason() {
                let completion = refresh_stop_completion(reason, committed_units > 0);
                self.report_terminal_progress_best_effort(
                    progress,
                    "library_resolution_refresh.completed",
                    total,
                    committed_units,
                    completion.state(),
                );
                return Ok(completion);
            }
            let completed = u64::try_from(index).unwrap_or(u64::MAX);
            let facts = JobProgress::new(
                self.job_run_id,
                "library_resolution_refresh.local_only",
                Some(completed),
                Some(total),
                Some(status_key),
                crate::now_millis(),
            )
            .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
            progress.report(facts)?;
            let unit_issues =
                self.execution
                    .resolve_game_with_context(game_id, context, crate::now_millis())?;
            committed_units = committed_units.saturating_add(1);
            issue_count = issue_count.saturating_add(unit_issues);
        }
        let completion = OperationCompletion::new(
            if issue_count == 0 {
                JobRunState::Completed
            } else {
                JobRunState::CompletedWithIssues
            },
            None,
            None,
        );
        self.report_terminal_progress(
            progress,
            "library_resolution_refresh.completed",
            total,
            committed_units,
            completion.state(),
        )?;
        Ok(completion)
    }

    fn report_terminal_progress(
        &self,
        progress: &dyn JobProgressReporter,
        phase: &str,
        total: u64,
        completed_units: u64,
        state: JobRunState,
    ) -> Result<(), ApplicationError> {
        let status_key = match state {
            JobRunState::Completed => "completed",
            JobRunState::CompletedWithIssues => "completed_with_issues",
            JobRunState::Cancelled => "cancelled",
            JobRunState::Failed | JobRunState::Interrupted | JobRunState::Abandoned => "failed",
            JobRunState::Queued | JobRunState::Preparing | JobRunState::Running => "failed",
        };
        let facts = JobProgress::new(
            self.job_run_id,
            phase,
            Some(completed_units.min(total)),
            Some(total),
            Some(status_key),
            crate::now_millis(),
        )
        .map_err(|_| runtime_error(ErrorCode::InternalUnexpected))?;
        progress.report(facts)
    }

    /// Reports a stop-state progress snapshot without changing the durable
    /// completion selected by the stop reason when reporting is unavailable.
    fn report_terminal_progress_best_effort(
        &self,
        progress: &dyn JobProgressReporter,
        phase: &str,
        total: u64,
        completed_units: u64,
        state: JobRunState,
    ) {
        let _ = self.report_terminal_progress(progress, phase, total, completed_units, state);
    }
}

impl BackgroundOperationHandler for LibraryFocusedRefreshHandler {
    fn execute(
        &self,
        context: &OperationContext,
        stop_reason: &dyn Fn() -> Option<BackgroundOperationStopReason>,
        progress: &dyn JobProgressReporter,
    ) -> Result<OperationCompletion, ApplicationError> {
        match &self.kind {
            LibraryFocusedRefreshKind::Game { game_ids } => {
                self.execute_game_refresh(context, game_ids, stop_reason, progress)
            }
            LibraryFocusedRefreshKind::LibraryResolution { settings_revision } => {
                self.execute_library_resolution(context, *settings_revision, stop_reason, progress)
            }
        }
    }
}

fn refresh_stop_completion(
    reason: BackgroundOperationStopReason,
    has_committed_unit: bool,
) -> OperationCompletion {
    let state = match reason {
        BackgroundOperationStopReason::CancellationRequested => JobRunState::Cancelled,
        BackgroundOperationStopReason::ExecutionHostTimeout
        | BackgroundOperationStopReason::ExecutionHostLost => {
            if has_committed_unit {
                JobRunState::CompletedWithIssues
            } else {
                JobRunState::Failed
            }
        }
    };
    OperationCompletion::new(state, None, None)
}

fn register_library_focused_refresh(
    manager: &BackgroundOperationManager<KernelUnitOfWorkFactory>,
    execution: LibraryExecutionContext,
    kernel: &KernelBootstrap,
    context: &OperationContext,
    operation_handle: OperationHandle,
    kind: LibraryFocusedRefreshKind,
) -> Result<(), ApplicationError> {
    let resources: &[ResourceClass] = match &kind {
        LibraryFocusedRefreshKind::Game { .. } => [
            ResourceClass::MetadataProviderNetwork,
            ResourceClass::PersistenceWrite,
        ]
        .as_slice(),
        LibraryFocusedRefreshKind::LibraryResolution { .. } => {
            [ResourceClass::PersistenceWrite].as_slice()
        }
    };
    let job_run_id = operation_handle.job_run_id();
    let handler = LibraryFocusedRefreshHandler::new(execution, job_run_id, kind);
    match manager.register(&operation_handle, Arc::new(handler), resources) {
        Ok(()) => Ok(()),
        Err(registration_error) => {
            let code = match registration_error {
                crate::background::ManagerAdmissionError::Internal
                | crate::background::ManagerAdmissionError::InvalidOperationType => {
                    ErrorCode::InternalUnexpected
                }
                crate::background::ManagerAdmissionError::ShuttingDown
                | crate::background::ManagerAdmissionError::CapacityExceeded => {
                    ErrorCode::OperationCapacityUnavailable
                }
            };
            let _ = kernel.fail_unregistered_job_with_context(context, job_run_id, code);
            Err(runtime_error_with_trace(code, context.trace_id()))
        }
    }
}

struct LibraryScanAllOperationHandler {
    plans: Vec<LibraryScanExecutionPlan>,
    unit_of_work: KernelUnitOfWorkFactory,
    event_sink: crate::events::EventBusSink,
    source_access_provider: InfraLocalFilesystemProvider,
    checkpoint_size: usize,
    exclusion_count: usize,
    publication_diagnostics: Arc<Mutex<crate::events::PublicationDiagnostics>>,
}

impl LibraryScanAllOperationHandler {
    fn new(
        plans: Vec<LibraryScanExecutionPlan>,
        unit_of_work: KernelUnitOfWorkFactory,
        event_sink: crate::events::EventBusSink,
        source_access_provider: InfraLocalFilesystemProvider,
        checkpoint_size: usize,
        exclusion_count: usize,
        publication_diagnostics: Arc<Mutex<crate::events::PublicationDiagnostics>>,
    ) -> Self {
        Self {
            plans,
            unit_of_work,
            event_sink,
            source_access_provider,
            checkpoint_size: checkpoint_size.max(1),
            exclusion_count,
            publication_diagnostics,
        }
    }
}

impl argus_application::BackgroundOperationHandler for LibraryScanAllOperationHandler {
    fn execute(
        &self,
        context: &OperationContext,
        stop_reason: &dyn Fn() -> Option<argus_application::BackgroundOperationStopReason>,
        progress: &dyn argus_application::JobProgressReporter,
    ) -> Result<OperationCompletion, ApplicationError> {
        let mut child_completions = Vec::with_capacity(self.plans.len());
        for plan in &self.plans {
            let child = LibraryScanOperationHandler::new_with_access_result(
                plan.clone(),
                self.source_access_provider.open_access(plan.root_locator()),
                self.unit_of_work.clone(),
                self.event_sink.clone(),
                self.checkpoint_size,
            );
            if stop_reason().is_some() {
                let reason = stop_reason().unwrap_or(
                    argus_application::BackgroundOperationStopReason::CancellationRequested,
                );
                child.stopped_before_execution(context, reason)?;
                child_completions.push(OperationCompletion::new(
                    match reason {
                        argus_application::BackgroundOperationStopReason::CancellationRequested => {
                            JobRunState::Cancelled
                        }
                        argus_application::BackgroundOperationStopReason::ExecutionHostTimeout
                        | argus_application::BackgroundOperationStopReason::ExecutionHostLost => {
                            JobRunState::Failed
                        }
                    },
                    None,
                    None,
                ));
            } else {
                child_completions.push(child.execute(context, stop_reason, progress)?);
            }
        }
        let child_states = child_completions
            .iter()
            .map(|completion| match completion.state() {
                JobRunState::Completed => LibraryScanChildCompletion::Complete,
                JobRunState::CompletedWithIssues => LibraryScanChildCompletion::Partial,
                JobRunState::Failed | JobRunState::Interrupted => {
                    LibraryScanChildCompletion::Failed
                }
                JobRunState::Cancelled => LibraryScanChildCompletion::Cancelled,
                JobRunState::Abandoned => LibraryScanChildCompletion::Abandoned,
                JobRunState::Queued | JobRunState::Preparing | JobRunState::Running => {
                    LibraryScanChildCompletion::Failed
                }
            })
            .collect::<Vec<_>>();
        let state = aggregate_library_scan_state(
            self.plans.len() + self.exclusion_count,
            self.plans.len(),
            &child_states,
        );
        Ok(OperationCompletion::new(state, None, None))
    }

    fn stopped_before_execution(
        &self,
        context: &OperationContext,
        reason: argus_application::BackgroundOperationStopReason,
    ) -> Result<(), ApplicationError> {
        let cleanup_result = attempt_all_child_cleanups(&self.plans, |plan| {
            let child = LibraryScanOperationHandler::new(
                plan.clone(),
                LocalFilesystemSourceAccess::new(plan.root_locator()),
                self.unit_of_work.clone(),
                self.event_sink.clone(),
                self.checkpoint_size,
            );
            child.stopped_before_execution(context, reason)
        });
        if let Err(error) = cleanup_result {
            crate::events::record_background_cleanup_failure(
                context,
                &self.publication_diagnostics,
                error.clone(),
            );
            return Err(error);
        }
        Ok(())
    }
}

fn attempt_all_child_cleanups<T>(
    children: impl IntoIterator<Item = T>,
    mut cleanup: impl FnMut(T) -> Result<(), ApplicationError>,
) -> Result<(), ApplicationError> {
    let mut first_error = None;
    for child in children {
        if let Err(error) = cleanup(child)
            && first_error.is_none()
        {
            first_error = Some(error);
        }
    }
    first_error.map_or(Ok(()), Err)
}

/// Narrow runtime-supplied child LibraryScan admission capability.
///
/// The application Add & Scan workflow consumes this capability through
/// `LibraryScanChildAdmission`; runtime registration and scheduling remain
/// owned here rather than inside the application composite.
struct HostLibraryScanChildAdmission<'a> {
    kernel: &'a KernelBootstrap,
    manager: Arc<BackgroundOperationManager<KernelUnitOfWorkFactory>>,
}

impl LibraryScanChildAdmission for HostLibraryScanChildAdmission<'_> {
    fn admit(
        &self,
        library_root_id: LibraryRootId,
        context: &OperationContext,
        is_cancelled: Arc<dyn Fn() -> bool + Send + Sync>,
    ) -> Result<LibraryScanAdmissionResult, ApplicationError> {
        let admission =
            self.kernel
                .start_library_scan_with_context(context, library_root_id, is_cancelled)?;
        if let Some(admitted) = admission.admitted_scan() {
            register_library_scan(&self.manager, self.kernel, context, admitted)?;
        }
        Ok(admission)
    }
}

fn technical_details_text(
    generation_id: RuntimeInstanceId,
    failure: &StartupFailure,
    data_directory_available: bool,
) -> String {
    let actions = failure
        .recovery_actions
        .iter()
        .map(|action| format!("{:?}", action.kind))
        .collect::<Vec<_>>()
        .join(",");
    format!(
        "runtime_instance_id={generation_id}\nlifecycle=StartupFailed\nphase={}\nerror_code={}\nmessage_key={}\ntrace_id={}\nrecovery_actions={actions}\ndata_directory_available={data_directory_available}\n",
        failure.phase.as_str(),
        failure.error.code.as_str(),
        failure.error.message_key.as_str(),
        failure.error.trace_id,
    )
}

#[cfg(test)]
mod tests {
    use std::fs;
    #[cfg(feature = "observer-v1")]
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::sync::mpsc;
    use std::sync::{Arc, Barrier, Mutex};
    use std::thread;
    use std::time::Duration;

    use crate::startup::SettingsReadPort;
    use crate::{
        ApplicationHost, EventBoundary, InProcessNotificationSink, KernelBootstrapOptions,
        RuntimeEventPayload, RuntimeEventStreamError, RuntimeEventSubscription, RuntimeInstanceId,
        RuntimeLifecycle, RuntimeState, StartupFailure, StartupPhase, StartupPhaseObserver,
    };
    use argus_application::{
        ApplicationError, BackgroundOperationHandler, BackgroundOperationStopReason, ErrorCode,
        JobProgress, JobProgressReporter, JobRunId, JobRunRepository, JobRunState,
        LibraryRootRepository, LibraryScanAllRequestIdentity, OperationContext, OperationName,
        RefreshIssueAccumulator, RefreshIssueKind, RefreshIssueReason, SafeContext,
        ScanRunRepository, SubsystemName, TraceId, UnitOfWork, UnitOfWorkFactory,
    };
    use std::sync::Weak;
    use std::sync::atomic::{AtomicUsize, Ordering as AtomicOrdering};

    struct CountingJobsSubscriber(Arc<AtomicUsize>);

    impl argus_application::JobsSubscriber for CountingJobsSubscriber {
        fn job_state_changed(
            &self,
            _event: argus_application::JobStateChanged,
        ) -> Result<(), argus_application::EventSubscriberError> {
            self.0.fetch_add(1, AtomicOrdering::SeqCst);
            Ok(())
        }

        fn job_progress_changed(
            &self,
            _event: argus_application::JobProgressChanged,
        ) -> Result<(), argus_application::EventSubscriberError> {
            Ok(())
        }
    }

    #[cfg(feature = "observer-v1")]
    #[test]
    fn observer_executor_rejects_stale_runtime_and_reuses_current_executor() {
        let directory = tempfile::tempdir().expect("temporary data directory");
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
            directory.path(),
        ));
        host.initialize().expect("runtime startup");
        let current_id = host.current_state().runtime_instance_id();
        let dispatched = AtomicBool::new(false);

        let stale = host
            .with_observer_v1_executor(RuntimeInstanceId::new(), |_, _| {
                dispatched.store(true, Ordering::SeqCst);
            })
            .expect_err("stale endpoint generation must not dispatch");
        assert_eq!(stale.code.as_str(), "ARGUS.V1.RUNTIME.STALE_INSTANCE");
        assert!(!dispatched.load(Ordering::SeqCst));

        let reused = host
            .with_observer_v1_executor(current_id, |_, _| true)
            .expect("current runtime retains ordinary executor admission");
        assert!(reused);
    }

    #[cfg(feature = "observer-v1")]
    #[test]
    fn observer_settings_reject_reads_and_writes_from_a_stale_runtime() {
        let directory = tempfile::tempdir().expect("temporary data directory");
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
            directory.path(),
        ));
        host.initialize().expect("runtime startup");
        let current_id = host.current_state().runtime_instance_id();
        let stale_id = RuntimeInstanceId::new();
        assert_ne!(stale_id, current_id);

        let (read_context, read_lease) = host
            .begin_operation("settings", "get_observer_diagnostics_enabled")
            .expect("settings read admission");
        let stale_read = host
            .get_observer_diagnostics_enabled_with_context(stale_id, &read_context)
            .expect_err("stale runtime reads must be rejected");
        assert_eq!(stale_read.code.as_str(), "ARGUS.V1.RUNTIME.STALE_INSTANCE");
        drop(read_lease);

        let (write_context, write_lease) = host
            .begin_operation("settings", "update_observer_diagnostics_enabled")
            .expect("settings write admission");
        let stale_write = host
            .update_observer_diagnostics_enabled_with_context(stale_id, &write_context, true)
            .expect_err("stale runtime writes must be rejected");
        assert_eq!(stale_write.code.as_str(), "ARGUS.V1.RUNTIME.STALE_INSTANCE");
        drop(write_lease);

        let (read_context, read_lease) = host
            .begin_operation("settings", "get_observer_diagnostics_enabled")
            .expect("current settings read admission");
        let enabled = host
            .get_observer_diagnostics_enabled_with_context(current_id, &read_context)
            .expect("current runtime settings remain readable");
        assert!(
            !enabled,
            "rejected stale writes must not change the setting"
        );
        drop(read_lease);

        let (write_context, write_lease) = host
            .begin_operation("settings", "update_observer_diagnostics_enabled")
            .expect("current settings write admission");
        host.update_observer_diagnostics_enabled_with_context(current_id, &write_context, true)
            .expect("current runtime settings remain writable");
        drop(write_lease);

        let (read_context, _read_lease) = host
            .begin_operation("settings", "get_observer_diagnostics_enabled")
            .expect("updated settings read admission");
        assert!(
            host.get_observer_diagnostics_enabled_with_context(current_id, &read_context)
                .expect("current runtime settings remain readable")
        );
    }

    #[cfg(feature = "observer-v1")]
    #[test]
    fn observer_response_eligibility_rejects_a_replaced_generation() {
        let directory = tempfile::tempdir().expect("temporary data directory");
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
            directory.path(),
        ));
        host.initialize().expect("runtime startup");
        let current_id = host.current_state().runtime_instance_id();
        let published = AtomicBool::new(false);

        let stale = host.with_observer_v1_generation(RuntimeInstanceId::new(), || {
            published.store(true, Ordering::SeqCst);
        });

        assert_eq!(
            stale
                .expect_err("stale response generation must be rejected")
                .code
                .as_str(),
            "ARGUS.V1.RUNTIME.STALE_INSTANCE"
        );
        assert!(!published.load(Ordering::SeqCst));
        host.with_observer_v1_generation(current_id, || {
            published.store(true, Ordering::SeqCst);
        })
        .expect("current response generation remains eligible");
        assert!(published.load(Ordering::SeqCst));
    }

    #[cfg(feature = "observer-v1")]
    #[test]
    fn observer_query_admission_is_released_before_response_callback() {
        let directory = tempfile::tempdir().expect("temporary data directory");
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
            directory.path(),
        ));
        host.initialize().expect("runtime startup");
        let runtime_id = host.current_state().runtime_instance_id();

        let result = host
            .with_observer_v1_generation(runtime_id, || {
                let prepared = host
                    .with_observer_v1_executor(runtime_id, |_executor, _context| "prepared")
                    .expect("query admission succeeds");
                let generation = host.lock_generation().expect("ready generation");
                let outstanding = generation
                    .operations
                    .lock()
                    .expect("operation tracker")
                    .outstanding();
                assert_eq!(outstanding, 0, "query admission ended before response work");
                prepared
            })
            .expect("generation remains active for response");

        assert_eq!(result, "prepared");
    }

    #[test]
    fn only_successful_terminal_refreshes_finalize_issue_summaries() {
        assert!(super::refresh_issue_summary_is_finalized(
            JobRunState::Completed
        ));
        assert!(super::refresh_issue_summary_is_finalized(
            JobRunState::CompletedWithIssues
        ));
        for state in [
            JobRunState::Queued,
            JobRunState::Preparing,
            JobRunState::Running,
            JobRunState::Cancelled,
            JobRunState::Failed,
            JobRunState::Interrupted,
            JobRunState::Abandoned,
        ] {
            assert!(
                !super::refresh_issue_summary_is_finalized(state),
                "{state:?} does not carry a finalized refresh issue summary"
            );
        }
    }

    #[test]
    fn host_stop_completion_preserves_partial_work() {
        let timeout_without_work = super::refresh_stop_completion(
            BackgroundOperationStopReason::ExecutionHostTimeout,
            false,
        );
        assert_eq!(timeout_without_work.state(), JobRunState::Failed);

        let timeout_after_work = super::refresh_stop_completion(
            BackgroundOperationStopReason::ExecutionHostTimeout,
            true,
        );
        assert_eq!(timeout_after_work.state(), JobRunState::CompletedWithIssues);

        let lost_after_work =
            super::refresh_stop_completion(BackgroundOperationStopReason::ExecutionHostLost, true);
        assert_eq!(lost_after_work.state(), JobRunState::CompletedWithIssues);

        let cancellation_after_work = super::refresh_stop_completion(
            BackgroundOperationStopReason::CancellationRequested,
            true,
        );
        assert_eq!(cancellation_after_work.state(), JobRunState::Cancelled);
    }

    struct FailingProgressReporter;

    impl JobProgressReporter for FailingProgressReporter {
        fn report(&self, _progress: JobProgress) -> Result<(), ApplicationError> {
            Err(ApplicationError::from_code(
                ErrorCode::InternalUnexpected,
                TraceId::try_from(2_u128).expect("trace"),
                SafeContext::new(),
            )
            .expect("error"))
        }
    }

    #[test]
    fn stop_completion_survives_terminal_progress_failure() {
        let directory = tempfile::tempdir().expect("tempdir");
        let kernel = crate::bootstrap_kernel(crate::KernelBootstrapOptions::with_data_directory(
            directory.path().join("data"),
        ))
        .expect("test kernel");
        let handler = super::LibraryFocusedRefreshHandler::new(
            kernel.library_execution_context(),
            JobRunId::from_bytes([1; 16]).expect("job run id"),
            super::LibraryFocusedRefreshKind::Game {
                game_ids: vec![super::GameId::from_bytes([1; 16]).expect("game id")],
            },
        );

        let completion = argus_application::BackgroundOperationHandler::execute(
            &handler,
            &fixed_context(1),
            &|| Some(BackgroundOperationStopReason::CancellationRequested),
            &FailingProgressReporter,
        )
        .expect("stop state must survive progress reporting failure");

        assert_eq!(completion.state(), JobRunState::Cancelled);
    }

    #[test]
    fn attach_after_close_is_rejected() {
        let boundary = EventBoundary::new();
        boundary.close();

        assert!(matches!(
            boundary.attach(0),
            Err(RuntimeEventStreamError::Closed)
        ));
    }

    /// Records every progress report in order so a test can assert what an
    /// execution reported before it reached its terminal boundary.
    #[derive(Default)]
    struct RecordingProgressReporter {
        reports: Mutex<Vec<(String, Option<String>)>>,
    }

    impl RecordingProgressReporter {
        fn reports(&self) -> Vec<(String, Option<String>)> {
            self.reports.lock().expect("progress reports").clone()
        }
    }

    impl JobProgressReporter for RecordingProgressReporter {
        fn report(&self, progress: JobProgress) -> Result<(), ApplicationError> {
            self.reports.lock().expect("progress reports").push((
                progress.phase().to_owned(),
                progress.status_key().map(str::to_owned),
            ));
            Ok(())
        }
    }

    /// Requested scope that a refresh could not admit is part of the
    /// operation's issue projection, so it has to be visible on the transient
    /// progress rather than only on the terminal report.
    #[cfg(feature = "test-support")]
    #[test]
    fn unadmitted_requested_root_reports_issues_on_transient_refresh_progress() {
        let directory = tempfile::tempdir().expect("tempdir");
        let data_directory = directory.path().join("data");
        let kernel = crate::bootstrap_kernel(
            crate::KernelBootstrapOptions::with_data_directory(data_directory.clone())
                .with_provider_session_factory_for_tests(Vec::new),
        )
        .expect("test kernel");
        let context = fixed_context(2);
        let library = directory.path().join("Library");
        fs::create_dir_all(&library).expect("library root");
        kernel
            .add_local_library_root_with_context(
                &context,
                crate::test_support::local_filesystem_root_selection(&library),
                Arc::new(|| false),
            )
            .expect("add root");
        let admission = kernel
            .start_library_refresh_with_context(
                &context,
                Arc::new(|| false),
                argus_application::LibraryRefreshTrigger::Manual,
            )
            .expect("refresh admission");
        let admitted = admission.admitted_job().expect("admitted refresh plans");
        assert_eq!(admission.admitted_job_exclusion_count(), 0);

        // A fresh refresh admits every configured root, so the handler is
        // built directly with the one requested root this execution could not
        // admit. That is the same registration shape the manager receives when
        // an admission owns exclusions.
        let handler = super::LibraryRefreshOperationHandler::new(
            admitted.plans().to_vec(),
            kernel.unit_of_work_factory().clone(),
            crate::events::EventBusSink::new(kernel.event_bus().clone()),
            kernel.library_execution_context(),
            admitted.job_run_id(),
            100,
            1,
        );
        let reporter = RecordingProgressReporter::default();
        let completion = argus_application::BackgroundOperationHandler::execute(
            &handler,
            &context,
            &|| None,
            &reporter,
        )
        .expect("refresh execution");

        assert_eq!(completion.state(), JobRunState::CompletedWithIssues);
        let reports = reporter.reports();
        let hydrating = reports
            .iter()
            .filter(|(phase, _)| phase == "library_refresh.hydrating")
            .collect::<Vec<_>>();
        assert_eq!(hydrating.len(), 1, "reports: {reports:?}");
        assert_eq!(
            hydrating[0].1.as_deref(),
            Some("refreshing_with_issues"),
            "an unadmitted requested root is already known when hydrating: {reports:?}"
        );
        assert_eq!(
            reports
                .last()
                .map(|(phase, status)| (phase.as_str(), status.as_deref())),
            Some(("library_refresh.completed", Some("completed_with_issues")))
        );

        // Recording the scope fact before the child loop must not double its
        // durable occurrence.
        let connection = rusqlite::Connection::open_with_flags(
            data_directory.join("argus.sqlite3"),
            rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
        )
        .expect("database");
        let occurrences: i64 = connection
            .query_row(
                "SELECT occurrences FROM library_refresh_issue_fact
                 WHERE job_run_id = ?1 AND issue_reason = 'scope_root_not_admitted'",
                [admitted.job_run_id().to_string()],
                |row| row.get(0),
            )
            .expect("persisted scope fact");
        assert_eq!(occurrences, 1);
    }

    /// Only a child that reached a safe terminal boundary with unsatisfied
    /// scope owns a refresh-level scope issue; a clean, cancelled, or
    /// abandoned child must never invent one.
    #[test]
    fn refresh_child_scope_issues_are_recorded_for_unsatisfied_scope_only() {
        let context = fixed_context(3);
        for (child_state, expected) in [
            (
                super::LibraryScanChildCompletion::Partial,
                RefreshIssueReason::ScopeRootScanIncomplete,
            ),
            (
                super::LibraryScanChildCompletion::Failed,
                RefreshIssueReason::ScopeRootScanFailed,
            ),
        ] {
            let mut issues = RefreshIssueAccumulator::new();
            super::record_refresh_child_scope_issue(&mut issues, child_state, context.trace_id())
                .expect("recordable scope issue");
            let summary = issues.finish().expect("bounded summary");
            assert_eq!(summary.issue_count(), 1, "{child_state:?}");
            assert_eq!(summary.facts().len(), 1, "{child_state:?}");
            assert_eq!(summary.facts()[0].kind(), RefreshIssueKind::Scope);
            assert_eq!(summary.facts()[0].reason(), expected);
            assert_eq!(summary.facts()[0].provider_id(), None);
            assert_eq!(summary.facts()[0].occurrences(), 1);
        }

        for child_state in [
            super::LibraryScanChildCompletion::Complete,
            super::LibraryScanChildCompletion::Cancelled,
            super::LibraryScanChildCompletion::Abandoned,
        ] {
            let mut issues = RefreshIssueAccumulator::new();
            super::record_refresh_child_scope_issue(&mut issues, child_state, context.trace_id())
                .expect("no invented scope issue");
            let summary = issues.finish().expect("bounded summary");
            assert_eq!(summary.issue_count(), 0, "{child_state:?}");
            assert!(summary.facts().is_empty(), "{child_state:?}");
        }
    }

    /// The transient hydrating status has to be derived from the same
    /// projection that decides the terminal lifecycle, so an already-known
    /// scope issue can never be reported as clean progress.
    #[test]
    fn refresh_hydrating_status_key_reflects_known_scope_issues() {
        let context = fixed_context(4);
        let clean = RefreshIssueAccumulator::new();
        assert_eq!(
            super::refresh_hydrating_status_key(&clean).expect("clean status"),
            "refreshing_committed_content"
        );

        for child_state in [
            super::LibraryScanChildCompletion::Partial,
            super::LibraryScanChildCompletion::Failed,
        ] {
            let mut issues = RefreshIssueAccumulator::new();
            super::record_refresh_child_scope_issue(&mut issues, child_state, context.trace_id())
                .expect("recordable scope issue");
            assert_eq!(
                super::refresh_hydrating_status_key(&issues).expect("partial status"),
                "refreshing_with_issues",
                "{child_state:?}"
            );
        }
    }

    #[test]
    fn close_unblocks_an_already_attached_subscription() {
        let boundary = EventBoundary::new();
        let state = boundary.attach(0).expect("open boundary attaches");
        let handle = std::thread::spawn(move || {
            let subscription = RuntimeEventSubscription {
                state,
                host: Weak::new(),
                connection_id: 1,
            };
            subscription.recv()
        });

        boundary.close();

        assert!(matches!(
            handle.join().expect("subscription thread"),
            Err(RuntimeEventStreamError::Closed)
        ));
    }

    #[test]
    fn invalidate_rejects_stale_epoch_and_admits_new_epoch() {
        let boundary = EventBoundary::new();

        let state = boundary.attach(0).expect("epoch 0 attaches");
        boundary.invalidate().expect("teardown invalidates epoch");
        state.close();

        assert!(matches!(
            boundary.attach(0),
            Err(RuntimeEventStreamError::Closed)
        ));
        assert!(boundary.attach(1).is_ok());
    }

    #[test]
    fn invalidate_releases_connection_even_when_lock_is_poisoned() {
        let boundary = EventBoundary::new();
        let state = boundary.attach(0).expect("open boundary attaches");
        let handle = std::thread::spawn(move || {
            let subscription = RuntimeEventSubscription {
                state,
                host: Weak::new(),
                connection_id: 1,
            };
            subscription.recv()
        });

        let poisoned_boundary = boundary.clone();
        let poisoned = std::thread::spawn(move || {
            let _guard = poisoned_boundary.active.lock().expect("boundary lock");
            panic!("intentional boundary lock poison");
        })
        .join();
        assert!(poisoned.is_err());

        assert!(matches!(
            boundary.invalidate(),
            Err(RuntimeEventStreamError::Internal)
        ));
        assert!(matches!(
            handle.join().expect("subscription thread"),
            Err(RuntimeEventStreamError::Closed)
        ));
        assert!(boundary.attach(1).is_ok());
    }

    #[test]
    fn try_recv_reports_internal_poison_as_internal() {
        let boundary = EventBoundary::new();
        let state = boundary.attach(0).expect("open boundary attaches");
        let poisoned_state = state.clone();
        let poisoned = std::thread::spawn(move || {
            let _guard = poisoned_state.closed.lock().expect("closed lock");
            panic!("intentional closed-state lock poison");
        })
        .join();
        assert!(poisoned.is_err());

        let subscription = RuntimeEventSubscription {
            state,
            host: Weak::new(),
            connection_id: 1,
        };
        assert!(matches!(
            subscription.try_recv(),
            Err(RuntimeEventStreamError::Internal)
        ));
    }

    #[test]
    fn poisoned_attach_is_internal_not_stale() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
            directory.path(),
        ));
        host.initialize().expect("startup");
        let generation_id = host.current_state().runtime_instance_id();
        let epoch = host.event_attach_epoch().expect("attach epoch");
        let poisoned_host = host.clone();
        let poisoned = std::thread::spawn(move || {
            let generation = poisoned_host.lock_generation().expect("generation");
            let _guard = generation.events.active.lock().expect("boundary lock");
            panic!("intentional boundary lock poison");
        })
        .join();
        assert!(poisoned.is_err());

        let result = host.subscribe_events_for_generation_with_epoch(generation_id, epoch);
        assert_eq!(
            result.err().expect("expected poisoned attach error").code,
            ErrorCode::InternalUnexpected
        );
    }

    #[test]
    fn same_generation_teardown_reopens_event_admission() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
            directory.path(),
        ));
        let generation = host.initialize().expect("startup");
        let generation_id = host.current_state().runtime_instance_id();
        let old_epoch = host.event_attach_epoch().expect("attach epoch");

        let subscription = host.subscribe_events().expect("A subscribes");
        let recv_handle = std::thread::spawn(move || subscription.recv());

        host.close_active_event_connection()
            .expect("teardown invalidates");
        assert!(matches!(
            recv_handle.join().expect("old subscription thread"),
            Err(RuntimeEventStreamError::Closed)
        ));

        // A stale epoch from the retiring client can never attach again.
        assert!(
            host.subscribe_events_for_generation_with_epoch(generation_id, old_epoch)
                .is_err()
        );

        // A fresh root client reads the current admission epoch and attaches.
        let fresh = host.subscribe_events().expect("B subscribes");
        assert_eq!(host.active_event_subscription_count(), 1);
        drop(fresh);

        // initialize returns the same still-authoritative generation.
        let again = host.initialize().expect("initialize again");
        assert_eq!(
            again.runtime_instance_id(),
            generation.runtime_instance_id()
        );
        assert_eq!(generation.runtime_instance_id(), generation_id);
    }

    #[test]
    fn generation_mutex_poison_during_teardown_reports_error_and_releases() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let host = Arc::new(ApplicationHost::new(
            KernelBootstrapOptions::with_data_directory(directory.path()),
        ));
        host.initialize().expect("startup");
        let subscription = host.subscribe_events().expect("subscription");
        let recv_handle = std::thread::spawn(move || subscription.recv());

        let poisoned_host = Arc::clone(&host);
        let poisoned = std::thread::spawn(move || {
            let _guard = poisoned_host.inner.current.lock().expect("generation lock");
            panic!("intentional generation lock poison");
        })
        .join();
        assert!(poisoned.is_err());

        let result = host.close_active_event_connection();
        assert_eq!(result.unwrap_err().code, ErrorCode::InternalUnexpected);
        assert!(matches!(
            recv_handle.join().expect("subscription thread"),
            Err(RuntimeEventStreamError::Closed)
        ));

        // The recovered generation guard admits a fresh subscription.
        let fresh = host
            .subscribe_events()
            .expect("fresh attach after recovery");
        drop(fresh);
    }

    #[cfg(feature = "test-support")]
    #[test]
    fn timed_out_refresh_keeps_kernel_alive_until_worker_finishes() {
        assert_timed_out_refresh_kernel_lease_released(false);
    }

    #[cfg(feature = "test-support")]
    #[test]
    fn shutdown_reaper_spawn_failure_uses_manager_owned_cleanup() {
        assert_timed_out_refresh_kernel_lease_released(true);
    }

    #[cfg(feature = "test-support")]
    fn assert_timed_out_refresh_kernel_lease_released(force_reaper_spawn_failure: bool) {
        let directory = tempfile::tempdir().expect("temporary directory");
        let data_directory = directory.path().join("data");
        let library = directory.path().join("Library");
        fs::create_dir_all(&library).expect("library directory");

        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let release_rx = Arc::new(Mutex::new(release_rx));
        let hook_release_rx = Arc::clone(&release_rx);
        let options = KernelBootstrapOptions::with_data_directory(data_directory)
            .with_refresh_execution_hook_for_tests(move |checkpoint| {
                if checkpoint == crate::RefreshExecutionCheckpoint::CommittedRoot {
                    entered_tx.send(()).expect("refresh entered");
                    hook_release_rx
                        .lock()
                        .expect("release receiver")
                        .recv()
                        .expect("release refresh");
                }
            });
        let host = Arc::new(ApplicationHost::new(options));
        host.initialize().expect("startup");
        host.add_local_library_root(crate::test_support::local_filesystem_root_selection(
            &library,
        ))
        .expect("add library root");

        let _job = host.refresh_library().expect("refresh admission");
        entered_rx
            .recv_timeout(Duration::from_secs(10))
            .expect("refresh reaches committed-root checkpoint");
        if force_reaper_spawn_failure {
            host.fail_next_shutdown_reaper_spawn_for_tests();
        }

        let (kernel_handle, manager) = {
            let generation = host.lock_generation().expect("generation");
            (
                generation.kernel_handle().expect("kernel handle"),
                generation.background.clone().expect("background manager"),
            )
        };
        let shutdown_host = Arc::clone(&host);
        let shutdown = thread::spawn(move || {
            shutdown_host
                .general_shutdown_bounded(Duration::from_millis(50), None)
                .expect("bounded shutdown");
        });
        let shutdown_deadline = std::time::Instant::now() + Duration::from_secs(10);
        while !shutdown.is_finished() && std::time::Instant::now() < shutdown_deadline {
            thread::sleep(Duration::from_millis(10));
        }
        assert!(
            shutdown.is_finished(),
            "shutdown must remain bounded when reaper creation fails"
        );

        let kernel_retained_while_worker_blocked =
            kernel_handle.lock().expect("kernel handle").is_some();
        release_tx.send(()).expect("release refresh");
        shutdown.join().expect("shutdown thread");

        let worker_deadline = std::time::Instant::now() + Duration::from_secs(10);
        while manager.active_len_for_tests() != 0 && std::time::Instant::now() < worker_deadline {
            thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(manager.active_len_for_tests(), 0);

        let lease_deadline = std::time::Instant::now() + Duration::from_secs(10);
        while kernel_handle.lock().expect("kernel handle").is_some()
            && std::time::Instant::now() < lease_deadline
        {
            thread::sleep(Duration::from_millis(10));
        }
        assert!(
            kernel_retained_while_worker_blocked,
            "a timed-out worker must retain the kernel lease"
        );
        assert!(
            kernel_handle.lock().expect("kernel handle").is_none(),
            "the kernel lease must be released after the worker finishes"
        );
    }

    #[test]
    fn shutdown_deadline_is_global_and_does_not_block_on_held_kernel() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let host = Arc::new(ApplicationHost::new(
            KernelBootstrapOptions::with_data_directory(directory.path()),
        ));
        host.initialize().expect("startup");
        let kernel_handle = {
            let generation = host.lock_generation().expect("generation");
            generation.kernel_handle().expect("kernel handle")
        };
        let shutdown_host = Arc::clone(&host);
        let started = Arc::new(Barrier::new(2));
        let test_started = Arc::clone(&started);
        let shutdown = thread::spawn(move || {
            test_started.wait();
            shutdown_host
                .general_shutdown_bounded(Duration::from_millis(50), None)
                .expect("bounded shutdown");
        });

        let _held = kernel_handle.lock().expect("held kernel");
        started.wait();
        shutdown.join().expect("shutdown thread");

        assert!(host.shutdown_was_incomplete());
        assert!(matches!(host.current_state(), RuntimeState::Stopped { .. }));
        assert_eq!(host.current_state().lifecycle(), RuntimeLifecycle::Stopped);
    }

    fn fixed_context(value: u128) -> OperationContext {
        OperationContext::new(
            TraceId::try_from(value).expect("trace"),
            SubsystemName::try_from("test").expect("subsystem"),
            OperationName::try_from("probe").expect("operation"),
        )
    }

    #[test]
    #[cfg(feature = "test-support")]
    fn scan_all_cleanup_continues_after_child_transaction_failure() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let data_directory = directory.path().join("data");
        let state_changes = Arc::new(AtomicUsize::new(0));
        let event_bus = crate::events::EventBus::new(
            Vec::new(),
            Vec::new(),
            vec![Box::new(CountingJobsSubscriber(Arc::clone(&state_changes)))],
            Vec::new(),
        );
        let kernel = crate::bootstrap_kernel_with_event_bus(
            KernelBootstrapOptions::with_data_directory(&data_directory),
            event_bus,
        )
        .expect("kernel");
        let first_path = directory.path().join("first");
        let second_path = directory.path().join("second");
        let third_path = directory.path().join("third");
        fs::create_dir_all(&first_path).expect("first root");
        fs::create_dir_all(&second_path).expect("second root");
        fs::create_dir_all(&third_path).expect("third root");
        let context = fixed_context(117);
        for path in [&first_path, &second_path, &third_path] {
            kernel
                .add_local_library_root_with_context(
                    &context,
                    crate::test_support::local_filesystem_root_selection(path),
                    Arc::new(|| false),
                )
                .expect("add root");
        }
        let admission = kernel
            .start_library_scan_all_with_context(
                &context,
                LibraryScanAllRequestIdentity::try_from("cleanup-failure-test")
                    .expect("request identity"),
                Arc::new(|| false),
            )
            .expect("admission");
        let admitted = admission.admitted_job().expect("admitted job");
        assert_eq!(admitted.plans().len(), 3);
        let first_plan = admitted.plans()[0].clone();
        let second_plan = admitted.plans()[1].clone();
        let terminal_plan = admitted.plans()[2].clone();
        let job_run_id = admitted.job_run_id();
        let terminal_setup_plan = terminal_plan.clone();
        let root_id = first_plan.library_root_id();
        let trigger = format!(
            "CREATE TRIGGER reject_first_cleanup BEFORE UPDATE OF last_scan_status ON library_root
             WHEN OLD.library_root_id = '{}'
             BEGIN SELECT RAISE(ABORT, 'synthetic cleanup failure'); END;",
            root_id
        );
        let executor = argus_infrastructure::sqlite::SqliteDatabaseExecutor::open(
            data_directory.join("argus.sqlite3"),
        )
        .expect("open test executor");
        executor
            .execute(&context, move |mut scope| {
                scope.execute_batch_for_tests(&trigger)?;
                scope.commit()
            })
            .expect("install child fault");
        executor.shutdown().expect("close test executor");
        kernel
            .unit_of_work_factory()
            .clone()
            .execute(&context, move |mut scope| {
                scope.scan_runs().set_status(
                    terminal_setup_plan.scan_run_id(),
                    argus_application::ScanRunStatus::Complete,
                    Some(11),
                    None,
                )?;
                scope.library_roots().set_last_scan(
                    terminal_setup_plan.library_root_id(),
                    Some(argus_application::LibraryRootLastScanSummary::new(
                        terminal_setup_plan.scan_run_id().to_string(),
                        terminal_setup_plan.job_run_id().to_string(),
                        argus_application::LibraryRootLastScanStatus::Complete,
                        terminal_setup_plan.started_at_ms(),
                        Some(11),
                    )),
                )?;
                scope.commit()
            })
            .expect("commit parent outcome");

        let handler = super::LibraryScanAllOperationHandler::new(
            vec![
                first_plan.clone(),
                second_plan.clone(),
                terminal_plan.clone(),
            ],
            kernel.unit_of_work_factory().clone(),
            crate::events::EventBusSink::new(kernel.event_bus().clone()),
            kernel.local_filesystem_provider().clone(),
            100,
            0,
            Arc::clone(&kernel.publication_diagnostics),
        );
        let first_error = handler
            .stopped_before_execution(
                &context,
                BackgroundOperationStopReason::CancellationRequested,
            )
            .expect_err("first child transaction fails");
        let logs = kernel.publication_logs();
        assert_eq!(logs.len(), 1);
        assert_eq!(logs[0].application_error, Some(first_error));
        assert_eq!(logs[0].context.trace_id(), context.trace_id());
        let diagnostic_error = ApplicationError::from_code(
            ErrorCode::InternalUnexpected,
            context.trace_id(),
            SafeContext::new(),
        )
        .expect("diagnostic error");
        for _ in 0..63 {
            crate::events::record_background_cleanup_failure(
                &context,
                &kernel.publication_diagnostics,
                diagnostic_error.clone(),
            );
        }
        assert_eq!(kernel.publication_logs().len(), 64);
        let state_changes_before_worker = state_changes.load(AtomicOrdering::SeqCst);

        let mut config = crate::background::BackgroundManagerConfig::default();
        config
            .capacities
            .insert(crate::operations::ResourceClass::PersistenceWrite, 0);
        let manager = crate::background::BackgroundOperationManager::new(
            kernel.unit_of_work_factory().clone(),
            Arc::clone(kernel.event_bus()),
            config,
        );
        let operation =
            super::OperationHandle::new(job_run_id, argus_application::OPERATION_TYPE_LIBRARY_SCAN);
        manager
            .register(
                &operation,
                Arc::new(handler),
                &[
                    crate::operations::ResourceClass::FilesystemRead,
                    crate::operations::ResourceClass::PersistenceWrite,
                ],
            )
            .expect("register scan all worker");
        kernel
            .unit_of_work_factory()
            .clone()
            .execute(&context, move |mut scope| {
                scope.job_runs().request_cancellation(job_run_id)?;
                scope.commit()
            })
            .expect("persist cancellation");
        manager.notify_cancellation(job_run_id);
        manager.wait_until_idle();
        assert_eq!(
            state_changes.load(AtomicOrdering::SeqCst),
            state_changes_before_worker + 1
        );
        assert_eq!(kernel.publication_logs().len(), 64);

        let detail = kernel
            .get_job_with_context(&context, job_run_id)
            .expect("parent detail");
        assert_eq!(detail.job().state(), JobRunState::Cancelled);
        let operation = match detail.operation_detail() {
            argus_application::OperationDetail::LibraryScan(operation) => operation,
            _ => panic!("expected scan all detail"),
        };
        assert_eq!(
            operation
                .scan_runs()
                .iter()
                .find(|scan| scan.scan_run_id() == first_plan.scan_run_id())
                .expect("first child")
                .status(),
            argus_application::ScanRunStatus::Running
        );
        assert_eq!(
            operation
                .scan_runs()
                .iter()
                .find(|scan| scan.scan_run_id() == second_plan.scan_run_id())
                .expect("second child")
                .status(),
            argus_application::ScanRunStatus::Cancelled
        );
        assert_eq!(
            operation
                .scan_runs()
                .iter()
                .find(|scan| scan.scan_run_id() == terminal_plan.scan_run_id())
                .expect("terminal child")
                .status(),
            argus_application::ScanRunStatus::Complete
        );
        let ownership = kernel
            .unit_of_work_factory()
            .clone()
            .execute(&context, move |mut scope| {
                let first = scope
                    .scan_runs()
                    .find_active_ownership(first_plan.library_root_id())?;
                let second = scope
                    .scan_runs()
                    .find_active_ownership(second_plan.library_root_id())?;
                Ok::<_, argus_application::ApplicationPortError>((first, second))
            })
            .expect("read child ownership");
        assert!(ownership.0.is_some(), "failed child retains its root");
        assert!(ownership.1.is_none(), "later child releases its root");
        kernel.shutdown().expect("shutdown");
    }

    #[test]
    fn scan_all_cleanup_returns_first_error_after_attempting_every_child() {
        let context = fixed_context(117);
        let first_error = ApplicationError::from_code(
            ErrorCode::InternalUnexpected,
            context.trace_id(),
            SafeContext::new(),
        )
        .expect("first cleanup error");
        let later_error = ApplicationError::from_code(
            ErrorCode::PersistenceDatabaseLocked,
            context.trace_id(),
            SafeContext::new(),
        )
        .expect("later cleanup error");
        let mut attempted = Vec::new();

        let result = super::attempt_all_child_cleanups([0, 1, 2], |child| {
            attempted.push(child);
            match child {
                0 => Err(first_error.clone()),
                1 => Err(later_error.clone()),
                _ => Ok(()),
            }
        });

        assert_eq!(attempted, [0, 1, 2]);
        assert_eq!(result, Err(first_error));
    }

    #[test]
    #[cfg(feature = "test-support")]
    fn scan_all_manager_continues_cleanup_when_diagnostics_are_full() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let data_directory = directory.path().join("manager-data");
        let state_changes = Arc::new(AtomicUsize::new(0));
        let event_bus = crate::events::EventBus::new(
            Vec::new(),
            Vec::new(),
            vec![Box::new(CountingJobsSubscriber(Arc::clone(&state_changes)))],
            Vec::new(),
        );
        let kernel = crate::bootstrap_kernel_with_event_bus(
            KernelBootstrapOptions::with_data_directory(&data_directory),
            event_bus,
        )
        .expect("kernel");
        let first_path = directory.path().join("manager-first");
        let later_path = directory.path().join("manager-later");
        fs::create_dir_all(&first_path).expect("first root");
        fs::create_dir_all(&later_path).expect("later root");
        let context = fixed_context(118);
        for path in [&first_path, &later_path] {
            kernel
                .add_local_library_root_with_context(
                    &context,
                    crate::test_support::local_filesystem_root_selection(path),
                    Arc::new(|| false),
                )
                .expect("add root");
        }
        let admission = kernel
            .start_library_scan_all_with_context(
                &context,
                LibraryScanAllRequestIdentity::try_from("manager-full-diagnostics-test")
                    .expect("request identity"),
                Arc::new(|| false),
            )
            .expect("admission");
        let admitted = admission.admitted_job().expect("admitted job");
        let first_plan = admitted.plans()[0].clone();
        let later_plan = admitted.plans()[1].clone();
        let job_run_id = admitted.job_run_id();
        let root_id = first_plan.library_root_id();
        let trigger = format!(
            "CREATE TRIGGER reject_manager_first_cleanup BEFORE UPDATE OF last_scan_status ON library_root
             WHEN OLD.library_root_id = '{}'
             BEGIN SELECT RAISE(ABORT, 'synthetic manager cleanup failure'); END;",
            root_id
        );
        let executor = argus_infrastructure::sqlite::SqliteDatabaseExecutor::open(
            data_directory.join("argus.sqlite3"),
        )
        .expect("open test executor");
        executor
            .execute(&context, move |mut scope| {
                scope.execute_batch_for_tests(&trigger)?;
                scope.commit()
            })
            .expect("install first child fault");
        executor.shutdown().expect("close test executor");

        let diagnostic_error = ApplicationError::from_code(
            ErrorCode::InternalUnexpected,
            context.trace_id(),
            SafeContext::new(),
        )
        .expect("diagnostic error");
        for _ in 0..64 {
            crate::events::record_background_cleanup_failure(
                &context,
                &kernel.publication_diagnostics,
                diagnostic_error.clone(),
            );
        }
        assert_eq!(kernel.publication_logs().len(), 64);

        let handler = super::LibraryScanAllOperationHandler::new(
            vec![first_plan.clone(), later_plan.clone()],
            kernel.unit_of_work_factory().clone(),
            crate::events::EventBusSink::new(kernel.event_bus().clone()),
            kernel.local_filesystem_provider().clone(),
            100,
            0,
            Arc::clone(&kernel.publication_diagnostics),
        );
        let mut config = crate::background::BackgroundManagerConfig::default();
        config
            .capacities
            .insert(crate::operations::ResourceClass::PersistenceWrite, 0);
        let manager = crate::background::BackgroundOperationManager::new(
            kernel.unit_of_work_factory().clone(),
            Arc::clone(kernel.event_bus()),
            config,
        );
        let operation =
            super::OperationHandle::new(job_run_id, argus_application::OPERATION_TYPE_LIBRARY_SCAN);
        manager
            .register(
                &operation,
                Arc::new(handler),
                &[
                    crate::operations::ResourceClass::FilesystemRead,
                    crate::operations::ResourceClass::PersistenceWrite,
                ],
            )
            .expect("register scan all worker");
        kernel
            .unit_of_work_factory()
            .clone()
            .execute(&context, move |mut scope| {
                scope.job_runs().request_cancellation(job_run_id)?;
                scope.commit()
            })
            .expect("persist cancellation");
        let prior_notifications = state_changes.load(AtomicOrdering::SeqCst);
        manager.notify_cancellation(job_run_id);
        manager.wait_until_idle();
        assert_eq!(
            state_changes.load(AtomicOrdering::SeqCst),
            prior_notifications + 1
        );
        assert_eq!(kernel.publication_logs().len(), 64);
        let detail = kernel
            .get_job_with_context(&context, job_run_id)
            .expect("parent detail");
        assert_eq!(detail.job().state(), JobRunState::Cancelled);
        let operation = match detail.operation_detail() {
            argus_application::OperationDetail::LibraryScan(operation) => operation,
            _ => panic!("expected scan all detail"),
        };
        assert_eq!(
            operation
                .scan_runs()
                .iter()
                .find(|scan| scan.scan_run_id() == first_plan.scan_run_id())
                .expect("first child")
                .status(),
            argus_application::ScanRunStatus::Running
        );
        assert_eq!(
            operation
                .scan_runs()
                .iter()
                .find(|scan| scan.scan_run_id() == later_plan.scan_run_id())
                .expect("later child")
                .status(),
            argus_application::ScanRunStatus::Cancelled
        );
        let ownership = kernel
            .unit_of_work_factory()
            .clone()
            .execute(&context, move |mut scope| {
                let first = scope
                    .scan_runs()
                    .find_active_ownership(first_plan.library_root_id())?;
                let later = scope
                    .scan_runs()
                    .find_active_ownership(later_plan.library_root_id())?;
                Ok::<_, argus_application::ApplicationPortError>((first, later))
            })
            .expect("read child ownership");
        assert!(ownership.0.is_some(), "failed child retains its root");
        assert!(ownership.1.is_none(), "manager releases later child root");
        kernel.shutdown().expect("shutdown");
    }

    struct FailingSettingsRead;

    impl SettingsReadPort for FailingSettingsRead {
        fn read(
            &self,
            context: &OperationContext,
        ) -> Result<argus_application::AppearanceSettings, ApplicationError> {
            if context.operation().as_str() == "settings_integrity" {
                return Ok(argus_application::AppearanceSettings::new(
                    argus_application::ThemeMode::System,
                ));
            }
            Err(ApplicationError::from_code(
                ErrorCode::RuntimeNotReady,
                TraceId::try_from(9_u128).expect("trace"),
                SafeContext::new(),
            )
            .expect("error"))
        }
    }

    #[test]
    fn settings_admission_uses_request_trace() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
            directory.path(),
        ));
        host.initialize().expect("startup");
        host.general_shutdown().expect("shutdown");
        let context = fixed_context(11);

        let error = host
            .get_appearance_settings_with_context(&context)
            .expect_err("admission closed");
        assert_eq!(error.trace_id, context.trace_id());
    }

    #[test]
    fn recovery_validation_uses_request_trace() {
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory("relative"));
        let failed = host.initialize().expect("failed startup");
        let context = fixed_context(12);

        let error = host
            .retry_startup_with_context(failed.runtime_instance_id(), &context)
            .expect_err("action not offered");
        assert_eq!(error.trace_id, context.trace_id());
    }

    #[test]
    fn open_data_directory_uses_request_trace() {
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory("relative"));
        let failed = host.initialize().expect("failed startup");
        let context = fixed_context(13);

        let error = host
            .open_startup_data_directory_with_context(failed.runtime_instance_id(), &context)
            .expect_err("action not offered");
        assert_eq!(error.trace_id, context.trace_id());
    }

    #[test]
    fn stale_recovery_uses_request_trace() {
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory("relative"));
        let _failed = host.initialize().expect("failed startup");
        let context = fixed_context(14);

        let error = host
            .reset_appearance_settings_with_context(RuntimeInstanceId::new(), &context)
            .expect_err("stale generation");
        assert_eq!(error.code.as_str(), "ARGUS.V1.RUNTIME.STALE_INSTANCE");
        assert_eq!(error.trace_id, context.trace_id());
    }

    #[test]
    fn shutdown_failure_uses_request_trace() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
            directory.path(),
        ));
        host.poison_top_level_tracker_for_tests();
        let context = fixed_context(15);

        let error = host
            .general_shutdown_bounded_with_context(Duration::from_millis(50), None, &context)
            .expect_err("poisoned tracker");
        assert_eq!(error.trace_id, context.trace_id());
    }

    struct BlockingObserver {
        block_phase: StartupPhase,
        entered: mpsc::Sender<()>,
        release: mpsc::Receiver<()>,
    }

    impl StartupPhaseObserver for BlockingObserver {
        fn phase_started(&self, phase: StartupPhase) {
            if phase == self.block_phase {
                let _ = self.entered.send(());
                let _ = self.release.recv();
            }
        }
    }

    #[test]
    fn shutdown_coordinates_inflight_startup_and_prevents_resurrection() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let host = Arc::new(ApplicationHost::new(
            KernelBootstrapOptions::with_data_directory(directory.path()),
        ));
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let observer = BlockingObserver {
            block_phase: StartupPhase::PersistenceInitialization,
            entered: entered_tx,
            release: release_rx,
        };
        let startup_host = Arc::clone(&host);
        let startup = thread::spawn(move || startup_host.initialize_for_tests(&observer));

        entered_rx.recv().expect("startup reached blocked phase");
        host.general_shutdown_bounded(Duration::from_millis(50), None)
            .expect("bounded shutdown");
        assert!(host.shutdown_was_incomplete());
        assert!(matches!(host.current_state(), RuntimeState::Stopped { .. }));

        release_tx.send(()).expect("release startup");
        let late = startup.join().expect("startup thread");
        assert!(late.is_ok(), "late result is still returned to caller");
        assert!(matches!(host.current_state(), RuntimeState::Stopped { .. }));
    }

    #[test]
    fn cooperative_shutdown_waits_for_startup_completion() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let host = Arc::new(ApplicationHost::new(
            KernelBootstrapOptions::with_data_directory(directory.path()),
        ));
        let (entered_tx, entered_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel();
        let observer = BlockingObserver {
            block_phase: StartupPhase::PersistenceInitialization,
            entered: entered_tx,
            release: release_rx,
        };
        let startup_host = Arc::clone(&host);
        let startup = thread::spawn(move || startup_host.initialize_for_tests(&observer));
        entered_rx.recv().expect("startup reached blocked phase");

        let (shutdown_started_tx, shutdown_started_rx) = mpsc::channel();
        let shutdown_host = Arc::clone(&host);
        let shutdown = thread::spawn(move || {
            shutdown_started_tx.send(()).expect("started");
            shutdown_host
                .general_shutdown_bounded(Duration::from_secs(5), None)
                .expect("cooperative shutdown")
        });
        shutdown_started_rx.recv().expect("shutdown started");
        release_tx.send(()).expect("release startup");

        let _ = startup.join().expect("startup thread");
        shutdown.join().expect("shutdown thread");
        assert!(!host.shutdown_was_incomplete());
        assert!(!host.startup_active_for_tests());
        assert!(matches!(host.current_state(), RuntimeState::Stopped { .. }));
    }

    #[test]
    fn technical_details_report_data_directory_availability() {
        let context = fixed_context(16);
        let error = ApplicationError::from_code(
            ErrorCode::ConfigurationInvalid,
            context.trace_id(),
            SafeContext::new(),
        )
        .expect("error");
        let mut failure = StartupFailure {
            phase: StartupPhase::EnvironmentInitialization,
            error,
            recovery_actions: vec![],
            diagnostics_available: true,
            data_directory_available: false,
        };
        let unavailable = super::technical_details_text(RuntimeInstanceId::new(), &failure, false);
        assert!(unavailable.contains("data_directory_available=false"));
        failure.data_directory_available = true;
        let available = super::technical_details_text(RuntimeInstanceId::new(), &failure, true);
        assert!(available.contains("data_directory_available=true"));
    }

    #[test]
    fn retry_does_not_start_runtime_b_after_failed_kernel_shutdown() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
            directory.path(),
        ));
        let id = host.install_failing_shutdown_generation_for_tests();
        let context = fixed_context(17);

        let error = host
            .retry_startup_with_context(id, &context)
            .expect_err("failed kernel shutdown");
        assert_eq!(error.code.as_str(), "ARGUS.V1.INTERNAL.UNEXPECTED");
        assert_eq!(error.trace_id, context.trace_id());
        assert_eq!(host.current_state().runtime_instance_id(), id);
    }

    #[test]
    fn exit_after_failed_kernel_shutdown_reports_bounded_failure_and_stays_stopped() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let host = ApplicationHost::new(KernelBootstrapOptions::with_data_directory(
            directory.path(),
        ));
        let id = host.install_failing_shutdown_generation_for_tests();
        let context = fixed_context(18);

        let error = host
            .exit_failed_runtime_with_context(id, &context)
            .expect_err("kernel shutdown failure must be reported");
        assert_eq!(error.code.as_str(), "ARGUS.V1.INTERNAL.UNEXPECTED");
        assert_eq!(error.trace_id, context.trace_id());
        assert!(matches!(host.current_state(), RuntimeState::Stopped { .. }));
    }

    #[test]
    fn recovery_retirement_events_use_injected_sink() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let sink = std::sync::Arc::new(InProcessNotificationSink::new());
        let host = ApplicationHost::with_notification_sink(
            KernelBootstrapOptions::with_data_directory(directory.path()),
            std::sync::Arc::clone(&sink) as std::sync::Arc<dyn crate::RuntimeNotificationSink>,
        );
        let failed = host
            .initialize_with_settings_read_for_tests(Box::new(FailingSettingsRead))
            .expect("failed startup");
        assert!(matches!(failed, RuntimeState::StartupFailed { .. }));
        let subscription = host.subscribe_events().expect("subscription");

        host.exit_failed_runtime(failed.runtime_instance_id())
            .expect("exit");

        let mut transitions = Vec::new();
        while let Ok(Some(event)) = subscription.try_recv() {
            if let RuntimeEventPayload::RuntimeStateChanged { lifecycle } = event.payload {
                transitions.push(lifecycle);
            }
        }
        assert_eq!(
            transitions,
            vec![RuntimeLifecycle::ShuttingDown, RuntimeLifecycle::Stopped,]
        );
    }
}
