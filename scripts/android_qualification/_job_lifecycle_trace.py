"""In-memory, source-specific qualification trace for inactive successor gates."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import time
from typing import Callable

from . import admission, evidence
from . import _job_lifecycle_contract as contract
from . import _job_lifecycle_oracle as lifecycle_oracle
from . import _observer_successor as observer
from .manifest import OperationAuthorization, SessionAuthorization


_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_PASS = evidence.AssertionOutcome.PASSED
_BLOCKED = evidence.AssertionOutcome.BLOCKED
_FAILED = evidence.AssertionOutcome.FAILED
_NOT_RUN = evidence.AssertionOutcome.NOT_RUN


def _recovery_state_from_product(value: str) -> contract.RecoveryState | None:
    """Map Observer job states to the lifecycle contract's recovery states."""
    normalized = value.lower()
    if normalized in {"queued", "preparing", "running"}:
        return contract.RecoveryState.ACTIVE
    return next(
        (state for state in contract.RecoveryState if state.value == normalized),
        None,
    )


# Independent source letters copied from the source column in Android lifecycle
# §11.7. H assertions are checked for every row through the operation journal.
_SOURCE_REQUIREMENTS = {
    **dict(zip(
        (f"and-04-{index:02d}" for index in range(1, 32)),
        ("PO", "U", "U", "U", "PU", "U", "PU", "PU", "PU", "PU",
         "U", "PU", "U", "PU", "PU", "U", "PU", "O", "O", "UO",
         "UO", "U", "PU", "U", "PU", "U", "U", "PU", "U", "PU", "UO"),
        strict=True,
    )),
    **dict(zip(
        (f"and-05-{index:02d}" for index in range(1, 46)),
        ("PO", "U", "U", "U", "PU", "U", "P", "PU", "PU", "PU",
         "U", "PU", "U", "U", "PU", "U", "U", "PU", "PU", "PUO",
         "O", "O", "UO", "UO", "U", "U", "PU", "U", "PU", "U",
         "PU", "U", "PU", "PU", "PU", "PU", "P", "U", "PU", "U",
         "U", "PU", "U", "PU", "PUO"),
        strict=True,
    )),
}
_MEMBERSHIP_OPERATIONS = frozenset({
    "and-04-01", "and-04-17", "and-05-01", "and-05-12",
    "and-05-29", "and-05-39",
})
_HISTORY_OPERATIONS = frozenset({
    "and-04-05", "and-05-05", "and-05-31",
})
_PROGRESS_OPERATIONS = frozenset({
    "and-04-09", "and-04-10", "and-05-09", "and-05-10",
})
_RELATION_OPERATIONS = frozenset({
    "and-04-15", "and-04-23", "and-04-25", "and-04-28", "and-04-30",
    "and-05-15", "and-05-18", "and-05-19", "and-05-20", "and-05-27",
    "and-05-33", "and-05-34", "and-05-35", "and-05-36", "and-05-37",
    "and-05-42", "and-05-44", "and-05-45",
})
# Refresh-start P receipts describe the dispatched result; terminal P receipts
# must follow the matching terminal UI observation within the same operation window.
_POST_EFFECT_PRODUCT_OPERATIONS = frozenset({"and-04-07", "and-05-07"})
_POST_EFFECT_SOURCE_CORRELATIONS = {
    "and-04-07": "and-04-08",
    "and-05-07": "and-05-08",
}
# Operation 35 reads its own GetJob evidence after fresh UI detail. Operation 44
# reuses the independently acquired product observation from operation 37.
_PRODUCT_SOURCE_CORRELATIONS = {
    "and-05-44": "and-05-37",
}
_UI_FIRST_PRODUCT_OPERATIONS = frozenset({"and-05-35"})
_PROGRESS_UI_OPERATIONS = frozenset({
    "and-04-09", "and-04-10", "and-05-09", "and-05-10",
})


def _refresh_progress_ui_sha256(
    observation: contract.RefreshProgressFacts,
) -> str | None:
    """Hash the closed progress facts in a deterministic, bounded encoding."""
    values = (
        observation.phase,
        observation.completed_units,
        observation.total_units,
        observation.status_key,
        observation.issue_count,
        observation.parent_run_ref,
    )
    encoded = bytearray(b"ArgusRefreshProgressUIV1\0")
    for value in values:
        if type(value) is str:
            part = value.encode("utf-8")
            if len(part) > 256:
                return None
        elif type(value) is int:
            part = str(value).encode("ascii")
            if len(part) > 20:
                return None
        else:
            return None
        encoded.extend(len(part).to_bytes(4, "big"))
        encoded.extend(part)
    return hashlib.sha256(encoded).hexdigest()


def _ui_capture_attempt_id(
    operation_id: str,
    source_ref: str,
    source_sha256: str,
    observation: object,
) -> str:
    if (
        operation_id in _POLLING_DETAIL_OPERATIONS
        and type(observation) is contract.RefreshDetailObservation
    ):
        value = (
            b"ArgusTerminalUiCaptureV1\0"
            + source_ref.encode("utf-8")
            + b"\0"
            + source_sha256.encode("ascii")
        )
        return hashlib.sha256(value).hexdigest()
    return source_ref
_TERMINAL_PRODUCT_OPERATIONS = frozenset({"and-05-45"})
_POLLING_DETAIL_OPERATIONS = frozenset({"and-04-25", "and-05-45"})
_OS_ARTIFACT_OPERATIONS = frozenset({"and-04-01", "and-05-01"})
_OS_PROCESS_STATES = {
    "and-04-18": contract.ProcessState.PRESENT,
    "and-04-19": contract.ProcessState.PRESENT,
    "and-04-20": contract.ProcessState.PRESENT,
    "and-04-21": contract.ProcessState.PRESENT,
    "and-04-31": contract.ProcessState.PRESENT,
    "and-05-20": contract.ProcessState.PRESENT,
    "and-05-21": contract.ProcessState.PRESENT,
    "and-05-22": contract.ProcessState.ABSENT,
    "and-05-23": contract.ProcessState.ABSENT,
    "and-05-24": contract.ProcessState.PRESENT,
    "and-05-45": contract.ProcessState.PRESENT,
}
_OS_PROCESS_EVENT_COUNTS = {
    "and-04-31": 2,
    "and-05-45": 2,
}
_UI_ACTION_ROUTES = {
    "navigate_library": "library",
    "navigate_jobs": "jobs",
    "navigate_sources": "sources",
    "open_refresh_detail": "refresh_detail",
    "open_scan_root": "scan_root",
    "open_scan_job_detail": "scan_run_detail",
    "open_retry_successor_detail": "refresh_detail",
    "start_library_refresh": "library",
    "retry_library_refresh": "library",
}
_UI_ACTION_FOR_OPERATION = {
    "and-04-02": "navigate_library", "and-04-04": "navigate_jobs",
    "and-04-06": "navigate_library", "and-04-07": "start_library_refresh",
    "and-04-11": "navigate_jobs", "and-04-13": "open_refresh_detail",
    "and-04-16": "navigate_library", "and-04-24": "open_refresh_detail",
    "and-04-22": "navigate_jobs",
    "and-04-26": "navigate_sources", "and-04-27": "open_scan_root",
    "and-04-29": "open_scan_job_detail",
    "and-05-02": "navigate_library", "and-05-04": "navigate_jobs",
    "and-05-06": "navigate_library", "and-05-11": "navigate_library",
    "and-05-13": "navigate_sources", "and-05-14": "open_scan_root",
    "and-05-16": "navigate_jobs", "and-05-17": "open_refresh_detail",
    "and-05-25": "navigate_sources", "and-05-26": "open_scan_root",
    "and-05-28": "navigate_library", "and-05-30": "navigate_jobs",
    "and-05-32": "open_refresh_detail", "and-05-35": "retry_library_refresh",
    "and-05-38": "navigate_library", "and-05-40": "navigate_sources",
    "and-05-41": "open_scan_root", "and-05-43": "navigate_jobs",
    "and-05-44": "open_retry_successor_detail",
}
_IDENTITY_OPERATIONS = frozenset({"and-05-35", "and-05-36", "and-05-37"})
_EXTRA_UI_DETAIL_OPERATIONS = frozenset({"and-05-37"})
_UI_OBSERVATION_TYPES = {
    "and-04-03": (contract.LibrarySurfaceObservation,),
    "and-04-05": (contract.JobsSurfaceObservation,),
    "and-04-07": (),
    "and-04-08": (contract.JobsSurfaceObservation,),
    "and-04-09": (contract.RefreshProgressFacts,),
    "and-04-10": (contract.RefreshProgressFacts,),
    "and-04-12": (contract.JobsSurfaceObservation,),
    "and-04-14": (contract.RefreshDetailObservation,),
    "and-04-15": (contract.RefreshDetailObservation,),
    "and-04-17": (contract.LibrarySurfaceObservation,),
    "and-04-20": (contract.LibrarySurfaceObservation,),
    "and-04-21": (contract.LibrarySurfaceObservation,),
    "and-04-23": (contract.JobsSurfaceObservation,),
    "and-04-25": (contract.RefreshDetailObservation,),
    "and-04-28": (contract.ScanRootObservation,),
    "and-04-30": (contract.ScanRunObservation,),
    "and-04-31": (contract.LibrarySurfaceObservation,),
    "and-05-03": (contract.LibrarySurfaceObservation,),
    "and-05-05": (contract.JobsSurfaceObservation,),
    "and-05-08": (contract.JobsSurfaceObservation,),
    "and-05-09": (contract.RefreshProgressFacts,),
    "and-05-10": (contract.RefreshProgressFacts,),
    "and-05-12": (contract.LibrarySurfaceObservation,),
    "and-05-15": (contract.ScanRootObservation,),
    "and-05-18": (contract.RefreshDetailObservation,),
    "and-05-19": (contract.RefreshDetailObservation,),
    "and-05-20": (contract.ScanRootObservation, contract.RefreshDetailObservation),
    "and-05-23": (contract.LibrarySurfaceObservation,),
    "and-05-24": (contract.LibrarySurfaceObservation,),
    "and-05-27": (contract.ScanRootObservation,),
    "and-05-29": (contract.LibrarySurfaceObservation,),
    "and-05-31": (contract.JobsSurfaceObservation,),
    "and-05-33": (contract.RefreshDetailObservation,),
    "and-05-34": (contract.RefreshDetailObservation,),
    "and-05-35": (contract.RefreshDetailObservation,),
    "and-05-36": (contract.RefreshDetailObservation,),
    "and-05-37": (contract.RefreshDetailObservation,),
    "and-05-39": (contract.LibrarySurfaceObservation,),
    "and-05-42": (contract.ScanRootObservation,),
    "and-05-45": (contract.RefreshDetailObservation,),
}


@dataclass(frozen=True)
class ProductEvidenceEvent:
    """One parser-sealed P observation bound to its exact exchange attempt."""

    session_id: str
    observer_session_id: str
    authorization_sha256: str
    artifact_sha256: str
    operation_id: str
    attempt_id: str
    request_id: str
    connection_id: str
    source_ref: str
    source_sha256: str
    host_received_monotonic_ns: int
    observation: object


