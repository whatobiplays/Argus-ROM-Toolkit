"""Private, append-only persistence for inactive ObserverV1 evidence.

The active assessment reader and its 64 KiB bound remain unchanged. This
store uses the evidence package's descriptor-relative path checks while
keeping its closed receipt identities and byte limits independent of schema
v1.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import struct
import sys
import time
import threading
from pathlib import Path
from typing import Any, Callable, Protocol

from . import _evidence_storage as evidence_storage
from . import evidence
from . import manifest
from . import _observer_successor as successor


RECORD_SLOT_BYTES = 8 * 1024
CANDIDATE_RECEIPT_MAX_BYTES = 8 * 1024
FAILURE_RECEIPT_MAX_BYTES = 4 * 1024
RECORDS_PER_ATTEMPT = 3
ATTEMPT_LEASE_BYTES = 8
EXPECTED_HEAD_SLOT_COUNT = 2
EXPECTED_HEAD_SLOT_BYTES = 8 * 1024
MAX_STORED_BYTES = 2**63 - 1
STORE_DIRECTORY_NAME = "observer-successor-v1"
STORE_DIRECTORY_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
OBSERVER_SOURCE_PARSER_VERSION = "observer-v1-exact-frame-v2-privacy-v1"
_OPAQUE_REF = re.compile(r"[0-9a-f]{48}\Z")
_ZERO_BLOCK = bytes(RECORD_SLOT_BYTES)
_RECORD_TYPES = frozenset({
    "argus.observer.attempt-dispatch",
    "argus.observer.attempt-not-dispatched",
    "argus.observer.attempt-result",
    "argus.observer.c5-membership-candidate",
    "argus.observer.failure-attempt-receipt",
})


class PublicationStatus:
    """Stable publication states for inactive candidate receipts."""

    NOT_ATTEMPTED = "not_attempted"
    PUBLISHED = "published"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


class AttemptDispatchState:
    """Classify whether an observer request crossed the transport boundary."""

    NOT_RESERVED = "NOT_RESERVED"
    RESERVED = "RESERVED"
    CONFIRMED_NOT_DISPATCHED = "CONFIRMED_NOT_DISPATCHED"
    DISPATCHED_OR_UNCERTAIN = "DISPATCHED_OR_UNCERTAIN"


@dataclass(frozen=True)
class ObserverCapacityPlan:
    """Authorization-derived private storage reservation for one session."""

    attempt_count: int
    records_per_attempt: int
    record_slots: int
    record_bytes: int
    anchor_bytes: int
    receipt_reserved_bytes: int
    journal_overhead_bytes: int
    metadata_reserved_bytes: int
    attempt_lease_bytes: int
    source_artifact_count: int
    source_artifact_bytes: int
    total_capacity_bytes: int


@dataclass(frozen=True)
class ObserverReceiptProvenance:
    """Existing private H references required by the failure receipt contract."""

    target_ref: str
    artifact_ref: str
    authorization_ref: str
    rules_ref: str
    sanitizer_version: str
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class DurableReceiptIdentity:
    """Identity returned only after record and independent head readback."""

    record_type: str
    record_version: int
    session_id: str
    sequence: int
    record_sha256: str
    expected_head_sha256: str


@dataclass(frozen=True)
class ObserverEvidenceSnapshot:
    """Verified view of the append-only records and expected head."""

    session_id: str
    dispatched_attempt_count: int
    completed_attempt_count: int
    record_count: int
    expected_head_sha256: str
    source_artifact_refs: tuple[str, ...]


@dataclass(frozen=True)
class ObserverSourceArtifactBinding:
    """Private receipt binding for one sanitized, parsed Observer exchange."""

    record_type: str
    record_version: int
    session_id: str
    grant_ref: str
    operation_id: str
    assertion_key: str
    request_id: str
    connection_id: str
    attempt_id: str
    fixture_identity_manifest_sha256: str
    fixture_identity_manifest_source_sha256: str
    artifact_ref: str
    artifact_sha256: str
    artifact_bytes: int
    artifact_kind: str
    parser_version: str
    request_sha256: str
    response_sha256: str
    request_frame_bytes: int
    response_frame_bytes: int
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ObserverHostSourceArtifactBinding:
    """One H source artifact bound to the authorized C5 attempt."""

    record_type: str
    record_version: int
    source_kind: str
    session_id: str
    session_authorization_sha256: str
    authorization_extension_sha256: str
    owner_approval_sha256: str
    grant_ref: str
    operation_id: str
    source_operation_id: str
    attempt_id: str
    artifact_ref: str
    artifact_sha256: str
    artifact_bytes: int
    source_evidence_ref: str
    source_evidence_sha256: str
    _seal: object = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class ObserverHostSourceInput:
    """Bytes and a verified receipt reference for one private H source."""

    source_kind: str
    source_bytes: bytes
    source_operation_id: str
    source_evidence_ref: str
    source_evidence_sha256: str


@dataclass(frozen=True)
class ObserverCandidatePublication:
    """Keep the oracle result, publication status, and verified identity separate."""

    oracle_outcome: str
    oracle_reason: str
    durable_candidate_outcome: str | None
    publication_status: str
    durability_verified: bool
    durable_receipt_identity: DurableReceiptIdentity | None

    @property
    def candidate_outcome(self) -> str:
        """Report BLOCKED unless a published receipt proves the candidate result."""
        if (
            self.publication_status != PublicationStatus.PUBLISHED
            or self.durability_verified is not True
            or type(self.durable_receipt_identity) is not DurableReceiptIdentity
            or self.durable_candidate_outcome not in {"PASSED", "FAILED", "BLOCKED"}
        ):
            return "BLOCKED"
        return self.durable_candidate_outcome


@dataclass(frozen=True)
class ObserverAttemptExecution:
    """Host classification and verified publication state for one attempt."""

    attempt_outcome: str
    failure_code: str | None
    publication_status: str
    durability_verified: bool
    durable_receipt_identity: DurableReceiptIdentity | None
    observation: object | None
    dispatch_state: str = AttemptDispatchState.NOT_RESERVED
    durable_disposition_identity: DurableReceiptIdentity | None = None
    # This local sample makes no claim about durable receipt publication.
    host_finished_monotonic_ns: int | None = None


_WIRE_FIELDS = ("request_id", "connection_id", "attempt_id")


@dataclass
class _AttemptInvocation:
    """Each execute call can clean up only the reservation it acquired."""

    reservation: ObserverAttemptReservation | None = None
    marker_started: bool = False
    finished_ns: int | None = None


@dataclass(frozen=True)
class ObserverAttemptReservation:
    """In-memory capacity reservation held until dispatch or confirmed release."""

    grant_ref: str
    identity: successor.ObserverWireIdentity
    request_sha256: str
    request_body_bytes: int
    host_started_monotonic_ns: int
    host_deadline_monotonic_ns: int

    @property
    def dispatch_state(self) -> str:
        """Expose the reservation phase without treating it as a dispatched call."""
        return AttemptDispatchState.RESERVED


class ObserverFrameTransport(Protocol):
    """Exchange one framed request before an absolute host-monotonic deadline."""

    def exchange(
        self,
        request_frame: bytes,
        deadline_monotonic_ns: int,
        maximum_response_bytes: int,
    ) -> bytes:
        """Return a bounded frame or raise ObserverTransportFailure.

        A transport failure carries the exact bounded byte count and digest of
        the partial response frame. Plain socket errors are valid only before
        any response bytes have been consumed.
        """


_SOURCE_ARTIFACT_SEAL = object()
_HOST_SOURCE_ARTIFACT_SEAL = object()
_RECEIPT_PROVENANCE_SEAL = object()

_SOURCE_SLOT_LAYOUT = {
    "C5MembershipAndHostEvidenceV1": (
        ("membership-exchange", successor.SOURCE_ARTIFACT_MAX_BYTES),
        ("fixture-identity-manifest", successor.C5_FIXTURE_IDENTITY_MANIFEST_MAX_BYTES),
        ("fixture-baseline", successor.C5_FIXTURE_BASELINE_MAX_BYTES),
        ("admission-window", successor.C5_ADMISSION_WINDOW_MAX_BYTES),
    ),
    "C5TerminalAddScanV1": (
        ("terminal-add-scan", successor.C5_TERMINAL_ADD_SCAN_MAX_BYTES),
    ),
}


def _checked_capacity_bytes(
    attempt_count: int,
    records_per_attempt: int,
    bytes_per_record: int,
    anchor_slots: int = EXPECTED_HEAD_SLOT_COUNT,
) -> tuple[int, int, int]:
    """Return checked record, anchor, and total byte counts."""
    for value in (attempt_count, records_per_attempt, bytes_per_record, anchor_slots):
        if type(value) is not int or value < 0:
            raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
    if bytes_per_record == 0:
        raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
    record_slots = attempt_count * records_per_attempt
    if record_slots > MAX_STORED_BYTES // bytes_per_record:
        raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Validate")
    record_bytes = record_slots * bytes_per_record
    if anchor_slots > MAX_STORED_BYTES // EXPECTED_HEAD_SLOT_BYTES:
        raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Validate")
    anchor_bytes = anchor_slots * EXPECTED_HEAD_SLOT_BYTES
    if record_bytes > MAX_STORED_BYTES - anchor_bytes:
        raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Validate")
    return record_slots, record_bytes, record_bytes + anchor_bytes


def capacity_plan(
    authorized_session: successor.ObserverAuthorizedSession,
) -> ObserverCapacityPlan:
    """Calculate capacity only from a loaded, owner-approved extension."""
    if (
        type(authorized_session) is not successor.ObserverAuthorizedSession
        or authorized_session._seal is not successor._OBSERVER_AUTHORIZATION_SEAL
    ):
        raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
    grants = authorized_session.extension.attempt_grants
    attempt_count = len(grants)
    record_slots, record_bytes, total_bytes = _checked_capacity_bytes(
        attempt_count, RECORDS_PER_ATTEMPT, RECORD_SLOT_BYTES
    )
    if attempt_count > MAX_STORED_BYTES // ATTEMPT_LEASE_BYTES:
        raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Validate")
    attempt_lease_bytes = attempt_count * ATTEMPT_LEASE_BYTES
    source_slots = [
        (grant, kind, maximum)
        for grant in grants
        if grant.source_artifact_scope is not None
        for kind, maximum in _SOURCE_SLOT_LAYOUT.get(
            grant.source_artifact_scope, ()
        )
    ]
    if sum(grant.source_artifact_scope is not None for grant in grants) != len(source_slots) and any(
        grant.source_artifact_scope not in _SOURCE_SLOT_LAYOUT
        for grant in grants if grant.source_artifact_scope is not None
    ):
        raise successor.ObserverEvidenceError("UnsupportedVersion", "Validate")
    source_artifact_bytes = 0
    for _grant, _kind, maximum in source_slots:
        if source_artifact_bytes > MAX_STORED_BYTES - maximum:
            raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Validate")
        source_artifact_bytes += maximum
    if total_bytes > MAX_STORED_BYTES - attempt_lease_bytes:
        raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Validate")
    metadata_reserved_bytes = total_bytes + attempt_lease_bytes
    if metadata_reserved_bytes > MAX_STORED_BYTES - source_artifact_bytes:
        raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Validate")
    return ObserverCapacityPlan(
        attempt_count=attempt_count,
        records_per_attempt=RECORDS_PER_ATTEMPT,
        record_slots=record_slots,
        record_bytes=record_bytes,
        anchor_bytes=total_bytes - record_bytes,
        receipt_reserved_bytes=attempt_count * RECORD_SLOT_BYTES,
        journal_overhead_bytes=(
            total_bytes - attempt_count * RECORD_SLOT_BYTES + attempt_lease_bytes
        ),
        metadata_reserved_bytes=metadata_reserved_bytes,
        attempt_lease_bytes=attempt_lease_bytes,
        source_artifact_count=len(source_slots),
        source_artifact_bytes=source_artifact_bytes,
        total_capacity_bytes=metadata_reserved_bytes + source_artifact_bytes,
    )


def _canonical(value: object) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=True, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("ascii")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise successor.ObserverEvidenceError("MalformedRequest", "Serialize") from None


def _library_session(authorized: successor.ObserverAuthorizedSession) -> bool:
    auth = authorized.authorization
    expected = hashlib.sha256(
        f"argus-library-interactions:{auth.authorization_id}:{auth.canonical_sha256}".encode()
    ).hexdigest()[:32]
    return authorized.extension.session_id == expected


def _source_phase(kind: str, authorized: successor.ObserverAuthorizedSession) -> str:
    # The completed membership record is part of the window digest. Only the
    # following assertion can cite that digest without a circular reference.
    if kind == "admission-window" and _library_session(authorized):
        return "admission-window"
    return "result"


def host_source(kind: str, data: bytes, operation_id: str) -> ObserverHostSourceInput:
    digest = hashlib.sha256(data).hexdigest()
    return ObserverHostSourceInput(kind, data, operation_id, _source_evidence_ref(digest), digest)


def _source_evidence_ref(digest: str) -> str:
    return "evidence-" + hashlib.sha256(f"evidence:{digest}".encode("ascii")).hexdigest()[:32]


def _artifact_reference(
    session_id: str,
    grant_ref: str,
    attempt_id: str,
    artifact_kind: str,
) -> str:
    material = "\0".join((session_id, grant_ref, attempt_id, artifact_kind))
    return hashlib.sha256(
        b"argus.observer.private-artifact.v1\0" + material.encode("ascii")
    ).hexdigest()[:48]


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise successor.ObserverEvidenceError("MalformedRequest", "Parse")
        result[key] = value
    return result


def _decode_object(data: bytes, maximum: int) -> dict[str, object]:
    if type(data) is not bytes or not data or len(data) > maximum:
        raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Parse")
    try:
        value = json.loads(
            data.decode("ascii", errors="strict"),
            object_pairs_hook=_unique_pairs,
            parse_float=lambda _value: (_ for _ in ()).throw(ValueError()),
            parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
        )
    except successor.ObserverEvidenceError:
        raise
    except (UnicodeError, ValueError, RecursionError, TypeError):
        raise successor.ObserverEvidenceError("MalformedRequest", "Parse") from None
    if type(value) is not dict:
        raise successor.ObserverEvidenceError("MalformedRequest", "Parse")
    return value


def _slot_bytes(document: dict[str, object]) -> bytes:
    encoded = _canonical(document)
    if len(encoded) + 4 > RECORD_SLOT_BYTES:
        raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Serialize")
    return struct.pack(">I", len(encoded)) + encoded + bytes(
        RECORD_SLOT_BYTES - 4 - len(encoded)
    )


def _decode_slot(data: bytes, maximum: int) -> dict[str, object] | None:
    if type(data) is not bytes or len(data) != maximum:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
    if data == bytes(maximum):
        return None
    if maximum < 4:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
    length = struct.unpack(">I", data[:4])[0]
    if length == 0 or length > maximum - 4:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
    body = data[4:4 + length]
    if data[4 + length:] != bytes(maximum - 4 - length):
        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
    document = _decode_object(body, maximum - 4)
    if _canonical(document) != body:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
    return document


def _pwrite_all(descriptor: int, encoded: bytes, offset: int) -> None:
    view = memoryview(encoded)
    written_total = 0
    while view:
        try:
            written = os.pwrite(descriptor, view, offset + written_total)
        except OSError:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Serialize") from None
        if written <= 0:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Serialize")
        written_total += written
        view = view[written:]


def _preallocate_descriptor(descriptor: int, byte_count: int) -> None:
    """Reserve physical blocks or fail before the session can dispatch."""
    if type(byte_count) is not int or byte_count <= 0 or byte_count > MAX_STORED_BYTES:
        raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Validate")
    try:
        os.ftruncate(descriptor, byte_count)
        if hasattr(os, "posix_fallocate"):
            os.posix_fallocate(descriptor, 0, byte_count)
        elif sys.platform == "darwin":
            fstore = struct.Struct("@Iiqqq")
            request = fstore.pack(0x00000004, 3, 0, byte_count, 0)
            allocated = fcntl.fcntl(descriptor, 42, request)
            if len(allocated) != fstore.size:
                raise OSError(errno.EIO, "invalid F_PREALLOCATE result")
            if fstore.unpack(allocated)[4] < byte_count:
                raise OSError(errno.ENOSPC, "incomplete preallocation")
        else:
            raise OSError(errno.ENOTSUP, "filesystem preallocation unavailable")
        os.fsync(descriptor)
    except OSError:
        raise successor.ObserverEvidenceError(
            "ResourceLimitExceeded", "Validate"
        ) from None


def _verify_private_file(
    directory_descriptor: int,
    name: str,
    expected_size: int,
    *,
    write: bool = False,
) -> int:
    if "/" in name or name in {"", ".", ".."}:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    descriptor = -1
    try:
        named = os.stat(name, dir_fd=directory_descriptor, follow_symlinks=False)
        flags = (os.O_RDWR if write else os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(name, flags, dir_fd=directory_descriptor)
        opened = os.fstat(descriptor)
    except OSError:
        if descriptor >= 0:
            os.close(descriptor)
        raise successor.ObserverEvidenceError("IntegrityConflict", "Read") from None
    if (
        not stat.S_ISREG(opened.st_mode)
        or opened.st_uid != os.geteuid()
        or stat.S_IMODE(opened.st_mode) != PRIVATE_FILE_MODE
        or opened.st_nlink != 1
        or (opened.st_dev, opened.st_ino) != (named.st_dev, named.st_ino)
        or opened.st_size != expected_size
    ):
        os.close(descriptor)
        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
    return descriptor


def _create_preallocated_file(
    directory_descriptor: int,
    name: str,
    byte_count: int,
) -> None:
    try:
        descriptor = os.open(
            name,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            PRIVATE_FILE_MODE,
            dir_fd=directory_descriptor,
        )
    except OSError:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate") from None
    try:
        _preallocate_descriptor(descriptor, byte_count)
        info = os.fstat(descriptor)
        named = os.stat(name, dir_fd=directory_descriptor, follow_symlinks=False)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != PRIVATE_FILE_MODE
            or info.st_nlink != 1
            or (info.st_dev, info.st_ino) != (named.st_dev, named.st_ino)
            or info.st_size != byte_count
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    finally:
        os.close(descriptor)


def _binding_document(
    authorized_session: successor.ObserverAuthorizedSession,
    provenance: ObserverReceiptProvenance,
) -> dict[str, object]:
    if (
        type(provenance) is not ObserverReceiptProvenance
        or provenance._seal is not _RECEIPT_PROVENANCE_SEAL
    ):
        raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
    authorization = authorized_session.authorization
    extension = authorized_session.extension
    return {
        "session_id": extension.session_id,
        "session_authorization_sha256": extension.session_authorization_sha256,
        "authorization_extension_sha256": extension.extension_sha256,
        "owner_approval_sha256": extension.owner_approval_sha256,
        "extension_approval_sha256": extension.observer_approval_sha256,
        "target_ref": authorization.target_ref,
        "package_name": authorization.application_package,
        "artifact_sha256": authorization.apk_sha256,
        "plan_sha256": authorization.plan_sha256,
        "rules_sha256": authorization.rules_sha256,
        "fixture_manifest_sha256": authorization.fixture_manifest_sha256,
        "artifact_ref": provenance.artifact_ref,
        "authorization_ref": provenance.authorization_ref,
        "rules_ref": provenance.rules_ref,
        "sanitizer_version": provenance.sanitizer_version,
    }


def _observer_source_frames(
    authorized_session: successor.ObserverAuthorizedSession,
    grant: successor.ObserverOperationGrant,
    identity: successor.ObserverWireIdentity,
    observation: object,
    *,
    request_frame: bytes,
    response_frame: bytes,
    fixture_identity_manifest: successor.C5FixtureIdentityManifest,
) -> tuple[str, bytes]:
    """Screen one complete exchange, then retain its original framed bytes."""
    parsed = successor.parse_c5_observer_success_exchange(
        request_frame,
        response_frame,
        expected_identity=identity,
        authorized_session=authorized_session,
        grant_ref=grant.grant_ref,
        fixture_identity_manifest=fixture_identity_manifest,
    )
    if parsed != observation:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    if type(observation) is successor.ObserverMembershipObservation:
        if grant.source_artifact_scope != "C5MembershipAndHostEvidenceV1":
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "Validate")
        kind = "membership-exchange"
    elif type(observation) is successor.C5TerminalAddScanObservation:
        if grant.source_artifact_scope != "C5TerminalAddScanV1":
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "Validate")
        kind = "terminal-add-scan"
    else:
        raise successor.ObserverEvidenceError("UnsupportedOperation", "Serialize")
    return kind, request_frame + response_frame


def receipt_provenance_from_session_spec(
    session_spec: evidence.SessionSpec,
    authorized_session: successor.ObserverAuthorizedSession,
) -> ObserverReceiptProvenance:
    """Bind receipt references to the existing typed execution pins."""
    if (
        type(session_spec) is not evidence.SessionSpec
        or type(authorized_session) is not successor.ObserverAuthorizedSession
        or authorized_session._seal is not successor._OBSERVER_AUTHORIZATION_SEAL
        or session_spec.session_id != authorized_session.extension.session_id
        or session_spec.authorization.manifest_sha256
        != authorized_session.authorization.canonical_sha256
        or session_spec.artifact.artifact_sha256
        != authorized_session.authorization.apk_sha256
        or session_spec.fixtures.manifest_sha256
        != authorized_session.authorization.fixture_manifest_sha256
        or session_spec.plan.plan_sha256 != authorized_session.authorization.plan_sha256
        or session_spec.rules.rules_sha256 != authorized_session.authorization.rules_sha256
        or session_spec.environment.target_ref != authorized_session.authorization.target_ref
    ):
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    refs = (
        (session_spec.environment.target_ref, "target"),
        (session_spec.artifact.artifact_ref, "artifact"),
        (session_spec.rules.rules_ref, "rules"),
    )
    for value, kind in refs:
        if (
            type(value) is not str
            or re.fullmatch(rf"{kind}-[0-9a-f]{{32}}", value) is None
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    return ObserverReceiptProvenance(
        target_ref=session_spec.environment.target_ref,
        artifact_ref=session_spec.artifact.artifact_ref,
        authorization_ref=session_spec.authorization.manifest_sha256,
        rules_ref=session_spec.rules.rules_ref,
        sanitizer_version="observer-failure-receipt-v1",
        _seal=_RECEIPT_PROVENANCE_SEAL,
    )


def _genesis_anchor(binding: dict[str, object]) -> dict[str, object]:
    value: dict[str, object] = {
        "record_type": "argus.observer.expected-head",
        "record_version": 1,
        **binding,
        "generation": 0,
        "record_count": 0,
        "head_sha256": "0" * 64,
        "previous_anchor_sha256": None,
    }
    value["anchor_sha256"] = hashlib.sha256(_canonical(value)).hexdigest()
    return value


def _anchor_document(
    binding: dict[str, object],
    *,
    previous: dict[str, object],
    record_count: int,
    head_sha256: str,
) -> dict[str, object]:
    value: dict[str, object] = {
        "record_type": "argus.observer.expected-head",
        "record_version": 1,
        **binding,
        "generation": record_count,
        "record_count": record_count,
        "head_sha256": head_sha256,
        "previous_anchor_sha256": previous["anchor_sha256"],
    }
    value["anchor_sha256"] = hashlib.sha256(_canonical(value)).hexdigest()
    return value


def _field(record: dict[str, object], key: str, expected_type: type) -> object:
    value = record.get(key)
    if type(value) is not expected_type:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    return value


def _failure_evidence_ref(session_id: str, attempt_id: str) -> str:
    digest = hashlib.sha256(
        f"argus-observer-failure-v1:{session_id}:{attempt_id}".encode("ascii")
    ).hexdigest()[:32]
    return f"evidence-{digest}"


def _validate_failure_receipt(receipt: object, binding: dict[str, object]) -> None:
    """Validate the closed §11.4 receipt before it reaches a durable slot."""
    fields = {
        "record_type", "record_version", "protocol_id", "protocol_version",
        "grant_ref", "operation_id",
        "assertion_alias", "operation_kind", "request_id", "connection_id",
        "attempt_id", "failure_code", "failure_stage", "application_error",
        "host_started_monotonic_ns", "host_deadline_monotonic_ns",
        "host_finished_monotonic_ns", "request_body_bytes", "response_body_bytes",
        "request_sha256", "response_sha256", "target_ref", "artifact_ref",
        "authorization_ref", "rules_ref", "sanitizer_version", "evidence_ref",
    }
    if type(receipt) is not dict or set(receipt) != fields:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    if (
        receipt["record_type"] != "argus.observer.failure-attempt-receipt"
        or type(receipt["record_version"]) is not int
        or receipt["record_version"] != 1
        or receipt["protocol_id"] != successor.PROTOCOL_ID
        or type(receipt["protocol_version"]) is not int
        or receipt["protocol_version"] != successor.PROTOCOL_VERSION
    ):
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    expected_binding = {
        "target_ref": binding["target_ref"],
        "artifact_ref": binding["artifact_ref"],
        "authorization_ref": binding["authorization_ref"],
        "rules_ref": binding["rules_ref"],
        "sanitizer_version": binding["sanitizer_version"],
    }
    if any(receipt[key] != expected for key, expected in expected_binding.items()):
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    for key, maximum in (
        ("grant_ref", 256), ("operation_id", 256),
        ("assertion_alias", 96), ("operation_kind", 64),
    ):
        value = receipt[key]
        if (
            type(value) is not str or not value
            or len(value.encode("utf-8")) > maximum
            or re.fullmatch(r"[A-Za-z0-9._:-]+", value) is None
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    if receipt["operation_kind"] not in successor._OBSERVER_OPERATIONS:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    identity = successor.ObserverWireIdentity(
        receipt["request_id"], receipt["connection_id"], receipt["attempt_id"]
    )
    if (
        type(receipt["assertion_alias"]) is not str
        or successor._GRANT_ASSERTION_RE.fullmatch(receipt["assertion_alias"]) is None
        or receipt["evidence_ref"] != _failure_evidence_ref(
            binding["session_id"], identity.attempt_id
        )
    ):
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    # This receipt has no field for independent package-scoped proof of ProcessLost.
    failure_codes = successor._OBSERVER_FAILURE_CODES | {"Disconnected"}
    if (
        type(receipt["failure_code"]) is not str
        or receipt["failure_code"] not in failure_codes
        or type(receipt["failure_stage"]) is not str
        or receipt["failure_stage"] not in successor._OBSERVER_FAILURE_STAGES
    ):
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    for key in (
        "host_started_monotonic_ns", "host_deadline_monotonic_ns",
        "host_finished_monotonic_ns", "request_body_bytes", "response_body_bytes",
    ):
        value = receipt[key]
        if type(value) is not int or value < 0 or value > 2**64 - 1:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    if not (
        receipt["host_started_monotonic_ns"] < receipt["host_deadline_monotonic_ns"]
        and receipt["host_finished_monotonic_ns"] >= receipt["host_started_monotonic_ns"]
        and 0 <= receipt["request_body_bytes"] <= successor.REQUEST_BODY_MAX_BYTES
        and 0 <= receipt["response_body_bytes"] <= successor.RESPONSE_BODY_MAX_BYTES
    ):
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    for key in ("request_sha256", "response_sha256"):
        value = receipt[key]
        if type(value) is not str or successor._HEX64.fullmatch(value) is None:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    if type(receipt["application_error"]) is not dict and receipt["application_error"] is not None:
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    if receipt["application_error"] is not None:
        if receipt["failure_code"] != "ApplicationFailure" or receipt["failure_stage"] != "Read":
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
        successor._validate_application_error(
            receipt["application_error"],
            game_not_found=receipt["application_error"].get("code")
            == "ARGUS.V1.CONFIGURATION.GAME_NOT_FOUND",
        )
    elif receipt["failure_code"] == "ApplicationFailure":
        raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
    if len(_canonical(receipt)) > FAILURE_RECEIPT_MAX_BYTES:
        raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Serialize")


class ObserverEvidenceStore:
    """Persist bounded attempt, source, and candidate records for one session."""

    def __init__(
        self,
        root: Path,
        authorized_session: successor.ObserverAuthorizedSession,
        session_spec: evidence.SessionSpec,
    ) -> None:
        if (
            type(authorized_session) is not successor.ObserverAuthorizedSession
            or authorized_session._seal is not successor._OBSERVER_AUTHORIZATION_SEAL
        ):
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
        c5_oracles = {
            grant.oracle_contract_sha256
            for grant in authorized_session.extension.attempt_grants
            if grant.source_artifact_scope in {"C5MembershipAndHostEvidenceV1", "C5TerminalAddScanV1"}
        }
        if len(c5_oracles) > 1:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
        self.root = Path(root).expanduser()
        self.authorized_session = authorized_session
        self.receipt_provenance = receipt_provenance_from_session_spec(
            session_spec, authorized_session
        )
        self.binding = _binding_document(authorized_session, self.receipt_provenance)
        self.plan = capacity_plan(authorized_session)
        self._lease_lock = threading.Lock()
        self._active_attempt_leases: dict[
            str, tuple[ObserverAttemptReservation, int, bool]
        ] = {}
        self._pending_attempt_reservations: dict[
            str, ObserverAttemptReservation
        ] = {}
        self.store_root = self.root / STORE_DIRECTORY_NAME
        self.session_directory = self.store_root / authorized_session.extension.session_id
        self.artifact_directory = self.session_directory / "artifacts"
        try:
            evidence_storage._ensure_private_directory(self.root, create=True)
            evidence_storage._ensure_private_directory(
                self.store_root, create=True, root=self.root
            )
            existing = evidence_storage._ensure_private_directory(
                self.session_directory,
                create=False,
                root=self.root,
                missing_ok=True,
            )
            created_for_this_open = existing is None
            evidence_storage._ensure_private_directory(
                self.session_directory, create=True, root=self.root
            )
            with self._lock():
                # A lone dispatch remains charged. It proves neither finish time nor response size.
                self._initialize_or_verify(created_for_this_open)
        except successor.ObserverEvidenceError:
            raise
        except Exception:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate") from None

    def _lock(self):
        return evidence_storage._stream_lock(
            self.session_directory,
            root=self.root,
            lock_name=".observer.lock",
        )

    def _artifact_grants(self) -> tuple[successor.ObserverOperationGrant, ...]:
        return tuple(
            grant for grant in self.authorized_session.extension.attempt_grants
            if grant.source_artifact_scope is not None
        )

    def _source_artifact_slots(
        self,
    ) -> tuple[tuple[successor.ObserverOperationGrant, str, int, int], ...]:
        slots: list[tuple[successor.ObserverOperationGrant, str, int, int]] = []
        for grant_index, grant in enumerate(self.authorized_session.extension.attempt_grants):
            for kind, maximum in _SOURCE_SLOT_LAYOUT.get(grant.source_artifact_scope, ()):
                slots.append((grant, kind, maximum, grant_index))
        return tuple(slots)

    def _recover_unpublished_reservations(self) -> None:
        """Clear incomplete writes that never reached an artifact filename."""
        directory = evidence_storage._directory_descriptor(
            self.artifact_directory, root=self.root
        )
        try:
            for grant, kind, maximum, _grant_index in self._source_artifact_slots():
                name = self._artifact_reservation_name(grant.grant_ref, kind)
                try:
                    descriptor = os.open(
                        name,
                        os.O_RDWR | getattr(os, "O_CLOEXEC", 0)
                        | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=directory,
                    )
                except FileNotFoundError:
                    continue
                try:
                    opened = os.fstat(descriptor)
                    named = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if (
                        (opened.st_dev, opened.st_ino)
                        != (named.st_dev, named.st_ino)
                        or not stat.S_ISREG(opened.st_mode)
                        or opened.st_uid != os.geteuid()
                        or stat.S_IMODE(opened.st_mode) != PRIVATE_FILE_MODE
                        or opened.st_nlink != 1
                        or opened.st_size < 0
                        or opened.st_size > maximum
                    ):
                        raise successor.ObserverEvidenceError(
                            "IntegrityConflict", "Read"
                        )
                    zero = opened.st_size == maximum
                    offset = 0
                    while zero and offset < maximum:
                        chunk = os.pread(
                            descriptor, min(64 * 1024, maximum - offset), offset
                        )
                        if not chunk or any(chunk):
                            zero = False
                            break
                        offset += len(chunk)
                    if not zero and not self._reset_artifact_reservation(
                        directory, name, descriptor, maximum
                    ):
                        raise successor.ObserverEvidenceError(
                            "IntegrityConflict", "Read"
                        )
                finally:
                    os.close(descriptor)
        finally:
            os.close(directory)

    def _artifact_reservation_name(self, grant_ref: str, kind: str) -> str:
        for slot_index, (grant, source_kind, _maximum, _grant_index) in enumerate(
            self._source_artifact_slots()
        ):
            if grant.grant_ref == grant_ref and source_kind == kind:
                return f"reserve-{slot_index:04d}-{source_kind}.bin"
        raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")

    def _attempt_lease_name(self, grant_ref: str) -> str:
        for index, grant in enumerate(self.authorized_session.extension.attempt_grants):
            if grant.grant_ref == grant_ref:
                return f"attempt-{index:04d}.lock"
        raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")

    def _acquire_attempt_lease(self, grant_ref: str) -> int | None:
        directory = evidence_storage._directory_descriptor(
            self.artifact_directory, root=self.root
        )
        descriptor = -1
        try:
            descriptor = _verify_private_file(
                directory,
                self._attempt_lease_name(grant_ref),
                ATTEMPT_LEASE_BYTES,
                write=True,
            )
        finally:
            os.close(directory)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(descriptor)
            return None
        except OSError:
            os.close(descriptor)
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate") from None
        return descriptor

    def _require_dispatched_owner(
        self, reservation: ObserverAttemptReservation, grant_ref: str,
    ) -> None:
        lease = self._active_attempt_leases.get(grant_ref)
        if (lease is None or lease[0] is not reservation
                or grant_ref in self._pending_attempt_reservations):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")

    def _release_owned(self, reservation: ObserverAttemptReservation) -> None:
        # Executor cleanup can run even when the filesystem lock is busy.
        with self._lease_lock:
            grant_ref = reservation.grant_ref
            lease = self._active_attempt_leases.get(grant_ref)
            if lease is None or lease[0] is not reservation:
                return
            self._pending_attempt_reservations.pop(grant_ref, None)
            del self._active_attempt_leases[grant_ref]
            try:
                fcntl.flock(lease[1], fcntl.LOCK_UN)
            finally:
                os.close(lease[1])

    def release_attempt_lease(self, reservation: ObserverAttemptReservation) -> None:
        """Release a direct reservation without clearing a dispatched charge."""
        if type(reservation) is not ObserverAttemptReservation:
            raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
        with self._lock():
            lease = self._active_attempt_leases.get(reservation.grant_ref)
            if lease is None or lease[0] is not reservation or lease[2]:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            self._release_owned(reservation)

    def close(self) -> None:
        """Discard direct reservations. Running executors release their own leases."""
        if not self._active_attempt_leases:
            return
        with self._lock():
            with self._lease_lock:
                leases = tuple(self._active_attempt_leases.values())
            for reservation, _descriptor, managed in leases:
                if not managed:
                    self._release_owned(reservation)

    def _initialize_or_verify(self, created_for_this_open: bool) -> None:
        directory = evidence_storage._directory_descriptor(
            self.session_directory, root=self.root
        )
        try:
            entries = set(os.listdir(directory))
            expected = {".observer.lock", "records.bin", "anchors.bin", "artifacts"}
            if entries == expected:
                self._recover_unpublished_reservations()
                self._verify_locked()
                return
            if not created_for_this_open or entries != {".observer.lock"}:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            evidence_storage._ensure_private_directory(
                self.artifact_directory, create=True, root=self.root
            )
            artifact_directory = evidence_storage._directory_descriptor(
                self.artifact_directory, root=self.root
            )
            try:
                for index, _grant in enumerate(
                    self.authorized_session.extension.attempt_grants
                ):
                    _create_preallocated_file(
                        artifact_directory,
                        f"attempt-{index:04d}.lock",
                        ATTEMPT_LEASE_BYTES,
                    )
                for index, (_grant, kind, maximum, _grant_index) in enumerate(
                    self._source_artifact_slots()
                ):
                    _create_preallocated_file(
                        artifact_directory,
                        f"reserve-{index:04d}-{kind}.bin",
                        maximum,
                    )
                evidence_storage._fsync_private_directory(
                    self.artifact_directory, root=self.root
                )
            finally:
                os.close(artifact_directory)
            _create_preallocated_file(
                directory, "records.bin", self.plan.record_bytes
            )
            _create_preallocated_file(
                directory, "anchors.bin", self.plan.anchor_bytes
            )
            genesis = _genesis_anchor(self.binding)
            anchors_fd = _verify_private_file(
                directory, "anchors.bin", self.plan.anchor_bytes, write=True
            )
            try:
                _pwrite_all(anchors_fd, _slot_bytes(genesis), 0)
                os.fsync(anchors_fd)
            finally:
                os.close(anchors_fd)
            evidence_storage._fsync_private_directory(
                self.session_directory, root=self.root
            )
            self._verify_locked()
        finally:
            os.close(directory)

    def _open_data_file(self, name: str, *, write: bool = False) -> int:
        directory = evidence_storage._directory_descriptor(
            self.session_directory, root=self.root
        )
        try:
            expected = self.plan.record_bytes if name == "records.bin" else self.plan.anchor_bytes
            return _verify_private_file(directory, name, expected, write=write)
        finally:
            os.close(directory)

    def _read_anchor_slots(self) -> tuple[dict[str, object], dict[str, object] | None]:
        descriptor = self._open_data_file("anchors.bin")
        try:
            slots: list[dict[str, object] | None] = []
            for index in range(EXPECTED_HEAD_SLOT_COUNT):
                raw = os.pread(descriptor, EXPECTED_HEAD_SLOT_BYTES,
                               index * EXPECTED_HEAD_SLOT_BYTES)
                anchor = _decode_slot(raw, EXPECTED_HEAD_SLOT_BYTES)
                if anchor is not None:
                    self._validate_anchor(anchor)
                slots.append(anchor)
        finally:
            os.close(descriptor)
        valid = [anchor for anchor in slots if anchor is not None]
        if not valid:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        valid.sort(key=lambda item: int(item["generation"]))
        current = valid[-1]
        generation = int(current["generation"])
        if generation == 0:
            if len(valid) != 1 or slots != [current, None]:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            return current, None
        if (
            len(valid) != 2
            or int(valid[0]["generation"]) != generation - 1
            or current["previous_anchor_sha256"] != valid[0]["anchor_sha256"]
            or slots[generation % EXPECTED_HEAD_SLOT_COUNT] != current
            or slots[(generation - 1) % EXPECTED_HEAD_SLOT_COUNT] != valid[0]
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        return current, valid[0]

    def _validate_anchor(self, anchor: dict[str, object]) -> None:
        fields = {
            "record_type", "record_version", "session_id",
            "session_authorization_sha256", "authorization_extension_sha256",
            "owner_approval_sha256", "extension_approval_sha256", "target_ref",
            "package_name", "artifact_sha256", "plan_sha256", "rules_sha256",
            "fixture_manifest_sha256", "artifact_ref", "authorization_ref",
            "rules_ref", "sanitizer_version", "generation", "record_count",
            "head_sha256", "previous_anchor_sha256", "anchor_sha256",
        }
        if set(anchor) != fields or any(
            anchor.get(key) != value for key, value in self.binding.items()
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        if (
            anchor["record_type"] != "argus.observer.expected-head"
            or type(anchor["record_version"]) is not int
            or anchor["record_version"] != 1
            or type(anchor["generation"]) is not int
            or anchor["generation"] < 0
            or anchor["generation"] != anchor["record_count"]
            or anchor["generation"] > self.plan.record_slots
            or type(anchor["head_sha256"]) is not str
            or successor._HEX64.fullmatch(anchor["head_sha256"]) is None
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        unhashed = dict(anchor)
        digest = unhashed.pop("anchor_sha256")
        if (
            type(digest) is not str
            or successor._HEX64.fullmatch(digest) is None
            or hashlib.sha256(_canonical(unhashed)).hexdigest() != digest
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        if anchor["generation"] == 0:
            if (
                anchor != _genesis_anchor(self.binding)
                or anchor["previous_anchor_sha256"] is not None
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        elif (
            type(anchor["previous_anchor_sha256"]) is not str
            or successor._HEX64.fullmatch(anchor["previous_anchor_sha256"]) is None
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")

    def _read_record(self, descriptor: int, sequence: int) -> dict[str, object]:
        raw = os.pread(descriptor, RECORD_SLOT_BYTES, sequence * RECORD_SLOT_BYTES)
        record = _decode_slot(raw, RECORD_SLOT_BYTES)
        if record is None:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        fields = {
            "record_type", "record_version", "session_id", "sequence",
            "previous_record_sha256", "binding", "payload", "record_sha256",
        }
        if set(record) != fields:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        digest = record.pop("record_sha256")
        if (
            record["record_type"] != "argus.observer.evidence-record"
            or type(record["record_version"]) is not int
            or record["record_version"] != 1
            or record["session_id"] != self.authorized_session.extension.session_id
            or type(record["sequence"]) is not int
            or record["sequence"] != sequence
            or record["binding"] != self.binding
            or type(digest) is not str
            or successor._HEX64.fullmatch(digest) is None
            or hashlib.sha256(_canonical(record)).hexdigest() != digest
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        record["record_sha256"] = digest
        return record

    def _verify_event_history(
        self, records: list[dict[str, object]]
    ) -> tuple[dict[str, dict[str, object]], dict[str, dict[str, object]]]:
        grants = {
            grant.grant_ref: grant
            for grant in self.authorized_session.extension.attempt_grants
        }
        dispatched: dict[str, dict[str, object]] = {}
        results: dict[str, dict[str, object]] = {}
        candidates: set[str] = set()
        attempted_grants: set[str] = set()
        seen_ids = {key: set() for key in _WIRE_FIELDS}
        for record in records:
            payload = record["payload"]
            if type(payload) is not dict:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            record_type = payload.get("record_type")
            version = payload.get("record_version")
            grant_ref = payload.get("grant_ref")
            grant = grants.get(grant_ref) if type(grant_ref) is str else None
            if (
                grant is None or type(version) is not int
                or (version != 1 and not (
                    version == 2 and record_type == "argus.observer.attempt-not-dispatched"
                ))
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            if record_type == "argus.observer.attempt-dispatch":
                fields = {
                    "record_type", "record_version", "grant_ref", "operation_id",
                    "assertion_key", "request_scope_sha256", "request_id",
                    "connection_id", "attempt_id", "request_sha256",
                    "request_body_bytes", "host_started_monotonic_ns",
                    "host_deadline_monotonic_ns",
                }
                if (
                    set(payload) != fields
                    or payload["grant_ref"] in attempted_grants
                    or payload["operation_id"] != grant.operation_id
                    or payload["assertion_key"] != grant.assertion_key
                    or payload["request_scope_sha256"] != grant.request_scope_sha256
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                identity = successor.ObserverWireIdentity(
                    payload["request_id"], payload["connection_id"], payload["attempt_id"]
                )
                for key in _WIRE_FIELDS:
                    value = getattr(identity, key)
                    if value in seen_ids[key]:
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                    seen_ids[key].add(value)
                attempted_grants.add(grant_ref)
                started = payload["host_started_monotonic_ns"]
                deadline = payload["host_deadline_monotonic_ns"]
                if (
                    type(started) is not int or type(deadline) is not int
                    or not 0 <= started < deadline <= 2**64 - 1
                    or type(payload["request_sha256"]) is not str
                    or successor._HEX64.fullmatch(payload["request_sha256"]) is None
                    or type(payload["request_body_bytes"]) is not int
                    or not 0 < payload["request_body_bytes"]
                    <= successor.REQUEST_BODY_MAX_BYTES
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                dispatched[grant_ref] = payload
            elif record_type == "argus.observer.failure-attempt-receipt":
                dispatch = dispatched.get(grant_ref)
                _validate_failure_receipt(payload, self.binding)
                if (
                    dispatch is None or grant_ref in results
                    or payload["grant_ref"] != grant_ref
                    or payload["operation_id"] != grant.operation_id
                    or payload["assertion_alias"] != grant.assertion_key
                    or payload["operation_kind"] != grant.observer_operation
                    or any(payload[key] != dispatch[key] for key in (
                        "request_id", "connection_id", "attempt_id",
                        "host_started_monotonic_ns", "host_deadline_monotonic_ns",
                        "request_sha256",
                    ))
                    or payload["request_body_bytes"] != dispatch["request_body_bytes"]
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                results[grant_ref] = record
            elif record_type == "argus.observer.attempt-result":
                fields = {
                    "record_type", "record_version", "grant_ref", "operation_id",
                    "assertion_key", "request_id", "connection_id", "attempt_id",
                    "outcome", "source_artifact_binding",
                    "host_started_monotonic_ns", "host_deadline_monotonic_ns",
                    "host_finished_monotonic_ns",
                }
                dispatch = dispatched.get(grant_ref)
                if (
                    set(payload) != fields or dispatch is None or grant_ref in results
                    or any(payload[key] != dispatch[key] for key in (
                        "operation_id", "assertion_key", "request_id",
                        "connection_id", "attempt_id",
                        "host_started_monotonic_ns", "host_deadline_monotonic_ns",
                    ))
                    or type(payload["host_finished_monotonic_ns"]) is not int
                    or not dispatch["host_started_monotonic_ns"]
                    < payload["host_finished_monotonic_ns"]
                    < dispatch["host_deadline_monotonic_ns"]
                    or payload["outcome"] != "succeeded"
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                binding = payload["source_artifact_binding"]
                if binding is not None:
                    self._validate_source_binding(binding, grant, dispatch)
                if grant.source_artifact_scope is not None and binding is None:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                results[grant_ref] = record
            elif record_type == "argus.observer.attempt-not-dispatched":
                fields = {
                    "record_type", "record_version", "session_id",
                    "session_authorization_sha256", "authorization_extension_sha256",
                    "grant_ref", "operation_id", "assertion_key", "request_id",
                    "connection_id", "attempt_id", "dispatch_record_sha256",
                    "transport_call_count",
                }
                dispatch = dispatched.get(grant_ref)
                if version == 2:
                    fields.update({
                        "reason", "host_checked_monotonic_ns", "host_deadline_monotonic_ns",
                    })
                    checked_ns = payload.get("host_checked_monotonic_ns")
                    deadline_ns = payload.get("host_deadline_monotonic_ns")
                    if (
                        dispatch is None or payload.get("reason") != "MONOTONIC_DEADLINE_EXPIRED"
                        or type(checked_ns) is not int or type(deadline_ns) is not int
                        or not 0 <= deadline_ns <= checked_ns < 2**64
                        or deadline_ns != dispatch["host_deadline_monotonic_ns"]
                    ):
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                else:
                    fields.update({
                        "authorization_status", "authorization_checked_at_utc",
                        "authorization_valid_until_utc",
                    })
                    checked_text = payload.get("authorization_checked_at_utc")
                    valid_until_text = payload.get("authorization_valid_until_utc")
                    try:
                        checked_at = datetime.fromisoformat(checked_text)
                        valid_until = datetime.fromisoformat(valid_until_text)
                    except (TypeError, ValueError):
                        raise successor.ObserverEvidenceError(
                            "IntegrityConflict", "Read"
                        ) from None
                    if (
                        payload.get("authorization_status") != "EXPIRED"
                        or checked_at.tzinfo is None
                        or valid_until.tzinfo is None
                        or checked_at.utcoffset() is None
                        or valid_until.utcoffset() is None
                        or checked_at.utcoffset().total_seconds() != 0
                        or valid_until.utcoffset().total_seconds() != 0
                        or checked_at.isoformat(timespec="microseconds") != checked_text
                        or valid_until.isoformat(timespec="microseconds") != valid_until_text
                        or valid_until
                        != self.authorized_session.extension.approval_valid_until_utc
                        or checked_at < valid_until
                    ):
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                if (
                    set(payload) != fields or dispatch is None or grant_ref in results
                    or payload["session_id"]
                    != self.authorized_session.extension.session_id
                    or payload["session_authorization_sha256"]
                    != self.authorized_session.extension.session_authorization_sha256
                    or payload["authorization_extension_sha256"]
                    != self.authorized_session.extension.extension_sha256
                    or payload["operation_id"] != grant.operation_id
                    or payload["assertion_key"] != grant.assertion_key
                    or any(payload[key] != dispatch[key] for key in (
                        "request_id", "connection_id", "attempt_id",
                    ))
                    or payload["dispatch_record_sha256"]
                    != next(
                        record["record_sha256"] for record in records
                        if record["payload"] is dispatch
                    )
                    or type(payload["transport_call_count"]) is not int
                    or payload["transport_call_count"] != 0
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                results[grant_ref] = record
                dispatched.pop(grant_ref)
            elif record_type == "argus.observer.c5-membership-candidate":
                fields = {
                    "record_type", "record_version", "session_id",
                    "session_authorization_sha256", "authorization_extension_sha256",
                    "owner_approval_sha256", "extension_approval_sha256",
                    "grant_ref", "operation_id", "assertion_key", "request_id",
                    "connection_id", "attempt_id", "oracle_outcome", "oracle_reason",
                    "request_sha256", "response_sha256", "source_artifact_ref",
                    "source_artifact_sha256", "source_record_sha256",
                    "fixture_manifest_sha256", "fixture_identity_manifest_sha256",
                    "oracle_contract_sha256", "fixture_identity_source_ref",
                    "fixture_identity_source_sha256", "fixture_baseline_source_ref",
                    "fixture_baseline_source_sha256", "terminal_source_ref",
                    "terminal_source_sha256", "host_window_source_ref",
                    "host_window_source_sha256", "terminal_grant_ref",
                    "terminal_attempt_id", "terminal_request_sha256",
                    "terminal_record_sha256", "host_source_artifact_bindings",
                }
                result_record = results.get(grant_ref)
                if (
                    set(payload) != fields or grant.assertion_key != "C5.backend-membership.complete"
                    or result_record is None or grant_ref in candidates
                    or payload["session_id"] != self.authorized_session.extension.session_id
                    or payload["session_authorization_sha256"]
                    != self.authorized_session.extension.session_authorization_sha256
                    or payload["authorization_extension_sha256"]
                    != self.authorized_session.extension.extension_sha256
                    or payload["owner_approval_sha256"]
                    != self.authorized_session.extension.owner_approval_sha256
                    or payload["extension_approval_sha256"]
                    != self.authorized_session.extension.observer_approval_sha256
                    or payload["operation_id"] != grant.operation_id
                    or payload["assertion_key"] != grant.assertion_key
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                result = result_record["payload"]
                source = result["source_artifact_binding"]
                if (
                    type(source) is not dict
                    or payload["attempt_id"] != result["attempt_id"]
                    or payload["request_id"] != result["request_id"]
                    or payload["connection_id"] != result["connection_id"]
                    or payload["source_artifact_ref"] != source["artifact_ref"]
                    or payload["source_artifact_sha256"] != source["artifact_sha256"]
                    or payload["source_record_sha256"] != result_record["record_sha256"]
                    or payload["oracle_outcome"] not in {"PASSED", "FAILED", "BLOCKED"}
                    or type(payload["oracle_reason"]) is not str
                    or re.fullmatch(r"[a-z0-9_]{1,128}", payload["oracle_reason"]) is None
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                for digest_key in (
                    "request_sha256", "response_sha256", "source_artifact_sha256",
                    "source_record_sha256", "fixture_manifest_sha256",
                    "fixture_identity_manifest_sha256", "oracle_contract_sha256",
                ):
                    digest_value = payload[digest_key]
                    if type(digest_value) is not str or successor._HEX64.fullmatch(digest_value) is None:
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                if (
                    payload["fixture_manifest_sha256"]
                    != self.authorized_session.authorization.fixture_manifest_sha256
                    or payload["fixture_identity_manifest_sha256"]
                    != grant.fixture_identity_manifest_sha256
                    or payload["oracle_contract_sha256"] != grant.oracle_contract_sha256
                    or payload["request_id"] != dispatched[grant_ref]["request_id"]
                    or payload["connection_id"] != dispatched[grant_ref]["connection_id"]
                    or payload["attempt_id"] != dispatched[grant_ref]["attempt_id"]
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                for ref_key, digest_key in (
                    ("fixture_identity_source_ref", "fixture_identity_source_sha256"),
                    ("fixture_baseline_source_ref", "fixture_baseline_source_sha256"),
                    ("terminal_source_ref", "terminal_source_sha256"),
                    ("host_window_source_ref", "host_window_source_sha256"),
                ):
                    reference, digest = payload[ref_key], payload[digest_key]
                    if (reference is None) != (digest is None) or (
                        reference is not None
                        and (type(reference) is not str
                             or _OPAQUE_REF.fullmatch(reference) is None
                             or type(digest) is not str
                             or successor._HEX64.fullmatch(digest) is None)
                    ):
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                terminal_grant_ref = payload["terminal_grant_ref"]
                terminal_grant = grants.get(terminal_grant_ref)
                terminal_result = results.get(terminal_grant_ref)
                if (
                    type(terminal_grant_ref) is not str
                    or terminal_grant is None or terminal_result is None
                    or terminal_grant_ref == grant_ref
                    or terminal_grant.oracle_contract_sha256 != grant.oracle_contract_sha256
                    or terminal_grant.assertion_key != "C5.backend-membership.complete"
                    or terminal_grant.observer_operation != "GetJob"
                    or terminal_grant.source_artifact_scope != "C5TerminalAddScanV1"
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                terminal_payload = terminal_result["payload"]
                terminal_source = terminal_payload.get("source_artifact_binding")
                if (
                    type(terminal_source) is not dict
                    or terminal_payload.get("attempt_id") != payload["terminal_attempt_id"]
                    or terminal_payload.get("operation_id") != terminal_grant.operation_id
                    or payload["terminal_source_ref"] != terminal_source["artifact_ref"]
                    or payload["terminal_source_sha256"] != terminal_source["artifact_sha256"]
                    or payload["terminal_record_sha256"] != terminal_result["record_sha256"]
                    or type(payload["terminal_request_sha256"]) is not str
                    or payload["terminal_request_sha256"] != terminal_source["request_sha256"]
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                for digest_key in (
                    "terminal_request_sha256", "terminal_record_sha256",
                    "terminal_source_sha256",
                ):
                    if (type(payload[digest_key]) is not str
                            or successor._HEX64.fullmatch(payload[digest_key]) is None):
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                host_bindings = payload["host_source_artifact_bindings"]
                if type(host_bindings) is not list or len(host_bindings) != 3:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                expected_host_kinds = {
                    "fixture-identity-manifest", "fixture-baseline", "admission-window"
                }
                observed_host_kinds = set()
                for host_binding in host_bindings:
                    self._validate_host_source_binding(
                        host_binding, grant, str(payload["attempt_id"])
                    )
                    observed_host_kinds.add(str(host_binding["source_kind"]))
                if observed_host_kinds != expected_host_kinds:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                for source_kind, ref_key, sha_key in (
                    ("fixture-identity-manifest", "fixture_identity_source_ref",
                     "fixture_identity_source_sha256"),
                    ("fixture-baseline", "fixture_baseline_source_ref",
                     "fixture_baseline_source_sha256"),
                    ("admission-window", "host_window_source_ref",
                     "host_window_source_sha256"),
                ):
                    source_binding = next(
                        item for item in host_bindings
                        if item["source_kind"] == source_kind
                    )
                    if (payload[ref_key] != source_binding["artifact_ref"]
                            or payload[sha_key] != source_binding["artifact_sha256"]):
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                if len(_canonical(payload)) > CANDIDATE_RECEIPT_MAX_BYTES:
                    raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Read")
                candidates.add(grant_ref)
            else:
                raise successor.ObserverEvidenceError("UnsupportedVersion", "Read")
        return dispatched, results

    def _unbound_artifact_slots(
        self,
        records: list[dict[str, object]],
        bound_slots: set[tuple[str, str]],
    ) -> dict[tuple[str, str], tuple[str, int]]:
        dispatched, results = self._verify_event_history(records)
        candidate_grants = {
            str(record["payload"].get("grant_ref"))
            for record in records
            if record["payload"].get("record_type")
            == "argus.observer.c5-membership-candidate"
        }
        available: dict[tuple[str, str], tuple[str, int]] = {}
        for grant in self.authorized_session.extension.attempt_grants:
            dispatch = dispatched.get(grant.grant_ref)
            if dispatch is None:
                continue
            result = results.get(grant.grant_ref)
            result_type = (
                result["payload"].get("record_type")
                if result is not None else None
            )
            if grant.source_artifact_scope == "C5MembershipAndHostEvidenceV1":
                if result_type == "argus.observer.attempt-result":
                    if grant.grant_ref in candidate_grants:
                        continue
                    kinds = tuple(
                        (kind, maximum)
                        for kind, maximum in _SOURCE_SLOT_LAYOUT[
                            grant.source_artifact_scope
                        ]
                        if kind != "membership-exchange"
                    )
                elif result_type in {
                    None, "argus.observer.failure-attempt-receipt"
                }:
                    kinds = ((
                        "membership-exchange",
                        successor.SOURCE_ARTIFACT_MAX_BYTES,
                    ),)
                else:
                    continue
            elif grant.source_artifact_scope == "C5TerminalAddScanV1":
                if result_type in {
                    None, "argus.observer.failure-attempt-receipt"
                }:
                    kinds = ((
                        "terminal-add-scan",
                        successor.C5_TERMINAL_ADD_SCAN_MAX_BYTES,
                    ),)
                else:
                    continue
            else:
                continue
            for kind, maximum in kinds:
                slot = (grant.grant_ref, kind)
                if slot in bound_slots:
                    continue
                reference = _artifact_reference(
                    self.authorized_session.extension.session_id,
                    grant.grant_ref,
                    str(dispatch["attempt_id"]),
                    kind,
                )
                available[slot] = (reference, maximum)
        return available

    def _verify_locked(
        self,
        pending_artifact: dict[str, object] | list[dict[str, object]] | None = None,
    ) -> tuple[list[dict[str, object]], dict[str, object]]:
        directory = evidence_storage._directory_descriptor(
            self.session_directory, root=self.root
        )
        try:
            if set(os.listdir(directory)) != {
                ".observer.lock", "records.bin", "anchors.bin", "artifacts"
            }:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            current, previous = self._read_anchor_slots()
            records_fd = _verify_private_file(
                directory, "records.bin", self.plan.record_bytes
            )
            try:
                records: list[dict[str, object]] = []
                prior = "0" * 64
                for sequence in range(int(current["record_count"])):
                    record = self._read_record(records_fd, sequence)
                    if record["previous_record_sha256"] != prior:
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                    prior = str(record["record_sha256"])
                    records.append(record)
                if prior != current["head_sha256"]:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                for sequence in range(len(records), self.plan.record_slots):
                    block = os.pread(
                        records_fd, RECORD_SLOT_BYTES, sequence * RECORD_SLOT_BYTES
                    )
                    if block != _ZERO_BLOCK:
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            finally:
                os.close(records_fd)
            dispatched, results = self._verify_event_history(records)
            pending_values = (
                pending_artifact
                if type(pending_artifact) is list
                else [pending_artifact] if pending_artifact is not None else []
            )
            for binding in pending_values:
                pending_grant_ref = binding.get("grant_ref")
                grant = next((
                    item for item in self.authorized_session.extension.attempt_grants
                    if item.grant_ref == pending_grant_ref
                ), None)
                if binding.get("record_type") == "argus.observer.source-artifact-binding":
                    dispatch = dispatched.get(str(pending_grant_ref))
                    if grant is None or dispatch is None or pending_grant_ref in results:
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                    self._validate_source_binding(binding, grant, dispatch)
            self._verify_artifact_directory(records, pending_artifact)
            if previous is None and records:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            return records, current
        finally:
            os.close(directory)

    def _verify_artifact_directory(
        self,
        records: list[dict[str, object]],
        pending_artifact: dict[str, object] | list[dict[str, object]] | None = None,
    ) -> None:
        expected: dict[str, dict[str, object]] = {}
        bound_slots: set[tuple[str, str]] = set()
        total_bytes = 0
        for record in records:
            payload = record["payload"]
            if payload.get("record_type") == "argus.observer.attempt-result":
                source = payload.get("source_artifact_binding")
                if source is not None:
                    reference = str(source["artifact_ref"])
                    if reference in expected:
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                    expected[reference] = source
                    slot = (str(source.get("grant_ref")), str(source.get("artifact_kind")))
                    if slot in bound_slots:
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                    bound_slots.add(slot)
                    total_bytes += int(source["artifact_bytes"])
            elif payload.get("record_type") == "argus.observer.c5-membership-candidate":
                bindings = payload.get("host_source_artifact_bindings")
                if type(bindings) is not list:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                for binding in bindings:
                    reference = str(binding.get("artifact_ref"))
                    slot = (str(binding.get("grant_ref")), str(binding.get("source_kind")))
                    if reference in expected or slot in bound_slots:
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                    expected[reference] = binding
                    bound_slots.add(slot)
                    total_bytes += int(binding["artifact_bytes"])
        pending_values = (
            pending_artifact
            if type(pending_artifact) is list
            else [pending_artifact] if pending_artifact is not None else []
        )
        pending_references = {
            str(binding.get("artifact_ref")) for binding in pending_values
        }
        for binding in pending_values:
            reference = str(binding["artifact_ref"])
            slot = (str(binding["grant_ref"]), str(binding.get("artifact_kind", binding.get("source_kind"))))
            if reference in expected or slot in bound_slots:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            expected[reference] = binding
            bound_slots.add(slot)
            total_bytes += int(binding["artifact_bytes"])
        if total_bytes > self.plan.source_artifact_bytes:
            raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Read")
        unbound_slots = self._unbound_artifact_slots(records, bound_slots)
        unbound_by_reference = {
            reference: (slot, maximum)
            for slot, (reference, maximum) in unbound_slots.items()
        }
        if len(unbound_by_reference) != len(unbound_slots):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        directory = evidence_storage._directory_descriptor(
            self.artifact_directory, root=self.root
        )
        try:
            names = set(os.listdir(directory))
            unbound_artifacts = {
                reference: slot_and_maximum
                for reference, slot_and_maximum in unbound_by_reference.items()
                if f"artifact-{reference}.bin" in names
            }
            reservations = {
                self._artifact_reservation_name(grant.grant_ref, kind)
                for grant, kind, _maximum, _grant_index in self._source_artifact_slots()
                if (grant.grant_ref, kind) not in bound_slots
                and (grant.grant_ref, kind) not in {
                    value[0] for value in unbound_artifacts.values()
                }
            }
            artifacts = {
                f"artifact-{reference}.bin"
                for reference in set(expected) | set(unbound_artifacts)
            }
            attempt_leases = {
                f"attempt-{index:04d}.lock"
                for index, _grant in enumerate(
                    self.authorized_session.extension.attempt_grants
                )
            }
            if names != reservations | artifacts | attempt_leases:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            for name in attempt_leases:
                descriptor = _verify_private_file(
                    directory, name, ATTEMPT_LEASE_BYTES, write=False
                )
                try:
                    if os.pread(descriptor, ATTEMPT_LEASE_BYTES, 0) != bytes(
                        ATTEMPT_LEASE_BYTES
                    ):
                        raise successor.ObserverEvidenceError(
                            "IntegrityConflict", "Read"
                        )
                finally:
                    os.close(descriptor)
            terminal_observations: dict[tuple[str, str], successor.C5TerminalAddScanObservation] = {}
            host_observations = {}
            for reference, binding in expected.items():
                artifact = self._read_artifact_file(reference, int(binding["artifact_bytes"]))
                if hashlib.sha256(artifact).hexdigest() != binding["artifact_sha256"]:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                if binding.get("record_type") == "argus.observer.source-artifact-binding":
                    if reference not in pending_references:
                        observation = self._parse_observer_source_frames(
                            artifact, binding, records, verify_privacy=False
                        )
                        if type(observation) is successor.C5TerminalAddScanObservation:
                            terminal_observations[(str(binding["grant_ref"]), str(binding["attempt_id"]))] = observation
                        for record in records:
                            payload = record["payload"]
                            if (payload.get("record_type") == "argus.observer.c5-membership-candidate"
                                    and binding["artifact_kind"] == "membership-exchange"
                                    and payload.get("grant_ref") == binding["grant_ref"]
                                    and (payload["request_sha256"] != binding["request_sha256"]
                                         or payload["response_sha256"] != binding["response_sha256"])):
                                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                else:
                    host_observations[reference] = self._validate_host_source_artifact(
                        artifact, binding, records, terminal_observations
                    )
            dispatched, _results = self._verify_event_history(records)
            for reference, (slot, maximum) in unbound_artifacts.items():
                grant_ref, kind = slot
                grant = successor._authorized_grant(
                    self.authorized_session, grant_ref
                )
                dispatch = dispatched.get(grant_ref)
                if dispatch is None:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                artifact = self._read_unbound_artifact_file(reference, maximum)
                artifact_sha256 = hashlib.sha256(artifact).hexdigest()
                total_bytes += len(artifact)
                if total_bytes > self.plan.source_artifact_bytes:
                    raise successor.ObserverEvidenceError(
                        "ResourceLimitExceeded", "Read"
                    )
                if kind in {"fixture-identity-manifest", "fixture-baseline", "admission-window"}:
                    evidence_ref = _source_evidence_ref(artifact_sha256)
                    chain = self._load_execution_chain()
                    matches = [
                        record for record, _digest in chain
                        if type(record.get("event")) is dict
                        and evidence_ref in record["event"].get("evidence_refs", [])
                    ]
                    if len(matches) != 1:
                        raise successor.ObserverEvidenceError(
                            "IncompleteEvidence", "Read"
                        )
                    from . import admission

                    session_id = self.authorized_session.extension.session_id
                    phase = _source_phase(kind, self.authorized_session)
                    operation_aliases = {
                        admission._add_scan_alias(
                            "operation", f"{session_id}:{operation.operation_id}:{phase}"
                        ): operation.operation_id
                        for operation in self.authorized_session.authorization.operations
                    }
                    event = matches[0]["event"]
                    event_operation_id = event.get("operation_id")
                    source_operation_id = (
                        operation_aliases.get(event_operation_id)
                        if type(event_operation_id) is str else None
                    )
                    expected_assertion = (
                        admission._add_scan_alias(
                            "assertion", f"{session_id}:{source_operation_id}:{phase}"
                        )
                        if source_operation_id is not None else None
                    )
                    if (
                        source_operation_id is None
                        or event.get("event_type") != "assertion"
                        or event.get("assertion_ref") != expected_assertion
                        or event.get("actual_outcome") != "passed"
                    ):
                        raise successor.ObserverEvidenceError(
                            "IntegrityConflict", "Read"
                        )
                    binding = {
                        "record_type": "argus.observer.host-source-artifact-binding",
                        "record_version": 1,
                        "source_kind": kind,
                        "session_id": self.authorized_session.extension.session_id,
                        "session_authorization_sha256": (
                            self.authorized_session.extension.session_authorization_sha256
                        ),
                        "authorization_extension_sha256": (
                            self.authorized_session.extension.extension_sha256
                        ),
                        "owner_approval_sha256": (
                            self.authorized_session.extension.owner_approval_sha256
                        ),
                        "grant_ref": grant_ref,
                        "operation_id": grant.operation_id,
                        "source_operation_id": source_operation_id,
                        "attempt_id": dispatch["attempt_id"],
                        "artifact_ref": reference,
                        "artifact_sha256": artifact_sha256,
                        "artifact_bytes": len(artifact),
                        "source_evidence_ref": evidence_ref,
                        "source_evidence_sha256": artifact_sha256,
                    }
                    self._validate_host_source_binding(
                        binding, grant, str(dispatch["attempt_id"])
                    )
                    self._validate_host_source_artifact(
                        artifact, binding, records, terminal_observations
                    )
                else:
                    self._validate_unbound_artifact(
                        artifact,
                        reference,
                        kind,
                        maximum,
                        grant,
                        dispatch,
                        records,
                        terminal_observations,
                    )
            _dispatched, results = self._verify_event_history(records)
            for candidate_record in records:
                candidate = candidate_record["payload"]
                if candidate.get("record_type") != "argus.observer.c5-membership-candidate":
                    continue
                grant_ref = str(candidate["grant_ref"])
                terminal_grant_ref = str(candidate["terminal_grant_ref"])
                host_bindings = candidate["host_source_artifact_bindings"]
                identity_binding = next((
                    item for item in host_bindings
                    if item["source_kind"] == "fixture-identity-manifest"
                ), None)
                if type(identity_binding) is not dict:
                    raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
                identity_bytes = self._read_authorized_source_artifact(
                    identity_binding["artifact_ref"],
                    identity_binding["artifact_bytes"],
                    bound_kind="fixture-identity-manifest",
                )
                fixture_identity_manifest = self._validate_host_source_artifact(
                    identity_bytes,
                    identity_binding,
                    records,
                    terminal_observations,
                )
                if type(fixture_identity_manifest) is not successor.C5FixtureIdentityManifest:
                    raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
                observations = {}
                for source_grant_ref in (grant_ref, terminal_grant_ref):
                    result_record = results.get(source_grant_ref)
                    source_binding = (
                        result_record["payload"].get("source_artifact_binding")
                        if result_record is not None else None
                    )
                    if type(source_binding) is not dict:
                        raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
                    if (
                        source_binding["fixture_identity_manifest_sha256"]
                        != fixture_identity_manifest.fixture_identity_manifest_sha256
                        or source_binding["fixture_identity_manifest_source_sha256"]
                        != identity_binding["artifact_sha256"]
                    ):
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                    frame_bytes = self._read_authorized_source_artifact(
                        source_binding["artifact_ref"],
                        source_binding["artifact_bytes"],
                        bound_kind=(
                            "membership"
                            if source_binding["artifact_kind"] == "membership-exchange"
                            else source_binding["artifact_kind"]
                        ),
                    )
                    observations[source_grant_ref] = self._parse_observer_source_frames(
                        frame_bytes,
                        source_binding,
                        records,
                        fixture_identity_manifest=fixture_identity_manifest,
                    )
                if _library_session(self.authorized_session):
                    from ._library_interaction_executor import C5_BACKEND_ORACLE_SHA256

                    if candidate["oracle_contract_sha256"] != C5_BACKEND_ORACLE_SHA256:
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                    replay = successor.evaluate_c5_membership(
                        observations[grant_ref], authorized_session=self.authorized_session,
                        terminal=observations[terminal_grant_ref],
                        fixture_identity_manifest=fixture_identity_manifest,
                        fixture_baseline=host_observations.get(candidate["fixture_baseline_source_ref"]),
                        admission_window=host_observations.get(candidate["host_window_source_ref"]),
                    )
                    if (replay.outcome, replay.reason) != (
                        candidate["oracle_outcome"], candidate["oracle_reason"]
                    ):
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            slot_maxima = {
                self._artifact_reservation_name(grant.grant_ref, kind): maximum
                for grant, kind, maximum, _grant_index in self._source_artifact_slots()
            }
            for name in reservations:
                maximum = slot_maxima[name]
                descriptor = _verify_private_file(
                    directory,
                    name,
                    maximum,
                    write=False,
                )
                try:
                    offset = 0
                    while offset < maximum:
                        chunk = os.pread(
                            descriptor,
                            min(64 * 1024, maximum - offset),
                            offset,
                        )
                        if len(chunk) == 0 or any(chunk):
                            raise successor.ObserverEvidenceError(
                                "IntegrityConflict", "Read"
                            )
                        offset += len(chunk)
                finally:
                    os.close(descriptor)
        finally:
            os.close(directory)

    def publish_interruption_failure(
        self,
        grant_ref: str,
        identity: successor.ObserverWireIdentity,
        *, reservation: ObserverAttemptReservation,
    ) -> DurableReceiptIdentity | None:
        """Release an interrupted attempt without inventing the missing receipt fields."""
        if type(identity) is not successor.ObserverWireIdentity:
            raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
        with self._lock():
            self._require_dispatched_owner(reservation, grant_ref)
            records, _anchor = self._verify_locked()
            dispatched, results = self._verify_event_history(records)
            dispatch = dispatched.get(grant_ref)
            if dispatch is None:
                return None
            if grant_ref in results or any(
                dispatch[key] != value for key, value in (
                    ("request_id", identity.request_id),
                    ("connection_id", identity.connection_id),
                    ("attempt_id", identity.attempt_id),
                )
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            self._release_owned(reservation)
            return None

    def _validate_source_binding(
        self,
        binding: object,
        grant: successor.ObserverOperationGrant,
        dispatch: dict[str, object],
    ) -> None:
        fields = {
            "record_type", "record_version", "session_id", "grant_ref",
            "operation_id", "assertion_key", "request_id", "connection_id",
            "attempt_id", "fixture_identity_manifest_sha256",
            "fixture_identity_manifest_source_sha256", "artifact_ref",
            "artifact_sha256", "artifact_bytes", "artifact_kind",
            "parser_version", "request_sha256", "response_sha256",
            "request_frame_bytes", "response_frame_bytes",
        }
        if type(binding) is not dict or set(binding) != fields:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
        if (
            binding["record_type"] != "argus.observer.source-artifact-binding"
            or type(binding["record_version"]) is not int
            or binding["record_version"] != 3
            or binding["session_id"] != self.authorized_session.extension.session_id
            or binding["grant_ref"] != grant.grant_ref
            or binding["operation_id"] != grant.operation_id
            or binding["assertion_key"] != "C5.backend-membership.complete"
            or grant.source_artifact_scope not in _SOURCE_SLOT_LAYOUT
            or binding["artifact_kind"] not in {
                "membership-exchange", "terminal-add-scan"
            }
            or (grant.source_artifact_scope == "C5MembershipAndHostEvidenceV1"
                and binding["artifact_kind"] != "membership-exchange")
            or (grant.source_artifact_scope == "C5TerminalAddScanV1"
                and binding["artifact_kind"] != "terminal-add-scan")
            or binding["parser_version"] != OBSERVER_SOURCE_PARSER_VERSION
            or binding["fixture_identity_manifest_sha256"]
            != grant.fixture_identity_manifest_sha256
            or type(binding["fixture_identity_manifest_source_sha256"]) is not str
            or successor._HEX64.fullmatch(
                binding["fixture_identity_manifest_source_sha256"]
            ) is None
            or any(binding[key] != dispatch[key] for key in (
                "request_id", "connection_id", "attempt_id"
            ))
            or type(binding["artifact_ref"]) is not str
            or _OPAQUE_REF.fullmatch(binding["artifact_ref"]) is None
            or type(binding["artifact_sha256"]) is not str
            or successor._HEX64.fullmatch(binding["artifact_sha256"]) is None
            or type(binding["artifact_bytes"]) is not int
            or not 0 < binding["artifact_bytes"]
            <= dict(_SOURCE_SLOT_LAYOUT[grant.source_artifact_scope]).get(
                binding["artifact_kind"], 0
            )
            or type(binding["request_sha256"]) is not str
            or binding["request_sha256"] != dispatch["request_sha256"]
            or type(binding["response_sha256"]) is not str
            or successor._HEX64.fullmatch(binding["response_sha256"]) is None
            or type(binding["request_frame_bytes"]) is not int
            or not 4 < binding["request_frame_bytes"] <= successor.REQUEST_FRAME_MAX_BYTES
            or type(binding["response_frame_bytes"]) is not int
            or not 4 < binding["response_frame_bytes"] <= successor.RESPONSE_FRAME_MAX_BYTES
            or binding["artifact_bytes"]
            != binding["request_frame_bytes"] + binding["response_frame_bytes"]
            or binding["request_frame_bytes"] - 4 != dispatch["request_body_bytes"]
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")

    def _parse_observer_source_frames(
        self,
        artifact: bytes,
        binding: dict[str, object],
        records: list[dict[str, object]] | None = None,
        *,
        fixture_identity_manifest: successor.C5FixtureIdentityManifest | None = None,
        allow_unbound: bool = False,
        verify_privacy: bool = True,
    ) -> object:
        """Replay exact frames and optionally enforce their fixture privacy binding."""
        fields = {
            "record_type", "record_version", "session_id", "grant_ref",
            "operation_id", "assertion_key", "request_id", "connection_id",
            "attempt_id", "fixture_identity_manifest_sha256",
            "fixture_identity_manifest_source_sha256", "artifact_ref",
            "artifact_sha256", "artifact_bytes", "artifact_kind",
            "parser_version", "request_sha256", "response_sha256",
            "request_frame_bytes", "response_frame_bytes",
        }
        if type(binding) is not dict or set(binding) != fields:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
        if (
            type(artifact) is not bytes
            or type(binding["artifact_bytes"]) is not int
            or len(artifact) != binding["artifact_bytes"]
            or binding["record_type"] != "argus.observer.source-artifact-binding"
            or binding["record_version"] != 3
            or binding["parser_version"] != OBSERVER_SOURCE_PARSER_VERSION
            or type(binding["request_frame_bytes"]) is not int
            or type(binding["response_frame_bytes"]) is not int
            or binding["request_frame_bytes"] + binding["response_frame_bytes"]
            != len(artifact)
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        request_size = int(binding["request_frame_bytes"])
        request_frame = artifact[:request_size]
        response_frame = artifact[request_size:]
        if (
            hashlib.sha256(artifact).hexdigest() != binding["artifact_sha256"]
            or hashlib.sha256(request_frame).hexdigest() != binding["request_sha256"]
            or hashlib.sha256(response_frame).hexdigest() != binding["response_sha256"]
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        authorized = self.authorized_session
        grant = successor._authorized_grant(
            authorized, str(binding["grant_ref"])
        )
        identity = successor.ObserverWireIdentity(
            binding["request_id"], binding["connection_id"], binding["attempt_id"]
        )
        if (
            binding["session_id"] != authorized.extension.session_id
            or binding["operation_id"] != grant.operation_id
            or binding["assertion_key"] != grant.assertion_key
            or binding["fixture_identity_manifest_sha256"]
            != grant.fixture_identity_manifest_sha256
            or successor._HEX64.fullmatch(
                str(binding["fixture_identity_manifest_source_sha256"])
            ) is None
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
        if type(records) is not list:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        dispatched, results = self._verify_event_history(records)
        dispatch = dispatched.get(grant.grant_ref)
        result_record = results.get(grant.grant_ref)
        if dispatch is None:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        self._validate_source_binding(binding, grant, dispatch)
        if result_record is None and not allow_unbound:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        if (
            result_record is not None
            and result_record["payload"].get("source_artifact_binding") != binding
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")

        if fixture_identity_manifest is None:
            if verify_privacy:
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Validate")
            observation = successor.parse_observer_success_exchange(
                request_frame,
                response_frame,
                expected_identity=identity,
                authorized_session=authorized,
                grant_ref=grant.grant_ref,
            )
        else:
            manifest = successor.validate_c5_fixture_privacy_manifest(
                fixture_identity_manifest,
                authorized_session=authorized,
                grant_ref=grant.grant_ref,
            )
            if (
                manifest.fixture_identity_manifest_sha256
                != binding["fixture_identity_manifest_sha256"]
                or manifest.source_sha256
                != binding["fixture_identity_manifest_source_sha256"]
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            observation = successor.parse_c5_observer_success_exchange(
                request_frame,
                response_frame,
                expected_identity=identity,
                authorized_session=authorized,
                grant_ref=grant.grant_ref,
                fixture_identity_manifest=manifest,
            )
        expected_kind = (
            "membership-exchange"
            if type(observation) is successor.ObserverMembershipObservation
            else "terminal-add-scan"
            if type(observation) is successor.C5TerminalAddScanObservation
            else None
        )
        if (
            expected_kind != binding["artifact_kind"]
            or (grant.source_artifact_scope == "C5MembershipAndHostEvidenceV1"
                and expected_kind != "membership-exchange")
            or (grant.source_artifact_scope == "C5TerminalAddScanV1"
                and expected_kind != "terminal-add-scan")
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        if type(observation) is successor.ObserverMembershipObservation:
            return replace(
                observation,
                source_artifact_ref=str(binding["artifact_ref"]),
                source_artifact_sha256=str(binding["artifact_sha256"]),
            )
        return replace(
            observation,
            source_ref=str(binding["artifact_ref"]),
            source_sha256=str(binding["artifact_sha256"]),
            source_record_sha256=(
                str(result_record["record_sha256"]) if result_record is not None else ""
            ),
        )

    def _validate_host_source_binding(
        self,
        binding: object,
        membership_grant: successor.ObserverOperationGrant,
        membership_attempt_id: str,
    ) -> None:
        fields = {
            "record_type", "record_version", "source_kind", "session_id",
            "session_authorization_sha256", "authorization_extension_sha256",
            "owner_approval_sha256", "grant_ref", "operation_id", "attempt_id",
            "source_operation_id",
            "artifact_ref", "artifact_sha256", "artifact_bytes",
            "source_evidence_ref", "source_evidence_sha256",
        }
        if type(binding) is not dict or set(binding) != fields:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
        kind = binding["source_kind"]
        if kind not in {
            "fixture-identity-manifest", "fixture-baseline", "admission-window"
        }:
            raise successor.ObserverEvidenceError("UnsupportedVersion", "Validate")
        maximum = {
            "fixture-identity-manifest": successor.C5_FIXTURE_IDENTITY_MANIFEST_MAX_BYTES,
            "fixture-baseline": successor.C5_FIXTURE_BASELINE_MAX_BYTES,
            "admission-window": successor.C5_ADMISSION_WINDOW_MAX_BYTES,
        }[kind]
        source_operation = next((
            operation
            for operation in self.authorized_session.authorization.operations
            if operation.operation_id == binding["source_operation_id"]
        ), None)
        if (
            membership_grant.assertion_key != "C5.backend-membership.complete"
            or membership_grant.source_artifact_scope
            != "C5MembershipAndHostEvidenceV1"
            or binding["record_type"] != "argus.observer.host-source-artifact-binding"
            or type(binding["record_version"]) is not int or binding["record_version"] != 1
            or binding["session_id"] != self.authorized_session.extension.session_id
            or binding["session_authorization_sha256"]
            != self.authorized_session.extension.session_authorization_sha256
            or binding["authorization_extension_sha256"]
            != self.authorized_session.extension.extension_sha256
            or binding["owner_approval_sha256"]
            != self.authorized_session.extension.owner_approval_sha256
            or binding["grant_ref"] != membership_grant.grant_ref
            or binding["operation_id"] != membership_grant.operation_id
            or type(binding["source_operation_id"]) is not str
            or source_operation is None
            or source_operation.category is not manifest.OperationCategory.READ_ONLY
            or binding["attempt_id"] != membership_attempt_id
            or type(membership_attempt_id) is not str
            or successor._HEX32.fullmatch(membership_attempt_id) is None
            or type(binding["artifact_ref"]) is not str
            or _OPAQUE_REF.fullmatch(binding["artifact_ref"]) is None
            or type(binding["artifact_sha256"]) is not str
            or successor._HEX64.fullmatch(binding["artifact_sha256"]) is None
            or type(binding["artifact_bytes"]) is not int
            or not 0 < binding["artifact_bytes"] <= maximum
            or type(binding["source_evidence_ref"]) is not str
            or binding["source_evidence_ref"]
            != _source_evidence_ref(binding["source_evidence_sha256"])
            or type(binding["source_evidence_sha256"]) is not str
            or binding["source_evidence_sha256"] != binding["artifact_sha256"]
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")

    def _load_execution_chain(self) -> list[tuple[dict[str, Any], str]]:
        try:
            writer = evidence_storage.ExecutionWriter(self.root)
            directory = writer._session_directory(
                self.authorized_session.extension.session_id
            )
            chain = evidence_storage._load_chain(
                directory,
                self.authorized_session.extension.session_id,
                root=self.root,
            )
        except evidence.EvidenceError:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read") from None
        if not chain:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        opened = chain[0][0]["event"]
        provenance = opened.get("provenance") if type(opened) is dict else None
        authorization = self.authorized_session.authorization
        from . import admission

        target = authorization.target_ref
        scenarios = authorization.scenario_ids
        if _library_session(self.authorized_session):
            if scenarios != ("issue-27-library-interactions",):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            scenarios = (admission._add_scan_alias("scenario", scenarios[0]),)
            target = admission._add_scan_alias("target", target)
        expected = {
            "authorization": {"manifest_sha256": authorization.canonical_sha256},
            "artifact": {"artifact_sha256": authorization.apk_sha256},
            "fixtures": {"manifest_sha256": authorization.fixture_manifest_sha256},
            "plan": {"plan_sha256": authorization.plan_sha256},
            "rules": {"rules_sha256": authorization.rules_sha256},
            "environment": {"target_ref": target},
        }
        if (
            type(provenance) is not dict
            or any(type(provenance.get(section)) is not dict
                   or provenance[section].get(key) != value
                   for section, fields in expected.items()
                   for key, value in fields.items())
            or opened.get("scenario_id") not in scenarios
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        return chain

    def _verify_source_evidence_ref(
        self,
        chain: list[tuple[dict[str, Any], str]],
        binding: dict[str, object],
        source_bytes: bytes,
    ) -> None:
        reference = binding["source_evidence_ref"]
        operation_id = binding["source_operation_id"]
        from . import admission

        phase = _source_phase(binding["source_kind"], self.authorized_session)
        source_result_key = f"{self.authorized_session.extension.session_id}:{operation_id}:{phase}"
        expected_operation_id = admission._add_scan_alias(
            "operation", source_result_key
        )
        expected_assertion_ref = admission._add_scan_alias(
            "assertion", source_result_key
        )
        matches = [
            record
            for record, _digest in chain
            if type(record.get("event")) is dict
            and record["event"].get("operation_id") == expected_operation_id
            and record["event"].get("assertion_ref") == expected_assertion_ref
            and record["event"].get("event_type") == "assertion"
            and record["event"].get("actual_outcome") == "passed"
            and reference in record["event"].get("evidence_refs", [])
        ]
        if len(matches) != 1:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")

        if phase == "admission-window":
            window = successor._decode_json_body(source_bytes, successor.C5_ADMISSION_WINDOW_MAX_BYTES)
            receipt = matches[0]
            if (
                operation_id != binding["operation_id"]
                or receipt["sequence"] != window["membership_record_sequence"] + 1
                or receipt["previous_record_sha256"] != window["ledger_head_sha256"]
                or receipt["event"]["expected_outcome"] != "passed"
                or receipt["event"]["evidence_refs"] != [reference]
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")

        if binding["source_kind"] == "fixture-baseline":
            # The result that cites the baseline cannot predate its verification.
            baseline = successor._decode_json_body(
                source_bytes, successor.C5_FIXTURE_BASELINE_MAX_BYTES
            )
            try:
                verified = datetime.fromisoformat(baseline["verified_at_utc"])
                observed = datetime.fromisoformat(matches[0]["event"]["observed_at"])
            except (KeyError, TypeError, ValueError):
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Read") from None
            authorization = self.authorized_session.authorization
            if (
                verified.tzinfo is None or observed.tzinfo is None
                or not authorization.issued_at <= verified <= observed < authorization.session_deadline
            ):
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")

    def admission_window(self, terminal, membership):
        """Seal the completed prefix before the owner appends its H assertion."""
        from . import admission

        authorized = self.authorized_session
        extension = authorized.extension
        grant = successor._authorized_grant(
            authorized, membership.grant_ref, operation="AllActiveLibraryMembership"
        )
        if not _library_session(authorized):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        with self._lock():
            records, _ = self._verify_locked()
            _, results = self._verify_event_history(records)
            first = results[terminal.grant_ref]["payload"]
            last = results[grant.grant_ref]["payload"]
        if (
            first["attempt_id"] != terminal.observer_attempt_id
            or last["attempt_id"] != membership.identity.attempt_id
            or first["outcome"] != "succeeded" or last["outcome"] != "succeeded"
            or first["host_finished_monotonic_ns"] >= last["host_started_monotonic_ns"]
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        chain = self._load_execution_chain()
        intent = admission._add_scan_alias(
            "operation", f"{extension.session_id}:{terminal.observer_operation_id}:intent"
        )
        starts = [r["sequence"] for r, _ in chain if r["event"].get("operation_id") == intent]
        if len(starts) != 1:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        # Only an interval independently verified mutation-free below can be sealed.
        data = successor.canonical_c5_source_bytes({
            "record_type": "argus.observer.c5-admission-window-attestation",
            "record_version": 2,
            "session_id": extension.session_id,
            "session_authorization_sha256": extension.session_authorization_sha256,
            "authorization_extension_sha256": extension.extension_sha256,
            "owner_approval_sha256": extension.owner_approval_sha256,
            "membership_grant_ref": grant.grant_ref,
            "membership_operation_id": grant.operation_id,
            "membership_attempt_id": membership.identity.attempt_id,
            "terminal_grant_ref": terminal.grant_ref,
            "terminal_operation_id": terminal.operation_id,
            "terminal_observer_operation_id": terminal.observer_operation_id,
            "terminal_attempt_id": terminal.observer_attempt_id,
            "terminal_job_run_id": terminal.job_run_id,
            "terminal_observed_host_monotonic_ns": first["host_finished_monotonic_ns"],
            "membership_started_host_monotonic_ns": last["host_started_monotonic_ns"],
            "membership_finished_host_monotonic_ns": last["host_finished_monotonic_ns"],
            "cleanup_started_host_monotonic_ns": None,
            "membership_mutation_operation_ids": [],
            "ledger_session_id": extension.session_id,
            "ledger_record_count": len(chain),
            "ledger_head_sha256": chain[-1][1],
            "terminal_record_sequence": starts[0],
            "membership_record_sequence": len(chain),
        })
        window = successor.parse_c5_admission_window_source(
            data, authorized_session=authorized, membership_grant_ref=grant.grant_ref,
            terminal_grant_ref=terminal.grant_ref, membership_identity=membership.identity,
            terminal=terminal,
        )
        self._verify_admission_window_ledger(window, terminal=terminal, membership_grant=grant)
        source = host_source("admission-window", data, grant.operation_id)
        return replace(window, source_ref=source.source_evidence_ref), source

    def _verify_admission_window_ledger(
        self,
        window: successor.C5HostAdmissionWindow,
        *,
        terminal: successor.C5TerminalAddScanObservation,
        membership_grant: successor.ObserverOperationGrant,
    ) -> tuple[str, ...]:
        session_id = self.authorized_session.extension.session_id
        writer = evidence_storage.ExecutionWriter(self.root)
        try:
            snapshot = writer.snapshot(session_id)
            chain = self._load_execution_chain()
        except evidence.EvidenceError:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read") from None
        count = window.ledger_record_count
        if (
            count > len(chain)
            or count < 2
            or snapshot.session_id != session_id
            or snapshot.record_count != len(chain)
            or snapshot.head_sha256 != chain[-1][1]
        ):
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        if snapshot.records[count - 1].record_sha256 != window.ledger_head_sha256:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        terminal_sequence = window.terminal_record_sequence
        membership_sequence = window.membership_record_sequence
        if not (0 < terminal_sequence < membership_sequence == count):
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        from . import admission, manifest

        operations = {
            operation.operation_id: operation
            for operation in self.authorized_session.authorization.operations
        }
        ordered_operation_ids = tuple(
            operation.operation_id
            for operation in self.authorized_session.authorization.operations
        )
        if (
            len(operations) != len(ordered_operation_ids)
            or window.terminal_operation_id != terminal.operation_id
            or window.terminal_observer_operation_id
            != terminal.observer_operation_id
            or window.membership_operation_id != membership_grant.operation_id
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        terminal_grant = successor._authorized_grant(
            self.authorized_session,
            window.terminal_grant_ref,
            operation="GetJob",
        )
        if terminal_grant.operation_id != window.terminal_observer_operation_id:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        try:
            terminal_index = ordered_operation_ids.index(
                window.terminal_observer_operation_id
            )
            membership_index = ordered_operation_ids.index(membership_grant.operation_id)
        except ValueError:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read") from None
        if terminal_index >= membership_index:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        expected_interval_operation_ids = ordered_operation_ids[
            terminal_index:membership_index + 1
        ]
        intent_ids = {
            admission._add_scan_alias(
                "operation",
                f"{session_id}:{operation_id}:intent",
            ): operation_id
            for operation_id in operations
        }
        result_ids = {
            admission._add_scan_alias(
                "operation",
                f"{session_id}:{operation_id}:result",
            ): operation_id
            for operation_id in operations
        }
        intent_assertions = {
            admission._add_scan_alias(
                "assertion",
                f"{session_id}:{operation_id}:intent",
            ): operation_id
            for operation_id in operations
        }
        result_assertions = {
            admission._add_scan_alias(
                "assertion",
                f"{session_id}:{operation_id}:result",
            ): operation_id
            for operation_id in operations
        }
        mutations: list[str] = []
        membership_mutation_categories = frozenset({
            manifest.OperationCategory.INSTALL_ABSENT,
            manifest.OperationCategory.RESET_DATA,
            manifest.OperationCategory.REINSTALL,
            manifest.OperationCategory.REFRESH,
            manifest.OperationCategory.FIXTURE_STAGING,
            manifest.OperationCategory.SHELL,
            manifest.OperationCategory.PATH_MUTATION,
        })
        paired_operation_ids: list[str] = []
        seen_operations: set[str] = set()
        sequence = terminal_sequence
        while sequence <= membership_sequence:
            intent_record = chain[sequence - 1][0]
            intent_event = intent_record.get("event")
            if type(intent_event) is not dict:
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
            intent_id = intent_event.get("operation_id")
            operation_id = (
                intent_ids.get(intent_id) if type(intent_id) is str else None
            )
            assertion_ref = intent_event.get("assertion_ref")
            operation = operations.get(operation_id) if operation_id is not None else None
            if (
                operation is None
                or intent_event.get("event_type") != "assertion"
                or type(assertion_ref) is not str
                or intent_assertions.get(assertion_ref) != operation_id
                or intent_event.get("expected_outcome") != "passed"
                or intent_event.get("actual_outcome") != "not_run"
                or type(intent_event.get("evidence_refs")) is not list
                or operation_id in seen_operations
                or sequence == membership_sequence
            ):
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
            result_record = chain[sequence][0]
            result_event = result_record.get("event")
            result_id = (
                result_event.get("operation_id")
                if type(result_event) is dict else None
            )
            result_assertion = (
                result_event.get("assertion_ref")
                if type(result_event) is dict else None
            )
            if (
                type(result_event) is not dict
                or type(result_id) is not str
                or result_ids.get(result_id) != operation_id
                or type(result_assertion) is not str
                or result_assertions.get(result_assertion) != operation_id
                or result_event.get("event_type") != "assertion"
                or result_event.get("expected_outcome") != "passed"
                or result_event.get("actual_outcome") != "passed"
                or type(result_event.get("evidence_refs")) is not list
            ):
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
            seen_operations.add(operation_id)
            paired_operation_ids.append(operation_id)
            sequence += 2
        if (
            not paired_operation_ids
            or tuple(paired_operation_ids) != expected_interval_operation_ids
        ):
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        for operation_id in paired_operation_ids[1:-1]:
            operation = operations[operation_id]
            if operation.category in membership_mutation_categories:
                mutations.append(operation_id)
        observed_mutations = tuple(mutations)
        if observed_mutations != window.membership_mutation_operation_ids:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        return observed_mutations

    def _validate_host_source_artifact(
        self,
        artifact: bytes,
        binding: dict[str, object],
        records: list[dict[str, object]],
        terminal_observations: dict[tuple[str, str], successor.C5TerminalAddScanObservation],
    ) -> object:
        membership_grant = successor._authorized_grant(
            self.authorized_session, str(binding["grant_ref"]),
            operation="AllActiveLibraryMembership",
        )
        self._validate_host_source_binding(
            binding, membership_grant, str(binding["attempt_id"])
        )
        source_sha256 = hashlib.sha256(artifact).hexdigest()
        if source_sha256 != binding["source_evidence_sha256"]:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        chain = self._load_execution_chain()
        self._verify_source_evidence_ref(chain, binding, artifact)
        kind = str(binding["source_kind"])
        if kind == "fixture-identity-manifest":
            observation = successor.parse_c5_fixture_identity_source(
                artifact,
                authorized_session=self.authorized_session,
                grant_ref=membership_grant.grant_ref,
            )
            return replace(
                observation,
                source_ref=str(binding["artifact_ref"]),
                source_sha256=str(binding["artifact_sha256"]),
            )
        if kind == "fixture-baseline":
            observation = successor.parse_c5_fixture_baseline_source(
                artifact, authorized_session=self.authorized_session
            )
            return replace(
                observation,
                source_ref=str(binding["artifact_ref"]),
                source_sha256=str(binding["artifact_sha256"]),
            )
        if kind != "admission-window":
            raise successor.ObserverEvidenceError("UnsupportedVersion", "Read")

        raw_document = successor._closed(
            successor._decode_json_body(
                artifact, successor.C5_ADMISSION_WINDOW_MAX_BYTES
            ),
            {
                "record_type", "record_version", "session_id",
                "session_authorization_sha256", "authorization_extension_sha256",
                "owner_approval_sha256", "membership_grant_ref",
                "membership_operation_id", "membership_attempt_id",
                "terminal_grant_ref", "terminal_operation_id",
                "terminal_observer_operation_id", "terminal_attempt_id",
                "terminal_job_run_id", "terminal_observed_host_monotonic_ns",
                "membership_started_host_monotonic_ns", "membership_finished_host_monotonic_ns",
                "cleanup_started_host_monotonic_ns", "membership_mutation_operation_ids",
                "ledger_session_id", "ledger_record_count", "ledger_head_sha256",
                "terminal_record_sequence", "membership_record_sequence",
            },
        )
        terminal_grant_ref = str(raw_document["terminal_grant_ref"])
        terminal_grant = successor._authorized_grant(
            self.authorized_session, terminal_grant_ref, operation="GetJob"
        )
        terminal_result = next((
            record for record in records
            if record["payload"].get("record_type") == "argus.observer.attempt-result"
            and record["payload"].get("grant_ref") == terminal_grant_ref
        ), None)
        if terminal_result is None:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        terminal_binding = terminal_result["payload"].get("source_artifact_binding")
        if type(terminal_binding) is not dict:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        terminal_key = (terminal_grant_ref, str(terminal_result["payload"]["attempt_id"]))
        terminal_observation = terminal_observations.get(terminal_key)
        if terminal_observation is None:
            terminal_data = self._read_artifact_file(
                str(terminal_binding["artifact_ref"]),
                int(terminal_binding["artifact_bytes"]),
            )
            terminal_observation = self._parse_observer_source_frames(
                terminal_data, terminal_binding, records, verify_privacy=False
            )
        membership_result = next((
            record for record in records
            if record["payload"].get("record_type") == "argus.observer.attempt-result"
            and record["payload"].get("grant_ref") == membership_grant.grant_ref
        ), None)
        if membership_result is None:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        membership_attempt_id = str(membership_result["payload"]["attempt_id"])
        membership_dispatch = next((
            record["payload"] for record in records
            if record["payload"].get("record_type") == "argus.observer.attempt-dispatch"
            and record["payload"].get("grant_ref") == membership_grant.grant_ref
        ), None)
        if type(membership_dispatch) is not dict:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        membership_identity = successor.ObserverWireIdentity(
            membership_dispatch["request_id"],
            membership_dispatch["connection_id"],
            membership_dispatch["attempt_id"],
        )
        window = successor.parse_c5_admission_window_source(
            artifact,
            authorized_session=self.authorized_session,
            membership_grant_ref=membership_grant.grant_ref,
            terminal_grant_ref=terminal_grant_ref,
            membership_identity=membership_identity,
            terminal=terminal_observation,
        )
        finished = membership_result["payload"].get("host_finished_monotonic_ns")
        started = membership_result["payload"].get("host_started_monotonic_ns")
        terminal_finished = terminal_result["payload"].get(
            "host_finished_monotonic_ns"
        )
        if (
            type(started) is not int or type(finished) is not int
            or type(terminal_finished) is not int
            or window.membership_started_host_monotonic_ns != started
            or window.membership_finished_host_monotonic_ns != finished
            or window.terminal_observed_host_monotonic_ns != terminal_finished
            or terminal_finished >= started
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        mutations = self._verify_admission_window_ledger(
            window, terminal=terminal_observation, membership_grant=membership_grant
        )
        return replace(
            window,
            source_ref=str(binding["artifact_ref"]),
            source_sha256=str(binding["artifact_sha256"]),
            membership_mutation_operation_ids=mutations,
        )

    def _validate_unbound_artifact(
        self,
        artifact: bytes,
        reference: str,
        kind: str,
        maximum: int,
        grant: successor.ObserverOperationGrant,
        dispatch: dict[str, object],
        records: list[dict[str, object]],
        terminal_observations: dict[
            tuple[str, str], successor.C5TerminalAddScanObservation
        ],
    ) -> None:
        if kind in {"membership-exchange", "terminal-add-scan"}:
            identity = successor.ObserverWireIdentity(
                dispatch["request_id"],
                dispatch["connection_id"],
                dispatch["attempt_id"],
            )
            if type(artifact) is not bytes or len(artifact) < 10:
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
            request_frame_bytes = 4 + struct.unpack(">I", artifact[:4])[0]
            if not 5 <= request_frame_bytes < len(artifact):
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
            request_frame = artifact[:request_frame_bytes]
            response_frame = artifact[request_frame_bytes:]
            successor._frame_body(request_frame, successor.REQUEST_BODY_MAX_BYTES)
            successor._frame_body(response_frame, successor.RESPONSE_BODY_MAX_BYTES)
            observation = successor.parse_observer_success_exchange(
                request_frame,
                response_frame,
                expected_identity=identity,
                authorized_session=self.authorized_session,
                grant_ref=grant.grant_ref,
            )
            if (
                (kind == "membership-exchange"
                 and type(observation) is not successor.ObserverMembershipObservation)
                or (kind == "terminal-add-scan"
                    and type(observation) is not successor.C5TerminalAddScanObservation)
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            return

        if kind == "fixture-identity-manifest":
            successor.parse_c5_fixture_identity_source(
                artifact,
                authorized_session=self.authorized_session,
                grant_ref=grant.grant_ref,
            )
            return
        if kind == "fixture-baseline":
            successor.parse_c5_fixture_baseline_source(
                artifact,
                authorized_session=self.authorized_session,
            )
            return
        if kind != "admission-window":
            raise successor.ObserverEvidenceError("UnsupportedVersion", "Read")

        document = successor._decode_json_body(artifact, maximum)
        if type(document) is not dict:
            raise successor.ObserverEvidenceError("MalformedRequest", "Parse")
        terminal_grant_ref = document.get("terminal_grant_ref")
        terminal_attempt_id = document.get("terminal_attempt_id")
        if type(terminal_grant_ref) is not str or type(terminal_attempt_id) is not str:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        terminal = terminal_observations.get(
            (terminal_grant_ref, terminal_attempt_id)
        )
        if terminal is None:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        membership_identity = successor.ObserverWireIdentity(
            dispatch["request_id"],
            dispatch["connection_id"],
            dispatch["attempt_id"],
        )
        window = successor.parse_c5_admission_window_source(
            artifact,
            authorized_session=self.authorized_session,
            membership_grant_ref=grant.grant_ref,
            terminal_grant_ref=terminal_grant_ref,
            membership_identity=membership_identity,
            terminal=terminal,
        )
        self._verify_admission_window_ledger(
            window, terminal=terminal, membership_grant=grant
        )
        dispatched, results = self._verify_event_history(records)
        membership_result = results.get(grant.grant_ref)
        terminal_result = results.get(terminal_grant_ref)
        if membership_result is None or terminal_result is None:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
        membership_payload = membership_result["payload"]
        terminal_payload = terminal_result["payload"]
        if (
            window.membership_started_host_monotonic_ns
            != membership_payload.get("host_started_monotonic_ns")
            or window.membership_finished_host_monotonic_ns
            != membership_payload.get("host_finished_monotonic_ns")
            or type(terminal_payload.get("host_finished_monotonic_ns")) is not int
            or window.terminal_observed_host_monotonic_ns
            != terminal_payload["host_finished_monotonic_ns"]
            or terminal_payload["host_finished_monotonic_ns"]
            >= membership_payload.get("host_started_monotonic_ns")
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")

    def _read_unbound_artifact_file(self, reference: str, maximum: int) -> bytes:
        if (
            type(reference) is not str
            or _OPAQUE_REF.fullmatch(reference) is None
            or type(maximum) is not int
            or maximum <= 0
        ):
            raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Read")
        directory = evidence_storage._directory_descriptor(
            self.artifact_directory, root=self.root
        )
        descriptor = -1
        try:
            # The descriptor helper checks an exact size; the read below enforces the bound.
            artifact_name = f"artifact-{reference}.bin"
            expected_size = os.stat(artifact_name, dir_fd=directory, follow_symlinks=False).st_size
            descriptor = _verify_private_file(directory, artifact_name, expected_size, write=False)
            size = os.fstat(descriptor).st_size
            if not 0 < size <= maximum:
                raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Read")
            artifact = os.pread(descriptor, size, 0)
            if len(artifact) != size or os.fstat(descriptor).st_size != size:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            return artifact
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            os.close(directory)

    def _read_authorized_source_artifact(
        self, reference: str, expected_size: int, *, bound_kind: str
    ) -> bytes:
        """Read a receipt-bound source artifact under its fixed type limit.

        The caller must verify the grant and receipt binding before calling this method.
        """
        maximum_by_kind = {
            "membership": successor.SOURCE_ARTIFACT_MAX_BYTES,
            "terminal-add-scan": successor.C5_TERMINAL_ADD_SCAN_MAX_BYTES,
            "fixture-identity-manifest": successor.C5_FIXTURE_IDENTITY_MANIFEST_MAX_BYTES,
            "fixture-baseline": successor.C5_FIXTURE_BASELINE_MAX_BYTES,
            "admission-window": successor.C5_ADMISSION_WINDOW_MAX_BYTES,
        }
        maximum = maximum_by_kind.get(bound_kind)
        if maximum is None:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        if type(expected_size) is not int or expected_size < 0 or expected_size > maximum:
            raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Read")
        artifact = self._read_unbound_artifact_file(reference, maximum)
        if len(artifact) != expected_size:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        return artifact

    def _read_artifact_file(self, reference: str, expected_size: int) -> bytes:
        if _OPAQUE_REF.fullmatch(reference) is None:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
        if (
            type(expected_size) is not int
            or not 0 < expected_size <= successor.SOURCE_ARTIFACT_MAX_BYTES
        ):
            raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Read")
        directory = evidence_storage._directory_descriptor(
            self.artifact_directory, root=self.root
        )
        descriptor = -1
        try:
            name = f"artifact-{reference}.bin"
            descriptor = _verify_private_file(
                directory, name, expected_size, write=False
            )
            before = os.fstat(descriptor)
            chunks: list[bytes] = []
            total = 0
            while total < expected_size:
                chunk = os.read(descriptor, min(64 * 1024, expected_size - total))
                if not chunk:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                chunks.append(chunk)
                total += len(chunk)
            after = os.fstat(descriptor)
            named = os.stat(name, dir_fd=directory, follow_symlinks=False)
            def identity(info: os.stat_result) -> tuple[int, ...]:
                return (
                    info.st_dev, info.st_ino, info.st_size, info.st_mode,
                    info.st_uid, info.st_nlink, info.st_mtime_ns, info.st_ctime_ns,
                )
            if (identity(before) != identity(after)
                    or identity(after) != identity(named)
                    or after.st_size != expected_size
                    or not stat.S_ISREG(after.st_mode)
                    or after.st_uid != os.geteuid()
                    or stat.S_IMODE(after.st_mode) != PRIVATE_FILE_MODE
                    or after.st_nlink != 1):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            return b"".join(chunks)
        except OSError:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read") from None
        finally:
            if descriptor >= 0:
                os.close(descriptor)
            os.close(directory)

    def _reset_artifact_reservation(
        self,
        directory: int,
        reservation_name: str,
        descriptor: int,
        maximum: int,
    ) -> bool:
        """Restore an unpublished reservation only while its name is unchanged."""
        try:
            before = os.fstat(descriptor)
            named = os.stat(
                reservation_name, dir_fd=directory, follow_symlinks=False
            )
            if (
                before.st_dev != named.st_dev
                or before.st_ino != named.st_ino
                or not stat.S_ISREG(before.st_mode)
                or before.st_uid != os.geteuid()
                or stat.S_IMODE(before.st_mode) != PRIVATE_FILE_MODE
                or before.st_nlink != 1
            ):
                return False
            zero_chunk = bytes(64 * 1024)
            offset = 0
            while offset < maximum:
                chunk = zero_chunk[:min(
                    len(zero_chunk),
                    maximum - offset,
                )]
                _pwrite_all(descriptor, chunk, offset)
                offset += len(chunk)
            os.ftruncate(descriptor, maximum)
            os.fsync(descriptor)
            evidence_storage._fsync_private_directory(
                self.artifact_directory, root=self.root
            )
            after = os.fstat(descriptor)
            named = os.stat(
                reservation_name, dir_fd=directory, follow_symlinks=False
            )
            if (
                after.st_dev != named.st_dev
                or after.st_ino != named.st_ino
                or after.st_size != maximum
                or after.st_nlink != 1
            ):
                return False
            offset = 0
            while offset < maximum:
                chunk = os.pread(
                    descriptor,
                    min(64 * 1024, maximum - offset),
                    offset,
                )
                if len(chunk) == 0 or any(chunk):
                    return False
                offset += len(chunk)
            return True
        except Exception:
            return False

    def snapshot(self) -> ObserverEvidenceSnapshot:
        with self._lock():
            records, anchor = self._verify_locked()
            dispatched, results = self._verify_event_history(records)
            refs = tuple(sorted(
                str(record["payload"]["source_artifact_binding"]["artifact_ref"])
                for record in records
                if record["payload"].get("record_type") == "argus.observer.attempt-result"
                and record["payload"].get("source_artifact_binding") is not None
            ))
            return ObserverEvidenceSnapshot(
                session_id=self.authorized_session.extension.session_id,
                dispatched_attempt_count=len(dispatched),
                completed_attempt_count=len(results),
                record_count=len(records),
                expected_head_sha256=str(anchor["head_sha256"]),
                source_artifact_refs=refs,
            )

    def _append_locked(
        self,
        record_type: str,
        payload: dict[str, object],
        *,
        pending_artifact: dict[str, object] | list[dict[str, object]] | None = None,
    ) -> DurableReceiptIdentity:
        records, anchor = self._verify_locked(pending_artifact)
        sequence = len(records)
        if sequence >= self.plan.record_slots:
            raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Validate")
        body: dict[str, object] = {
            "record_type": "argus.observer.evidence-record",
            "record_version": 1,
            "session_id": self.authorized_session.extension.session_id,
            "sequence": sequence,
            "previous_record_sha256": anchor["head_sha256"],
            "binding": self.binding,
            "payload": payload,
        }
        record_sha256 = hashlib.sha256(_canonical(body)).hexdigest()
        record = {**body, "record_sha256": record_sha256}
        encoded = _slot_bytes(record)
        records_fd = self._open_data_file("records.bin", write=True)
        try:
            offset = sequence * RECORD_SLOT_BYTES
            if os.pread(records_fd, RECORD_SLOT_BYTES, offset) != _ZERO_BLOCK:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Serialize")
            _pwrite_all(records_fd, encoded, offset)
            os.fsync(records_fd)
        except OSError:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Serialize") from None
        finally:
            os.close(records_fd)
        evidence_storage._transition("observer_after_record_sync_before_head")
        previous_anchor = anchor
        next_anchor = _anchor_document(
            self.binding,
            previous=previous_anchor,
            record_count=sequence + 1,
            head_sha256=record_sha256,
        )
        anchors_fd = self._open_data_file("anchors.bin", write=True)
        try:
            anchor_offset = (
                int(next_anchor["generation"]) % EXPECTED_HEAD_SLOT_COUNT
            ) * EXPECTED_HEAD_SLOT_BYTES
            _pwrite_all(anchors_fd, _slot_bytes(next_anchor), anchor_offset)
            os.fsync(anchors_fd)
        except OSError:
            raise successor.ObserverEvidenceError("IncompleteEvidence", "Serialize") from None
        finally:
            os.close(anchors_fd)
        evidence_storage._transition("observer_after_head_sync")
        verified_records, verified_anchor = self._verify_locked()
        if (
            len(verified_records) != sequence + 1
            or verified_records[-1]["record_sha256"] != record_sha256
            or verified_anchor["head_sha256"] != record_sha256
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        return DurableReceiptIdentity(
            record_type=record_type,
            record_version=payload["record_version"],
            session_id=self.authorized_session.extension.session_id,
            sequence=sequence,
            record_sha256=record_sha256,
            expected_head_sha256=record_sha256,
        )

    def _require_unused_identity(
        self, records: list[dict[str, object]], identity: successor.ObserverWireIdentity,
        *, owner: ObserverAttemptReservation | None = None,
    ) -> None:
        # Include confirmed non-dispatch markers even though they consume no budget.
        for record in records:
            payload = record["payload"]
            if type(payload) is not dict:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            if payload["record_type"] == "argus.observer.attempt-dispatch" and any(
                payload[key] == getattr(identity, key) for key in _WIRE_FIELDS
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
        with self._lease_lock:
            for pending in self._pending_attempt_reservations.values():
                if pending is not owner and any(
                    getattr(pending.identity, key) == getattr(identity, key)
                    for key in _WIRE_FIELDS
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")

    def reserve_attempt(
        self,
        grant_ref: str,
        identity: successor.ObserverWireIdentity,
        *,
        request_frame: bytes,
        host_started_monotonic_ns: int,
        host_deadline_monotonic_ns: int,
        _invocation: _AttemptInvocation | None = None,
    ) -> ObserverAttemptReservation:
        grant = successor._authorized_grant(
            self.authorized_session,
            grant_ref,
        )
        if (
            type(identity) is not successor.ObserverWireIdentity
            or type(request_frame) is not bytes
            or type(host_started_monotonic_ns) is not int
            or type(host_deadline_monotonic_ns) is not int
            or not 0 <= host_started_monotonic_ns < host_deadline_monotonic_ns <= 2**64 - 1
        ):
            raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
        with self._lock():
            records, _anchor = self._verify_locked()
            dispatched, results = self._verify_event_history(records)
            if (
                grant_ref in dispatched
                or grant_ref in results
                or grant_ref in self._pending_attempt_reservations
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            self._require_unused_identity(records, identity)
            request = successor.parse_observer_request_frame(
                request_frame,
                expected_identity=identity,
                authorized_session=self.authorized_session,
                grant_ref=grant_ref,
            )
            window_ns = host_deadline_monotonic_ns - host_started_monotonic_ns
            if request.remaining_budget_ms * 1_000_000 > window_ns:
                raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
            reservation = ObserverAttemptReservation(
                grant_ref=grant.grant_ref,
                identity=identity,
                request_sha256=hashlib.sha256(request_frame).hexdigest(),
                request_body_bytes=request.request_body_bytes,
                host_started_monotonic_ns=host_started_monotonic_ns,
                host_deadline_monotonic_ns=host_deadline_monotonic_ns,
            )
            lease = self._acquire_attempt_lease(grant_ref)
            if lease is None:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            try:
                with self._lease_lock:
                    self._active_attempt_leases[grant_ref] = (
                        reservation, lease, _invocation is not None
                    )
                    self._pending_attempt_reservations[grant_ref] = reservation
                    if _invocation is not None:
                        _invocation.reservation = reservation
            except BaseException:
                self._release_owned(reservation)
                raise
            return reservation

    def dispatch_attempt(
        self,
        reservation: ObserverAttemptReservation,
        *,
        authorization_clock: Callable[[], datetime],
        _invocation: _AttemptInvocation | None = None,
    ) -> DurableReceiptIdentity:
        """Recheck authorization and publish the dispatch marker before transport."""
        if type(reservation) is not ObserverAttemptReservation:
            raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
        grant = successor._authorized_grant(
            self.authorized_session,
            reservation.grant_ref,
        )
        with self._lock():
            if self._pending_attempt_reservations.get(reservation.grant_ref) is not reservation:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            try:
                if not callable(authorization_clock):
                    raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
                successor.require_live_observer_authorization(
                    self.authorized_session, authorization_clock()
                )
            except BaseException:
                self._release_owned(reservation)
                raise
            payload = {
                "record_type": "argus.observer.attempt-dispatch",
                "record_version": 1,
                "grant_ref": grant.grant_ref,
                "operation_id": grant.operation_id,
                "assertion_key": grant.assertion_key,
                "request_scope_sha256": grant.request_scope_sha256,
                "request_id": reservation.identity.request_id,
                "connection_id": reservation.identity.connection_id,
                "attempt_id": reservation.identity.attempt_id,
                "request_sha256": reservation.request_sha256,
                "request_body_bytes": reservation.request_body_bytes,
                "host_started_monotonic_ns": reservation.host_started_monotonic_ns,
                "host_deadline_monotonic_ns": reservation.host_deadline_monotonic_ns,
            }
            try:
                records, _anchor = self._verify_locked()
                self._require_unused_identity(records, reservation.identity, owner=reservation)
                if _invocation is not None:
                    _invocation.marker_started = True
                durable = self._append_locked(payload["record_type"], payload)
            except BaseException:
                self._release_owned(reservation)
                raise
            with self._lease_lock:
                del self._pending_attempt_reservations[reservation.grant_ref]
            return durable

    def confirm_attempt_not_dispatched(
        self,
        reservation: ObserverAttemptReservation,
        dispatch_identity: DurableReceiptIdentity,
        *,
        authorization_checked_at_utc: datetime | None = None,
        host_checked_monotonic_ns: int | None = None,
    ) -> DurableReceiptIdentity:
        """Close an unused marker. Proven UTC expiry takes precedence over timeout."""
        if (
            type(reservation) is not ObserverAttemptReservation
            or type(dispatch_identity) is not DurableReceiptIdentity
        ):
            raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
        extension = self.authorized_session.extension
        checked_at = authorization_checked_at_utc
        valid_until = extension.approval_valid_until_utc
        deadline_ns = reservation.host_deadline_monotonic_ns
        if checked_at is not None:
            if (
                type(checked_at) is not datetime
                or checked_at.tzinfo is None or valid_until.tzinfo is None
                or checked_at.utcoffset() is None or valid_until.utcoffset() is None
                or checked_at.utcoffset().total_seconds() != 0
                or valid_until.utcoffset().total_seconds() != 0
                or checked_at < valid_until
            ):
                raise successor.ObserverEvidenceError("UnauthorizedPeer", "Validate")
        elif (
            type(host_checked_monotonic_ns) is not int
            or not 0 <= deadline_ns <= host_checked_monotonic_ns < 2**64
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
        grant = successor._authorized_grant(
            self.authorized_session, reservation.grant_ref
        )
        with self._lock():
            self._require_dispatched_owner(reservation, grant.grant_ref)
            records, _anchor = self._verify_locked()
            dispatched, results = self._verify_event_history(records)
            dispatch = dispatched.get(grant.grant_ref)
            dispatch_record = next((
                record for record in records
                if record["payload"] is dispatch
            ), None)
            if (
                dispatch is None or grant.grant_ref in results
                or dispatch_record is None
                or dispatch["host_deadline_monotonic_ns"] != deadline_ns
                or type(dispatch_identity.record_version) is not int
                or dispatch_identity.record_version != 1
                or type(dispatch_identity.sequence) is not int
                or dispatch_identity.sequence != dispatch_record["sequence"]
                or dispatch_identity.expected_head_sha256 != dispatch_record["record_sha256"]
                or dispatch_identity.record_type != "argus.observer.attempt-dispatch"
                or dispatch_identity.record_sha256 != dispatch_record["record_sha256"]
                or dispatch_identity.session_id != extension.session_id
                or any(dispatch[key] != value for key, value in (
                    ("request_id", reservation.identity.request_id),
                    ("connection_id", reservation.identity.connection_id),
                    ("attempt_id", reservation.identity.attempt_id),
                ))
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            payload = {
                "record_type": "argus.observer.attempt-not-dispatched",
                "record_version": 1 if checked_at is not None else 2,
                "session_id": extension.session_id,
                "session_authorization_sha256": extension.session_authorization_sha256,
                "authorization_extension_sha256": extension.extension_sha256,
                "grant_ref": grant.grant_ref,
                "operation_id": grant.operation_id,
                "assertion_key": grant.assertion_key,
                "request_id": reservation.identity.request_id,
                "connection_id": reservation.identity.connection_id,
                "attempt_id": reservation.identity.attempt_id,
                "dispatch_record_sha256": dispatch_identity.record_sha256,
                "transport_call_count": 0,
            }
            if checked_at is not None:
                payload.update({
                    "authorization_status": "EXPIRED",
                    "authorization_checked_at_utc": checked_at.isoformat(
                        timespec="microseconds"
                    ),
                    "authorization_valid_until_utc": valid_until.isoformat(
                        timespec="microseconds"
                    ),
                })
            else:
                payload.update({
                    "reason": "MONOTONIC_DEADLINE_EXPIRED",
                    "host_checked_monotonic_ns": host_checked_monotonic_ns,
                    "host_deadline_monotonic_ns": deadline_ns,
                })
            durable = self._append_locked(payload["record_type"], payload)
            self._release_owned(reservation)
            return durable

    def _publish_artifact_payload(
        self,
        grant_ref: str,
        artifact_kind: str,
        reference: str,
        artifact: bytes,
        maximum: int,
    ) -> str:
        """Publish one bounded artifact through its reserved private slot."""
        if (
            type(artifact) is not bytes
            or not 0 < len(artifact) <= maximum
            or _OPAQUE_REF.fullmatch(reference) is None
        ):
            raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Serialize")
        digest = hashlib.sha256(artifact).hexdigest()
        directory = evidence_storage._directory_descriptor(
            self.artifact_directory, root=self.root
        )
        reservation_name = self._artifact_reservation_name(grant_ref, artifact_kind)
        final_name = f"artifact-{reference}.bin"
        reservation_fd = -1
        try:
            try:
                os.stat(final_name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                persisted = self._read_artifact_file(reference, len(artifact))
                if hashlib.sha256(persisted).hexdigest() != digest:
                    raise successor.ObserverEvidenceError(
                        "IntegrityConflict", "Read"
                    )
                return digest
            reservation_fd = _verify_private_file(
                directory, reservation_name, maximum, write=True
            )
            _pwrite_all(reservation_fd, artifact, 0)
            os.ftruncate(reservation_fd, len(artifact))
            os.fsync(reservation_fd)
            evidence_storage._transition("observer_artifact_after_file_sync")
            evidence_storage._rename_entry_no_replace(
                directory, reservation_name, final_name
            )
            evidence_storage._transition("observer_artifact_after_publish")
            os.fsync(directory)
        except successor.ObserverEvidenceError:
            if reservation_fd >= 0:
                self._reset_artifact_reservation(
                    directory, reservation_name, reservation_fd, maximum
                )
            raise
        except Exception:
            if reservation_fd >= 0:
                self._reset_artifact_reservation(
                    directory, reservation_name, reservation_fd, maximum
                )
            raise successor.ObserverEvidenceError(
                "IncompleteEvidence", "Serialize"
            ) from None
        finally:
            if reservation_fd >= 0:
                os.close(reservation_fd)
            os.close(directory)
        persisted = self._read_artifact_file(reference, len(artifact))
        if hashlib.sha256(persisted).hexdigest() != digest:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        return digest

    def store_source_artifact(
        self,
        grant_ref: str,
        request_frame: bytes,
        response_frame: bytes,
        *,
        reservation: ObserverAttemptReservation,
        identity: successor.ObserverWireIdentity,
        fixture_identity_manifest: successor.C5FixtureIdentityManifest,
    ) -> ObserverSourceArtifactBinding:
        grant = successor._authorized_grant(self.authorized_session, grant_ref)
        if grant.source_artifact_scope == "C5MembershipAndHostEvidenceV1":
            operation = "AllActiveLibraryMembership"
        elif grant.source_artifact_scope == "C5TerminalAddScanV1":
            operation = "GetJob"
        else:
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
        grant = successor._authorized_grant(
            self.authorized_session, grant_ref, operation=operation
        )
        fixture_identity_manifest = successor.validate_c5_fixture_privacy_manifest(
            fixture_identity_manifest,
            authorized_session=self.authorized_session,
            grant_ref=grant_ref,
        )
        observation = successor.parse_c5_observer_success_exchange(
            request_frame,
            response_frame,
            expected_identity=identity,
            authorized_session=self.authorized_session,
            grant_ref=grant_ref,
            fixture_identity_manifest=fixture_identity_manifest,
        )
        artifact_kind, artifact = _observer_source_frames(
            self.authorized_session,
            grant,
            identity,
            observation,
            request_frame=request_frame,
            response_frame=response_frame,
            fixture_identity_manifest=fixture_identity_manifest,
        )
        maximum = dict(_SOURCE_SLOT_LAYOUT[grant.source_artifact_scope])[artifact_kind]
        if not 0 < len(artifact) <= maximum:
            raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Serialize")
        artifact_digest = hashlib.sha256(artifact).hexdigest()
        reference = _artifact_reference(
            self.authorized_session.extension.session_id,
            grant.grant_ref,
            identity.attempt_id,
            artifact_kind,
        )
        # Keep dispatch verification and artifact publication in one lock scope.
        with self._lock():
            self._require_dispatched_owner(reservation, grant_ref)
            records, _anchor = self._verify_locked()
            dispatched, results = self._verify_event_history(records)
            dispatch = dispatched.get(grant_ref)
            if (
                dispatch is None or grant_ref in results
                or any(dispatch[key] != value for key, value in (
                    ("request_id", identity.request_id),
                    ("connection_id", identity.connection_id),
                    ("attempt_id", identity.attempt_id),
                ))
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            if any(
                dispatch.get(key) != value
                for key, value in (
                    ("operation_id", grant.operation_id),
                    ("assertion_key", grant.assertion_key),
                    ("request_scope_sha256", grant.request_scope_sha256),
                    ("request_sha256", hashlib.sha256(request_frame).hexdigest()),
                    ("request_body_bytes", len(request_frame) - 4),
                )
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            used_slots = {
                (str(record["payload"].get("grant_ref")),
                 str(record["payload"].get("source_artifact_binding", {}).get("artifact_kind")))
                for record in records
                if record["payload"].get("record_type") == "argus.observer.attempt-result"
                and type(record["payload"].get("source_artifact_binding")) is dict
            }
            if (grant_ref, artifact_kind) in used_slots:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            if any(
                record["payload"].get("grant_ref") == grant_ref
                and record["payload"].get("record_type") == "argus.observer.attempt-result"
                for record in records
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            self._publish_artifact_payload(
                grant_ref, artifact_kind, reference, artifact, maximum
            )
        return ObserverSourceArtifactBinding(
            record_type="argus.observer.source-artifact-binding",
            record_version=3,
            session_id=self.authorized_session.extension.session_id,
            grant_ref=grant.grant_ref,
            operation_id=grant.operation_id,
            assertion_key=grant.assertion_key,
            request_id=identity.request_id,
            connection_id=identity.connection_id,
            attempt_id=identity.attempt_id,
            fixture_identity_manifest_sha256=(
                fixture_identity_manifest.fixture_identity_manifest_sha256
            ),
            fixture_identity_manifest_source_sha256=(
                fixture_identity_manifest.source_sha256
            ),
            artifact_ref=reference,
            artifact_sha256=artifact_digest,
            artifact_bytes=len(artifact),
            artifact_kind=artifact_kind,
            parser_version=OBSERVER_SOURCE_PARSER_VERSION,
            request_sha256=hashlib.sha256(request_frame).hexdigest(),
            response_sha256=hashlib.sha256(response_frame).hexdigest(),
            request_frame_bytes=len(request_frame),
            response_frame_bytes=len(response_frame),
            _seal=_SOURCE_ARTIFACT_SEAL,
        )

    def store_host_source_artifact(
        self,
        grant_ref: str,
        membership_identity: successor.ObserverWireIdentity,
        source: ObserverHostSourceInput,
        *,
        terminal: successor.C5TerminalAddScanObservation,
    ) -> tuple[ObserverHostSourceArtifactBinding, object]:
        """Resolve one approved H source, publish it privately, and read it back."""
        grant = successor._authorized_grant(
            self.authorized_session,
            grant_ref,
            operation="AllActiveLibraryMembership",
        )
        if (
            grant.assertion_key != "C5.backend-membership.complete"
            or grant.source_artifact_scope != "C5MembershipAndHostEvidenceV1"
            or type(membership_identity) is not successor.ObserverWireIdentity
            or type(source) is not ObserverHostSourceInput
            or type(source.source_bytes) is not bytes
            or type(source.source_operation_id) is not str
            or type(source.source_evidence_ref) is not str
            or type(source.source_evidence_sha256) is not str
        ):
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
        maxima = {
            "fixture-identity-manifest": successor.C5_FIXTURE_IDENTITY_MANIFEST_MAX_BYTES,
            "fixture-baseline": successor.C5_FIXTURE_BASELINE_MAX_BYTES,
            "admission-window": successor.C5_ADMISSION_WINDOW_MAX_BYTES,
        }
        maximum = maxima.get(source.source_kind)
        if maximum is None:
            raise successor.ObserverEvidenceError("UnsupportedVersion", "Validate")
        if not 0 < len(source.source_bytes) <= maximum:
            raise successor.ObserverEvidenceError("ResourceLimitExceeded", "Parse")
        source_digest = hashlib.sha256(source.source_bytes).hexdigest()
        if (
            source.source_evidence_sha256 != source_digest
            or source.source_evidence_ref != _source_evidence_ref(source_digest)
        ):
            raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")

        if source.source_kind == "fixture-identity-manifest":
            observation = successor.parse_c5_fixture_identity_source(
                source.source_bytes,
                authorized_session=self.authorized_session,
                grant_ref=grant_ref,
            )
        elif source.source_kind == "fixture-baseline":
            observation = successor.parse_c5_fixture_baseline_source(
                source.source_bytes,
                authorized_session=self.authorized_session,
            )
        else:
            if (
                type(terminal) is not successor.C5TerminalAddScanObservation
                or terminal._seal is not successor._C5_SOURCE_SEAL
            ):
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Validate")
            observation = successor.parse_c5_admission_window_source(
                source.source_bytes,
                authorized_session=self.authorized_session,
                membership_grant_ref=grant_ref,
                terminal_grant_ref=terminal.grant_ref,
                membership_identity=membership_identity,
                terminal=terminal,
            )
            observed_mutations = self._verify_admission_window_ledger(
                observation,
                terminal=terminal,
                membership_grant=grant,
            )
            observation = replace(
                observation,
                membership_mutation_operation_ids=observed_mutations,
            )

        reference = _artifact_reference(
            self.authorized_session.extension.session_id,
            grant_ref,
            membership_identity.attempt_id,
            source.source_kind,
        )
        binding = {
            "record_type": "argus.observer.host-source-artifact-binding",
            "record_version": 1,
            "source_kind": source.source_kind,
            "session_id": self.authorized_session.extension.session_id,
            "session_authorization_sha256": (
                self.authorized_session.extension.session_authorization_sha256
            ),
            "authorization_extension_sha256": (
                self.authorized_session.extension.extension_sha256
            ),
            "owner_approval_sha256": (
                self.authorized_session.extension.owner_approval_sha256
            ),
            "grant_ref": grant.grant_ref,
            "operation_id": grant.operation_id,
            "source_operation_id": source.source_operation_id,
            "attempt_id": membership_identity.attempt_id,
            "artifact_ref": reference,
            "artifact_sha256": source_digest,
            "artifact_bytes": len(source.source_bytes),
            "source_evidence_ref": source.source_evidence_ref,
            "source_evidence_sha256": source.source_evidence_sha256,
        }
        self._validate_host_source_binding(
            binding, grant, membership_identity.attempt_id
        )
        chain = self._load_execution_chain()
        self._verify_source_evidence_ref(chain, binding, source.source_bytes)

        with self._lock():
            records, _anchor = self._verify_locked()
            dispatched, results = self._verify_event_history(records)
            dispatch = dispatched.get(grant_ref)
            result = results.get(grant_ref)
            if (
                dispatch is None
                or result is None
                or result["payload"].get("outcome") != "succeeded"
                or dispatch["attempt_id"] != membership_identity.attempt_id
                or any(dispatch[key] != value for key, value in (
                    ("request_id", membership_identity.request_id),
                    ("connection_id", membership_identity.connection_id),
                    ("attempt_id", membership_identity.attempt_id),
                ))
                or type(result["payload"].get("source_artifact_binding")) is not dict
                or result["payload"]["source_artifact_binding"].get("artifact_kind")
                != "membership-exchange"
            ):
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
            artifact_directory = evidence_storage._directory_descriptor(
                self.artifact_directory, root=self.root
            )
            try:
                artifact_exists = f"artifact-{reference}.bin" in os.listdir(
                    artifact_directory
                )
            finally:
                os.close(artifact_directory)
            if artifact_exists:
                existing = self._read_unbound_artifact_file(reference, maximum)
                if existing != source.source_bytes:
                    raise successor.ObserverEvidenceError(
                        "IntegrityConflict", "Read"
                    )
            else:
                self._publish_artifact_payload(
                    grant_ref,
                    source.source_kind,
                    reference,
                    source.source_bytes,
                    maximum,
                )
        persisted = self._read_artifact_file(reference, len(source.source_bytes))
        if hashlib.sha256(persisted).hexdigest() != source_digest:
            raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
        if source.source_kind == "fixture-identity-manifest":
            resolved = successor.parse_c5_fixture_identity_source(
                persisted,
                authorized_session=self.authorized_session,
                grant_ref=grant_ref,
            )
        elif source.source_kind == "fixture-baseline":
            resolved = successor.parse_c5_fixture_baseline_source(
                persisted,
                authorized_session=self.authorized_session,
            )
        else:
            resolved = successor.parse_c5_admission_window_source(
                persisted,
                authorized_session=self.authorized_session,
                membership_grant_ref=grant_ref,
                terminal_grant_ref=terminal.grant_ref,
                membership_identity=membership_identity,
                terminal=terminal,
            )
            observed_mutations = self._verify_admission_window_ledger(
                resolved,
                terminal=terminal,
                membership_grant=grant,
            )
            resolved = replace(
                resolved,
                membership_mutation_operation_ids=observed_mutations,
            )
        resolved = replace(
            resolved,
            source_ref=reference,
            source_sha256=source_digest,
        )
        return (
            ObserverHostSourceArtifactBinding(
                **binding,
                _seal=_HOST_SOURCE_ARTIFACT_SEAL,
            ),
            resolved,
        )

    @staticmethod
    def failure_receipt(
        authorized_session: successor.ObserverAuthorizedSession,
        grant: successor.ObserverOperationGrant,
        identity: successor.ObserverWireIdentity,
        *,
        provenance: ObserverReceiptProvenance,
        failure: successor.ObserverFailureObservation | successor.HostAttemptFailureObservation,
        host_started_monotonic_ns: int,
        host_deadline_monotonic_ns: int,
        host_finished_monotonic_ns: int,
    ) -> dict[str, object]:
        if (
            type(authorized_session) is not successor.ObserverAuthorizedSession
            or authorized_session._seal is not successor._OBSERVER_AUTHORIZATION_SEAL
            or type(grant) is not successor.ObserverOperationGrant
            or grant not in authorized_session.extension.attempt_grants
            or type(identity) is not successor.ObserverWireIdentity
            or not (
                type(failure) is successor.ObserverFailureObservation
                and failure._seal is successor._OBSERVER_FAILURE_SEAL
                or type(failure) is successor.HostAttemptFailureObservation
                and failure._seal is successor._HOST_FAILURE_SEAL
            )
            or failure.identity != identity
            or failure.session_id != authorized_session.extension.session_id
            or failure.session_authorization_sha256
            != authorized_session.extension.session_authorization_sha256
            or failure.extension_sha256 != authorized_session.extension.extension_sha256
            or failure.owner_approval_sha256
            != authorized_session.extension.owner_approval_sha256
            or failure.observer_approval_sha256
            != authorized_session.extension.observer_approval_sha256
            or failure.grant_ref != grant.grant_ref
            or failure.operation_id != grant.operation_id
            or failure.assertion_key != grant.assertion_key
            or failure.operation_kind != grant.observer_operation
            or type(provenance) is not ObserverReceiptProvenance
            or provenance._seal is not _RECEIPT_PROVENANCE_SEAL
        ):
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
        binding = _binding_document(authorized_session, provenance)
        value: dict[str, object] = {
            "record_type": "argus.observer.failure-attempt-receipt",
            "record_version": 1,
            "protocol_id": successor.PROTOCOL_ID,
            "protocol_version": successor.PROTOCOL_VERSION,
            "grant_ref": grant.grant_ref,
            "operation_id": grant.operation_id,
            "assertion_alias": grant.assertion_key,
            "operation_kind": grant.observer_operation,
            "request_id": identity.request_id,
            "connection_id": identity.connection_id,
            "attempt_id": identity.attempt_id,
            "failure_code": failure.code,
            "failure_stage": failure.stage,
            "application_error": (
                failure.application_error
                if type(failure) is successor.ObserverFailureObservation else None
            ),
            "host_started_monotonic_ns": host_started_monotonic_ns,
            "host_deadline_monotonic_ns": host_deadline_monotonic_ns,
            "host_finished_monotonic_ns": host_finished_monotonic_ns,
            "request_body_bytes": failure.request_body_bytes,
            "response_body_bytes": failure.response_body_bytes,
            "request_sha256": failure.request_sha256,
            "response_sha256": failure.response_sha256,
            "target_ref": binding["target_ref"],
            "artifact_ref": binding["artifact_ref"],
            "authorization_ref": binding["authorization_ref"],
            "rules_ref": binding["rules_ref"],
            "sanitizer_version": binding["sanitizer_version"],
            "evidence_ref": _failure_evidence_ref(
                authorized_session.extension.session_id, identity.attempt_id
            ),
        }
        _validate_failure_receipt(value, binding)
        return value

    def finish_attempt(
        self,
        grant_ref: str,
        identity: successor.ObserverWireIdentity,
        *,
        reservation: ObserverAttemptReservation,
        outcome: str,
        host_finished_monotonic_ns: int | None = None,
        failure_receipt: dict[str, object] | None = None,
        source_artifact_binding: ObserverSourceArtifactBinding | None = None,
    ) -> DurableReceiptIdentity:
        grant = successor._authorized_grant(
            self.authorized_session,
            grant_ref,
        )
        if (
            type(identity) is not successor.ObserverWireIdentity
            or outcome not in {"succeeded", "failed"}
            or (outcome == "failed") != (failure_receipt is not None)
            or (outcome == "failed" and source_artifact_binding is not None)
        ):
            raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
        source_document = None
        if source_artifact_binding is not None:
            if (
                type(source_artifact_binding) is not ObserverSourceArtifactBinding
                or source_artifact_binding._seal is not _SOURCE_ARTIFACT_SEAL
            ):
                raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
            source_document = {
                key: value for key, value in vars(source_artifact_binding).items()
                if not key.startswith("_")
            }
        if failure_receipt is not None:
            _validate_failure_receipt(failure_receipt, self.binding)
        with self._lock():
            self._require_dispatched_owner(reservation, grant_ref)
            records, _anchor = self._verify_locked(source_document)
            dispatched, results = self._verify_event_history(records)
            dispatch = dispatched.get(grant_ref)
            if (
                dispatch is None or grant_ref in results
                or any(dispatch[key] != value for key, value in (
                    ("request_id", identity.request_id),
                    ("connection_id", identity.connection_id),
                    ("attempt_id", identity.attempt_id),
                ))
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            if failure_receipt is not None and (
                failure_receipt["grant_ref"] != grant_ref
                or failure_receipt["operation_id"] != grant.operation_id
                or failure_receipt["assertion_alias"] != grant.assertion_key
                or failure_receipt["operation_kind"] != grant.observer_operation
                or failure_receipt["request_sha256"] != dispatch["request_sha256"]
                or failure_receipt["request_body_bytes"] != dispatch["request_body_bytes"]
                or any(failure_receipt[key] != dispatch[key] for key in (
                    "request_id", "connection_id", "attempt_id",
                    "host_started_monotonic_ns", "host_deadline_monotonic_ns",
                ))
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            # Failure receipts preserve the measured finish even after the deadline.
            # Only a successful observation must finish strictly inside the window.
            if outcome == "succeeded" and (
                (grant.source_artifact_scope is not None and source_document is None)
                or type(host_finished_monotonic_ns) is not int
                or not dispatch["host_started_monotonic_ns"]
                < host_finished_monotonic_ns
                < dispatch["host_deadline_monotonic_ns"]
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
            if source_document is not None:
                self._validate_source_binding(source_document, grant, dispatch)
                artifact = self._read_artifact_file(
                    source_document["artifact_ref"], source_document["artifact_bytes"]
                )
                if hashlib.sha256(artifact).hexdigest() != source_document["artifact_sha256"]:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            if outcome == "failed":
                durable = self._append_locked(
                    "argus.observer.failure-attempt-receipt", failure_receipt
                )
                self._release_owned(reservation)
                return durable
            payload = {
                "record_type": "argus.observer.attempt-result",
                "record_version": 1,
                "grant_ref": grant.grant_ref,
                "operation_id": grant.operation_id,
                "assertion_key": grant.assertion_key,
                "request_id": identity.request_id,
                "connection_id": identity.connection_id,
                "attempt_id": identity.attempt_id,
                "outcome": outcome,
                "source_artifact_binding": source_document,
                "host_started_monotonic_ns": dispatch[
                    "host_started_monotonic_ns"
                ],
                "host_deadline_monotonic_ns": dispatch[
                    "host_deadline_monotonic_ns"
                ],
                "host_finished_monotonic_ns": host_finished_monotonic_ns,
            }
            durable = self._append_locked(
                payload["record_type"], payload, pending_artifact=source_document
            )
            self._release_owned(reservation)
            return durable

    def publish_candidate(
        self,
        grant_ref: str,
        identity: successor.ObserverWireIdentity,
        outcome: successor.C5OracleOutcome,
        *,
        host_source_artifact_bindings: tuple[ObserverHostSourceArtifactBinding, ...]
        | None = None,
    ) -> ObserverCandidatePublication:
        if (
            type(outcome) is not successor.C5OracleOutcome
            or outcome._seal is not successor._C5_OUTCOME_SEAL
            or outcome.outcome not in {"PASSED", "FAILED", "BLOCKED"}
            or type(outcome.reason) is not str
            or re.fullmatch(r"[a-z0-9_]{1,128}", outcome.reason) is None
            or type(identity) is not successor.ObserverWireIdentity
        ):
            raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
        if (
            type(host_source_artifact_bindings) is not tuple
            or len(host_source_artifact_bindings) != 3
            or any(
                type(binding) is not ObserverHostSourceArtifactBinding
                or binding._seal is not _HOST_SOURCE_ARTIFACT_SEAL
                for binding in host_source_artifact_bindings
            )
        ):
            return ObserverCandidatePublication(
                oracle_outcome=outcome.outcome,
                oracle_reason=outcome.reason,
                durable_candidate_outcome=None,
                publication_status=PublicationStatus.FAILED,
                durability_verified=False,
                durable_receipt_identity=None,
            )
        grant = successor._authorized_grant(
            self.authorized_session,
            grant_ref,
            operation="AllActiveLibraryMembership",
        )
        if grant.assertion_key != "C5.backend-membership.complete":
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
        if (
            outcome.identity != identity
            or outcome.session_id != self.authorized_session.extension.session_id
            or outcome.session_authorization_sha256
            != self.authorized_session.extension.session_authorization_sha256
            or outcome.extension_sha256 != self.authorized_session.extension.extension_sha256
            or outcome.owner_approval_sha256
            != self.authorized_session.extension.owner_approval_sha256
            or outcome.observer_approval_sha256
            != self.authorized_session.extension.observer_approval_sha256
            or outcome.grant_ref != grant.grant_ref
            or outcome.operation_id != grant.operation_id
            or outcome.fixture_manifest_sha256
            != self.authorized_session.authorization.fixture_manifest_sha256
            or outcome.fixture_identity_manifest_sha256
            != grant.fixture_identity_manifest_sha256
            or outcome.oracle_contract_sha256 != grant.oracle_contract_sha256
            or successor._HEX64.fullmatch(outcome.request_sha256 or "") is None
            or successor._HEX64.fullmatch(outcome.response_sha256 or "") is None
            or type(outcome.source_artifact_ref) is not str
            or _OPAQUE_REF.fullmatch(outcome.source_artifact_ref) is None
            or type(outcome.source_artifact_sha256) is not str
            or successor._HEX64.fullmatch(outcome.source_artifact_sha256) is None
        ):
            return ObserverCandidatePublication(
                oracle_outcome=outcome.outcome,
                oracle_reason=outcome.reason,
                durable_candidate_outcome=None,
                publication_status=PublicationStatus.FAILED,
                durability_verified=False,
                durable_receipt_identity=None,
            )
        publication_started = False
        try:
            with self._lock():
                records, _anchor = self._verify_locked()
                dispatched, results = self._verify_event_history(records)
                result_record = results.get(grant_ref)
                dispatch = dispatched.get(grant_ref)
                if (
                    result_record is None or dispatch is None
                    or any(dispatch[key] != value for key, value in (
                        ("request_id", identity.request_id),
                        ("connection_id", identity.connection_id),
                        ("attempt_id", identity.attempt_id),
                    ))
                    or result_record["payload"]["outcome"] != "succeeded"
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
                source = result_record["payload"]["source_artifact_binding"]
                if type(source) is not dict:
                    raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
                if (
                    source["artifact_ref"] != outcome.source_artifact_ref
                    or source["artifact_sha256"] != outcome.source_artifact_sha256
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
                identity_host_binding = next((
                    binding for binding in host_source_artifact_bindings
                    if binding.source_kind == "fixture-identity-manifest"
                ), None)
                if identity_host_binding is None:
                    raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
                identity_document = {
                    key: value for key, value in vars(identity_host_binding).items()
                    if not key.startswith("_")
                }
                self._validate_host_source_binding(
                    identity_document, grant, identity.attempt_id
                )
                identity_artifact = self._read_authorized_source_artifact(
                    identity_document["artifact_ref"],
                    identity_document["artifact_bytes"],
                    bound_kind="fixture-identity-manifest",
                )
                fixture_identity_manifest = self._validate_host_source_artifact(
                    identity_artifact, identity_document, records, {}
                )
                if type(fixture_identity_manifest) is not successor.C5FixtureIdentityManifest:
                    raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
                if (
                    source["fixture_identity_manifest_source_sha256"]
                    != identity_document["artifact_sha256"]
                    or source["fixture_identity_manifest_sha256"]
                    != fixture_identity_manifest.fixture_identity_manifest_sha256
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                artifact = self._read_authorized_source_artifact(
                    source["artifact_ref"],
                    source["artifact_bytes"],
                    bound_kind="membership",
                )
                if hashlib.sha256(artifact).hexdigest() != source["artifact_sha256"]:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                parsed = self._parse_observer_source_frames(
                    artifact,
                    source,
                    records,
                    fixture_identity_manifest=fixture_identity_manifest,
                )
                if (
                    parsed.request_sha256 != outcome.request_sha256
                    or parsed.response_sha256 != outcome.response_sha256
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
                terminal_grant = successor._authorized_grant(
                    self.authorized_session,
                    str(outcome.terminal_grant_ref),
                    operation="GetJob",
                )
                if (
                    terminal_grant.grant_ref == grant_ref
                    or terminal_grant.oracle_contract_sha256 != grant.oracle_contract_sha256
                    or terminal_grant.source_artifact_scope != "C5TerminalAddScanV1"
                    or type(outcome.terminal_attempt_id) is not str
                ):
                    raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
                terminal_record = results.get(terminal_grant.grant_ref)
                if terminal_record is None:
                    raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
                terminal_payload = terminal_record["payload"]
                terminal_source = terminal_payload.get("source_artifact_binding")
                if (
                    terminal_payload.get("outcome") != "succeeded"
                    or terminal_payload.get("attempt_id") != outcome.terminal_attempt_id
                    or terminal_record["record_sha256"] != outcome.terminal_record_sha256
                    or type(terminal_source) is not dict
                    or terminal_source.get("artifact_ref") != outcome.terminal_source_ref
                    or terminal_source.get("artifact_sha256") != outcome.terminal_source_sha256
                    or terminal_source.get("request_sha256")
                    != outcome.terminal_request_sha256
                    or terminal_source.get("fixture_identity_manifest_source_sha256")
                    != identity_document["artifact_sha256"]
                    or terminal_source.get("fixture_identity_manifest_sha256")
                    != fixture_identity_manifest.fixture_identity_manifest_sha256
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                terminal_artifact = self._read_authorized_source_artifact(
                    terminal_source["artifact_ref"],
                    terminal_source["artifact_bytes"],
                    bound_kind="terminal-add-scan",
                )
                if hashlib.sha256(terminal_artifact).hexdigest() != terminal_source[
                    "artifact_sha256"
                ]:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                terminal_observation = self._parse_observer_source_frames(
                    terminal_artifact,
                    terminal_source,
                    records,
                    fixture_identity_manifest=fixture_identity_manifest,
                )
                if type(terminal_observation) is not successor.C5TerminalAddScanObservation:
                    raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
                terminal_observations = {
                    (terminal_grant.grant_ref, str(outcome.terminal_attempt_id)):
                    terminal_observation
                }
                host_observations: dict[str, object] = {}
                host_documents: list[dict[str, object]] = []
                for host_binding in host_source_artifact_bindings:
                    document = {
                        key: value for key, value in vars(host_binding).items()
                        if not key.startswith("_")
                    }
                    self._validate_host_source_binding(
                        document, grant, identity.attempt_id
                    )
                    if document["source_kind"] in host_observations:
                        raise successor.ObserverEvidenceError(
                            "IntegrityConflict", "Validate"
                        )
                    artifact = self._read_authorized_source_artifact(
                        document["artifact_ref"],
                        document["artifact_bytes"],
                        bound_kind=document["source_kind"],
                    )
                    if hashlib.sha256(artifact).hexdigest() != document["artifact_sha256"]:
                        raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
                    host_observations[document["source_kind"]] = (
                        self._validate_host_source_artifact(
                            artifact, document, records, terminal_observations
                        )
                    )
                    host_documents.append(document)
                if set(host_observations) != {
                    "fixture-identity-manifest", "fixture-baseline", "admission-window"
                }:
                    raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
                durable_oracle = successor.evaluate_c5_membership(
                    parsed,
                    authorized_session=self.authorized_session,
                    terminal=terminal_observation,
                    fixture_baseline=host_observations["fixture-baseline"],
                    fixture_identity_manifest=host_observations[
                        "fixture-identity-manifest"
                    ],
                    admission_window=host_observations["admission-window"],
                )
                comparable_oracle = replace(
                    durable_oracle,
                    fixture_identity_source_ref=outcome.fixture_identity_source_ref,
                    fixture_baseline_source_ref=outcome.fixture_baseline_source_ref,
                    host_window_source_ref=outcome.host_window_source_ref,
                )
                if comparable_oracle != outcome:
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
                if any(
                    record["payload"].get("record_type")
                    == "argus.observer.c5-membership-candidate"
                    and record["payload"].get("grant_ref") == grant_ref
                    for record in records
                ):
                    raise successor.ObserverEvidenceError("IntegrityConflict", "Validate")
                payload = {
                    "record_type": "argus.observer.c5-membership-candidate",
                    "record_version": 1,
                    "session_id": self.authorized_session.extension.session_id,
                    "session_authorization_sha256": (
                        self.authorized_session.extension.session_authorization_sha256
                    ),
                    "authorization_extension_sha256": (
                        self.authorized_session.extension.extension_sha256
                    ),
                    "owner_approval_sha256": (
                        self.authorized_session.extension.owner_approval_sha256
                    ),
                    "extension_approval_sha256": (
                        self.authorized_session.extension.observer_approval_sha256
                    ),
                    "grant_ref": grant_ref,
                    "operation_id": grant.operation_id,
                    "assertion_key": grant.assertion_key,
                    "request_id": identity.request_id,
                    "connection_id": identity.connection_id,
                    "attempt_id": identity.attempt_id,
                    "oracle_outcome": outcome.outcome,
                    "oracle_reason": outcome.reason,
                    "request_sha256": outcome.request_sha256,
                    "response_sha256": outcome.response_sha256,
                    "source_artifact_ref": source["artifact_ref"],
                    "source_artifact_sha256": source["artifact_sha256"],
                    "source_record_sha256": result_record["record_sha256"],
                    "fixture_manifest_sha256": outcome.fixture_manifest_sha256,
                    "fixture_identity_manifest_sha256": (
                        outcome.fixture_identity_manifest_sha256
                    ),
                    "oracle_contract_sha256": outcome.oracle_contract_sha256,
                    "fixture_identity_source_ref": durable_oracle.fixture_identity_source_ref,
                    "fixture_identity_source_sha256": outcome.fixture_identity_source_sha256,
                    "fixture_baseline_source_ref": durable_oracle.fixture_baseline_source_ref,
                    "fixture_baseline_source_sha256": outcome.fixture_baseline_source_sha256,
                    "terminal_source_ref": durable_oracle.terminal_source_ref,
                    "terminal_source_sha256": outcome.terminal_source_sha256,
                    "host_window_source_ref": durable_oracle.host_window_source_ref,
                    "host_window_source_sha256": outcome.host_window_source_sha256,
                    "terminal_grant_ref": outcome.terminal_grant_ref,
                    "terminal_attempt_id": outcome.terminal_attempt_id,
                    "terminal_request_sha256": outcome.terminal_request_sha256,
                    "terminal_record_sha256": outcome.terminal_record_sha256,
                    "host_source_artifact_bindings": host_documents,
                }
                if len(_canonical(payload)) > CANDIDATE_RECEIPT_MAX_BYTES:
                    raise successor.ObserverEvidenceError(
                        "ResourceLimitExceeded", "Serialize"
                    )
                publication_started = True
                durable_identity = self._append_locked(payload["record_type"], payload)
            return ObserverCandidatePublication(
                oracle_outcome=outcome.outcome,
                oracle_reason=outcome.reason,
                durable_candidate_outcome=outcome.outcome,
                publication_status=PublicationStatus.PUBLISHED,
                durability_verified=True,
                durable_receipt_identity=durable_identity,
            )
        except Exception:
            return ObserverCandidatePublication(
                oracle_outcome=outcome.outcome,
                oracle_reason=outcome.reason,
                durable_candidate_outcome=None,
                publication_status=(PublicationStatus.UNCERTAIN if publication_started
                                    else PublicationStatus.FAILED),
                durability_verified=False,
                durable_receipt_identity=None,
            )

    def resolve_source_artifact(
        self,
        grant_ref: str,
        identity: successor.ObserverWireIdentity,
        *,
        artifact_ref: str,
        artifact_sha256: str,
        fixture_identity_manifest: successor.C5FixtureIdentityManifest,
    ) -> successor.ObserverMembershipObservation:
        grant = successor._authorized_grant(
            self.authorized_session,
            grant_ref,
            operation="AllActiveLibraryMembership",
        )
        if (
            grant.source_artifact_scope != "C5MembershipAndHostEvidenceV1"
            or type(artifact_ref) is not str
            or _OPAQUE_REF.fullmatch(artifact_ref) is None
            or type(artifact_sha256) is not str
            or successor._HEX64.fullmatch(artifact_sha256) is None
        ):
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
        fixture_identity_manifest = successor.validate_c5_fixture_privacy_manifest(
            fixture_identity_manifest,
            authorized_session=self.authorized_session,
            grant_ref=grant_ref,
        )
        with self._lock():
            records, _anchor = self._verify_locked()
            dispatched, results = self._verify_event_history(records)
            dispatch = dispatched.get(grant_ref)
            result_record = results.get(grant_ref)
            if dispatch is None or result_record is None:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            source = result_record["payload"]["source_artifact_binding"]
            if (
                type(source) is not dict
                or source["artifact_ref"] != artifact_ref
                or source["artifact_sha256"] != artifact_sha256
                or any(dispatch[key] != value for key, value in (
                    ("request_id", identity.request_id),
                    ("connection_id", identity.connection_id),
                    ("attempt_id", identity.attempt_id),
                ))
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            artifact = self._read_authorized_source_artifact(artifact_ref, source['artifact_bytes'], bound_kind="membership")
            if hashlib.sha256(artifact).hexdigest() != artifact_sha256:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            observation = self._parse_observer_source_frames(
                artifact,
                source,
                records,
                fixture_identity_manifest=fixture_identity_manifest,
            )
            if (
                type(observation) is not successor.ObserverMembershipObservation
                or observation.identity != identity
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            return observation

    def resolve_terminal_source_artifact(
        self,
        grant_ref: str,
        attempt_id: str,
        *,
        fixture_identity_manifest: successor.C5FixtureIdentityManifest,
    ) -> successor.C5TerminalAddScanObservation:
        """Resolve only the terminal GetJob artifact bound to its durable attempt."""
        grant = successor._authorized_grant(
            self.authorized_session,
            grant_ref,
            operation="GetJob",
        )
        if (
            grant.assertion_key != "C5.backend-membership.complete"
            or grant.source_artifact_scope != "C5TerminalAddScanV1"
            or type(attempt_id) is not str
            or successor._HEX32.fullmatch(attempt_id) is None
        ):
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
        fixture_identity_manifest = successor.validate_c5_fixture_privacy_manifest(
            fixture_identity_manifest,
            authorized_session=self.authorized_session,
            grant_ref=grant_ref,
        )
        with self._lock():
            records, _anchor = self._verify_locked()
            dispatched, results = self._verify_event_history(records)
            dispatch = dispatched.get(grant_ref)
            result_record = results.get(grant_ref)
            if (
                dispatch is None
                or result_record is None
                or dispatch["attempt_id"] != attempt_id
            ):
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
            binding = result_record["payload"].get("source_artifact_binding")
            if (
                type(binding) is not dict
                or binding.get("artifact_kind") != "terminal-add-scan"
            ):
                raise successor.ObserverEvidenceError("IncompleteEvidence", "Read")
            artifact = self._read_authorized_source_artifact(binding["artifact_ref"], binding["artifact_bytes"], bound_kind="terminal-add-scan")
            if hashlib.sha256(artifact).hexdigest() != binding["artifact_sha256"]:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            observation = self._parse_observer_source_frames(
                artifact,
                binding,
                records,
                fixture_identity_manifest=fixture_identity_manifest,
            )
            if (
                type(observation) is not successor.C5TerminalAddScanObservation
                or observation.observer_attempt_id != attempt_id
                or observation.grant_ref != grant_ref
            ):
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            return observation

    def find_candidate_receipt(
        self,
        grant_ref: str,
        attempt_id: str,
    ) -> DurableReceiptIdentity | None:
        """Return a candidate identity only after chain and head verification."""
        grant = successor._authorized_grant(
            self.authorized_session,
            grant_ref,
            operation="AllActiveLibraryMembership",
        )
        if grant.assertion_key != "C5.backend-membership.complete":
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
        if type(attempt_id) is not str or successor._HEX32.fullmatch(attempt_id) is None:
            raise successor.ObserverEvidenceError("MalformedRequest", "Validate")
        with self._lock():
            records, anchor = self._verify_locked()
            candidates = [
                record for record in records
                if record["payload"].get("record_type")
                == "argus.observer.c5-membership-candidate"
                and record["payload"].get("grant_ref") == grant_ref
                and record["payload"].get("attempt_id") == attempt_id
            ]
            if not candidates:
                return None
            if len(candidates) != 1:
                raise successor.ObserverEvidenceError("IntegrityConflict", "Read")
            record = candidates[0]
            return DurableReceiptIdentity(
                record_type="argus.observer.c5-membership-candidate",
                record_version=1,
                session_id=self.authorized_session.extension.session_id,
                sequence=int(record["sequence"]),
                record_sha256=str(record["record_sha256"]),
                expected_head_sha256=str(anchor["head_sha256"]),
            )


def _c5_request_frame(grant, identity, duration_ms: int) -> bytes:
    """Serialize the authorized scope once, before reserving its exact digest."""
    operation = {"kind": grant.observer_operation}
    if grant.observer_operation == "GetJob":
        operation["job_run_id"] = grant.authorized_job_run_id
    else:
        operation["prior_game_ids"] = grant.authorized_prior_game_ids
    body = _canonical({
        "protocol_id": successor.PROTOCOL_ID,
        "protocol_version": successor.PROTOCOL_VERSION,
        "request_id": identity.request_id,
        "connection_id": identity.connection_id,
        "attempt_id": identity.attempt_id,
        "remaining_budget_ms": duration_ms,
        "operation": operation,
    })
    return struct.pack(">I", len(body)) + body


class ObserverAttemptExecutor:
    """Dispatch one exact ObserverV1 request after durable grant reservation."""

    def __init__(
        self,
        store: ObserverEvidenceStore,
        transport: ObserverFrameTransport,
        *,
        fixture_identity_manifest: successor.C5FixtureIdentityManifest | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        utc_now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if type(store) is not ObserverEvidenceStore:
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
        self.store = store
        self.transport = transport
        self.fixture_identity_manifest = fixture_identity_manifest
        self.monotonic_ns = monotonic_ns
        self.utc_now = utc_now

    def _blocked(
        self,
        code: str,
        *,
        publication: str = PublicationStatus.NOT_ATTEMPTED,
        observation: object | None = None,
        dispatch_state: str = AttemptDispatchState.NOT_RESERVED,
    ) -> ObserverAttemptExecution:
        return ObserverAttemptExecution(
            attempt_outcome="BLOCKED",
            failure_code=code,
            publication_status=publication,
            durability_verified=False,
            durable_receipt_identity=None,
            observation=observation,
            dispatch_state=dispatch_state,
        )

    def _read_clock(self, minimum_ns: int) -> int | None:
        """Reject missing or regressing samples without fabricating a finish time."""
        try:
            sample = self.monotonic_ns()
        except BaseException:
            return None
        if type(sample) is int and minimum_ns <= sample < 2**64:
            return sample
        return None

    def _publish_failure(
        self,
        grant_ref: str,
        identity: successor.ObserverWireIdentity,
        request_frame: bytes,
        response_frame: bytes,
        failure: successor.ObserverFailureObservation | successor.HostAttemptFailureObservation,
        *,
        reservation: ObserverAttemptReservation,
        started_ns: int,
        deadline_ns: int,
        finished_ns: int,
    ) -> ObserverAttemptExecution:
        grant = successor._authorized_grant(
            self.store.authorized_session, grant_ref
        )
        try:
            receipt = self.store.failure_receipt(
                self.store.authorized_session,
                grant,
                identity,
                provenance=self.store.receipt_provenance,
                failure=failure,
                host_started_monotonic_ns=started_ns,
                host_deadline_monotonic_ns=deadline_ns,
                host_finished_monotonic_ns=finished_ns,
            )
        except BaseException:
            return self._blocked(
                failure.code, publication=PublicationStatus.FAILED,
                observation=failure,
                dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
            )
        try:
            durable = self.store.finish_attempt(
                grant_ref,
                identity,
                reservation=reservation,
                outcome="failed",
                failure_receipt=receipt,
            )
        except BaseException:
            return self._blocked(
                failure.code, publication=PublicationStatus.UNCERTAIN,
                observation=failure,
                dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
            )
        return ObserverAttemptExecution(
            attempt_outcome="BLOCKED",
            failure_code=failure.code,
            publication_status=PublicationStatus.PUBLISHED,
            durability_verified=True,
            durable_receipt_identity=durable,
            observation=failure,
            dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
        )

    def execute(
        self,
        grant_ref: str,
        identity: successor.ObserverWireIdentity,
        request_frame: bytes,
    ) -> ObserverAttemptExecution:
        """Run an attempt and always release its cross-process lease."""
        return self._run(grant_ref, identity, request_frame)

    def _run(
        self, grant_ref, identity, request_frame, *,
        owner=None,
    ) -> ObserverAttemptExecution:
        invocation = _AttemptInvocation()
        try:
            check = None
            if owner is not None:
                from ._library_interaction_executor import _LibraryInteractionOperationExecutor

                if type(owner) is not _LibraryInteractionOperationExecutor or owner._running_attempt is None:
                    return self._blocked("UnauthorizedPeer")
                check = owner._running_attempt
            result = self._execute_reserved(
                grant_ref, identity, request_frame, invocation,
                check=check,
            )
        except BaseException:
            if not invocation.marker_started:
                return self._blocked("IncompleteEvidence")
            result = self._blocked(
                "IncompleteEvidence", publication=PublicationStatus.UNCERTAIN,
                dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
            )
        finally:
            if invocation.reservation is not None:
                self.store._release_owned(invocation.reservation)
        return replace(result, host_finished_monotonic_ns=invocation.finished_ns)

    def _execute_reserved(
        self,
        grant_ref: str,
        identity: successor.ObserverWireIdentity,
        request_frame: bytes,
        invocation: _AttemptInvocation,
        *, check,
    ) -> ObserverAttemptExecution:
        """Reserve, dispatch, validate, and durably classify one request."""
        try:
            request = successor.parse_observer_request_frame(
                request_frame,
                expected_identity=identity,
                authorized_session=self.store.authorized_session,
                grant_ref=grant_ref,
            )
        except successor.ObserverEvidenceError as error:
            return self._blocked(error.code)
        grant = successor._authorized_grant(
            self.store.authorized_session, grant_ref
        )
        if grant.source_artifact_scope is not None:
            try:
                successor.validate_c5_fixture_privacy_manifest(
                    self.fixture_identity_manifest,
                    authorized_session=self.store.authorized_session,
                    grant_ref=grant_ref,
                )
            except successor.ObserverEvidenceError as error:
                return self._blocked(error.code)
        budget_ns = request.remaining_budget_ms * 1_000_000
        if check is None:
            started_ns = self._read_clock(0)
            if started_ns is None:
                return self._blocked("IncompleteEvidence")
            deadline_ns = started_ns + budget_ns
        else:
            started_ns, deadline_ns = check(self, grant_ref, identity, request_frame)
        if (
            started_ns > MAX_STORED_BYTES
            or budget_ns > MAX_STORED_BYTES - started_ns
        ):
            return self._blocked("ResourceLimitExceeded")
        if not started_ns + budget_ns <= deadline_ns <= MAX_STORED_BYTES:
            return self._blocked("ResourceLimitExceeded")
        response_frame = b""
        transport_code: str | None = None
        transport_stage = "Transport"
        response_sha256_override: str | None = None
        response_body_bytes_override: int | None = None
        try:
            reservation = self.store.reserve_attempt(
                grant_ref,
                identity,
                _invocation=invocation,
                request_frame=request_frame,
                host_started_monotonic_ns=started_ns,
                host_deadline_monotonic_ns=deadline_ns,
            )
        except successor.ObserverEvidenceError as error:
            publication = (
                PublicationStatus.UNCERTAIN
                if error.code == "IncompleteEvidence"
                else PublicationStatus.NOT_ATTEMPTED
            )
            return self._blocked(
                error.code,
                publication=publication,
                dispatch_state=AttemptDispatchState.CONFIRMED_NOT_DISPATCHED,
            )
        except Exception:
            return self._blocked(
                "IncompleteEvidence",
                publication=PublicationStatus.UNCERTAIN,
                dispatch_state=AttemptDispatchState.CONFIRMED_NOT_DISPATCHED,
            )

        try:
            dispatch_identity = self.store.dispatch_attempt(
                reservation,
                authorization_clock=self.utc_now,
                _invocation=invocation,
            )
        except successor.ObserverEvidenceError as error:
            if not invocation.marker_started:
                return self._blocked(
                    error.code, dispatch_state=AttemptDispatchState.CONFIRMED_NOT_DISPATCHED,
                )
            return self._blocked(
                error.code, publication=PublicationStatus.UNCERTAIN,
                dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
            )
        except Exception:
            return self._blocked(
                "IncompleteEvidence",
                publication=PublicationStatus.UNCERTAIN,
                dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
            )

        if check is not None:
            check(self, grant_ref, identity, request_frame)
        checked_at: datetime | None = None
        try:
            checked_at = self.utc_now()
            successor.require_live_observer_authorization(
                self.store.authorized_session, checked_at
            )
        except successor.ObserverEvidenceError as error:
            if (
                error.code == "UnauthorizedPeer"
                and type(checked_at) is datetime
                and checked_at.tzinfo is not None
                and checked_at.utcoffset() is not None
                and checked_at.utcoffset().total_seconds() == 0
                and checked_at
                >= self.store.authorized_session.extension.approval_valid_until_utc
            ):
                try:
                    disposition = self.store.confirm_attempt_not_dispatched(
                        reservation,
                        dispatch_identity,
                        authorization_checked_at_utc=checked_at,
                    )
                except BaseException:
                    # The disposition may already be durable. Do not append a competing result.
                    return self._blocked(
                        error.code, publication=PublicationStatus.UNCERTAIN,
                        dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                    )
                return ObserverAttemptExecution(
                    attempt_outcome="BLOCKED",
                    failure_code=error.code,
                    publication_status=PublicationStatus.PUBLISHED,
                    durability_verified=True,
                    durable_receipt_identity=None,
                    observation=None,
                    dispatch_state=AttemptDispatchState.CONFIRMED_NOT_DISPATCHED,
                    durable_disposition_identity=disposition,
                )
            try:
                failure = successor.host_attempt_failure_observation(
                    self.store.authorized_session,
                    grant_ref,
                    identity,
                    code="IncompleteEvidence",
                    stage="Transport",
                    request_frame=request_frame,
                    response_frame=b"",
                )
            except BaseException:
                return self._blocked(
                    "IncompleteEvidence",
                    publication=PublicationStatus.UNCERTAIN,
                    dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                )
            finished_ns = self._read_clock(started_ns)
            invocation.finished_ns = finished_ns
            if finished_ns is None:
                return self._blocked(
                    "IncompleteEvidence", publication=PublicationStatus.UNCERTAIN,
                    dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                )
            return self._publish_failure(
                grant_ref, identity, request_frame, b"", failure,
                reservation=reservation,
                started_ns=started_ns, deadline_ns=deadline_ns,
                finished_ns=finished_ns,
            )
        except BaseException:
            try:
                failure = successor.host_attempt_failure_observation(
                    self.store.authorized_session,
                    grant_ref,
                    identity,
                    code="IncompleteEvidence",
                    stage="Transport",
                    request_frame=request_frame,
                    response_frame=b"",
                )
            except BaseException:
                return self._blocked(
                    "IncompleteEvidence",
                    publication=PublicationStatus.UNCERTAIN,
                    dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                )
            finished_ns = self._read_clock(started_ns)
            invocation.finished_ns = finished_ns
            if finished_ns is None:
                return self._blocked(
                    "IncompleteEvidence", publication=PublicationStatus.UNCERTAIN,
                    dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                )
            return self._publish_failure(
                grant_ref, identity, request_frame, b"", failure,
                reservation=reservation,
                started_ns=started_ns, deadline_ns=deadline_ns,
                finished_ns=finished_ns,
            )

        # The synchronous marker write consumes the same budget as transport.
        checked_ns = self._read_clock(started_ns)
        if checked_ns is None:
            return self._blocked(
                "IncompleteEvidence", publication=PublicationStatus.UNCERTAIN,
                dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
            )
        if checked_ns >= deadline_ns:
            try:
                disposition = self.store.confirm_attempt_not_dispatched(
                    reservation, dispatch_identity, host_checked_monotonic_ns=checked_ns,
                )
            except BaseException:
                return self._blocked(
                    "TimedOut", publication=PublicationStatus.UNCERTAIN,
                    dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                )
            return ObserverAttemptExecution(
                attempt_outcome="BLOCKED",
                failure_code="TimedOut",
                publication_status=PublicationStatus.PUBLISHED,
                durability_verified=True,
                durable_receipt_identity=None,
                observation=None,
                dispatch_state=AttemptDispatchState.CONFIRMED_NOT_DISPATCHED,
                durable_disposition_identity=disposition,
            )
        if budget_ns > deadline_ns - checked_ns:
            # The marker binds the original frame. A shorter budget would change its digest.
            return self._blocked(
                "IncompleteEvidence", publication=PublicationStatus.UNCERTAIN,
                dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
            )
        try:
            response_frame = self.transport.exchange(
                request_frame,
                deadline_ns,
                successor.RESPONSE_FRAME_MAX_BYTES,
            )
            if type(response_frame) is not bytes:
                response_frame = b""
                transport_code = "IncompleteEvidence"
                transport_stage = "Read"
            elif len(response_frame) > successor.RESPONSE_FRAME_MAX_BYTES:
                response_frame = response_frame[:successor.RESPONSE_FRAME_MAX_BYTES]
                transport_code = "ResourceLimitExceeded"
                transport_stage = "Parse"
        except successor.ObserverEvidenceError as error:
            transport_code = error.code
            transport_stage = error.stage
        except TimeoutError:
            transport_code = "TimedOut"
        except successor.ObserverTransportFailure as error:
            transport_code = error.code
            transport_stage = error.stage
            response_sha256_override = error.response_frame_sha256
            response_body_bytes_override = error.response_body_bytes
        except (ConnectionError, OSError):
            transport_code = "Disconnected"
        except Exception:
            transport_code = "InternalError"
        except BaseException:
            return self._blocked(
                "IncompleteEvidence", publication=PublicationStatus.UNCERTAIN,
                dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
            )
        finished_ns = self._read_clock(checked_ns)
        invocation.finished_ns = finished_ns
        if finished_ns is None:
            transport_code = transport_code or "IncompleteEvidence"
        elif finished_ns >= deadline_ns and transport_code is None:
            transport_code = "TimedOut"
        if transport_code is not None:
            try:
                failure = successor.host_attempt_failure_observation(
                    self.store.authorized_session,
                    grant_ref,
                    identity,
                    code=transport_code,
                    stage=transport_stage,
                    request_frame=request_frame,
                    response_frame=response_frame,
                    response_frame_sha256=response_sha256_override,
                    response_body_bytes=response_body_bytes_override,
                )
            except successor.ObserverEvidenceError as error:
                return self._blocked(
                    error.code, publication=PublicationStatus.UNCERTAIN,
                    dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                )
            if finished_ns is None:
                # Keep measured response facts in memory. V1 requires a finish to publish.
                return self._blocked(
                    failure.code, publication=PublicationStatus.UNCERTAIN,
                    observation=failure,
                    dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                )
            return self._publish_failure(
                grant_ref, identity, request_frame, response_frame, failure,
                reservation=reservation,
                started_ns=started_ns, deadline_ns=deadline_ns,
                finished_ns=finished_ns,
            )

        try:
            observation = successor.parse_observer_success_exchange(
                request_frame,
                response_frame,
                expected_identity=identity,
                authorized_session=self.store.authorized_session,
                grant_ref=grant_ref,
            )
        except successor.ObserverEvidenceError:
            try:
                failure = successor.parse_observer_failure_exchange(
                    request_frame,
                    response_frame,
                    expected_identity=identity,
                    authorized_session=self.store.authorized_session,
                    grant_ref=grant_ref,
                )
            except successor.ObserverEvidenceError as error:
                try:
                    failure = successor.host_attempt_failure_observation(
                        self.store.authorized_session,
                        grant_ref,
                        identity,
                        code=error.code,
                        stage=error.stage,
                        request_frame=request_frame,
                        response_frame=response_frame,
                    )
                except BaseException:
                    return self._blocked(
                        "IncompleteEvidence", publication=PublicationStatus.UNCERTAIN,
                        dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                    )
            except BaseException:
                try:
                    failure = successor.host_attempt_failure_observation(
                        self.store.authorized_session,
                        grant_ref,
                        identity,
                        code="IncompleteEvidence",
                        stage="Serialize",
                        request_frame=request_frame,
                        response_frame=response_frame,
                    )
                except BaseException:
                    return self._blocked(
                        "IncompleteEvidence", publication=PublicationStatus.UNCERTAIN,
                        dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                    )
            return self._publish_failure(
                grant_ref, identity, request_frame, response_frame, failure,
                reservation=reservation,
                started_ns=started_ns, deadline_ns=deadline_ns,
                finished_ns=finished_ns,
            )
        except BaseException:
            try:
                failure = successor.host_attempt_failure_observation(
                    self.store.authorized_session,
                    grant_ref,
                    identity,
                    code="IncompleteEvidence",
                    stage="Serialize",
                    request_frame=request_frame,
                    response_frame=response_frame,
                )
            except BaseException:
                return self._blocked(
                    "IncompleteEvidence", publication=PublicationStatus.UNCERTAIN,
                    dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                )
            return self._publish_failure(
                grant_ref, identity, request_frame, response_frame, failure,
                reservation=reservation,
                started_ns=started_ns, deadline_ns=deadline_ns,
                finished_ns=finished_ns,
            )

        source_binding = None
        grant = successor._authorized_grant(
            self.store.authorized_session, grant_ref
        )
        if grant.source_artifact_scope is not None:
            try:
                source_binding = self.store.store_source_artifact(
                    grant_ref,
                    request_frame,
                    response_frame,
                    identity=identity,
                    reservation=reservation,
                    fixture_identity_manifest=self.fixture_identity_manifest,
                )
            except successor.ObserverEvidenceError as error:
                failure = successor.host_attempt_failure_observation(
                    self.store.authorized_session,
                    grant_ref,
                    identity,
                    code=error.code,
                    stage=error.stage,
                    request_frame=request_frame,
                    response_frame=response_frame,
                )
                return self._publish_failure(
                    grant_ref, identity, request_frame, response_frame, failure,
                    reservation=reservation,
                    started_ns=started_ns, deadline_ns=deadline_ns,
                    finished_ns=finished_ns,
                )
            except BaseException:
                failure = successor.host_attempt_failure_observation(
                    self.store.authorized_session,
                    grant_ref,
                    identity,
                    code="IncompleteEvidence",
                    stage="Serialize",
                    request_frame=request_frame,
                    response_frame=response_frame,
                )
                return self._publish_failure(
                    grant_ref, identity, request_frame, response_frame, failure,
                    reservation=reservation,
                    started_ns=started_ns, deadline_ns=deadline_ns,
                    finished_ns=finished_ns,
                )
        try:
            durable = self.store.finish_attempt(
                grant_ref,
                identity,
                reservation=reservation,
                outcome="succeeded",
                host_finished_monotonic_ns=finished_ns,
                source_artifact_binding=source_binding,
            )
        except BaseException:
            return self._blocked(
                "IncompleteEvidence", publication=PublicationStatus.UNCERTAIN,
                observation=observation,
                dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
            )
        if source_binding is not None:
            try:
                if source_binding.artifact_kind == "membership-exchange":
                    observation = self.store.resolve_source_artifact(
                        grant_ref,
                        identity,
                        artifact_ref=source_binding.artifact_ref,
                        artifact_sha256=source_binding.artifact_sha256,
                        fixture_identity_manifest=self.fixture_identity_manifest,
                    )
                elif source_binding.artifact_kind == "terminal-add-scan":
                    observation = self.store.resolve_terminal_source_artifact(
                        grant_ref,
                        identity.attempt_id,
                        fixture_identity_manifest=self.fixture_identity_manifest,
                    )
                else:
                    raise successor.ObserverEvidenceError(
                        "UnsupportedVersion", "Read"
                    )
            except BaseException as error:
                failure_code = (
                    error.code
                    if isinstance(error, successor.ObserverEvidenceError)
                    else "IncompleteEvidence"
                )
                return ObserverAttemptExecution(
                    attempt_outcome="BLOCKED",
                    failure_code=failure_code,
                    publication_status=PublicationStatus.PUBLISHED,
                    durability_verified=True,
                    durable_receipt_identity=durable,
                    observation=None,
                    dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
                )
        return ObserverAttemptExecution(
            attempt_outcome="OBSERVED",
            failure_code=None,
            publication_status=PublicationStatus.PUBLISHED,
            durability_verified=True,
            durable_receipt_identity=durable,
            observation=observation,
            dispatch_state=AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
        )


class ObserverCandidateExecutor:
    """Resolve one authorized source attempt before publishing its C5 oracle result."""

    def __init__(
        self,
        authorized_session: successor.ObserverAuthorizedSession,
        store: ObserverEvidenceStore | None,
    ) -> None:
        if (
            type(authorized_session) is not successor.ObserverAuthorizedSession
            or authorized_session._seal is not successor._OBSERVER_AUTHORIZATION_SEAL
            or (store is not None and type(store) is not ObserverEvidenceStore)
        ):
            raise successor.ObserverEvidenceError("UnauthorizedPeer", "AuthenticatePeer")
        self.authorized_session = authorized_session
        self.store = store

    @staticmethod
    def _unpublished(
        oracle: successor.C5OracleOutcome,
        status: str,
    ) -> ObserverCandidatePublication:
        return ObserverCandidatePublication(
            oracle_outcome=oracle.outcome,
            oracle_reason=oracle.reason,
            durable_candidate_outcome=None,
            publication_status=status,
            durability_verified=False,
            durable_receipt_identity=None,
        )

    def execute(
            self,
            grant_ref: str,
            identity: successor.ObserverWireIdentity,
            observation: object,
            *,
            terminal: object,
            fixture_baseline: object,
            fixture_identity_manifest: object,
            admission_window: object,
            host_sources: tuple[ObserverHostSourceInput, ...] | None = None,
        ) -> ObserverCandidatePublication:
            """Resolve each authorized source before publishing the C5 candidate."""
            oracle = successor.evaluate_c5_membership(
                observation,
                authorized_session=self.authorized_session,
                terminal=terminal,
                fixture_baseline=fixture_baseline,
                fixture_identity_manifest=fixture_identity_manifest,
                admission_window=admission_window,
            )
            store = self.store
            if store is None:
                return self._unpublished(oracle, PublicationStatus.FAILED)
            expected = self.authorized_session.extension
            actual = store.authorized_session.extension
            if (
                actual.session_id != expected.session_id
                or actual.session_authorization_sha256
                != expected.session_authorization_sha256
                or actual.extension_sha256 != expected.extension_sha256
                or actual.owner_approval_sha256 != expected.owner_approval_sha256
                or actual.observer_approval_sha256 != expected.observer_approval_sha256
            ):
                return self._unpublished(oracle, PublicationStatus.FAILED)

            source_ref = oracle.source_artifact_ref
            source_sha256 = oracle.source_artifact_sha256
            if (
                type(source_ref) is not str
                or _OPAQUE_REF.fullmatch(source_ref) is None
                or type(source_sha256) is not str
                or successor._HEX64.fullmatch(source_sha256) is None
            ):
                return self._unpublished(oracle, PublicationStatus.FAILED)
            expected_kinds = {
                "fixture-identity-manifest", "fixture-baseline", "admission-window"
            }
            if (
                type(host_sources) is not tuple
                or len(host_sources) != len(expected_kinds)
                or any(type(source) is not ObserverHostSourceInput for source in host_sources)
                or {source.source_kind for source in host_sources} != expected_kinds
            ):
                return self._unpublished(oracle, PublicationStatus.FAILED)
            try:
                resolved = store.resolve_source_artifact(
                    grant_ref,
                    identity,
                    artifact_ref=source_ref,
                    artifact_sha256=source_sha256,
                    fixture_identity_manifest=fixture_identity_manifest,
                )
                if (
                    type(observation) is not successor.ObserverMembershipObservation
                    or resolved != observation
                    or type(terminal) is not successor.C5TerminalAddScanObservation
                    or terminal._seal is not successor._C5_SOURCE_SEAL
                ):
                    return self._unpublished(oracle, PublicationStatus.FAILED)
                resolved_terminal = store.resolve_terminal_source_artifact(
                    terminal.grant_ref,
                    terminal.observer_attempt_id,
                    fixture_identity_manifest=fixture_identity_manifest,
                )
            except Exception:
                return self._unpublished(oracle, PublicationStatus.FAILED)
            if resolved_terminal != terminal:
                return self._unpublished(oracle, PublicationStatus.FAILED)

            source_by_kind = {source.source_kind: source for source in host_sources}
            resolved_host: dict[str, object] = {}
            persisted_bindings: dict[str, ObserverHostSourceArtifactBinding] = {}
            persistence_started = False
            try:
                for source_kind in (
                    "fixture-identity-manifest", "fixture-baseline", "admission-window"
                ):
                    persistence_started = True
                    binding, source_observation = store.store_host_source_artifact(
                        grant_ref,
                        identity,
                        source_by_kind[source_kind],
                        terminal=resolved_terminal,
                    )
                    resolved_host[source_kind] = source_observation
                    persisted_bindings[source_kind] = binding
            except Exception:
                return self._unpublished(
                    oracle,
                    PublicationStatus.UNCERTAIN
                    if persistence_started else PublicationStatus.FAILED,
                )

            supplied_host = {
                "fixture-identity-manifest": fixture_identity_manifest,
                "fixture-baseline": fixture_baseline,
                "admission-window": admission_window,
            }
            for source_kind, source_observation in resolved_host.items():
                supplied = supplied_host[source_kind]
                if type(supplied) is not type(source_observation):
                    return self._unpublished(oracle, PublicationStatus.FAILED)
                if replace(
                    supplied,
                    source_ref=source_observation.source_ref,
                    source_sha256=source_observation.source_sha256,
                ) != source_observation:
                    return self._unpublished(oracle, PublicationStatus.FAILED)

            durable_oracle = successor.evaluate_c5_membership(
                resolved,
                authorized_session=self.authorized_session,
                terminal=resolved_terminal,
                fixture_baseline=resolved_host["fixture-baseline"],
                fixture_identity_manifest=resolved_host["fixture-identity-manifest"],
                admission_window=resolved_host["admission-window"],
            )
            stable_fields = (
                "outcome", "reason", "identity", "session_id",
                "session_authorization_sha256", "extension_sha256",
                "owner_approval_sha256", "observer_approval_sha256", "grant_ref",
                "operation_id", "fixture_manifest_sha256",
                "fixture_identity_manifest_sha256", "oracle_contract_sha256",
                "request_sha256", "response_sha256",
                "fixture_identity_source_sha256", "fixture_baseline_source_sha256",
                "terminal_grant_ref", "terminal_attempt_id",
                "terminal_request_sha256", "terminal_record_sha256",
                "terminal_source_sha256", "host_window_source_sha256",
                "source_artifact_ref", "source_artifact_sha256",
            )
            if any(
                getattr(durable_oracle, name) != getattr(oracle, name)
                for name in stable_fields
            ):
                return self._unpublished(oracle, PublicationStatus.FAILED)
            try:
                return store.publish_candidate(
                    grant_ref,
                    identity,
                    durable_oracle,
                    host_source_artifact_bindings=(
                        persisted_bindings["fixture-identity-manifest"],
                        persisted_bindings["fixture-baseline"],
                        persisted_bindings["admission-window"],
                    ),
                )
            except Exception:
                return self._unpublished(oracle, PublicationStatus.UNCERTAIN)
