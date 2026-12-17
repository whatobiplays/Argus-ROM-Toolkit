"""Private Issue #27 executor for the closed Library interaction plan.

The module is loaded lazily by the shared internal lifecycle after the exact
executor type is checked. Importing the legacy admission module does not load
this Issue #27 executor or its oracle and UI observation code.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import secrets
import time
from typing import TYPE_CHECKING

from . import admission as _admission
from . import evidence
from ._library_interaction_contract import LIBRARY_INTERACTION_CASE_IDS
from .manifest import OperationAuthorization, OperationCategory, QUALIFICATION_PACKAGE

_AddScanOperationPrimitives = _admission._AddScanOperationPrimitives
_AddScanStop = _admission._AddScanStop
_AddScanTransport = _admission._AddScanTransport
AdmittedSession = _admission.AdmittedSession
AddScanExecutionResult = _admission.AddScanExecutionResult
FixtureTransferPlan = _admission.FixtureTransferPlan
_library_interaction_admission_binding = _admission._library_interaction_admission_binding
_library_interaction_plan = _admission._library_interaction_plan
_validate_executor_session_inputs = _admission._validate_executor_session_inputs

if TYPE_CHECKING:
    from ._observer_private_evidence import ObserverAttemptExecutor
    from ._library_interaction_oracle import LibraryInteractionOracle


# The backend oracle checks the all-active set against independent identity
# groups. Its revision is separate from the UI case contract.
C5_BACKEND_ORACLE_SHA256 = hashlib.sha256(
    b"C5.backend-membership.complete/v1:AllActiveDisplayTitleAscendingV1:"
    b"RevisionFenced:LibraryIdentityViewV2:pageSize=128:exact-groups:prior-lookups"
).hexdigest()


class _LibraryInteractionOperationExecutor(_AddScanOperationPrimitives):
    """Run the closed Issue #27 plan around private Add & Scan primitives.

    This executor owns Issue #27 admission claims, oracle validation, operation
    ordering, and per-case evidence. It shares only plan-free operation
    primitives with the closed Issue #26 executor. It never invokes that
    executor's workflow or exposes Library actions through its legacy selector.

    The pinned Release accessibility surface cannot prove completed Library
    traversal or backend pagination. Membership is therefore BLOCKED,
    dependent interaction cases are NOT_RUN, and the existing cleanup-last path
    runs once only after scan terminalization makes it safe.
    """

    _LIBRARY_ACTIONS = frozenset({
        "library_search_exact", "library_search_partial", "library_search_empty",
        "library_search_clear", "library_filter_platform", "library_filter_region",
        "library_filter_hydration", "library_filter_availability", "library_filter_reset",
        "library_select_game", "library_sort_title", "library_sort_ascending",
        "library_sort_descending", "library_sort_platform", "library_view_list",
        "library_view_grid", "library_search_after_selection",
        "library_open_game_detail", "library_return_to_library",
    })

    def __init__(
        self,
        *,
        session: AdmittedSession,
        transport: _AddScanTransport,
        writer: evidence.ExecutionWriter,
        evidence_spec: evidence.SessionSpec,
        fixture_plan: FixtureTransferPlan,
        oracle: LibraryInteractionOracle,
        monotonic=time.monotonic,
        sleeper=time.sleep,
        inactive_observer: ObserverAttemptExecutor | None = None,
        inactive_baseline: bytes | None = None,
    ) -> None:
        from . import _library_interaction_oracle

        expectations = (
            oracle.fixture_expectations
            if type(oracle) is _library_interaction_oracle.LibraryInteractionOracle
            else ()
        )
        super().__init__(
            session=session,
            transport=transport,
            writer=writer,
            evidence_spec=evidence_spec,
            fixture_plan=fixture_plan,
            library_expectations=expectations,
            monotonic=monotonic,
            sleeper=sleeper,
        )
        self._oracle = oracle
        self._inactive_observer = inactive_observer
        self._inactive_baseline = inactive_baseline
        self._host_inputs = {}
        self._candidate_publication = None
        self._live_operation = None
        self._operation_window = None
        self._observer_results = {}
        self._running_attempt = None
        self._library_membership_attempted = False
        self._library_membership_result_recorded = False
        self._interaction_case_append_failed = False
        self._interaction_case_outcomes_complete = False

    def _validate_inputs(self) -> None:
        from . import _library_interaction_oracle

        binding = _library_interaction_admission_binding(self._session)
        self._first_binding = binding
        self._evidence_refs = _validate_executor_session_inputs(
            session=self._session,
            evidence_spec=self._spec,
            fixture_plan=self._fixture_plan,
            expectations=self._expectations,
            binding=binding,
            session_namespace="argus-library-interactions",
            instant=self._logical_now(),
        )
        if (
            binding is None
            or not _library_interaction_oracle.validate_oracle(
                self._oracle,
                self._session.authorization,
                self._spec,
                binding.oracle_sha256,
            )
        ):
            raise _AddScanStop(
                "The private Library oracle does not match the approved session pins."
            )

    def _plan_operations(self) -> tuple[OperationAuthorization, ...]:
        operations = _library_interaction_plan(self._session.authorization)
        if operations is None or operations != self._session.authorization.operations:
            raise _AddScanStop(
                "The approved operation plan is not the closed Issue #27 sequence."
            )
        return operations

    def _interaction_case_key(self, index: int) -> str:
        return f"library-interaction-case-{index:02d}"

    def _capture_issue27_library_nodes(self, operation: OperationAuthorization):
        from .physical import _library_interaction_ui as library_ui
        from .physical import ui

        try:
            return library_ui.parse_issue27_library_ui(
                self._capture_accessibility_xml(operation),
                expected_package=QUALIFICATION_PACKAGE,
                library_expectations=self._expectations,
            )
        except ui.UIFailed:
            raise
        except Exception:
            self._record_blocked(operation.operation_id + ":ui-surface")
            raise _AddScanStop(
                "The qualification UI surface is ambiguous or lacks approved semantics."
            ) from None

    def _record_interaction_case(
        self,
        index: int,
        outcome: evidence.AssertionOutcome,
    ) -> None:
        try:
            self._append_assertion(
                self._interaction_case_key(index) + ":result",
                outcome,
            )
        except KeyboardInterrupt:
            self._interaction_case_append_failed = True
            self._interrupted = True
            raise
        except Exception:
            self._interaction_case_append_failed = True
            raise

    def _record_interaction_cases_before_cleanup(self) -> None:
        if self._interaction_case_append_failed:
            raise _AddScanStop(
                "A required Issue #27 case outcome could not be durably appended."
            )
        case_count = len(LIBRARY_INTERACTION_CASE_IDS)
        for index in range(case_count):
            if index == 0 and self._library_membership_result_recorded:
                continue
            outcome = (
                evidence.AssertionOutcome.BLOCKED
                if index == 0 and self._library_membership_attempted
                else evidence.AssertionOutcome.NOT_RUN
            )
            self._record_interaction_case(index, outcome)
            if index == 0 and self._library_membership_attempted:
                self._library_membership_result_recorded = True
        self._interaction_case_outcomes_complete = True

    def _withhold_cleanup_for_incomplete_case_evidence(self) -> None:
        if not self._staged:
            return
        self._cleanup_status = "blocked"
        cleanup_blocker = (
            "Fixture cleanup was withheld because not all Issue #27 case outcomes were durably recorded."
        )
        self._blocker = (
            f"{cleanup_blocker} {self._blocker}" if self._blocker else cleanup_blocker
        )
        self._request_scope_extension(
            "fixture cleanup withheld after incomplete interaction evidence",
            "The session could not append all required Issue #27 case outcomes before cleanup.",
            "An owner-authorized recovery verifies the session identity and resolves only its session-owned fixture set.",
        )

    def _run_navigation(self, operation: OperationAuthorization) -> None:
        action = dict(operation.arguments).get("action")
        if action == "library_navigation" and (
            not self._terminal_scan_observed
            or self._terminal_scan != "complete"
        ):
            raise _AddScanStop(
                "The Library route requires a positively observed complete terminal scan."
            )
        if action in self._LIBRARY_ACTIONS:
            raise _AddScanStop(
                "Dependent Library actions remain unattempted without complete membership proof."
            )
        super()._run_navigation(operation)

    def _current_operation(self, operation: OperationAuthorization, *, cleanup: bool = False) -> None:
        super()._current_operation(operation, cleanup=cleanup)
        if self._inactive_observer is not None and not cleanup:
            if self._live_operation is not operation or self._operation_window is not None:
                raise _AddScanStop("The admitted operation window cannot be restarted.")
            self._operation_window = (
                self._monotonic, self._operation_monotonic_deadline, self._active_budget,
            )

    def _poll_job_status(self, operation, ui):
        observed = super()._poll_job_status(operation, ui)
        if self._inactive_observer is not None and observed.job_status == "completed":
            self._observe_backend(operation, "GetJob")
        return observed

    def _observe_backend(self, operation: OperationAuthorization, kind: str) -> None:
        """Keep the backend read inside the admitted operation and its original clock."""
        from . import _observer_private_evidence as private
        from . import _observer_successor as observer

        source = self._inactive_observer
        if (
            type(source) is not private.ObserverAttemptExecutor
            or self._running_attempt is not None or operation.operation_id in self._observer_results
            or self._live_operation is not operation
        ):
            raise _AddScanStop("The backend read has no unused operation.")
        session = self._session
        authorized = source.store.authorized_session
        grants = tuple(g for g in authorized.extension.attempt_grants
                       if g.operation_id == operation.operation_id)
        if len(grants) != 1:
            raise _AddScanStop("The backend read needs one exact operation grant.")
        grant = grants[0]
        window = self._operation_window
        if window is None:
            raise _AddScanStop("The operation has no frozen deadline.")
        clock, deadline, budget = window

        def require_current():
            if (
                self._live_operation is not operation or self._session is not session
                or self._inactive_observer is not source
                or self._operation_window is not window
                or self._first_binding is None
                or not session._operation_lock.locked()
                or source.store.authorized_session is not authorized
                or _library_interaction_admission_binding(session) is not self._first_binding
                or session.lifecycle is not _admission.SessionLifecycle.ACTIVE
                or session.authorization is not authorized.authorization
                or session.approval is not authorized.owner_approval
                or self._spec.session_id != authorized.extension.session_id
                or not any(op is operation for op in session.authorization.operations)
                or self._active_budget is not budget or budget is None
                or self._monotonic is not clock or deadline is None
                or self._operation_monotonic_deadline != deadline
                or grant.operation_scope != dict(operation.arguments).get("observation")
                or grant.assertion_key != "C5.backend-membership.complete"
                or grant.oracle_contract_sha256 != C5_BACKEND_ORACLE_SHA256
                or grant.oracle_contract_sha256 == self._first_binding.oracle_sha256
                or observer._authorized_grant(authorized, grant.grant_ref, operation=kind) is not grant
            ):
                raise _AddScanStop("The admitted backend operation changed.")

        def nanoseconds(seconds):
            numerator, denominator = seconds.as_integer_ratio()
            return numerator * 1_000_000_000 // denominator

        require_current()
        self._budget()
        identity = observer.ObserverWireIdentity(*(secrets.token_hex(16) for _ in range(3)))
        attempt = private.ObserverAttemptExecutor(
            source.store, source.transport, fixture_identity_manifest=source.fixture_identity_manifest,
            monotonic_ns=lambda: nanoseconds(clock()), utc_now=source.utc_now,
        )
        deadline_ns = nanoseconds(deadline)
        require_current()
        observer.require_live_observer_authorization(authorized, source.utc_now())
        started_ns = attempt._read_clock(nanoseconds(deadline - self._operation_timeout))
        if started_ns is None or not started_ns < deadline_ns < 2**64:
            raise _AddScanStop("The backend observation window is unavailable.")
        # Leave half the remaining window for local work, including durable publication.
        # A slow write still has to pass the live fit check before transport.
        limit = (observer.JOB_READ_MAX_REQUEST_BUDGET_MS if kind == "GetJob"
                 else observer.MEMBERSHIP_MAX_REQUEST_BUDGET_MS)
        duration_ms = min(limit, (deadline_ns - started_ns) // 2_000_000)
        if duration_ms <= 0:
            raise _AddScanStop("No whole millisecond fits the backend request.")
        frame = private._c5_request_frame(grant, identity, duration_ms)

        def check(attempt_executor, grant_ref, wire_identity, request):
            require_current()
            if (
                self._running_attempt is not check or attempt_executor is not attempt
                or grant_ref != grant.grant_ref or wire_identity is not identity
                or request is not frame or attempt.store is not source.store
            ):
                raise _AddScanStop("The backend attempt changed.")
            return started_ns, deadline_ns

        self._running_attempt = check
        try:
            result = attempt._run(
                grant.grant_ref, identity, frame, owner=self,
            )
            self._observer_results[operation.operation_id] = result
        finally:
            self._running_attempt = None
        if result.attempt_outcome != "OBSERVED":
            raise _AddScanStop("The private backend observation is incomplete.")

    def _record_result(self, key, passed, *, measurements=()):
        operation = self._live_operation
        scope = dict(operation.arguments).get("observation") if operation else None
        if (
            not passed or self._inactive_baseline is None or self._inactive_observer is None
            or scope not in {"scan_admission", "terminal_scan"} or operation.operation_id != key
        ):
            return super()._record_result(key, passed, measurements=measurements)

        from . import _observer_private_evidence as private
        from . import _observer_successor as observer

        source = self._inactive_observer
        manifest = source.fixture_identity_manifest
        if scope == "scan_admission":
            item = private.host_source("fixture-identity-manifest", manifest._source_bytes, key)
            value = manifest
        else:
            value = observer.parse_c5_fixture_baseline_source(
                self._inactive_baseline, authorized_session=source.store.authorized_session,
            )
            if (
                not value.intact or value.fixture_set_sha256 != manifest.fixture_set_sha256
                or value.fixture_byte_inventory_sha256 != manifest.fixture_byte_inventory_sha256
                or value.verified_at_utc > _admission._add_scan_timestamp(self._logical_now())
            ):
                raise _AddScanStop("The independent fixture baseline is unavailable.")
            item = private.host_source("fixture-baseline", self._inactive_baseline, key)
        refs = self._evidence_refs
        try:
            self._evidence_refs = (*refs, item.source_evidence_ref)
            super()._record_result(key, passed, measurements=measurements)
        finally:
            self._evidence_refs = refs
        self._host_inputs[scope] = (replace(value, source_ref=item.source_evidence_ref), item)

    def _publish_backend(self, operation):
        from . import _observer_private_evidence as private

        if self._cleanup_attempted or self._live_operation is not operation:
            raise _AddScanStop("The membership observation window closed.")
        self._budget()
        store = self._inactive_observer.store
        terminal_id, = (
            grant.operation_id for grant in store.authorized_session.extension.attempt_grants
            if grant.source_artifact_scope == "C5TerminalAddScanV1"
        )
        terminal = self._observer_results[terminal_id].observation
        membership = self._observer_results[operation.operation_id].observation
        manifest, identity_input = self._host_inputs["scan_admission"]
        baseline, baseline_input = self._host_inputs["terminal_scan"]
        window, window_input = store.admission_window(terminal, membership)
        key = operation.operation_id + ":admission-window"
        request = replace(self._request(key), expected_head_sha256=window.ledger_head_sha256)
        rules = self._spec.rules
        self._writer.append_assertion(
            self._spec.session_id,
            evidence.AssertionObservation(
                assertion_ref=_admission._add_scan_alias("assertion", f"{self._spec.session_id}:{key}"),
                rules_ref=rules.rules_ref, rules_version=rules.rules_version,
                rules_sha256=rules.rules_sha256, observed_at=request.occurred_at,
                expected_outcome=evidence.AssertionOutcome.PASSED,
                actual_outcome=evidence.AssertionOutcome.PASSED,
                evidence_refs=(window_input.source_evidence_ref,), measurements=(),
            ),
            request,
        )
        self._candidate_publication = private.ObserverCandidateExecutor(
            store.authorized_session, store
        ).execute(
            membership.grant_ref, membership.identity, membership,
            terminal=terminal, fixture_baseline=baseline, fixture_identity_manifest=manifest,
            admission_window=window, host_sources=(identity_input, baseline_input, window_input),
        )

    def _run_read_only(self, operation: OperationAuthorization) -> None:
        observation = dict(operation.arguments).get("observation")
        if observation in {"scan_admission", "job_status", "terminal_scan"}:
            super()._run_read_only(operation)
            return
        if observation != "library_complete_membership":
            raise _AddScanStop(
                "Dependent Library observations remain unattempted without complete membership proof."
            )

        from .physical import _library_interaction_ui as library_ui
        from .physical import ui

        self._library_membership_attempted = True
        case_key = self._interaction_case_key(0)
        attest = self._inactive_observer is not None and self._inactive_baseline is not None
        self._record_intent(operation.operation_id if attest else case_key)
        try:
            if not self._terminal_scan_observed or self._terminal_scan != "complete":
                raise ui.UIBlocked(
                    "Library membership observation requires a terminal successful scan."
                )
            self._verify_target_foreground(operation, QUALIFICATION_PACKAGE)
            self._observe_package(operation)
            nodes = self._capture_issue27_library_nodes(operation)
            if self._inactive_observer is not None:
                self._observe_backend(operation, "AllActiveLibraryMembership")
                if attest:
                    # Completion records acquisition only. The UI still needs its own proof.
                    self._record_result(operation.operation_id, True)
                    self._publish_backend(operation)
                    self._record_intent(case_key)
            visible = library_ui.observe_issue27_fixture_library_results(
                nodes,
                self._expectations,
            )
            library_ui.require_verified_fixture_library_exhaustion(
                nodes,
                self._expectations,
                snapshots=(visible.fixture_ordinals,),
            )
        except ui.UIFailed:
            self._blocker = self._blocker or (
                "The qualification UI explicitly reported a Library product failure."
            )
            self._assertion_failed = True
            self._record_interaction_case(0, evidence.AssertionOutcome.FAILED)
            self._library_membership_result_recorded = True
            raise _AddScanStop(self._blocker) from None
        except Exception:
            self._blocker = self._blocker or (
                "The pinned Release accessibility contract cannot prove complete Library membership and pagination."
            )
            self._record_interaction_case(0, evidence.AssertionOutcome.BLOCKED)
            self._library_membership_result_recorded = True
            raise _AddScanStop(self._blocker) from None
        self._blocker = self._blocker or (
            "The pinned Release accessibility contract cannot prove complete Library membership and pagination."
        )
        self._record_interaction_case(0, evidence.AssertionOutcome.BLOCKED)
        self._library_membership_result_recorded = True
        raise _AddScanStop(self._blocker)

    def execute(self, *, now: datetime | None = None) -> AddScanExecutionResult:
        return _admission._execute_closed_admitted_session(self, now=now)


def _dispatch_library_interaction_operation(
    executor: _LibraryInteractionOperationExecutor,
    operation: OperationAuthorization,
) -> None:
    """Dispatch only operations accepted by the distinct Issue #27 validator."""
    action = dict(operation.arguments).get("action")
    if operation.category in {
        OperationCategory.INSTALL_ABSENT,
        OperationCategory.RESET_DATA,
    }:
        executor._run_setup(operation)
    elif action == "stage_approved_fixture_set":
        executor._run_stage(operation)
        executor._append_lifecycle(
            evidence.Lifecycle.PREPARATION_COMPLETED,
            "preparation-completed",
        )
        executor._append_lifecycle(
            evidence.Lifecycle.EXECUTION_STARTED,
            "execution-started",
        )
    elif operation.category is OperationCategory.LAUNCH:
        executor._run_launch(operation)
    elif operation.category is OperationCategory.NAVIGATION:
        executor._run_navigation(operation)
    elif operation.category is OperationCategory.READ_ONLY:
        executor._run_read_only(operation)
    elif action == "remove_session_owned_fixture_set":
        raise _AddScanStop(
            "The Issue #27 cleanup operation is handled only after all case outcomes are recorded."
        )
    else:
        raise _AddScanStop("The plan contains an unsupported operation category.")


def _finalize_library_interaction_execution(
    executor: _LibraryInteractionOperationExecutor,
    operations: tuple[OperationAuthorization, ...],
) -> None:
    """Append all Issue #27 case outcomes before its one cleanup attempt."""
    executor._request_scan_recovery_if_unresolved()
    try:
        executor._record_interaction_cases_before_cleanup()
    except KeyboardInterrupt:
        executor._interrupted = True
        executor._interaction_case_append_failed = True
        executor._blocker = executor._blocker or (
            "Execution was interrupted while recording required Issue #27 case outcomes."
        )
    except Exception:
        executor._blocker = executor._blocker or (
            "A dependent assertion could not be durably recorded."
        )
    if executor._interaction_case_outcomes_complete:
        executor._attempt_owned_cleanup(operations)
    else:
        executor._withhold_cleanup_for_incomplete_case_evidence()
