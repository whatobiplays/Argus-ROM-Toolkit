"""Closed host-side evidence types for the inactive ObserverV1 successor.

The active readiness probe has its own wire and evidence profile. This module
parses only the separately authorized ObserverV1 successor exchange and keeps
its product observation distinct from UI, OS, and legacy lifecycle evidence.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
import re
import struct
from typing import Any, Iterable


PROTOCOL_ID = "argus.product-observer"
PROTOCOL_VERSION = 1
REQUEST_BODY_MAX_BYTES = 16_384
RESPONSE_BODY_MAX_BYTES = 33_554_432
REQUEST_FRAME_MAX_BYTES = REQUEST_BODY_MAX_BYTES + 4
RESPONSE_FRAME_MAX_BYTES = RESPONSE_BODY_MAX_BYTES + 4
SOURCE_ARTIFACT_MAX_BYTES = REQUEST_FRAME_MAX_BYTES + RESPONSE_FRAME_MAX_BYTES
C5_TERMINAL_ADD_SCAN_MAX_BYTES = SOURCE_ARTIFACT_MAX_BYTES
C5_FIXTURE_IDENTITY_MANIFEST_MAX_BYTES = 33_554_432
C5_FIXTURE_IDENTITY_MANIFEST_VERSION = 2
C5_FIXTURE_PRIVACY_MAX_VALUES = 75_000
C5_FIXTURE_PRIVACY_DISPLAY_MAX_BYTES = 4_096
C5_FIXTURE_PRIVACY_CONTEXT_MAX_BYTES = 1_024
C5_FIXTURE_BASELINE_MAX_BYTES = 4_096
C5_ADMISSION_WINDOW_MAX_BYTES = 4_096
C5_ADDITIONAL_SOURCE_MAX_BYTES = (
    C5_TERMINAL_ADD_SCAN_MAX_BYTES
    + C5_FIXTURE_IDENTITY_MANIFEST_MAX_BYTES
    + C5_FIXTURE_BASELINE_MAX_BYTES
    + C5_ADMISSION_WINDOW_MAX_BYTES
)
C5_TOTAL_SOURCE_MAX_BYTES = SOURCE_ARTIFACT_MAX_BYTES + C5_ADDITIONAL_SOURCE_MAX_BYTES
OBSERVER_MEMBERSHIP_PAGE_SIZE_V1 = 128
MEMBERSHIP_MAX_GAME_IDS = 25_000
MEMBERSHIP_MAX_PRIOR_IDS = 256
MEMBERSHIP_MAX_IDENTITIES_PER_GAME = 16
MEMBERSHIP_MAX_IDENTITIES = 75_000
FIXTURE_IDENTITY_MAX_GROUPS = 25_000
FIXTURE_IDENTITY_MAX_TUPLES = 75_000
MEMBERSHIP_MAX_CONTENT_ENTRIES = 100_000
MEMBERSHIP_MAX_REQUEST_BUDGET_MS = 90_000
READINESS_MAX_REQUEST_BUDGET_MS = 5_000
JOB_READ_MAX_REQUEST_BUDGET_MS = 2_000
RETAINED_HISTORY_MAX_JOBS = 512
RETAINED_HISTORY_MAX_ROOTS_PER_JOB = 16
RETAINED_HISTORY_MAX_ISSUES_PER_JOB = 128

_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_OPAQUE_TEXT = re.compile(r"[A-Za-z0-9._-]{1,256}\Z")
_OBSERVER_FAILURE_CODES = frozenset(
    {
        "Busy", "Cancelled", "TimedOut", "StaleLibraryView",
        "InvalidLibraryViewToken", "UnauthorizedPeer", "UnsupportedVersion",
        "UnsupportedOperation", "MalformedRequest", "IncompleteEvidence",
        "IncompleteHistory", "IncompleteMembership", "IntegrityConflict",
        "ResourceLimitExceeded", "NotReady", "InternalError",
        "ApplicationFailure",
    }
)
_OBSERVER_FAILURE_STAGES = frozenset(
    {"Accept", "AuthenticatePeer", "Parse", "Validate", "Read", "Assemble",
     "Serialize", "Cancel", "Transport"}
)
_PLATFORM_IDS = frozenset(
    {
        "NintendoGb", "NintendoGbc", "NintendoGba", "NintendoNes",
        "NintendoFds", "NintendoSnes", "NintendoN64", "NintendoNds",
        "Nintendo3ds", "SegaSms", "SegaGameGear", "SegaGenesis", "Sega32x",
        "NintendoGameCube", "NintendoWii", "SegaCd", "SegaSaturn",
        "SegaDreamcast", "SonyPlaystation", "SonyPlaystation2", "SonyPsp",
    }
)
_CONTENT_TYPES = frozenset(
    {
        "CartridgeImage", "MagneticDiskImage", "OpticalDiscCd",
        "OpticalDiscGd", "OpticalDiscDvd", "OpticalDiscGameCube",
        "OpticalDiscWii", "OpticalDiscUmd",
    }
)
_SAFE_CONTEXT_VALUES = {
    "stage": {"environment", "observability", "persistence"},
    "path_class": {"standard_application_data", "explicit_override"},
    "migration_outcome": {"applied", "already_current"},
    "platform": {"windows", "macos", "unix", "android"},
    "architecture": {"x86_64", "aarch64", "x86", "arm", "unknown"},
    "technical_class": {
        "configuration_invalid", "filesystem_permission_denied",
        "database_open_failed", "database_locked", "migration_failed",
        "incompatible_schema", "internal",
    },
    "failure_role": {"primary", "secondary"},
    "settings_domain": {"appearance"},
    "persisted_settings_reason": {"missing", "invalid_value", "mapping_failed"},
}
_SAFE_CONTEXT_ORDER = (
    "stage", "path_class", "migration_count", "schema_version",
    "migration_outcome", "application_version", "backend_version", "platform",
    "architecture", "technical_class", "failure_role", "settings_domain",
    "persisted_settings_reason",
)
_APPLICATION_ERROR_CATEGORIES = frozenset(
    {"validation", "persistence", "filesystem", "provider", "runtime",
     "configuration", "operation", "internal"}
)
_APPLICATION_ERROR_SEVERITIES = frozenset({"Info", "Warning", "Error", "Fatal"})
_APPLICATION_ERROR_RECOVERABILITY = frozenset(
    {"None", "Retry", "UserAction", "RestartRequired", "ManualIntervention"}
)
_APPLICATION_ERROR_RETRY_POLICIES = frozenset(
    {"Never", "Immediate", "Backoff", "UserInitiated"}
)
_APPLICATION_VERSION_FORBIDDEN = frozenset(
    {"password", "passwd", "secret", "token", "credential", "api_key",
     "apikey", "auth", "bearer", "private_key", "key", "select", "insert",
     "update", "delete", "pragma", "sqlite", "drop", "create", "alter"}
)
_SAFE_CONTEXT_FIELDS = frozenset(
    {
        "stage", "path_class", "migration_count", "schema_version",
        "migration_outcome", "application_version", "backend_version",
        "platform", "architecture", "technical_class", "failure_role",
        "settings_domain", "persisted_settings_reason",
    }
)


class ObserverEvidenceError(ValueError):
    """A bounded ObserverV1 message is missing, malformed, or inconsistent."""

    def __init__(self, code: str = "IncompleteEvidence", stage: str = "Validate"):
        self.code = code
        self.stage = stage
        super().__init__(code)


class ObserverTransportFailure(Exception):
    """Sanitized transport failure with exact bounded partial-response facts."""

    def __init__(
        self,
        code: str,
        stage: str,
        response_frame_sha256: str,
        response_body_bytes: int,
    ) -> None:
        allowed_codes = _OBSERVER_FAILURE_CODES | {"Disconnected"}
        if (
            type(code) is not str
            or code not in allowed_codes
            or code == "ApplicationFailure"
            or type(stage) is not str
            or stage not in _OBSERVER_FAILURE_STAGES
            or type(response_frame_sha256) is not str
            or _HEX64.fullmatch(response_frame_sha256) is None
            or type(response_body_bytes) is not int
            or not 0 <= response_body_bytes <= RESPONSE_BODY_MAX_BYTES
        ):
            raise ObserverEvidenceError("MalformedRequest", "Validate")
        self.code = code
        self.stage = stage
        self.response_frame_sha256 = response_frame_sha256
        self.response_body_bytes = response_body_bytes
        super().__init__(code)


@dataclass(frozen=True)
class ObserverWireIdentity:
    """Request, connection, and attempt identities for one exact exchange."""

    request_id: str
    connection_id: str
    attempt_id: str

    def __post_init__(self) -> None:
        values = (self.request_id, self.connection_id, self.attempt_id)
        if not all(type(value) is str and _HEX32.fullmatch(value) for value in values):
            raise ObserverEvidenceError("MalformedRequest", "Validate")
        if len(set(values)) != len(values) or "0" * 32 in values:
            raise ObserverEvidenceError("IntegrityConflict", "Validate")


@dataclass(frozen=True)
class ObserverReadinessObservation:
    """P-only readiness result from one exact ObserverV1 attempt."""

    identity: ObserverWireIdentity
    session_id: str
    session_authorization_sha256: str
    extension_sha256: str
    grant_ref: str
    operation_id: str
    assertion_key: str
    request_sha256: str
    response_sha256: str
    observer_started_elapsed_realtime_ms: int
    observer_finished_elapsed_realtime_ms: int
    state: str
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ObserverRootExclusionObservation:
    """One validated exclusion from an ObserverV1 job detail."""

    library_root_id: str
    reason: str
    active_job_run_id: str | None
    active_scan_run_id: str | None
    application_error_sha256: str | None


@dataclass(frozen=True)
class ObserverJobDetailObservation:
    """P-only complete LibraryRefresh detail from one ObserverV1 attempt."""

    identity: ObserverWireIdentity
    session_id: str
    session_authorization_sha256: str
    extension_sha256: str
    grant_ref: str
    operation_id: str
    assertion_key: str
    request_sha256: str
    response_sha256: str
    observer_started_elapsed_realtime_ms: int
    observer_finished_elapsed_realtime_ms: int
    job_run_id: str
    state: str
    operation_type: str
    requested_root_ids: tuple[str, ...]
    admitted_root_ids: tuple[str, ...]
    excluded_root_ids: tuple[str, ...]
    scan_run_ids: tuple[str, ...]
    retry_source_job_run_id: str | None
    retry_successor_job_run_id: str | None
    progress_phase: str | None
    progress_completed_units: int | None
    progress_total_units: int | None
    progress_status_key: str | None
    can_retry: bool
    scan_run_relations: tuple[tuple[str, str, str, str], ...]
    exclusions: tuple[ObserverRootExclusionObservation, ...] = ()
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ObserverRetainedHistoryObservation:
    """P-only complete retained-refresh snapshot from one ObserverV1 attempt."""

    identity: ObserverWireIdentity
    session_id: str
    session_authorization_sha256: str
    extension_sha256: str
    grant_ref: str
    operation_id: str
    assertion_key: str
    request_sha256: str
    response_sha256: str
    observer_started_elapsed_realtime_ms: int
    observer_finished_elapsed_realtime_ms: int
    snapshot_started_elapsed_realtime_ms: int
    snapshot_finished_elapsed_realtime_ms: int
    job_run_ids: tuple[str, ...]
    job_states: tuple[tuple[str, str], ...]
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ObserverMembershipObservation:
    """One closed product-owned membership result from a single attempt."""

    identity: ObserverWireIdentity
    session_id: str
    session_authorization_sha256: str
    extension_sha256: str
    owner_approval_sha256: str
    observer_approval_sha256: str
    fixture_manifest_sha256: str
    fixture_identity_manifest_sha256: str
    oracle_contract_sha256: str
    grant_ref: str
    operation_id: str
    assertion_key: str
    source_artifact_scope: str | None
    request_sha256: str
    response_sha256: str
    observer_started_elapsed_realtime_ms: int
    observer_finished_elapsed_realtime_ms: int
    identity_membership_revision: int
    query_contract_version: int
    page_count: int
    game_ids: tuple[str, ...]
    member_identity_groups: tuple[tuple[tuple[str, str, str, int, str], ...], ...]
    member_contradictions: int
    prior_lookup_contradictions: int
    prior_lookup_game_ids: tuple[str, ...] = ()
    prior_lookup_kinds: tuple[str, ...] = ()
    prior_lookup_targets: tuple[str | None, ...] = ()
    source_artifact_ref: str | None = None
    source_artifact_sha256: str | None = None
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ObserverFailureObservation:
    """One complete ObserverV1 failure response tied to its exact request."""

    identity: ObserverWireIdentity
    session_id: str
    session_authorization_sha256: str
    extension_sha256: str
    owner_approval_sha256: str
    observer_approval_sha256: str
    grant_ref: str
    operation_id: str
    assertion_key: str
    operation_kind: str
    code: str
    stage: str
    application_error: dict[str, object] | None
    request_sha256: str
    response_sha256: str
    request_body_bytes: int
    response_body_bytes: int
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ObserverAuthorizedRequest:
    """One request frame validated against a single owner-approved grant."""

    identity: ObserverWireIdentity
    session_id: str
    grant_ref: str
    operation_id: str
    assertion_key: str
    operation_kind: str
    remaining_budget_ms: int
    request_sha256: str
    request_body_bytes: int
    job_run_id: str | None
    prior_game_ids: tuple[str, ...]
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class HostAttemptFailureObservation:
    """Host-measured transport or process failure for one reserved attempt."""

    identity: ObserverWireIdentity
    session_id: str
    session_authorization_sha256: str
    extension_sha256: str
    owner_approval_sha256: str
    observer_approval_sha256: str
    grant_ref: str
    operation_id: str
    assertion_key: str
    operation_kind: str
    code: str
    stage: str
    request_sha256: str
    response_sha256: str
    request_body_bytes: int
    response_body_bytes: int
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class C5OracleOutcome:
    """Pure membership-oracle classification, before any durable publication."""

    outcome: str
    reason: str
    identity: ObserverWireIdentity | None = None
    session_id: str | None = None
    session_authorization_sha256: str | None = None
    extension_sha256: str | None = None
    owner_approval_sha256: str | None = None
    observer_approval_sha256: str | None = None
    grant_ref: str | None = None
    operation_id: str | None = None
    fixture_manifest_sha256: str | None = None
    fixture_identity_manifest_sha256: str | None = None
    oracle_contract_sha256: str | None = None
    request_sha256: str | None = None
    response_sha256: str | None = None
    fixture_identity_source_ref: str | None = None
    fixture_identity_source_sha256: str | None = None
    fixture_baseline_source_ref: str | None = None
    fixture_baseline_source_sha256: str | None = None
    terminal_source_ref: str | None = None
    terminal_source_sha256: str | None = None
    host_window_source_ref: str | None = None
    host_window_source_sha256: str | None = None
    terminal_grant_ref: str | None = None
    terminal_attempt_id: str | None = None
    terminal_request_sha256: str | None = None
    terminal_record_sha256: str | None = None
    source_artifact_ref: str | None = None
    source_artifact_sha256: str | None = None
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class C5TerminalAddScanObservation:
    """P-only terminal Add & Scan fact from one authorized Observer attempt."""

    session_id: str
    session_authorization_sha256: str
    operation_id: str
    job_run_id: str
    terminal_scan_state: str
    observer_attempt_id: str
    observer_response_sha256: str
    source_ref: str
    grant_ref: str = ""
    observer_request_sha256: str = ""
    source_sha256: str = ""
    source_record_sha256: str = ""
    operation_type: str = ""
    observer_operation_id: str = ""
    requested_root_ids: tuple[str, ...] = ()
    admitted_root_ids: tuple[str, ...] = ()
    excluded_root_ids: tuple[str, ...] = ()
    scan_runs: tuple[C5ScanRunObservation, ...] = ()
    retry_source_job_run_id: str | None = None
    retry_successor_job_run_id: str | None = None
    observer_started_elapsed_realtime_ms: int = 0
    observer_finished_elapsed_realtime_ms: int = 0
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class C5ScanRunObservation:
    """Sanitized child ScanRun facts with parent ownership and terminal timing."""

    scan_run_id: str
    job_run_id: str
    library_root_id: str
    status: str
    started_at_ms: int
    completed_at_ms: int
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class C5FixtureBaselineObservation:
    """H-only verification that the independently pinned fixture set is intact."""

    session_id: str
    session_authorization_sha256: str
    fixture_manifest_sha256: str
    fixture_set_sha256: str
    fixture_byte_inventory_sha256: str
    source_ref: str
    source_sha256: str
    intact: bool
    verifier_identity: str = ""
    verifier_version: str = ""
    verified_at_utc: str = ""
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class C5FixtureIdentityManifest:
    """Owner-approved fixture identity groups with independent byte provenance."""

    session_id: str
    session_authorization_sha256: str
    fixture_manifest_sha256: str
    fixture_set_sha256: str
    fixture_byte_inventory_sha256: str
    fixture_identity_manifest_sha256: str
    oracle_contract_sha256: str
    source_ref: str
    source_sha256: str
    owner_approval_sha256: str
    identity_groups: tuple[tuple[tuple[str, str, str, int, str], ...], ...]
    canonicalization_id: str = ""
    identity_scheme_revision: int = 0
    verifier_identity: str = ""
    verifier_version: str = ""
    relationship_facts: tuple[tuple[str, int, str], ...] = ()
    privacy_display_names: tuple[str, ...] = ()
    privacy_location_displays: tuple[str, ...] = ()
    privacy_context_values: tuple[str, ...] = ()
    _source_bytes: bytes = field(default=b"", repr=False, compare=False)
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class C5HostAdmissionWindow:
    """H-only timeline proving P was read after terminal state and before cleanup."""

    session_id: str
    session_authorization_sha256: str
    membership_attempt_id: str
    terminal_observed_host_monotonic_ns: int
    membership_started_host_monotonic_ns: int
    membership_finished_host_monotonic_ns: int
    cleanup_started_host_monotonic_ns: int | None
    membership_mutation_operation_ids: tuple[str, ...]
    source_ref: str
    source_sha256: str
    terminal_operation_id: str = ""
    terminal_observer_operation_id: str = ""
    terminal_grant_ref: str = ""
    terminal_attempt_id: str = ""
    terminal_job_run_id: str = ""
    membership_operation_id: str = ""
    ledger_session_id: str = ""
    ledger_record_count: int = 0
    ledger_head_sha256: str = ""
    terminal_record_sequence: int = 0
    membership_record_sequence: int = 0
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ObserverOperationGrant:
    """One exact ObserverV1 operation grant from the inactive extension."""

    grant_ref: str
    operation_id: str
    operation_scope: str
    assertion_key: str
    observer_operation: str
    request_scope_sha256: str
    authorized_prior_game_ids: tuple[str, ...]
    source_artifact_scope: str | None
    fixture_identity_manifest_sha256: str | None
    oracle_contract_sha256: str | None
    authorized_job_run_id: str | None = None
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ObserverAuthorizationExtension:
    """Separately versioned attempt budget bound to one active session digest."""

    record_version: int
    session_id: str
    session_authorization_sha256: str
    extension_sha256: str
    owner_approval_sha256: str
    observer_approval_sha256: str
    owner_identity: str
    attempt_count: int
    attempt_grants: tuple[ObserverOperationGrant, ...]
    approval_valid_from_utc: datetime
    approval_valid_until_utc: datetime


@dataclass(frozen=True)
class ObserverAuthorizedSession:
    """Validated base authorization, owner approval, and inactive extension."""

    authorization: Any
    owner_approval: Any
    extension: ObserverAuthorizationExtension
    _seal: object = field(default=None, repr=False, compare=False)


_GRANT_ASSERTION_RE = re.compile(r"(?:C5\.backend-membership\.complete|AND-(?:04|05)-[0-9]{2})\Z")
_OBSERVER_OPERATIONS = frozenset(
    {"Readiness", "GetJob", "RetainedLibraryRefreshHistory", "AllActiveLibraryMembership"}
)
_OBSERVER_AUTHORIZATION_SEAL = object()
_OBSERVER_FAILURE_SEAL = object()
_HOST_FAILURE_SEAL = object()
_OBSERVER_REQUEST_SEAL = object()
_OBSERVER_P_SUCCESS_SEAL = object()
_C5_SOURCE_SEAL = object()
_C5_OUTCOME_SEAL = object()


def _decode_private_document(encoded: bytes) -> dict[str, object]:
    _fail(type(encoded) is bytes and 0 < len(encoded) <= 64 * 1024,
          "ResourceLimitExceeded", "Parse")
    value = _decode_json_body(encoded, 64 * 1024)
    _fail(type(value) is dict, "MalformedRequest", "Parse")
    return value


def _private_text(value: object, maximum: int = 256) -> str:
    _fail(type(value) is str and 0 < len(value.encode("utf-8")) <= maximum
          and _OPAQUE_TEXT.fullmatch(value) is not None,
          "MalformedRequest", "Validate")
    return value


def _utc_timestamp(value: object) -> datetime:
    _fail(type(value) is str and len(value) == 20,
          "MalformedRequest", "Validate")
    try:
        result = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        raise ObserverEvidenceError("MalformedRequest", "Validate") from None
    return result


def _validate_observer_authorization_extension_bytes(
    authorization: object,
    owner_approval: object,
    session_id: str,
    extension_bytes: bytes,
    approval_bytes: bytes,
    *,
    now: datetime | None = None,
) -> ObserverAuthorizedSession:
    """Load the inactive extension only with both verified owner bindings.

    The active ``SessionAuthorization`` and its existing ``OwnerApproval`` keep
    their closed schema. A second closed record approves the extension digest.
    """
    from . import manifest

    _fail(
        type(authorization) is manifest.SessionAuthorization
        and manifest._is_loaded_session_authorization(authorization)
        and type(owner_approval) is manifest.OwnerApproval
        and manifest._is_loaded_owner_approval(owner_approval),
        "UnauthorizedPeer", "AuthenticatePeer",
    )
    _fail(owner_approval.authorization_sha256 == authorization.canonical_sha256
          and owner_approval.owner_identity == authorization.owner_identity,
          "IntegrityConflict", "Validate")
    instant = now or datetime.now(timezone.utc)
    _fail(instant.tzinfo is not None and instant.utcoffset().total_seconds() == 0
          and owner_approval.valid_from <= instant < owner_approval.valid_until,
          "UnauthorizedPeer", "AuthenticatePeer")
    _fail(type(session_id) is str and _HEX32.fullmatch(session_id) is not None,
          "MalformedRequest", "Validate")
    extension = _closed(
        _decode_private_document(extension_bytes),
        {"record_type", "record_version", "session_id",
         "session_authorization_sha256", "attempt_count", "attempt_grants"},
    )
    _fail(extension["record_type"] == "argus.observer.authorization-extension"
          and type(extension["record_version"]) is int
          and extension["record_version"] == 1,
          "UnsupportedVersion", "Validate")
    _fail(extension["session_id"] == session_id
          and extension["session_authorization_sha256"] == authorization.canonical_sha256,
          "IntegrityConflict", "Validate")
    grants_value = extension["attempt_grants"]
    attempt_count = _unsigned(extension["attempt_count"], 32, positive=True)
    _fail(type(grants_value) is list and len(grants_value) == attempt_count
          and attempt_count <= len(authorization.operations),
          "ResourceLimitExceeded", "Validate")
    operations = {operation.operation_id: operation for operation in authorization.operations}
    grants: list[ObserverOperationGrant] = []
    seen_grant_refs: set[str] = set()
    seen_operation_ids: set[str] = set()
    for grant_value in grants_value:
        grant = _closed(
            grant_value,
            {"grant_ref", "operation_id", "operation_scope", "assertion_key",
             "observer_operation", "request_scope", "source_artifact_scope",
             "fixture_identity_manifest_sha256", "oracle_contract_sha256"},
        )
        grant_ref = _private_text(grant["grant_ref"])
        operation_id = _private_text(grant["operation_id"])
        operation_scope = _private_text(grant["operation_scope"])
        assertion_key = grant["assertion_key"]
        observer_operation = grant["observer_operation"]
        _fail(grant_ref not in seen_grant_refs
              and type(assertion_key) is str
              and _GRANT_ASSERTION_RE.fullmatch(assertion_key) is not None
              and type(observer_operation) is str
              and observer_operation in _OBSERVER_OPERATIONS,
              "IntegrityConflict", "Validate")
        seen_grant_refs.add(grant_ref)
        operation = operations.get(operation_id)
        _fail(operation is not None
              and operation_id not in seen_operation_ids
              and (
                  operation.category is manifest.OperationCategory.READ_ONLY
                  or (
                      operation_id == "and-05-35"
                      and operation.category is manifest.OperationCategory.REFRESH
                      and observer_operation == "GetJob"
                  )
              ),
              "UnauthorizedPeer", "Validate")
        seen_operation_ids.add(operation_id)
        operation_arguments = dict(operation.arguments)
        scope_argument = (
            "observation"
            if operation.category is manifest.OperationCategory.READ_ONLY
            else "action"
        )
        if operation_id == "and-05-35":
            # This grant authorizes only the read-only GetJob exchange; the host
            # Refresh effect remains governed by its existing operation grant.
            _fail(
                authorization.scenario_ids == ("AND-05",)
                and operation.category is manifest.OperationCategory.REFRESH
                and observer_operation == "GetJob"
                and assertion_key == "AND-05-35"
                and grant["source_artifact_scope"] is None
                and grant["fixture_identity_manifest_sha256"] is None
                and grant["oracle_contract_sha256"] is None
                and operation_arguments.get("action") == "retry_library_refresh"
                and operation_scope == "retry_library_refresh",
                "UnauthorizedPeer", "Validate",
            )
        _fail(operation_arguments.get(scope_argument) == operation_scope,
              "IntegrityConflict", "Validate")
        if observer_operation == "AllActiveLibraryMembership":
            request_scope = _closed(
                grant["request_scope"], {"kind", "prior_game_ids"}
            )
            _fail(request_scope["kind"] == observer_operation,
                  "UnauthorizedPeer", "Validate")
            prior_values = request_scope["prior_game_ids"]
            _fail(type(prior_values) is list
                  and len(prior_values) <= MEMBERSHIP_MAX_PRIOR_IDS,
                  "ResourceLimitExceeded", "Validate")
            prior_ids = tuple(_game_id(value) for value in prior_values)
            _fail(len(set(prior_ids)) == len(prior_ids),
                  "IntegrityConflict", "Validate")
            source_scope = grant["source_artifact_scope"]
            _fail(
                source_scope is None
                or source_scope == "C5MembershipAndHostEvidenceV1",
                  "UnauthorizedPeer", "Validate")
        elif observer_operation == "GetJob":
            request_scope = _closed(
                grant["request_scope"], {"kind", "job_run_id"}
            )
            _fail(request_scope["kind"] == observer_operation,
                  "UnauthorizedPeer", "Validate")
            _game_id(request_scope["job_run_id"])
            prior_ids = ()
            source_scope = grant["source_artifact_scope"]
            _fail(
                source_scope is None or source_scope == "C5TerminalAddScanV1",
                "UnauthorizedPeer", "Validate",
            )
        else:
            request_scope = _closed(grant["request_scope"], {"kind"})
            _fail(request_scope["kind"] == observer_operation,
                  "UnauthorizedPeer", "Validate")
            prior_ids = ()
            source_scope = grant["source_artifact_scope"]
            _fail(source_scope is None, "UnauthorizedPeer", "Validate")
        _fail(
            assertion_key == "C5.backend-membership.complete"
            and observer_operation == "AllActiveLibraryMembership"
            and source_scope == "C5MembershipAndHostEvidenceV1"
            or assertion_key == "C5.backend-membership.complete"
            and observer_operation == "GetJob"
            and source_scope == "C5TerminalAddScanV1"
            or assertion_key != "C5.backend-membership.complete"
            and source_scope is None,
            "UnauthorizedPeer", "Validate",
        )
        fixture_identity_sha256 = grant["fixture_identity_manifest_sha256"]
        oracle_contract_sha256 = grant["oracle_contract_sha256"]
        if assertion_key == "C5.backend-membership.complete":
            _fail(
                type(fixture_identity_sha256) is str
                and _HEX64.fullmatch(fixture_identity_sha256) is not None
                and type(oracle_contract_sha256) is str
                and _HEX64.fullmatch(oracle_contract_sha256) is not None,
                "UnauthorizedPeer", "Validate",
            )
        else:
            _fail(fixture_identity_sha256 is None and oracle_contract_sha256 is None,
                  "UnauthorizedPeer", "Validate")
        scope_bytes = json.dumps(
            request_scope, ensure_ascii=True, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ).encode("ascii")
        scope_sha256 = hashlib.sha256(scope_bytes).hexdigest()
        if assertion_key == "C5.backend-membership.complete":
            if observer_operation == "AllActiveLibraryMembership":
                _fail(
                    operation_scope == "library_complete_membership",
                    "UnauthorizedPeer", "Validate",
                )
            else:
                _fail(
                    observer_operation == "GetJob"
                    and source_scope == "C5TerminalAddScanV1",
                    "UnauthorizedPeer", "Validate",
                )
        grants.append(ObserverOperationGrant(
            grant_ref, operation_id, operation_scope, assertion_key,
            observer_operation, scope_sha256, prior_ids, source_scope,
            fixture_identity_sha256, oracle_contract_sha256,
            (request_scope["job_run_id"] if observer_operation == "GetJob" else None),
            _OBSERVER_AUTHORIZATION_SEAL,
        ))
    _require_consistent_c5_pins(grants)
    extension_sha256 = hashlib.sha256(extension_bytes).hexdigest()
    approval = _closed(
        _decode_private_document(approval_bytes),
        {"record_type", "record_version", "session_authorization_sha256",
         "extension_sha256", "owner_approval_sha256", "owner_identity",
         "valid_from_utc", "valid_until_utc", "approval_ref"},
    )
    _fail(approval["record_type"] == "argus.observer.authorization-approval"
          and type(approval["record_version"]) is int
          and approval["record_version"] == 1,
          "UnsupportedVersion", "Validate")
    _fail(
        approval["session_authorization_sha256"] == authorization.canonical_sha256
        and approval["extension_sha256"] == extension_sha256
        and approval["owner_approval_sha256"] == owner_approval._source_bytes_sha256
        and approval["owner_identity"] == authorization.owner_identity,
        "IntegrityConflict", "Validate",
    )
    approval_ref = _private_text(approval["approval_ref"])
    valid_from = _utc_timestamp(approval["valid_from_utc"])
    valid_until = _utc_timestamp(approval["valid_until_utc"])
    _fail(authorization.issued_at <= valid_from < valid_until
          <= authorization.session_deadline
          and valid_from <= instant < valid_until,
          "UnauthorizedPeer", "AuthenticatePeer")
    approval_sha256 = hashlib.sha256(approval_bytes).hexdigest()
    extension_value = ObserverAuthorizationExtension(
        record_version=1,
        session_id=session_id,
        session_authorization_sha256=authorization.canonical_sha256,
        extension_sha256=extension_sha256,
        owner_approval_sha256=str(owner_approval._source_bytes_sha256),
        observer_approval_sha256=approval_sha256,
        owner_identity=authorization.owner_identity,
        attempt_count=attempt_count,
        attempt_grants=tuple(grants),
        approval_valid_from_utc=valid_from,
        approval_valid_until_utc=valid_until,
    )
    _fail(approval_ref != "", "MalformedRequest", "Validate")
    return ObserverAuthorizedSession(
        authorization, owner_approval, extension_value,
        _OBSERVER_AUTHORIZATION_SEAL,
    )


def require_live_observer_authorization(
    authorized_session: ObserverAuthorizedSession,
    now: datetime,
) -> None:
    """Reject a dispatch at or beyond any bound authorization expiry."""
    if (
        type(authorized_session) is not ObserverAuthorizedSession
        or authorized_session._seal is not _OBSERVER_AUTHORIZATION_SEAL
        or type(now) is not datetime
        or now.tzinfo is None
        or now.utcoffset() != timezone.utc.utcoffset(now)
    ):
        raise ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
    authorization = authorized_session.authorization
    owner_approval = authorized_session.owner_approval
    extension = authorized_session.extension
    if not (
        authorization.issued_at <= now < authorization.session_deadline
        and owner_approval.valid_from <= now < owner_approval.valid_until
        and extension.approval_valid_from_utc
        <= now
        < extension.approval_valid_until_utc
    ):
        raise ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")


def load_observer_authorization_extension(
    extension_path: Any,
    approval_path: Any,
    authorization: object,
    owner_approval: object,
    session_id: str,
    *,
    now: datetime | None = None,
) -> ObserverAuthorizedSession:
    """Read owner-private extension records and validate their exact bindings."""
    from . import manifest

    try:
        extension_bytes, _extension_directory, _extension_file = (
            manifest._read_private_approval_file(extension_path)
        )
        approval_bytes, _approval_directory, _approval_file = (
            manifest._read_private_approval_file(approval_path)
        )
    except (manifest.AuthorizationError, manifest.ApprovalError):
        raise ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer") from None
    return _validate_observer_authorization_extension_bytes(
        authorization,
        owner_approval,
        session_id,
        extension_bytes,
        approval_bytes,
        now=now,
    )


def _fail(ok: bool, code: str = "IncompleteEvidence", stage: str = "Validate") -> None:
    if not ok:
        raise ObserverEvidenceError(code, stage)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ObserverEvidenceError("MalformedRequest", "Parse")
        result[key] = value
    return result


def _reject_number(_value: str) -> None:
    raise ObserverEvidenceError("MalformedRequest", "Parse")


def _decode_json_body(body: bytes, maximum: int) -> object:
    _fail(type(body) is bytes and 0 < len(body) <= maximum,
          "ResourceLimitExceeded", "Parse")
    try:
        value = json.loads(
            body.decode("utf-8", errors="strict"),
            object_pairs_hook=_unique_object,
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
        count = 0

        def visit(node: object, depth: int) -> None:
            nonlocal count
            _fail(depth <= 12, "ResourceLimitExceeded", "Parse")
            if type(node) is dict:
                count += len(node)
                _fail(len(node) <= 32 and count <= 1_000_000,
                      "ResourceLimitExceeded", "Parse")
                for key, item in node.items():
                    _fail(type(key) is str, "MalformedRequest", "Parse")
                    visit(item, depth + 1)
            elif type(node) is list:
                _fail(len(node) <= 100_000, "ResourceLimitExceeded", "Parse")
                for item in node:
                    visit(item, depth + 1)
            elif type(node) is str:
                node.encode("utf-8", errors="strict")
            elif node is not None:
                _fail(type(node) in (bool, int), "MalformedRequest", "Parse")

        visit(value, 1)
        return value
    except ObserverEvidenceError:
        raise
    except (UnicodeError, ValueError, RecursionError, TypeError):
        raise ObserverEvidenceError("MalformedRequest", "Parse") from None


def _frame_body(frame: bytes, maximum: int) -> bytes:
    _fail(type(frame) is bytes and len(frame) >= 5,
          "MalformedRequest", "Parse")
    size = struct.unpack(">I", frame[:4])[0]
    _fail(0 < size <= maximum and len(frame) == size + 4,
          "ResourceLimitExceeded", "Parse")
    return frame[4:]


def _closed(document: object, fields: set[str]) -> dict[str, object]:
    _fail(type(document) is dict and set(document) == fields,
          "MalformedRequest", "Validate")
    return document


def _unsigned(value: object, bits: int, *, positive: bool = False) -> int:
    _fail(type(value) is int and 0 <= value < 2**bits and (not positive or value > 0),
          "MalformedRequest", "Validate")
    return value


def _signed(value: object, bits: int) -> int:
    _fail(type(value) is int and -(2 ** (bits - 1)) <= value < 2 ** (bits - 1),
          "MalformedRequest", "Validate")
    return value


def _dto_text(value: object, *, nullable: bool = False, maximum: int = 4096) -> str | None:
    if nullable and value is None:
        return None
    _fail(type(value) is str, "MalformedRequest", "Validate")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise ObserverEvidenceError("MalformedRequest", "Validate") from None
    _fail(size <= maximum, "ResourceLimitExceeded", "Validate")
    return value


def _nullable_digest(value: object) -> None:
    _fail(value is None or (type(value) is str and _HEX64.fullmatch(value) is not None),
          "MalformedRequest", "Validate")


def _game_id(value: object) -> str:
    _fail(type(value) is str and _HEX32.fullmatch(value) is not None,
          "MalformedRequest", "Validate")
    return value


def _enum(value: object, supported: frozenset[str]) -> str:
    _fail(type(value) is str and value in supported,
          "UnsupportedVersion", "Validate")
    return value


def _require_consistent_c5_pins(grants: Iterable[ObserverOperationGrant]) -> None:
    pins = {
        (grant.fixture_identity_manifest_sha256, grant.oracle_contract_sha256)
        for grant in grants if grant.assertion_key == "C5.backend-membership.complete"
    }
    _fail(len(pins) <= 1, "UnauthorizedPeer", "AuthenticatePeer")


def _authorized_grant(
    authorized_session: object,
    grant_ref: str,
    *,
    operation: str | None = None,
) -> ObserverOperationGrant:
    _fail(
        type(authorized_session) is ObserverAuthorizedSession
        and authorized_session._seal is _OBSERVER_AUTHORIZATION_SEAL,
        "UnauthorizedPeer", "AuthenticatePeer",
    )
    _private_text(grant_ref)
    matches = tuple(
        grant for grant in authorized_session.extension.attempt_grants
        if grant.grant_ref == grant_ref
    )
    _fail(len(matches) == 1, "UnauthorizedPeer", "AuthenticatePeer")
    grant = matches[0]
    _fail(type(grant) is ObserverOperationGrant
          and grant._seal is _OBSERVER_AUTHORIZATION_SEAL
          and (operation is None or grant.observer_operation == operation),
          "UnauthorizedPeer", "AuthenticatePeer")
    if grant.assertion_key == "C5.backend-membership.complete":
        _require_consistent_c5_pins(authorized_session.extension.attempt_grants)
    return grant


def _validate_application_error(value: object, *, game_not_found: bool = False) -> None:
    error = _closed(
        value,
        {"code", "category", "severity", "recoverability", "retryPolicy",
         "messageKey", "traceId", "safeContext"},
    )
    for field in ("code", "category", "severity", "recoverability", "retryPolicy",
                  "messageKey"):
        _fail(type(error[field]) is str and 0 < len(error[field]) <= 256,
              "MalformedRequest", "Validate")
        _dto_text(error[field], maximum=256)
    _fail(re.fullmatch(r"ARGUS\.V[0-9]+\.[A-Z0-9_]+(?:\.[A-Z0-9_]+)*", error["code"])
          is not None
          and error["category"] in _APPLICATION_ERROR_CATEGORIES
          and error["severity"] in _APPLICATION_ERROR_SEVERITIES
          and error["recoverability"] in _APPLICATION_ERROR_RECOVERABILITY
          and error["retryPolicy"] in _APPLICATION_ERROR_RETRY_POLICIES
          and re.fullmatch(r"errors(?:\.[a-z][a-z0-9_]*)+", error["messageKey"])
          is not None,
          "MalformedRequest", "Validate")
    _fail(type(error["traceId"]) is str and _HEX32.fullmatch(error["traceId"]) is not None
          and error["traceId"] != "0" * 32, "MalformedRequest", "Validate")
    context = error["safeContext"]
    _fail(type(context) is list and len(context) <= len(_SAFE_CONTEXT_ORDER),
          "MalformedRequest", "Validate")
    seen: set[str] = set()
    previous_index = -1
    for entry_value in context:
        entry = _closed(entry_value, {"field", "value"})
        field = entry["field"]
        value_text = entry["value"]
        _fail(type(field) is str and field in _SAFE_CONTEXT_FIELDS and field not in seen,
              "MalformedRequest", "Validate")
        index = _SAFE_CONTEXT_ORDER.index(field)
        _fail(index > previous_index, "MalformedRequest", "Validate")
        previous_index = index
        seen.add(field)
        _dto_text(value_text, maximum=256)
        if field in _SAFE_CONTEXT_VALUES:
            _fail(value_text in _SAFE_CONTEXT_VALUES[field],
                  "MalformedRequest", "Validate")
        elif field in {"migration_count", "schema_version"}:
            _fail(re.fullmatch(r"0|[1-9][0-9]*", value_text) is not None
                  and int(value_text) <= 2**32 - 1,
                  "MalformedRequest", "Validate")
        elif field in {"application_version", "backend_version"}:
            lowered = value_text.casefold()
            _fail(1 <= len(value_text.encode("utf-8")) <= 256
                  and re.fullmatch(r"[A-Za-z0-9.+_-]+", value_text) is not None
                  and not any(word in lowered for word in _APPLICATION_VERSION_FORBIDDEN),
                  "MalformedRequest", "Validate")
    if game_not_found:
        _fail(
            error["code"] == "ARGUS.V1.CONFIGURATION.GAME_NOT_FOUND"
            and error["safeContext"] == [],
            "MalformedRequest", "Validate",
        )


def _parse_membership_request(body: bytes, expected_identity: ObserverWireIdentity,
                              authorized_grant: ObserverOperationGrant) -> int:
    request = _closed(
        _decode_json_body(body, REQUEST_BODY_MAX_BYTES),
        {"protocol_id", "protocol_version", "request_id", "connection_id",
         "attempt_id", "remaining_budget_ms", "operation"},
    )
    _fail(request["protocol_id"] == PROTOCOL_ID
          and type(request["protocol_id"]) is str
          and type(request["protocol_version"]) is int
          and request["protocol_version"] == PROTOCOL_VERSION,
          "UnsupportedVersion", "Validate")
    identity = ObserverWireIdentity(
        request["request_id"], request["connection_id"], request["attempt_id"]
    )
    _fail(identity == expected_identity, "IntegrityConflict", "Validate")
    budget = _unsigned(request["remaining_budget_ms"], 32, positive=True)
    _fail(budget <= MEMBERSHIP_MAX_REQUEST_BUDGET_MS,
          "ResourceLimitExceeded", "Validate")
    operation = _closed(request["operation"], {"kind", "prior_game_ids"})
    _fail(operation["kind"] == "AllActiveLibraryMembership",
          "UnsupportedOperation", "Validate")
    prior = operation["prior_game_ids"]
    _fail(type(prior) is list and len(prior) <= MEMBERSHIP_MAX_PRIOR_IDS,
          "ResourceLimitExceeded", "Validate")
    prior_ids = tuple(_game_id(value) for value in prior)
    _fail(len(set(prior_ids)) == len(prior_ids), "MalformedRequest", "Validate")
    expected_scope = {
        "kind": "AllActiveLibraryMembership",
        "prior_game_ids": list(authorized_grant.authorized_prior_game_ids),
    }
    scope_bytes = json.dumps(
        expected_scope, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("ascii")
    _fail(hashlib.sha256(scope_bytes).hexdigest()
          == authorized_grant.request_scope_sha256
          and operation == expected_scope,
          "IntegrityConflict", "Validate")
    return budget


def parse_observer_request_frame(
    request_frame: bytes,
    *,
    expected_identity: ObserverWireIdentity,
    authorized_session: ObserverAuthorizedSession,
    grant_ref: str,
) -> ObserverAuthorizedRequest:
    """Validate one complete request against its exact grant and scope."""
    _fail(type(expected_identity) is ObserverWireIdentity,
          "IntegrityConflict", "Validate")
    grant = _authorized_grant(authorized_session, grant_ref)
    body = _frame_body(request_frame, REQUEST_BODY_MAX_BYTES)
    request = _closed(
        _decode_json_body(body, REQUEST_BODY_MAX_BYTES),
        {"protocol_id", "protocol_version", "request_id", "connection_id",
         "attempt_id", "remaining_budget_ms", "operation"},
    )
    _fail(request["protocol_id"] == PROTOCOL_ID
          and type(request["protocol_version"]) is int
          and request["protocol_version"] == PROTOCOL_VERSION,
          "UnsupportedVersion", "Validate")
    identity = ObserverWireIdentity(
        request["request_id"], request["connection_id"], request["attempt_id"]
    )
    _fail(identity == expected_identity, "IntegrityConflict", "Validate")
    operation_value = request["operation"]
    _fail(type(operation_value) is dict and type(operation_value.get("kind")) is str,
          "MalformedRequest", "Validate")
    operation_kind = operation_value["kind"]
    _fail(operation_kind == grant.observer_operation,
          "UnauthorizedPeer", "Validate")
    limits = {
        "Readiness": READINESS_MAX_REQUEST_BUDGET_MS,
        "GetJob": JOB_READ_MAX_REQUEST_BUDGET_MS,
        "RetainedLibraryRefreshHistory": JOB_READ_MAX_REQUEST_BUDGET_MS,
        "AllActiveLibraryMembership": MEMBERSHIP_MAX_REQUEST_BUDGET_MS,
    }
    maximum_budget = limits.get(operation_kind)
    _fail(maximum_budget is not None, "UnsupportedOperation", "Validate")
    budget = _unsigned(request["remaining_budget_ms"], 32, positive=True)
    _fail(budget <= maximum_budget, "ResourceLimitExceeded", "Validate")
    job_run_id: str | None = None
    prior_ids: tuple[str, ...] = ()
    if operation_kind == "AllActiveLibraryMembership":
        _parse_membership_request(body, expected_identity, grant)
        prior_ids = grant.authorized_prior_game_ids
    elif operation_kind == "GetJob":
        operation = _closed(operation_value, {"kind", "job_run_id"})
        job_run_id = _game_id(operation["job_run_id"])
        scope_document = {"kind": operation_kind, "job_run_id": job_run_id}
        scope_bytes = json.dumps(
            scope_document, ensure_ascii=True, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ).encode("ascii")
        _fail(hashlib.sha256(scope_bytes).hexdigest() == grant.request_scope_sha256,
              "IntegrityConflict", "Validate")
    else:
        operation = _closed(operation_value, {"kind"})
        scope_bytes = json.dumps(
            operation, ensure_ascii=True, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ).encode("ascii")
        _fail(hashlib.sha256(scope_bytes).hexdigest() == grant.request_scope_sha256,
              "IntegrityConflict", "Validate")
    return ObserverAuthorizedRequest(
        identity=identity,
        session_id=authorized_session.extension.session_id,
        grant_ref=grant.grant_ref,
        operation_id=grant.operation_id,
        assertion_key=grant.assertion_key,
        operation_kind=operation_kind,
        remaining_budget_ms=budget,
        request_sha256=hashlib.sha256(request_frame).hexdigest(),
        request_body_bytes=len(body),
        job_run_id=job_run_id,
        prior_game_ids=prior_ids,
        _seal=_OBSERVER_REQUEST_SEAL,
    )


def _identity_tuple(value: object) -> tuple[str, str, str, int, str]:
    identity = _closed(
        value,
        {"platformId", "contentType", "schemeId", "revision", "digest"},
    )
    _enum(identity["platformId"], _PLATFORM_IDS)
    _enum(identity["contentType"], _CONTENT_TYPES)
    scheme = identity["schemeId"]
    _fail(type(scheme) is str and _OPAQUE_TEXT.fullmatch(scheme) is not None,
          "MalformedRequest", "Validate")
    revision = _unsigned(identity["revision"], 32, positive=True)
    digest = identity["digest"]
    _fail(type(digest) is str and _HEX64.fullmatch(digest) is not None,
          "MalformedRequest", "Validate")
    return identity["platformId"], identity["contentType"], scheme, revision, digest


def _validate_game_detail(value: object, expected_game_id: str) -> None:
    """Check the closed GameDetailDto envelope used by direct prior lookups."""
    detail = _closed(
        value,
        {"gameId", "platformId", "lifecycle", "hydrationState", "fallbackTitle",
         "memberships", "content", "availabilityState", "resolvedMetadata",
         "resolvedArtwork"},
    )
    _fail(_game_id(detail["gameId"]) == expected_game_id
          and type(detail["platformId"]) is str
          and detail["platformId"] in _PLATFORM_IDS
          and type(detail["lifecycle"]) is str
          and detail["lifecycle"] in {"Active", "InactiveOrphan", "Redirected"}
          and type(detail["hydrationState"]) is str
          and detail["hydrationState"] in {
              "Hydrated", "PartiallyHydrated", "Unmatched", "Refreshing"
          }
          and type(detail["fallbackTitle"]) is str,
          "MalformedRequest", "Validate")
    _dto_text(detail["fallbackTitle"])
    _fail(type(detail["memberships"]) is list
          and len(detail["memberships"]) <= 16,
          "ResourceLimitExceeded", "Validate")
    _fail(type(detail["content"]) is list and len(detail["content"]) <= 16,
          "ResourceLimitExceeded", "Validate")
    _fail(type(detail["availabilityState"]) is str
          and detail["availabilityState"] in {
              "Available", "PartiallyUnavailable", "Unavailable", "InactiveOrphan"
          },
          "MalformedRequest", "Validate")
    _fail(detail["resolvedMetadata"] is None or type(detail["resolvedMetadata"]) is dict,
          "MalformedRequest", "Validate")
    _fail(detail["resolvedArtwork"] is None or type(detail["resolvedArtwork"]) is list,
          "MalformedRequest", "Validate")
    membership_ids: list[str] = []
    for membership_value in detail["memberships"]:
        membership = _closed(
            membership_value,
            {"gameContentId", "relationship", "groupingBasis", "groupingRevision"},
        )
        membership_ids.append(_game_id(membership["gameContentId"]))
        _fail(type(membership["relationship"]) is str
              and membership["relationship"] in {
                  "Primary", "Secondary", "PrimaryContent", "RegionalVariant",
                  "LanguageVariant", "RevisionVariant", "Disc",
                  "EquivalentReleaseRepresentation",
              }
              and type(membership["groupingBasis"]) is str
              and membership["groupingBasis"] in {
                  "ExactContentIdentity", "Provisional", "ExplicitRelationshipEvidence"
              },
              "MalformedRequest", "Validate")
        _unsigned(membership["groupingRevision"], 32)
    _fail(len(set(membership_ids)) == len(membership_ids),
          "MalformedRequest", "Validate")
    content_ids: list[str] = []
    for content_value in detail["content"]:
        content = _closed(
            content_value,
            {"gameContentId", "platformId", "contentType", "presence",
             "identification", "sourceCount", "identity", "provenance", "sources"},
        )
        content_ids.append(_game_id(content["gameContentId"]))
        _fail(type(content["platformId"]) is str
              and content["platformId"] in _PLATFORM_IDS
              and type(content["contentType"]) is str
              and content["contentType"] in _CONTENT_TYPES,
              "MalformedRequest", "Validate")
        _fail(type(content["presence"]) is str
              and content["presence"] in {
                  "Available", "PartiallyUnavailable", "Unavailable", "Orphaned"
              }
              and type(content["identification"]) is str
              and content["identification"] in {
                  "Identified", "NeedsReidentification", "Unidentified"
              },
              "MalformedRequest", "Validate")
        _unsigned(content["sourceCount"], 32)
        _fail(type(content["sources"]) is list and len(content["sources"]) <= 16,
              "ResourceLimitExceeded", "Validate")
        for source_value in content["sources"]:
            source = _closed(
                source_value,
                {"sourceEntryId", "librarySourceId", "sourceDisplayName",
                 "libraryRootId", "rootDisplayName", "safeLocationPresentation"},
            )
            for key in ("sourceEntryId", "librarySourceId", "libraryRootId"):
                _game_id(source[key])
            for key in ("sourceDisplayName", "rootDisplayName", "safeLocationPresentation"):
                _dto_text(source[key])
        identity = content["identity"]
        if identity is not None:
            identity_value = _closed(identity, {"schemeId", "revision", "digest"})
            _fail(type(identity_value["schemeId"]) is str
                  and _OPAQUE_TEXT.fullmatch(identity_value["schemeId"]) is not None
                  and type(identity_value["digest"]) is str
                  and _HEX64.fullmatch(identity_value["digest"]) is not None,
                  "MalformedRequest", "Validate")
            _unsigned(identity_value["revision"], 32, positive=True)
        provenance = content["provenance"]
        if provenance is not None:
            proof = _closed(
                provenance,
                {"sourceEntryId", "associationKey", "sourceFingerprint",
                 "derivedFingerprint", "lastObservedScanId", "members"},
            )
            _game_id(proof["sourceEntryId"])
            _dto_text(proof["associationKey"])
            _nullable_digest(proof["sourceFingerprint"])
            _nullable_digest(proof["derivedFingerprint"])
            _game_id(proof["lastObservedScanId"])
            _fail(type(proof["members"]) is list and len(proof["members"]) <= 32,
                  "ResourceLimitExceeded", "Validate")
            for member_value in proof["members"]:
                member = _closed(
                    member_value,
                    {"role", "associationKey", "sourceEntryId", "sourceFingerprint",
                     "derivedFingerprint", "lastObservedScanId"},
                )
                _fail(type(member["role"]) is str
                      and member["role"] in {
                          "primary", "descriptor", "required_data", "supporting"
                      },
                      "MalformedRequest", "Validate")
                _dto_text(member["associationKey"], nullable=True)
                _game_id(member["sourceEntryId"])
                _nullable_digest(member["sourceFingerprint"])
                _nullable_digest(member["derivedFingerprint"])
                _game_id(member["lastObservedScanId"])
        _fail(content["sourceCount"] == len(content["sources"]),
              "IncompleteEvidence", "Validate")
    _fail(len(set(content_ids)) == len(content_ids)
          and set(content_ids) == set(membership_ids),
          "MalformedRequest", "Validate")
    metadata = detail["resolvedMetadata"]
    if metadata is not None:
        metadata = _closed(
            metadata,
            {"displayTitle", "sortTitle", "description", "releaseDate", "developers",
             "publishers", "genres", "presentationRegion", "presentationLanguages",
             "fieldProvenance", "resolutionRevision", "resolvedAt", "providerId"},
        )
        for key in (
            "displayTitle", "sortTitle", "description", "releaseDate",
            "presentationRegion", "providerId",
        ):
            _dto_text(metadata[key], nullable=True)
        for key in ("developers", "publishers", "genres", "presentationLanguages"):
            _fail(type(metadata[key]) is list and len(metadata[key]) <= 16,
                  "ResourceLimitExceeded", "Validate")
            for text in metadata[key]:
                _dto_text(text)
        _fail(type(metadata["fieldProvenance"]) is list
              and len(metadata["fieldProvenance"]) <= 32,
              "ResourceLimitExceeded", "Validate")
        for field_value in metadata["fieldProvenance"]:
            field = _closed(field_value, {"field", "providerId", "externalGameId", "source"})
            _dto_text(field["field"], maximum=256)
            _dto_text(field["providerId"], nullable=True, maximum=256)
            _dto_text(field["externalGameId"], nullable=True, maximum=256)
            _dto_text(field["source"], maximum=256)
        _unsigned(metadata["resolutionRevision"], 64)
        _signed(metadata["resolvedAt"], 64)
    artwork = detail["resolvedArtwork"]
    _fail(artwork is None or (type(artwork) is list and len(artwork) <= 9),
          "ResourceLimitExceeded", "Validate")
    if artwork is not None:
        for item_value in artwork:
            item = _closed(
                item_value,
                {"artworkType", "referenceId", "assetId", "ordering",
                 "selectionReason", "resolutionRevision", "resolvedAt"},
            )
            for key in ("artworkType", "referenceId", "selectionReason"):
                _dto_text(item[key], maximum=256)
            _dto_text(item["assetId"], nullable=True, maximum=256)
            _unsigned(item["ordering"], 32)
            _unsigned(item["resolutionRevision"], 64)
            _signed(item["resolvedAt"], 64)


def _parse_membership_result(
    value: object,
    requested_prior_ids: tuple[str, ...],
    response_started: int,
    response_finished: int,
) -> tuple[
    tuple[int, int, int, tuple[str, ...],
          tuple[tuple[tuple[str, str, str, int, str], ...], ...],
          tuple[str, ...], tuple[str, ...], tuple[str | None, ...]],
    int, int,
]:
    result = _closed(
        value,
        {"query", "pageSize", "pageCount", "identityMembershipRevision",
         "identityViewContractVersion", "queryContractVersion", "gameIds",
         "memberIdentityBindings", "priorLookups"},
    )
    _fail(result["query"] == "AllActiveDisplayTitleAscendingV1",
          "UnsupportedOperation", "Validate")
    _fail(type(result["pageSize"]) is int
          and result["pageSize"] == OBSERVER_MEMBERSHIP_PAGE_SIZE_V1,
          "IntegrityConflict", "Validate")
    game_values = result["gameIds"]
    _fail(type(game_values) is list and len(game_values) <= MEMBERSHIP_MAX_GAME_IDS,
          "ResourceLimitExceeded", "Validate")
    game_ids = tuple(_game_id(value) for value in game_values)
    _fail(len(set(game_ids)) == len(game_ids), "IncompleteMembership", "Validate")
    expected_pages = max(1, (len(game_ids) + OBSERVER_MEMBERSHIP_PAGE_SIZE_V1 - 1)
                         // OBSERVER_MEMBERSHIP_PAGE_SIZE_V1)
    page_count = _unsigned(result["pageCount"], 64, positive=True)
    _fail(page_count == expected_pages and page_count <= 196,
          "IncompleteMembership", "Validate")
    revision = _unsigned(result["identityMembershipRevision"], 63, positive=True)
    _fail(_unsigned(result["identityViewContractVersion"], 32) == 2,
          "UnsupportedVersion", "Validate")
    query_version = _unsigned(result["queryContractVersion"], 63, positive=True)

    bindings = result["memberIdentityBindings"]
    _fail(type(bindings) is list and len(bindings) == len(game_ids),
          "IncompleteMembership", "Validate")
    groups: list[tuple[tuple[str, str, str, int, str], ...]] = []
    total_identities = 0
    contradictions = 0
    for expected_game_id, binding_value in zip(game_ids, bindings, strict=True):
        binding = _closed(binding_value, {"requestedGameId", "result"})
        _fail(_game_id(binding["requestedGameId"]) == expected_game_id,
              "IntegrityConflict", "Validate")
        member = binding["result"]
        _fail(type(member) is dict and type(member.get("kind")) is str,
              "IncompleteMembership", "Validate")
        kind = member["kind"]
        if kind == "Found":
            _closed(member, {"kind", "gameId", "lifecycle", "contentIdentities"})
            _fail(_game_id(member["gameId"]) == expected_game_id
                  and member["lifecycle"] == "Active",
                  "IncompleteMembership", "Validate")
            identities = member["contentIdentities"]
            _fail(type(identities) is list
                  and 0 < len(identities) <= MEMBERSHIP_MAX_IDENTITIES_PER_GAME,
                  "IncompleteMembership", "Validate")
            tuples = tuple(_identity_tuple(identity) for identity in identities)
            _fail(len(set(tuples)) == len(tuples), "IncompleteMembership", "Validate")
            total_identities += len(tuples)
            groups.append(tuple(sorted(tuples)))
        elif kind == "FoundNonActive":
            _closed(member, {"kind", "gameId", "lifecycle"})
            _fail(_game_id(member["gameId"]) == expected_game_id
                  and member["lifecycle"] == "InactiveOrphan",
                  "IncompleteMembership", "Validate")
            contradictions += 1
            groups.append(())
        elif kind == "Redirected":
            _closed(member, {"kind", "canonicalGameId"})
            _game_id(member["canonicalGameId"])
            contradictions += 1
            groups.append(())
        elif kind == "GameNotFound":
            _closed(member, {"kind", "applicationError"})
            _validate_application_error(member["applicationError"], game_not_found=True)
            contradictions += 1
            groups.append(())
        else:
            raise ObserverEvidenceError("UnsupportedVersion", "Validate")
    _fail(total_identities <= MEMBERSHIP_MAX_IDENTITIES,
          "ResourceLimitExceeded", "Validate")

    expected_priors = tuple(game_id for game_id in requested_prior_ids
                            if game_id not in set(game_ids))
    lookups = result["priorLookups"]
    _fail(type(lookups) is list and len(lookups) == len(expected_priors),
          "IncompleteMembership", "Validate")
    prior_contradictions = 0
    prior_kinds: list[str] = []
    prior_targets: list[str | None] = []
    for expected_game_id, lookup_value in zip(expected_priors, lookups, strict=True):
        lookup = _closed(lookup_value, {"requestedGameId", "result"})
        _fail(_game_id(lookup["requestedGameId"]) == expected_game_id,
              "IntegrityConflict", "Validate")
        prior = lookup["result"]
        _fail(type(prior) is dict and type(prior.get("kind")) is str,
              "IncompleteMembership", "Validate")
        kind = prior["kind"]
        prior_kinds.append(kind)
        prior_targets.append(prior.get("canonicalGameId") if kind == "Redirected" else None)
        if kind == "Redirected":
            _closed(prior, {"kind", "canonicalGameId"})
            target = _game_id(prior["canonicalGameId"])
            _fail(target in game_ids, "IncompleteMembership", "Validate")
        elif kind == "Found":
            _closed(prior, {"kind", "game"})
            _validate_game_detail(prior["game"], expected_game_id)
            prior_contradictions += 1
        elif kind == "GameNotFound":
            _closed(prior, {"kind", "applicationError"})
            _validate_application_error(prior["applicationError"], game_not_found=True)
            prior_contradictions += 1
        else:
            raise ObserverEvidenceError("UnsupportedVersion", "Validate")
    _fail(response_finished >= response_started,
          "IncompleteEvidence", "Validate")
    return (revision, query_version, page_count, game_ids, tuple(groups),
            expected_priors, tuple(prior_kinds), tuple(prior_targets)), \
        contradictions, prior_contradictions


def _nullable_signed(value: object, bits: int = 64) -> int | None:
    if value is None:
        return None
    return _signed(value, bits)


def _validate_c5_terminal_add_scan_detail(
    value: object,
    *,
    expected_job_run_id: str,
) -> tuple[str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...],
           tuple[tuple[str, str, str, str, int, int], ...], str | None, str | None]:
    """Validate the complete LibraryScan detail while discarding display data."""
    detail = _closed(value, {"job", "operationDetail"})
    job = _closed(
        detail["job"],
        {"jobRunId", "operationType", "state", "phase", "completedUnits",
         "totalUnits", "statusKey", "createdAtMs", "queuedAtMs", "startedAtMs",
         "terminalAtMs", "cancellationRequested", "controls",
         "boundedTerminalFailure"},
    )
    job_run_id = _game_id(job["jobRunId"])
    _fail(job_run_id == expected_job_run_id, "IntegrityConflict", "Validate")
    _fail(job["operationType"] == "library_scan",
          "UnsupportedOperation", "Validate")
    state = _enum(job["state"], frozenset({
        "queued", "preparing", "running", "completed", "completed_with_issues",
        "failed", "cancelled", "interrupted", "abandoned",
    }))
    _fail(state not in {"queued", "preparing", "running"}
          and job["terminalAtMs"] is not None,
          "IncompleteHistory", "Validate")
    _dto_text(job["phase"], nullable=True, maximum=256)
    for name in ("completedUnits", "totalUnits"):
        if job[name] is not None:
            _unsigned(job[name], 64)
    _dto_text(job["statusKey"], nullable=True, maximum=256)
    _signed(job["createdAtMs"], 64)
    for name in ("queuedAtMs", "startedAtMs", "terminalAtMs"):
        _nullable_signed(job[name], 64)
    _fail(type(job["cancellationRequested"]) is bool,
          "MalformedRequest", "Validate")
    controls = _closed(job["controls"], {"canCancel", "canRetry"})
    _fail(type(controls["canCancel"]) is bool
          and type(controls["canRetry"]) is bool,
          "MalformedRequest", "Validate")
    terminal_failure = job["boundedTerminalFailure"]
    if terminal_failure is not None:
        terminal_failure = _closed(terminal_failure, {"errorCode", "safeContext"})
        _dto_text(terminal_failure["errorCode"], nullable=True, maximum=256)
        _dto_text(terminal_failure["safeContext"], nullable=True, maximum=1024)

    operation = _closed(detail["operationDetail"], {"kind", "detail"})
    _fail(operation["kind"] == "LibraryScan", "UnsupportedOperation", "Validate")
    scan = _closed(
        operation["detail"],
        {"requestedRoots", "admittedRoots", "exclusions", "scanRuns", "progress",
         "retrySourceJobRunId", "retrySuccessorJobRunId"},
    )

    def roots(name: str) -> tuple[str, ...]:
        values = scan[name]
        _fail(type(values) is list
              and len(values) <= RETAINED_HISTORY_MAX_ROOTS_PER_JOB,
              "ResourceLimitExceeded", "Validate")
        output: list[str] = []
        for item_value in values:
            item = _closed(
                item_value, {"libraryRootId", "displayName", "safeLocationDisplay"}
            )
            output.append(_game_id(item["libraryRootId"]))
            _dto_text(item["displayName"], maximum=4096)
            _dto_text(item["safeLocationDisplay"], maximum=4096)
        _fail(len(set(output)) == len(output), "IncompleteHistory", "Validate")
        return tuple(output)

    requested = roots("requestedRoots")
    admitted = roots("admittedRoots")
    _fail(bool(requested) and set(admitted).issubset(requested),
          "IncompleteHistory", "Validate")

    exclusions_value = scan["exclusions"]
    _fail(type(exclusions_value) is list
          and len(exclusions_value) <= RETAINED_HISTORY_MAX_ROOTS_PER_JOB,
          "ResourceLimitExceeded", "Validate")
    exclusions: list[str] = []
    exclusion_reasons = frozenset({
        "already_scanning", "no_longer_configured", "invalid_configuration",
    })
    for exclusion_value in exclusions_value:
        exclusion = _closed(
            exclusion_value,
            {"libraryRootId", "reason", "activeJobRunId", "activeScanRunId",
             "applicationError"},
        )
        exclusions.append(_game_id(exclusion["libraryRootId"]))
        reason = _enum(exclusion["reason"], exclusion_reasons)
        for name in ("activeJobRunId", "activeScanRunId"):
            if exclusion[name] is not None:
                _game_id(exclusion[name])
        error = exclusion["applicationError"]
        if error is not None:
            _validate_application_error(error)
        _fail((reason == "invalid_configuration") == (error is not None),
              "IncompleteHistory", "Validate")
    _fail(len(set(exclusions)) == len(exclusions)
          and set(admitted).isdisjoint(exclusions)
          and set(admitted) | set(exclusions) == set(requested),
          "IncompleteHistory", "Validate")

    scan_values = scan["scanRuns"]
    _fail(type(scan_values) is list
          and len(scan_values) <= RETAINED_HISTORY_MAX_ROOTS_PER_JOB,
          "ResourceLimitExceeded", "Validate")
    scan_runs: list[tuple[str, str, str, str, int, int]] = []
    for scan_value in scan_values:
        child = _closed(
            scan_value,
            {"scanRunId", "jobRunId", "libraryRootId", "displayName",
             "safeLocationDisplay", "status", "startedAtMs", "completedAtMs",
             "failureReason"},
        )
        scan_id = _game_id(child["scanRunId"])
        child_job_id = _game_id(child["jobRunId"])
        root_id = _game_id(child["libraryRootId"])
        child_status = _enum(child["status"], frozenset({
            "running", "complete", "partial", "failed", "cancelled", "abandoned",
        }))
        started = _signed(child["startedAtMs"], 64)
        completed = _nullable_signed(child["completedAtMs"], 64)
        _dto_text(child["displayName"], maximum=4096)
        _dto_text(child["safeLocationDisplay"], maximum=4096)
        _dto_text(child["failureReason"], nullable=True, maximum=256)
        _fail(child_job_id == job_run_id
              and child_status != "running"
              and completed is not None
              and completed >= started,
              "IncompleteHistory", "Validate")
        scan_runs.append((scan_id, child_job_id, root_id, child_status, started, completed))
    _fail(len({item[0] for item in scan_runs}) == len(scan_runs)
          and len({item[2] for item in scan_runs}) == len(scan_runs)
          and {item[2] for item in scan_runs} == set(admitted),
          "IncompleteHistory", "Validate")

    progress = _closed(
        scan["progress"],
        {"phase", "completedUnits", "totalUnits", "statusKey", "rootsRequested",
         "rootsAdmitted", "rootsTerminal", "entriesObserved", "entriesCommitted",
         "issueCount"},
    )
    _dto_text(progress["phase"], nullable=True, maximum=256)
    _dto_text(progress["statusKey"], nullable=True, maximum=256)
    for name in ("completedUnits", "totalUnits", "rootsRequested", "rootsAdmitted",
                 "rootsTerminal", "entriesObserved", "entriesCommitted", "issueCount"):
        if progress[name] is not None:
            _unsigned(progress[name], 64)
    for name, expected in (("rootsRequested", len(requested)),
                           ("rootsAdmitted", len(admitted)),
                           ("rootsTerminal", len(scan_runs))):
        _fail(progress[name] == expected, "IncompleteHistory", "Validate")

    retry_source = scan["retrySourceJobRunId"]
    retry_successor = scan["retrySuccessorJobRunId"]
    if retry_source is not None:
        retry_source = _game_id(retry_source)
        _fail(retry_source != job_run_id, "IntegrityConflict", "Validate")
    if retry_successor is not None:
        retry_successor = _game_id(retry_successor)
        _fail(retry_successor != job_run_id, "IntegrityConflict", "Validate")
    return (
        state, job_run_id, requested, admitted, tuple(exclusions), tuple(scan_runs),
        retry_source, retry_successor,
    )


def _validate_library_refresh_detail(
    job_detail_value: object,
    *,
    expected_job_run_id: str | None = None,
) -> tuple[
    str, str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...],
    tuple[str, ...], str | None, str | None, str | None, int | None,
    int | None, str | None, tuple[tuple[str, str, str, str], ...],
    tuple[ObserverRootExclusionObservation, ...],
]:
    """Validate the closed LibraryRefresh JobDetailDto and its root partition."""
    detail = _closed(job_detail_value, {"job", "operationDetail"})
    job = _closed(
        detail["job"],
        {"jobRunId", "operationType", "state", "phase", "completedUnits",
         "totalUnits", "statusKey", "createdAtMs", "queuedAtMs", "startedAtMs",
         "terminalAtMs", "cancellationRequested", "controls",
         "boundedTerminalFailure"},
    )
    job_run_id = _game_id(job["jobRunId"])
    if expected_job_run_id is not None:
        _fail(job_run_id == expected_job_run_id, "IntegrityConflict", "Validate")
    _fail(job["operationType"] == "library_refresh",
          "UnsupportedOperation", "Validate")
    _enum(job["state"], frozenset({
        "queued", "preparing", "running", "completed", "completed_with_issues",
        "failed", "cancelled", "interrupted", "abandoned",
    }))
    _dto_text(job["phase"], nullable=True, maximum=256)
    _nullable_u64 = lambda value: None if value is None else _unsigned(value, 64)
    _nullable_u64(job["completedUnits"])
    _nullable_u64(job["totalUnits"])
    _dto_text(job["statusKey"], nullable=True, maximum=256)
    _signed(job["createdAtMs"], 64)
    for name in ("queuedAtMs", "startedAtMs", "terminalAtMs"):
        _nullable_signed(job[name], 64)
    _fail(type(job["cancellationRequested"]) is bool,
          "MalformedRequest", "Validate")
    controls = _closed(job["controls"], {"canCancel", "canRetry"})
    _fail(type(controls["canCancel"]) is bool and type(controls["canRetry"]) is bool,
          "MalformedRequest", "Validate")
    terminal_failure = job["boundedTerminalFailure"]
    if terminal_failure is not None:
        terminal_failure = _closed(terminal_failure, {"errorCode", "safeContext"})
        _dto_text(terminal_failure["errorCode"], nullable=True, maximum=256)
        _dto_text(terminal_failure["safeContext"], nullable=True, maximum=1024)

    operation = _closed(detail["operationDetail"], {"kind", "detail"})
    _fail(operation["kind"] == "LibraryRefresh", "UnsupportedOperation", "Validate")
    refresh = _closed(
        operation["detail"],
        {"trigger", "triggerRootId", "mode", "requestedRootIds", "scanRuns",
         "progress", "retrySourceJobRunId", "retrySuccessorJobRunId", "exclusions",
         "rootOutcomeCoverage"},
    )
    _enum(refresh["trigger"], frozenset({"manual", "added_root", "initial_onboarding"}))
    trigger_root = refresh["triggerRootId"]
    if trigger_root is not None:
        trigger_root = _game_id(trigger_root)
    _fail((refresh["trigger"] == "added_root") == (trigger_root is not None),
          "IncompleteHistory", "Validate")
    _enum(refresh["mode"], frozenset({"eligible_only", "force"}))
    requested_value = refresh["requestedRootIds"]
    _fail(type(requested_value) is list
          and len(requested_value) <= RETAINED_HISTORY_MAX_ROOTS_PER_JOB,
          "ResourceLimitExceeded", "Validate")
    requested = tuple(_game_id(item) for item in requested_value)
    _fail(len(set(requested)) == len(requested), "IncompleteHistory", "Validate")
    if trigger_root is not None:
        _fail(trigger_root in requested, "IncompleteHistory", "Validate")

    scans_value = refresh["scanRuns"]
    _fail(type(scans_value) is list
          and len(scans_value) <= RETAINED_HISTORY_MAX_ROOTS_PER_JOB,
          "ResourceLimitExceeded", "Validate")
    scan_roots: list[str] = []
    scan_ids: list[str] = []
    scan_relations: list[tuple[str, str, str, str]] = []
    for scan_value in scans_value:
        scan = _closed(
            scan_value,
            {"scanRunId", "jobRunId", "libraryRootId", "displayName",
             "safeLocationDisplay", "status", "startedAtMs", "completedAtMs",
             "failureReason"},
        )
        scan_id = _game_id(scan["scanRunId"])
        scan_job_run_id = _game_id(scan["jobRunId"])
        _fail(scan_job_run_id == job_run_id,
              "IntegrityConflict", "Validate")
        root_id = _game_id(scan["libraryRootId"])
        scan_roots.append(root_id)
        scan_ids.append(scan_id)
        _dto_text(scan["displayName"], maximum=4096)
        _dto_text(scan["safeLocationDisplay"], maximum=4096)
        scan_status = _enum(scan["status"], frozenset({
            "running", "complete", "partial", "failed", "cancelled", "abandoned",
        }))
        scan_relations.append((scan_id, scan_job_run_id, root_id, scan_status))
        started = _signed(scan["startedAtMs"], 64)
        completed = _nullable_signed(scan["completedAtMs"], 64)
        _fail(completed is None or completed >= started,
              "IncompleteHistory", "Validate")
        _dto_text(scan["failureReason"], nullable=True, maximum=256)
    _fail(len(set(scan_ids)) == len(scan_ids)
          and len(set(scan_roots)) == len(scan_roots)
          and set(scan_roots).issubset(requested),
          "IncompleteHistory", "Validate")

    progress = _closed(
        refresh["progress"],
        {"phase", "completedUnits", "totalUnits", "statusKey", "issueCount", "issues"},
    )
    _dto_text(progress["phase"], nullable=True, maximum=256)
    _nullable_u64(progress["completedUnits"])
    _nullable_u64(progress["totalUnits"])
    _dto_text(progress["statusKey"], nullable=True, maximum=256)
    issue_count = _nullable_u64(progress["issueCount"])
    issues = progress["issues"]
    _fail(type(issues) is list and len(issues) <= RETAINED_HISTORY_MAX_ISSUES_PER_JOB,
          "ResourceLimitExceeded", "Validate")
    issue_total = 0
    # BE-008 assigns each closed reason family to one row in the issue table.
    kinds_by_family = {
        "provider": frozenset({
            "matching", "metadata", "artwork_discovery", "artwork_download",
        }),
        "artwork": frozenset({"asset_store"}),
        "content": frozenset({"content"}),
        "scope": frozenset({"scope"}),
    }
    issue_reasons = frozenset({
        "provider_authentication_failed", "provider_authorization_failed",
        "provider_misconfigured", "provider_rate_limited", "provider_timeout",
        "provider_unavailable", "provider_invalid_response",
        "provider_unsupported_capability", "artwork_asset_too_large",
        "artwork_asset_invalid_image", "artwork_asset_dimensions_too_large",
        "artwork_asset_store_unavailable", "content_unavailable",
        "content_malformed_or_unsupported", "content_encrypted_unsupported",
        "content_dependency_missing", "content_resource_limit_exceeded",
        "content_changed_during_refresh", "content_identity_unsupported",
        "content_identification_failed", "content_grouping_failed",
        "content_refresh_failed", "scope_root_not_admitted",
        "scope_root_scan_incomplete", "scope_root_scan_failed",
    })
    for issue_value in issues:
        issue = _closed(issue_value, {"kind", "reason", "providerId", "occurrences"})
        reason = _enum(issue["reason"], issue_reasons)
        family = reason.partition("_")[0]
        _enum(issue["kind"], kinds_by_family[family])
        provider = _dto_text(issue["providerId"], nullable=True, maximum=256)
        _fail((provider is not None) == (family == "provider"),
              "MalformedRequest", "Validate")
        occurrences = _unsigned(issue["occurrences"], 64, positive=True)
        issue_total += occurrences
        _fail(issue_total <= 2**64 - 1, "ResourceLimitExceeded", "Validate")
    _fail(issue_count is None or issue_count == issue_total,
          "IncompleteHistory", "Validate")

    retry_source = refresh["retrySourceJobRunId"]
    retry_successor = refresh["retrySuccessorJobRunId"]
    if retry_source is not None:
        retry_source = _game_id(retry_source)
        _fail(retry_source != job_run_id, "IntegrityConflict", "Validate")
    if retry_successor is not None:
        retry_successor = _game_id(retry_successor)
        _fail(retry_successor != job_run_id, "IntegrityConflict", "Validate")
    exclusions_value = refresh["exclusions"]
    _fail(type(exclusions_value) is list
          and len(exclusions_value) <= RETAINED_HISTORY_MAX_ROOTS_PER_JOB,
          "ResourceLimitExceeded", "Validate")
    excluded_roots: list[str] = []
    exclusion_observations: list[ObserverRootExclusionObservation] = []
    reasons = frozenset({
        "already_scanning", "no_longer_configured", "invalid_configuration",
    })
    for exclusion_value in exclusions_value:
        exclusion = _closed(
            exclusion_value,
            {"libraryRootId", "reason", "activeJobRunId", "activeScanRunId",
             "applicationError"},
        )
        root_id = _game_id(exclusion["libraryRootId"])
        excluded_roots.append(root_id)
        _enum(exclusion["reason"], reasons)
        active_job = exclusion["activeJobRunId"]
        active_scan = exclusion["activeScanRunId"]
        if active_job is not None:
            _game_id(active_job)
        if active_scan is not None:
            _game_id(active_scan)
        app_error = exclusion["applicationError"]
        app_error_sha256 = None
        if app_error is not None:
            _validate_application_error(app_error)
            app_error_sha256 = hashlib.sha256(json.dumps(
                app_error,
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("ascii")).hexdigest()
        _fail((exclusion["reason"] == "invalid_configuration") == (app_error is not None),
              "IncompleteHistory", "Validate")
        exclusion_observations.append(ObserverRootExclusionObservation(
            library_root_id=root_id,
            reason=exclusion["reason"],
            active_job_run_id=active_job,
            active_scan_run_id=active_scan,
            application_error_sha256=app_error_sha256,
        ))
    _fail(len(set(excluded_roots)) == len(excluded_roots)
          and set(scan_roots).isdisjoint(excluded_roots)
          and set(scan_roots) | set(excluded_roots) == set(requested),
          "IncompleteHistory", "Validate")
    _fail(refresh["rootOutcomeCoverage"] == "Complete",
          "IncompleteHistory", "Validate")
    return (
        job_run_id, str(job["state"]), str(job["operationType"]), requested,
        tuple(scan_roots), tuple(excluded_roots), tuple(scan_ids),
        retry_source, retry_successor, progress["phase"],
        progress["completedUnits"], progress["totalUnits"], progress["statusKey"],
        tuple(scan_relations),
        tuple(exclusion_observations),
    )


def _validate_history_result(
    value: object,
    *,
    response_started: int,
    response_finished: int,
) -> tuple[int, int, tuple[tuple[str, str], ...]]:
    history = _closed(
        value,
        {"retentionScope", "snapshotStartedElapsedRealtimeMs",
         "snapshotFinishedElapsedRealtimeMs", "retainedJobCount", "jobs"},
    )
    _fail(history["retentionScope"] == "AllRetainedLibraryRefreshRunsAtSnapshot",
          "IncompleteHistory", "Validate")
    started = _unsigned(history["snapshotStartedElapsedRealtimeMs"], 64)
    finished = _unsigned(history["snapshotFinishedElapsedRealtimeMs"], 64)
    count = _unsigned(history["retainedJobCount"], 64)
    jobs = history["jobs"]
    _fail(type(jobs) is list and len(jobs) <= RETAINED_HISTORY_MAX_JOBS,
          "ResourceLimitExceeded", "Validate")
    _fail(finished >= started and response_started <= started <= finished <= response_finished
          and count == len(jobs), "IncompleteHistory", "Validate")
    job_facts = tuple(_validate_library_refresh_detail(item) for item in jobs)
    job_ids = tuple(item[0] for item in job_facts)
    _fail(len(set(job_ids)) == len(job_ids), "IncompleteHistory", "Validate")
    known = set(job_ids)
    for job in job_facts:
        source, successor_id = job[7], job[8]
        _fail(source is None or source in known, "IncompleteHistory", "Validate")
        _fail(successor_id is None or successor_id in known,
              "IncompleteHistory", "Validate")
    facts_by_id = {fact[0]: fact for fact in job_facts}
    for job in job_facts:
        run_id, source, successor_id = job[0], job[7], job[8]
        if source is not None:
            original = facts_by_id[source]
            # Retry repeats the requested set. Admission can change at the next run.
            _fail(original[8] == run_id
                  and set(original[3]) == set(job[3])
                  and set(original[6]).isdisjoint(job[6]),
                  "IncompleteHistory", "Validate")
        if successor_id is not None:
            _fail(facts_by_id[successor_id][7] == run_id, "IncompleteHistory", "Validate")
    return started, finished, tuple((job[0], job[1]) for job in job_facts)


def parse_observer_success_exchange(
    request_frame: bytes,
    response_frame: bytes,
    *,
    expected_identity: ObserverWireIdentity,
    authorized_session: ObserverAuthorizedSession,
    grant_ref: str,
) -> ObserverReadinessObservation | ObserverJobDetailObservation | ObserverRetainedHistoryObservation | ObserverMembershipObservation:
    """Validate one complete success exchange without mixing clock domains."""
    request = parse_observer_request_frame(
        request_frame,
        expected_identity=expected_identity,
        authorized_session=authorized_session,
        grant_ref=grant_ref,
    )
    if request.operation_kind == "AllActiveLibraryMembership":
        return parse_membership_exchange(
            request_frame,
            response_frame,
            expected_identity=expected_identity,
            authorized_session=authorized_session,
            grant_ref=grant_ref,
        )
    response_body = _frame_body(response_frame, RESPONSE_BODY_MAX_BYTES)
    response = _closed(
        _decode_json_body(response_body, RESPONSE_BODY_MAX_BYTES),
        {"protocol_id", "protocol_version", "request_id", "connection_id",
         "attempt_id", "outcome", "observer_started_elapsed_realtime_ms",
         "observer_finished_elapsed_realtime_ms"},
    )
    _fail(response["protocol_id"] == PROTOCOL_ID
          and type(response["protocol_version"]) is int
          and response["protocol_version"] == PROTOCOL_VERSION,
          "UnsupportedVersion", "Validate")
    identity = ObserverWireIdentity(
        response["request_id"], response["connection_id"], response["attempt_id"]
    )
    _fail(identity == expected_identity, "IntegrityConflict", "Validate")
    outcome = _closed(response["outcome"], {"kind", "result"})
    _fail(outcome["kind"] == "CompleteSuccess", "IncompleteEvidence", "Read")
    started = _unsigned(response["observer_started_elapsed_realtime_ms"], 64)
    finished = _unsigned(response["observer_finished_elapsed_realtime_ms"], 64)
    _fail(finished >= started
          and finished - started <= request.remaining_budget_ms,
          "IncompleteEvidence", "Validate")
    grant = _authorized_grant(authorized_session, grant_ref)
    common = {
        "identity": identity,
        "session_id": authorized_session.extension.session_id,
        "session_authorization_sha256": authorized_session.extension.session_authorization_sha256,
        "extension_sha256": authorized_session.extension.extension_sha256,
        "grant_ref": grant.grant_ref,
        "operation_id": grant.operation_id,
        "assertion_key": grant.assertion_key,
        "request_sha256": hashlib.sha256(request_frame).hexdigest(),
        "response_sha256": hashlib.sha256(response_frame).hexdigest(),
        "observer_started_elapsed_realtime_ms": started,
        "observer_finished_elapsed_realtime_ms": finished,
        "_seal": _OBSERVER_P_SUCCESS_SEAL,
    }
    if request.operation_kind == "Readiness":
        result = _closed(outcome["result"], {"state"})
        _fail(result["state"] == "Ready", "IncompleteEvidence", "Read")
        return ObserverReadinessObservation(**common, state="Ready")
    if request.operation_kind == "GetJob":
        if grant.source_artifact_scope == "C5TerminalAddScanV1":
            facts = _validate_c5_terminal_add_scan_detail(
                outcome["result"],
                expected_job_run_id=grant.authorized_job_run_id or "",
            )
            add_scan_operations = tuple(
                item.operation_id for item in authorized_session.authorization.operations
                if dict(item.arguments).get("action") == "add_and_scan"
            )
            _fail(len(add_scan_operations) == 1,
                  "IncompleteHistory", "Validate")
            state, job_run_id, requested, admitted, excluded, scans, retry_source, retry_successor = facts
            return C5TerminalAddScanObservation(
                session_id=authorized_session.extension.session_id,
                session_authorization_sha256=(
                    authorized_session.extension.session_authorization_sha256
                ),
                operation_id=add_scan_operations[0],
                job_run_id=job_run_id,
                terminal_scan_state=state,
                observer_attempt_id=identity.attempt_id,
                observer_response_sha256=hashlib.sha256(response_frame).hexdigest(),
                source_ref="",
                grant_ref=grant.grant_ref,
                observer_request_sha256=hashlib.sha256(request_frame).hexdigest(),
                operation_type="library_scan",
                observer_operation_id=grant.operation_id,
                requested_root_ids=requested,
                admitted_root_ids=admitted,
                excluded_root_ids=excluded,
                scan_runs=tuple(
                    C5ScanRunObservation(*scan, _seal=_C5_SOURCE_SEAL)
                    for scan in scans
                ),
                retry_source_job_run_id=retry_source,
                retry_successor_job_run_id=retry_successor,
                observer_started_elapsed_realtime_ms=started,
                observer_finished_elapsed_realtime_ms=finished,
                _seal=_C5_SOURCE_SEAL,
            )
        facts = _validate_library_refresh_detail(
            outcome["result"], expected_job_run_id=request.job_run_id
        )
        return ObserverJobDetailObservation(
            **common,
            job_run_id=facts[0],
            state=facts[1],
            operation_type=facts[2],
            requested_root_ids=facts[3],
            admitted_root_ids=facts[4],
            excluded_root_ids=facts[5],
            scan_run_ids=facts[6],
            retry_source_job_run_id=facts[7],
            retry_successor_job_run_id=facts[8],
            progress_phase=facts[9],
            progress_completed_units=facts[10],
            progress_total_units=facts[11],
            progress_status_key=facts[12],
            can_retry=outcome["result"]["job"]["controls"]["canRetry"],
            scan_run_relations=facts[13],
            exclusions=facts[14],
        )
    if request.operation_kind == "RetainedLibraryRefreshHistory":
        snapshot_started, snapshot_finished, job_states = _validate_history_result(
            outcome["result"],
            response_started=started,
            response_finished=finished,
        )
        return ObserverRetainedHistoryObservation(
            **common,
            snapshot_started_elapsed_realtime_ms=snapshot_started,
            snapshot_finished_elapsed_realtime_ms=snapshot_finished,
            job_run_ids=tuple(run_id for run_id, _ in job_states),
            job_states=job_states,
        )
    raise ObserverEvidenceError("UnsupportedOperation", "Validate")


def parse_observer_failure_exchange(
    request_frame: bytes,
    response_frame: bytes,
    *,
    expected_identity: ObserverWireIdentity,
    authorized_session: ObserverAuthorizedSession,
    grant_ref: str,
) -> ObserverFailureObservation:
    """Validate one complete, typed failure for any granted ObserverV1 call."""
    request = parse_observer_request_frame(
        request_frame,
        expected_identity=expected_identity,
        authorized_session=authorized_session,
        grant_ref=grant_ref,
    )
    request_body = _frame_body(request_frame, REQUEST_BODY_MAX_BYTES)
    response_body = _frame_body(response_frame, RESPONSE_BODY_MAX_BYTES)
    response = _closed(
        _decode_json_body(response_body, RESPONSE_BODY_MAX_BYTES),
        {"protocol_id", "protocol_version", "request_id", "connection_id",
         "attempt_id", "outcome"},
    )
    _fail(response["protocol_id"] == PROTOCOL_ID
          and type(response["protocol_version"]) is int
          and response["protocol_version"] == PROTOCOL_VERSION,
          "UnsupportedVersion", "Validate")
    identity = ObserverWireIdentity(
        response["request_id"], response["connection_id"], response["attempt_id"]
    )
    _fail(identity == expected_identity, "IntegrityConflict", "Validate")
    outcome_value = response["outcome"]
    _fail(type(outcome_value) is dict and outcome_value.get("kind") == "Failure",
          "IncompleteEvidence", "Read")
    code = outcome_value.get("code")
    failure_code = code
    failure_stage: str
    application_error: dict[str, object] | None
    if code == "ApplicationFailure":
        _fail(request.operation_kind in {
            "GetJob", "RetainedLibraryRefreshHistory", "AllActiveLibraryMembership",
        }, "MalformedRequest", "Validate")
        outcome = _closed(outcome_value, {"kind", "code", "stage", "applicationError"})
        _fail(outcome["stage"] == "Read", "MalformedRequest", "Validate")
        application_error = _closed(
            outcome["applicationError"],
            {"code", "category", "severity", "recoverability", "retryPolicy",
             "messageKey", "traceId", "safeContext"},
        )
        _validate_application_error(application_error)
        if application_error["code"] == "ARGUS.V1.LIBRARY.STALE_VIEW":
            _fail(request.operation_kind == "AllActiveLibraryMembership"
                  and outcome["stage"] == "Read", "MalformedRequest", "Validate")
            failure_code = "StaleLibraryView"
            failure_stage = "Read"
            application_error = None
        elif application_error["code"] == "ARGUS.V1.LIBRARY.INVALID_VIEW_TOKEN":
            _fail(request.operation_kind == "AllActiveLibraryMembership"
                  and outcome["stage"] == "Validate", "MalformedRequest", "Validate")
            failure_code = "InvalidLibraryViewToken"
            failure_stage = "Validate"
            application_error = None
        else:
            failure_stage = str(outcome["stage"])
    else:
        outcome = _closed(outcome_value, {"kind", "code", "stage"})
        _fail(type(code) is str and code in _OBSERVER_FAILURE_CODES
              and code != "ApplicationFailure",
              "UnsupportedVersion", "Validate")
        application_error = None
        _fail(type(outcome["stage"]) is str
              and outcome["stage"] in _OBSERVER_FAILURE_STAGES,
              "MalformedRequest", "Validate")
        if code == "StaleLibraryView":
            _fail(request.operation_kind == "AllActiveLibraryMembership"
                  and outcome["stage"] == "Read", "MalformedRequest", "Validate")
        elif code == "InvalidLibraryViewToken":
            _fail(request.operation_kind == "AllActiveLibraryMembership"
                  and outcome["stage"] == "Validate", "MalformedRequest", "Validate")
        failure_stage = str(outcome["stage"])
    grant = _authorized_grant(authorized_session, grant_ref)
    return ObserverFailureObservation(
        identity=identity,
        session_id=request.session_id,
        session_authorization_sha256=authorized_session.extension.session_authorization_sha256,
        extension_sha256=authorized_session.extension.extension_sha256,
        owner_approval_sha256=authorized_session.extension.owner_approval_sha256,
        observer_approval_sha256=authorized_session.extension.observer_approval_sha256,
        grant_ref=grant.grant_ref,
        operation_id=grant.operation_id,
        assertion_key=grant.assertion_key,
        operation_kind=grant.observer_operation,
        code=str(failure_code),
        stage=failure_stage,
        application_error=application_error,
        request_sha256=hashlib.sha256(request_frame).hexdigest(),
        response_sha256=hashlib.sha256(response_frame).hexdigest(),
        request_body_bytes=len(request_body),
        response_body_bytes=len(response_body),
        _seal=_OBSERVER_FAILURE_SEAL,
    )


def parse_membership_exchange(
    request_frame: bytes,
    response_frame: bytes,
    *,
    expected_identity: ObserverWireIdentity,
    authorized_session: ObserverAuthorizedSession,
    grant_ref: str,
) -> ObserverMembershipObservation:
    """Validate exact request and response frames for one membership attempt."""
    _fail(type(expected_identity) is ObserverWireIdentity,
          "IntegrityConflict", "Validate")
    authorized_grant = _authorized_grant(
        authorized_session,
        grant_ref,
        operation="AllActiveLibraryMembership",
    )
    prior_ids = authorized_grant.authorized_prior_game_ids
    request_body = _frame_body(request_frame, REQUEST_BODY_MAX_BYTES)
    response_body = _frame_body(response_frame, RESPONSE_BODY_MAX_BYTES)
    budget = _parse_membership_request(
        request_body, expected_identity, authorized_grant
    )
    response = _closed(
        _decode_json_body(response_body, RESPONSE_BODY_MAX_BYTES),
        {"protocol_id", "protocol_version", "request_id", "connection_id", "attempt_id",
         "outcome", "observer_started_elapsed_realtime_ms",
         "observer_finished_elapsed_realtime_ms"},
    )
    _fail(response["protocol_id"] == PROTOCOL_ID
          and type(response["protocol_version"]) is int
          and response["protocol_version"] == PROTOCOL_VERSION,
          "UnsupportedVersion", "Validate")
    response_identity = ObserverWireIdentity(
        response["request_id"], response["connection_id"], response["attempt_id"]
    )
    _fail(response_identity == expected_identity,
          "IntegrityConflict", "Validate")
    outcome = _closed(response["outcome"], {"kind", "result"})
    _fail(outcome["kind"] == "CompleteSuccess",
          "IncompleteEvidence", "Read")
    started = _unsigned(response["observer_started_elapsed_realtime_ms"], 64)
    finished = _unsigned(response["observer_finished_elapsed_realtime_ms"], 64)
    _fail(finished >= started and finished - started <= budget,
          "IncompleteEvidence", "Validate")
    summary, member_contradictions, prior_contradictions = _parse_membership_result(
        outcome["result"], prior_ids, started, finished
    )
    (revision, query_version, page_count, game_ids, groups,
     prior_game_ids, prior_kinds, prior_targets) = summary
    return ObserverMembershipObservation(
        identity=expected_identity,
        session_id=authorized_session.extension.session_id,
        session_authorization_sha256=(
            authorized_session.extension.session_authorization_sha256
        ),
        extension_sha256=authorized_session.extension.extension_sha256,
        owner_approval_sha256=authorized_session.extension.owner_approval_sha256,
        observer_approval_sha256=authorized_session.extension.observer_approval_sha256,
        fixture_manifest_sha256=authorized_session.authorization.fixture_manifest_sha256,
        fixture_identity_manifest_sha256=(
            authorized_grant.fixture_identity_manifest_sha256 or ""
        ),
        oracle_contract_sha256=authorized_grant.oracle_contract_sha256 or "",
        grant_ref=authorized_grant.grant_ref,
        operation_id=authorized_grant.operation_id,
        assertion_key=authorized_grant.assertion_key,
        source_artifact_scope=authorized_grant.source_artifact_scope,
        request_sha256=hashlib.sha256(request_frame).hexdigest(),
        response_sha256=hashlib.sha256(response_frame).hexdigest(),
        observer_started_elapsed_realtime_ms=started,
        observer_finished_elapsed_realtime_ms=finished,
        identity_membership_revision=revision,
        query_contract_version=query_version,
        page_count=page_count,
        game_ids=game_ids,
        member_identity_groups=groups,
        member_contradictions=member_contradictions,
        prior_lookup_contradictions=prior_contradictions,
        prior_lookup_game_ids=prior_game_ids,
        prior_lookup_kinds=prior_kinds,
        prior_lookup_targets=prior_targets,
        _seal=_OBSERVER_AUTHORIZATION_SEAL,
    )


def parse_membership_failure_exchange(
    request_frame: bytes,
    response_frame: bytes,
    *,
    expected_identity: ObserverWireIdentity,
    authorized_session: ObserverAuthorizedSession,
    grant_ref: str,
) -> ObserverFailureObservation:
    """Validate a complete failure response without accepting partial facts."""
    _fail(type(expected_identity) is ObserverWireIdentity,
          "IntegrityConflict", "Validate")
    grant = _authorized_grant(
        authorized_session, grant_ref, operation="AllActiveLibraryMembership"
    )
    request_body = _frame_body(request_frame, REQUEST_BODY_MAX_BYTES)
    _parse_membership_request(request_body, expected_identity, grant)
    response_body = _frame_body(response_frame, RESPONSE_BODY_MAX_BYTES)
    response = _closed(
        _decode_json_body(response_body, RESPONSE_BODY_MAX_BYTES),
        {"protocol_id", "protocol_version", "request_id", "connection_id",
         "attempt_id", "outcome"},
    )
    _fail(response["protocol_id"] == PROTOCOL_ID
          and type(response["protocol_version"]) is int
          and response["protocol_version"] == PROTOCOL_VERSION,
          "UnsupportedVersion", "Validate")
    identity = ObserverWireIdentity(
        response["request_id"], response["connection_id"], response["attempt_id"]
    )
    _fail(identity == expected_identity, "IntegrityConflict", "Validate")
    outcome_value = response["outcome"]
    _fail(type(outcome_value) is dict and outcome_value.get("kind") == "Failure",
          "IncompleteEvidence", "Read")
    code = outcome_value.get("code")
    if code == "ApplicationFailure":
        outcome = _closed(outcome_value, {"kind", "code", "stage", "applicationError"})
        _fail(outcome["stage"] == "Read", "MalformedRequest", "Validate")
        application_error = _closed(
            outcome["applicationError"],
            {"code", "category", "severity", "recoverability", "retryPolicy",
             "messageKey", "traceId", "safeContext"},
        )
        _validate_application_error(application_error)
        _fail(application_error["code"] not in {
            "ARGUS.V1.LIBRARY.STALE_VIEW",
            "ARGUS.V1.LIBRARY.INVALID_VIEW_TOKEN",
        }, "MalformedRequest", "Validate")
    else:
        outcome = _closed(outcome_value, {"kind", "code", "stage"})
        _fail(type(code) is str and code in _OBSERVER_FAILURE_CODES
              and code != "ApplicationFailure",
              "UnsupportedVersion", "Validate")
        application_error = None
        _fail(type(outcome["stage"]) is str
              and outcome["stage"] in _OBSERVER_FAILURE_STAGES,
              "MalformedRequest", "Validate")
        if code == "StaleLibraryView":
            _fail(outcome["stage"] == "Read", "MalformedRequest", "Validate")
        elif code == "InvalidLibraryViewToken":
            _fail(outcome["stage"] == "Validate", "MalformedRequest", "Validate")
    return ObserverFailureObservation(
        identity=identity,
        session_id=authorized_session.extension.session_id,
        session_authorization_sha256=(
            authorized_session.extension.session_authorization_sha256
        ),
        extension_sha256=authorized_session.extension.extension_sha256,
        owner_approval_sha256=authorized_session.extension.owner_approval_sha256,
        observer_approval_sha256=authorized_session.extension.observer_approval_sha256,
        grant_ref=grant.grant_ref,
        operation_id=grant.operation_id,
        assertion_key=grant.assertion_key,
        operation_kind=grant.observer_operation,
        code=str(code),
        stage=str(outcome["stage"]),
        application_error=application_error,
        request_sha256=hashlib.sha256(request_frame).hexdigest(),
        response_sha256=hashlib.sha256(response_frame).hexdigest(),
        request_body_bytes=len(request_body),
        response_body_bytes=len(response_body),
        _seal=_OBSERVER_FAILURE_SEAL,
    )


def host_attempt_failure_observation(
    authorized_session: ObserverAuthorizedSession,
    grant_ref: str,
    identity: ObserverWireIdentity,
    *,
    code: str,
    stage: str,
    request_frame: bytes,
    response_frame: bytes = b"",
    response_frame_sha256: str | None = None,
    response_body_bytes: int | None = None,
) -> HostAttemptFailureObservation:
    """Create a sanitized host-failure fact after a dispatched attempt."""
    grant = _authorized_grant(authorized_session, grant_ref)
    _fail(type(identity) is ObserverWireIdentity, "IntegrityConflict", "Validate")
    request = parse_observer_request_frame(
        request_frame,
        expected_identity=identity,
        authorized_session=authorized_session,
        grant_ref=grant_ref,
    )
    # ProcessLost requires a separate typed OS proof and is not inferred from a
    # socket exception or an observer response. This host adapter does not
    # produce that proof, so callers must classify transport loss as Disconnected.
    host_codes = _OBSERVER_FAILURE_CODES | {"Disconnected"}
    _fail(type(code) is str and code in host_codes and code != "ApplicationFailure"
          and type(stage) is str and stage in _OBSERVER_FAILURE_STAGES,
          "MalformedRequest", "Validate")
    _fail(type(request_frame) is bytes and type(response_frame) is bytes
          and len(request_frame) <= REQUEST_FRAME_MAX_BYTES
          and len(response_frame) <= RESPONSE_FRAME_MAX_BYTES,
          "ResourceLimitExceeded", "Validate")
    if response_frame_sha256 is not None or response_body_bytes is not None:
        _fail(response_frame == b""
              and type(response_frame_sha256) is str
              and _HEX64.fullmatch(response_frame_sha256) is not None
              and type(response_body_bytes) is int
              and 0 <= response_body_bytes <= RESPONSE_BODY_MAX_BYTES,
              "IntegrityConflict", "Validate")
    else:
        response_frame_sha256 = hashlib.sha256(response_frame).hexdigest()
        response_body_bytes = (
            0 if len(response_frame) < 4 else min(
                max(0, len(response_frame) - 4),
                struct.unpack(">I", response_frame[:4])[0],
                RESPONSE_BODY_MAX_BYTES,
            )
        )
    return HostAttemptFailureObservation(
        identity=identity,
        session_id=authorized_session.extension.session_id,
        session_authorization_sha256=(
            authorized_session.extension.session_authorization_sha256
        ),
        extension_sha256=authorized_session.extension.extension_sha256,
        owner_approval_sha256=authorized_session.extension.owner_approval_sha256,
        observer_approval_sha256=authorized_session.extension.observer_approval_sha256,
        grant_ref=grant.grant_ref,
        operation_id=grant.operation_id,
        assertion_key=grant.assertion_key,
        operation_kind=grant.observer_operation,
        code=code,
        stage=stage,
        request_sha256=hashlib.sha256(request_frame).hexdigest(),
        response_sha256=response_frame_sha256,
        request_body_bytes=request.request_body_bytes,
        response_body_bytes=response_body_bytes,
        _seal=_HOST_FAILURE_SEAL,
    )


def _c5_outcome(
    outcome: str,
    reason: str,
    observation: ObserverMembershipObservation | None = None,
    *,
    fixture_identity_source_ref: str | None = None,
    fixture_identity_source_sha256: str | None = None,
    fixture_baseline_source_ref: str | None = None,
    fixture_baseline_source_sha256: str | None = None,
    terminal_source_ref: str | None = None,
    terminal_source_sha256: str | None = None,
    host_window_source_ref: str | None = None,
    host_window_source_sha256: str | None = None,
    terminal: C5TerminalAddScanObservation | None = None,
) -> C5OracleOutcome:
    if observation is None:
        return C5OracleOutcome(outcome, reason, _seal=_C5_OUTCOME_SEAL)
    return C5OracleOutcome(
        outcome=outcome,
        reason=reason,
        identity=observation.identity,
        session_id=observation.session_id,
        session_authorization_sha256=observation.session_authorization_sha256,
        extension_sha256=observation.extension_sha256,
        owner_approval_sha256=observation.owner_approval_sha256,
        observer_approval_sha256=observation.observer_approval_sha256,
        grant_ref=observation.grant_ref,
        operation_id=observation.operation_id,
        fixture_manifest_sha256=observation.fixture_manifest_sha256,
        fixture_identity_manifest_sha256=observation.fixture_identity_manifest_sha256,
        oracle_contract_sha256=observation.oracle_contract_sha256,
        request_sha256=observation.request_sha256,
        response_sha256=observation.response_sha256,
        fixture_identity_source_ref=fixture_identity_source_ref,
        fixture_identity_source_sha256=fixture_identity_source_sha256,
        fixture_baseline_source_ref=fixture_baseline_source_ref,
        fixture_baseline_source_sha256=fixture_baseline_source_sha256,
        terminal_source_ref=terminal_source_ref,
        terminal_source_sha256=terminal_source_sha256,
        host_window_source_ref=host_window_source_ref,
        host_window_source_sha256=host_window_source_sha256,
        terminal_grant_ref=terminal.grant_ref if terminal is not None else None,
        terminal_attempt_id=(
            terminal.observer_attempt_id if terminal is not None else None
        ),
        terminal_request_sha256=(
            terminal.observer_request_sha256 if terminal is not None else None
        ),
        terminal_record_sha256=(
            terminal.source_record_sha256 if terminal is not None else None
        ),
        source_artifact_ref=observation.source_artifact_ref,
        source_artifact_sha256=observation.source_artifact_sha256,
        _seal=_C5_OUTCOME_SEAL,
    )


def _valid_c5_source_reference(reference: object, digest: object) -> bool:
    try:
        return (
            type(reference) is str and bool(reference)
            and len(reference.encode("utf-8", errors="strict")) <= 256
            and not any(ord(character) < 0x20 for character in reference)
            and type(digest) is str and _HEX64.fullmatch(digest) is not None
        )
    except UnicodeEncodeError:
        return False


def _canonical_identity_groups(
    groups: object,
) -> tuple[tuple[tuple[str, str, str, int, str], ...], ...] | None:
    if type(groups) is not tuple or not groups:
        return None
    canonical: list[tuple[tuple[str, str, str, int, str], ...]] = []
    for group in groups:
        if type(group) is not tuple or not group:
            return None
        normalized: list[tuple[str, str, str, int, str]] = []
        for identity in group:
            if (
                type(identity) is not tuple or len(identity) != 5
                or type(identity[0]) is not str or type(identity[1]) is not str
                or type(identity[2]) is not str or type(identity[3]) is not int
                or identity[3] <= 0 or type(identity[4]) is not str
                or _HEX64.fullmatch(identity[4]) is None
            ):
                return None
            normalized.append(identity)
        ordered = tuple(sorted(normalized))
        if len(set(ordered)) != len(ordered):
            return None
        canonical.append(ordered)
    result = tuple(sorted(canonical))
    if len(set(result)) != len(result):
        return None
    flattened = [identity for group in result for identity in group]
    if len(set(flattened)) != len(flattened):
        return None
    return result


C5_IDENTITY_CANONICALIZATION_V1 = "argus-c5-identity-groups-v1"


def canonical_c5_source_bytes(document: object) -> bytes:
    """Serialize a closed private C5 source document deterministically."""
    try:
        return json.dumps(
            document, ensure_ascii=True, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeEncodeError):
        raise ObserverEvidenceError("MalformedRequest", "Serialize") from None


def _c5_private_source_document(
    source_bytes: object,
    *,
    maximum: int,
    record_type: str,
    fields: set[str],
    record_version: int = 1,
) -> tuple[dict[str, object], str]:
    if type(source_bytes) is not bytes or not 0 < len(source_bytes) <= maximum:
        raise ObserverEvidenceError("ResourceLimitExceeded", "Read")
    document = _closed(_decode_json_body(source_bytes, maximum), fields)
    if canonical_c5_source_bytes(document) != source_bytes:
        raise ObserverEvidenceError("IntegrityConflict", "Validate")
    if document["record_type"] != record_type:
        raise ObserverEvidenceError("UnsupportedVersion", "Validate")
    if (
        type(document["record_version"]) is not int
        or document["record_version"] != record_version
    ):
        raise ObserverEvidenceError("UnsupportedVersion", "Validate")
    return document, hashlib.sha256(source_bytes).hexdigest()


def _c5_source_authority(
    document: dict[str, object],
    authorized_session: ObserverAuthorizedSession,
) -> None:
    extension = authorized_session.extension
    authorization = authorized_session.authorization
    _fail(
        document["session_id"] == extension.session_id
        and document["session_authorization_sha256"]
        == extension.session_authorization_sha256
        and document["authorization_extension_sha256"] == extension.extension_sha256
        and document["owner_approval_sha256"] == extension.owner_approval_sha256
        and document["fixture_manifest_sha256"]
        == authorization.fixture_manifest_sha256,
        "IntegrityConflict", "Validate",
    )


def _source_verifier(document: dict[str, object]) -> tuple[str, str]:
    identity = _private_text(document["verifier_identity"], 128)
    version = _private_text(document["verifier_version"], 64)
    _fail(
        re.fullmatch(r"[A-Za-z0-9._:-]+", identity) is not None
        and re.fullmatch(r"[A-Za-z0-9._+-]+", version) is not None,
        "MalformedRequest", "Validate",
    )
    return identity, version


def _fixture_privacy_values(value: object, *, maximum_bytes: int) -> tuple[str, ...]:
    """Validate sorted, fixture-approved strings retained in exact Observer frames."""
    _fail(type(value) is list and len(value) <= C5_FIXTURE_PRIVACY_MAX_VALUES,
          "ResourceLimitExceeded", "Validate")
    values: list[str] = []
    for item in value:
        _fail(type(item) is str and 0 < len(item.encode("utf-8")) <= maximum_bytes,
              "ResourceLimitExceeded", "Validate")
        _dto_text(item, maximum=maximum_bytes)
        _fail(
            "/" not in item
            and "\\" not in item
            and not re.match(r"^[A-Za-z]:", item)
            and "://" not in item
            and "<" not in item
            and ">" not in item
            and ".." not in item,
            "MalformedRequest", "Validate",
        )
        values.append(item)
    _fail(values == sorted(set(values)), "IntegrityConflict", "Validate")
    return tuple(values)


def parse_c5_fixture_identity_source(
    source_bytes: bytes,
    *,
    authorized_session: ObserverAuthorizedSession,
    grant_ref: str,
) -> C5FixtureIdentityManifest:
    """Validate the owner-pinned expected identity groups and byte provenance."""
    grant = _authorized_grant(
        authorized_session, grant_ref, operation="AllActiveLibraryMembership"
    )
    _fail(
        grant.assertion_key == "C5.backend-membership.complete"
        and grant.source_artifact_scope == "C5MembershipAndHostEvidenceV1",
        "UnauthorizedPeer", "AuthenticatePeer",
    )
    fields = {
        "record_type", "record_version", "session_id",
        "session_authorization_sha256", "authorization_extension_sha256",
        "owner_approval_sha256", "fixture_manifest_sha256", "fixture_set_sha256",
        "fixture_byte_inventory_sha256", "fixture_identity_manifest_sha256",
        "oracle_contract_sha256", "canonicalization_id",
        "identity_scheme_revision", "verifier_identity", "verifier_version",
        "relationship_facts", "identity_groups", "fixture_privacy_values",
    }
    document, source_sha256 = _c5_private_source_document(
        source_bytes,
        maximum=C5_FIXTURE_IDENTITY_MANIFEST_MAX_BYTES,
        record_type="argus.observer.c5-fixture-identity-manifest",
        fields=fields,
        record_version=C5_FIXTURE_IDENTITY_MANIFEST_VERSION,
    )
    _c5_source_authority(document, authorized_session)
    _fail(
        document["oracle_contract_sha256"] == grant.oracle_contract_sha256
        and document["fixture_identity_manifest_sha256"]
        == grant.fixture_identity_manifest_sha256
        and document["canonicalization_id"] == C5_IDENTITY_CANONICALIZATION_V1
        and _unsigned(document["identity_scheme_revision"], 32, positive=True) == 1,
        "IntegrityConflict", "Validate",
    )
    _fail(
        type(document["fixture_set_sha256"]) is str
        and _HEX64.fullmatch(document["fixture_set_sha256"]) is not None
        and type(document["fixture_byte_inventory_sha256"]) is str
        and _HEX64.fullmatch(document["fixture_byte_inventory_sha256"]) is not None,
        "IntegrityConflict", "Validate",
    )
    verifier_identity, verifier_version = _source_verifier(document)

    groups_value = document["identity_groups"]
    facts_value = document["relationship_facts"]
    _fail(
        type(groups_value) is list and 0 < len(groups_value) <= FIXTURE_IDENTITY_MAX_GROUPS
        and type(facts_value) is list and len(facts_value) == len(groups_value),
        "ResourceLimitExceeded", "Validate",
    )
    groups: list[tuple[tuple[str, str, str, int, str], ...]] = []
    for expected_index, group_value in enumerate(groups_value):
        group = _closed(group_value, {"group_index", "identities"})
        _fail(type(group["group_index"]) is int
              and group["group_index"] == expected_index,
              "IntegrityConflict", "Validate")
        identities_value = group["identities"]
        _fail(type(identities_value) is list
              and 0 < len(identities_value) <= MEMBERSHIP_MAX_IDENTITIES_PER_GAME,
              "ResourceLimitExceeded", "Validate")
        identities: list[tuple[str, str, str, int, str]] = []
        for item in identities_value:
            _fail(type(item) is list and len(item) == 5,
                  "MalformedRequest", "Validate")
            identities.append(_identity_tuple({
                "platformId": item[0], "contentType": item[1],
                "schemeId": item[2], "revision": item[3], "digest": item[4],
            }))
        groups.append(tuple(identities))
    canonical_groups = _canonical_identity_groups(tuple(groups))
    _fail(canonical_groups is not None, "IntegrityConflict", "Validate")
    tuple_count = sum(len(group) for group in groups)
    _fail(tuple_count <= FIXTURE_IDENTITY_MAX_TUPLES,
          "ResourceLimitExceeded", "Validate")

    relationship_facts: list[tuple[str, int, str]] = []
    for expected_index, fact_value in enumerate(facts_value):
        fact = _closed(
            fact_value,
            {"group_index", "basis", "revision", "evidence_sha256"},
        )
        _fail(type(fact["group_index"]) is int
              and fact["group_index"] == expected_index,
              "IntegrityConflict", "Validate")
        basis = _enum(fact["basis"], frozenset({
            "ExactContentIdentity", "Provisional", "ExplicitRelationshipEvidence",
        }))
        revision = _unsigned(fact["revision"], 32, positive=True)
        evidence_sha256 = fact["evidence_sha256"]
        _fail(type(evidence_sha256) is str and _HEX64.fullmatch(evidence_sha256) is not None,
              "IntegrityConflict", "Validate")
        relationship_facts.append((basis, revision, evidence_sha256))

    privacy_value_document = _closed(
        document["fixture_privacy_values"],
        {"display_names", "location_display_values", "bounded_context_values"},
    )
    privacy_display_names = _fixture_privacy_values(
        privacy_value_document["display_names"],
        maximum_bytes=C5_FIXTURE_PRIVACY_DISPLAY_MAX_BYTES,
    )
    privacy_location_displays = _fixture_privacy_values(
        privacy_value_document["location_display_values"],
        maximum_bytes=C5_FIXTURE_PRIVACY_DISPLAY_MAX_BYTES,
    )
    privacy_context_values = _fixture_privacy_values(
        privacy_value_document["bounded_context_values"],
        maximum_bytes=C5_FIXTURE_PRIVACY_CONTEXT_MAX_BYTES,
    )
    _fail(
        len(privacy_display_names)
        + len(privacy_location_displays)
        + len(privacy_context_values)
        <= C5_FIXTURE_PRIVACY_MAX_VALUES,
        "ResourceLimitExceeded", "Validate",
    )

    digest_document = {
        key: document[key] for key in (
            "fixture_manifest_sha256", "fixture_set_sha256",
            "fixture_byte_inventory_sha256", "oracle_contract_sha256",
            "canonicalization_id", "identity_scheme_revision",
            "relationship_facts", "identity_groups", "fixture_privacy_values",
        )
    }
    identity_digest = hashlib.sha256(canonical_c5_source_bytes(digest_document)).hexdigest()
    _fail(identity_digest == grant.fixture_identity_manifest_sha256,
          "IntegrityConflict", "Validate")
    return C5FixtureIdentityManifest(
        session_id=authorized_session.extension.session_id,
        session_authorization_sha256=authorized_session.extension.session_authorization_sha256,
        fixture_manifest_sha256=authorized_session.authorization.fixture_manifest_sha256,
        fixture_set_sha256=str(document["fixture_set_sha256"]),
        fixture_byte_inventory_sha256=str(document["fixture_byte_inventory_sha256"]),
        fixture_identity_manifest_sha256=identity_digest,
        oracle_contract_sha256=str(grant.oracle_contract_sha256),
        source_ref="",
        source_sha256=source_sha256,
        owner_approval_sha256=authorized_session.extension.owner_approval_sha256,
        identity_groups=canonical_groups or (),
        canonicalization_id=C5_IDENTITY_CANONICALIZATION_V1,
        identity_scheme_revision=1,
        verifier_identity=verifier_identity,
        verifier_version=verifier_version,
        relationship_facts=tuple(relationship_facts),
        privacy_display_names=privacy_display_names,
        privacy_location_displays=privacy_location_displays,
        privacy_context_values=privacy_context_values,
        _source_bytes=source_bytes,
        _seal=_C5_SOURCE_SEAL,
    )


def validate_c5_fixture_privacy_manifest(
    fixture_identity_manifest: object,
    *,
    authorized_session: ObserverAuthorizedSession,
    grant_ref: str,
) -> C5FixtureIdentityManifest:
    """Require the independently authorized H manifest used for frame screening."""
    attempt_grant = _authorized_grant(authorized_session, grant_ref)
    membership_grants = tuple(
        grant for grant in authorized_session.extension.attempt_grants
        if grant.assertion_key == "C5.backend-membership.complete"
        and grant.observer_operation == "AllActiveLibraryMembership"
        and grant.source_artifact_scope == "C5MembershipAndHostEvidenceV1"
    )
    if (
        len(membership_grants) != 1
        or attempt_grant.assertion_key != "C5.backend-membership.complete"
        or attempt_grant.source_artifact_scope not in {
            "C5MembershipAndHostEvidenceV1", "C5TerminalAddScanV1"
        }
        or attempt_grant.fixture_identity_manifest_sha256
        != membership_grants[0].fixture_identity_manifest_sha256
    ):
        raise ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
    grant = membership_grants[0]
    if (
        type(fixture_identity_manifest) is not C5FixtureIdentityManifest
        or fixture_identity_manifest._seal is not _C5_SOURCE_SEAL
    ):
        raise ObserverEvidenceError("IncompleteEvidence", "Validate")
    # The ledger assigns source_ref after parsing. Rebuild all other facts from
    # the pinned document before using any caller-supplied privacy permissions.
    parsed = parse_c5_fixture_identity_source(
        fixture_identity_manifest._source_bytes,
        authorized_session=authorized_session,
        grant_ref=grant.grant_ref,
    )
    bound = replace(parsed, source_ref=fixture_identity_manifest.source_ref)
    _fail(bound == fixture_identity_manifest, "IntegrityConflict", "Validate")
    return bound


_C5_DISPLAY_FIELDS = frozenset({
    "fallbackTitle", "displayTitle", "sortTitle", "displayName",
    "sourceDisplayName", "rootDisplayName", "developers", "publishers",
    "genres", "presentationRegion", "presentationLanguages",
})
_C5_LOCATION_FIELDS = frozenset({
    "safeLocationDisplay", "safeLocationPresentation",
})
_C5_CONTEXT_FIELDS = frozenset({
    "safeContext", "failureReason", "description", "selectionReason",
    "releaseDate", "associationKey", "errorCode", "field", "artworkType",
})
_C5_SAFE_STRING_FIELDS = frozenset({
    "protocol_id", "request_id", "connection_id", "attempt_id",
    "kind", "query", "platformId", "contentType",
    "lifecycle", "hydrationState", "availabilityState", "relationship",
    # The closed membership parser validates each ID before private persistence.
    "gameIds",
    "groupingBasis", "presence", "identification", "operationType",
    "state", "status", "trigger", "mode",
    "jobRunId", "scanRunId",
    "libraryRootId", "gameId", "requestedGameId", "canonicalGameId",
    "gameContentId", "sourceEntryId", "librarySourceId",
    "lastObservedScanId", "traceId", "digest",
})
_C5_FORBIDDEN_PRIVATE_KEYS = frozenset({
    "credential", "password", "secret", "viewtoken", "token", "cursor",
    "deviceid", "screenshot", "rawxml",
})


def _check_c5_privacy_text(value: object, approved: tuple[str, ...]) -> None:
    if type(value) is not str or value not in approved:
        raise ObserverEvidenceError("IncompleteEvidence", "Validate")


def _walk_c5_private_response(
    value: object,
    *,
    manifest: C5FixtureIdentityManifest,
    parent_key: str | None = None,
    schemes: frozenset[str] | None = None,
) -> None:
    """Check free text against the pinned fixture before retaining exact frames."""
    if schemes is None:
        schemes = frozenset(
            identity[2] for group in manifest.identity_groups for identity in group
        )
    if type(value) is dict:
        for key, child in value.items():
            if type(key) is not str:
                raise ObserverEvidenceError("MalformedRequest", "Validate")
            normalized_key = re.sub(r"[^a-z0-9]", "", key.casefold())
            if any(forbidden in normalized_key for forbidden in _C5_FORBIDDEN_PRIVATE_KEYS):
                raise ObserverEvidenceError("IncompleteEvidence", "Validate")
            if key in _C5_DISPLAY_FIELDS:
                items = child if type(child) is list else [child]
                for item in items:
                    if item is None:
                        continue
                    _check_c5_privacy_text(item, manifest.privacy_display_names)
            elif key in _C5_LOCATION_FIELDS:
                _check_c5_privacy_text(child, manifest.privacy_location_displays)
            elif key in _C5_CONTEXT_FIELDS:
                if key == "safeContext" and type(child) is list:
                    for entry in child:
                        if type(entry) is not dict or set(entry) != {"field", "value"}:
                            raise ObserverEvidenceError("MalformedRequest", "Validate")
                        if (
                            type(entry["field"]) is not str
                            or len(entry["field"].encode("utf-8")) > 256
                            or not re.fullmatch(r"[A-Za-z0-9._-]+", entry["field"])
                        ):
                            raise ObserverEvidenceError("IncompleteEvidence", "Validate")
                        _check_c5_privacy_text(
                            entry["value"], manifest.privacy_context_values
                        )
                elif child is not None:
                    _check_c5_privacy_text(child, manifest.privacy_context_values)
            _walk_c5_private_response(child, manifest=manifest, parent_key=key, schemes=schemes)
    elif type(value) is list:
        for child in value:
            _walk_c5_private_response(child, manifest=manifest, parent_key=parent_key, schemes=schemes)
    elif type(value) is str:
        if parent_key in _C5_DISPLAY_FIELDS:
            _check_c5_privacy_text(value, manifest.privacy_display_names)
        elif parent_key in _C5_LOCATION_FIELDS:
            _check_c5_privacy_text(value, manifest.privacy_location_displays)
        elif parent_key in _C5_CONTEXT_FIELDS or parent_key == "value":
            _check_c5_privacy_text(value, manifest.privacy_context_values)
        elif parent_key == "schemeId":
            if value not in schemes:
                _check_c5_privacy_text(value, manifest.privacy_context_values)
        elif parent_key in {"phase", "statusKey"}:
            standard = "complete" if parent_key == "phase" else "status.complete"
            if value != standard:
                _check_c5_privacy_text(value, manifest.privacy_context_values)
        elif parent_key not in _C5_SAFE_STRING_FIELDS:
            raise ObserverEvidenceError("IncompleteEvidence", "Validate")
        if (
            "/" in value
            or "\\" in value
            or "://" in value
            or "<" in value
            or ">" in value
            or ".." in value
            or value.startswith("~")
        ):
            raise ObserverEvidenceError("IncompleteEvidence", "Validate")


def parse_c5_observer_success_exchange(
    request_frame: bytes,
    response_frame: bytes,
    *,
    expected_identity: ObserverWireIdentity,
    authorized_session: ObserverAuthorizedSession,
    grant_ref: str,
    fixture_identity_manifest: object,
) -> ObserverMembershipObservation | C5TerminalAddScanObservation:
    """Replay exact C5 frames after fixture-only privacy eligibility is proven."""
    manifest = validate_c5_fixture_privacy_manifest(
        fixture_identity_manifest,
        authorized_session=authorized_session,
        grant_ref=grant_ref,
    )
    observation = parse_observer_success_exchange(
        request_frame,
        response_frame,
        expected_identity=expected_identity,
        authorized_session=authorized_session,
        grant_ref=grant_ref,
    )
    if type(observation) not in {
        ObserverMembershipObservation, C5TerminalAddScanObservation
    }:
        raise ObserverEvidenceError("UnsupportedOperation", "Validate")
    response_body = _frame_body(response_frame, RESPONSE_BODY_MAX_BYTES)
    response_document = _decode_json_body(response_body, RESPONSE_BODY_MAX_BYTES)
    _walk_c5_private_response(response_document, manifest=manifest)
    return observation


def parse_c5_fixture_baseline_source(
    source_bytes: bytes,
    *,
    authorized_session: ObserverAuthorizedSession,
) -> C5FixtureBaselineObservation:
    """Validate a bounded H attestation for the exact owner-pinned fixture set."""
    fields = {
        "record_type", "record_version", "session_id",
        "session_authorization_sha256", "authorization_extension_sha256",
        "owner_approval_sha256", "fixture_manifest_sha256", "fixture_set_sha256",
        "fixture_byte_inventory_sha256", "baseline_status", "verifier_identity",
        "verifier_version", "verified_at_utc",
    }
    document, source_sha256 = _c5_private_source_document(
        source_bytes,
        maximum=C5_FIXTURE_BASELINE_MAX_BYTES,
        record_type="argus.observer.c5-fixture-baseline-attestation",
        fields=fields,
    )
    _c5_source_authority(document, authorized_session)
    _fail(
        document["baseline_status"] in {"INTACT", "CHANGED"}
        and type(document["fixture_set_sha256"]) is str
        and _HEX64.fullmatch(document["fixture_set_sha256"]) is not None
        and type(document["fixture_byte_inventory_sha256"]) is str
        and _HEX64.fullmatch(document["fixture_byte_inventory_sha256"]) is not None,
        "IntegrityConflict", "Validate",
    )
    verifier_identity, verifier_version = _source_verifier(document)
    verified_at = _utc_timestamp(document["verified_at_utc"])
    require_live_observer_authorization(authorized_session, verified_at)
    return C5FixtureBaselineObservation(
        session_id=authorized_session.extension.session_id,
        session_authorization_sha256=authorized_session.extension.session_authorization_sha256,
        fixture_manifest_sha256=authorized_session.authorization.fixture_manifest_sha256,
        fixture_set_sha256=str(document["fixture_set_sha256"]),
        fixture_byte_inventory_sha256=str(document["fixture_byte_inventory_sha256"]),
        source_ref="",
        source_sha256=source_sha256,
        intact=document["baseline_status"] == "INTACT",
        verifier_identity=verifier_identity,
        verifier_version=verifier_version,
        verified_at_utc=verified_at.isoformat().replace("+00:00", "Z"),
        _seal=_C5_SOURCE_SEAL,
    )


def parse_c5_admission_window_source(
    source_bytes: bytes,
    *,
    authorized_session: ObserverAuthorizedSession,
    membership_grant_ref: str,
    terminal_grant_ref: str,
    membership_identity: ObserverWireIdentity,
    terminal: C5TerminalAddScanObservation,
) -> C5HostAdmissionWindow:
    """Parse the bounded host-clock attestation before independent ledger checks."""
    fields = {
        "record_type", "record_version", "session_id",
        "session_authorization_sha256", "authorization_extension_sha256",
        "owner_approval_sha256", "membership_grant_ref", "membership_operation_id",
        "membership_attempt_id", "terminal_grant_ref", "terminal_operation_id",
        "terminal_observer_operation_id",
        "terminal_attempt_id", "terminal_job_run_id",
        "terminal_observed_host_monotonic_ns", "membership_started_host_monotonic_ns",
        "membership_finished_host_monotonic_ns", "cleanup_started_host_monotonic_ns",
        "membership_mutation_operation_ids", "ledger_session_id", "ledger_record_count",
        "ledger_head_sha256", "terminal_record_sequence",
        "membership_record_sequence",
    }
    document, source_sha256 = _c5_private_source_document(
        source_bytes,
        maximum=C5_ADMISSION_WINDOW_MAX_BYTES,
        record_type="argus.observer.c5-admission-window-attestation",
        fields=fields,
        record_version=2,
    )
    _fail(
        document["session_id"] == authorized_session.extension.session_id
        and document["session_authorization_sha256"]
        == authorized_session.extension.session_authorization_sha256
        and document["authorization_extension_sha256"]
        == authorized_session.extension.extension_sha256
        and document["owner_approval_sha256"]
        == authorized_session.extension.owner_approval_sha256,
        "IntegrityConflict", "Validate",
    )
    membership_grant = _authorized_grant(
        authorized_session, membership_grant_ref,
        operation="AllActiveLibraryMembership",
    )
    terminal_grant = _authorized_grant(
        authorized_session, terminal_grant_ref, operation="GetJob"
    )
    mutation_ids_value = document["membership_mutation_operation_ids"]
    _fail(type(mutation_ids_value) is list and len(mutation_ids_value) <= 1024,
          "ResourceLimitExceeded", "Validate")
    mutation_ids = tuple(_private_text(value) for value in mutation_ids_value)
    _fail(len(set(mutation_ids)) == len(mutation_ids),
          "IntegrityConflict", "Validate")
    times = {}
    for key in (
        "terminal_observed_host_monotonic_ns",
        "membership_started_host_monotonic_ns",
        "membership_finished_host_monotonic_ns",
    ):
        times[key] = _unsigned(document[key], 64)
    cleanup = document["cleanup_started_host_monotonic_ns"]
    if cleanup is not None:
        cleanup = _unsigned(cleanup, 64)
    record_count = _unsigned(document["ledger_record_count"], 32, positive=True)
    terminal_sequence = _unsigned(document["terminal_record_sequence"], 32, positive=True)
    membership_sequence = _unsigned(document["membership_record_sequence"], 32, positive=True)
    _fail(
        document["membership_grant_ref"] == membership_grant.grant_ref
        and document["membership_operation_id"] == membership_grant.operation_id
        and document["membership_attempt_id"] == membership_identity.attempt_id
        and document["terminal_grant_ref"] == terminal_grant.grant_ref
        and document["terminal_operation_id"] == terminal.operation_id
        and document["terminal_observer_operation_id"]
        == terminal.observer_operation_id
        and terminal_grant.operation_id == terminal.observer_operation_id
        and document["terminal_attempt_id"] == terminal.observer_attempt_id
        and document["terminal_job_run_id"] == terminal.job_run_id
        and document["ledger_session_id"] == authorized_session.extension.session_id
        and type(document["ledger_head_sha256"]) is str
        and _HEX64.fullmatch(document["ledger_head_sha256"]) is not None
        and terminal_sequence < membership_sequence == record_count
        and membership_sequence >= 2
        and times["terminal_observed_host_monotonic_ns"]
        <= times["membership_started_host_monotonic_ns"]
        <= times["membership_finished_host_monotonic_ns"]
        and (cleanup is None or cleanup > times["membership_finished_host_monotonic_ns"]),
        "IntegrityConflict", "Validate",
    )
    return C5HostAdmissionWindow(
        session_id=authorized_session.extension.session_id,
        session_authorization_sha256=authorized_session.extension.session_authorization_sha256,
        membership_attempt_id=membership_identity.attempt_id,
        terminal_observed_host_monotonic_ns=times["terminal_observed_host_monotonic_ns"],
        membership_started_host_monotonic_ns=times["membership_started_host_monotonic_ns"],
        membership_finished_host_monotonic_ns=times["membership_finished_host_monotonic_ns"],
        cleanup_started_host_monotonic_ns=cleanup,
        membership_mutation_operation_ids=mutation_ids,
        source_ref="",
        source_sha256=source_sha256,
        terminal_operation_id=terminal.operation_id,
        terminal_observer_operation_id=terminal.observer_operation_id,
        terminal_grant_ref=terminal_grant.grant_ref,
        terminal_attempt_id=terminal.observer_attempt_id,
        terminal_job_run_id=terminal.job_run_id,
        membership_operation_id=membership_grant.operation_id,
        ledger_session_id=str(document["ledger_session_id"]),
        ledger_record_count=record_count,
        ledger_head_sha256=str(document["ledger_head_sha256"]),
        terminal_record_sequence=terminal_sequence,
        membership_record_sequence=membership_sequence,
        _seal=_C5_SOURCE_SEAL,
    )


def evaluate_c5_membership(
    observation: object,
    *,
    authorized_session: object | None = None,
    terminal: object | None,
    fixture_baseline: object | None,
    fixture_identity_manifest: object | None,
    admission_window: object | None,
) -> C5OracleOutcome:
    """Classify C5 only after independently sourced admission prerequisites."""
    if (type(observation) is not ObserverMembershipObservation
            or observation._seal is not _OBSERVER_AUTHORIZATION_SEAL):
        return _c5_outcome("BLOCKED", "product_membership_observation_unavailable")
    if (
        type(authorized_session) is not ObserverAuthorizedSession
        or authorized_session._seal is not _OBSERVER_AUTHORIZATION_SEAL
    ):
        return _c5_outcome(
            "BLOCKED", "successor_session_authorization_unavailable", observation
        )
    try:
        membership_grant = _authorized_grant(
            authorized_session,
            observation.grant_ref,
            operation="AllActiveLibraryMembership",
        )
    except ObserverEvidenceError:
        return _c5_outcome(
            "BLOCKED", "successor_membership_grant_unavailable", observation
        )
    if (
        membership_grant.assertion_key != "C5.backend-membership.complete"
        or membership_grant.source_artifact_scope
        != "C5MembershipAndHostEvidenceV1"
        or observation.session_id != authorized_session.extension.session_id
        or observation.session_authorization_sha256
        != authorized_session.extension.session_authorization_sha256
        or observation.extension_sha256
        != authorized_session.extension.extension_sha256
        or observation.owner_approval_sha256
        != authorized_session.extension.owner_approval_sha256
        or observation.observer_approval_sha256
        != authorized_session.extension.observer_approval_sha256
        or observation.operation_id != membership_grant.operation_id
        or observation.fixture_manifest_sha256
        != authorized_session.authorization.fixture_manifest_sha256
        or observation.fixture_identity_manifest_sha256
        != membership_grant.fixture_identity_manifest_sha256
        or observation.oracle_contract_sha256 != membership_grant.oracle_contract_sha256
    ):
        return _c5_outcome(
            "BLOCKED", "successor_membership_authorization_mismatch", observation
        )

    prereqs = (terminal, fixture_baseline, fixture_identity_manifest, admission_window)
    if any(value is None for value in prereqs):
        return _c5_outcome("BLOCKED", "c5_admission_prerequisite_unavailable", observation)
    if (
        type(terminal) is not C5TerminalAddScanObservation
        or terminal._seal is not _C5_SOURCE_SEAL
        or type(fixture_baseline) is not C5FixtureBaselineObservation
        or fixture_baseline._seal is not _C5_SOURCE_SEAL
        or type(fixture_identity_manifest) is not C5FixtureIdentityManifest
        or fixture_identity_manifest._seal is not _C5_SOURCE_SEAL
        or type(admission_window) is not C5HostAdmissionWindow
        or admission_window._seal is not _C5_SOURCE_SEAL
    ):
        return _c5_outcome("BLOCKED", "c5_admission_source_unverified", observation)

    try:
        require_live_observer_authorization(
            authorized_session, _utc_timestamp(fixture_baseline.verified_at_utc)
        )
    except ObserverEvidenceError:
        return _c5_outcome("BLOCKED", "c5_admission_source_unverified", observation)

    terminal_ref_ok = (
        type(terminal.job_run_id) is str
        and _HEX32.fullmatch(terminal.job_run_id) is not None
    )
    terminal_attempt_ok = (
        type(terminal.observer_attempt_id) is str
        and _HEX32.fullmatch(terminal.observer_attempt_id) is not None
    )
    try:
        terminal_grant = _authorized_grant(
            authorized_session, terminal.grant_ref, operation="GetJob"
        )
    except ObserverEvidenceError:
        return _c5_outcome(
            "BLOCKED", "successor_terminal_grant_unavailable", observation,
            terminal=terminal,
        )
    terminal_binding_ok = (
        type(terminal.session_id) is str
        and _HEX32.fullmatch(terminal.session_id) is not None
        and type(terminal.session_authorization_sha256) is str
        and _HEX64.fullmatch(terminal.session_authorization_sha256) is not None
        and type(terminal.operation_id) is str
        and type(terminal.job_run_id) is str
        and _HEX32.fullmatch(terminal.job_run_id) is not None
        and type(terminal.terminal_scan_state) is str
        and type(terminal.observer_response_sha256) is str
        and _HEX64.fullmatch(terminal.observer_response_sha256) is not None
    )
    authorized_add_scan_ids = tuple(
        operation.operation_id
        for operation in authorized_session.authorization.operations
        if dict(operation.arguments).get("action") == "add_and_scan"
    )
    if (
        not terminal_ref_ok or not terminal_attempt_ok or not terminal_binding_ok
        or not _valid_c5_source_reference(
            terminal.source_ref, terminal.source_sha256
        )
        or type(terminal.grant_ref) is not str
        or type(terminal.observer_operation_id) is not str
        or type(terminal.observer_request_sha256) is not str
        or _HEX64.fullmatch(terminal.observer_request_sha256) is None
        or type(terminal.source_record_sha256) is not str
        or _HEX64.fullmatch(terminal.source_record_sha256) is None
        or terminal.operation_type != "library_scan"
        or terminal.observer_started_elapsed_realtime_ms
        > terminal.observer_finished_elapsed_realtime_ms
        or type(terminal.terminal_scan_state) is not str
        or terminal.terminal_scan_state not in {"completed", "completed_with_issues"}
        or len(authorized_add_scan_ids) != 1
        or terminal.operation_id != authorized_add_scan_ids[0]
        or terminal.grant_ref == observation.grant_ref
        or terminal_grant.assertion_key != "C5.backend-membership.complete"
        or terminal_grant.source_artifact_scope != "C5TerminalAddScanV1"
        or terminal_grant.operation_id != terminal.observer_operation_id
        or terminal_grant.authorized_job_run_id != terminal.job_run_id
        or terminal.observer_attempt_id == observation.identity.attempt_id
        or terminal.source_ref == observation.source_artifact_ref
        or terminal.observer_response_sha256 == observation.response_sha256
        or terminal.observer_attempt_id == ""
        or not terminal.scan_runs
        or any(
            type(scan) is not C5ScanRunObservation
            or scan._seal is not _C5_SOURCE_SEAL
            or scan.job_run_id != terminal.job_run_id
            or scan.status not in {"complete", "partial", "failed", "cancelled", "abandoned"}
            for scan in terminal.scan_runs
        )
        or terminal.session_id != observation.session_id
        or terminal.session_authorization_sha256 != observation.session_authorization_sha256
        or fixture_baseline.session_id != observation.session_id
        or fixture_baseline.session_authorization_sha256 != observation.session_authorization_sha256
        or fixture_baseline.fixture_manifest_sha256 != observation.fixture_manifest_sha256
        or fixture_baseline.fixture_set_sha256
        != fixture_identity_manifest.fixture_set_sha256
        or fixture_baseline.fixture_byte_inventory_sha256
        != fixture_identity_manifest.fixture_byte_inventory_sha256
        or type(fixture_baseline.intact) is not bool
        or not fixture_baseline.intact
        or not _valid_c5_source_reference(
            fixture_baseline.source_ref, fixture_baseline.source_sha256
        )
        or fixture_identity_manifest.session_id != observation.session_id
        or fixture_identity_manifest.session_authorization_sha256
        != observation.session_authorization_sha256
        or fixture_identity_manifest.fixture_manifest_sha256
        != observation.fixture_manifest_sha256
        or fixture_identity_manifest.fixture_set_sha256
        != fixture_baseline.fixture_set_sha256
        or fixture_identity_manifest.fixture_identity_manifest_sha256
        != observation.fixture_identity_manifest_sha256
        or fixture_identity_manifest.oracle_contract_sha256
        != observation.oracle_contract_sha256
        or fixture_identity_manifest.owner_approval_sha256
        != observation.owner_approval_sha256
        or fixture_identity_manifest.canonicalization_id
        != C5_IDENTITY_CANONICALIZATION_V1
        or fixture_identity_manifest.identity_scheme_revision != 1
        or not fixture_identity_manifest.verifier_identity
        or not fixture_identity_manifest.verifier_version
        or len(fixture_identity_manifest.relationship_facts)
        != len(fixture_identity_manifest.identity_groups)
        or not _valid_c5_source_reference(
            fixture_identity_manifest.source_ref,
            fixture_identity_manifest.source_sha256,
        )
        or not _valid_c5_source_reference(
            admission_window.source_ref, admission_window.source_sha256
        )
        or admission_window.session_id != observation.session_id
        or admission_window.session_authorization_sha256
        != observation.session_authorization_sha256
        or admission_window.membership_attempt_id != observation.identity.attempt_id
        or admission_window.membership_operation_id != membership_grant.operation_id
        or admission_window.terminal_grant_ref != terminal.grant_ref
        or admission_window.terminal_operation_id != terminal.operation_id
        or admission_window.terminal_observer_operation_id
        != terminal.observer_operation_id
        or admission_window.terminal_attempt_id != terminal.observer_attempt_id
        or admission_window.terminal_job_run_id != terminal.job_run_id
        or admission_window.ledger_session_id != authorized_session.extension.session_id
        or type(admission_window.ledger_record_count) is not int
        or admission_window.ledger_record_count <= 0
        or type(admission_window.ledger_head_sha256) is not str
        or _HEX64.fullmatch(admission_window.ledger_head_sha256) is None
        or type(admission_window.terminal_record_sequence) is not int
        or type(admission_window.membership_record_sequence) is not int
        or not 0 < admission_window.terminal_record_sequence
        < admission_window.membership_record_sequence
        == admission_window.ledger_record_count
        or type(admission_window.membership_mutation_operation_ids) is not tuple
        or admission_window.membership_mutation_operation_ids
        or any(type(operation_id) is not str or not operation_id
               for operation_id in admission_window.membership_mutation_operation_ids)
        or any(type(value) is not int or value < 0 for value in (
            admission_window.terminal_observed_host_monotonic_ns,
            admission_window.membership_started_host_monotonic_ns,
            admission_window.membership_finished_host_monotonic_ns,
        ))
        or admission_window.cleanup_started_host_monotonic_ns is not None
        and (type(admission_window.cleanup_started_host_monotonic_ns) is not int
             or admission_window.cleanup_started_host_monotonic_ns < 0)
        or admission_window.terminal_observed_host_monotonic_ns
        > admission_window.membership_started_host_monotonic_ns
        or admission_window.membership_started_host_monotonic_ns
        > admission_window.membership_finished_host_monotonic_ns
        or admission_window.cleanup_started_host_monotonic_ns is not None
        and admission_window.cleanup_started_host_monotonic_ns
        <= admission_window.membership_finished_host_monotonic_ns
        or len({
            terminal.source_ref,
            fixture_baseline.source_ref,
            fixture_identity_manifest.source_ref,
            admission_window.source_ref,
        }) != 4
    ):
        return _c5_outcome(
            "BLOCKED", "c5_admission_prerequisite_mismatch", observation,
            fixture_identity_source_ref=getattr(fixture_identity_manifest, "source_ref", None),
            fixture_identity_source_sha256=getattr(fixture_identity_manifest, "source_sha256", None),
            fixture_baseline_source_ref=getattr(fixture_baseline, "source_ref", None),
            fixture_baseline_source_sha256=getattr(fixture_baseline, "source_sha256", None),
            terminal_source_ref=(terminal.source_ref if terminal_attempt_ok else None),
            terminal_source_sha256=getattr(terminal, "source_sha256", None),
            host_window_source_ref=getattr(admission_window, "source_ref", None),
            host_window_source_sha256=getattr(admission_window, "source_sha256", None),
            terminal=terminal,
        )

    expected = _canonical_identity_groups(fixture_identity_manifest.identity_groups)
    observed = _canonical_identity_groups(observation.member_identity_groups)
    if expected is None:
        return _c5_outcome(
            "BLOCKED", "fixture_identity_manifest_incomplete", observation,
            fixture_identity_source_ref=fixture_identity_manifest.source_ref,
            fixture_identity_source_sha256=fixture_identity_manifest.source_sha256,
            fixture_baseline_source_ref=fixture_baseline.source_ref,
            fixture_baseline_source_sha256=fixture_baseline.source_sha256,
            terminal_source_ref=terminal.source_ref,
            terminal_source_sha256=terminal.source_sha256,
            host_window_source_ref=admission_window.source_ref,
            host_window_source_sha256=admission_window.source_sha256,
            terminal=terminal,
        )
    provenance = {
        "fixture_identity_source_ref": fixture_identity_manifest.source_ref,
        "fixture_identity_source_sha256": fixture_identity_manifest.source_sha256,
        "fixture_baseline_source_ref": fixture_baseline.source_ref,
        "fixture_baseline_source_sha256": fixture_baseline.source_sha256,
        "terminal_source_ref": terminal.source_ref,
        "terminal_source_sha256": terminal.source_sha256,
        "host_window_source_ref": admission_window.source_ref,
        "host_window_source_sha256": admission_window.source_sha256,
    }
    if observation.member_contradictions or observation.prior_lookup_contradictions:
        return _c5_outcome("FAILED", "membership_identity_contradiction", observation,
                           terminal=terminal, **provenance)
    if observed is None:
        return _c5_outcome("BLOCKED", "product_identity_attribution_ambiguous",
                           observation, terminal=terminal, **provenance)
    if observed != expected:
        return _c5_outcome(
            "FAILED", "complete_membership_differs_from_pinned_fixture",
            observation, terminal=terminal, **provenance,
        )
    return _c5_outcome(
        "PASSED", "complete_membership_matches_pinned_fixture",
        observation, terminal=terminal, **provenance,
    )
