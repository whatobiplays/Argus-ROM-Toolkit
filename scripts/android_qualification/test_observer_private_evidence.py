"""Tests for append-only inactive ObserverV1 private evidence."""

from __future__ import annotations

import tempfile
import unittest
import hashlib
import re
import json
import struct
import os
import traceback
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from unittest import mock

from scripts.android_qualification import admission
from scripts.android_qualification import _evidence_storage as evidence_storage
from scripts.android_qualification import _observer_private_evidence as private
from scripts.android_qualification import _observer_successor as successor
from scripts.android_qualification import evidence
from scripts.android_qualification.test_observer_successor import (
    make_c5_prerequisites,
    make_authorized_session,
)


def _frame(document: object) -> bytes:
    body = json.dumps(document, separators=(",", ":")).encode("utf-8")
    return struct.pack(">I", len(body)) + body


def _membership_exchange(
    identity: successor.ObserverWireIdentity,
    *,
    prior_game_ids: tuple[str, ...] = (),
    prior_lookups: tuple[dict[str, object], ...] = (),
) -> tuple[bytes, bytes]:
    game_id = "a" * 32
    identity_tuple = {
        "platformId": "NintendoNes",
        "contentType": "CartridgeImage",
        "schemeId": "sha256-v1",
        "revision": 1,
        "digest": "b" * 64,
    }
    request = _frame({
        "protocol_id": successor.PROTOCOL_ID,
        "protocol_version": 1,
        "request_id": identity.request_id,
        "connection_id": identity.connection_id,
        "attempt_id": identity.attempt_id,
        "remaining_budget_ms": 90_000,
        "operation": {
            "kind": "AllActiveLibraryMembership",
            "prior_game_ids": list(prior_game_ids),
        },
    })
    response = _frame({
        "protocol_id": successor.PROTOCOL_ID,
        "protocol_version": 1,
        "request_id": identity.request_id,
        "connection_id": identity.connection_id,
        "attempt_id": identity.attempt_id,
        "outcome": {
            "kind": "CompleteSuccess",
            "result": {
                "query": "AllActiveDisplayTitleAscendingV1",
                "pageSize": 128,
                "pageCount": 1,
                "identityMembershipRevision": 7,
                "identityViewContractVersion": 2,
                "queryContractVersion": 1,
                "gameIds": [game_id],
                "memberIdentityBindings": [{
                    "requestedGameId": game_id,
                    "result": {
                        "kind": "Found", "gameId": game_id,
                        "lifecycle": "Active", "contentIdentities": [identity_tuple],
                    },
                }],
                "priorLookups": list(prior_lookups),
            },
        },
        "observer_started_elapsed_realtime_ms": 100,
        "observer_finished_elapsed_realtime_ms": 200,
    })
    return request, response


def _terminal_add_scan_exchange(
    identity: successor.ObserverWireIdentity,
    job_run_id: str,
) -> tuple[bytes, bytes]:
    root_id = "9" * 32
    scan_run_id = "6" * 32
    root = {
        "libraryRootId": root_id,
        "displayName": "Approved fixture root",
        "safeLocationDisplay": "Fixture directory",
    }
    request = _frame({
        "protocol_id": successor.PROTOCOL_ID,
        "protocol_version": 1,
        "request_id": identity.request_id,
        "connection_id": identity.connection_id,
        "attempt_id": identity.attempt_id,
        "remaining_budget_ms": 50,
        "operation": {"kind": "GetJob", "job_run_id": job_run_id},
    })
    response = _frame({
        "protocol_id": successor.PROTOCOL_ID,
        "protocol_version": 1,
        "request_id": identity.request_id,
        "connection_id": identity.connection_id,
        "attempt_id": identity.attempt_id,
        "outcome": {
            "kind": "CompleteSuccess",
            "result": {
                "job": {
                    "jobRunId": job_run_id,
                    "operationType": "library_scan",
                    "state": "completed",
                    "phase": "complete",
                    "completedUnits": 1,
                    "totalUnits": 1,
                    "statusKey": "status.complete",
                    "createdAtMs": 1,
                    "queuedAtMs": 1,
                    "startedAtMs": 2,
                    "terminalAtMs": 3,
                    "cancellationRequested": False,
                    "controls": {"canCancel": False, "canRetry": False},
                    "boundedTerminalFailure": None,
                },
                "operationDetail": {
                    "kind": "LibraryScan",
                    "detail": {
                        "requestedRoots": [root],
                        "admittedRoots": [root],
                        "exclusions": [],
                        "scanRuns": [{
                            "scanRunId": scan_run_id,
                            "jobRunId": job_run_id,
                            "libraryRootId": root_id,
                            "displayName": "Approved fixture root",
                            "safeLocationDisplay": "Fixture directory",
                            "status": "complete",
                            "startedAtMs": 2,
                            "completedAtMs": 3,
                            "failureReason": None,
                        }],
                        "progress": {
                            "phase": "complete",
                            "completedUnits": 1,
                            "totalUnits": 1,
                            "statusKey": "status.complete",
                            "rootsRequested": 1,
                            "rootsAdmitted": 1,
                            "rootsTerminal": 1,
                            "entriesObserved": 1,
                            "entriesCommitted": 1,
                            "issueCount": 0,
                        },
                        "retrySourceJobRunId": None,
                        "retrySuccessorJobRunId": None,
                    },
                },
            },
        },
        "observer_started_elapsed_realtime_ms": 100,
        "observer_finished_elapsed_realtime_ms": 150,
    })
    return request, response


class _StaticObserverTransport:
    def __init__(self, response_frame: bytes | None = None, failure=None) -> None:
        self.response_frame = response_frame
        self.failure = failure
        self.calls = 0
        self.request_frame: bytes | None = None
        self.deadline_ns: int | None = None
        self.maximum_response_bytes: int | None = None

    def exchange(
        self,
        request_frame: bytes,
        deadline_monotonic_ns: int,
        maximum_response_bytes: int,
    ) -> bytes:
        self.calls += 1
        self.request_frame = request_frame
        self.deadline_ns = deadline_monotonic_ns
        self.maximum_response_bytes = maximum_response_bytes
        if self.failure is not None:
            raise self.failure
        assert self.response_frame is not None
        return self.response_frame


def admitted_observer(root, session, spec, now, *, legacy_pin=False):
    """Bind synthetic extension and fixture documents to the admitted Library plan."""
    from .test_observer_successor import _fixture_identity_fields

    template = make_authorized_session(root / "template", include_c5_terminal=True)
    auth = session.authorization
    extension = json.loads(template.extension_bytes)
    extension.update(session_id=spec.session_id, session_authorization_sha256=auth.canonical_sha256)
    fields = _fixture_identity_fields(auth)
    from ._library_interaction_executor import C5_BACKEND_ORACLE_SHA256
    fields["oracle_contract_sha256"] = (
        admission._library_interaction_oracle_digest(auth) if legacy_pin else C5_BACKEND_ORACLE_SHA256
    )
    digest = hashlib.sha256(successor.canonical_c5_source_bytes(fields)).hexdigest()
    for grant in extension["attempt_grants"]:
        grant.update(
            oracle_contract_sha256=fields["oracle_contract_sha256"],
            fixture_identity_manifest_sha256=digest,
        )
    encoded = private._canonical(extension)
    approval = json.loads(template.extension_approval_bytes)
    approval.update(
        session_authorization_sha256=auth.canonical_sha256,
        owner_approval_sha256=session.approval._source_bytes_sha256,
        extension_sha256=hashlib.sha256(encoded).hexdigest(),
    )
    authorized = successor._validate_observer_authorization_extension_bytes(
        auth, session.approval, spec.session_id, encoded, private._canonical(approval), now=now,
    )
    manifest = successor.parse_c5_fixture_identity_source(
        successor.canonical_c5_source_bytes({
            **fields,
            "record_type": "argus.observer.c5-fixture-identity-manifest",
            "record_version": successor.C5_FIXTURE_IDENTITY_MANIFEST_VERSION,
            "session_id": spec.session_id,
            "session_authorization_sha256": auth.canonical_sha256,
            "authorization_extension_sha256": authorized.extension.extension_sha256,
            "owner_approval_sha256": authorized.extension.owner_approval_sha256,
            "fixture_identity_manifest_sha256": digest,
            "verifier_identity": "fixture-verifier",
            "verifier_version": "1.0.0",
        }),
        authorized_session=authorized, grant_ref=extension["attempt_grants"][0]["grant_ref"],
    )
    # The private store pins the approved target directly. The UI journal uses its alias.
    private_spec = replace(spec, environment=replace(spec.environment, target_ref=auth.target_ref))
    store = private.ObserverEvidenceStore(root / "evidence", authorized, private_spec)

    class Replies:
        def __init__(self):
            self.calls = []

        def exchange(self, frame, deadline_ns, maximum_bytes):
            self.calls.append((frame, deadline_ns))
            request = json.loads(frame[4:])
            identity = successor.ObserverWireIdentity(
                request["request_id"], request["connection_id"], request["attempt_id"],
            )
            if request["operation"]["kind"] == "GetJob":
                return _terminal_add_scan_exchange(identity, "8" * 32)[1]
            return _membership_exchange(identity)[1]

    return private.ObserverAttemptExecutor(
        store, Replies(), fixture_identity_manifest=manifest, utc_now=lambda: now,
    ), private_spec


class ObserverPrivateEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name) / "private"
        self.fixture = make_authorized_session(
            Path(self.temporary_directory.name) / "auth",
            include_c5_terminal=True,
            opaque_operation_ids=True,
        )
        self.authorized_session = self.fixture.authorized_session
        self.authorization_time = self.fixture.authorization.issued_at + timedelta(seconds=2)
        self._stores: list[private.ObserverEvidenceStore] = []
        self.identity = successor.ObserverWireIdentity(
            request_id="1" * 32,
            connection_id="2" * 32,
            attempt_id="3" * 32,
        )

    def tearDown(self) -> None:
        for store in self._stores:
            store.close()
        self.temporary_directory.cleanup()

    def _begin_attempt(
        self,
        store: private.ObserverEvidenceStore,
        grant_ref: str,
        identity: successor.ObserverWireIdentity,
        *,
        started_ns: int = 100,
        deadline_ns: int = 90_000_000_100,
        request_frame: bytes | None = None,
        authorization_clock=None,
    ) -> tuple[private.ObserverAttemptReservation, private.DurableReceiptIdentity]:
        if store not in self._stores:
            self._stores.append(store)
        if request_frame is None:
            request_frame, _response_frame = _membership_exchange(identity)
        reservation = store.reserve_attempt(
            grant_ref,
            identity,
            request_frame=request_frame,
            host_started_monotonic_ns=started_ns,
            host_deadline_monotonic_ns=deadline_ns,
        )
        return reservation, store.dispatch_attempt(
            reservation,
            authorization_clock=(
                (lambda: self.authorization_time)
                if authorization_clock is None else authorization_clock
            ),
        )

    def test_timeout_receipt_preserves_exact_and_late_finish(self):
        request, response = _membership_exchange(self.identity)
        deadline = 100 + 90_000_000_000
        for offset, failure in ((0, TimeoutError()), (50, TimeoutError()), (1, None)):
            with self.subTest(offset=offset):
                store = self._open_store(self.root / str(offset))
                clock = [100]
                transport = _StaticObserverTransport(response, failure)
                exchange = transport.exchange

                def finish(*args):
                    clock[0] = deadline + offset
                    return exchange(*args)

                transport.exchange = finish
                executor = private.ObserverAttemptExecutor(
                    store, transport, fixture_identity_manifest=self._fixture_identity_manifest(),
                    monotonic_ns=lambda: clock[0], utc_now=lambda: self.authorization_time,
                )
                grant = self.authorized_session.extension.attempt_grants[0]
                result = executor.execute(grant.grant_ref, self.identity, request)
                reopened = self._open_store(store.root)
                records, anchor = reopened._verify_locked()
                receipt = records[-1]["payload"]
                actual = (result.failure_code, result.publication_status,
                          receipt.get("failure_code"), receipt.get("host_finished_monotonic_ns"))
                self.assertEqual(actual, ("TimedOut", private.PublicationStatus.PUBLISHED,
                                          "TimedOut", deadline + offset))
                self.assertEqual(transport.calls, 1)
                self.assertEqual(result.attempt_outcome, "BLOCKED")
                self.assertTrue(result.durability_verified)
                self.assertEqual(receipt["record_version"], 1)
                self.assertEqual(result.durable_receipt_identity.record_sha256, anchor["head_sha256"])
                self.assertEqual(reopened.snapshot().source_artifact_refs, ())

    def test_bound_budget_must_fit_at_reservation_and_before_exchange(self):
        request, response = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(response)
        store, executor, grant = self._attempt_executor(transport, times=(100, 89_999_500_100))
        with self.assertRaises(successor.ObserverEvidenceError):
            self._begin_attempt(store, grant.grant_ref, self.identity, deadline_ns=100_000_100)
        self.assertEqual(store.snapshot().record_count, 0)
        result = executor.execute(grant.grant_ref, self.identity, request)
        self.assertEqual(transport.calls, 0)
        self.assertEqual(result.failure_code, "IncompleteEvidence")
        self.assertEqual(result.dispatch_state, private.AttemptDispatchState.DISPATCHED_OR_UNCERTAIN)
        self.assertIsNone(result.durable_disposition_identity)
        reopened = self._open_store(store.root)
        self.assertEqual(reopened.snapshot().dispatched_attempt_count, 1)
        self.assertEqual(reopened.snapshot().completed_attempt_count, 0)

    def test_budget_expires_during_dispatch_marker(self):
        request, response = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(response)
        store, executor, grant = self._attempt_executor(transport)
        clock = [100]
        executor.monotonic_ns = lambda: clock[0]
        append = store._append_locked

        def expire(kind, payload, **kwargs):
            durable = append(kind, payload, **kwargs)
            if kind == "argus.observer.attempt-dispatch":
                clock[0] = payload["host_deadline_monotonic_ns"]
            return durable

        with mock.patch.object(store, "_append_locked", side_effect=expire):
            result = executor.execute(grant.grant_ref, self.identity, request)
        reopened = self._open_store(store.root)
        snapshot = reopened.snapshot()
        records, anchor = reopened._verify_locked()
        disposition = records[-1]["payload"]
        self.assertEqual(transport.calls, 0, (
            result.failure_code, result.publication_status, snapshot.dispatched_attempt_count,
            disposition["record_type"], disposition.get("failure_code"),
        ))
        self.assertEqual(result.failure_code, "TimedOut")
        self.assertEqual(result.dispatch_state, private.AttemptDispatchState.CONFIRMED_NOT_DISPATCHED)
        self.assertTrue(result.durability_verified)
        self.assertIsNone(result.durable_receipt_identity)
        self.assertEqual(result.durable_disposition_identity.record_version, 2)
        self.assertEqual(result.durable_disposition_identity.record_sha256, anchor["head_sha256"])
        self.assertEqual(snapshot.dispatched_attempt_count, 0)
        self.assertEqual(snapshot.record_count, 2)
        self.assertEqual(disposition["record_version"], 2)
        self.assertEqual(disposition["host_checked_monotonic_ns"], clock[0])
        self.assertEqual(disposition["host_deadline_monotonic_ns"], clock[0])
        self.assertEqual(disposition["reason"], "MONOTONIC_DEADLINE_EXPIRED")
        self.assertEqual(disposition["transport_call_count"], 0)
        self.assertNotIn("authorization_status", disposition)

        self.assertEqual(result.attempt_outcome, "BLOCKED")
        self.assertEqual(result.publication_status, private.PublicationStatus.PUBLISHED)
        for patch in (
            {"record_version": 1}, {"record_version": 3}, {"record_version": 2.0},
            {"authorization_status": "EXPIRED"}, {"reason": "EXPIRED"},
            {"transport_call_count": False}, {"transport_call_count": 1},
            {"host_checked_monotonic_ns": clock[0] - 1},
            {"host_checked_monotonic_ns": 2**64}, {"host_checked_monotonic_ns": True},
            {"host_deadline_monotonic_ns": clock[0] - 1},
            {"host_deadline_monotonic_ns": float(clock[0])},
            {"dispatch_record_sha256": "0" * 64}, {"request_id": "9" * 32},
            {"session_id": "foreign"}, {"authorization_extension_sha256": "0" * 64},
        ):
            with self.subTest(patch=patch), self.assertRaises(successor.ObserverEvidenceError):
                reopened._verify_event_history([
                    records[0], dict(records[1], payload={**disposition, **patch}),
                ])
        with self.assertRaises(successor.ObserverEvidenceError):
            reopened._verify_event_history(records + [records[-1]])
        with self.assertRaises(successor.ObserverEvidenceError):
            reopened._verify_event_history([
                dict(records[0], payload=dict(records[0]["payload"], record_version=2)),
            ])
        second = self.authorized_session.extension.attempt_grants[1]
        for field in ("request_id", "connection_id", "attempt_id", None):
            if field is None:
                identity = successor.ObserverWireIdentity("4" * 32, "5" * 32, "6" * 32)
                target, frame = grant, _membership_exchange(identity)[0]
            else:
                identity = self._wire_collision(field)
                target = second
                frame = _terminal_add_scan_exchange(identity, second.authorized_job_run_id)[0]
            with self.subTest(field=field), self.assertRaises(successor.ObserverEvidenceError):
                reopened.reserve_attempt(
                    target.grant_ref, identity, request_frame=frame,
                    host_started_monotonic_ns=200, host_deadline_monotonic_ns=90_000_000_200,
                )
        self.assertEqual(reopened.snapshot(), snapshot)

    def test_deadline_disposition_requires_owner_and_exact_marker(self):
        store = self._open_store(self.root)
        grant = self.authorized_session.extension.attempt_grants[0].grant_ref
        owner, marker = self._begin_attempt(store, grant, self.identity)
        deadline = owner.host_deadline_monotonic_ns
        before = store.snapshot()
        for reservation, dispatch, sample in (
            (replace(owner), marker, deadline),
            (owner, replace(marker, sequence=1), deadline),
            (owner, replace(marker, expected_head_sha256="0" * 64), deadline),
            (owner, replace(marker, record_version=2), deadline),
            (owner, marker, deadline - 1), (owner, marker, 2**64), (owner, marker, None),
        ):
            with self.assertRaises(successor.ObserverEvidenceError):
                store.confirm_attempt_not_dispatched(
                    reservation, dispatch, host_checked_monotonic_ns=sample,
                )
        with self.assertRaises(successor.ObserverEvidenceError):
            store.finish_attempt(grant, self.identity, reservation=owner,
                                 outcome="succeeded", host_finished_monotonic_ns=deadline)
        self.assertEqual(store.snapshot(), before)
        store.confirm_attempt_not_dispatched(owner, marker, host_checked_monotonic_ns=deadline + 7)
        reopened = self._open_store(store.root)
        records, _ = reopened._verify_locked()
        self.assertEqual(records[-1]["payload"]["host_checked_monotonic_ns"], deadline + 7)
        self.assertEqual(reopened.snapshot().dispatched_attempt_count, 0)

    def test_deadline_disposition_publication_interruption(self):
        request, response = _membership_exchange(self.identity)
        grant = self.authorized_session.extension.attempt_grants[0].grant_ref
        for fault in ("before_write", "observer_after_record_sync_before_head",
                      "observer_after_head_sync"):
            with self.subTest(fault=fault):
                store = self._open_store(self.root / fault)
                transport = _StaticObserverTransport(response)
                executor = private.ObserverAttemptExecutor(
                    store, transport, fixture_identity_manifest=self._fixture_identity_manifest(),
                    monotonic_ns=iter((100, 90_000_000_101)).__next__,
                    utc_now=lambda: self.authorization_time,
                )
                append = store._append_locked

                def interrupt(stage):
                    if stage == fault:
                        raise OSError("interrupted disposition publication")

                def publish(kind, payload, **kwargs):
                    if kind != "argus.observer.attempt-not-dispatched":
                        return append(kind, payload, **kwargs)
                    interrupt("before_write")
                    with mock.patch.object(evidence_storage, "_transition", side_effect=interrupt):
                        return append(kind, payload, **kwargs)

                with mock.patch.object(store, "_append_locked", side_effect=publish):
                    result = executor.execute(grant, self.identity, request)
                self.assertEqual(transport.calls, 0)
                self.assertEqual(result.failure_code, "TimedOut")
                self.assertEqual(result.publication_status, private.PublicationStatus.UNCERTAIN)
                self.assertEqual(result.dispatch_state,
                                 private.AttemptDispatchState.DISPATCHED_OR_UNCERTAIN)
                self.assertFalse(result.durability_verified)
                self.assertIsNone(result.durable_disposition_identity)
                self.assertIsNone(result.durable_receipt_identity)
                if fault == "observer_after_record_sync_before_head":
                    with self.assertRaises(successor.ObserverEvidenceError):
                        self._open_store(store.root)
                    continue
                reopened = self._open_store(store.root)
                snapshot = reopened.snapshot()
                self.assertEqual(snapshot.completed_attempt_count, int(fault != "before_write"))
                self.assertEqual(snapshot.dispatched_attempt_count, int(fault == "before_write"))
                with self.assertRaises(successor.ObserverEvidenceError):
                    reopened.reserve_attempt(
                        grant, self.identity, request_frame=request,
                        host_started_monotonic_ns=200, host_deadline_monotonic_ns=90_000_000_200,
                    )

    def test_invalid_monotonic_samples_cannot_prove_dispatch_or_finish(self):
        request, response = _membership_exchange(self.identity)
        grant = self.authorized_session.extension.attempt_grants[0].grant_ref
        for samples in ((100,), (100, True), (100, 99), (100, 2**64),
                        (100, 100), (100, 100, 99), (100, 100, 2**64)):
            with self.subTest(samples=samples):
                store = self._open_store(self.root / str(samples))
                transport = _StaticObserverTransport(response)
                executor = private.ObserverAttemptExecutor(
                    store, transport, fixture_identity_manifest=self._fixture_identity_manifest(),
                    monotonic_ns=iter(samples).__next__, utc_now=lambda: self.authorization_time,
                )
                result = executor.execute(grant, self.identity, request)
                self.assertEqual(transport.calls, int(samples[:2] == (100, 100)))
                if transport.calls:
                    self.assertEqual(result.observation.response_body_bytes, len(response) - 4)
                    self.assertEqual(result.observation.response_sha256, hashlib.sha256(response).hexdigest())
                self.assertEqual(result.failure_code, "IncompleteEvidence")
                self.assertFalse(result.durability_verified)
                self.assertEqual(result.dispatch_state,
                                 private.AttemptDispatchState.DISPATCHED_OR_UNCERTAIN)
                snapshot = self._open_store(store.root).snapshot()
                self.assertEqual(snapshot.dispatched_attempt_count, 1)
                self.assertEqual(snapshot.completed_attempt_count, 0)

    def test_expiry_during_dispatch_publication_is_durable_non_dispatch(self) -> None:
        store = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        self._stores.append(store)
        grant = self.authorized_session.extension.attempt_grants[0]
        request_frame, response_frame = _membership_exchange(self.identity)
        now = [self.authorization_time]
        original_append = store._append_locked

        def expire_after_dispatch(record_type, payload, **kwargs):
            durable = original_append(record_type, payload, **kwargs)
            if record_type == "argus.observer.attempt-dispatch":
                now[0] = self.authorized_session.extension.approval_valid_until_utc + timedelta(
                    seconds=1
                )
            return durable

        store._append_locked = expire_after_dispatch
        transport = _StaticObserverTransport(response_frame)
        execution = private.ObserverAttemptExecutor(
            store,
            transport,
            fixture_identity_manifest=self._fixture_identity_manifest(),
            monotonic_ns=lambda: 100 if now[0] == self.authorization_time else 90_000_000_101,
            utc_now=lambda: now[0],
        ).execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(transport.calls, 0)
        self.assertEqual(
            execution.dispatch_state,
            private.AttemptDispatchState.CONFIRMED_NOT_DISPATCHED,
        )
        self.assertEqual(
            execution.publication_status, private.PublicationStatus.PUBLISHED
        )
        self.assertTrue(execution.durability_verified)
        self.assertIsNone(execution.durable_receipt_identity)
        self.assertEqual(
            execution.durable_disposition_identity.record_type,
            "argus.observer.attempt-not-dispatched",
        )
        self.assertEqual(execution.durable_disposition_identity.record_version, 1)
        disposition = store._verify_locked()[0][-1]["payload"]
        self.assertEqual(disposition["authorization_status"], "EXPIRED")
        self.assertNotIn("host_checked_monotonic_ns", disposition)
        snapshot = store.snapshot()
        self.assertEqual(snapshot.dispatched_attempt_count, 0)
        self.assertEqual(snapshot.completed_attempt_count, 1)

        store.close()
        reopened = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        self._stores.append(reopened)
        self.assertEqual(reopened.snapshot().dispatched_attempt_count, 0)
        retry_identity = replace(self.identity, attempt_id="7" * 32)
        with self.assertRaises(successor.ObserverEvidenceError):
            reopened.reserve_attempt(
                grant.grant_ref,
                retry_identity,
                request_frame=_membership_exchange(retry_identity)[0],
                host_started_monotonic_ns=200,
                host_deadline_monotonic_ns=90_000_000_200,
            )

    def test_uncertain_nondispatch_publication_keeps_conservative_attempt(self) -> None:
        store = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        self._stores.append(store)
        grant = self.authorized_session.extension.attempt_grants[0]
        request_frame, response_frame = _membership_exchange(self.identity)
        now = [self.authorization_time]
        monotonic_values = iter((100, 150))
        original_append = store._append_locked

        def fail_nondispatch(record_type, payload, **kwargs):
            if record_type == "argus.observer.attempt-not-dispatched":
                now[0] = self.authorized_session.extension.approval_valid_until_utc + timedelta(
                    seconds=1
                )
                raise successor.ObserverEvidenceError(
                    "IncompleteEvidence", "Serialize"
                )
            durable = original_append(record_type, payload, **kwargs)
            if record_type == "argus.observer.attempt-dispatch":
                now[0] = self.authorized_session.extension.approval_valid_until_utc + timedelta(
                    seconds=1
                )
            return durable

        store._append_locked = fail_nondispatch
        transport = _StaticObserverTransport(response_frame)
        execution = private.ObserverAttemptExecutor(
            store,
            transport,
            fixture_identity_manifest=self._fixture_identity_manifest(),
            monotonic_ns=lambda: next(monotonic_values),
            utc_now=lambda: now[0],
        ).execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(transport.calls, 0)
        self.assertEqual(
            execution.dispatch_state,
            private.AttemptDispatchState.DISPATCHED_OR_UNCERTAIN,
        )
        self.assertEqual(execution.failure_code, "UnauthorizedPeer")
        self.assertEqual(execution.publication_status, private.PublicationStatus.UNCERTAIN)
        self.assertFalse(execution.durability_verified)
        self.assertIsNone(execution.durable_receipt_identity)
        self.assertIsNone(execution.durable_disposition_identity)
        snapshot = self._open_store(store.root).snapshot()
        self.assertEqual(snapshot.dispatched_attempt_count, 1)
        self.assertEqual(snapshot.completed_attempt_count, 0)

    def _prepare_candidate_inputs(
        self,
        root: Path | None = None,
        *,
        intervening_operation_id: str | None = None,
        include_intervening_result: bool = True,
        intervening_result_outcome=evidence.AssertionOutcome.PASSED,
        terminal_observation_offset_ns: int = 0,
        baseline_offset_seconds: int = 0,
        admission_window_overrides: dict | None = None,
        omit_operation_id: str | None = None,
    ):
        store = private.ObserverEvidenceStore(
            self.root if root is None else root,
            self.authorized_session,
            self.fixture.session_spec,
        )
        self._stores.append(store)
        membership_grant = next(
            grant for grant in self.authorized_session.extension.attempt_grants
            if grant.observer_operation == "AllActiveLibraryMembership"
        )
        terminal_grant = next(
            grant for grant in self.authorized_session.extension.attempt_grants
            if grant.source_artifact_scope == "C5TerminalAddScanV1"
        )
        operations = self.authorized_session.authorization.operations
        operation_for = lambda observation: next(
            item.operation_id for item in operations
            if dict(item.arguments).get("observation") == observation
        )
        identity_operation_id = operation_for("scan_admission")
        baseline_operation_id = operation_for("terminal_scan")
        admission_operation_id = operation_for("library_return")

        identity_groups = [{
            "group_index": 0,
            "identities": [[
                "NintendoNes", "CartridgeImage", "sha256-v1", 1, "b" * 64
            ]],
        }]
        relationship_facts = [{
            "group_index": 0,
            "basis": "ExactContentIdentity",
            "revision": 1,
            "evidence_sha256": "c" * 64,
        }]
        fixture_privacy_values = {
            "display_names": ["Approved fixture root"],
            "location_display_values": ["Fixture directory"],
            "bounded_context_values": [],
        }
        fixture_set_sha256 = "d" * 64
        fixture_byte_inventory_sha256 = "e" * 64
        digest_document = {
            "fixture_manifest_sha256": (
                self.authorized_session.authorization.fixture_manifest_sha256
            ),
            "fixture_set_sha256": fixture_set_sha256,
            "fixture_byte_inventory_sha256": fixture_byte_inventory_sha256,
            "oracle_contract_sha256": membership_grant.oracle_contract_sha256,
            "canonicalization_id": successor.C5_IDENTITY_CANONICALIZATION_V1,
            "identity_scheme_revision": 1,
            "relationship_facts": relationship_facts,
            "identity_groups": identity_groups,
            "fixture_privacy_values": fixture_privacy_values,
        }
        identity_digest = hashlib.sha256(
            successor.canonical_c5_source_bytes(digest_document)
        ).hexdigest()
        if identity_digest != membership_grant.fixture_identity_manifest_sha256:
            raise AssertionError("fixture identity manifest digest does not match its grant")
        identity_document = {
            "record_type": "argus.observer.c5-fixture-identity-manifest",
            "record_version": successor.C5_FIXTURE_IDENTITY_MANIFEST_VERSION,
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
            "fixture_manifest_sha256": (
                self.authorized_session.authorization.fixture_manifest_sha256
            ),
            "fixture_set_sha256": fixture_set_sha256,
            "fixture_byte_inventory_sha256": fixture_byte_inventory_sha256,
            "fixture_identity_manifest_sha256": identity_digest,
            "oracle_contract_sha256": membership_grant.oracle_contract_sha256,
            "canonicalization_id": successor.C5_IDENTITY_CANONICALIZATION_V1,
            "identity_scheme_revision": 1,
            "verifier_identity": "fixture-verifier",
            "verifier_version": "1.0.0",
            "relationship_facts": relationship_facts,
            "identity_groups": identity_groups,
            "fixture_privacy_values": fixture_privacy_values,
        }
        identity_bytes = successor.canonical_c5_source_bytes(identity_document)
        identity_sha256 = hashlib.sha256(identity_bytes).hexdigest()
        identity_ref = private._source_evidence_ref(identity_sha256)

        baseline_document = {
            "record_type": "argus.observer.c5-fixture-baseline-attestation",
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
            "fixture_manifest_sha256": (
                self.authorized_session.authorization.fixture_manifest_sha256
            ),
            "fixture_set_sha256": fixture_set_sha256,
            "fixture_byte_inventory_sha256": fixture_byte_inventory_sha256,
            "baseline_status": "INTACT",
            "verifier_identity": "fixture-baseline-verifier",
            "verifier_version": "1.0.0",
            "verified_at_utc": (
                self.fixture.authorization.issued_at + timedelta(seconds=baseline_offset_seconds)
            ).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        baseline_bytes = successor.canonical_c5_source_bytes(baseline_document)
        baseline_sha256 = hashlib.sha256(baseline_bytes).hexdigest()
        baseline_ref = private._source_evidence_ref(baseline_sha256)

        writer = evidence_storage.ExecutionWriter(store.root)
        execution_spec = replace(
            self.fixture.session_spec,
            environment=replace(
                self.fixture.session_spec.environment,
                platform_version=(
                    "platform-version-"
                    + hashlib.sha256(b"observer-host-evidence-fixture").hexdigest()[:32]
                ),
            ),
        )

        def event_time(second):
            instant = self.fixture.authorization.issued_at + timedelta(seconds=second)
            return instant.strftime("%Y-%m-%dT%H:%M:%SZ")

        head = writer.open_session(
            execution_spec,
            evidence.WriteRequest(
                operation_id=operations[0].operation_id,
                occurred_at=event_time(0),
            ),
        ).head_sha256
        operation_event_pairs = {}

        def append_phase(operation_id, phase, outcome, evidence_refs, second):
            nonlocal head
            rules = execution_spec.rules
            occurred_at = event_time(second)
            key = f"{self.authorized_session.extension.session_id}:{operation_id}:{phase}"
            write_operation_id = admission._add_scan_alias("operation", key)
            assertion_ref = admission._add_scan_alias("assertion", key)
            receipt = writer.append_assertion(
                self.authorized_session.extension.session_id,
                evidence.AssertionObservation(
                    assertion_ref=assertion_ref,
                    rules_ref=rules.rules_ref,
                    rules_version=rules.rules_version,
                    rules_sha256=rules.rules_sha256,
                    observed_at=occurred_at,
                    expected_outcome=evidence.AssertionOutcome.PASSED,
                    actual_outcome=outcome,
                    evidence_refs=evidence_refs,
                    measurements=(),
                ),
                evidence.WriteRequest(
                    operation_id=write_operation_id,
                    occurred_at=occurred_at,
                    expected_head_sha256=head,
                ),
            )
            head = receipt.head_sha256
            return receipt

        def begin_source_event(operation_id: str, second: int):
            intent = append_phase(
                operation_id, "intent", evidence.AssertionOutcome.NOT_RUN, (), second
            )
            operation_event_pairs[operation_id] = (intent, None)
            return intent

        def finish_source_event(
            operation_id: str,
            evidence_refs: tuple[str, ...],
            second: int,
            *,
            result_outcome=evidence.AssertionOutcome.PASSED,
        ):
            intent, prior_result = operation_event_pairs[operation_id]
            if prior_result is not None:
                raise AssertionError("operation result was already recorded")
            result = append_phase(
                operation_id, "result", result_outcome, evidence_refs, second
            )
            operation_event_pairs[operation_id] = (intent, result)
            return result

        def append_source_event(
            operation_id: str,
            evidence_refs: tuple[str, ...],
            second: int,
            *,
            result_outcome=evidence.AssertionOutcome.PASSED,
            include_result: bool = True,
        ):
            intent = begin_source_event(operation_id, second)
            if not include_result:
                return intent
            return finish_source_event(
                operation_id,
                evidence_refs,
                second + 1,
                result_outcome=result_outcome,
            )

        append_source_event(identity_operation_id, (identity_ref,), 1)
        identity_source = private.ObserverHostSourceInput(
            "fixture-identity-manifest",
            identity_bytes,
            identity_operation_id,
            identity_ref,
            identity_sha256,
        )
        manifest_value = replace(
            successor.parse_c5_fixture_identity_source(
                identity_bytes,
                authorized_session=self.authorized_session,
                grant_ref=membership_grant.grant_ref,
            ),
            source_ref=identity_ref,
        )

        terminal_intent = begin_source_event(terminal_grant.operation_id, 2)

        terminal_identity = successor.ObserverWireIdentity(
            request_id="4" * 32,
            connection_id="5" * 32,
            attempt_id="6" * 32,
        )
        terminal_request, terminal_response = _terminal_add_scan_exchange(
            terminal_identity, terminal_grant.authorized_job_run_id or "8" * 32
        )
        terminal_clock = iter((1_000, 1_000, 1_200))
        terminal_executor = private.ObserverAttemptExecutor(
            store,
            _StaticObserverTransport(terminal_response),
            fixture_identity_manifest=manifest_value,
            monotonic_ns=lambda: next(terminal_clock),
            utc_now=lambda: self.authorization_time,
        )
        terminal_attempt = terminal_executor.execute(
            terminal_grant.grant_ref, terminal_identity, terminal_request
        )
        records = []
        try:
            anchor, _previous = store._read_anchor_slots()
            descriptor = store._open_data_file("records.bin")
            try:
                records = [
                    store._read_record(descriptor, sequence)
                    for sequence in range(int(anchor["record_count"]))
                ]
            finally:
                os.close(descriptor)
            store._verify_event_history(records)
            history_detail = (
                [record["payload"].get("record_type") for record in records],
                store._unbound_artifact_slots(records, set()),
            )
        except Exception as error:
            history_detail = (
                type(error).__name__,
                getattr(error, "code", None),
                getattr(error, "stage", None),
            )
        try:
            store._verify_artifact_directory(records)
            artifact_detail = "artifacts-ok"
        except Exception as error:
            artifact_detail = (
                type(error).__name__,
                getattr(error, "code", None),
                getattr(error, "stage", None),
                tuple(sorted(os.listdir(store.artifact_directory))),
            )
        try:
            result_record = next(
                record for record in records
                if record["payload"].get("record_type")
                == "argus.observer.attempt-result"
            )
            source_binding = result_record["payload"]["source_artifact_binding"]
            source_artifact = store._read_artifact_file(
                source_binding["artifact_ref"], source_binding["artifact_bytes"]
            )
            parsed_source = store._parse_observer_source_frames(
                source_artifact,
                source_binding,
                records,
                fixture_identity_manifest=manifest_value,
            )
            parse_detail = type(parsed_source).__name__
        except Exception as error:
            parse_detail = (
                type(error).__name__,
                getattr(error, "code", None),
                getattr(error, "stage", None),
                tuple(
                    (frame.name, frame.lineno)
                    for frame in traceback.extract_tb(error.__traceback__)[-3:]
                ),
            )
        if (
            terminal_attempt.attempt_outcome != "OBSERVED"
            or type(terminal_attempt.observation)
            is not successor.C5TerminalAddScanObservation
        ):
            raise AssertionError(
                "terminal Add & Scan observation did not resolve: "
                f"{terminal_attempt.attempt_outcome}/"
                f"{terminal_attempt.failure_code}/"
                f"{terminal_attempt.publication_status}/"
                f"{getattr(terminal_attempt.observation, 'stage', None)}/"
                f"{terminal_attempt.durable_receipt_identity}/"
                f"{history_detail}/{artifact_detail}/{parse_detail}"
            )
        terminal = terminal_attempt.observation
        finish_source_event(terminal_grant.operation_id, (), 3)
        terminal_records, _terminal_anchor = store._verify_locked()
        terminal_history = store._verify_event_history(terminal_records)[1]
        terminal_finished_ns = terminal_history[terminal_grant.grant_ref][
            "payload"
        ]["host_finished_monotonic_ns"]
        operation_ids = tuple(operation.operation_id for operation in operations)
        terminal_index = operation_ids.index(terminal.observer_operation_id)
        membership_index = operation_ids.index(membership_grant.operation_id)
        interval_operation_ids = operation_ids[terminal_index:membership_index + 1]
        if terminal_index >= membership_index:
            raise AssertionError("terminal and membership operations are out of order")
        repeated_operations = set(interval_operation_ids[1:]) & set(operation_event_pairs)
        if repeated_operations:
            raise AssertionError(f"interval operations already recorded: {sorted(repeated_operations)}")

        next_second = 5
        for operation_id in interval_operation_ids[1:-1]:
            if operation_id == omit_operation_id:
                next_second += 1
                continue
            refs = (baseline_ref,) if operation_id == baseline_operation_id else ()
            append_source_event(operation_id, refs, next_second)
            next_second += 2

        membership_source_second = next_second
        if intervening_operation_id is not None:
            append_source_event(
                intervening_operation_id,
                (),
                membership_source_second,
                result_outcome=intervening_result_outcome,
                include_result=include_intervening_result,
            )
            membership_source_second += 2

        request_frame, response_frame = _membership_exchange(self.identity)
        reservation, _ = self._begin_attempt(
            store,
            membership_grant.grant_ref,
            self.identity,
            started_ns=2_000,
            deadline_ns=90_000_002_000,
            request_frame=request_frame,
            authorization_clock=lambda: self.fixture.authorization.issued_at + timedelta(
                seconds=membership_source_second
            ),
        )
        membership_binding = store.store_source_artifact(
            membership_grant.grant_ref,
            request_frame,
            response_frame,
            reservation=reservation,
            identity=self.identity,
            fixture_identity_manifest=manifest_value,
        )
        store.finish_attempt(
            membership_grant.grant_ref,
            self.identity,
            reservation=reservation,
            outcome="succeeded",
            host_finished_monotonic_ns=2_200,
            source_artifact_binding=membership_binding,
        )
        observation = store.resolve_source_artifact(
            membership_grant.grant_ref,
            self.identity,
            artifact_ref=membership_binding.artifact_ref,
            artifact_sha256=membership_binding.artifact_sha256,
            fixture_identity_manifest=manifest_value,
        )
        membership_event = append_source_event(
            membership_grant.operation_id, (), membership_source_second
        )

        admission_document = {
            "record_type": "argus.observer.c5-admission-window-attestation",
            "record_version": 2,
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
            "membership_grant_ref": membership_grant.grant_ref,
            "membership_operation_id": membership_grant.operation_id,
            "membership_attempt_id": self.identity.attempt_id,
            "terminal_grant_ref": terminal_grant.grant_ref,
            "terminal_operation_id": terminal.operation_id,
            "terminal_observer_operation_id": terminal.observer_operation_id,
            "terminal_attempt_id": terminal.observer_attempt_id,
            "terminal_job_run_id": terminal.job_run_id,
            "terminal_observed_host_monotonic_ns": terminal_finished_ns,
            "membership_started_host_monotonic_ns": 2_000,
            "membership_finished_host_monotonic_ns": 2_200,
            "cleanup_started_host_monotonic_ns": None,
            "membership_mutation_operation_ids": [],
            "ledger_session_id": self.authorized_session.extension.session_id,
            "ledger_record_count": membership_event.sequence,
            "ledger_head_sha256": membership_event.head_sha256,
            "terminal_record_sequence": terminal_intent.sequence,
            "membership_record_sequence": membership_event.sequence,
        }
        admission_document["terminal_observed_host_monotonic_ns"] += (
            terminal_observation_offset_ns
        )
        if admission_window_overrides:
            admission_document.update(admission_window_overrides)
        admission_bytes = successor.canonical_c5_source_bytes(admission_document)
        admission_sha256 = hashlib.sha256(admission_bytes).hexdigest()
        admission_ref = private._source_evidence_ref(admission_sha256)
        append_source_event(admission_operation_id, (admission_ref,), membership_source_second + 1)

        host_sources = (
            identity_source,
            private.ObserverHostSourceInput(
                "fixture-baseline",
                baseline_bytes,
                baseline_operation_id,
                baseline_ref,
                baseline_sha256,
            ),
            private.ObserverHostSourceInput(
                "admission-window",
                admission_bytes,
                admission_operation_id,
                admission_ref,
                admission_sha256,
            ),
        )
        baseline_value = replace(
            successor.parse_c5_fixture_baseline_source(
                baseline_bytes,
                authorized_session=self.authorized_session,
            ),
            source_ref=baseline_ref,
        )
        admission_window = replace(
            successor.parse_c5_admission_window_source(
                admission_bytes,
                authorized_session=self.authorized_session,
                membership_grant_ref=membership_grant.grant_ref,
                terminal_grant_ref=terminal_grant.grant_ref,
                membership_identity=self.identity,
                terminal=terminal,
            ),
            source_ref=admission_ref,
        )
        return (
            store,
            membership_grant,
            observation,
            terminal,
            baseline_value,
            manifest_value,
            admission_window,
            host_sources,
        )
    def _prepare_candidate(self, root: Path | None = None):
        (
            store,
            grant,
            observation,
            terminal,
            baseline,
            manifest_value,
            window,
            host_sources,
        ) = self._prepare_candidate_inputs(root)
        bindings = []
        for source in host_sources:
            binding, _resolved = store.store_host_source_artifact(
                grant.grant_ref,
                self.identity,
                source,
                terminal=terminal,
            )
            bindings.append(binding)
        oracle = successor.evaluate_c5_membership(
            observation,
            authorized_session=self.authorized_session,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
        )
        return store, grant, oracle, tuple(bindings)

    def _fixture_identity_manifest(self):
        request_frame, response_frame = _membership_exchange(self.identity)
        observation = successor.parse_observer_success_exchange(
            request_frame,
            response_frame,
            expected_identity=self.identity,
            authorized_session=self.authorized_session,
            grant_ref=self.authorized_session.extension.attempt_grants[0].grant_ref,
        )
        return make_c5_prerequisites(
            observation,
            authorized_session=self.authorized_session,
        )[2]

    def _attempt_executor(
        self,
        transport,
        *,
        # Positive controls need the full bound budget at the pre-send sample.
        times=(1_000_000_000, 1_000_000_000, 1_000_000_200,
               2_000_000_000, 2_000_000_000, 2_000_000_200),
        authorization_clock=None,
    ):
        store = private.ObserverEvidenceStore(
            self.root / "attempt-executor",
            self.authorized_session,
            self.fixture.session_spec,
        )
        self._stores.append(store)
        clock = iter(times)
        fixture_identity_manifest = self._fixture_identity_manifest()
        executor = private.ObserverAttemptExecutor(
            store,
            transport,
            fixture_identity_manifest=fixture_identity_manifest,
            monotonic_ns=lambda: next(clock),
            utc_now=(
                (lambda: self.authorization_time)
                if authorization_clock is None else authorization_clock
            ),
        )
        return store, executor, self.authorized_session.extension.attempt_grants[0]

    def _open_store(self, root):
        store = private.ObserverEvidenceStore(
            root, self.authorized_session, self.fixture.session_spec
        )
        self._stores.append(store)
        return store

    def _wire_collision(self, field):
        other = successor.ObserverWireIdentity("4" * 32, "5" * 32, "6" * 32)
        return replace(other, **{field: getattr(self.identity, field)})

    def test_completed_attempt_rejects_each_reused_wire_id(self):
        first, second = self.authorized_session.extension.attempt_grants
        request, response = _membership_exchange(self.identity)
        for field in ("request_id", "connection_id", "attempt_id"):
            with self.subTest(field=field):
                store = self._open_store(self.root / field)
                transport = _StaticObserverTransport(response)
                executor = private.ObserverAttemptExecutor(
                    store, transport, fixture_identity_manifest=self._fixture_identity_manifest(),
                    monotonic_ns=iter((100, 100, 101, 102)).__next__,
                    utc_now=lambda: self.authorization_time,
                )
                original = executor.execute(first.grant_ref, self.identity, request)
                self.assertTrue(original.durability_verified)
                before = store.snapshot()
                duplicate = self._wire_collision(field)
                terminal, transport.response_frame = _terminal_add_scan_exchange(
                    duplicate, second.authorized_job_run_id
                )
                with mock.patch.object(store, "_append_locked", wraps=store._append_locked) as append:
                    result = executor.execute(second.grant_ref, duplicate, terminal)
                try:
                    reopened = self._open_store(store.root).snapshot()
                except successor.ObserverEvidenceError as error:
                    reopened = (error.code, error.stage)
                diagnostic = (field, result.failure_code, result.publication_status,
                              transport.calls, append.call_count, before, reopened)
                self.assertEqual(reopened, before, diagnostic)
                self.assertEqual(result.failure_code, "IntegrityConflict", diagnostic)
                self.assertEqual(transport.calls, 1)
                append.assert_not_called()
                self.assertFalse(store._pending_attempt_reservations)
                self.assertFalse(store._active_attempt_leases)

    def test_rejected_overlap_preserves_live_attempt(self):
        request, response = _membership_exchange(self.identity)
        for case in ("malformed", "identical", "interrupted", "close"):
            with self.subTest(case=case):
                store = self._open_store(self.root / case)
                grant = self.authorized_session.extension.attempt_grants[0].grant_ref
                transport = _StaticObserverTransport(response)
                executor = private.ObserverAttemptExecutor(
                    store, transport, fixture_identity_manifest=self._fixture_identity_manifest(),
                    monotonic_ns=iter((100, 100, 101, 102)).__next__,
                    utc_now=lambda: self.authorization_time,
                )
                observations = []
                exchange = transport.exchange

                def overlap(*args, **kwargs):
                    before = store.snapshot()
                    if case == "close":
                        store.close()
                    if case == "interrupted":
                        with mock.patch.object(store, "reserve_attempt", side_effect=KeyboardInterrupt):
                            rejected = executor.execute(grant, self.identity, request)
                    else:
                        rejected = executor.execute(
                            grant, self.identity, b"" if case == "malformed" else request
                        )
                    active = grant in store._active_attempt_leases
                    reopened = self._open_store(store.root).snapshot()
                    observations.append((before, reopened, active, rejected.publication_status))
                    return exchange(*args, **kwargs)

                transport.exchange = overlap
                result = executor.execute(grant, self.identity, request)
                diagnostic = (case, observations, result.failure_code, result.publication_status)
                self.assertTrue(result.durability_verified, diagnostic)
                self.assertEqual(result.attempt_outcome, "OBSERVED", diagnostic)
                before, reopened, active, publication = observations[0]
                self.assertTrue(active)
                self.assertEqual(before, reopened)
                self.assertEqual(publication, private.PublicationStatus.NOT_ATTEMPTED)
                self.assertEqual(transport.calls, 1)
                self.assertEqual(self._open_store(store.root).snapshot().record_count, 2)

    def test_pending_ids_and_cross_store_dispatch_recheck(self):
        first, second = self.authorized_session.extension.attempt_grants
        request, _ = _membership_exchange(self.identity)
        for field in ("request_id", "connection_id", "attempt_id"):
            with self.subTest(field=field):
                store = self._open_store(self.root / field)
                peer = self._open_store(store.root)
                duplicate = self._wire_collision(field)
                terminal, _ = _terminal_add_scan_exchange(
                    duplicate, second.authorized_job_run_id
                )

                def reserve(target, grant, identity, frame):
                    return target.reserve_attempt(
                        grant.grant_ref, identity, request_frame=frame,
                        host_started_monotonic_ns=100, host_deadline_monotonic_ns=90_000_000_100,
                    )

                pending = reserve(store, first, self.identity, request)
                with self.assertRaises(successor.ObserverEvidenceError) as conflict:
                    reserve(store, second, duplicate, terminal)
                self.assertEqual(conflict.exception.code, "IntegrityConflict")
                self.assertIs(store._pending_attempt_reservations[first.grant_ref], pending)
                self.assertEqual(store.snapshot().record_count, 0)
                late = reserve(peer, second, duplicate, terminal)
                store.dispatch_attempt(pending, authorization_clock=lambda: self.authorization_time)
                before = store.snapshot()
                with mock.patch.object(peer, "_append_locked", wraps=peer._append_locked) as append:
                    with self.assertRaises(successor.ObserverEvidenceError) as conflict:
                        peer.dispatch_attempt(late, authorization_clock=lambda: self.authorization_time)
                    self.assertEqual(conflict.exception.code, "IntegrityConflict")
                    append.assert_not_called()
                self.assertFalse(peer._pending_attempt_reservations)
                self.assertFalse(peer._active_attempt_leases)
                self.assertEqual(self._open_store(store.root).snapshot(), before)
                self.assertEqual(before.completed_attempt_count, 0)
                fresh_id = successor.ObserverWireIdentity("4" * 32, "5" * 32, "6" * 32)
                fresh_request, _ = _terminal_add_scan_exchange(
                    fresh_id, second.authorized_job_run_id
                )
                fresh = reserve(peer, second, fresh_id, fresh_request)
                peer.dispatch_attempt(fresh, authorization_clock=lambda: self.authorization_time)
                records, _ = peer._verify_locked()
                self.assertEqual(len(records), 2)
                records[1]["payload"][field] = getattr(self.identity, field)
                with self.assertRaises(successor.ObserverEvidenceError) as invalid:
                    peer._verify_event_history(records)
                self.assertEqual((invalid.exception.code, invalid.exception.stage),
                                 ("IntegrityConflict", "Read"))
                self.assertEqual(store.snapshot().dispatched_attempt_count, 2)

    def test_copied_reservation_cannot_control_attempt(self):
        store = self._open_store(self.root)
        grant = self.authorized_session.extension.attempt_grants[0].grant_ref
        request, response = _membership_exchange(self.identity)
        original = store.reserve_attempt(
            grant, self.identity, request_frame=request,
            host_started_monotonic_ns=100, host_deadline_monotonic_ns=90_000_000_100,
        )
        copied = replace(original)
        with self.assertRaises(successor.ObserverEvidenceError):
            store.dispatch_attempt(copied, authorization_clock=lambda: self.authorization_time)
        self.assertIs(store._pending_attempt_reservations[grant], original)
        store.dispatch_attempt(original, authorization_clock=lambda: self.authorization_time)
        before = store.snapshot()
        with self.assertRaises(successor.ObserverEvidenceError):
            store.release_attempt_lease(copied)
        with self.assertRaises(successor.ObserverEvidenceError):
            store.publish_interruption_failure(grant, self.identity, reservation=copied)
        with self.assertRaises(successor.ObserverEvidenceError):
            store.finish_attempt(grant, self.identity, reservation=copied,
                                 outcome="succeeded", host_finished_monotonic_ns=200)
        with mock.patch.object(store, "_publish_artifact_payload") as publish:
            with self.assertRaises(successor.ObserverEvidenceError):
                store.store_source_artifact(
                    grant, request, response, identity=self.identity, reservation=copied,
                    fixture_identity_manifest=self._fixture_identity_manifest(),
                )
            publish.assert_not_called()
        self.assertEqual(self._open_store(store.root).snapshot(), before)
        self.assertIsNone(store.publish_interruption_failure(
            grant, self.identity, reservation=original
        ))
        self.assertEqual(self._open_store(store.root).snapshot(), before)
        self.assertFalse(store._active_attempt_leases)

    def test_executor_interrupted_after_dispatch_keeps_charge(self):
        transport = _StaticObserverTransport()
        store, executor, grant = self._attempt_executor(transport)
        dispatch = store.dispatch_attempt

        def interrupt(*args, **kwargs):
            dispatch(*args, **kwargs)
            raise KeyboardInterrupt

        with mock.patch.object(store, "dispatch_attempt", side_effect=interrupt):
            attempt = executor.execute(grant.grant_ref, self.identity,
                                       _membership_exchange(self.identity)[0])
        self.assertEqual(transport.calls, 0)
        self.assertFalse(attempt.durability_verified)
        self.assertEqual(attempt.failure_code, "IncompleteEvidence")
        self.assertEqual(attempt.dispatch_state, private.AttemptDispatchState.DISPATCHED_OR_UNCERTAIN)
        self.assertEqual(self._open_store(store.root).snapshot().record_count, 1)
        self.assertFalse(store._active_attempt_leases)

    def test_attempt_executor_requires_host_source_bindings_for_durable_candidate(self) -> None:
        request_frame, response_frame = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(response_frame)
        store, executor, grant = self._attempt_executor(transport)

        attempt = executor.execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(attempt.attempt_outcome, "OBSERVED")
        self.assertEqual(attempt.publication_status, private.PublicationStatus.PUBLISHED)
        self.assertTrue(attempt.durability_verified)
        self.assertEqual(
            attempt.durable_receipt_identity.record_type,
            "argus.observer.attempt-result",
        )
        self.assertIs(type(attempt.observation), successor.ObserverMembershipObservation)
        self.assertEqual(transport.request_frame, request_frame)
        self.assertEqual(
            transport.maximum_response_bytes, successor.RESPONSE_FRAME_MAX_BYTES
        )
        self.assertEqual(store.snapshot().dispatched_attempt_count, 1)
        self.assertEqual(store.snapshot().completed_attempt_count, 1)
        self.assertEqual(len(store.snapshot().source_artifact_refs), 1)

        terminal, baseline, manifest_value, window = make_c5_prerequisites(
            attempt.observation,
            authorized_session=self.authorized_session,
        )
        oracle = successor.evaluate_c5_membership(
            attempt.observation,
            authorized_session=self.authorized_session,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
        )
        candidate = store.publish_candidate(grant.grant_ref, self.identity, oracle)
        self.assertEqual(candidate.oracle_outcome, "PASSED")
        self.assertEqual(candidate.publication_status, private.PublicationStatus.FAILED)
        self.assertFalse(candidate.durability_verified)
        self.assertIsNone(candidate.durable_receipt_identity)
        self.assertIsNone(candidate.durable_candidate_outcome)
        self.assertEqual(store.snapshot().record_count, 2)

    def test_attempt_executor_publishes_failure_receipt_before_returning_blocked(self) -> None:
        request_frame, _ = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(failure=TimeoutError())
        store, executor, grant = self._attempt_executor(transport)

        attempt = executor.execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(attempt.attempt_outcome, "BLOCKED")
        self.assertEqual(attempt.failure_code, "TimedOut")
        self.assertEqual(attempt.publication_status, private.PublicationStatus.PUBLISHED)
        self.assertTrue(attempt.durability_verified)
        self.assertEqual(
            attempt.durable_receipt_identity.record_type,
            "argus.observer.failure-attempt-receipt",
        )
        snapshot = store.snapshot()
        self.assertEqual(snapshot.dispatched_attempt_count, 1)
        self.assertEqual(snapshot.completed_attempt_count, 1)
        self.assertEqual(snapshot.record_count, 2)
        reopened = private.ObserverEvidenceStore(
            self.root / "attempt-executor",
            self.authorized_session,
            self.fixture.session_spec,
        )
        replay_executor = private.ObserverAttemptExecutor(
            reopened,
            transport,
            fixture_identity_manifest=self._fixture_identity_manifest(),
            monotonic_ns=lambda: 3_000_000_000,
        )
        retry_identity = successor.ObserverWireIdentity(
            request_id="4" * 32,
            connection_id="5" * 32,
            attempt_id="6" * 32,
        )
        retry_frame, _ = _membership_exchange(retry_identity)
        replay = replay_executor.execute(
            grant.grant_ref, retry_identity, retry_frame
        )
        self.assertEqual(replay.attempt_outcome, "BLOCKED")
        self.assertEqual(replay.publication_status, private.PublicationStatus.NOT_ATTEMPTED)
        self.assertFalse(replay.durability_verified)
        self.assertIsNone(replay.durable_receipt_identity)
        self.assertEqual(replay.failure_code, "IntegrityConflict")
        self.assertEqual(transport.calls, 1)
        self.assertEqual(transport.calls, 1)
        self.assertEqual(reopened.snapshot().dispatched_attempt_count, 1)

    def test_attempt_executor_rejects_invalid_request_before_dispatch(self) -> None:
        request_frame, response_frame = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(response_frame)
        store, executor, grant = self._attempt_executor(transport)
        altered = request_frame[:-1] + bytes([request_frame[-1] ^ 1])

        attempt = executor.execute(grant.grant_ref, self.identity, altered)

        self.assertEqual(attempt.attempt_outcome, "BLOCKED")
        self.assertEqual(attempt.publication_status, private.PublicationStatus.NOT_ATTEMPTED)
        self.assertFalse(attempt.durability_verified)
        self.assertIsNone(attempt.durable_receipt_identity)
        self.assertEqual(transport.calls, 0)
        self.assertEqual(store.snapshot().dispatched_attempt_count, 0)

    def test_authorization_expiry_is_checked_immediately_before_transport_dispatch(self) -> None:
        request_frame, response_frame = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(response_frame)
        store, executor, grant = self._attempt_executor(
            transport,
            authorization_clock=lambda: self.fixture.authorization.session_deadline,
        )

        attempt = executor.execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(attempt.attempt_outcome, "BLOCKED")
        self.assertEqual(attempt.failure_code, "UnauthorizedPeer")
        self.assertEqual(
            attempt.dispatch_state,
            private.AttemptDispatchState.CONFIRMED_NOT_DISPATCHED,
        )
        self.assertEqual(
            attempt.publication_status,
            private.PublicationStatus.NOT_ATTEMPTED,
        )
        self.assertFalse(attempt.durability_verified)
        self.assertIsNone(attempt.durable_receipt_identity)
        self.assertEqual(transport.calls, 0)
        self.assertEqual(store.snapshot().dispatched_attempt_count, 0)
        self.assertEqual(store.snapshot().completed_attempt_count, 0)

    def test_reserved_attempt_without_dispatch_does_not_consume_budget_after_reopen(self) -> None:
        request_frame, _response_frame = _membership_exchange(self.identity)
        store_root = self.root / "reserved-without-dispatch"
        store = private.ObserverEvidenceStore(
            store_root,
            self.authorized_session,
            self.fixture.session_spec,
        )
        self._stores.append(store)
        grant = self.authorized_session.extension.attempt_grants[0]
        reservation = store.reserve_attempt(
            grant.grant_ref,
            self.identity,
            request_frame=request_frame,
            host_started_monotonic_ns=100,
            host_deadline_monotonic_ns=90_000_000_100,
        )
        self.assertEqual(
            reservation.dispatch_state,
            private.AttemptDispatchState.RESERVED,
        )
        store.close()
        self._stores.remove(store)

        reopened = private.ObserverEvidenceStore(
            store_root,
            self.authorized_session,
            self.fixture.session_spec,
        )
        self._stores.append(reopened)
        self.assertEqual(reopened.snapshot().dispatched_attempt_count, 0)
        self._begin_attempt(reopened, grant.grant_ref, self.identity)
        self.assertEqual(reopened.snapshot().dispatched_attempt_count, 1)

    def test_reopen_keeps_unfinished_dispatch_without_inventing_a_receipt(self) -> None:
        store_root = self.root / "interrupted"
        store = private.ObserverEvidenceStore(
            store_root, self.authorized_session, self.fixture.session_spec
        )
        self._stores.append(store)
        grant_ref = self.authorized_session.extension.attempt_grants[0].grant_ref
        request_frame, _response_frame = _membership_exchange(self.identity)
        reservation, _ = self._begin_attempt(store, grant_ref, self.identity, request_frame=request_frame)

        store.release_attempt_lease(reservation)
        reopened = private.ObserverEvidenceStore(
            store_root, self.authorized_session, self.fixture.session_spec
        )
        self._stores.append(reopened)
        snapshot = reopened.snapshot()
        records, _anchor = reopened._verify_locked()
        receipts = [
            record["payload"] for record in records
            if record["payload"].get("record_type")
            == "argus.observer.failure-attempt-receipt"
        ]

        self.assertEqual(snapshot.dispatched_attempt_count, 1)
        self.assertEqual(snapshot.completed_attempt_count, 0)
        self.assertEqual(snapshot.record_count, 1)
        self.assertEqual(receipts, [])
        with self.assertRaises(successor.ObserverEvidenceError):
            self._begin_attempt(reopened, grant_ref, self.identity)

    def test_transport_interruption_withholds_unknown_response(self) -> None:
        request_frame, _response_frame = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(failure=KeyboardInterrupt())
        store, executor, grant = self._attempt_executor(transport)

        attempt = executor.execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(attempt.attempt_outcome, "BLOCKED")
        self.assertEqual(attempt.failure_code, "IncompleteEvidence")
        self.assertEqual(attempt.publication_status, private.PublicationStatus.UNCERTAIN)
        self.assertFalse(attempt.durability_verified)
        self.assertEqual(attempt.dispatch_state, private.AttemptDispatchState.DISPATCHED_OR_UNCERTAIN)
        self.assertEqual(transport.calls, 1)
        self.assertEqual(store.snapshot().completed_attempt_count, 0)
        self.assertIsNone(attempt.host_finished_monotonic_ns)

    def test_measured_finish_survives_unsuccessful_publication(self) -> None:
        request, response = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(response)
        store, executor, grant = self._attempt_executor(transport, times=(100, 100, 205))
        with mock.patch.object(store, "finish_attempt", side_effect=OSError()) as finish:
            attempt = executor.execute(grant.grant_ref, self.identity, request)

        finish.assert_called_once()
        self.assertEqual(finish.call_args.kwargs["outcome"], "succeeded")
        self.assertEqual(finish.call_args.kwargs["host_finished_monotonic_ns"], 205)
        self.assertEqual(attempt.host_finished_monotonic_ns, 205)
        self.assertEqual(attempt.attempt_outcome, "BLOCKED")
        self.assertEqual(attempt.publication_status, private.PublicationStatus.UNCERTAIN)
        self.assertFalse(attempt.durability_verified)
        self.assertIsNone(attempt.durable_receipt_identity)

    def test_interrupted_receipt_stays_unverified_on_reopen(self) -> None:
        request_frame, _response_frame = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(failure=TimeoutError())
        store, executor, grant = self._attempt_executor(transport)

        with mock.patch.object(store, "failure_receipt", side_effect=KeyboardInterrupt()):
            attempt = executor.execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(attempt.host_finished_monotonic_ns, 1_000_000_200)
        self.assertEqual(attempt.attempt_outcome, "BLOCKED")
        self.assertEqual(attempt.publication_status, private.PublicationStatus.FAILED)
        self.assertFalse(attempt.durability_verified)
        self.assertIsNone(attempt.durable_receipt_identity)
        reopened = private.ObserverEvidenceStore(
            self.root / "attempt-executor", self.authorized_session,
            self.fixture.session_spec,
        )
        self._stores.append(reopened)
        snapshot = reopened.snapshot()
        records, _anchor = reopened._verify_locked()
        receipts = [
            record["payload"] for record in records
            if record["payload"].get("record_type")
            == "argus.observer.failure-attempt-receipt"
        ]
        self.assertEqual(snapshot.completed_attempt_count, 0)
        self.assertEqual(snapshot.dispatched_attempt_count, 1)
        self.assertEqual(receipts, [])
        self.assertEqual(attempt.failure_code, "TimedOut")

    def test_attempt_executor_does_not_reuse_a_dispatched_grant(self) -> None:
        request_frame, response_frame = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(response_frame)
        store, executor, grant = self._attempt_executor(transport)
        first = executor.execute(grant.grant_ref, self.identity, request_frame)
        second = executor.execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(first.attempt_outcome, "OBSERVED")
        self.assertEqual(second.attempt_outcome, "BLOCKED")
        self.assertEqual(second.publication_status, private.PublicationStatus.NOT_ATTEMPTED)
        self.assertFalse(second.durability_verified)
        self.assertIsNone(second.durable_receipt_identity)
        self.assertEqual(transport.calls, 1)
        self.assertEqual(store.snapshot().dispatched_attempt_count, 1)

    def test_attempt_executor_reports_uncertain_failure_receipt_without_durable_claim(self) -> None:
        request_frame, _ = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(failure=TimeoutError())
        store, executor, grant = self._attempt_executor(transport)
        original_transition = evidence_storage._transition
        transition_count = 0

        def fail_failure_receipt_sync(stage: str) -> None:
            nonlocal transition_count
            if stage == "observer_after_record_sync_before_head":
                transition_count += 1
                if transition_count == 2:
                    raise RuntimeError("simulated failure receipt interruption")
            original_transition(stage)

        with mock.patch.object(
            evidence_storage, "_transition", side_effect=fail_failure_receipt_sync
        ):
            attempt = executor.execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(attempt.attempt_outcome, "BLOCKED")
        self.assertEqual(attempt.publication_status, private.PublicationStatus.UNCERTAIN)
        self.assertEqual(attempt.failure_code, "TimedOut")
        self.assertFalse(attempt.durability_verified)
        self.assertIsNone(attempt.durable_receipt_identity)
        with self.assertRaises(successor.ObserverEvidenceError):
            private.ObserverEvidenceStore(
                self.root / "attempt-executor",
                self.authorized_session,
                self.fixture.session_spec,
            )

    def test_artifact_write_failure_restores_reservation_and_publishes_failure_receipt(self) -> None:
        request_frame, response_frame = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(response_frame)
        store, executor, grant = self._attempt_executor(transport)
        original_transition = evidence_storage._transition

        def fail_after_artifact_sync(stage: str) -> None:
            if stage == "observer_artifact_after_file_sync":
                raise RuntimeError("interrupted before artifact publication")
            original_transition(stage)

        with mock.patch.object(
            evidence_storage, "_transition", side_effect=fail_after_artifact_sync
        ):
            result = executor.execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(transport.calls, 1)
        self.assertEqual(result.attempt_outcome, "BLOCKED")
        self.assertEqual(result.publication_status, private.PublicationStatus.PUBLISHED)
        self.assertTrue(result.durability_verified)
        self.assertEqual(
            result.durable_receipt_identity.record_type,
            "argus.observer.failure-attempt-receipt",
        )
        snapshot = store.snapshot()
        self.assertEqual(snapshot.completed_attempt_count, 1)
        self.assertEqual(snapshot.source_artifact_refs, ())

    def test_artifact_rename_recovery_verifies_failure_receipt_publication(self) -> None:
        request_frame, response_frame = _membership_exchange(self.identity)
        transport = _StaticObserverTransport(response_frame)
        store, executor, grant = self._attempt_executor(transport)
        original_transition = evidence_storage._transition

        def fail_after_artifact_rename(stage: str) -> None:
            if stage == "observer_artifact_after_publish":
                raise RuntimeError("interrupted after artifact rename")
            original_transition(stage)

        with mock.patch.object(
            evidence_storage, "_transition", side_effect=fail_after_artifact_rename
        ):
            result = executor.execute(grant.grant_ref, self.identity, request_frame)

        self.assertEqual(transport.calls, 1)
        self.assertEqual(result.attempt_outcome, "BLOCKED")
        self.assertEqual(result.publication_status, private.PublicationStatus.PUBLISHED)
        self.assertTrue(result.durability_verified)
        self.assertIsNotNone(result.durable_receipt_identity)
        records, expected_head = store._verify_locked()
        self.assertEqual(expected_head["record_count"], len(records))
        self.assertEqual(expected_head["head_sha256"], records[-1]["record_sha256"])
        self.assertTrue(
            any(
                record["sequence"] == result.durable_receipt_identity.sequence
                and record["record_sha256"] == result.durable_receipt_identity.record_sha256
                for record in records
            )
        )
        self.assertIs(
            type(result.observation), successor.HostAttemptFailureObservation
        )
        self.assertEqual(result.observation.code, "IncompleteEvidence")
        reopened = private.ObserverEvidenceStore(
            self.root / "attempt-executor",
            self.authorized_session,
            self.fixture.session_spec,
        )
        reopened_records, reopened_head = reopened._verify_locked()
        self.assertEqual(reopened_head["record_count"], len(reopened_records))
        self.assertEqual(
            reopened_head["head_sha256"],
            result.durable_receipt_identity.record_sha256,
        )
        self.assertTrue(
            any(
                record["sequence"] == result.durable_receipt_identity.sequence
                and record["record_sha256"] == result.durable_receipt_identity.record_sha256
                for record in reopened_records
            )
        )

    def test_capacity_is_derived_from_the_approved_attempt_grants(self) -> None:
        plan = private.capacity_plan(self.authorized_session)

        self.assertEqual(plan.attempt_count, 2)
        self.assertEqual(plan.records_per_attempt, 3)
        self.assertEqual(plan.record_slots, 6)
        self.assertEqual(plan.record_bytes, 6 * 8192)
        self.assertEqual(plan.anchor_bytes, 2 * 8192)
        self.assertEqual(plan.receipt_reserved_bytes, 2 * 8192)
        self.assertEqual(plan.attempt_lease_bytes, 2 * private.ATTEMPT_LEASE_BYTES)
        self.assertEqual(
            plan.journal_overhead_bytes,
            6 * 8192 + 2 * private.ATTEMPT_LEASE_BYTES,
        )
        self.assertEqual(
            plan.metadata_reserved_bytes,
            8 * 8192 + 2 * private.ATTEMPT_LEASE_BYTES,
        )
        self.assertEqual(plan.source_artifact_count, 5)
        self.assertEqual(
            plan.source_artifact_bytes,
            100_704_272,
        )

    def test_pre_dispatch_reservation_is_durable_and_cannot_reset_on_reopen(self) -> None:
        store = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )

        grant_ref = self.fixture.authorized_session.extension.attempt_grants[0].grant_ref
        _, receipt = self._begin_attempt(store, grant_ref, self.identity)
        replayed = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )

        self.assertIs(type(receipt), private.DurableReceiptIdentity)
        self.assertEqual(replayed.snapshot().dispatched_attempt_count, 1)
        with self.assertRaises(successor.ObserverEvidenceError):
            replayed_identity = successor.ObserverWireIdentity(
                    request_id="4" * 32,
                    connection_id="5" * 32,
                    attempt_id="6" * 32,
            )
            self._begin_attempt(replayed, grant_ref, replayed_identity)

    def test_concurrent_dispatch_reserves_one_grant_exactly_once(self) -> None:
        first = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        second = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        grant_ref = self.authorized_session.extension.attempt_grants[0].grant_ref

        def reserve(store, suffix):
            identity = successor.ObserverWireIdentity(
                    request_id="1" * 31 + suffix,
                    connection_id="2" * 31 + suffix,
                    attempt_id="3" * 31 + suffix,
                )
            return self._begin_attempt(store, grant_ref, identity)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = (executor.submit(reserve, first, "4"),
                       executor.submit(reserve, second, "5"))
            results = []
            for future in futures:
                try:
                    results.append(future.result())
                except (successor.ObserverEvidenceError, evidence.EvidenceError):
                    results.append(None)
        self.assertEqual(sum(value is not None for value in results), 1)
        self.assertEqual(first.snapshot().dispatched_attempt_count, 1)

    def test_checked_capacity_arithmetic_rejects_overflow(self) -> None:
        with self.assertRaises(successor.ObserverEvidenceError):
            private._checked_capacity_bytes(2**63, 3, 8192)

    def test_failure_receipt_is_published_with_exact_dispatch_and_session_provenance(self) -> None:
        store = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        grant = self.authorized_session.extension.attempt_grants[0]
        request_frame, _ = _membership_exchange(self.identity)
        reservation, _ = self._begin_attempt(store, grant.grant_ref, self.identity)
        failure = successor.host_attempt_failure_observation(
            self.authorized_session,
            grant.grant_ref,
            self.identity,
            code="Disconnected",
            stage="Transport",
            request_frame=request_frame,
        )
        receipt = store.failure_receipt(
            self.authorized_session,
            grant,
            self.identity,
            provenance=store.receipt_provenance,
            failure=failure,
            host_started_monotonic_ns=100,
            host_deadline_monotonic_ns=90_000_000_100,
            host_finished_monotonic_ns=200,
        )
        before = store.snapshot()
        with mock.patch.object(store, "_append_locked", wraps=store._append_locked) as append:
            for change in (
                {"request_sha256": hashlib.sha256(b"").hexdigest()},
                {"request_body_bytes": receipt["request_body_bytes"] - 1},
                {"failure_code": "ProcessLost"},
            ):
                with self.subTest(change=change), self.assertRaises(successor.ObserverEvidenceError):
                    store.finish_attempt(
                        grant.grant_ref, self.identity, reservation=reservation,
                        outcome="failed", failure_receipt={**receipt, **change},
                    )
            with self.assertRaises(successor.ObserverEvidenceError):
                store.finish_attempt(
                    grant.grant_ref, self.identity, reservation=reservation,
                    outcome="succeeded", host_finished_monotonic_ns=200,
                )
            append.assert_not_called()
        self.assertEqual(self._open_store(store.root).snapshot(), before)
        durable = store.finish_attempt(
            grant.grant_ref,
            self.identity,
            reservation=reservation,
            outcome="failed",
            failure_receipt=receipt,
        )
        reopened = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        snapshot = reopened.snapshot()
        self.assertEqual(durable.record_type, "argus.observer.failure-attempt-receipt")
        self.assertEqual(snapshot.dispatched_attempt_count, 1)
        self.assertEqual(snapshot.completed_attempt_count, 1)
        self.assertEqual(snapshot.record_count, 2)
        self.assertNotIn("credential", json.dumps(receipt).casefold())
        self.assertNotIn("cursor", json.dumps(receipt).casefold())

    def test_record_published_without_expected_head_advance_blocks_reopen(self) -> None:
        store = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        grant_ref = self.authorized_session.extension.attempt_grants[0].grant_ref
        original_transition = evidence_storage._transition

        def crash(stage: str) -> None:
            if stage == "observer_after_record_sync_before_head":
                raise RuntimeError("simulated interruption")
            original_transition(stage)

        with mock.patch.object(evidence_storage, "_transition", side_effect=crash):
            with self.assertRaises(RuntimeError):
                self._begin_attempt(store, grant_ref, self.identity)
        with self.assertRaises(successor.ObserverEvidenceError):
            private.ObserverEvidenceStore(
                self.root, self.authorized_session, self.fixture.session_spec
            )

    def test_successful_artifact_resolves_only_through_its_verified_attempt_binding(self) -> None:
        store = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        grant = self.authorized_session.extension.attempt_grants[0]
        request_frame, response_frame = _membership_exchange(self.identity)
        reservation, _ = self._begin_attempt(store, grant.grant_ref, self.identity)
        binding = store.store_source_artifact(
            grant.grant_ref,
            request_frame,
            response_frame,
            reservation=reservation,
            identity=self.identity,
            fixture_identity_manifest=self._fixture_identity_manifest(),
        )
        store.finish_attempt(
            grant.grant_ref, self.identity, reservation=reservation, outcome="succeeded",
            host_finished_monotonic_ns=101,
            source_artifact_binding=binding,
        )
        resolved = store.resolve_source_artifact(
            grant.grant_ref, self.identity,
            artifact_ref=binding.artifact_ref,
            artifact_sha256=binding.artifact_sha256,
            fixture_identity_manifest=self._fixture_identity_manifest(),
        )
        self.assertEqual(resolved.source_artifact_ref, binding.artifact_ref)
        self.assertEqual(resolved.source_artifact_sha256, binding.artifact_sha256)
        self.assertEqual(resolved.identity, self.identity)
        stored_frames = store._read_artifact_file(
            binding.artifact_ref, binding.artifact_bytes
        )
        self.assertEqual(stored_frames, request_frame + response_frame)
        self.assertEqual(binding.record_version, 3)
        self.assertEqual(binding.request_frame_bytes, len(request_frame))
        self.assertEqual(binding.response_frame_bytes, len(response_frame))
        self.assertEqual(binding.request_sha256, hashlib.sha256(request_frame).hexdigest())
        self.assertEqual(binding.response_sha256, hashlib.sha256(response_frame).hexdigest())
        with self.assertRaises(successor.ObserverEvidenceError) as oversized:
            store._read_artifact_file(
                binding.artifact_ref,
                successor.SOURCE_ARTIFACT_MAX_BYTES + 1,
            )
        self.assertEqual(oversized.exception.code, "ResourceLimitExceeded")
        with self.assertRaises(successor.ObserverEvidenceError):
            store.resolve_source_artifact(
                grant.grant_ref,
                successor.ObserverWireIdentity(
                    request_id="4" * 32, connection_id="5" * 32, attempt_id="6" * 32
                ),
                artifact_ref=binding.artifact_ref,
                artifact_sha256=binding.artifact_sha256,
                fixture_identity_manifest=self._fixture_identity_manifest(),
            )

    def test_artifact_reader_rejects_symlink_and_hardlink_replacements(self) -> None:
        for replacement in ("symlink", "hardlink"):
            with self.subTest(replacement=replacement):
                store_root = self.root / replacement
                store, _grant, _oracle, _bindings = self._prepare_candidate(store_root)
                artifact_ref = store.snapshot().source_artifact_refs[0]
                artifact_path = (
                    store.artifact_directory / f"artifact-{artifact_ref}.bin"
                )
                external = store_root / "outside-source.bin"
                external.write_bytes(b"outside evidence must not be read")
                external.chmod(0o600)
                artifact_path.unlink()
                if replacement == "symlink":
                    artifact_path.symlink_to(external)
                else:
                    os.link(external, artifact_path)

                with self.assertRaises(successor.ObserverEvidenceError):
                    store.resolve_source_artifact(
                        store.authorized_session.extension.attempt_grants[0].grant_ref,
                        self.identity,
                        artifact_ref=artifact_ref,
                        artifact_sha256=hashlib.sha256(
                            b"outside evidence must not be read"
                        ).hexdigest(),
                    fixture_identity_manifest=self._fixture_identity_manifest(),
                    )
                self.assertEqual(
                    external.read_bytes(),
                    b"outside evidence must not be read",
                )
                with self.assertRaises(successor.ObserverEvidenceError):
                    private.ObserverEvidenceStore(
                        store_root,
                        self.authorized_session,
                        self.fixture.session_spec,
                    )

    def test_terminal_get_job_frames_are_persisted_exactly_and_replayed(self) -> None:
        store = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        self._stores.append(store)
        grant = next(
            item for item in self.authorized_session.extension.attempt_grants
            if item.source_artifact_scope == "C5TerminalAddScanV1"
        )
        request_frame, response_frame = _terminal_add_scan_exchange(
            self.identity, grant.authorized_job_run_id or "8" * 32
        )
        reservation = store.reserve_attempt(
            grant.grant_ref,
            self.identity,
            request_frame=request_frame,
            host_started_monotonic_ns=100,
            host_deadline_monotonic_ns=100_000_100,
        )
        store.dispatch_attempt(
            reservation,
            authorization_clock=lambda: self.authorization_time,
        )
        fixture_manifest = self._fixture_identity_manifest()
        binding = store.store_source_artifact(
            grant.grant_ref,
            request_frame,
            response_frame,
            reservation=reservation,
            identity=self.identity,
            fixture_identity_manifest=fixture_manifest,
        )
        store.finish_attempt(
            grant.grant_ref,
            self.identity,
            reservation=reservation,
            outcome="succeeded",
            host_finished_monotonic_ns=200,
            source_artifact_binding=binding,
        )

        resolved = store.resolve_terminal_source_artifact(
            grant.grant_ref,
            self.identity.attempt_id,
            fixture_identity_manifest=fixture_manifest,
        )
        self.assertIs(type(resolved), successor.C5TerminalAddScanObservation)
        self.assertEqual(
            store._read_artifact_file(binding.artifact_ref, binding.artifact_bytes),
            request_frame + response_frame,
        )
        self.assertEqual(binding.request_sha256, hashlib.sha256(request_frame).hexdigest())
        self.assertEqual(binding.response_sha256, hashlib.sha256(response_frame).hexdigest())

    def test_terminal_frame_with_unapproved_privacy_text_is_never_persisted(self) -> None:
        mutations = (
            ("displayName", "requestedRoots", "Unapproved personal title"),
            ("safeLocationDisplay", "requestedRoots", "Unapproved directory label"),
            ("failureReason", "scanRuns", "Unapproved bounded context"),
            ("phase", "job", "Unapproved phase"),
        )
        for index, (field, collection, value) in enumerate(mutations):
            with self.subTest(field=field):
                store_root = self.root / f"privacy-{index}"
                store_root.mkdir(mode=0o700, parents=True)
                store = private.ObserverEvidenceStore(
                    store_root, self.authorized_session, self.fixture.session_spec
                )
                self._stores.append(store)
                grant = next(
                    item for item in self.authorized_session.extension.attempt_grants
                    if item.source_artifact_scope == "C5TerminalAddScanV1"
                )
                request_frame, response_frame = _terminal_add_scan_exchange(
                    self.identity, grant.authorized_job_run_id or "8" * 32
                )
                response = json.loads(response_frame[4:])
                result = response["outcome"]["result"]
                if collection == "job":
                    result["job"][field] = value
                else:
                    result["operationDetail"]["detail"][collection][0][field] = value
                rejected_response = _frame(response)
                reservation = store.reserve_attempt(
                    grant.grant_ref,
                    self.identity,
                    request_frame=request_frame,
                    host_started_monotonic_ns=100,
                    host_deadline_monotonic_ns=100_000_100,
                )
                store.dispatch_attempt(
                    reservation,
                    authorization_clock=lambda: self.authorization_time,
                )

                with mock.patch.object(store, "_publish_artifact_payload") as publish:
                    with self.assertRaises(successor.ObserverEvidenceError):
                        store.store_source_artifact(
                            grant.grant_ref,
                            request_frame,
                            rejected_response,
                            reservation=reservation,
                            identity=self.identity,
                            fixture_identity_manifest=self._fixture_identity_manifest(),
                        )
                    publish.assert_not_called()
                self.assertEqual(store.snapshot().source_artifact_refs, ())

    def test_changed_manifest_permissions_are_rejected_before_storage(self):
        manifest = replace(self._fixture_identity_manifest(), privacy_display_names=())
        for grant in self.authorized_session.extension.attempt_grants:
            with self.subTest(scope=grant.source_artifact_scope):
                store = self._open_store(self.root / grant.source_artifact_scope)
                if grant.source_artifact_scope == "C5TerminalAddScanV1":
                    request, response = _terminal_add_scan_exchange(
                        self.identity, grant.authorized_job_run_id
                    )
                else:
                    request, response = _membership_exchange(self.identity)
                reservation, _ = self._begin_attempt(
                    store, grant.grant_ref, self.identity, request_frame=request
                )
                with mock.patch.object(store, "_publish_artifact_payload") as publish:
                    with self.assertRaises(successor.ObserverEvidenceError):
                        store.store_source_artifact(
                            grant.grant_ref, request, response, identity=self.identity,
                            reservation=reservation, fixture_identity_manifest=manifest,
                        )
                    publish.assert_not_called()
                self.assertEqual(store.snapshot().source_artifact_refs, ())

    def test_source_artifact_rejects_same_identity_with_different_dispatched_request(self) -> None:
        """Reject altered requests for both C5 source scopes before writing bytes."""
        for index, scope in enumerate(
            ("C5MembershipAndHostEvidenceV1", "C5TerminalAddScanV1")
        ):
            with self.subTest(scope=scope):
                store_root = self.root / f"changed-request-{index}"
                store_root.mkdir(mode=0o700, parents=True)
                store = private.ObserverEvidenceStore(
                    store_root, self.authorized_session, self.fixture.session_spec
                )
                grant = next(
                    item for item in self.authorized_session.extension.attempt_grants
                    if item.source_artifact_scope == scope
                )
                if scope == "C5MembershipAndHostEvidenceV1":
                    request_frame, response_frame = _membership_exchange(self.identity)
                else:
                    request_frame, response_frame = _terminal_add_scan_exchange(
                        self.identity, grant.authorized_job_run_id or "8" * 32
                    )
                reservation, _ = self._begin_attempt(
                    store, grant.grant_ref, self.identity, request_frame=request_frame
                )
                alternative_request = json.loads(request_frame[4:])
                alternative_request["remaining_budget_ms"] += (
                    -1 if scope == "C5MembershipAndHostEvidenceV1" else 1
                )
                altered_frame = _frame(alternative_request)

                with mock.patch.object(
                    store,
                    "_publish_artifact_payload",
                    wraps=store._publish_artifact_payload,
                ) as publication:
                    with self.assertRaises(successor.ObserverEvidenceError) as rejected:
                        store.store_source_artifact(
                            grant.grant_ref,
                            altered_frame,
                            response_frame,
                            reservation=reservation,
                            identity=self.identity,
                            fixture_identity_manifest=self._fixture_identity_manifest(),
                        )

                self.assertEqual(rejected.exception.code, "IntegrityConflict")
                publication.assert_not_called()
                self.assertEqual(store.snapshot().source_artifact_refs, ())

    def test_source_artifact_rejects_dispatched_length_mismatch_before_write(self) -> None:
        for index, scope in enumerate(
            ("C5MembershipAndHostEvidenceV1", "C5TerminalAddScanV1")
        ):
            with self.subTest(scope=scope):
                store_root = self.root / f"changed-dispatch-length-{index}"
                store_root.mkdir(mode=0o700, parents=True)
                store = private.ObserverEvidenceStore(
                    store_root, self.authorized_session, self.fixture.session_spec
                )
                grant = next(
                    item for item in self.authorized_session.extension.attempt_grants
                    if item.source_artifact_scope == scope
                )
                if scope == "C5MembershipAndHostEvidenceV1":
                    request_frame, response_frame = _membership_exchange(self.identity)
                else:
                    request_frame, response_frame = _terminal_add_scan_exchange(
                        self.identity, grant.authorized_job_run_id or "8" * 32
                    )
                original_append = store._append_locked

                def append_wrong_request_length(record_type, payload, **kwargs):
                    if record_type == "argus.observer.attempt-dispatch":
                        payload = {
                            **payload,
                            "request_body_bytes": payload["request_body_bytes"] + 1,
                        }
                    return original_append(record_type, payload, **kwargs)

                store._append_locked = append_wrong_request_length
                reservation, _ = self._begin_attempt(
                    store, grant.grant_ref, self.identity, request_frame=request_frame
                )
                with mock.patch.object(
                    store,
                    "_publish_artifact_payload",
                    wraps=store._publish_artifact_payload,
                ) as publication:
                    with self.assertRaises(successor.ObserverEvidenceError) as rejected:
                        store.store_source_artifact(
                            grant.grant_ref,
                            request_frame,
                            response_frame,
                            reservation=reservation,
                            identity=self.identity,
                            fixture_identity_manifest=self._fixture_identity_manifest(),
                        )

                self.assertEqual(rejected.exception.code, "IntegrityConflict")
                publication.assert_not_called()
                self.assertEqual(store.snapshot().source_artifact_refs, ())

    def test_prior_get_game_result_frames_are_persisted_and_privacy_checked(self) -> None:
        prior_id = "4" * 32
        fixture = make_authorized_session(
            Path(self.temporary_directory.name) / "prior-game-detail",
            prior_game_ids=(prior_id,),
            include_c5_terminal=True,
        )
        authorized = fixture.authorized_session
        grant = authorized.extension.attempt_grants[0]
        detail = {
            "gameId": prior_id,
            "platformId": "NintendoNes",
            "lifecycle": "Active",
            "hydrationState": "Hydrated",
            "fallbackTitle": "Approved fixture root",
            "memberships": [],
            "content": [],
            "availabilityState": "Available",
            "resolvedMetadata": None,
            "resolvedArtwork": None,
        }
        lookup = {
            "requestedGameId": prior_id,
            "result": {"kind": "Found", "game": detail},
        }
        request_frame, response_frame = _membership_exchange(
            self.identity,
            prior_game_ids=(prior_id,),
            prior_lookups=(lookup,),
        )
        observed = successor.parse_observer_success_exchange(
            request_frame,
            response_frame,
            expected_identity=self.identity,
            authorized_session=authorized,
            grant_ref=grant.grant_ref,
        )
        fixture_manifest = make_c5_prerequisites(
            observed, authorized_session=authorized
        )[2]
        store = private.ObserverEvidenceStore(
            self.root / "prior-game-detail-store",
            authorized,
            fixture.session_spec,
        )
        self._stores.append(store)
        reservation, _ = self._begin_attempt(
            store, grant.grant_ref, self.identity, request_frame=request_frame
        )
        binding = store.store_source_artifact(
            grant.grant_ref,
            request_frame,
            response_frame,
            reservation=reservation,
            identity=self.identity,
            fixture_identity_manifest=fixture_manifest,
        )
        store.finish_attempt(
            grant.grant_ref,
            self.identity,
            reservation=reservation,
            outcome="succeeded",
            host_finished_monotonic_ns=200,
            source_artifact_binding=binding,
        )
        resolved = store.resolve_source_artifact(
            grant.grant_ref,
            self.identity,
            artifact_ref=binding.artifact_ref,
            artifact_sha256=binding.artifact_sha256,
            fixture_identity_manifest=fixture_manifest,
        )
        self.assertEqual(resolved.prior_lookup_game_ids, (prior_id,))
        self.assertEqual(
            store._read_artifact_file(binding.artifact_ref, binding.artifact_bytes),
            request_frame + response_frame,
        )

    def test_prior_get_game_private_fields_are_rejected_before_publication(self) -> None:
        prior_id = "4" * 32
        fixture = make_authorized_session(
            Path(self.temporary_directory.name) / "prior-game-private-fields",
            prior_game_ids=(prior_id,),
            include_c5_terminal=True,
        )
        authorized = fixture.authorized_session
        grant = authorized.extension.attempt_grants[0]
        detail = {
            "gameId": prior_id,
            "platformId": "NintendoNes",
            "lifecycle": "Active",
            "hydrationState": "Hydrated",
            "fallbackTitle": "Approved fixture root",
            "memberships": [{
                "gameContentId": "5" * 32,
                "relationship": "Primary",
                "groupingBasis": "ExactContentIdentity",
                "groupingRevision": 1,
            }],
            "content": [{
                "gameContentId": "5" * 32,
                "platformId": "NintendoNes",
                "contentType": "CartridgeImage",
                "presence": "Available",
                "identification": "Identified",
                "sourceCount": 1,
                "identity": None,
                "provenance": None,
                "sources": [{
                    "sourceEntryId": "6" * 32,
                    "librarySourceId": "7" * 32,
                    "sourceDisplayName": "Approved fixture root",
                    "libraryRootId": "8" * 32,
                    "rootDisplayName": "Approved fixture root",
                    "safeLocationPresentation": "Fixture directory",
                }],
            }],
            "availabilityState": "Available",
            "resolvedMetadata": None,
            "resolvedArtwork": None,
        }
        lookup = {
            "requestedGameId": prior_id,
            "result": {"kind": "Found", "game": detail},
        }
        request_frame, response_frame = _membership_exchange(
            self.identity,
            prior_game_ids=(prior_id,),
            prior_lookups=(lookup,),
        )
        observed = successor.parse_observer_success_exchange(
            request_frame,
            response_frame,
            expected_identity=self.identity,
            authorized_session=authorized,
            grant_ref=grant.grant_ref,
        )
        fixture_manifest = make_c5_prerequisites(
            observed, authorized_session=authorized
        )[2]

        def metadata_with_unapproved_context() -> dict[str, object]:
            return {
                "displayTitle": None,
                "sortTitle": None,
                "description": "Unapproved bounded metadata",
                "releaseDate": None,
                "developers": [],
                "publishers": [],
                "genres": [],
                "presentationRegion": None,
                "presentationLanguages": [],
                "fieldProvenance": [],
                "resolutionRevision": 1,
                "resolvedAt": 1,
                "providerId": None,
            }

        mutations = (
            ("fixture_title", lambda value: value.update(
                fallbackTitle="Unapproved fixture title"
            )),
            ("fixture_location", lambda value: value["content"][0]["sources"][0].update(
                safeLocationPresentation="Unapproved fixture path"
            )),
            ("nested_metadata", lambda value: value.update(
                resolvedMetadata=metadata_with_unapproved_context()
            )),
        )
        for index, (name, mutate_detail) in enumerate(mutations):
            with self.subTest(name=name):
                store_root = self.root / f"prior-game-privacy-{index}"
                store_root.mkdir(mode=0o700, parents=True)
                store = private.ObserverEvidenceStore(
                    store_root, authorized, fixture.session_spec
                )
                self._stores.append(store)
                altered_response = json.loads(response_frame[4:])
                altered_detail = json.loads(json.dumps(detail))
                mutate_detail(altered_detail)
                altered_response["outcome"]["result"]["priorLookups"][0][
                    "result"
                ]["game"] = altered_detail
                rejected_frame = _frame(altered_response)
                reservation, _ = self._begin_attempt(
                    store,
                    grant.grant_ref,
                    self.identity,
                    request_frame=request_frame,
                )

                with mock.patch.object(
                    store,
                    "_publish_artifact_payload",
                    wraps=store._publish_artifact_payload,
                ) as publication:
                    with self.assertRaises(
                        successor.ObserverEvidenceError
                    ) as rejected:
                        store.store_source_artifact(
                            grant.grant_ref,
                            request_frame,
                            rejected_frame,
                            reservation=reservation,
                            identity=self.identity,
                            fixture_identity_manifest=fixture_manifest,
                        )

                self.assertEqual(rejected.exception.code, "IncompleteEvidence")
                publication.assert_not_called()
                self.assertEqual(store.snapshot().source_artifact_refs, ())

    def test_baseline_must_exist_when_its_result_is_recorded(self):
        store, grant, _, terminal, _, _, _, sources = self._prepare_candidate_inputs(
            baseline_offset_seconds=60
        )
        baseline = next(item for item in sources if item.source_kind == "fixture-baseline")
        with mock.patch.object(store, "_publish_artifact_payload") as publish:
            with self.assertRaises(successor.ObserverEvidenceError):
                store.store_host_source_artifact(
                    grant.grant_ref, self.identity, baseline, terminal=terminal
                )
            publish.assert_not_called()

    def test_candidate_publication_keeps_oracle_publication_and_durable_identity_separate(self) -> None:
        store, grant, oracle, bindings = self._prepare_candidate()
        publication = store.publish_candidate(
            grant.grant_ref,
            self.identity,
            oracle,
            host_source_artifact_bindings=bindings,
        )
        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "PASSED")
        self.assertEqual(publication.durable_candidate_outcome, "PASSED")
        self.assertEqual(publication.publication_status, private.PublicationStatus.PUBLISHED)
        self.assertTrue(publication.durability_verified)
        self.assertIs(type(publication.durable_receipt_identity), private.DurableReceiptIdentity)
        self.assertEqual(
            store.find_candidate_receipt(grant.grant_ref, self.identity.attempt_id),
            publication.durable_receipt_identity,
        )

    def test_candidate_executor_resolves_authorized_source_before_durable_publication(self) -> None:
        (
            store, grant, observation, terminal, baseline, manifest_value, window
        , host_sources) = self._prepare_candidate_inputs()
        executor = private.ObserverCandidateExecutor(
            self.authorized_session, store
        )

        publication = executor.execute(
            grant.grant_ref,
            self.identity,
            observation,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
            host_sources=host_sources,
        )

        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "PASSED")
        self.assertEqual(publication.durable_candidate_outcome, "PASSED")
        self.assertEqual(
            publication.publication_status, private.PublicationStatus.PUBLISHED
        )
        self.assertTrue(publication.durability_verified)
        self.assertIs(type(publication.durable_receipt_identity), private.DurableReceiptIdentity)

    def test_admission_window_blocks_unpaired_intervening_operation(self) -> None:
        mutation_id = next(
            operation.operation_id
            for operation in self.authorized_session.authorization.operations
            if operation.category.value != "read_only"
        )
        (
            store, grant, observation, terminal, baseline, manifest_value, window,
            host_sources,
        ) = self._prepare_candidate_inputs(
            intervening_operation_id=mutation_id,
            include_intervening_result=False,
        )

        publication = private.ObserverCandidateExecutor(
            self.authorized_session, store
        ).execute(
            grant.grant_ref,
            self.identity,
            observation,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
            host_sources=host_sources,
        )

        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "BLOCKED")
        self.assertEqual(publication.publication_status, private.PublicationStatus.UNCERTAIN)
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)

    def test_admission_window_blocks_omitted_required_operation_pair(self) -> None:
        terminal_grant = next(
            grant for grant in self.authorized_session.extension.attempt_grants
            if grant.source_artifact_scope == "C5TerminalAddScanV1"
        )
        membership_grant = next(
            grant for grant in self.authorized_session.extension.attempt_grants
            if grant.observer_operation == "AllActiveLibraryMembership"
        )
        operations = tuple(
            operation.operation_id
            for operation in self.authorized_session.authorization.operations
        )
        terminal_index = operations.index(terminal_grant.operation_id)
        membership_index = operations.index(membership_grant.operation_id)
        self.assertLess(terminal_index + 1, membership_index)
        omitted_operation_id = operations[terminal_index + 1]
        (
            store, grant, observation, terminal, baseline, manifest_value, window,
            host_sources,
        ) = self._prepare_candidate_inputs(omit_operation_id=omitted_operation_id)

        publication = private.ObserverCandidateExecutor(
            self.authorized_session, store
        ).execute(
            grant.grant_ref,
            self.identity,
            observation,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
            host_sources=host_sources,
        )

        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "BLOCKED")
        self.assertEqual(
            publication.publication_status, private.PublicationStatus.UNCERTAIN
        )
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)

    def test_admission_window_does_not_trust_empty_mutation_list(self) -> None:
        mutation_id = next(
            operation.operation_id
            for operation in self.authorized_session.authorization.operations
            if operation.category.value != "read_only"
        )
        (
            store, grant, observation, terminal, baseline, manifest_value, window,
            host_sources,
        ) = self._prepare_candidate_inputs(
            intervening_operation_id=mutation_id,
        )

        publication = private.ObserverCandidateExecutor(
            self.authorized_session, store
        ).execute(
            grant.grant_ref,
            self.identity,
            observation,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
            host_sources=host_sources,
        )

        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "BLOCKED")
        self.assertEqual(publication.publication_status, private.PublicationStatus.UNCERTAIN)
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)

    def test_admission_window_blocks_unresolved_operation_result(self) -> None:
        source_operation_ids = {
            operation.operation_id
            for observation in (
                "scan_admission", "terminal_scan", "job_status",
                "library_complete_membership",
            )
            for operation in self.authorized_session.authorization.operations
            if dict(operation.arguments).get("observation") == observation
        }
        unresolved_read_id = next(
            operation.operation_id
            for operation in self.authorized_session.authorization.operations
            if operation.category.value == "read_only"
            and operation.operation_id not in source_operation_ids
        )
        (
            store, grant, observation, terminal, baseline, manifest_value, window,
            host_sources,
        ) = self._prepare_candidate_inputs(
            intervening_operation_id=unresolved_read_id,
            intervening_result_outcome=evidence.AssertionOutcome.FAILED,
        )

        publication = private.ObserverCandidateExecutor(
            self.authorized_session, store
        ).execute(
            grant.grant_ref,
            self.identity,
            observation,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
            host_sources=host_sources,
        )

        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "BLOCKED")
        self.assertEqual(publication.publication_status, private.PublicationStatus.UNCERTAIN)
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)

    def test_admission_window_requires_exact_terminal_observation_time(self) -> None:
        (
            store, grant, observation, terminal, baseline, manifest_value, window,
            host_sources,
        ) = self._prepare_candidate_inputs(terminal_observation_offset_ns=1)

        publication = private.ObserverCandidateExecutor(
            self.authorized_session, store
        ).execute(
            grant.grant_ref,
            self.identity,
            observation,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
            host_sources=host_sources,
        )

        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "BLOCKED")
        self.assertEqual(publication.publication_status, private.PublicationStatus.FAILED)
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)

    def test_admission_window_head_must_match_verified_snapshot_prefix(self) -> None:
        (
            store, grant, _observation, terminal, _baseline, _manifest_value, window,
            _host_sources,
        ) = self._prepare_candidate_inputs()

        with self.assertRaises(successor.ObserverEvidenceError):
            store._verify_admission_window_ledger(
                replace(window, ledger_head_sha256="f" * 64),
                terminal=terminal,
                membership_grant=grant,
            )

    def test_candidate_executor_without_persistence_keeps_only_pure_oracle_result(self) -> None:
        (
            _store, grant, observation, terminal, baseline, manifest_value, window
        , _host_sources) = self._prepare_candidate_inputs()
        executor = private.ObserverCandidateExecutor(
            self.authorized_session, None
        )

        publication = executor.execute(
            grant.grant_ref,
            self.identity,
            observation,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
        )

        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "BLOCKED")
        self.assertIsNone(publication.durable_candidate_outcome)
        self.assertEqual(publication.publication_status, private.PublicationStatus.FAILED)
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)

    def test_candidate_executor_source_resolution_failure_does_not_claim_a_receipt(self) -> None:
        (
            store, grant, observation, terminal, baseline, manifest_value, window
        , host_sources) = self._prepare_candidate_inputs()
        executor = private.ObserverCandidateExecutor(
            self.authorized_session, store
        )
        with mock.patch.object(
            store,
            "resolve_source_artifact",
            side_effect=successor.ObserverEvidenceError("IntegrityConflict", "Read"),
        ):
            publication = executor.execute(
                grant.grant_ref,
                self.identity,
                observation,
                terminal=terminal,
                fixture_baseline=baseline,
                fixture_identity_manifest=manifest_value,
                admission_window=window,
            host_sources=host_sources,
            )

        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "BLOCKED")
        self.assertIsNone(publication.durable_candidate_outcome)
        self.assertEqual(publication.publication_status, private.PublicationStatus.FAILED)
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)
        self.assertIsNone(
            store.find_candidate_receipt(grant.grant_ref, self.identity.attempt_id)
        )

    def test_candidate_executor_uncertain_publication_keeps_durable_identity_unverified(self) -> None:
        (
        store, grant, observation, terminal, baseline, manifest_value, window, host_sources
        ) = self._prepare_candidate_inputs()
        executor = private.ObserverCandidateExecutor(
            self.authorized_session, store
        )
        original_transition = evidence_storage._transition

        def crash(stage: str) -> None:
            if stage == "observer_after_record_sync_before_head":
                raise RuntimeError("simulated interruption")
            original_transition(stage)

        with mock.patch.object(evidence_storage, "_transition", side_effect=crash):
            publication = executor.execute(
                grant.grant_ref,
                self.identity,
                observation,
                terminal=terminal,
                fixture_baseline=baseline,
                fixture_identity_manifest=manifest_value,
                admission_window=window,
            host_sources=host_sources,
            )

        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "BLOCKED")
        self.assertIsNone(publication.durable_candidate_outcome)
        self.assertEqual(
            publication.publication_status, private.PublicationStatus.UNCERTAIN
        )
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)

    def test_uncertain_candidate_before_head_advance_blocks_without_durable_claim(self) -> None:
        store, grant, oracle, bindings = self._prepare_candidate()
        original_transition = evidence_storage._transition

        def crash(stage: str) -> None:
            if stage == "observer_after_record_sync_before_head":
                raise RuntimeError("simulated interruption")
            original_transition(stage)

        with mock.patch.object(evidence_storage, "_transition", side_effect=crash):
            publication = store.publish_candidate(
                grant.grant_ref,
                self.identity,
                oracle,
                host_source_artifact_bindings=bindings,
            )
        self.assertEqual(publication.oracle_outcome, oracle.outcome)
        self.assertEqual(publication.candidate_outcome, "BLOCKED")
        self.assertIsNone(publication.durable_candidate_outcome)
        self.assertEqual(publication.publication_status, private.PublicationStatus.UNCERTAIN)
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)
        with self.assertRaises(successor.ObserverEvidenceError):
            store.find_candidate_receipt(grant.grant_ref, self.identity.attempt_id)

    def test_candidate_synced_head_is_returned_only_after_recovery_verifies_it(self) -> None:
        store, grant, oracle, bindings = self._prepare_candidate()
        original_transition = evidence_storage._transition

        def crash(stage: str) -> None:
            if stage == "observer_after_head_sync":
                raise RuntimeError("simulated interruption after anchor sync")
            original_transition(stage)

        with mock.patch.object(evidence_storage, "_transition", side_effect=crash):
            publication = store.publish_candidate(
                grant.grant_ref,
                self.identity,
                oracle,
                host_source_artifact_bindings=bindings,
            )
        self.assertEqual(publication.publication_status, private.PublicationStatus.UNCERTAIN)
        self.assertIsNone(publication.durable_candidate_outcome)
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)

        reopened = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        recovered = reopened.find_candidate_receipt(grant.grant_ref, self.identity.attempt_id)
        self.assertIs(type(recovered), private.DurableReceiptIdentity)
        self.assertEqual(recovered.record_type, "argus.observer.c5-membership-candidate")

    def test_candidate_publication_failure_preserves_pure_oracle_result_but_blocks(self) -> None:
        store = private.ObserverEvidenceStore(
            self.root, self.authorized_session, self.fixture.session_spec
        )
        observation = successor.ObserverMembershipObservation(
            identity=self.identity,
            session_id=self.authorized_session.extension.session_id,
            session_authorization_sha256=self.authorized_session.extension.session_authorization_sha256,
            extension_sha256=self.authorized_session.extension.extension_sha256,
            owner_approval_sha256=self.authorized_session.extension.owner_approval_sha256,
            observer_approval_sha256=self.authorized_session.extension.observer_approval_sha256,
            fixture_manifest_sha256=self.authorized_session.authorization.fixture_manifest_sha256,
            fixture_identity_manifest_sha256=self.authorized_session.extension.attempt_grants[0].fixture_identity_manifest_sha256,
            oracle_contract_sha256=self.authorized_session.extension.attempt_grants[0].oracle_contract_sha256,
            grant_ref=self.authorized_session.extension.attempt_grants[0].grant_ref,
            operation_id=self.authorized_session.extension.attempt_grants[0].operation_id,
            assertion_key="C5.backend-membership.complete",
            source_artifact_scope="C5MembershipExchangeV1",
            request_sha256="a" * 64,
            response_sha256="b" * 64,
            observer_started_elapsed_realtime_ms=1,
            observer_finished_elapsed_realtime_ms=2,
            identity_membership_revision=1,
            query_contract_version=1,
            page_count=1,
            game_ids=("c" * 32,),
            member_identity_groups=((("NintendoNes", "CartridgeImage", "sha256-v1", 1, "d" * 64),),),
            member_contradictions=0,
            prior_lookup_contradictions=0,
            _seal=successor._OBSERVER_AUTHORIZATION_SEAL,
        )
        oracle = successor._c5_outcome("PASSED", "complete_membership_matches_pinned_fixture", observation)
        publication = store.publish_candidate(
            self.authorized_session.extension.attempt_grants[0].grant_ref,
            self.identity,
            oracle,
        )
        self.assertEqual(publication.oracle_outcome, "PASSED")
        self.assertEqual(publication.candidate_outcome, "BLOCKED")
        self.assertIsNone(publication.durable_candidate_outcome)
        self.assertEqual(publication.publication_status, private.PublicationStatus.FAILED)
        self.assertFalse(publication.durability_verified)
        self.assertIsNone(publication.durable_receipt_identity)

    def test_publication_and_oracle_outcomes_have_separate_types(self) -> None:
        self.assertTrue(hasattr(private, "ObserverCandidatePublication"))
        self.assertTrue(hasattr(private, "PublicationStatus"))
        self.assertTrue(hasattr(private, "DurableReceiptIdentity"))

    def test_maximum_width_legal_failure_receipt_and_record_fit_approved_bounds(self) -> None:
        prior_game_ids = tuple(f"{value:032x}" for value in range(1, 257))
        fixture = make_authorized_session(
            Path(self.temporary_directory.name) / "maximum-width-auth",
            prior_game_ids=prior_game_ids,
            grant_ref="g" * 256,
        )
        store = private.ObserverEvidenceStore(
            self.root / "maximum-width-store",
            fixture.authorized_session,
            fixture.session_spec,
        )
        grant = fixture.authorized_session.extension.attempt_grants[0]
        identity = successor.ObserverWireIdentity(
            request_id="1" * 32,
            connection_id="2" * 32,
            attempt_id="3" * 32,
        )
        request_frame = _frame(
            {
                "protocol_id": successor.PROTOCOL_ID,
                "protocol_version": successor.PROTOCOL_VERSION,
                "request_id": identity.request_id,
                "connection_id": identity.connection_id,
                "attempt_id": identity.attempt_id,
                "remaining_budget_ms": successor.MEMBERSHIP_MAX_REQUEST_BUDGET_MS,
                "operation": {
                    "kind": grant.observer_operation,
                    "prior_game_ids": list(grant.authorized_prior_game_ids),
                },
            }
        )
        started_ns = 2**64 - 1 - 90_000_000_000
        deadline_ns = 2**64 - 1
        finished_ns = deadline_ns
        reservation, dispatch = self._begin_attempt(
            store,
            grant.grant_ref,
            identity,
            started_ns=started_ns,
            deadline_ns=deadline_ns,
            request_frame=request_frame,
        )
        application_error = {
            "code": "ARGUS.V1." + "A" * 247,
            "category": "persistence",
            "severity": "Fatal",
            "recoverability": "ManualIntervention",
            "retryPolicy": "UserInitiated",
            "messageKey": "errors." + "a" * 249,
            "traceId": "7" * 32,
            "safeContext": [
                {"field": "stage", "value": "persistence"},
                {"field": "path_class", "value": "standard_application_data"},
                {"field": "migration_count", "value": "4294967295"},
                {"field": "schema_version", "value": "4294967295"},
                {"field": "migration_outcome", "value": "applied"},
                {"field": "application_version", "value": "v" * 256},
                {"field": "backend_version", "value": "w" * 256},
                {"field": "platform", "value": "windows"},
                {"field": "architecture", "value": "aarch64"},
                {"field": "technical_class", "value": "internal"},
                {"field": "failure_role", "value": "primary"},
                {"field": "settings_domain", "value": "appearance"},
                {"field": "persisted_settings_reason", "value": "missing"},
            ],
        }
        response_frame = _frame(
            {
                "protocol_id": successor.PROTOCOL_ID,
                "protocol_version": successor.PROTOCOL_VERSION,
                "request_id": identity.request_id,
                "connection_id": identity.connection_id,
                "attempt_id": identity.attempt_id,
                "outcome": {
                    "kind": "Failure",
                    "code": "ApplicationFailure",
                    "stage": "Read",
                    "applicationError": application_error,
                },
            }
        )
        parsed_failure = successor.parse_observer_failure_exchange(
            request_frame,
            response_frame,
            expected_identity=identity,
            authorized_session=fixture.authorized_session,
            grant_ref=grant.grant_ref,
        )
        application_receipt = store.failure_receipt(
            fixture.authorized_session,
            grant,
            identity,
            provenance=store.receipt_provenance,
            failure=parsed_failure,
            host_started_monotonic_ns=started_ns,
            host_deadline_monotonic_ns=deadline_ns,
            host_finished_monotonic_ns=finished_ns,
        )
        response_hasher = hashlib.sha256()
        response_hasher.update(
            struct.pack(">I", successor.RESPONSE_BODY_MAX_BYTES)
        )
        response_chunk = bytes(64 * 1024)
        for _ in range(
            successor.RESPONSE_BODY_MAX_BYTES // len(response_chunk)
        ):
            response_hasher.update(response_chunk)
        transport_failure = successor.host_attempt_failure_observation(
            fixture.authorized_session,
            grant.grant_ref,
            identity,
            code="TimedOut",
            stage="Read",
            request_frame=request_frame,
            response_frame_sha256=response_hasher.hexdigest(),
            response_body_bytes=successor.RESPONSE_BODY_MAX_BYTES,
        )
        transport_receipt = store.failure_receipt(
            fixture.authorized_session,
            grant,
            identity,
            provenance=store.receipt_provenance,
            failure=transport_failure,
            host_started_monotonic_ns=started_ns,
            host_deadline_monotonic_ns=deadline_ns,
            host_finished_monotonic_ns=finished_ns,
        )

        def serialize_record(receipt: dict[str, object]) -> tuple[bytes, bytes]:
            record = {
                "record_type": "argus.observer.evidence-record",
                "record_version": 1,
                "session_id": fixture.session_id,
                "sequence": dispatch.sequence + 1,
                "previous_record_sha256": dispatch.record_sha256,
                "binding": store.binding,
                "payload": receipt,
            }
            record["record_sha256"] = hashlib.sha256(
                private._canonical(record)
            ).hexdigest()
            return private._canonical(record), private._slot_bytes(record)

        receipts = (application_receipt, transport_receipt)
        serialized_receipts = tuple(private._canonical(item) for item in receipts)
        serialized_records = tuple(serialize_record(item) for item in receipts)
        self.assertEqual(tuple(map(len, serialized_receipts)), (3321, 1492))
        self.assertEqual(
            tuple(len(item[0]) for item in serialized_records), (4781, 2952)
        )
        max_receipt_index = max(
            range(len(receipts)), key=lambda index: len(serialized_receipts[index])
        )
        max_receipt = receipts[max_receipt_index]
        max_receipt["host_finished_monotonic_ns"] = (1 << 64) - 2
        max_record, max_slot = serialized_records[max_receipt_index]
        self.assertEqual(max_receipt_index, 0)
        self.assertEqual(grant.grant_ref, "g" * 256)
        self.assertEqual(
            len(grant.authorized_prior_game_ids), successor.MEMBERSHIP_MAX_PRIOR_IDS
        )
        self.assertLessEqual(
            max(map(len, serialized_receipts)), private.FAILURE_RECEIPT_MAX_BYTES
        )
        self.assertLessEqual(
            max(map(lambda item: len(item[0]), serialized_records)),
            private.RECORD_SLOT_BYTES - 4,
        )
        self.assertEqual(len(max_slot), private.RECORD_SLOT_BYTES)
        self.assertNotIn(b"credential", serialized_receipts[max_receipt_index].lower())
        self.assertNotIn(b"cursor", serialized_receipts[max_receipt_index].lower())

        durable = store.finish_attempt(
            grant.grant_ref,
            identity,
            reservation=reservation,
            outcome="failed",
            failure_receipt=max_receipt,
        )
        self.assertEqual(durable.sequence, 1)
        self.assertEqual(store.snapshot().record_count, 2)
        self.assertLessEqual(len(max_record), private.RECORD_SLOT_BYTES - 4)


if __name__ == "__main__":
    unittest.main()