@dataclass(frozen=True)
class UiActionObservation:
    """One UI action receipt with its independently observed destination."""

    session_id: str
    authorization_sha256: str
    artifact_sha256: str
    operation_id: str
    action: str
    selected_route: str
    target_ref: str | None
    result_ref: str | None
    capture_ref: str
    observer_ref: str

    def digest(self) -> str:
        return hashlib.sha256(repr((
            self.session_id,
            self.authorization_sha256,
            self.artifact_sha256,
            self.operation_id,
            self.action,
            self.selected_route,
            self.target_ref,
            self.result_ref,
            self.capture_ref,
            self.observer_ref,
        )).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OperatingSystemArtifactObservation:
    """Installed package identity read independently from the process state."""

    session_id: str
    authorization_sha256: str
    artifact_sha256: str
    operation_id: str
    package_name: str
    version_code: int
    base_apk_sha256: str
    split_apk_sha256s: tuple[str, ...]
    certificate_sha256: str
    signature_verified: bool
    source_ref: str

    def digest(self) -> str:
        return hashlib.sha256(repr((
            self.session_id,
            self.authorization_sha256,
            self.artifact_sha256,
            self.operation_id,
            self.package_name,
            self.version_code,
            self.base_apk_sha256,
            self.split_apk_sha256s,
            self.certificate_sha256,
            self.signature_verified,
            self.source_ref,
        )).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OperatingSystemArtifactEvent:
    """One bounded O artifact observation received inside its operation window."""

    session_id: str
    authorization_sha256: str
    artifact_sha256: str
    operation_id: str
    attempt_id: str
    source_ref: str
    source_sha256: str
    host_received_monotonic_ns: int
    observation: OperatingSystemArtifactObservation


@dataclass(frozen=True)
class ProductIdentityEvent:
    """One typed parent and ScanRun identity from the product observer."""

    session_id: str
    authorization_sha256: str
    artifact_sha256: str
    operation_id: str
    attempt_id: str
    source_ref: str
    source_sha256: str
    host_received_monotonic_ns: int
    observation: contract.JobIdentityObservation


@dataclass(frozen=True)
class UserInterfaceEvidenceEvent:
    """One typed UI observation returned by the qualification transport."""

    session_id: str
    authorization_sha256: str
    artifact_sha256: str
    operation_id: str
    attempt_id: str
    source_ref: str
    source_sha256: str
    host_received_monotonic_ns: int
    observation: object


@dataclass(frozen=True)
class OperatingSystemProcessEvent:
    """One independent process and foreground observation."""

    session_id: str
    authorization_sha256: str
    artifact_sha256: str
    operation_id: str
    attempt_id: str
    source_ref: str
    source_sha256: str
    host_received_monotonic_ns: int
    observation: contract.ProcessAndForegroundObservation


@dataclass(frozen=True)
class HostAssertionEvent:
    """One assertion that the append-only execution writer accepted."""

    session_id: str
    authorization_sha256: str
    artifact_sha256: str
    operation_id: str
    assertion_key: str
    attempt_id: str
    request_id: str
    outcome: evidence.AssertionOutcome
    occurred_at_utc: str | None
    host_monotonic_ns: int


@dataclass(frozen=True)
class InactiveQualificationResult:
    """Actual grouped classifications reduced from one lifecycle execution."""

    scenario_id: str
    session_id: str
    authorization_sha256: str
    artifact_sha256: str
    execution_manifest_sha256: str | None
    g3: lifecycle_oracle.OracleResult
    g4: lifecycle_oracle.OracleResult
    g5: lifecycle_oracle.OracleResult
    terminal_observation: lifecycle_oracle.OracleResult
    retry_success: lifecycle_oracle.OracleResult


@dataclass(frozen=True)
class InactiveQualificationPairResult:
    """Independent scenario results bound to one release artifact."""

    artifact_sha256: str | None
    and_04_g3: lifecycle_oracle.OracleResult
    and_04_g4: lifecycle_oracle.OracleResult
    and_05_g3: lifecycle_oracle.OracleResult
    and_05_g5: lifecycle_oracle.OracleResult
    terminal_observation: lifecycle_oracle.OracleResult
    retry_success: lifecycle_oracle.OracleResult


class InactiveQualificationTrace:
    """Correlate independent P/U/O/H observations with actual executor writes."""

    def __init__(
        self,
        *,
        observer_authorization: observer.ObserverAuthorizedSession | None = None,
        product_observation_provider: Callable[
            [OperationAuthorization], tuple[object, ...]
        ] | None = None,
        ui_action_observation_provider: Callable[
            [OperationAuthorization, str, str | None], UiActionObservation | None
        ] | None = None,
        os_artifact_observation_provider: Callable[
            [OperationAuthorization], OperatingSystemArtifactObservation | None
        ] | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._observer_authorization = observer_authorization
        self._product_observation_provider = product_observation_provider
        self._ui_action_observation_provider = ui_action_observation_provider
        self._os_artifact_observation_provider = os_artifact_observation_provider
        self._monotonic_ns = monotonic_ns
        self._bound = False
        self._context: tuple[str, str, str, str, str] | None = None
        self._operation_ids: tuple[str, ...] = ()
        self._host_authorization: SessionAuthorization | None = None
        self._baseline: contract.JobLifecycleBaselineObservation | None = None
        self._binding_error = ""
        self._ui_events: list[UserInterfaceEvidenceEvent] = []
        self._product_identity_events: list[ProductIdentityEvent] = []
        self._os_process_events: list[OperatingSystemProcessEvent] = []
        self._host_events: list[HostAssertionEvent] = []
        self._oracle_results: list[tuple[str, lifecycle_oracle.OracleResult]] = []
        self._append_integrity = True
        self._manifest_verified = False
        self._manifest_sha256: str | None = None
        self._g3_gate_result: lifecycle_oracle.OracleResult | None = None
        self._g3_checked = False
        self._product_events: list[ProductEvidenceEvent] = []
        self._os_artifact_events: list[OperatingSystemArtifactEvent] = []
        self._operation_windows: dict[str, tuple[int, int]] = {}
        self._active_operation_id: str | None = None
        self._product_acquisition_errors: dict[str, str] = {}
        self._product_acquisition_attempted: set[str] = set()
        self._os_artifact_acquisition_attempted: set[str] = set()
        self._verified_terminal_identity_failures: dict[str, str] = {}

    @property
    def product_events(self) -> tuple[ProductEvidenceEvent, ...]:
        return tuple(self._product_events)

    @property
    def ui_events(self) -> tuple[UserInterfaceEvidenceEvent, ...]:
        return tuple(self._ui_events)

    @property
    def os_process_events(self) -> tuple[OperatingSystemProcessEvent, ...]:
        return tuple(self._os_process_events)

    @property
    def os_artifact_events(self) -> tuple[OperatingSystemArtifactEvent, ...]:
        return tuple(self._os_artifact_events)

    @property
    def product_identity_events(self) -> tuple[ProductIdentityEvent, ...]:
        return tuple(self._product_identity_events)

    @property
    def host_events(self) -> tuple[HostAssertionEvent, ...]:
        return tuple(self._host_events)

    def bind_session(
        self,
        *,
        scenario_id: str,
        session_id: str,
        authorization_sha256: str,
        artifact_sha256: str,
        plan_sha256: str,
        operation_ids: tuple[str, ...],
        host_authorization: object,
        observer_authorization: object,
        baseline: contract.JobLifecycleBaselineObservation | None = None,
    ) -> None:
        """Bind the trace to one loaded host session and its approved P grants."""
        if (
            self._bound
            or scenario_id not in {
                contract.JOB_LIFECYCLE_SCENARIO_AND_04,
                contract.JOB_LIFECYCLE_SCENARIO_AND_05,
            }
            or type(session_id) is not str
            or not session_id
            or _HEX64.fullmatch(authorization_sha256) is None
            or _HEX64.fullmatch(artifact_sha256) is None
            or _HEX64.fullmatch(plan_sha256) is None
            or type(host_authorization) is not SessionAuthorization
            or type(operation_ids) is not tuple
            or len(operation_ids) != len(contract.JOB_LIFECYCLE_OPERATIONS[scenario_id])
        ):
            self._binding_error = "inactive_trace_session_binding_invalid"
            return
        self._bound = True
        self._context = (
            scenario_id,
            session_id,
            authorization_sha256,
            artifact_sha256,
            plan_sha256,
        )
        self._operation_ids = operation_ids
        self._host_authorization = host_authorization
        self._baseline = baseline
        if (
            getattr(host_authorization, "canonical_sha256", None) != authorization_sha256
            or getattr(host_authorization, "apk_sha256", None) != artifact_sha256
            or getattr(host_authorization, "plan_sha256", None) != plan_sha256
        ):
            self._binding_error = "inactive_trace_host_authorization_mismatch"
            return
        if observer_authorization is not None:
            if (
                type(observer_authorization) is not observer.ObserverAuthorizedSession
                or observer_authorization._seal
                is not observer._OBSERVER_AUTHORIZATION_SEAL
                or observer_authorization.authorization is not host_authorization
                or observer_authorization.authorization.canonical_sha256
                != authorization_sha256
                or observer_authorization.extension.session_authorization_sha256
                != authorization_sha256
            ):
                self._binding_error = "inactive_trace_product_authorization_mismatch"
                return
            self._observer_authorization = observer_authorization
        else:
            self._binding_error = "inactive_trace_product_authorization_missing"
            return

        if any(
            len({getattr(event, field) for event in self._product_events})
            != len(self._product_events)
            for field in ("attempt_id", "connection_id", "request_id")
        ):
            self._binding_error = "inactive_trace_product_attempt_ambiguous"

    def begin_operation(
        self,
        operation: OperationAuthorization,
        *,
        timeout_seconds: int,
    ) -> None:
        """Acquire this operation's P observations inside its host time window."""
        if (
            not self._bound
            or self._context is None
            or type(operation) is not OperationAuthorization
            or operation.operation_id not in self._operation_ids
            or type(timeout_seconds) is not int
            or timeout_seconds <= 0
        ):
            return
        started_ns = self._monotonic_ns()
        deadline_ns = started_ns + timeout_seconds * 1_000_000_000
        self._operation_windows[operation.operation_id] = (started_ns, deadline_ns)
        self._active_operation_id = operation.operation_id
        if self._operation_grant_matches(operation):
            if (
                operation.operation_id not in _POST_EFFECT_PRODUCT_OPERATIONS
                and operation.operation_id not in _POLLING_DETAIL_OPERATIONS
                and operation.operation_id not in _UI_FIRST_PRODUCT_OPERATIONS
            ):
                self.acquire_product_observations(operation)
            if operation.operation_id in _OS_ARTIFACT_OPERATIONS:
                self.acquire_os_artifact_observation(operation)

    def _operation_grant_matches(
        self, operation: OperationAuthorization
    ) -> bool:
        if (
            not self._bound
            or self._host_authorization is None
            or type(operation) is not OperationAuthorization
            or operation.operation_id not in self._operation_ids
        ):
            return False
        index = self._operation_ids.index(operation.operation_id)
        return self._host_authorization.operations[index] == operation

    def _retry_target_authorized(self, operation: OperationAuthorization) -> bool:
        """Check the GetJob target against the captured parent before calling the provider."""
        if not self._operation_grant_matches(operation) or self._observer_authorization is None:
            return False
        grants = [
            grant for grant in self._observer_authorization.extension.attempt_grants
            if grant.operation_id == operation.operation_id
        ]
        original = self._product_identity_for("and-05-19")
        captured = self._p_for(observer.ObserverJobDetailObservation, "and-05-19")
        current = self._product_identity_for(operation.operation_id)
        detail = self._ui_for(operation.operation_id, contract.RefreshDetailObservation)
        return bool(
            len(grants) == 1
            and original is not None and original.scan_relationships_complete()
            and captured is not None and self._product_source_complete("and-05-19")
            and current is not None and detail is not None and detail.established()
            and grants[0].authorized_job_run_id == captured.job_run_id == original.parent_run_ref
            == current.parent_run_ref == detail.parent_run_ref
        )

    def acquire_product_observations(
        self, operation: OperationAuthorization
    ) -> None:
        """Acquire parser-sealed P facts at the operation's evidence boundary."""
        operation_id = operation.operation_id
        if (
            operation_id in self._product_acquisition_attempted
            or operation_id in _PRODUCT_SOURCE_CORRELATIONS
            or self._product_observation_provider is None
        ):
            return
        self._product_acquisition_attempted.add(operation_id)
        if operation_id == "and-05-35" and not self._retry_target_authorized(operation):
            self._product_acquisition_errors[operation_id] = "retry_target_unbound"
            return
        provider = self._product_observation_provider
        try:
            observations = provider(operation)
        except Exception:
            self._product_acquisition_errors[operation.operation_id] = (
                "product_observation_provider_failed"
            )
            return
        if type(observations) is not tuple:
            self._product_acquisition_errors[operation.operation_id] = (
                "product_observation_batch_malformed"
            )
            return
        for observation in observations:
            received_ns = self._monotonic_ns()
            event = self._make_product_event(
                observation,
                expected_operation_id=operation.operation_id,
                host_received_monotonic_ns=received_ns,
            )
            if event is None:
                self._product_acquisition_errors[operation.operation_id] = (
                    "product_observation_provenance_invalid"
                )
                continue
            if any(
                prior.attempt_id == event.attempt_id
                or prior.connection_id == event.connection_id
                or prior.request_id == event.request_id
                for prior in self._product_events
            ):
                self._product_acquisition_errors[operation.operation_id] = (
                    "product_observation_attempt_ambiguous"
                )
                continue
            self._product_events.append(event)

    def acquire_os_artifact_observation(
        self, operation: OperationAuthorization
    ) -> None:
        """Acquire the installed package identity from an independent O reader."""
        operation_id = operation.operation_id
        if (
            operation_id in self._os_artifact_acquisition_attempted
            or self._os_artifact_observation_provider is None
        ):
            return
        self._os_artifact_acquisition_attempted.add(operation_id)
        try:
            observation = self._os_artifact_observation_provider(operation)
        except Exception:
            return
        if type(observation) is not OperatingSystemArtifactObservation:
            return
        if self._context is None:
            return
        received_ns = self._monotonic_ns()
        if (
            observation.session_id != self._context[1]
            or observation.authorization_sha256 != self._context[2]
            or observation.artifact_sha256 != self._context[3]
            or observation.operation_id != operation_id
            or type(observation.source_ref) is not str
            or not observation.source_ref
            or type(observation.version_code) is not int
            or observation.version_code < 0
            or type(observation.split_apk_sha256s) is not tuple
            or any(_HEX64.fullmatch(value) is None for value in (
                observation.base_apk_sha256,
                observation.certificate_sha256,
                *observation.split_apk_sha256s,
            ))
            or type(observation.signature_verified) is not bool
            or not self._event_in_operation_window(operation_id, received_ns)
        ):
            return
        digest = observation.digest()
        if _HEX64.fullmatch(digest) is None:
            return
        self._os_artifact_events.append(OperatingSystemArtifactEvent(
            session_id=self._context[1],
            authorization_sha256=self._context[2],
            artifact_sha256=self._context[3],
            operation_id=operation_id,
            attempt_id=observation.source_ref,
            source_ref=observation.source_ref,
            source_sha256=digest,
            host_received_monotonic_ns=received_ns,
            observation=observation,
        ))

    def capture_ui_action(
        self,
        operation: OperationAuthorization,
        *,
        action: str,
        target_ref: str | None,
    ) -> None:
        """Capture a typed UI action result without storing hierarchy payloads."""
        provider = self._ui_action_observation_provider
        if (
            provider is None
            or self._context is None
            or not self._operation_grant_matches(operation)
        ):
            return
        try:
            observation = provider(operation, action, target_ref)
        except Exception:
            return
        if type(observation) is not UiActionObservation:
            return
        if (
            observation.session_id != self._context[1]
            or observation.authorization_sha256 != self._context[2]
            or observation.artifact_sha256 != self._context[3]
            or observation.operation_id != operation.operation_id
            or observation.action != action
            or _UI_ACTION_FOR_OPERATION.get(operation.operation_id) != action
            or observation.target_ref != target_ref
            or type(observation.selected_route) is not str
            or not observation.selected_route
            or type(observation.capture_ref) is not str
            or not observation.capture_ref
            or type(observation.observer_ref) is not str
            or not observation.observer_ref
        ):
            return
        digest = observation.digest()
        if _HEX64.fullmatch(digest) is None:
            return
        received_ns = self._monotonic_ns()
        if not self._event_in_operation_window(operation.operation_id, received_ns):
            return
        if any(
            event.operation_id == operation.operation_id
            and event.attempt_id == observation.observer_ref
            for event in self._ui_events
        ):
            return
        self._ui_events.append(UserInterfaceEvidenceEvent(
            session_id=self._context[1],
            authorization_sha256=self._context[2],
            artifact_sha256=self._context[3],
            operation_id=operation.operation_id,
            attempt_id=observation.observer_ref,
            source_ref=observation.observer_ref,
            source_sha256=digest,
            host_received_monotonic_ns=received_ns,
            observation=observation,
        ))

    def _event_in_operation_window(self, operation_id: str, received_ns: int) -> bool:
        window = self._operation_windows.get(operation_id)
        return (
            window is not None
            and type(received_ns) is int
            and window[0] <= received_ns <= window[1]
        )

    def _make_product_event(
        self,
        observation: object,
        *,
        expected_operation_id: str,
        host_received_monotonic_ns: int,
    ) -> ProductEvidenceEvent | None:
        if type(observation) not in {
            observer.ObserverMembershipObservation,
            observer.ObserverRetainedHistoryObservation,
            observer.ObserverJobDetailObservation,
            observer.ObserverReadinessObservation,
        }:
            return None
        expected_seal = (
            observer._OBSERVER_AUTHORIZATION_SEAL
            if type(observation) is observer.ObserverMembershipObservation
            else observer._OBSERVER_P_SUCCESS_SEAL
        )
        if observation._seal is not expected_seal:
            return None
        if self._observer_authorization is None:
            return None
        assert self._context is not None
        session_id, authorization_sha256, artifact_sha256 = (
            self._context[1], self._context[2], self._context[3]
        )
        extension = self._observer_authorization.extension
        if (
            observation.session_id != extension.session_id
            or observation.session_authorization_sha256
            != authorization_sha256
            or observation.session_authorization_sha256
            != extension.session_authorization_sha256
            or observation.extension_sha256 != extension.extension_sha256
            or _HEX64.fullmatch(observation.request_sha256) is None
            or _HEX64.fullmatch(observation.response_sha256) is None
            or type(observation.identity) is not observer.ObserverWireIdentity
            or type(observation.identity.attempt_id) is not str
            or observer._HEX32.fullmatch(observation.identity.attempt_id) is None
            or type(observation.identity.request_id) is not str
            or observer._HEX32.fullmatch(observation.identity.request_id) is None
            or type(observation.identity.connection_id) is not str
            or observer._HEX32.fullmatch(observation.identity.connection_id) is None
            or type(host_received_monotonic_ns) is not int
            or host_received_monotonic_ns < 0
            or not self._event_in_operation_window(
                expected_operation_id, host_received_monotonic_ns
            )
        ):
            return None
        try:
            grant = observer._authorized_grant(
                self._observer_authorization, observation.grant_ref
            )
        except observer.ObserverEvidenceError:
            return None
        operation_index = self._operation_ids.index(grant.operation_id) \
            if grant.operation_id in self._operation_ids else -1
        if operation_index < 0:
            return None
        host_operation = self._host_authorization.operations[operation_index]
        scope_argument = (
            "action" if expected_operation_id == "and-05-35" else "observation"
        )
        if not (
            grant.operation_id == expected_operation_id
            and grant.operation_id == observation.operation_id
            and grant.assertion_key == observation.assertion_key
            and getattr(observation, "source_artifact_scope", None)
            == grant.source_artifact_scope
            and grant.operation_scope
            == dict(host_operation.arguments).get(scope_argument)
            and grant.assertion_key
            == f"{self._context[0]}-{host_operation.operation_id.rsplit('-', 1)[1]}"
        ):
            return None
        if type(observation) is observer.ObserverMembershipObservation and not (
            observation.owner_approval_sha256
            == self._observer_authorization.extension.owner_approval_sha256
            and observation.observer_approval_sha256
            == self._observer_authorization.extension.observer_approval_sha256
            and observation.fixture_manifest_sha256
            == self._host_authorization.fixture_manifest_sha256
        ):
            return None
        if (
            type(observation) is observer.ObserverMembershipObservation
            and observation.prior_lookup_game_ids
            != tuple(prior for prior in grant.authorized_prior_game_ids
                     if prior not in observation.game_ids)
        ):
            return None
        source_ref = getattr(observation, "source_artifact_ref", None)
        source_sha256 = getattr(observation, "source_artifact_sha256", None)
        if type(source_ref) is not str or not source_ref:
            source_ref = observation.grant_ref
        if type(source_sha256) is not str or _HEX64.fullmatch(source_sha256) is None:
            source_sha256 = hashlib.sha256(
                bytes.fromhex(observation.request_sha256)
                + bytes.fromhex(observation.response_sha256)
            ).hexdigest()
        return ProductEvidenceEvent(
            session_id=session_id,
            observer_session_id=observation.session_id,
            authorization_sha256=authorization_sha256,
            artifact_sha256=artifact_sha256,
            operation_id=observation.operation_id,
            attempt_id=observation.identity.attempt_id,
            request_id=observation.identity.request_id,
            connection_id=observation.identity.connection_id,
            source_ref=source_ref,
            source_sha256=source_sha256,
            host_received_monotonic_ns=host_received_monotonic_ns,
            observation=observation,
        )

    def capture_ui(
        self,
        operation: OperationAuthorization,
        observation: object,
    ) -> None:
        if (
            not self._bound
            or self._context is None
            or type(operation) is not OperationAuthorization
            or operation.operation_id not in self._operation_ids
            or self._active_operation_id != operation.operation_id
        ):
            return
        valid_types = {
            contract.LibrarySurfaceObservation,
            contract.JobsSurfaceObservation,
            contract.RefreshDetailObservation,
            contract.RefreshProgressFacts,
            contract.ScanRootObservation,
            contract.ScanRunObservation,
        }
        if type(observation) not in valid_types:
            return
        if type(observation) is contract.RefreshProgressFacts:
            source_ref = f"ui-progress-v1:{operation.operation_id}"
            digest = _refresh_progress_ui_sha256(observation)
        else:
            source_ref = getattr(observation, "observer_ref", None)
            digest_method = getattr(observation, "digest", None)
            if (
                type(source_ref) is not str
                or not source_ref
                or not callable(digest_method)
            ):
                return
            digest = digest_method()
        if type(digest) is not str or _HEX64.fullmatch(digest) is None:
            return
        _scenario_id, session_id, authorization_sha256, artifact_sha256, _plan = (
            self._context
        )
        received_ns = self._monotonic_ns()
        if not self._event_in_operation_window(operation.operation_id, received_ns):
            return
        attempt_id = _ui_capture_attempt_id(
            operation.operation_id, source_ref, digest, observation
        )
        if any(
            event.operation_id == operation.operation_id
            and event.attempt_id == attempt_id
            for event in self._ui_events
        ):
            return
        self._ui_events.append(UserInterfaceEvidenceEvent(
            session_id=session_id,
            authorization_sha256=authorization_sha256,
            artifact_sha256=artifact_sha256,
            operation_id=operation.operation_id,
            attempt_id=attempt_id,
            source_ref=source_ref,
            source_sha256=digest,
            host_received_monotonic_ns=received_ns,
            observation=observation,
        ))

    def capture_product_identity(
        self,
        operation: OperationAuthorization,
        observation: object,
    ) -> None:
        if (
            not self._bound
            or self._context is None
            or not self._operation_grant_matches(operation)
            or type(observation) is not contract.JobIdentityObservation
            or type(observation.observer_ref) is not str
            or not observation.observer_ref
        ):
            return
        digest = observation.digest()
        if _HEX64.fullmatch(digest) is None:
            return
        received_ns = self._monotonic_ns()
        if not self._event_in_operation_window(operation.operation_id, received_ns):
            return
        if any(
            event.operation_id == operation.operation_id
            and event.attempt_id == observation.observer_ref
            for event in self._product_identity_events
        ):
            return
        _scenario_id, session_id, authorization_sha256, artifact_sha256, _plan = (
            self._context
        )
        self._product_identity_events.append(ProductIdentityEvent(
            session_id=session_id,
            authorization_sha256=authorization_sha256,
            artifact_sha256=artifact_sha256,
            operation_id=operation.operation_id,
            attempt_id=observation.observer_ref,
            source_ref=observation.observer_ref,
            source_sha256=digest,
            host_received_monotonic_ns=received_ns,
            observation=observation,
        ))

    def capture_os_process(
        self,
        operation: OperationAuthorization,
        observation: object,
    ) -> None:
        if (
            not self._bound
            or self._context is None
            or not self._operation_grant_matches(operation)
            or type(observation) is not contract.ProcessAndForegroundObservation
            or type(observation.observer_ref) is not str
            or not observation.observer_ref
        ):
            return
        digest = observation.digest()
        if _HEX64.fullmatch(digest) is None:
            return
        received_ns = self._monotonic_ns()
        if not self._event_in_operation_window(operation.operation_id, received_ns):
            return
        if any(
            event.operation_id == operation.operation_id
            and event.attempt_id == observation.observer_ref
            for event in self._os_process_events
        ):
            return
        _scenario_id, session_id, authorization_sha256, artifact_sha256, _plan = (
            self._context
        )
        self._os_process_events.append(OperatingSystemProcessEvent(
            session_id=session_id,
            authorization_sha256=authorization_sha256,
            artifact_sha256=artifact_sha256,
            operation_id=operation.operation_id,
            attempt_id=observation.observer_ref,
            source_ref=observation.observer_ref,
            source_sha256=digest,
            host_received_monotonic_ns=received_ns,
            observation=observation,
        ))

    def record_assertion(
        self,
        operation: OperationAuthorization | None,
        key: str,
        outcome: evidence.AssertionOutcome,
        request: evidence.WriteRequest,
    ) -> None:
        if not self._bound:
            return
        operation_id = operation.operation_id if operation is not None else key.split(":", 1)[0]
        if operation_id not in self._operation_ids:
            if operation is not None:
                self._append_integrity = False
            return
        assert self._context is not None
        _scenario_id, session_id, authorization_sha256, artifact_sha256, _plan = (
            self._context
        )
        self._host_events.append(HostAssertionEvent(
            session_id=session_id,
            authorization_sha256=authorization_sha256,
            artifact_sha256=artifact_sha256,
            operation_id=operation_id,
            assertion_key=key,
            attempt_id=request.operation_id,
            request_id=request.operation_id,
            outcome=outcome,
            occurred_at_utc=request.occurred_at,
            host_monotonic_ns=self._monotonic_ns(),
        ))

    def record_append_failure(self) -> None:
        self._append_integrity = False

    def record_oracle_result(
        self, operation: OperationAuthorization, result: lifecycle_oracle.OracleResult
    ) -> None:
        if self._bound and type(result) is lifecycle_oracle.OracleResult:
            self._oracle_results.append((operation.operation_id, result))

    def record_g3_result(
        self, operation: OperationAuthorization, result: lifecycle_oracle.OracleResult
    ) -> None:
        """Retain the exact G3 gate decision made before Refresh dispatch."""
        if self._bound and type(result) is lifecycle_oracle.OracleResult:
            self._g3_checked = True
            self._g3_gate_result = result

    def mark_execution_manifest(self, manifest_sha256: str | None) -> None:
        self._manifest_sha256 = manifest_sha256
        self._manifest_verified = (
            type(manifest_sha256) is str
            and _HEX64.fullmatch(manifest_sha256) is not None
        )

    def g3_prerequisite(self) -> lifecycle_oracle.OracleResult:
        """Check source-specific G3 evidence before Refresh intent or dispatch."""
        if not self._bound or self._context is None or self._binding_error:
            return lifecycle_oracle.OracleResult(
                _BLOCKED, self._binding_error or "g3_session_binding_unavailable"
            )
        scenario_id = self._context[0]
        baseline_product_id = self._operation_ids[0]
        library_ui_id = self._operation_ids[2]
        jobs_id = self._operation_ids[4]
        if not self._has_p_product(
            observer.ObserverMembershipObservation,
            operation_id=baseline_product_id,
        ) or not self._has_p_product(
            observer.ObserverRetainedHistoryObservation,
            operation_id=jobs_id,
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "g3_source_evidence_incomplete"
            )

        if (
            any(
                not self._host_operation_complete(operation_id)
                for operation_id in self._operation_ids[:6]
            )
            or not self._append_integrity
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "g3_source_or_host_history_incomplete"
            )
        # Library and Jobs are checked below. Replay the artifact and each
        # selected destination too, even when their journal entries agree.
        for index in (0, 1, 3, 5):
            source = self._operation_source_result(self._operation_ids[index])
            if source.outcome is not _PASS:
                return source
        os_event = self._os_process_for(self._operation_ids[6])
        if os_event is None:
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "g3_os_process_evidence_incomplete"
            )
        process_result = lifecycle_oracle.validate_process_observation(
            os_event.observation,
            expected_state=contract.ProcessState.PRESENT,
            expected_package=contract.JOB_LIFECYCLE_QUALIFICATION_PACKAGE,
        )
        if process_result.outcome is not _PASS:
            return process_result
        if (
            os_event.observation.foreground_package
            != contract.JOB_LIFECYCLE_QUALIFICATION_PACKAGE
        ):
            return lifecycle_oracle.OracleResult(
                _FAILED, "g3_os_foreground_contradiction"
            )

        library = self._ui_for(library_ui_id, contract.LibrarySurfaceObservation)
        jobs = self._ui_for(jobs_id, contract.JobsSurfaceObservation)
        if (
            type(library) is not contract.LibrarySurfaceObservation
            or not library.established()
            or not library.membership_identity_complete()
            or type(jobs) is not contract.JobsSurfaceObservation
            or not jobs.established()
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "g3_source_or_host_history_incomplete"
            )

        membership = self._p_for(
            observer.ObserverMembershipObservation, baseline_product_id
        )
        history = self._p_for(
            observer.ObserverRetainedHistoryObservation, jobs_id
        )
        assert isinstance(membership, observer.ObserverMembershipObservation)
        assert isinstance(history, observer.ObserverRetainedHistoryObservation)
        if (
            jobs.active_refresh_row_count != 0
            or jobs.parent_run_ref is not None
            or jobs.state is not None
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "g3_jobs_preflight_identity_ambiguous"
            )
        expected_history = set(jobs.terminal_refresh_run_refs or ())
        if (
            type(jobs.terminal_refresh_run_refs) is not tuple
            or type(jobs.refresh_row_count) is not int
            or jobs.refresh_row_count != len(jobs.terminal_refresh_run_refs)
            or type(history.job_run_ids) is not tuple
            or type(history.snapshot_started_elapsed_realtime_ms) is not int
            or type(history.snapshot_finished_elapsed_realtime_ms) is not int
            or history.snapshot_finished_elapsed_realtime_ms
            < history.snapshot_started_elapsed_realtime_ms
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "g3_jobs_history_incomplete"
            )
        if (
            self._baseline is None
            or type(self._baseline.library_membership_ids) is not tuple
            or library.membership_count != len(membership.game_ids)
            or len(membership.member_identity_groups) != len(membership.game_ids)
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "g3_membership_count_inconsistent"
            )
        if (
            membership.member_contradictions
            or set(membership.game_ids) != set(self._baseline.library_membership_ids)
            or membership.prior_lookup_contradictions
            or set(library.membership_ids or ()) != set(membership.game_ids)
        ):
            return lifecycle_oracle.OracleResult(
                _FAILED, "g3_complete_source_contradiction"
            )
        if (
            any(_recovery_state_from_product(state) not in contract.TERMINAL_STATES
                for _, state in history.job_states)
            or set(history.job_run_ids) != expected_history
            or jobs.refresh_row_count != len(history.job_run_ids)
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "g3_jobs_preflight_history_mismatch"
            )
        operation_outcomes = tuple(
            self._operation_outcome(operation_id)
            for operation_id in self._operation_ids[:6]
        )
        if _FAILED in operation_outcomes:
            return lifecycle_oracle.OracleResult(_FAILED, "g3_executor_contradiction")
        if any(value is not _PASS for value in operation_outcomes):
            return lifecycle_oracle.OracleResult(_BLOCKED, "g3_executor_incomplete")
        return lifecycle_oracle.OracleResult(_PASS, "g3_source_bound_complete")

    def _has_p_product(self, kind: type, *, operation_id: str) -> bool:
        return type(self._p_for(kind, operation_id)) is kind

    def _p_for(self, kind: type, operation_id: str) -> object | None:
        if (self._context is None or self._observer_authorization is None
                or operation_id in self._product_acquisition_errors):
            return None
        observer_session_id = self._observer_authorization.extension.session_id
        extension_sha256 = self._observer_authorization.extension.extension_sha256
        matches = []
        for event in self._product_events:
            observation = event.observation
            if (
                event.session_id == self._context[1]
                and event.observer_session_id == observer_session_id
                and event.authorization_sha256 == self._context[2]
                and event.artifact_sha256 == self._context[3]
                and event.operation_id == operation_id
                and observation.session_id == observer_session_id
                and observation.session_authorization_sha256 == self._context[2]
                and observation.extension_sha256 == extension_sha256
                and observation.operation_id == operation_id
                and event.attempt_id == observation.identity.attempt_id
                and event.request_id == observation.identity.request_id
                and event.connection_id == observation.identity.connection_id
                and _HEX64.fullmatch(event.source_sha256) is not None
                and event.source_ref
                and self._product_event_digest_matches(event)
                and self._event_in_operation_window(
                    operation_id, event.host_received_monotonic_ns
                )
                and type(observation) is kind
            ):
                matches.append(observation)
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def _product_event_digest_matches(event: ProductEvidenceEvent) -> bool:
        observation = event.observation
        artifact_ref = getattr(observation, "source_artifact_ref", None)
        artifact_sha256 = getattr(observation, "source_artifact_sha256", None)
        if type(artifact_ref) is str and artifact_ref:
            return (
                event.source_ref == artifact_ref
                and event.source_sha256 == artifact_sha256
            )
        expected = hashlib.sha256(
            bytes.fromhex(observation.request_sha256)
            + bytes.fromhex(observation.response_sha256)
        ).hexdigest()
        return event.source_sha256 == expected

    def _ui_for(self, operation_id: str, kind: type) -> object | None:
        if kind is contract.RefreshProgressFacts:
            events = [
                event for event in self._ui_events
                if event.operation_id == operation_id
            ]
            if len(events) != 1:
                return None
            event = events[0]
            source_ref = f"ui-progress-v1:{operation_id}"
            digest = (
                _refresh_progress_ui_sha256(event.observation)
                if type(event.observation) is contract.RefreshProgressFacts
                else None
            )
            if (
                self._context is None
                or event.session_id != self._context[1]
                or event.authorization_sha256 != self._context[2]
                or event.artifact_sha256 != self._context[3]
                or event.attempt_id != source_ref
                or event.source_ref != source_ref
                or digest is None
                or event.source_sha256 != digest
                or not self._event_in_operation_window(
                    operation_id, event.host_received_monotonic_ns
                )
            ):
                return None
            return event.observation
        for event in reversed(self._ui_events):
            if (
                self._context is not None
                and event.session_id == self._context[1]
                and event.authorization_sha256 == self._context[2]
                and event.artifact_sha256 == self._context[3]
                and event.operation_id == operation_id
                and event.attempt_id == _ui_capture_attempt_id(
                    operation_id,
                    event.source_ref,
                    event.source_sha256,
                    event.observation,
                )
                and _HEX64.fullmatch(event.source_sha256) is not None
                and event.source_sha256 == event.observation.digest()
                and self._event_in_operation_window(
                    operation_id, event.host_received_monotonic_ns
                )
                and type(event.observation) is kind
            ):
                return event.observation
        return None

    def _bound_process_events(self, operation_id: str) -> list[OperatingSystemProcessEvent]:
        if self._context is None:
            return []
        return [
            event for event in self._os_process_events
            if (
                event.operation_id == operation_id
                and event.session_id == self._context[1]
                and event.authorization_sha256 == self._context[2]
                and event.artifact_sha256 == self._context[3]
                and event.attempt_id == event.source_ref == event.observation.observer_ref
                and type(event.source_ref) is str
                and bool(event.source_ref)
                and _HEX64.fullmatch(event.source_sha256) is not None
                and event.source_sha256 == event.observation.digest()
                and self._event_in_operation_window(
                    operation_id, event.host_received_monotonic_ns
                )
            )
        ]

    def _os_process_for(
        self, operation_id: str
    ) -> OperatingSystemProcessEvent | None:
        assert self._context is not None
        events = self._bound_process_events(operation_id)
        if len(events) != sum(e.operation_id == operation_id for e in self._os_process_events):
            return None
        expected_count = _OS_PROCESS_EVENT_COUNTS.get(operation_id, 1)
        if (
            len(events) < expected_count
            if operation_id in _TERMINAL_PRODUCT_OPERATIONS
            else len(events) != expected_count
        ):
            return None
        expected_state = _OS_PROCESS_STATES.get(operation_id)
        if any(
            expected_state is not None
            and lifecycle_oracle.validate_process_observation(
                event.observation,
                expected_state=expected_state,
                expected_package=contract.JOB_LIFECYCLE_QUALIFICATION_PACKAGE,
            ).outcome is not _PASS
            for event in events
        ):
            return None
        if len(events) > 1 and (
            any(
                event.observation.task_continuity_ref
                != events[0].observation.task_continuity_ref
                for event in events[1:]
            )
            or any(
                earlier.host_received_monotonic_ns
                >= later.host_received_monotonic_ns
                for earlier, later in zip(events, events[1:])
            )
        ):
            return None
        return events[0]

    def _source_evidence_complete(
        self, operation_ids: tuple[str, ...]
    ) -> bool:
        if self._context is None:
            return False
        for operation_id in operation_ids:
            if not self._operation_sources_complete(operation_id):
                return False
            if not self._host_operation_complete(operation_id):
                return False
        return self._progress_pair_complete(operation_ids)

    def post_effect_source_pending(
        self, operation: OperationAuthorization
    ) -> bool:
        """Defer paired evidence until its following read-only observation."""
        if (
            not self._bound
            or self._context is None
            or type(operation) is not OperationAuthorization
            or operation.operation_id not in _POST_EFFECT_SOURCE_CORRELATIONS
            or self._active_operation_id != operation.operation_id
        ):
            return False
        source_operation_id = _POST_EFFECT_SOURCE_CORRELATIONS[
            operation.operation_id
        ]
        if source_operation_id in self._operation_windows:
            return False
        return not any(
            event.operation_id == source_operation_id
            for event in (*self._product_events, *self._ui_events)
        )

    def operation_source_prerequisite(
        self, operation: OperationAuthorization
    ) -> lifecycle_oracle.OracleResult:
        """Acquire and validate this operation's independent source evidence."""
        if (
            not self._bound
            or self._context is None
            or type(operation) is not OperationAuthorization
            or operation.operation_id not in self._operation_ids
            or self._host_authorization is None
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "inactive_operation_source_binding_missing"
            )
        index = self._operation_ids.index(operation.operation_id)
        if self._host_authorization.operations[index] != operation:
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "inactive_operation_source_grant_mismatch"
            )
        self.acquire_product_observations(operation)
        if operation.operation_id in _OS_ARTIFACT_OPERATIONS:
            self.acquire_os_artifact_observation(operation)
        return self._operation_source_result(operation.operation_id)

    def _operation_sources_complete(self, operation_id: str) -> bool:
        if self._verified_contradiction(operation_id) is not None:
            return False
        if operation_id in _TERMINAL_PRODUCT_OPERATIONS:
            expected = self._expected_successor()
            detail = self._ui_for(operation_id, contract.RefreshDetailObservation)
            if expected is None or self._successor_identity_outcome(
                operation_id, expected, detail
            ).outcome is not _PASS:
                return False
        required = _SOURCE_REQUIREMENTS.get(operation_id, "")
        source_operation_id = _POST_EFFECT_SOURCE_CORRELATIONS.get(
            operation_id, operation_id
        )
        product_operation_id = _PRODUCT_SOURCE_CORRELATIONS.get(
            operation_id, source_operation_id
        )
        if "P" in required and not self._product_source_complete(
            product_operation_id
        ):
            return False
        if (
            "U" in required or operation_id in _EXTRA_UI_DETAIL_OPERATIONS
        ) and not self._ui_source_complete(source_operation_id):
            return False
        if "O" in required:
            if operation_id in _OS_ARTIFACT_OPERATIONS:
                if self._os_artifact_for(operation_id) is None:
                    return False
            else:
                event = self._os_process_for(operation_id)
                if event is None:
                    return False
                expected_state = _OS_PROCESS_STATES.get(operation_id)
                if expected_state is not None and lifecycle_oracle.validate_process_observation(
                    event.observation,
                    expected_state=expected_state,
                    expected_package=contract.JOB_LIFECYCLE_QUALIFICATION_PACKAGE,
                ).outcome is not _PASS:
                    return False
        required = _SOURCE_REQUIREMENTS.get(operation_id, "")
        if (
            "P" in required
            and "U" in required
            and not self._product_ui_facts_correlate(source_operation_id)
        ):
            return False
        return bool(
            source_operation_id == operation_id
            or self._post_effect_source_order_complete(
                operation_id, source_operation_id
            )
        )

    def _verified_terminal_identity_failure(self, operation_id: str) -> bool:
        expected_run_id = self._verified_terminal_identity_failures.get(
            operation_id
        )
        if type(expected_run_id) is not str or not expected_run_id:
            return False
        ui_observation = self._ui_for(
            operation_id, contract.RefreshDetailObservation
        )
        if ui_observation is None:
            return False
        result = self._successor_identity_outcome(
            operation_id, expected_run_id, ui_observation
        )
        return (
            result.outcome is _FAILED
            and result.code == "successor_identity_mismatch"
        )

    def _verified_contradiction(self, operation_id: str) -> str | None:
        """Recheck the decisive source before requiring proof of a successful step."""
        action = _UI_ACTION_FOR_OPERATION.get(operation_id)
        if action is not None and action not in {
            "open_scan_job_detail", "open_retry_successor_detail",
            "start_library_refresh", "retry_library_refresh",
        }:
            receipt = self._ui_for(operation_id, UiActionObservation)
            if (
                receipt is not None and self._context is not None
                and receipt.session_id == self._context[1]
                and receipt.authorization_sha256 == self._context[2]
                and receipt.artifact_sha256 == self._context[3]
                and receipt.operation_id == operation_id and receipt.action == action
                and receipt.capture_ref and receipt.observer_ref
                and type(receipt.selected_route) is str and receipt.selected_route.strip()
                and receipt.selected_route != _UI_ACTION_ROUTES[action]
                and sum(e.operation_id == operation_id for e in self._ui_events) == 1
            ):
                return "ui_destination_mismatch"

        expected = _OS_PROCESS_STATES.get(operation_id)
        if expected is not None and operation_id not in _TERMINAL_PRODUCT_OPERATIONS:
            for event in self._bound_process_events(operation_id):
                result = lifecycle_oracle.validate_process_observation(
                    event.observation, expected_state=expected,
                    expected_package=contract.JOB_LIFECYCLE_QUALIFICATION_PACKAGE,
                )
                if result.outcome is _FAILED:
                    return result.code

        if operation_id in {"and-05-29", "and-05-39"}:
            membership = self._p_for(observer.ObserverMembershipObservation, operation_id)
            if (
                membership is not None and self._product_source_complete(operation_id)
                and "GameNotFound" in membership.prior_lookup_kinds
                and not membership.member_contradictions
            ):
                return "prior_game_missing"
        if operation_id == "and-05-31":
            history = self._p_for(observer.ObserverRetainedHistoryObservation, operation_id)
            original = self._recovery_parent()
            if original and history is not None and self._product_source_complete(operation_id):
                states = dict(history.job_states)
                if (
                    original in states
                    and _recovery_state_from_product(states[original]) in contract.ACTIVE_STATES
                ):
                    return "recovered_job_active"
                ui = self._ui_for(operation_id, contract.JobsSurfaceObservation)
                if (
                    ui is not None and ui.established() and self._ui_source_complete(operation_id)
                    and ui.parent_run_ref and ui.parent_run_ref != original
                    and ui.parent_run_ref in states and ui.state is not None
                    and ui.state is _recovery_state_from_product(states[ui.parent_run_ref])
                ):
                    return "recovered_parent_mismatch"

        if operation_id in {"and-05-36", "and-05-37"}:
            return self._retry_contradiction(operation_id)
        if operation_id not in _PROGRESS_OPERATIONS and operation_id not in {
            "and-04-25", "and-04-28", "and-04-30", "and-05-15",
            "and-05-20", "and-05-27", "and-05-34", "and-05-42",
        }:
            return None
        product = self._p_for(observer.ObserverJobDetailObservation, operation_id)
        if product is None:
            return None
        if operation_id in _PROGRESS_OPERATIONS:
            arrival = self._product_identity_for(operation_id[:-2] + "08")
            sample = self._ui_for(operation_id, contract.RefreshProgressFacts)
            if (
                arrival is not None and arrival.parent_identity_complete()
                and lifecycle_oracle.validate_refresh_progress(sample).outcome is _PASS
                and sample.parent_run_ref == product.job_run_id != arrival.parent_run_ref
            ):
                return "progress_parent_mismatch"
            return None
        if not self._product_source_complete(operation_id):
            return None
        detail = self._ui_for(operation_id, contract.RefreshDetailObservation)
        if (
            detail is not None and detail.established()
            and detail.parent_run_ref != product.job_run_id
        ):
            return "refresh_detail_parent_mismatch"
        root = self._ui_for(operation_id, contract.ScanRootObservation)
        if root is not None and (
            root.active_scan_identified() or root.historical_last_scan_identified()
        ):
            for scan_id, owner, root_id, state in product.scan_run_relations:
                if root.scan_run_ref == scan_id and root.root_ref == root_id:
                    if root.scan_parent_run_ref != owner:
                        return "scan_root_parent_jobrun_mismatch"
                    if (
                        operation_id == "and-05-42" and root.historical_last_scan_identified()
                        and state in contract.ROOT_HISTORICAL_SCAN_STATES
                        and state != root.last_scan_state
                    ):
                        return "scan_root_terminal_state_mismatch"
        if operation_id == "and-04-30":
            prior = self._ui_for("and-04-28", contract.ScanRootObservation)
            scan = self._ui_for(operation_id, contract.ScanRunObservation)
            if (
                prior is not None and prior.historical_last_scan_identified()
                and scan is not None and scan.established()
                and scan.root_ref == prior.root_ref and scan.scan_run_ref == prior.scan_run_ref
                and scan.parent_run_ref == prior.scan_parent_run_ref == product.job_run_id
                and scan.scan_state != prior.last_scan_state
            ):
                return "scan_run_state_mismatch"
        return None

    def _retry_contradiction(self, operation_id: str) -> str | None:
        original = self._product_identity_for("and-05-19")
        identity = self._product_identity_for(operation_id)
        recovered = self._p_for(observer.ObserverJobDetailObservation, "and-05-34")
        if (
            original is None or not original.scan_relationships_complete()
            or identity is None or recovered is None
            or not self._product_source_complete("and-05-34")
            or not self._host_result_event("and-05-35")
        ):
            return None
        result = lifecycle_oracle.retry_outcome(
            source_state=_recovery_state_from_product(recovered.state),
            dispatched=True, already_retried=False,
            parent_ref=original.parent_run_ref, frozen_scope_ref=original.frozen_scope_ref,
            expected_source_identity=original, successor_identity=identity,
        )
        if result.outcome is _FAILED:
            return result.code
        detail = self._ui_for(operation_id, contract.RefreshDetailObservation)
        if result.outcome is _PASS and detail is not None and detail.established() and (
            detail.parent_run_ref != identity.successor_run_ref
            or (detail.retry_source_run_ref and detail.retry_source_run_ref != original.parent_run_ref)
        ):
            return "retry_detail_identity_mismatch"
        return None

    def _operation_source_result(
        self, operation_id: str, *, require_action: bool = True
    ) -> lifecycle_oracle.OracleResult:
        """Classify source evidence while preserving a verified identity failure."""
        contradiction = self._verified_contradiction(operation_id)
        if contradiction is not None:
            return lifecycle_oracle.OracleResult(_FAILED, contradiction)
        if operation_id in {"and-04-05", "and-05-05"}:
            history = self._p_for(observer.ObserverRetainedHistoryObservation, operation_id)
            if history is not None and any(
                _recovery_state_from_product(state) not in contract.TERMINAL_STATES
                for _, state in history.job_states
            ):
                return lifecycle_oracle.OracleResult(_BLOCKED, "jobs_active_history")
        if operation_id == "and-05-35":
            original = self._product_identity_for("and-05-19")
            current = self._product_identity_for(operation_id)
            detail = self._ui_for(operation_id, contract.RefreshDetailObservation)
            if original is not None and original.scan_relationships_complete() and (
                (current is not None and current.parent_identity_complete()
                 and current.parent_run_ref != original.parent_run_ref)
                or (detail is not None and detail.established()
                    and detail.parent_run_ref != original.parent_run_ref)
            ):
                return lifecycle_oracle.OracleResult(_FAILED, "retry_pre_dispatch_parent_mismatch")
        if operation_id in _OS_ARTIFACT_OPERATIONS:
            event = self._os_artifact_for(operation_id)
            if event is None:
                return lifecycle_oracle.OracleResult(
                    _BLOCKED, "os_artifact_source_incomplete"
                )
            if self._host_authorization is None:
                return lifecycle_oracle.OracleResult(
                    _BLOCKED, "os_artifact_authorization_missing"
                )
            observation = event.observation
            if (
                observation.package_name
                != self._host_authorization.application_package
                or observation.version_code != self._host_authorization.version_code
                or observation.base_apk_sha256
                != self._host_authorization.apk_sha256
                or observation.split_apk_sha256s
                or observation.certificate_sha256
                != self._host_authorization.certificate_sha256
                or observation.signature_verified is not True
            ):
                return lifecycle_oracle.OracleResult(
                    _FAILED, "os_artifact_identity_contradiction"
                )
        # A bound foreign identity fails even while its job remains active.
        if (
            operation_id in _TERMINAL_PRODUCT_OPERATIONS
            and self._verified_terminal_identity_failure(operation_id)
        ):
            return lifecycle_oracle.OracleResult(
                _FAILED, "successor_identity_mismatch"
            )
        required = _SOURCE_REQUIREMENTS.get(operation_id, "")
        source_operation_id = _POST_EFFECT_SOURCE_CORRELATIONS.get(
            operation_id, operation_id
        )
        if "P" in required and not self._product_source_complete(
            _PRODUCT_SOURCE_CORRELATIONS.get(
                operation_id, source_operation_id
            )
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "product_source_incomplete"
            )
        if (
            "U" in required or operation_id in _EXTRA_UI_DETAIL_OPERATIONS
        ) and not self._ui_source_complete(
            source_operation_id, require_action=require_action
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "ui_source_incomplete"
            )
        if operation_id in _TERMINAL_PRODUCT_OPERATIONS:
            # Foreground continuity governs the terminal claim only. Recheck
            # lineage, identity and state before preserving a negative Retry.
            expected = self._expected_successor()
            if expected is not None:
                terminal, retry = self._terminal_source_outcomes(
                    operation_id, expected,
                    self._ui_for(operation_id, contract.RefreshDetailObservation),
                )
                if (
                    terminal.code == "successor_foreground_continuity_unproven"
                    and retry.outcome is _FAILED
                ):
                    return retry
        if "O" in required and operation_id not in _OS_ARTIFACT_OPERATIONS:
            event = self._os_process_for(operation_id)
            if event is None:
                return lifecycle_oracle.OracleResult(
                    _BLOCKED, "os_process_source_incomplete"
                )
            expected_state = _OS_PROCESS_STATES.get(operation_id)
            if expected_state is not None:
                result = lifecycle_oracle.validate_process_observation(
                    event.observation,
                    expected_state=expected_state,
                    expected_package=contract.JOB_LIFECYCLE_QUALIFICATION_PACKAGE,
                )
                if result.outcome is not _PASS:
                    return result
        if (
            "P" in required
            and "U" in required
            and not self._product_ui_facts_correlate(source_operation_id)
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "independent_source_facts_conflict"
            )
        if (
            source_operation_id != operation_id
            and not self._post_effect_source_order_complete(
                operation_id, source_operation_id
            )
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "independent_source_facts_conflict"
            )
        return lifecycle_oracle.OracleResult(
            _PASS, "independent_operation_sources_complete"
        )

    def _post_effect_source_order_complete(
        self, operation_id: str, source_operation_id: str
    ) -> bool:
        """Require arrival evidence between its dispatch and result records."""
        effect = next(
            (
                event for event in self._host_events
                if event.operation_id == operation_id
                and event.assertion_key == operation_id + ":result"
            ),
            None,
        )
        product = next(
            (
                event for event in self._product_events
                if event.operation_id == source_operation_id
                and type(event.observation)
                is observer.ObserverJobDetailObservation
            ),
            None,
        )
        ui = next(
            (
                event for event in self._ui_events
                if event.operation_id == source_operation_id
                and type(event.observation) is contract.JobsSurfaceObservation
            ),
            None,
        )
        arrival = next(
            (
                event for event in self._host_events
                if event.operation_id == source_operation_id
                and event.assertion_key == source_operation_id + ":result"
            ),
            None,
        )
        return bool(
            effect is not None
            and product is not None
            and ui is not None
            and arrival is not None
            and effect.host_monotonic_ns
            < product.host_received_monotonic_ns
            < ui.host_received_monotonic_ns
            < arrival.host_monotonic_ns
        )

    def _ui_source_complete(
        self,
        operation_id: str,
        *,
        require_action: bool = True,
        require_terminal_sequence: bool = True,
    ) -> bool:
        if operation_id in _PROGRESS_UI_OPERATIONS:
            events = [
                item for item in self._ui_events
                if item.operation_id == operation_id
            ]
            if len(events) != 1:
                return False
            event = events[0]
            if (
                type(event.observation) is not contract.RefreshProgressFacts
            ):
                return False
            source_ref = f"ui-progress-v1:{operation_id}"
            digest = _refresh_progress_ui_sha256(event.observation)
            return bool(
                self._context is not None
                and event.session_id == self._context[1]
                and event.authorization_sha256 == self._context[2]
                and event.artifact_sha256 == self._context[3]
                and event.attempt_id == source_ref
                and event.source_ref == source_ref
                and digest is not None
                and event.source_sha256 == digest
                and self._event_in_operation_window(
                    operation_id, event.host_received_monotonic_ns
                )
            )
        events = [
            event for event in self._ui_events
            if event.operation_id == operation_id
            and self._context is not None
            and event.session_id == self._context[1]
            and event.authorization_sha256 == self._context[2]
            and event.artifact_sha256 == self._context[3]
            and event.attempt_id == _ui_capture_attempt_id(
                operation_id,
                event.source_ref,
                event.source_sha256,
                event.observation,
            )
            and type(event.source_ref) is str
            and bool(event.source_ref)
            and _HEX64.fullmatch(event.source_sha256) is not None
            and event.source_sha256 == event.observation.digest()
            and self._event_in_operation_window(
                operation_id, event.host_received_monotonic_ns
            )
        ]
        if not events:
            return False
        expected_action = _UI_ACTION_FOR_OPERATION.get(operation_id)
        action_events = [
            event for event in events
            if type(event.observation) is UiActionObservation
        ]
        if require_action and expected_action is not None and len(action_events) != 1:
            return False
        if expected_action is None and action_events:
            return False
        for event in action_events:
            observation = event.observation
            if (
                observation.operation_id != operation_id
                or observation.action != expected_action
                or observation.selected_route
                != _UI_ACTION_ROUTES.get(expected_action)
                or observation.digest() != event.source_sha256
            ):
                return False
        for kind in _UI_OBSERVATION_TYPES.get(operation_id, ()):
            matching = [
                event for event in events
                if type(event.observation) is kind
                and event.source_sha256 == event.observation.digest()
            ]
            if (
                operation_id in _POLLING_DETAIL_OPERATIONS
                and kind is contract.RefreshDetailObservation
            ):
                if not self._terminal_ui_sequence_complete(
                    matching,
                    require_terminal_state=require_terminal_sequence,
                ):
                    return False
            elif len(matching) != 1:
                return False
        if expected_action is None and not _UI_OBSERVATION_TYPES.get(operation_id):
            return False
        for event in events:
            observation = event.observation
            if type(observation) is UiActionObservation:
                if (
                    observation.operation_id != operation_id
                    or observation.action not in _UI_ACTION_ROUTES
                    or observation.selected_route
                    != _UI_ACTION_ROUTES[observation.action]
                    or observation.digest() != event.source_sha256
                ):
                    return False
            elif type(observation) not in {
                contract.LibrarySurfaceObservation,
                contract.JobsSurfaceObservation,
                contract.RefreshDetailObservation,
                contract.RefreshProgressFacts,
                contract.ScanRootObservation,
                contract.ScanRunObservation,
            }:
                return False
            elif event.source_sha256 != observation.digest():
                return False
        return True

    def _ui_identity_source_complete(
        self,
        operation_id: str,
        selected_observation: object,
    ) -> bool:
        """Check bound Refresh details without requiring a terminal state."""
        if (
            self._context is None
            or type(selected_observation)
            is not contract.RefreshDetailObservation
            or _UI_OBSERVATION_TYPES.get(operation_id)
            != (contract.RefreshDetailObservation,)
        ):
            return False
        events = [
            event for event in self._ui_events
            if event.operation_id == operation_id
        ]
        if not events or any(
            type(event.observation) is not contract.RefreshDetailObservation
            for event in events
        ):
            return False
        for event in events:
            if (
                event.session_id != self._context[1]
                or event.authorization_sha256 != self._context[2]
                or event.artifact_sha256 != self._context[3]
                or type(event.source_ref) is not str
                or not event.source_ref
                or type(event.source_sha256) is not str
                or _HEX64.fullmatch(event.source_sha256) is None
                or event.source_sha256 != event.observation.digest()
                or type(event.attempt_id) is not str
                or event.attempt_id
                != _ui_capture_attempt_id(
                    operation_id,
                    event.source_ref,
                    event.source_sha256,
                    event.observation,
                )
                or type(event.host_received_monotonic_ns) is not int
                or not self._event_in_operation_window(
                    operation_id, event.host_received_monotonic_ns
                )
            ):
                return False
        if (
            len({event.attempt_id for event in events}) != len(events)
            or not any(
                event.observation is selected_observation for event in events
            )
        ):
            return False
        return self._ui_source_complete(
            operation_id,
            require_action=False,
            require_terminal_sequence=False,
        )

    def _terminal_ui_sequence_complete(
        self,
        events: list[UserInterfaceEvidenceEvent],
        *,
        require_terminal_state: bool = True,
    ) -> bool:
        if not events:
            return False
        if any(
            earlier.host_received_monotonic_ns
            >= later.host_received_monotonic_ns
            for earlier, later in zip(events, events[1:])
        ):
            return False
        details = tuple(event.observation for event in events)
        if any(
            type(detail) is not contract.RefreshDetailObservation
            or not detail.established()
            for detail in details
        ):
            return False
        parent_ids = {detail.parent_run_ref for detail in details}
        states = tuple(detail.state for detail in details)
        final_state_is_valid = (
            states[-1] in contract.TERMINAL_STATES
            if require_terminal_state
            else states[-1] in (
                contract.ACTIVE_STATES | contract.TERMINAL_STATES
            )
        )
        return bool(
            len(parent_ids) == 1
            and final_state_is_valid
            and all(
                state in contract.ACTIVE_STATES
                for state in states[:-1]
            )
        )

    def _os_artifact_for(
        self, operation_id: str
    ) -> OperatingSystemArtifactEvent | None:
        if self._context is None:
            return None
        events = [
            event for event in self._os_artifact_events
            if event.operation_id == operation_id
            and event.session_id == self._context[1]
            and event.authorization_sha256 == self._context[2]
            and event.artifact_sha256 == self._context[3]
            and event.attempt_id == event.source_ref
            and type(event.source_ref) is str
            and bool(event.source_ref)
            and _HEX64.fullmatch(event.source_sha256) is not None
            and event.source_sha256 == event.observation.digest()
            and self._event_in_operation_window(
                operation_id, event.host_received_monotonic_ns
            )
        ]
        return events[0] if len(events) == 1 else None

    def _expected_product_type(self, operation_id: str) -> type | None:
        if operation_id in _MEMBERSHIP_OPERATIONS:
            return observer.ObserverMembershipObservation
        if operation_id in _HISTORY_OPERATIONS:
            return observer.ObserverRetainedHistoryObservation
        if "P" in _SOURCE_REQUIREMENTS.get(operation_id, ""):
            return observer.ObserverJobDetailObservation
        return None

    def _product_identity_for(
        self, operation_id: str
    ) -> contract.JobIdentityObservation | None:
        if self._context is None:
            return None
        events = [
            event for event in self._product_identity_events
            if event.operation_id == operation_id
            and event.session_id == self._context[1]
            and event.authorization_sha256 == self._context[2]
            and event.artifact_sha256 == self._context[3]
            and event.attempt_id == event.source_ref
            and type(event.source_ref) is str
            and bool(event.source_ref)
            and event.source_sha256 == event.observation.digest()
            and _HEX64.fullmatch(event.source_sha256) is not None
            and event.observation.observer_ref == event.source_ref
            and self._event_in_operation_window(
                operation_id, event.host_received_monotonic_ns
            )
        ]
        if len(events) != 1:
            return None
        return events[0].observation

    def _product_source_complete(self, operation_id: str) -> bool:
        correlated_operation_id = _PRODUCT_SOURCE_CORRELATIONS.get(operation_id)
        if correlated_operation_id is not None:
            return self._product_source_complete(correlated_operation_id)
        kind = self._expected_product_type(operation_id)
        observation = None if kind is None else self._p_for(kind, operation_id)
        if observation is None:
            return False
        event = next((
            candidate for candidate in self._product_events
            if candidate.operation_id == operation_id
            and candidate.observation is observation
        ), None)
        if (
            event is None
            or not event.source_ref
            or _HEX64.fullmatch(event.source_sha256) is None
            or not self._product_event_digest_matches(event)
            or not self._event_in_operation_window(
                operation_id, event.host_received_monotonic_ns
            )
            or observation.observer_finished_elapsed_realtime_ms
            < observation.observer_started_elapsed_realtime_ms
        ):
            return False
        if type(observation) is observer.ObserverMembershipObservation:
            return (
                type(observation.query_contract_version) is int
                and 0 < observation.query_contract_version < 2**63
                and observation.identity_membership_revision > 0
                and observation.page_count > 0
                and self._prior_lookup_coverage(operation_id, observation)
                and len(set(observation.game_ids)) == len(observation.game_ids)
            )
        if type(observation) is observer.ObserverRetainedHistoryObservation:
            return (
                type(observation.job_run_ids) is tuple
                and len(set(observation.job_run_ids)) == len(observation.job_run_ids)
                and tuple(run_id for run_id, _ in observation.job_states) == observation.job_run_ids
            )
        detail = observation
        if (
            type(detail) is not observer.ObserverJobDetailObservation
            or not detail.job_run_id
            or detail.operation_type != "library_refresh"
            or len(set(detail.scan_run_ids)) != len(detail.scan_run_ids)
            or len(set(detail.scan_run_relations)) != len(detail.scan_run_relations)
        ):
            return False
        if operation_id in _PROGRESS_OPERATIONS and (
            type(detail.progress_phase) is not str
            or not detail.progress_phase
            or type(detail.progress_completed_units) is not int
            or detail.progress_completed_units < 0
            or type(detail.progress_total_units) is not int
            or detail.progress_total_units < detail.progress_completed_units
            or type(detail.progress_status_key) is not str
            or not detail.progress_status_key
        ):
            return False
        if not (
            self._product_root_partition_complete(detail)
            and self._product_exclusions_complete(detail)
            and self._product_scan_relations_complete(detail)
            and (operation_id not in _RELATION_OPERATIONS or detail.scan_run_relations)
        ):
            return False
        if operation_id == "and-05-45":
            # Operation-local classification can also be exercised without a
            # group. Group reduction separately requires the full Retry chain.
            return "and-05-36" not in self._operation_windows or self._successor_relationships_match(
                operation_id, detail
            )
        if operation_id in {"and-05-36", "and-05-37", "and-05-42"}:
            return self._successor_relationships_match(operation_id, detail)

        arrival_id = operation_id[:-2] + "08"
        arrival = self._product_identity_for(arrival_id)
        if arrival is None or not self._identity_matches_detail(arrival, detail):
            return False
        if operation_id != arrival_id:
            captured = self._p_for(observer.ObserverJobDetailObservation, arrival_id)
            if captured is None or not self._same_job_relationships(captured, detail):
                return False
        if operation_id in {"and-04-15", "and-05-19"}:
            current = self._product_identity_for(operation_id)
            return bool(
                current is not None
                and current.frozen_scope_ref == arrival.frozen_scope_ref
                and self._identity_matches_detail(current, detail)
            )
        if operation_id in {"and-05-34", "and-05-35"}:
            if (
                detail.can_retry is not True
                or _recovery_state_from_product(detail.state) not in lifecycle_oracle.RETRY_ELIGIBLE_STATES
                or detail.retry_source_job_run_id is not None
                or detail.retry_successor_job_run_id is not None
            ):
                return False
        if operation_id == "and-05-35":
            original = self._product_identity_for("and-05-19")
            recovered = self._p_for(observer.ObserverJobDetailObservation, "and-05-34")
            return bool(
                original is not None and self._product_source_complete("and-05-19")
                and recovered is not None and self._product_source_complete("and-05-34")
                and detail.state == recovered.state
                and set(detail.scan_run_relations) == set(recovered.scan_run_relations)
                and lifecycle_oracle.validate_retry_precondition(
                    self._product_identity_for(operation_id),
                    expected_parent_ref=original.parent_run_ref,
                    expected_scope_ref=original.frozen_scope_ref,
                    expected_requested_root_refs=original.requested_root_refs,
                    expected_admitted_root_refs=original.admitted_root_refs,
                    expected_excluded_root_refs=original.excluded_root_refs,
                    expected_state=_recovery_state_from_product(recovered.state),
                    expected_scan_run_relations=original.scan_run_relations,
                ).outcome is _PASS
            )
        return True

    def _prior_lookup_coverage(
        self, operation_id: str, current: observer.ObserverMembershipObservation,
    ) -> bool:
        baseline_id = {"and-05-29": "and-05-12", "and-05-39": "and-05-29"}.get(operation_id)
        if baseline_id is None:
            return True
        baseline = self._p_for(observer.ObserverMembershipObservation, baseline_id)
        return bool(
            baseline is not None and self._product_source_complete(baseline_id)
            and set(current.prior_lookup_game_ids) == set(baseline.game_ids) - set(current.game_ids)
            and len(set(current.prior_lookup_game_ids)) == len(current.prior_lookup_game_ids)
            == len(current.prior_lookup_kinds)
        )

    @staticmethod
    def _prior_redirects_match(
        product: observer.ObserverMembershipObservation, ui: contract.LibrarySurfaceObservation,
    ) -> bool:
        if not product.prior_lookup_game_ids:
            return True
        continuity = ui.identity_continuity
        targets = product.prior_lookup_targets
        if (
            type(continuity) is not contract.GameIdContinuityObservation
            or not continuity.established()
            or len(targets) != len(product.prior_lookup_game_ids)
            or len(targets) != len(product.prior_lookup_kinds)
        ):
            return False
        redirects = {item.source_game_id: item.canonical_game_id for item in continuity.redirects}
        return all(
            kind == "Redirected" and target in product.game_ids and redirects.get(prior) == target
            for prior, kind, target in zip(
                product.prior_lookup_game_ids, product.prior_lookup_kinds, targets, strict=True
            )
        )

    @staticmethod
    def _identity_matches_detail(
        identity: contract.JobIdentityObservation, detail: observer.ObserverJobDetailObservation,
    ) -> bool:
        return bool(
            identity.scan_relationships_complete()
            and identity.parent_run_ref == detail.job_run_id
            and identity.root_scope_matches(
                detail.requested_root_ids, detail.admitted_root_ids, detail.excluded_root_ids
            )
            and {row[:3] for row in detail.scan_run_relations} == {
                (row.scan_run_ref, row.parent_run_ref, row.root_ref)
                for row in identity.scan_run_relations
            }
        )

    @staticmethod
    def _same_job_relationships(
        first: observer.ObserverJobDetailObservation, current: observer.ObserverJobDetailObservation,
    ) -> bool:
        return (
            first.job_run_id == current.job_run_id
            and first.retry_source_job_run_id == current.retry_source_job_run_id
            and first.retry_successor_job_run_id == current.retry_successor_job_run_id
            and set(first.requested_root_ids) == set(current.requested_root_ids)
            and set(first.admitted_root_ids) == set(current.admitted_root_ids)
            and set(first.excluded_root_ids) == set(current.excluded_root_ids)
            and set(first.exclusions) == set(current.exclusions)
            and {row[:3] for row in first.scan_run_relations}
            == {row[:3] for row in current.scan_run_relations}
        )

    def _successor_relationships_match(
        self, operation_id: str, detail: observer.ObserverJobDetailObservation,
    ) -> bool:
        if operation_id != "and-05-36":
            captured = self._p_for(observer.ObserverJobDetailObservation, "and-05-36")
            if not (
                captured is not None and self._product_source_complete("and-05-36")
                and self._same_job_relationships(captured, detail)
            ):
                return False
            if operation_id != "and-05-37":
                return True
        identity = self._product_identity_for(operation_id)
        original = self._product_identity_for("and-05-19")
        source = self._p_for(observer.ObserverJobDetailObservation, "and-05-34")
        return bool(
            source is not None and self._product_source_complete("and-05-34")
            and original is not None and self._product_source_complete("and-05-19")
            and identity is not None and identity.retry_complete()
            and identity.retry_relation_lookup_completed is True
            and identity.retry_lookup_source_run_ref == source.job_run_id
            and identity.frozen_scope_ref == original.frozen_scope_ref
            and self._identity_matches_detail(identity, source)
            and (operation_id != "and-05-37" or self._product_ui_facts_correlate(operation_id))
            and detail.job_run_id == identity.successor_run_ref
            and detail.retry_source_job_run_id == source.job_run_id
            and detail.retry_successor_job_run_id is None
            and set(detail.requested_root_ids) == set(source.requested_root_ids)
            and set(detail.admitted_root_ids) == set(identity.successor_admitted_root_refs)
            and set(detail.excluded_root_ids) == set(identity.successor_excluded_root_refs)
            and {(item.library_root_id, item.reason) for item in detail.exclusions}
            == {(item.root_ref, item.reason.value) for item in identity.successor_exclusions}
            and {row[:3] for row in detail.scan_run_relations} == {
                (row.scan_run_ref, row.parent_run_ref, row.root_ref)
                for row in identity.successor_scan_run_relations
            }
        )

    @staticmethod
    def _product_root_partition_complete(
        detail: observer.ObserverJobDetailObservation,
    ) -> bool:
        requested = detail.requested_root_ids
        admitted = detail.admitted_root_ids
        excluded = detail.excluded_root_ids
        return bool(
            type(requested) is tuple
            and type(admitted) is tuple
            and type(excluded) is tuple
            and len(set(requested)) == len(requested)
            and len(set(admitted)) == len(admitted)
            and len(set(excluded)) == len(excluded)
            and set(admitted).isdisjoint(excluded)
            and set(requested) == set(admitted) | set(excluded)
        )

    @staticmethod
    def _product_exclusions_complete(
        detail: observer.ObserverJobDetailObservation,
    ) -> bool:
        exclusions = detail.exclusions
        if type(exclusions) is not tuple or any(
            type(item) is not observer.ObserverRootExclusionObservation
            or item.reason not in {
                "already_scanning", "no_longer_configured",
                "invalid_configuration",
            }
            or (
                item.application_error_sha256 is not None
                and _HEX64.fullmatch(item.application_error_sha256) is None
            )
            or (
                (item.reason == "invalid_configuration")
                != (item.application_error_sha256 is not None)
            )
            for item in exclusions
        ):
            return False
        roots = tuple(item.library_root_id for item in exclusions)
        return (
            len(set(roots)) == len(roots)
            and set(roots) == set(detail.excluded_root_ids)
        )

    @staticmethod
    def _product_scan_relations_complete(
        detail: observer.ObserverJobDetailObservation,
    ) -> bool:
        relations = detail.scan_run_relations
        if type(relations) is not tuple:
            return False
        scan_ids = tuple(relation[0] for relation in relations)
        root_ids = tuple(relation[2] for relation in relations)
        return bool(
            len(relations) == len(detail.admitted_root_ids)
            and len(set(scan_ids)) == len(scan_ids)
            and set(scan_ids) == set(detail.scan_run_ids)
            and len(set(root_ids)) == len(root_ids)
            and set(root_ids) == set(detail.admitted_root_ids)
            and all(
                relation[1] == detail.job_run_id
                and relation[2] in detail.requested_root_ids
                for relation in relations
            )
        )

    def _recovery_parent(self) -> str | None:
        """Revalidate the original arrival and its pre-stop ownership evidence."""
        for prior in ("and-05-08", "and-05-19"):
            if not self._host_result_event(prior) or not self._operation_sources_complete(prior):
                return None
        original = self._product_identity_for("and-05-19")
        return original.parent_run_ref if original is not None else None

    def _recovered_history_attributable(
        self, history: observer.ObserverRetainedHistoryObservation, selected: str | None
    ) -> bool:
        """Account for each retained refresh without requiring indefinite retention."""
        original = self._recovery_parent()
        baseline = self._baseline
        if (
            not original or selected != original or original not in history.job_run_ids
            or baseline is None or baseline.jobs_history_complete is not True
            or type(baseline.terminal_refresh_run_refs) is not tuple
            or self._host_authorization is None or self._host_authorization.no_reset_baseline is None
            or not self._host_result_event("and-05-05")
            or not self._operation_sources_complete("and-05-05")
        ):
            return False
        prior = self._p_for(observer.ObserverRetainedHistoryObservation, "and-05-05")
        if prior is None or original in prior.job_run_ids:
            return False
        admitted = set(baseline.terminal_refresh_run_refs)
        if admitted != set(prior.job_run_ids):
            return False
        # Only the admitted refresh subset of the host's job inventory is relevant.
        authorized_states = dict(self._host_authorization.no_reset_baseline.job_states)
        prior_states = dict(prior.job_states)
        return all(
            run == original or (
                run in admitted and authorized_states.get(run) == prior_states.get(run) == state
            )
            for run, state in history.job_states
        )

    def _product_ui_facts_correlate(self, operation_id: str) -> bool:
        if operation_id == "and-05-44":
            product = self._p_for(
                observer.ObserverJobDetailObservation, "and-05-37"
            )
            action = self._ui_for(
                operation_id, UiActionObservation
            )
            return bool(
                type(product) is observer.ObserverJobDetailObservation
                and self._product_source_complete("and-05-37")
                and type(action) is UiActionObservation
                and action.action == "open_retry_successor_detail"
                and action.target_ref == product.job_run_id
            )
        if operation_id in _TERMINAL_PRODUCT_OPERATIONS:
            product = self._p_for(
                observer.ObserverJobDetailObservation, operation_id
            )
            detail = self._ui_for(
                operation_id, contract.RefreshDetailObservation
            )
            return bool(
                type(product) is observer.ObserverJobDetailObservation
                and type(detail) is contract.RefreshDetailObservation
                and detail.established()
                and detail.parent_run_ref == product.job_run_id
                and detail.state is _recovery_state_from_product(product.state)
            )
        if operation_id in _PROGRESS_UI_OPERATIONS:
            product = self._p_for(
                observer.ObserverJobDetailObservation, operation_id
            )
            ui = self._ui_for(
                operation_id, contract.RefreshProgressFacts
            )
            return bool(
                type(product) is observer.ObserverJobDetailObservation
                and type(ui) is contract.RefreshProgressFacts
                and self._progress_facts_match(product, ui)
            )
        kind = self._expected_product_type(operation_id)
        if kind is observer.ObserverMembershipObservation:
            product = self._p_for(kind, operation_id)
            ui = self._ui_for(
                operation_id, contract.LibrarySurfaceObservation
            )
            return bool(
                type(product) is observer.ObserverMembershipObservation
                and type(ui) is contract.LibrarySurfaceObservation
                and ui.established()
                and ui.membership_identity_complete()
                and product.member_contradictions == 0
                and product.prior_lookup_contradictions == 0
                and (operation_id not in {"and-05-29", "and-05-39"}
                     or self._prior_redirects_match(product, ui))
                and len(product.member_identity_groups) == len(product.game_ids)
                and ui.membership_count == len(product.game_ids)
                and set(ui.membership_ids or ()) == set(product.game_ids)
            )
        if kind is observer.ObserverRetainedHistoryObservation:
            product = self._p_for(kind, operation_id)
            ui = self._ui_for(operation_id, contract.JobsSurfaceObservation)
            return bool(
                type(product) is observer.ObserverRetainedHistoryObservation
                and type(ui) is contract.JobsSurfaceObservation
                and ui.established()
                and (operation_id != "and-05-31" or (
                    all(_recovery_state_from_product(state) in contract.TERMINAL_STATES
                        for _, state in product.job_states)
                    and self._recovered_history_attributable(product, ui.parent_run_ref)
                    and ui.state is _recovery_state_from_product(
                        dict(product.job_states)[ui.parent_run_ref]
                    )
                ))
                and ui.refresh_row_count == len(product.job_run_ids)
                and set(ui.terminal_refresh_run_refs or ())
                == set(product.job_run_ids)
            )
        if operation_id in _IDENTITY_OPERATIONS:
            product_operation_id = _PRODUCT_SOURCE_CORRELATIONS.get(
                operation_id, operation_id
            )
            product = self._p_for(
                observer.ObserverJobDetailObservation, product_operation_id
            )
            if operation_id == "and-05-35":
                source_detail = self._ui_for(
                    operation_id, contract.RefreshDetailObservation
                )
                retry_action = self._ui_for(
                    operation_id, UiActionObservation
                )
                product_event = next((
                    event for event in self._product_events
                    if event.operation_id == operation_id
                    and event.observation is product
                ), None)
                detail_event = next((
                    event for event in self._ui_events
                    if event.operation_id == operation_id
                    and event.observation is source_detail
                ), None)
                action_event = next((
                    event for event in self._ui_events
                    if event.operation_id == operation_id
                    and event.observation is retry_action
                ), None)
                intent_event = next((
                    event for event in self._host_events
                    if event.operation_id == operation_id
                    and event.assertion_key == operation_id + ":intent"
                ), None)
                return bool(
                    type(product) is observer.ObserverJobDetailObservation
                    and self._product_source_complete(operation_id)
                    and type(source_detail)
                    is contract.RefreshDetailObservation
                    and source_detail.established()
                    and source_detail.parent_run_ref == product.job_run_id
                    and source_detail.state
                    is _recovery_state_from_product(product.state)
                    and source_detail.retry_control_count == 1
                    and source_detail.retry_successor_run_ref is None
                    and product.retry_source_job_run_id is None
                    and product.retry_successor_job_run_id is None
                    and product_event is not None
                    and detail_event is not None
                    and detail_event.host_received_monotonic_ns
                    < product_event.host_received_monotonic_ns
                    and (
                        intent_event is None
                        or product_event.host_received_monotonic_ns
                        < intent_event.host_monotonic_ns
                    )
                    and (
                        action_event is None
                        or (
                            type(retry_action) is UiActionObservation
                            and retry_action.action == "retry_library_refresh"
                            and retry_action.target_ref == product.job_run_id
                            and intent_event is not None
                            and product_event.host_received_monotonic_ns
                            < intent_event.host_monotonic_ns
                            and intent_event.host_monotonic_ns
                            < action_event.host_received_monotonic_ns
                        )
                    )
                )
            if operation_id in {"and-05-36", "and-05-37"}:
                detail = self._ui_for(
                    operation_id, contract.RefreshDetailObservation
                )
                return bool(
                    type(product) is observer.ObserverJobDetailObservation
                    and type(detail) is contract.RefreshDetailObservation
                    and detail.established()
                    and detail.parent_run_ref == product.job_run_id
                    and detail.state is _recovery_state_from_product(product.state)
                    and detail.retry_source_run_ref
                    == product.retry_source_job_run_id
                )
            return False

        if "P" not in _SOURCE_REQUIREMENTS.get(operation_id, ""):
            return True
        product = self._p_for(
            observer.ObserverJobDetailObservation, operation_id
        )
        if type(product) is not observer.ObserverJobDetailObservation:
            return False
        ui_events = [
            event.observation for event in self._ui_events
            if event.operation_id == operation_id
            and self._ui_for(operation_id, type(event.observation))
            is event.observation
        ]
        if not ui_events:
            return False
        state = _recovery_state_from_product(product.state)
        for ui in ui_events:
            if type(ui) is UiActionObservation:
                if ui.action in {"start_library_refresh", "observe_refresh_arrival"}:
                    if (
                        ui.action not in _UI_ACTION_ROUTES
                        or ui.selected_route
                        != _UI_ACTION_ROUTES[ui.action]
                    ):
                        return False
                continue
            if type(ui) is contract.RefreshDetailObservation:
                if (
                    not ui.established()
                    or ui.parent_run_ref != product.job_run_id
                    or ui.state is not state
                ):
                    return False
                if ui.progress is not None and not self._progress_facts_match(
                    product, ui.progress
                ):
                    return False
            elif type(ui) is contract.RefreshProgressFacts:
                if not self._progress_facts_match(product, ui):
                    return False
            elif type(ui) is contract.JobsSurfaceObservation:
                if ui.parent_run_ref is not None and (
                    ui.parent_run_ref != product.job_run_id
                    or ui.state is not state
                ):
                    return False
            elif type(ui) is contract.LibrarySurfaceObservation:
                if type(ui.refresh_active) is bool and (
                    ui.refresh_active
                    != (state is contract.RecoveryState.ACTIVE)
                ):
                    return False
            elif type(ui) is contract.ScanRootObservation:
                if ui.scan_run_ref is not None and not any(
                    relation[0] == ui.scan_run_ref
                    and relation[1] == product.job_run_id
                    and relation[2] == ui.root_ref
                    and (operation_id != "and-05-42" or (
                        (ui.active_scan_identified() and relation[3] == "running")
                        or (ui.historical_last_scan_identified() and relation[3] == ui.last_scan_state)
                    ))
                    and (ui.scan_parent_run_ref is None
                         or ui.scan_parent_run_ref == product.job_run_id)
                    for relation in product.scan_run_relations
                ):
                    return False
            elif type(ui) is contract.ScanRunObservation:
                if not any(
                    relation[0] == ui.scan_run_ref
                    and relation[1] == ui.parent_run_ref == product.job_run_id
                    and relation[2] == ui.root_ref
                    and relation[3] == ui.scan_state
                    and ui.parent_state is state
                    for relation in product.scan_run_relations
                ):
                    return False
        return True

    def _progress_facts_match(
        self,
        product: observer.ObserverJobDetailObservation,
        ui: contract.RefreshProgressFacts,
    ) -> bool:
        arrival = self._product_identity_for(product.operation_id[:-2] + "08")
        return (
            arrival is not None and arrival.parent_identity_complete()
            and ui.parent_run_ref == product.job_run_id == arrival.parent_run_ref
            and (product.operation_id not in _PROGRESS_OPERATIONS
                 or _recovery_state_from_product(product.state) in contract.ACTIVE_STATES)
            and ui.phase == product.progress_phase
            and ui.completed_units == product.progress_completed_units
            and ui.total_units == product.progress_total_units
            and ui.status_key == product.progress_status_key
        )

    def pre_effect_source_prerequisite(
        self, operation: OperationAuthorization
    ) -> lifecycle_oracle.OracleResult:
        """Require independent source observations before Retry or force-stop."""
        if not self._operation_grant_matches(operation):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "pre_effect_operation_grant_mismatch"
            )
        operation_id = operation.operation_id
        required = _SOURCE_REQUIREMENTS.get(operation_id, "")
        if operation_id in _UI_FIRST_PRODUCT_OPERATIONS and (
            any(
                self._ui_for(operation_id, kind) is None
                for kind in _UI_OBSERVATION_TYPES.get(operation_id, ())
            )
            or ("U" in required and not self._ui_source_complete(
                operation_id, require_action=False
            ))
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "pre_effect_ui_evidence_incomplete"
            )
        self.acquire_product_observations(operation)
        if operation_id in _OS_ARTIFACT_OPERATIONS:
            self.acquire_os_artifact_observation(operation)
        if "P" in required and not self._product_source_complete(operation_id):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "pre_effect_product_evidence_incomplete"
            )
        for kind in _UI_OBSERVATION_TYPES.get(operation_id, ()):
            if self._ui_for(operation_id, kind) is None:
                return lifecycle_oracle.OracleResult(
                    _BLOCKED, "pre_effect_ui_evidence_incomplete"
                )
        if (
            ("U" in required and not self._ui_source_complete(
                operation_id, require_action=False
            ))
            or ("O" in required and (
                self._os_artifact_for(operation_id) is None
                if operation_id in _OS_ARTIFACT_OPERATIONS
                else self._os_process_for(operation_id) is None
            ))
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "pre_effect_source_evidence_incomplete"
            )
        if self._context is not None and any(
            event.operation_id == operation_id
            and event.assertion_key == operation_id + ":intent"
            for event in self._host_events
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "pre_effect_evidence_not_before_intent"
            )
        if operation_id == "and-05-35" and any(
            not self._host_result_event(prior) or not self._operation_sources_complete(prior)
            for prior in ("and-05-27", "and-05-29", "and-05-31", "and-05-33", "and-05-34")
        ):
            return lifecycle_oracle.OracleResult(_BLOCKED, "retry_prerequisite_unverified")
        if operation_id == "and-05-20":
            if not self._host_result_event(operation_id):
                return lifecycle_oracle.OracleResult(
                    _BLOCKED, "pre_stop_guard_result_not_durable"
                )
            # The guard depends on the pre-loss membership, root, parent
            # detail and complete source partition. Never reacquire them.
            if any(
                not self._host_result_event(prior) or not self._operation_sources_complete(prior)
                for prior in ("and-05-12", "and-05-15", "and-05-18", "and-05-19")
            ):
                return lifecycle_oracle.OracleResult(_BLOCKED, "pre_stop_prerequisite_unverified")
        return self._operation_source_result(operation_id, require_action=False)

    def successor_terminal_outcomes(
        self,
        operation: OperationAuthorization,
        *,
        expected_run_id: str,
        ui_observation: object,
    ) -> tuple[lifecycle_oracle.OracleResult, lifecycle_oracle.OracleResult]:
        """Classify terminal and Retry success from exact P and U observations."""
        if (
            type(operation) is not OperationAuthorization
            or operation.operation_id not in _TERMINAL_PRODUCT_OPERATIONS
            or not self._operation_grant_matches(operation)
        ):
            blocked = lifecycle_oracle.OracleResult(
                _BLOCKED, "successor_operation_binding_missing"
            )
            return blocked, blocked
        operation_id = operation.operation_id
        window = self._operation_windows.get(operation_id)
        observed_at_ns = self._monotonic_ns()
        if (
            window is None
            or not window[0] <= observed_at_ns <= window[1]
        ):
            blocked = lifecycle_oracle.OracleResult(
                _BLOCKED, "successor_product_observation_outside_window"
            )
            return blocked, blocked
        self.acquire_product_observations(operation)
        outcomes = self._terminal_source_outcomes(
            operation_id, expected_run_id, ui_observation
        )
        if outcomes[0].code == "successor_identity_mismatch":
            self._verified_terminal_identity_failures[operation_id] = expected_run_id
        return outcomes

    def _terminal_source_outcomes(
        self, operation_id: str, expected_run_id: str, ui_observation: object,
    ) -> tuple[lifecycle_oracle.OracleResult, lifecycle_oracle.OracleResult]:
        """Replay the captured evidence without polling or consulting a later clock."""
        identity = self._successor_identity_outcome(
            operation_id, expected_run_id, ui_observation
        )
        if identity.outcome is not _PASS:
            return identity, identity
        if not self._product_source_complete(operation_id):
            blocked = lifecycle_oracle.OracleResult(
                _BLOCKED, "successor_product_state_or_provenance_incomplete"
            )
            return blocked, blocked
        if not self._ui_source_complete(
            operation_id, require_action=False
        ):
            blocked = lifecycle_oracle.OracleResult(
                _BLOCKED, "successor_terminal_sequence_incomplete"
            )
            return blocked, blocked
        product = self._p_for(observer.ObserverJobDetailObservation, operation_id)
        assert type(product) is observer.ObserverJobDetailObservation
        state = _recovery_state_from_product(product.state)
        if (
            state is None
            or type(ui_observation.state) is not contract.RecoveryState
            or ui_observation.state is not state
            or state not in contract.TERMINAL_STATES
        ):
            blocked = lifecycle_oracle.OracleResult(
                _BLOCKED, "successor_terminal_state_unestablished"
            )
            return blocked, blocked
        terminal = lifecycle_oracle.OracleResult(
            _PASS, "successor_sources_correlated"
        )
        if not self._terminal_foreground_complete(operation_id, ui_observation):
            terminal = lifecycle_oracle.OracleResult(
                _BLOCKED, "successor_foreground_continuity_unproven"
            )
        return terminal, lifecycle_oracle.retry_success_acceptance(state)

    def _successor_identity_outcome(
        self,
        operation_id: str,
        expected_run_id: str,
        ui_observation: object,
    ) -> lifecycle_oracle.OracleResult:
        """Classify identity from complete, independently bound P and U evidence."""
        product = self._p_for(
            observer.ObserverJobDetailObservation, operation_id
        )
        if (
            type(expected_run_id) is not str
            or not expected_run_id
            or type(product) is not observer.ObserverJobDetailObservation
            or type(ui_observation) is not contract.RefreshDetailObservation
            or not ui_observation.established()
            or self._ui_for(
                operation_id, contract.RefreshDetailObservation
            ) is not ui_observation
            or not self._ui_identity_source_complete(
                operation_id, ui_observation
            )
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "successor_identity_source_incomplete"
            )
        if product.job_run_id != ui_observation.parent_run_ref:
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "successor_source_identity_conflict"
            )
        state = _recovery_state_from_product(product.state)
        if (
            state is None
            or type(ui_observation.state) is not contract.RecoveryState
            or ui_observation.state is not state
            or state not in contract.ACTIVE_STATES | contract.TERMINAL_STATES
        ):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, "successor_identity_state_conflict"
            )
        if product.job_run_id != expected_run_id:
            return lifecycle_oracle.OracleResult(
                _FAILED, "successor_identity_mismatch"
            )
        return lifecycle_oracle.OracleResult(
            _PASS, "successor_identity_sources_correlated"
        )

    def _terminal_foreground_complete(
        self,
        operation_id: str,
        ui_observation: contract.RefreshDetailObservation,
    ) -> bool:
        if self._context is None:
            return False
        if self._os_process_for(operation_id) is None:
            return False
        events = self._bound_process_events(operation_id)
        details = [
            event for event in self._ui_events
            if event.operation_id == operation_id
            and type(event.observation) is contract.RefreshDetailObservation
        ]
        if (
            not details or details[-1].observation is not ui_observation
            or len(events) != 2 * len(details)
            or len({event.attempt_id for event in events}) != len(events)
            or any(
                not before.host_received_monotonic_ns
                < detail.host_received_monotonic_ns
                < after.host_received_monotonic_ns
                for before, detail, after in zip(events[::2], details, events[1::2], strict=True)
            )
        ):
            return False
        task_refs: set[str] = set()
        for event in events:
            observation = event.observation
            result = lifecycle_oracle.validate_process_observation(
                observation,
                expected_state=contract.ProcessState.PRESENT,
                expected_package=contract.JOB_LIFECYCLE_QUALIFICATION_PACKAGE,
            )
            if (
                result.outcome is not _PASS
                or observation.foreground_package
                != contract.JOB_LIFECYCLE_QUALIFICATION_PACKAGE
                or type(observation.task_continuity_ref) is not str
                or not observation.task_continuity_ref
            ):
                return False
            task_refs.add(observation.task_continuity_ref)
        return len(task_refs) == 1

    def _progress_pair_complete(self, operation_ids: tuple[str, ...]) -> bool:
        return self._progress_pair_result(operation_ids).outcome is _PASS

    def _progress_pair_result(
        self, operation_ids: tuple[str, ...]
    ) -> lifecycle_oracle.OracleResult:
        pairs = (
            ("and-04-09", "and-04-10"),
            ("and-05-09", "and-05-10"),
        )
        for first_id, second_id in pairs:
            if first_id not in operation_ids and second_id not in operation_ids:
                continue
            if first_id not in operation_ids or second_id not in operation_ids:
                return lifecycle_oracle.OracleResult(
                    _BLOCKED, "progress_pair_operation_coverage_incomplete"
                )
            first = self._p_for(observer.ObserverJobDetailObservation, first_id)
            second = self._p_for(observer.ObserverJobDetailObservation, second_id)
            first_ui = self._ui_for(first_id, contract.RefreshProgressFacts)
            second_ui = self._ui_for(second_id, contract.RefreshProgressFacts)
            if (
                type(first) is not observer.ObserverJobDetailObservation
                or type(second) is not observer.ObserverJobDetailObservation
                or type(first_ui) is not contract.RefreshProgressFacts
                or type(second_ui) is not contract.RefreshProgressFacts
                or first.job_run_id != second.job_run_id
                or first.progress_phase != second.progress_phase
                or first.progress_completed_units is None
                or second.progress_completed_units is None
                or first_ui.parent_run_ref != second_ui.parent_run_ref
                or first_ui.phase != second_ui.phase
                or type(first_ui.completed_units) is not int
                or type(second_ui.completed_units) is not int
                or not self._product_ui_facts_correlate(first_id)
                or not self._product_ui_facts_correlate(second_id)
            ):
                return lifecycle_oracle.OracleResult(
                    _BLOCKED, "progress_pair_source_evidence_incomplete"
                )
            first_h = next((
                event.host_monotonic_ns for event in self._host_events
                if event.operation_id == first_id
                and event.assertion_key == first_id + ":result"
                and self._event_in_operation_window(first_id, event.host_monotonic_ns)
            ), None)
            second_h = next((
                event.host_monotonic_ns for event in self._host_events
                if event.operation_id == second_id
                and event.assertion_key == second_id + ":result"
                and self._event_in_operation_window(second_id, event.host_monotonic_ns)
            ), None)
            if (
                type(first_h) is not int
                or type(second_h) is not int
                or second_h <= first_h
            ):
                return lifecycle_oracle.OracleResult(
                    _BLOCKED, "progress_pair_timing_unproven"
                )
            if (
                second.progress_completed_units
                <= first.progress_completed_units
                or second_ui.completed_units <= first_ui.completed_units
            ):
                return lifecycle_oracle.OracleResult(
                    _FAILED, "progress_pair_nonincreasing"
                )
        return lifecycle_oracle.OracleResult(_PASS, "progress_pair_verified")

    def _host_result_event(self, operation_id: str) -> bool:
        return (
            self._host_operation_complete(operation_id)
            and self._operation_outcome(operation_id) is _PASS
        )

    def _host_entries(self, operation_id: str) -> list[HostAssertionEvent]:
        """Reject the entire operation if any receipt has lost its binding."""
        if self._context is None or not self._append_integrity:
            return []
        prefix = operation_id + ":"
        entries = []
        for event in self._host_events:
            key = event.assertion_key
            matches_key = type(key) is str and key.startswith(prefix)
            if event.operation_id != operation_id and not matches_key:
                continue
            if not matches_key or event.operation_id != operation_id:
                return []
            request_id = admission._add_scan_alias("operation", f"{self._context[1]}:{key}")
            if (
                event.session_id != self._context[1]
                or event.authorization_sha256 != self._context[2]
                or event.artifact_sha256 != self._context[3]
                or event.attempt_id != request_id or event.request_id != request_id
                or not self._event_in_operation_window(operation_id, event.host_monotonic_ns)
            ):
                return []
            entries.append(event)
        return entries

    def _host_order_complete(
        self, operation_id: str, entries: list[HostAssertionEvent],
    ) -> bool:
        """Check local receipts only. Refresh arrival belongs to the next operation."""
        intent = next((
            event for event in entries if event.assertion_key == operation_id + ":intent"
        ), None)
        claims = [event for event in entries if event is not intent]
        if not claims:
            return False
        first_claim = min(event.host_monotonic_ns for event in claims)
        if intent is not None and intent.host_monotonic_ns >= first_claim:
            return False
        for receipts in (
            self._product_events, self._product_identity_events, self._ui_events,
            self._os_artifact_events, self._os_process_events,
        ):
            for index, event in enumerate(e for e in receipts if e.operation_id == operation_id):
                received = event.host_received_monotonic_ns
                if (
                    not self._event_in_operation_window(operation_id, received)
                    or received >= first_claim
                ):
                    return False
                if intent is None:
                    continue
                # Retry inspects the detail before dispatch. Foreground restoration
                # checks foreground both before and after dispatch.
                preflight = (
                    receipts is not self._ui_events
                    or (operation_id == "and-05-35"
                        and type(event.observation) is contract.RefreshDetailObservation)
                )
                if receipts is self._os_process_events and operation_id == "and-04-31":
                    preflight = index == 0
                if preflight and received >= intent.host_monotonic_ns:
                    return False
                if not preflight and received <= intent.host_monotonic_ns:
                    return False
        return True

    def _host_operation_complete(self, operation_id: str) -> bool:
        if self._host_authorization is None or operation_id not in self._operation_ids:
            return False
        if operation_id in _TERMINAL_PRODUCT_OPERATIONS:
            return self._terminal_claims(operation_id) is not None
        entries = self._host_entries(operation_id)
        by_key = {event.assertion_key: event for event in entries}
        result = by_key.get(operation_id + ":result")
        if (
            len(by_key) != len(entries) or result is None
            or result.outcome not in (_PASS, _FAILED, _BLOCKED)
            or not self._host_order_complete(operation_id, entries)
        ):
            return False
        operation = self._host_authorization.operations[self._operation_ids.index(operation_id)]
        intent = by_key.get(operation_id + ":intent")
        if intent is not None:
            if operation.category.value == "read_only" or intent.outcome is not _NOT_RUN:
                return False
        elif operation.category.value != "read_only":
            # A proven precondition failure can stop execution before intent.
            if (
                result.outcome is not _FAILED
                or any(
                    event.operation_id == operation_id
                    and type(event.observation) is UiActionObservation
                    for event in self._ui_events
                )
                or self._operation_source_result(operation_id).outcome is not _FAILED
            ):
                return False
        secondary = {
            "and-04-30": ("refresh-scanrun-attribution",),
            "and-05-15": ("root-preloss",),
            "and-05-27": ("root-recovery-persistence", "refresh-scanrun-attribution"),
            "and-05-29": ("process-recovery-persistence",),
            "and-05-39": ("post-retry-integrity",),
            "and-05-42": ("root-post-retry-integrity",),
        }.get(operation_id, ())
        if operation_id == "and-05-42":
            root = self._ui_for(operation_id, contract.ScanRootObservation)
            if root is not None and root.active_scan_identified():
                secondary += ("root-post-retry-active-scan",)
        allowed = {"intent", "result", *secondary}
        if any(key.split(":", 1)[1] not in allowed for key in by_key):
            return False
        for suffix in secondary:
            claim = by_key.get(operation_id + ":" + suffix)
            if claim is None:
                if result.outcome is _PASS:
                    return False
            elif claim.outcome is not result.outcome:
                return False
        return True

    def _operation_outcome(self, operation_id: str) -> evidence.AssertionOutcome:
        events = self._host_entries(operation_id)
        if not events and operation_id in self._operation_windows:
            return _BLOCKED
        outcomes = {event.outcome for event in events}
        for outcome in (_FAILED, _BLOCKED, _PASS):
            if outcome in outcomes:
                return outcome
        return _NOT_RUN

    def _oracle_history_consistent(
        self, operation_ids: tuple[str, ...]
    ) -> bool:
        for operation_id, result in self._oracle_results:
            if operation_id not in operation_ids:
                continue
            actual = self._operation_outcome(operation_id)
            expected = result.outcome
            if expected is _PASS and actual is not _PASS:
                # The independent source gate runs after the step oracle.
                if (
                    actual is not _FAILED
                    or self._operation_source_result(operation_id).outcome is not _FAILED
                ):
                    return False
            if expected is _FAILED and actual is not _FAILED:
                return False
            if expected is _BLOCKED and actual is not _BLOCKED:
                return False
            if expected is _NOT_RUN and actual is not _NOT_RUN:
                return False
        return True

    def _expected_successor(self) -> str | None:
        """Recover the Retry target from the relationship checks and detail action."""
        for prerequisite in (
            "and-05-27", "and-05-29", "and-05-34", "and-05-35",
            "and-05-36", "and-05-37", "and-05-44",
        ):
            if not (
                self._host_result_event(prerequisite)
                and self._operation_sources_complete(prerequisite)
            ):
                return None
        expected = None
        for operation_id in ("and-05-36", "and-05-37"):
            product = self._p_for(observer.ObserverJobDetailObservation, operation_id)
            if (
                type(product) is not observer.ObserverJobDetailObservation
                or not self._product_ui_facts_correlate(operation_id)
                or (expected is not None and product.job_run_id != expected)
            ):
                return None
            expected = product.job_run_id
        return expected

    def _terminal_claims(
        self, operation_id: str,
    ) -> tuple[lifecycle_oracle.OracleResult, lifecycle_oracle.OracleResult] | None:
        """Match each terminal claim and its closing journal entry to independent evidence."""
        if self._context is None or not self._append_integrity:
            return None
        expected = self._expected_successor()
        if expected is None:
            return None
        detail = self._ui_for(operation_id, contract.RefreshDetailObservation)
        terminal, retry = self._terminal_source_outcomes(operation_id, expected, detail)
        if terminal.code == "successor_identity_mismatch":
            if (
                self._verified_terminal_identity_failures.get(operation_id) != expected
                or not self._verified_terminal_identity_failure(operation_id)
            ):
                return None
        elif self._verified_terminal_identity_failures.get(operation_id) is not None:
            return None

        # A blocked executor closes the operation with its reason instead of :result.
        closing_key = "result"
        if _FAILED in (terminal.outcome, retry.outcome):
            result = _FAILED
        elif _BLOCKED in (terminal.outcome, retry.outcome):
            result = _BLOCKED
            closing_key = terminal.code if terminal.outcome is _BLOCKED else retry.code
        else:
            result = _PASS
        claims = (("terminal", terminal.outcome), ("retry-success", retry.outcome),
                  (closing_key, result))
        events = self._host_entries(operation_id)
        if len(events) != len(claims):
            return None
        for event, (suffix, outcome) in zip(events, claims):
            if event.assertion_key != operation_id + ":" + suffix or event.outcome is not outcome:
                return None
        if any(a.host_monotonic_ns > b.host_monotonic_ns for a, b in zip(events, events[1:])):
            return None

        # Both claims need the selected product and UI observations. Only a
        # positive terminal observation relies on foreground continuity.
        terminal_ns = events[0].host_monotonic_ns
        if any(
            event.operation_id == operation_id
            and event.host_received_monotonic_ns >= terminal_ns
            for event in (*self._product_events, *self._ui_events)
        ):
            return None
        if terminal.outcome is _PASS and any(
            event.host_received_monotonic_ns >= terminal_ns
            for event in self._bound_process_events(operation_id)
        ):
            return None
        return terminal, retry

    def _group_outcome(
        self, operation_ids: tuple[str, ...], *, code_prefix: str
    ) -> lifecycle_oracle.OracleResult:
        values = tuple(self._operation_outcome(item) for item in operation_ids)
        if not self._oracle_history_consistent(operation_ids):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, code_prefix + "_oracle_record_mismatch"
            )
        for operation_id in _TERMINAL_PRODUCT_OPERATIONS.intersection(operation_ids):
            if operation_id in self._operation_windows and self._terminal_claims(operation_id) is None:
                return lifecycle_oracle.OracleResult(
                    _BLOCKED, code_prefix + "_terminal_evidence_inconsistent"
                )
        if _FAILED in values:
            # Only a genuinely unattempted suffix may lack receipts.
            last = max(
                index for index, operation_id in enumerate(operation_ids)
                if operation_id in self._operation_windows or values[index] is not _NOT_RUN
            )
            executed = operation_ids[:last + 1]
            incomplete = lifecycle_oracle.OracleResult(
                _BLOCKED, code_prefix + "_source_evidence_incomplete"
            )
            check_progress = False
            for operation_id, value in zip(executed, values):
                if not self._host_operation_complete(operation_id):
                    return incomplete
                if value is _FAILED and (
                    operation_id in _TERMINAL_PRODUCT_OPERATIONS
                    or self._operation_source_result(operation_id).outcome is _FAILED
                ):
                    continue
                if (
                    value not in (_PASS, _FAILED)
                    or not self._operation_sources_complete(operation_id)
                ):
                    return incomplete
                if operation_id.endswith("-10"):
                    check_progress = True
            if check_progress and self._progress_pair_result(executed).outcome is _BLOCKED:
                return incomplete
            return lifecycle_oracle.OracleResult(_FAILED, code_prefix + "_failed")
        if not self._source_evidence_complete(operation_ids):
            return lifecycle_oracle.OracleResult(
                _BLOCKED, code_prefix + "_source_evidence_incomplete"
            )
        if any(value is _BLOCKED for value in values):
            return lifecycle_oracle.OracleResult(_BLOCKED, code_prefix + "_blocked")
        if values and all(value is _PASS for value in values):
            return lifecycle_oracle.OracleResult(_PASS, code_prefix + "_passed")
        if values and all(value is _NOT_RUN for value in values):
            return lifecycle_oracle.OracleResult(_NOT_RUN, code_prefix + "_not_run")
        return lifecycle_oracle.OracleResult(_BLOCKED, code_prefix + "_incomplete")

    def _early_navigation_failure(self) -> lifecycle_oracle.OracleResult | None:
        """A wrong destination can stop the plan before the Refresh gate runs."""
        attempted = tuple(item for item in self._operation_ids if item in self._operation_windows)
        if len(attempted) not in (2, 4, 6) or attempted != self._operation_ids[:len(attempted)]:
            return None
        operation_id = attempted[-1]
        if (
            self._operation_outcome(operation_id) is not _FAILED
            or not self._host_operation_complete(operation_id)
            or not any(
                event.assertion_key == operation_id + ":intent"
                for event in self._host_entries(operation_id)
            )
            or not self._oracle_history_consistent(attempted)
            or any(
                not self._host_result_event(item) or not self._operation_sources_complete(item)
                for item in attempted[:-1]
            )
        ):
            return None
        source = self._operation_source_result(operation_id)
        return source if source.outcome is _FAILED else None

    def reduce(self) -> InactiveQualificationResult | None:
        if not self._bound or self._context is None:
            return None
        scenario_id, session_id, _auth, _artifact, _plan = self._context
        g3 = (
            self._g3_gate_result
            if self._g3_checked and self._g3_gate_result is not None
            else lifecycle_oracle.OracleResult(
                _BLOCKED, "pre_refresh_g3_gate_not_recorded"
            )
        )
        if not self._manifest_verified:
            g3 = lifecycle_oracle.OracleResult(
                _BLOCKED, "host_execution_manifest_unverified"
            )
        elif not self._g3_checked:
            g3 = self._early_navigation_failure() or g3
        elif g3.outcome is _PASS and self._append_integrity:
            # Later records cannot repair or replace a missing pre-Refresh gate.
            if self.g3_prerequisite().outcome is not _PASS:
                g3 = lifecycle_oracle.OracleResult(_BLOCKED, "g3_receipts_inconsistent")
        if g3.outcome is _PASS:
            dependent_ids = self._operation_ids[6:]
            group = self._group_outcome(
                dependent_ids,
                code_prefix=("g4" if scenario_id == contract.JOB_LIFECYCLE_SCENARIO_AND_04 else "g5"),
            )
        else:
            group = lifecycle_oracle.OracleResult(
                _NOT_RUN, "dependent_group_not_run_after_g3"
            )
        not_run = lifecycle_oracle.OracleResult(_NOT_RUN, "not_applicable")
        terminal = not_run
        retry_success = not_run
        if scenario_id == contract.JOB_LIFECYCLE_SCENARIO_AND_05 and g3.outcome is _PASS:
            final_operation = self._operation_ids[-1]
            if final_operation in self._operation_windows:
                claims = self._terminal_claims(final_operation)
                if claims is None:
                    terminal = retry_success = lifecycle_oracle.OracleResult(
                        _BLOCKED, "terminal_evidence_inconsistent"
                    )
                else:
                    terminal, retry_success = claims
        if not self._manifest_verified:
            terminal = lifecycle_oracle.OracleResult(
                _BLOCKED, "host_execution_manifest_unverified"
            )
            retry_success = lifecycle_oracle.OracleResult(
                _BLOCKED, "host_execution_manifest_unverified"
            )
        return InactiveQualificationResult(
            scenario_id=scenario_id,
            session_id=session_id,
            authorization_sha256=self._context[2],
            artifact_sha256=self._context[3],
            execution_manifest_sha256=self._manifest_sha256,
            g3=g3,
            g4=(group if scenario_id == contract.JOB_LIFECYCLE_SCENARIO_AND_04 else not_run),
            g5=(group if scenario_id == contract.JOB_LIFECYCLE_SCENARIO_AND_05 else not_run),
            terminal_observation=terminal,
            retry_success=retry_success,
        )

