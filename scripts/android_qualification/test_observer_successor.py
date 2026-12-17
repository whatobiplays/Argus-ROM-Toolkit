"""Tests for the inactive ObserverV1 successor evidence boundary."""

from __future__ import annotations

import importlib.util
import json
import hashlib
import inspect
import tempfile
import struct
import unittest
from dataclasses import dataclass
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

from scripts.android_qualification import _observer_successor as successor
from scripts.android_qualification import evidence
from scripts.android_qualification import manifest
from scripts.android_qualification import test_library_interactions


@dataclass(frozen=True)
class AuthorizedSessionFixture:
    authorized_session: successor.ObserverAuthorizedSession
    authorization: manifest.SessionAuthorization
    owner_approval: manifest.OwnerApproval
    session_spec: evidence.SessionSpec
    session_id: str
    extension_path: Path
    extension_approval_path: Path
    extension_bytes: bytes
    extension_approval_bytes: bytes


def _write_private(path: Path, document: object) -> bytes:
    encoded = json.dumps(
        document, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).encode("ascii")
    path.write_bytes(encoded)
    path.chmod(0o600)
    return encoded


def _fixture_identity_fields(authorization: manifest.SessionAuthorization) -> dict[str, object]:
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
    return {
        "fixture_manifest_sha256": authorization.fixture_manifest_sha256,
        "fixture_set_sha256": "d" * 64,
        "fixture_byte_inventory_sha256": "e" * 64,
        "oracle_contract_sha256": "b" * 64,
        "canonicalization_id": successor.C5_IDENTITY_CANONICALIZATION_V1,
        "identity_scheme_revision": 1,
        "relationship_facts": relationship_facts,
        "identity_groups": identity_groups,
        "fixture_privacy_values": fixture_privacy_values,
    }