def reduce_inactive_qualification_pair(
    and_04: InactiveQualificationResult,
    and_05: InactiveQualificationResult,
) -> InactiveQualificationPairResult:
    """Reduce independent sessions only when both qualify the same artifact."""
    if (
        type(and_04) is not InactiveQualificationResult
        or type(and_05) is not InactiveQualificationResult
        or and_04.scenario_id != contract.JOB_LIFECYCLE_SCENARIO_AND_04
        or and_05.scenario_id != contract.JOB_LIFECYCLE_SCENARIO_AND_05
        or and_04.session_id == and_05.session_id
        or and_04.authorization_sha256 == and_05.authorization_sha256
        or type(and_04.artifact_sha256) is not str
        or type(and_05.artifact_sha256) is not str
        or _HEX64.fullmatch(and_04.artifact_sha256) is None
        or _HEX64.fullmatch(and_05.artifact_sha256) is None
        or and_04.artifact_sha256 != and_05.artifact_sha256
    ):
        blocked = lifecycle_oracle.OracleResult(_BLOCKED, "independent_session_binding_invalid")
        return InactiveQualificationPairResult(
            artifact_sha256=None,
            and_04_g3=blocked,
            and_04_g4=blocked,
            and_05_g3=blocked,
            and_05_g5=blocked,
            terminal_observation=blocked,
            retry_success=blocked,
        )
    return InactiveQualificationPairResult(
        artifact_sha256=and_04.artifact_sha256,
        and_04_g3=and_04.g3,
        and_04_g4=and_04.g4,
        and_05_g3=and_05.g3,
        and_05_g5=and_05.g5,
        terminal_observation=and_05.terminal_observation,
        retry_success=and_05.retry_success,
    )