def make_authorized_session(
    root: Path,
    *,
    prior_game_ids: tuple[str, ...] = (),
    grant_ref: str = "c5-membership-attempt-1",
    observer_operation: str = "AllActiveLibraryMembership",
    target_ref_suffix: str = "b" * 32,
    include_c5_terminal: bool = False,
    opaque_operation_ids: bool = False,
) -> AuthorizedSessionFixture:
    root.mkdir(mode=0o700, exist_ok=True)
    root.chmod(0o700)
    authorization_path = root / "session-authorization.json"
    authorization_document = test_library_interactions._issue27_authorization_document()
    authorization_document["target"]["target_ref"] = "target-" + target_ref_suffix
    if opaque_operation_ids:
        authorization_document["plan"]["scenario_ids"] = [
            "scenario-"
            + hashlib.sha256(b"observer-successor-test-scenario").hexdigest()[:32]
        ]
        for index, operation in enumerate(authorization_document["operations"]):
            operation["operation_id"] = "operation-" + hashlib.sha256(
                f"observer-test-operation-{index}".encode("ascii")
            ).hexdigest()[:32]
    _write_private(
        authorization_path,
        authorization_document,
    )
    authorization = manifest._load_library_interaction_authorization(
        authorization_path
    )
    now = authorization.issued_at + timedelta(seconds=1)
    owner_approval_path = root / "owner-approval.json"
    owner_approval_document = {
        "schema_version": 1,
        "authorization_sha256": authorization.canonical_sha256,
        "owner_identity": authorization.owner_identity,
        "valid_from_utc": authorization.issued_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "valid_until_utc": authorization.session_deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _write_private(owner_approval_path, owner_approval_document)
    owner_approval = manifest.load_owner_approval(
        owner_approval_path, authorization, now=now
    )
    grant_configuration = {
        "Readiness": (
            "scan_admission",
            "AND-04-12",
            {"kind": "Readiness"},
            None,
        ),
        "GetJob": (
            "job_status",
            "AND-04-14",
            {"kind": "GetJob", "job_run_id": "a" * 32},
            None,
        ),
        "RetainedLibraryRefreshHistory": (
            "terminal_scan",
            "AND-04-15",
            {"kind": "RetainedLibraryRefreshHistory"},
            None,
        ),
        "AllActiveLibraryMembership": (
            "library_complete_membership",
            "C5.backend-membership.complete",
            {
                "kind": "AllActiveLibraryMembership",
                "prior_game_ids": list(prior_game_ids),
            },
            "C5MembershipAndHostEvidenceV1",
        ),
    }
    operation_scope, assertion_key, request_scope, source_artifact_scope = (
        grant_configuration[observer_operation]
    )
    authorized_operation = next(
        item for item in authorization.operations
        if dict(item.arguments).get("observation") == operation_scope
    )
    session_id = "9" * 32
    fixture_identity_manifest_sha256 = "a" * 64
    if include_c5_terminal:
        fixture_identity_manifest_sha256 = hashlib.sha256(
            successor.canonical_c5_source_bytes(_fixture_identity_fields(authorization))
        ).hexdigest()
    attempt_grants = [{
        "grant_ref": grant_ref,
        "operation_id": authorized_operation.operation_id,
        "operation_scope": operation_scope,
        "assertion_key": assertion_key,
        "observer_operation": observer_operation,
        "request_scope": request_scope,
        "source_artifact_scope": source_artifact_scope,
        "fixture_identity_manifest_sha256": (
            fixture_identity_manifest_sha256 if source_artifact_scope is not None else None
        ),
        "oracle_contract_sha256": (
            "b" * 64 if source_artifact_scope is not None else None
        ),
    }]
    if include_c5_terminal:
        if observer_operation != "AllActiveLibraryMembership":
            raise AssertionError("C5 terminal grants require a membership grant")
        get_job_operation = next(
            item for item in authorization.operations
            if dict(item.arguments).get("observation") == "job_status"
        )
        attempt_grants.append({
            "grant_ref": "c5-terminal-attempt-1",
            "operation_id": get_job_operation.operation_id,
            "operation_scope": "job_status",
            "assertion_key": "C5.backend-membership.complete",
            "observer_operation": "GetJob",
            "request_scope": {
                "kind": "GetJob",
                "job_run_id": "8" * 32,
            },
            "source_artifact_scope": "C5TerminalAddScanV1",
            "fixture_identity_manifest_sha256": fixture_identity_manifest_sha256,
            "oracle_contract_sha256": "b" * 64,
        })
    extension_document = {
        "record_type": "argus.observer.authorization-extension",
        "record_version": 1,
        "session_id": session_id,
        "session_authorization_sha256": authorization.canonical_sha256,
        "attempt_count": len(attempt_grants),
        "attempt_grants": attempt_grants,
    }
    extension_path = root / "observer-authorization-extension.json"
    extension_bytes = _write_private(extension_path, extension_document)
    approval_document = {
        "record_type": "argus.observer.authorization-approval",
        "record_version": 1,
        "session_authorization_sha256": authorization.canonical_sha256,
        "extension_sha256": hashlib.sha256(extension_bytes).hexdigest(),
        "owner_approval_sha256": owner_approval._source_bytes_sha256,
        "owner_identity": authorization.owner_identity,
        "valid_from_utc": authorization.issued_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "valid_until_utc": authorization.session_deadline.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "approval_ref": "observer-extension-owner-approval",
    }
    extension_approval_path = root / "observer-authorization-approval.json"
    approval_bytes = _write_private(extension_approval_path, approval_document)
    authorized_session = successor.load_observer_authorization_extension(
        extension_path,
        extension_approval_path,
        authorization,
        owner_approval,
        session_id,
        now=now,
    )
    session_spec = evidence.SessionSpec(
        session_id=session_id,
        scenario_id=authorization.scenario_ids[0],
        artifact=evidence.ArtifactPin(
            "artifact-" + "a" * 32,
            authorization.apk_sha256,
            evidence.ArtifactClass.QUALIFICATION_VARIANT,
        ),
        authorization=evidence.AuthorizationPin(1, authorization.canonical_sha256),
        fixtures=evidence.FixturePin(
            1, authorization.fixture_manifest_sha256, "corpus-" + "c" * 32
        ),
        plan=evidence.PlanPin("plan-" + "d" * 32, 1, authorization.plan_sha256),
        rules=evidence.AcceptanceRulesPin(
            "rules-" + "e" * 32, "1.0.0", authorization.rules_sha256
        ),
        environment=evidence.EnvironmentPin(
            evidence.Platform.ANDROID,
            "android-test",
            "environment-" + "f" * 32,
            authorization.target_ref,
        ),
        review_requirements=evidence.ReviewRequirements((), True, True, False),
    )
    return AuthorizedSessionFixture(
        authorized_session,
        authorization,
        owner_approval,
        session_spec,
        session_id,
        extension_path,
        extension_approval_path,
        extension_bytes,
        approval_bytes,
    )


def make_c5_prerequisites(
    observation: successor.ObserverMembershipObservation,
    *,
    authorized_session: successor.ObserverAuthorizedSession,
    intact: bool = True,
    mutations: tuple[str, ...] = (),
    cleanup_started: int | None = 400,
    manifest_digest: str | None = None,
) -> tuple[object, object, object, object]:
    def source_ref(label: str) -> str:
        return hashlib.sha256(("c5-source:" + label).encode("ascii")).hexdigest()[:48]

    identity_digest = manifest_digest or observation.fixture_identity_manifest_sha256
    add_scan_operation_ids = tuple(
        operation.operation_id
        for operation in authorized_session.authorization.operations
        if dict(operation.arguments).get("action") == "add_and_scan"
    )
    if len(add_scan_operation_ids) != 1:
        raise AssertionError("the fixture authorization must contain one Add & Scan operation")
    baseline = successor.C5FixtureBaselineObservation(
        session_id=observation.session_id,
        session_authorization_sha256=observation.session_authorization_sha256,
        fixture_manifest_sha256=observation.fixture_manifest_sha256,
        fixture_set_sha256="d" * 64,
        fixture_byte_inventory_sha256="e" * 64,
        source_ref=source_ref("fixture-baseline"),
        source_sha256="e" * 64,
        intact=intact,
        verified_at_utc=authorized_session.authorization.issued_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        _seal=successor._C5_SOURCE_SEAL,
    )
    identity_bytes = successor.canonical_c5_source_bytes({
        **_fixture_identity_fields(authorized_session.authorization),
        "record_type": "argus.observer.c5-fixture-identity-manifest",
        "record_version": successor.C5_FIXTURE_IDENTITY_MANIFEST_VERSION,
        "session_id": observation.session_id,
        "session_authorization_sha256": observation.session_authorization_sha256,
        "authorization_extension_sha256": observation.extension_sha256,
        "owner_approval_sha256": observation.owner_approval_sha256,
        "fixture_identity_manifest_sha256": observation.fixture_identity_manifest_sha256,
        "verifier_identity": "fixture-verifier",
        "verifier_version": "1.0.0",
    })
    identity_manifest = replace(
        successor.parse_c5_fixture_identity_source(
            identity_bytes, authorized_session=authorized_session, grant_ref=observation.grant_ref
        ),
        source_ref=source_ref("fixture-identity"),
        fixture_identity_manifest_sha256=identity_digest,
    )
    terminal_grant = next(
        grant for grant in authorized_session.extension.attempt_grants
        if grant.observer_operation == "GetJob"
        and grant.source_artifact_scope == "C5TerminalAddScanV1"
    )
    scan_run = successor.C5ScanRunObservation(
        scan_run_id="6" * 32,
        job_run_id=terminal_grant.authorized_job_run_id or "8" * 32,
        library_root_id="9" * 32,
        status="complete",
        started_at_ms=10,
        completed_at_ms=20,
        _seal=successor._C5_SOURCE_SEAL,
    )
    terminal = successor.C5TerminalAddScanObservation(
        session_id=observation.session_id,
        session_authorization_sha256=observation.session_authorization_sha256,
        operation_id=add_scan_operation_ids[0],
        job_run_id=terminal_grant.authorized_job_run_id or "8" * 32,
        terminal_scan_state="completed",
        observer_attempt_id="7" * 32,
        observer_response_sha256="6" * 64,
        source_ref=source_ref("terminal"),
        grant_ref=terminal_grant.grant_ref,
        observer_request_sha256="9" * 64,
        source_sha256="6" * 64,
        source_record_sha256="5" * 64,
        operation_type="library_scan",
        observer_operation_id=terminal_grant.operation_id,
        requested_root_ids=("9" * 32, "a" * 32),
        admitted_root_ids=("9" * 32,),
        excluded_root_ids=("a" * 32,),
        scan_runs=(scan_run,),
        observer_started_elapsed_realtime_ms=100,
        observer_finished_elapsed_realtime_ms=120,
        _seal=successor._C5_SOURCE_SEAL,
    )
    window = successor.C5HostAdmissionWindow(
        session_id=observation.session_id,
        session_authorization_sha256=observation.session_authorization_sha256,
        membership_attempt_id=observation.identity.attempt_id,
        terminal_observed_host_monotonic_ns=120,
        membership_started_host_monotonic_ns=200,
        membership_finished_host_monotonic_ns=300,
        cleanup_started_host_monotonic_ns=cleanup_started,
        membership_mutation_operation_ids=mutations,
        source_ref=source_ref("host-window"),
        source_sha256="5" * 64,
        terminal_operation_id=terminal.operation_id,
        terminal_observer_operation_id=terminal.observer_operation_id,
        terminal_grant_ref=terminal_grant.grant_ref,
        terminal_attempt_id=terminal.observer_attempt_id,
        terminal_job_run_id=terminal.job_run_id,
        membership_operation_id=observation.operation_id,
        ledger_session_id=authorized_session.extension.session_id,
        ledger_record_count=3,
        ledger_head_sha256="f" * 64,
        terminal_record_sequence=2,
        membership_record_sequence=3,
        _seal=successor._C5_SOURCE_SEAL,
    )
    return terminal, baseline, identity_manifest, window


class ObserverSuccessorModuleTests(unittest.TestCase):
    def test_successor_evidence_module_is_available(self) -> None:
        module = importlib.util.find_spec(
            "scripts.android_qualification._observer_successor"
        )

        self.assertIsNotNone(module)

    def test_inactive_authorization_extension_loader_is_available(self) -> None:
        self.assertTrue(callable(getattr(
            successor, "load_observer_authorization_extension", None
        )))


class ObserverMembershipWireTests(unittest.TestCase):
    def test_membership_parser_api_is_available(self) -> None:
        self.assertTrue(callable(getattr(successor, "parse_membership_exchange", None)))
        parameters = inspect.signature(successor.parse_membership_exchange).parameters
        self.assertIn("authorized_session", parameters)
        self.assertIn("grant_ref", parameters)

    def setUp(self) -> None:
        if not hasattr(successor, "ObserverWireIdentity"):
            return
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.authorized_session = self._authorized_session(Path(self.temporary_directory.name))
        self.grant = self.authorized_session.extension.attempt_grants[0]
        self.identity = successor.ObserverWireIdentity(
            request_id="1" * 32,
            connection_id="2" * 32,
            attempt_id="3" * 32,
        )
        self.game_id = "a" * 32
        self.identity_tuple = {
            "platformId": "NintendoNes",
            "contentType": "CartridgeImage",
            "schemeId": "sha256-v1",
            "revision": 1,
            "digest": "b" * 64,
        }

    def tearDown(self) -> None:
        temporary_directory = getattr(self, "temporary_directory", None)
        if temporary_directory is not None:
            temporary_directory.cleanup()

    def _authorized_session(self, root: Path) -> object:
        fixture = make_authorized_session(root, include_c5_terminal=True)
        self.authorization = fixture.authorization
        self.base_owner_approval = fixture.owner_approval
        self.session_id = fixture.session_id
        self.extension_bytes = fixture.extension_bytes
        self.extension_approval_bytes = fixture.extension_approval_bytes
        self.extension_path = fixture.extension_path
        self.extension_approval_path = fixture.extension_approval_path
        return fixture.authorized_session

    @staticmethod
    def _frame(document: object) -> bytes:
        body = json.dumps(document, separators=(",", ":")).encode("utf-8")
        return struct.pack(">I", len(body)) + body

    def _request(self, prior_game_ids=()) -> bytes:
        return self._frame({
            "protocol_id": "argus.product-observer",
            "protocol_version": 1,
            "request_id": self.identity.request_id,
            "connection_id": self.identity.connection_id,
            "attempt_id": self.identity.attempt_id,
            "remaining_budget_ms": 90_000,
            "operation": {
                "kind": "AllActiveLibraryMembership",
                "prior_game_ids": list(prior_game_ids),
            },
        })

    def _response(self, *, page_size=128, prior_lookups=(), game_ids=None) -> bytes:
        ids = [self.game_id] if game_ids is None else list(game_ids)
        result = {
            "query": "AllActiveDisplayTitleAscendingV1",
            "pageSize": page_size,
            "pageCount": 1,
            "identityMembershipRevision": 7,
            "identityViewContractVersion": 2,
            "queryContractVersion": 1,
            "gameIds": ids,
            "memberIdentityBindings": [
                {
                    "requestedGameId": game_id,
                    "result": {
                        "kind": "Found",
                        "gameId": game_id,
                        "lifecycle": "Active",
                        "contentIdentities": [self.identity_tuple],
                    },
                }
                for game_id in ids
            ],
            "priorLookups": list(prior_lookups),
        }
        return self._frame({
            "protocol_id": "argus.product-observer",
            "protocol_version": 1,
            "request_id": self.identity.request_id,
            "connection_id": self.identity.connection_id,
            "attempt_id": self.identity.attempt_id,
            "outcome": {"kind": "CompleteSuccess", "result": result},
            "observer_started_elapsed_realtime_ms": 100,
            "observer_finished_elapsed_realtime_ms": 200,
        })

    def _failure_response(self, outcome: dict[str, object]) -> bytes:
        return self._frame({
            "protocol_id": "argus.product-observer",
            "protocol_version": 1,
            "request_id": self.identity.request_id,
            "connection_id": self.identity.connection_id,
            "attempt_id": self.identity.attempt_id,
            "outcome": outcome,
        })

    def test_response_requires_the_independently_fixed_page_size(self) -> None:
        with self.assertRaises(successor.ObserverEvidenceError):
            successor.parse_membership_exchange(
                self._request(),
                self._response(page_size=127),
                expected_identity=self.identity,
                authorized_session=self.authorized_session,
                grant_ref=self.grant.grant_ref,
            )

    def test_response_and_request_must_bind_the_same_exact_attempt(self) -> None:
        wrong = successor.ObserverWireIdentity(
            request_id=self.identity.request_id,
            connection_id=self.identity.connection_id,
            attempt_id="4" * 32,
        )
        with self.assertRaises(successor.ObserverEvidenceError):
            successor.parse_membership_exchange(
                self._request(),
                self._response(),
                expected_identity=wrong,
                authorized_session=self.authorized_session,
                grant_ref=self.grant.grant_ref,
            )

    def test_prior_lookup_input_is_taken_from_the_owner_approved_grant(self) -> None:
        with self.assertRaises(successor.ObserverEvidenceError):
            successor.parse_membership_exchange(
                self._request(prior_game_ids=["4" * 32]),
                self._response(),
                expected_identity=self.identity,
                authorized_session=self.authorized_session,
                grant_ref=self.grant.grant_ref,
            )

    def test_prior_redirect_is_valid_only_when_exactly_covered_in_request_order(self) -> None:
        prior_ids = ("c" * 32, "d" * 32)
        fixture = make_authorized_session(
            Path(self.temporary_directory.name) / "prior-lookups",
            prior_game_ids=prior_ids,
            include_c5_terminal=True,
        )
        self.authorized_session = fixture.authorized_session
        self.grant = fixture.authorized_session.extension.attempt_grants[0]
        self.authorization = fixture.authorization
        valid = self._response(prior_lookups=[
            {"requestedGameId": prior_ids[0], "result": {
                "kind": "Redirected", "canonicalGameId": self.game_id,
            }},
            {"requestedGameId": prior_ids[1], "result": {
                "kind": "Redirected", "canonicalGameId": self.game_id,
            }},
        ])
        observation = successor.parse_membership_exchange(
            self._request(prior_ids), valid,
            expected_identity=self.identity,
            authorized_session=self.authorized_session,
            grant_ref=self.grant.grant_ref,
        )
        self.assertEqual(observation.prior_lookup_contradictions, 0)
        terminal, baseline, manifest_value, window = make_c5_prerequisites(
            observation, authorized_session=self.authorized_session
        )
        self.assertEqual(
            successor.evaluate_c5_membership(
                observation,
                authorized_session=self.authorized_session,
                terminal=terminal,
                fixture_baseline=baseline,
                fixture_identity_manifest=manifest_value,
                admission_window=window,
            ).outcome,
            "PASSED",
        )

        reversed_lookups = self._response(prior_lookups=[
            {"requestedGameId": prior_ids[1], "result": {
                "kind": "Redirected", "canonicalGameId": self.game_id,
            }},
            {"requestedGameId": prior_ids[0], "result": {
                "kind": "Redirected", "canonicalGameId": self.game_id,
            }},
        ])
        with self.assertRaises(successor.ObserverEvidenceError):
            successor.parse_membership_exchange(
                self._request(prior_ids), reversed_lookups,
                expected_identity=self.identity,
                authorized_session=self.authorized_session,
                grant_ref=self.grant.grant_ref,
            )

    def test_owner_approval_binds_the_exact_extension_bytes(self) -> None:
        document = json.loads(self.extension_bytes)
        document["attempt_grants"][0]["grant_ref"] = "altered-grant-reference"
        changed_bytes = json.dumps(
            document, ensure_ascii=True, sort_keys=True, separators=(",", ":")
        ).encode("ascii")
        now = self.authorization.issued_at + timedelta(seconds=1)
        self.extension_path.write_bytes(changed_bytes)
        with self.assertRaises(successor.ObserverEvidenceError):
            successor.load_observer_authorization_extension(
                self.extension_path,
                self.extension_approval_path,
                self.authorization,
                self.base_owner_approval,
                self.session_id,
                now=now,
            )

    def test_extension_rejects_mixed_c5_oracles_before_dispatch(self) -> None:
        document = json.loads(self.extension_bytes)
        document["attempt_grants"][1]["oracle_contract_sha256"] = "c" * 64
        extension_bytes = _write_private(self.extension_path, document)
        approval = json.loads(self.extension_approval_bytes)
        approval["extension_sha256"] = hashlib.sha256(extension_bytes).hexdigest()
        _write_private(self.extension_approval_path, approval)
        with self.assertRaises(successor.ObserverEvidenceError) as raised:
            successor.load_observer_authorization_extension(
                self.extension_path, self.extension_approval_path,
                self.authorization, self.base_owner_approval, self.session_id,
                now=self.authorization.issued_at + timedelta(seconds=1),
            )
        self.assertEqual(raised.exception.code, "UnauthorizedPeer")

    def test_one_base_operation_cannot_authorize_multiple_attempt_grants(self) -> None:
        document = json.loads(self.extension_bytes)
        second_grant = dict(document["attempt_grants"][0])
        second_grant["grant_ref"] = "c5-membership-attempt-2"
        document["attempt_count"] = 2
        document["attempt_grants"].append(second_grant)
        extension_bytes = json.dumps(
            document, ensure_ascii=True, sort_keys=True, separators=(",", ":")
        ).encode("ascii")
        approval = json.loads(self.extension_approval_bytes)
        approval["extension_sha256"] = hashlib.sha256(extension_bytes).hexdigest()
        approval_bytes = json.dumps(
            approval, ensure_ascii=True, sort_keys=True, separators=(",", ":")
        ).encode("ascii")
        now = self.authorization.issued_at + timedelta(seconds=1)
        self.extension_path.write_bytes(extension_bytes)
        self.extension_approval_path.write_bytes(approval_bytes)

        with self.assertRaises(successor.ObserverEvidenceError):
            successor.load_observer_authorization_extension(
                self.extension_path,
                self.extension_approval_path,
                self.authorization,
                self.base_owner_approval,
                self.session_id,
                now=now,
            )

    def test_membership_observation_is_source_specific_and_closed(self) -> None:
        observation = successor.parse_membership_exchange(
            self._request(),
            self._response(),
            expected_identity=self.identity,
            authorized_session=self.authorized_session,
            grant_ref=self.grant.grant_ref,
        )
        self.assertIs(type(observation), successor.ObserverMembershipObservation)
        self.assertEqual(observation.game_ids, (self.game_id,))
        self.assertEqual(observation.identity_membership_revision, 7)
        terminal, baseline, manifest_value, window = make_c5_prerequisites(
            observation, authorized_session=self.authorized_session
        )
        outcome = successor.evaluate_c5_membership(
            observation,
            authorized_session=self.authorized_session,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
        )
        self.assertEqual(outcome.outcome, "PASSED")
        self.assertIs(outcome._seal, successor._C5_OUTCOME_SEAL)

    def test_c5_privacy_uses_pinned_values_for_both_grants(self) -> None:
        observation = successor.parse_membership_exchange(
            self._request(), self._response(), expected_identity=self.identity,
            authorized_session=self.authorized_session, grant_ref=self.grant.grant_ref,
        )
        _, _, fixture, _ = make_c5_prerequisites(
            observation, authorized_session=self.authorized_session
        )
        for grant in self.authorized_session.extension.attempt_grants:
            with self.subTest(grant=grant.grant_ref):
                validated = successor.validate_c5_fixture_privacy_manifest(
                    fixture, authorized_session=self.authorized_session, grant_ref=grant.grant_ref
                )
                self.assertEqual(validated, fixture)
                with self.assertRaises(successor.ObserverEvidenceError):
                    successor.validate_c5_fixture_privacy_manifest(
                        replace(fixture, privacy_display_names=("Other fixture",)),
                        authorized_session=self.authorized_session, grant_ref=grant.grant_ref,
                    )
        for key in ("phase", "statusKey", "errorCode", "schemeId"):
            with self.subTest(key=key), self.assertRaises(successor.ObserverEvidenceError):
                successor._walk_c5_private_response({key: "Other fixture"}, manifest=fixture)

    def test_c5_grants_must_agree_on_the_oracle(self) -> None:
        extension = self.authorized_session.extension
        membership, terminal = extension.attempt_grants
        session = replace(self.authorized_session, extension=replace(
            extension, attempt_grants=(membership, replace(terminal, oracle_contract_sha256="c" * 64))
        ))
        with self.assertRaises(successor.ObserverEvidenceError):
            successor.parse_membership_exchange(
                self._request(), self._response(), expected_identity=self.identity,
                authorized_session=session, grant_ref=self.grant.grant_ref,
            )

    def test_c5_oracle_requires_the_exact_successor_session_authorization(self) -> None:
        observation = successor.parse_membership_exchange(
            self._request(),
            self._response(),
            expected_identity=self.identity,
            authorized_session=self.authorized_session,
            grant_ref=self.grant.grant_ref,
        )
        terminal, baseline, manifest_value, window = make_c5_prerequisites(
            observation, authorized_session=self.authorized_session
        )
        missing = successor.evaluate_c5_membership(
            observation,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
        )
        self.assertEqual(missing.outcome, "BLOCKED")
        self.assertEqual(missing.reason, "successor_session_authorization_unavailable")

        other_fixture = make_authorized_session(
            Path(self.temporary_directory.name) / "other-session",
            grant_ref=self.grant.grant_ref,
            target_ref_suffix="c" * 32,
        )
        mismatched = successor.evaluate_c5_membership(
            observation,
            authorized_session=other_fixture.authorized_session,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
        )
        self.assertEqual(mismatched.outcome, "BLOCKED")
        self.assertEqual(
            mismatched.reason,
            "successor_membership_authorization_mismatch",
        )

    def test_legacy_or_aggregate_observations_cannot_satisfy_successor_oracle(self) -> None:
        outcome = successor.evaluate_c5_membership(
            object(),
            authorized_session=self.authorized_session,
            terminal=None,
            fixture_baseline=None,
            fixture_identity_manifest=None,
            admission_window=None,
        )
        self.assertEqual(outcome.outcome, "BLOCKED")

    def test_each_missing_or_uncertain_c5_prerequisite_blocks_the_assertion(self) -> None:
        observation = successor.parse_membership_exchange(
            self._request(), self._response(), expected_identity=self.identity,
            authorized_session=self.authorized_session, grant_ref=self.grant.grant_ref,
        )
        terminal, baseline, manifest_value, window = make_c5_prerequisites(
            observation, authorized_session=self.authorized_session
        )
        variants = (
            {"terminal": None},
            {"fixture_baseline": replace(baseline, intact=False)},
            {"fixture_baseline": replace(
                baseline, verified_at_utc=self.authorization.session_deadline.strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                )
            )},
            {"fixture_baseline": replace(baseline, verified_at_utc="2099-01-01T00:06:00Z")},
            {"fixture_identity_manifest": None},
            {"admission_window": replace(window, membership_mutation_operation_ids=("refresh",))},
            {"admission_window": replace(window, cleanup_started_host_monotonic_ns=300)},
            {"fixture_identity_manifest": replace(
                manifest_value, fixture_identity_manifest_sha256="c" * 64
            )},
        )
        for changed in variants:
            with self.subTest(changed=changed):
                values = {
                    "terminal": terminal,
                    "fixture_baseline": baseline,
                    "fixture_identity_manifest": manifest_value,
                    "admission_window": window,
                }
                values.update(changed)
                outcome = successor.evaluate_c5_membership(
                    observation,
                    authorized_session=self.authorized_session,
                    **values,
                )
                self.assertEqual(outcome.outcome, "BLOCKED")

        wrong_terminal = replace(terminal, operation_id="operation-10")
        outcome = successor.evaluate_c5_membership(
            observation,
            authorized_session=self.authorized_session,
            terminal=wrong_terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
        )
        self.assertEqual(outcome.outcome, "BLOCKED")

        unauthorized_observation = replace(observation, grant_ref="unapproved-grant")
        outcome = successor.evaluate_c5_membership(
            unauthorized_observation,
            authorized_session=self.authorized_session,
            terminal=terminal,
            fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value,
            admission_window=window,
        )
        self.assertEqual(outcome.outcome, "BLOCKED")

    def test_complete_membership_difference_is_failed_only_after_prerequisites(self) -> None:
        observation = successor.parse_membership_exchange(
            self._request(), self._response(), expected_identity=self.identity,
            authorized_session=self.authorized_session, grant_ref=self.grant.grant_ref,
        )
        terminal, baseline, manifest_value, window = make_c5_prerequisites(
            observation, authorized_session=self.authorized_session
        )
        changed_identity = observation.member_identity_groups[0][0][:4] + ("c" * 64,)
        mismatch = replace(observation, member_identity_groups=((changed_identity,),))
        outcome = successor.evaluate_c5_membership(
            mismatch, authorized_session=self.authorized_session,
            terminal=terminal, fixture_baseline=baseline,
            fixture_identity_manifest=manifest_value, admission_window=window,
        )
        self.assertEqual(outcome.outcome, "FAILED")

    def test_closed_wire_response_rejects_unknown_cursor_or_token_fields(self) -> None:
        response = json.loads(self._response()[4:])
        response["outcome"]["result"]["viewToken"] = "private-token"
        with self.assertRaises(successor.ObserverEvidenceError):
            successor.parse_membership_exchange(
                self._request(),
                self._frame(response),
                expected_identity=self.identity,
                authorized_session=self.authorized_session,
                grant_ref=self.grant.grant_ref,
            )

    def test_failure_response_is_closed_and_maps_stale_and_invalid_views_exactly(self) -> None:
        for code, stage in (("StaleLibraryView", "Read"),
                            ("InvalidLibraryViewToken", "Validate")):
            with self.subTest(code=code):
                failure = successor.parse_membership_failure_exchange(
                    self._request(), self._failure_response({
                        "kind": "Failure", "code": code, "stage": stage,
                    }),
                    expected_identity=self.identity,
                    authorized_session=self.authorized_session,
                    grant_ref=self.grant.grant_ref,
                )
                self.assertIs(type(failure), successor.ObserverFailureObservation)
                self.assertEqual((failure.code, failure.stage), (code, stage))
                self.assertIsNone(failure.application_error)

    def test_application_failure_preserves_complete_typed_error(self) -> None:
        error = {
            "code": "ARGUS.V1.PERSISTENCE.WRITE_FAILED",
            "category": "persistence",
            "severity": "Error",
            "recoverability": "ManualIntervention",
            "retryPolicy": "Never",
            "messageKey": "errors.persistence.write_failed",
            "traceId": "c" * 32,
            "safeContext": [],
        }
        failure = successor.parse_membership_failure_exchange(
            self._request(), self._failure_response({
                "kind": "Failure", "code": "ApplicationFailure", "stage": "Read",
                "applicationError": error,
            }),
            expected_identity=self.identity,
            authorized_session=self.authorized_session,
            grant_ref=self.grant.grant_ref,
        )
        self.assertEqual(failure.application_error, error)

    def test_failure_response_rejects_success_timing_partial_facts_and_misclassified_view_errors(self) -> None:
        malformed = (
            {"kind": "Failure", "code": "TimedOut", "stage": "Read",
             "observer_started_elapsed_realtime_ms": 10},
            {"kind": "Failure", "code": "TimedOut", "stage": "Read", "result": {}},
            {"kind": "Failure", "code": "StaleLibraryView", "stage": "Validate"},
            {"kind": "Failure", "code": "ApplicationFailure", "stage": "Read",
             "applicationError": {
                 "code": "ARGUS.V1.LIBRARY.STALE_VIEW", "category": "operation",
                 "severity": "Error", "recoverability": "Retry", "retryPolicy": "Never",
                 "messageKey": "errors.library.stale_view", "traceId": "c" * 32,
                 "safeContext": [],
             }},
        )
        for outcome in malformed:
            with self.subTest(outcome=outcome):
                with self.assertRaises(successor.ObserverEvidenceError):
                    successor.parse_membership_failure_exchange(
                        self._request(), self._failure_response(outcome),
                        expected_identity=self.identity,
                        authorized_session=self.authorized_session,
                        grant_ref=self.grant.grant_ref,
                    )

    def test_complete_success_exchange_validates_all_four_operation_envelopes(self) -> None:
        identity = self.identity
        job_run_id = "a" * 32
        root_id = "b" * 32
        scan_run_id = "c" * 32
        detail = {
            "job": {
                "jobRunId": job_run_id,
                "operationType": "library_refresh",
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
                "kind": "LibraryRefresh",
                "detail": {
                    "trigger": "manual",
                    "triggerRootId": None,
                    "mode": "eligible_only",
                    "requestedRootIds": [root_id],
                    "scanRuns": [{
                        "scanRunId": scan_run_id,
                        "jobRunId": job_run_id,
                        "libraryRootId": root_id,
                        "displayName": "Fixture root",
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
                        "issueCount": 0,
                        "issues": [],
                    },
                    "retrySourceJobRunId": None,
                    "retrySuccessorJobRunId": None,
                    "exclusions": [],
                    "rootOutcomeCoverage": "Complete",
                },
            },
        }
        case_data = {
            "Readiness": (
                successor.ObserverReadinessObservation,
                5_000,
                {"state": "Ready"},
            ),
            "GetJob": (
                successor.ObserverJobDetailObservation,
                2_000,
                detail,
            ),
            "RetainedLibraryRefreshHistory": (
                successor.ObserverRetainedHistoryObservation,
                2_000,
                {
                    "retentionScope": "AllRetainedLibraryRefreshRunsAtSnapshot",
                    "snapshotStartedElapsedRealtimeMs": 120,
                    "snapshotFinishedElapsedRealtimeMs": 180,
                    "retainedJobCount": 1,
                    "jobs": [detail],
                },
            ),
            "AllActiveLibraryMembership": (
                successor.ObserverMembershipObservation,
                90_000,
                {
                    "query": "AllActiveDisplayTitleAscendingV1",
                    "pageSize": successor.OBSERVER_MEMBERSHIP_PAGE_SIZE_V1,
                    "pageCount": 1,
                    "identityMembershipRevision": 7,
                    "identityViewContractVersion": 2,
                    "queryContractVersion": 1,
                    "gameIds": [self.game_id],
                    "memberIdentityBindings": [{
                        "requestedGameId": self.game_id,
                        "result": {
                            "kind": "Found",
                            "gameId": self.game_id,
                            "lifecycle": "Active",
                            "contentIdentities": [self.identity_tuple],
                        },
                    }],
                    "priorLookups": [],
                },
            ),
        }

        for index, (operation_kind, (expected_type, budget, result)) in enumerate(
            case_data.items(), start=1
        ):
            with self.subTest(operation=operation_kind):
                fixture = make_authorized_session(
                    Path(self.temporary_directory.name) / operation_kind,
                    observer_operation=operation_kind,
                )
                grant = fixture.authorized_session.extension.attempt_grants[0]
                if operation_kind == "GetJob":
                    operation = {"kind": operation_kind, "job_run_id": job_run_id}
                elif operation_kind == "AllActiveLibraryMembership":
                    operation = {
                        "kind": operation_kind,
                        "prior_game_ids": list(grant.authorized_prior_game_ids),
                    }
                else:
                    operation = {"kind": operation_kind}
                request = self._frame({
                    "protocol_id": successor.PROTOCOL_ID,
                    "protocol_version": successor.PROTOCOL_VERSION,
                    "request_id": identity.request_id,
                    "connection_id": identity.connection_id,
                    "attempt_id": identity.attempt_id,
                    "remaining_budget_ms": budget,
                    "operation": operation,
                })
                response = self._frame({
                    "protocol_id": successor.PROTOCOL_ID,
                    "protocol_version": successor.PROTOCOL_VERSION,
                    "request_id": identity.request_id,
                    "connection_id": identity.connection_id,
                    "attempt_id": identity.attempt_id,
                    "outcome": {"kind": "CompleteSuccess", "result": result},
                    "observer_started_elapsed_realtime_ms": 100,
                    "observer_finished_elapsed_realtime_ms": 200,
                })

                observed = successor.parse_observer_success_exchange(
                    request,
                    response,
                    expected_identity=identity,
                    authorized_session=fixture.authorized_session,
                    grant_ref=grant.grant_ref,
                )
                self.assertIs(type(observed), expected_type)
                self.assertEqual(observed.identity, identity)
                self.assertEqual(observed.operation_id, grant.operation_id)
                self.assertEqual(observed.observer_started_elapsed_realtime_ms, 100)
                self.assertEqual(observed.observer_finished_elapsed_realtime_ms, 200)
                self.assertEqual(observed.request_sha256, hashlib.sha256(request).hexdigest())
                self.assertEqual(observed.response_sha256, hashlib.sha256(response).hexdigest())

                invalid_responses = []
                if operation_kind == "GetJob":
                    document = json.loads(response[4:])
                    progress = document["outcome"]["result"]["operationDetail"]["detail"]["progress"]
                    progress.update(issueCount=1, issues=[{
                        "kind": "metadata", "reason": "provider_timeout",
                        "providerId": None, "occurrences": 1,
                    }])
                    invalid_responses.append(self._frame(document))
                for field_name, field_value in (
                    ("request_id", "f" * 32),
                    ("protocol_version", successor.PROTOCOL_VERSION + 1),
                    ("cursor", "private-cursor"),
                ):
                    document = json.loads(response[4:])
                    document[field_name] = field_value
                    invalid_responses.append(self._frame(document))
                for invalid_response in invalid_responses:
                    with self.assertRaises(successor.ObserverEvidenceError):
                        successor.parse_observer_success_exchange(
                            request,
                            invalid_response,
                            expected_identity=identity,
                            authorized_session=fixture.authorized_session,
                            grant_ref=grant.grant_ref,
                        )

                over_budget_request = json.loads(request[4:])
                over_budget_request["remaining_budget_ms"] = budget + 1
                with self.assertRaises(successor.ObserverEvidenceError):
                    successor.parse_observer_success_exchange(
                        self._frame(over_budget_request),
                        response,
                        expected_identity=identity,
                        authorized_session=fixture.authorized_session,
                        grant_ref=grant.grant_ref,
                    )


class ObserverRetainedHistoryWireTests(unittest.TestCase):
    """Check retained-history completeness, ownership, bounds, and timing."""

    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.fixture = make_authorized_session(
            Path(self.temporary_directory.name) / "history-auth",
            observer_operation="RetainedLibraryRefreshHistory",
        )
        self.identity = successor.ObserverWireIdentity(
            request_id="1" * 32,
            connection_id="2" * 32,
            attempt_id="3" * 32,
        )
        self.grant = self.fixture.authorized_session.extension.attempt_grants[0]

    @staticmethod
    def _job(
        job_run_id: str,
        root_id: str,
        scan_run_id: str,
        *,
        retry_source: str | None = None,
        retry_successor: str | None = None,
    ) -> dict[str, object]:
        return {
            "job": {
                "jobRunId": job_run_id,
                "operationType": "library_refresh",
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
                "kind": "LibraryRefresh",
                "detail": {
                    "trigger": "manual",
                    "triggerRootId": None,
                    "mode": "eligible_only",
                    "requestedRootIds": [root_id],
                    "scanRuns": [{
                        "scanRunId": scan_run_id,
                        "jobRunId": job_run_id,
                        "libraryRootId": root_id,
                        "displayName": "Fixture root",
                        "safeLocationDisplay": "Fixture path",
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
                        "issueCount": 0,
                        "issues": [],
                    },
                    "retrySourceJobRunId": retry_source,
                    "retrySuccessorJobRunId": retry_successor,
                    "exclusions": [],
                    "rootOutcomeCoverage": "Complete",
                },
            },
        }

    @staticmethod
    def _refresh(job: dict[str, object]) -> dict[str, object]:
        return job["operationDetail"]["detail"]

    @staticmethod
    def _history(jobs: list[dict[str, object]]) -> dict[str, object]:
        return {
            "retentionScope": "AllRetainedLibraryRefreshRunsAtSnapshot",
            "snapshotStartedElapsedRealtimeMs": 120,
            "snapshotFinishedElapsedRealtimeMs": 180,
            "retainedJobCount": len(jobs),
            "jobs": jobs,
        }

    def _parse(
        self,
        history: dict[str, object],
        *,
        response_identity: successor.ObserverWireIdentity | None = None,
    ) -> successor.ObserverRetainedHistoryObservation:
        response_identity = response_identity or self.identity
        request = ObserverMembershipWireTests._frame({
            "protocol_id": successor.PROTOCOL_ID,
            "protocol_version": successor.PROTOCOL_VERSION,
            "request_id": self.identity.request_id,
            "connection_id": self.identity.connection_id,
            "attempt_id": self.identity.attempt_id,
            "remaining_budget_ms": 2_000,
            "operation": {"kind": "RetainedLibraryRefreshHistory"},
        })
        response = ObserverMembershipWireTests._frame({
            "protocol_id": successor.PROTOCOL_ID,
            "protocol_version": successor.PROTOCOL_VERSION,
            "request_id": response_identity.request_id,
            "connection_id": response_identity.connection_id,
            "attempt_id": response_identity.attempt_id,
            "outcome": {"kind": "CompleteSuccess", "result": history},
            "observer_started_elapsed_realtime_ms": 100,
            "observer_finished_elapsed_realtime_ms": 200,
        })
        return successor.parse_observer_success_exchange(
            request,
            response,
            expected_identity=self.identity,
            authorized_session=self.fixture.authorized_session,
            grant_ref=self.grant.grant_ref,
        )

    def _assert_rejected(
        self,
        history: dict[str, object],
        code: str,
        *,
        response_identity: successor.ObserverWireIdentity | None = None,
    ) -> None:
        with self.assertRaises(successor.ObserverEvidenceError) as raised:
            self._parse(history, response_identity=response_identity)
        self.assertEqual(raised.exception.code, code)

    def test_complete_snapshot_preserves_unique_jobs_scan_ownership_and_direct_retry_pair(self) -> None:
        source_id, successor_id = "a" * 32, "d" * 32
        source = self._job(
            source_id, "b" * 32, "c" * 32, retry_successor=successor_id
        )
        retry = self._job(
            successor_id, "b" * 32, "f" * 32, retry_source=source_id
        )

        observed = self._parse(self._history([source, retry]))

        self.assertIs(type(observed), successor.ObserverRetainedHistoryObservation)
        self.assertEqual(observed.job_run_ids, (source_id, successor_id))
        self.assertEqual(observed.job_states, ((source_id, "completed"), (successor_id, "completed")))
        self.assertEqual(
            (observed.snapshot_started_elapsed_realtime_ms,
             observed.snapshot_finished_elapsed_realtime_ms),
            (120, 180),
        )
        self.assertEqual(observed.identity, self.identity)

    def test_history_keeps_active_state_for_preflight_and_recovery(self) -> None:
        job = self._job("a" * 32, "b" * 32, "c" * 32)
        job["job"].update(state="running", terminalAtMs=None)
        observed = self._parse(self._history([job]))
        self.assertEqual(observed.job_states, (("a" * 32, "running"),))

    def test_retry_requires_same_requested_set_and_distinct_scans(self) -> None:
        source = self._job("a" * 32, "b" * 32, "c" * 32, retry_successor="d" * 32)
        for root, scan in (("e", "f"), ("b", "c")):
            with self.subTest(root=root, scan=scan):
                retry = self._job("d" * 32, root * 32, scan * 32, retry_source="a" * 32)
                self._assert_rejected(self._history([source, retry]), "IncompleteHistory")

    def test_refresh_issues_follow_the_provider_and_kind_table(self) -> None:
        for kind, reason, provider, error in (
            ("matching", "provider_timeout", "catalog", None),
            ("metadata", "provider_unavailable", "catalog", None),
            ("artwork_discovery", "provider_rate_limited", "catalog", None),
            ("artwork_download", "provider_invalid_response", "catalog", None),
            ("asset_store", "artwork_asset_invalid_image", None, None),
            ("content", "content_unavailable", None, None),
            ("scope", "scope_root_scan_failed", None, None),
            ("scope", "content_unavailable", None, "UnsupportedVersion"),
            ("metadata", "provider_timeout", None, "MalformedRequest"),
            ("content", "content_unavailable", "catalog", "MalformedRequest"),
        ):
            with self.subTest(kind=kind, reason=reason, provider=provider):
                job = self._job("a" * 32, "b" * 32, "c" * 32)
                self._refresh(job)["progress"].update(issueCount=1, issues=[{
                    "kind": kind, "reason": reason, "providerId": provider, "occurrences": 1,
                }])
                if error is None:
                    self._parse(self._history([job]))
                else:
                    self._assert_rejected(self._history([job]), error)

    def test_scope_count_uniqueness_and_root_partition_must_be_complete(self) -> None:
        mutations = (
            lambda history: history.update(retentionScope="RecentRuns"),
            lambda history: history.update(retainedJobCount=2),
            lambda history: history.update(jobs=[history["jobs"][0], history["jobs"][0]]),
            lambda history: self._refresh(history["jobs"][0]).update(
                rootOutcomeCoverage="Partial"
            ),
            lambda history: self._refresh(history["jobs"][0]).update(scanRuns=[]),
        )
        for mutate in mutations:
            with self.subTest(mutation=mutate.__code__.co_firstlineno):
                history = self._history([self._job("a" * 32, "b" * 32, "c" * 32)])
                mutate(history)
                self._assert_rejected(history, "IncompleteHistory")

    def test_scan_run_identity_must_have_one_exact_owner(self) -> None:
        wrong_owner = self._job("a" * 32, "b" * 32, "c" * 32)
        self._refresh(wrong_owner)["scanRuns"][0]["jobRunId"] = "d" * 32
        self._assert_rejected(self._history([wrong_owner]), "IntegrityConflict")

        duplicate_scan = self._job("a" * 32, "b" * 32, "c" * 32)
        scan = self._refresh(duplicate_scan)["scanRuns"][0].copy()
        scan["libraryRootId"] = "d" * 32
        self._refresh(duplicate_scan)["requestedRootIds"].append("d" * 32)
        self._refresh(duplicate_scan)["scanRuns"].append(scan)
        self._assert_rejected(self._history([duplicate_scan]), "IncompleteHistory")

    def test_retry_links_must_be_direct_and_reciprocal(self) -> None:
        source = self._job("a" * 32, "b" * 32, "c" * 32, retry_successor="d" * 32)
        unrelated = self._job("d" * 32, "e" * 32, "f" * 32)
        self._assert_rejected(self._history([source, unrelated]), "IncompleteHistory")

    def test_snapshot_interval_and_response_attempt_identity_are_exact(self) -> None:
        valid_job = self._job("a" * 32, "b" * 32, "c" * 32)
        outside = self._history([valid_job])
        outside["snapshotFinishedElapsedRealtimeMs"] = 201
        self._assert_rejected(outside, "IncompleteHistory")

        reversed_interval = self._history([valid_job])
        reversed_interval["snapshotStartedElapsedRealtimeMs"] = 181
        self._assert_rejected(reversed_interval, "IncompleteHistory")

        mismatched_attempt = successor.ObserverWireIdentity(
            request_id=self.identity.request_id,
            connection_id=self.identity.connection_id,
            attempt_id="4" * 32,
        )
        self._assert_rejected(
            self._history([valid_job]),
            "IntegrityConflict",
            response_identity=mismatched_attempt,
        )

    def test_typed_application_failure_is_required_and_closed(self) -> None:
        job = self._job("a" * 32, "b" * 32, "c" * 32)
        refresh = self._refresh(job)
        second_root = "d" * 32
        refresh["requestedRootIds"].append(second_root)
        refresh["exclusions"].append({
            "libraryRootId": second_root,
            "reason": "invalid_configuration",
            "activeJobRunId": None,
            "activeScanRunId": None,
            "applicationError": {
                "code": "ARGUS.V1.CONFIGURATION.INVALID_CONFIGURATION",
                "category": "configuration",
                "severity": "Error",
                "recoverability": "UserAction",
                "retryPolicy": "UserInitiated",
                "messageKey": "errors.configuration.invalid_configuration",
                "traceId": "e" * 32,
                "safeContext": [],
            },
        })
        self.assertEqual(self._parse(self._history([job])).job_run_ids, ("a" * 32,))

        malformed = self._job("a" * 32, "b" * 32, "c" * 32)
        malformed_refresh = self._refresh(malformed)
        malformed_refresh["requestedRootIds"].append(second_root)
        malformed_refresh["exclusions"].append({
            "libraryRootId": second_root,
            "reason": "invalid_configuration",
            "activeJobRunId": None,
            "activeScanRunId": None,
            "applicationError": {
                "code": "ARGUS.V1.CONFIGURATION.INVALID_CONFIGURATION",
                "category": "unknown",
                "severity": "Error",
                "recoverability": "UserAction",
                "retryPolicy": "UserInitiated",
                "messageKey": "errors.configuration.invalid_configuration",
                "traceId": "e" * 32,
                "safeContext": [],
            },
        })
        self._assert_rejected(self._history([malformed]), "MalformedRequest")

    def test_observable_history_bounds_fail_before_partial_acceptance(self) -> None:
        too_many_jobs = [{}] * (successor.RETAINED_HISTORY_MAX_JOBS + 1)
        self._assert_rejected(
            self._history(too_many_jobs), "ResourceLimitExceeded"
        )

        too_many_roots = self._job("a" * 32, "b" * 32, "c" * 32)
        self._refresh(too_many_roots)["requestedRootIds"] = [
            f"{value + 1:032x}"
            for value in range(successor.RETAINED_HISTORY_MAX_ROOTS_PER_JOB + 1)
        ]
        self._assert_rejected(
            self._history([too_many_roots]), "ResourceLimitExceeded"
        )

        too_many_issues = self._job("a" * 32, "b" * 32, "c" * 32)
        progress = self._refresh(too_many_issues)["progress"]
        issue = {
            "kind": "content",
            "reason": "content_unavailable",
            "providerId": None,
            "occurrences": 1,
        }
        progress["issues"] = [issue] * (
            successor.RETAINED_HISTORY_MAX_ISSUES_PER_JOB + 1
        )
        progress["issueCount"] = len(progress["issues"])
        self._assert_rejected(
            self._history([too_many_issues]), "ResourceLimitExceeded"
        )


if __name__ == "__main__":
    unittest.main()
