#!/usr/bin/env python3
"""Aggregate observer measurement JSONL while retaining every source sample."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import defaultdict
from pathlib import Path
from statistics import median
from typing import Any

if __package__:
    from . import observer_measurement_limits as evidence_limits
else:
    import observer_measurement_limits as evidence_limits


REPORT_SCHEMA_VERSION = 2
MAX_JSONL_ROW_BYTES = evidence_limits.MAX_JSONL_ROW_BYTES
MAX_JSONL_TOTAL_BYTES = evidence_limits.MAX_JSONL_TOTAL_BYTES
MAX_JSONL_ROWS = evidence_limits.MAX_JSONL_ROWS
SAMPLE_MODES = frozenset({"fresh", "warm", "control", "teardown"})
RECORD_FIELDS = frozenset(
    {
        "schemaVersion",
        "runId",
        "profileId",
        "operation",
        "sampleMode",
        "sampleIndex",
        "valid",
        "invalidationReasons",
        "checkpoints",
        "nativeReport",
        "harness",
    }
)
OPTIONAL_RECORD_FIELDS = frozenset(
    {
        "processInstanceId",
        "terminalStatus",
        "phaseMemoryObservations",
        "fixtureMethodology",
        "cacheState",
        "fixtureManifestSha256",
        "nativeOutcome",
    }
)
NATIVE_FAILURE_CODES = frozenset(
    {
        "Busy",
        "Cancelled",
        "TimedOut",
        "StaleLibraryView",
        "InvalidLibraryViewToken",
        "UnauthorizedPeer",
        "UnsupportedVersion",
        "UnsupportedOperation",
        "MalformedRequest",
        "IncompleteEvidence",
        "IncompleteHistory",
        "IncompleteMembership",
        "IntegrityConflict",
        "ResourceLimitExceeded",
        "NotReady",
        "InternalError",
        "ApplicationFailure",
    }
)
NATIVE_FAILURE_STAGES = frozenset(
    {
        "Accept",
        "AuthenticatePeer",
        "Parse",
        "Validate",
        "Read",
        "Assemble",
        "Serialize",
        "Cancel",
        "Transport",
    }
)
NATIVE_BRIDGE_ERROR_CODES = frozenset(
    {
        "RunNotQueued",
        "InvalidRequest",
        "InvalidCancelPhase",
        "InvalidPriorGameIds",
        "UnsupportedOperation",
        "MalformedRequest",
        "ResourceLimitExceeded",
        "MeasurementWorkerUnavailable",
        "MeasurementWorkerPanicked",
        "ClockUnavailable",
        "ResponseFrameFailed",
        "InvalidUtf8",
        "RuntimeNotReady",
        "NativeCallException",
        "NativeLinkageError",
        "Other",
    }
)
NATIVE_FIXTURE_FAILURE_STAGES = frozenset(
    {
        "fixture_preparation",
        "retained_fixture_validation",
        "runtime_availability",
        "manifest_verification",
        "fixture_timeout",
        "storage_permission",
        "fixture_native_operation",
    }
)
NATIVE_FIXTURE_FAILURE_CODES = frozenset(
    {
        "InvalidFixtureProfile",
        "FixtureProfileConflict",
        "FixtureManifestMismatch",
        "ResourceLimitExceeded",
        "ApplicationQueryFailure",
        "ExecutorFailure",
        "SerializationFailure",
        "ExecutorBusy",
        "FixtureOperationCancelled",
        "NativeFixtureError",
        "RuntimeNotReady",
        "RuntimeInitializationFailed",
        "NativeLinkageError",
        "NativeCallException",
        "MalformedManifest",
        "PreparationTimeout",
        "ValidationTimeout",
        "StorageAccessMissing",
    }
)
NATIVE_CLEANUP_PHASES = frozenset(
    {"idle", "sql", "assembly", "serialization", "complete"}
)
NATIVE_OUTCOME_KINDS = frozenset(
    {
        "complete_success",
        "typed_failure",
        "native_request_timeout",
        "resource_limit_rejection",
        "response_serialization_failure",
        "native_cleanup_incomplete",
        "native_bridge_error",
        "invalid_response",
        "not_applicable",
        "fixture_failure",
    }
)
NOT_APPLICABLE_TERMINAL_OUTCOMES = {
    "InstrumentationControl": (
        "instrumentation_control",
        "Instrumentation control complete",
    ),
    "RuntimeTeardown": ("runtime_teardown", "Runtime teardown complete"),
}
CHECKPOINT_FIELDS = frozenset(
    {"phase", "elapsedRealtimeNs", "pssKb", "samplingDurationNs"}
)
OPTIONAL_CHECKPOINT_FIELDS = frozenset({"periodic"})
PHASE_MEMORY_OBSERVATION_FIELDS = frozenset(
    {"phase", "available", "unavailableReason", "checkpoint"}
)
PHASE_MEMORY_PHASES = frozenset({"sql", "assembly", "serialization"})
PHASE_MEMORY_UNAVAILABLE_REASON = "not_observed_by_async_pss_sampler"
HARNESS_FIELDS = frozenset(
    {"pssSamplingDurationNs", "artificialGateDelayNs", "notes"}
)
OPTIONAL_HARNESS_FIELDS = frozenset(
    {
        "baselinePssKb",
        "peakPssKb",
        "incrementalPssKb",
        "recoveryPssKb",
        "peakPhase",
        "peakElapsedRealtimeNs",
        "pssSampleCount",
        "periodicPssSampleCount",
        "periodicPssSamplingEnabled",
        "phasePollingCount",
        "phasePollingDurationNs",
        "controlWindowNs",
        "runtimeTeardownDurationNs",
        "processFileDescriptorCountBefore",
        "processFileDescriptorCountAfter",
        "processFileDescriptorCountRecovery",
        "runtimeReadyAtRecovery",
    }
)
PSS_HARNESS_FIELDS = frozenset(
    {"baselinePssKb", "peakPssKb", "incrementalPssKb", "recoveryPssKb"}
)
HARNESS_COUNTER_FIELDS = frozenset(
    {"pssSampleCount", "periodicPssSampleCount", "phasePollingCount"}
)
HARNESS_DURATION_FIELDS = frozenset(
    {"phasePollingDurationNs", "controlWindowNs", "runtimeTeardownDurationNs"}
)
HARNESS_TIMESTAMP_FIELDS = frozenset({"peakElapsedRealtimeNs"})
HARNESS_FD_COUNT_FIELDS = frozenset(
    {
        "processFileDescriptorCountBefore",
        "processFileDescriptorCountAfter",
        "processFileDescriptorCountRecovery",
    }
)
NUMERIC_TEXT = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
NATIVE_NUMERIC_FIELD_SUFFIXES = ("Ns", "Bytes", "Kb", "Count", "Phase")
NATIVE_NUMERIC_FIELD_NAMES = frozenset(
    {
        "processFileDescriptorCountBefore",
        "processFileDescriptorCountAfter",
        "processFileDescriptorCountRecovery",
    }
)


class ReportError(ValueError):
    """A sample row or aggregate report cannot be processed."""


def _object_without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ReportError(f"duplicate object key {key!r}")
        result[key] = value
    return result


def _reject_non_finite_json_number(value: str) -> None:
    raise ReportError(f"non-finite JSON number {value}")


def _require_fields(
    value: dict[str, Any], required: frozenset[str], optional: frozenset[str], context: str
) -> None:
    keys = set(value)
    missing = sorted(required - keys)
    extra = sorted(keys - required - optional)
    if missing or extra:
        details = []
        if missing:
            details.append(f"missing fields: {', '.join(missing)}")
        if extra:
            details.append(f"unexpected fields: {', '.join(extra)}")
        raise ReportError(f"{context}: " + "; ".join(details))


def _non_empty_string(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReportError(f"{context} must be a non-empty string")
    return value


def _non_negative_integer(value: Any, context: str) -> int:
    if type(value) is not int or value < 0:
        raise ReportError(f"{context} must be a non-negative integer")
    return value


def _numeric_measurement(value: Any) -> int | float | None:
    """Convert JSON numbers and numeric strings to finite report values."""
    if type(value) is int:
        return value
    if type(value) is float:
        return value if math.isfinite(value) else None
    if isinstance(value, str) and NUMERIC_TEXT.fullmatch(value):
        try:
            if re.fullmatch(r"[+-]?[0-9]+", value):
                return int(value)
            parsed = float(value)
        except (OverflowError, ValueError):
            return None
        return parsed if math.isfinite(parsed) else None
    return None


def _finite_numeric_measurement(value: int | float) -> bool:
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def _is_native_numeric_field(name: str) -> bool:
    return name.endswith(NATIVE_NUMERIC_FIELD_SUFFIXES) or name in NATIVE_NUMERIC_FIELD_NAMES


def _validate_native_report_values(native_report: dict[str, Any], context: str) -> None:
    for name, value in native_report.items():
        field_context = f"{context}.nativeReport[{name!r}]"
        numeric_field = _is_native_numeric_field(name)
        if type(value) in (int, float):
            if not _finite_numeric_measurement(value) or value < 0:
                raise ReportError(
                    f"{field_context} must be a non-negative finite numeric measurement"
                )
            continue
        if value is None:
            continue
        if isinstance(value, str):
            looks_numeric = NUMERIC_TEXT.fullmatch(value) is not None
            if not numeric_field and not looks_numeric:
                continue
            parsed = _numeric_measurement(value)
            if parsed is None or not _finite_numeric_measurement(parsed):
                raise ReportError(f"{field_context} must be a finite numeric measurement")
            if parsed < 0:
                raise ReportError(f"{field_context} must be a non-negative numeric measurement")
            continue
        if numeric_field:
            raise ReportError(f"{field_context} must be a numeric measurement or null")


def _validate_phase_memory_observations(observations: Any, context: str) -> None:
    if not isinstance(observations, list):
        raise ReportError(f"{context} must be an array")
    seen_phases: set[str] = set()
    for index, observation in enumerate(observations):
        observation_context = f"{context}[{index}]"
        if not isinstance(observation, dict):
            raise ReportError(f"{observation_context} must be a JSON object")
        _require_fields(
            observation,
            PHASE_MEMORY_OBSERVATION_FIELDS,
            frozenset(),
            observation_context,
        )
        phase = _non_empty_string(observation["phase"], f"{observation_context}.phase")
        if phase not in PHASE_MEMORY_PHASES:
            raise ReportError(f"{observation_context}.phase is not a recognized ObserverV1 phase")
        if phase in seen_phases:
            raise ReportError(f"{context} contains duplicate phase {phase!r}")
        seen_phases.add(phase)
        available = observation["available"]
        if type(available) is not bool:
            raise ReportError(f"{observation_context}.available must be a boolean")

        reason = observation["unavailableReason"]
        checkpoint = observation["checkpoint"]
        if not available:
            if reason != PHASE_MEMORY_UNAVAILABLE_REASON:
                raise ReportError(
                    f"{observation_context}.unavailableReason must identify a missed asynchronous sample"
                )
            if checkpoint is not None:
                raise ReportError(f"{observation_context}.checkpoint must be null when unavailable")
            continue

        if reason is not None:
            raise ReportError(f"{observation_context}.unavailableReason must be null when available")
        if not isinstance(checkpoint, dict):
            raise ReportError(f"{observation_context}.checkpoint must be an object when available")
        _require_fields(
            checkpoint,
            CHECKPOINT_FIELDS,
            OPTIONAL_CHECKPOINT_FIELDS,
            f"{observation_context}.checkpoint",
        )
        if checkpoint["phase"] != f"phase:{phase}":
            raise ReportError(f"{observation_context}.checkpoint phase does not match its observation")
        for field in ("elapsedRealtimeNs", "pssKb", "samplingDurationNs"):
            _non_negative_integer(checkpoint[field], f"{observation_context}.checkpoint.{field}")
        if "periodic" in checkpoint and checkpoint["periodic"] is not False:
            raise ReportError(f"{observation_context}.checkpoint must be a named phase sample")


def _validate_native_outcome(record: dict[str, Any], context: str) -> str:
    """Validate a native outcome against its terminal status and operation."""
    if "nativeOutcome" not in record:
        return "legacy_unspecified"

    outcome = record["nativeOutcome"]
    outcome_context = f"{context}.nativeOutcome"
    if not isinstance(outcome, dict):
        raise ReportError(f"{outcome_context} must be a JSON object")
    kind = outcome.get("kind")
    if not isinstance(kind, str) or kind not in NATIVE_OUTCOME_KINDS:
        raise ReportError(f"{outcome_context}.kind is not recognized")

    fields_by_kind = {
        "complete_success": {"kind"},
        "typed_failure": {"kind", "failureCode", "failureStage"},
    "native_request_timeout": {
        "kind",
        "failureCode",
        "failureStage",
        "configuredDeadlineMs",
        "elapsedMs",
    },
        "resource_limit_rejection": {"kind", "failureCode", "failureStage"},
        "response_serialization_failure": {"kind", "failureCode", "failureStage"},
        "native_cleanup_incomplete": {
            "kind",
            "workerQuarantined",
            "activePhaseAtCollection",
            "cancellationGateWaiting",
        "configuredDeadlineMs",
        "elapsedMs",
        },
        "native_bridge_error": {"kind", "code"},
        "invalid_response": {"kind"},
        "not_applicable": {"kind", "reason"},
        "fixture_failure": {
            "kind",
            "stage",
            "code",
            "configuredDeadlineMs",
            "elapsedMs",
        },
    }
    _require_fields(outcome, frozenset(fields_by_kind[kind]), frozenset(), outcome_context)

    terminal_status = record.get("terminalStatus")
    if not isinstance(terminal_status, str) or not terminal_status:
        raise ReportError(f"{outcome_context} requires a terminalStatus")
    operation = record["operation"]
    invalidation_reasons = record["invalidationReasons"]

    if kind in {
        "typed_failure",
        "native_request_timeout",
        "resource_limit_rejection",
        "response_serialization_failure",
    }:
        code = outcome["failureCode"]
        stage = outcome["failureStage"]
        if not isinstance(code, str) or code not in NATIVE_FAILURE_CODES:
            raise ReportError(f"{outcome_context}.failureCode is not recognized")
        if not isinstance(stage, str) or stage not in NATIVE_FAILURE_STAGES:
            raise ReportError(f"{outcome_context}.failureStage is not recognized")
        if kind == "typed_failure":
            if code in {"TimedOut", "ResourceLimitExceeded"} or stage == "Serialize":
                raise ReportError(f"{outcome_context}.kind does not match its failureCode and stage")
            if code == "Cancelled" and (
                stage != "Cancel"
                or operation
                not in {
                    "AllActiveLibraryMembership",
                    "RetainedHistorySnapshotCancellation",
                }
            ):
                raise ReportError(
                    f"{outcome_context} does not match the cancellation operation"
                )
            if operation == "GetJobMissing" and (
                code != "IncompleteHistory" or stage != "Read"
            ):
                raise ReportError(
                    f"{outcome_context} does not match the missing-job failure"
                )
            allowed_statuses = (
                {"Cancelled", "Cancelled and executor reused"}
                if code == "Cancelled"
                else {"Typed failure complete", f"Failed: {code}"}
            )
        elif kind == "native_request_timeout":
            if code != "TimedOut":
                raise ReportError(f"{outcome_context}.kind does not match its failureCode")
            allowed_statuses = {"Failed: TimedOut"}
        elif kind == "resource_limit_rejection":
            if code != "ResourceLimitExceeded" or stage == "Serialize":
                raise ReportError(f"{outcome_context}.kind does not match its failureCode and stage")
            allowed_statuses = {"Failed: ResourceLimitExceeded"}
        else:
            if stage != "Serialize":
                raise ReportError(f"{outcome_context}.kind requires the Serialize stage")
            allowed_statuses = {f"Failed: {code}"}
        if terminal_status not in allowed_statuses:
            raise ReportError(f"{outcome_context} conflicts with terminalStatus")
        if kind == "native_request_timeout":
            deadline = _non_negative_integer(
                outcome["configuredDeadlineMs"],
                f"{outcome_context}.configuredDeadlineMs",
            )
            if deadline == 0:
                raise ReportError(f"{outcome_context}.configuredDeadlineMs must be positive")
            _non_negative_integer(outcome["elapsedMs"], f"{outcome_context}.elapsedMs")
    elif kind == "complete_success":
        if operation in NOT_APPLICABLE_TERMINAL_OUTCOMES:
            raise ReportError(
                f"{outcome_context}.kind must be not_applicable for {operation}"
            )
        allowed_statuses = (
            {"Executor contention complete", "Executor contention not confirmed"}
            if operation == "ExecutorContention"
            else {"Complete"}
        )
        if terminal_status not in allowed_statuses:
            raise ReportError(f"{outcome_context} conflicts with terminalStatus")
    elif kind == "native_cleanup_incomplete":
        if type(outcome["workerQuarantined"]) is not bool:
            raise ReportError(f"{outcome_context}.workerQuarantined must be boolean")
        if outcome["workerQuarantined"] is not True:
            raise ReportError(
                f"{outcome_context}.workerQuarantined must be true for incomplete cleanup"
            )
        if type(outcome["cancellationGateWaiting"]) is not bool:
            raise ReportError(f"{outcome_context}.cancellationGateWaiting must be boolean")
        phase = outcome["activePhaseAtCollection"]
        if not isinstance(phase, str) or phase not in NATIVE_CLEANUP_PHASES:
            raise ReportError(f"{outcome_context}.activePhaseAtCollection is not recognized")
        if terminal_status != "Measurement incomplete; native work remains quarantined":
            raise ReportError(f"{outcome_context} conflicts with terminalStatus")
        deadline = _non_negative_integer(
            outcome["configuredDeadlineMs"],
            f"{outcome_context}.configuredDeadlineMs",
        )
        if deadline == 0:
            raise ReportError(f"{outcome_context}.configuredDeadlineMs must be positive")
        _non_negative_integer(outcome["elapsedMs"], f"{outcome_context}.elapsedMs")
        if record["valid"] or "native_operation_incomplete" not in invalidation_reasons:
            raise ReportError(f"{outcome_context} conflicts with validity and invalidationReasons")
    elif kind == "native_bridge_error":
        code = outcome["code"]
        if not isinstance(code, str) or code not in NATIVE_BRIDGE_ERROR_CODES:
            raise ReportError(f"{outcome_context}.code is not recognized")
        if terminal_status != "Invalid ObserverV1 response":
            raise ReportError(f"{outcome_context} conflicts with terminalStatus")
        if record["valid"] or "invalid_native_response" not in invalidation_reasons:
            raise ReportError(f"{outcome_context} conflicts with validity and invalidationReasons")
    elif kind == "invalid_response":
        if terminal_status != "Invalid ObserverV1 response":
            raise ReportError(f"{outcome_context} conflicts with terminalStatus")
        if record["valid"] or "invalid_native_response" not in invalidation_reasons:
            raise ReportError(f"{outcome_context} conflicts with validity and invalidationReasons")
    elif kind == "fixture_failure":
        stage = outcome["stage"]
        code = outcome["code"]
        if not isinstance(stage, str) or stage not in NATIVE_FIXTURE_FAILURE_STAGES:
            raise ReportError(f"{outcome_context}.stage is not recognized")
        if not isinstance(code, str) or code not in NATIVE_FIXTURE_FAILURE_CODES:
            raise ReportError(f"{outcome_context}.code is not recognized")
        deadline = outcome["configuredDeadlineMs"]
        if deadline is not None and (type(deadline) is not int or deadline < 0):
            raise ReportError(f"{outcome_context}.configuredDeadlineMs must be non-negative or null")
        if type(outcome["elapsedMs"]) is not int or outcome["elapsedMs"] < 0:
            raise ReportError(f"{outcome_context}.elapsedMs must be a non-negative integer")
        if terminal_status != "Fixture setup failed" or record["valid"]:
            raise ReportError(f"{outcome_context} conflicts with terminalStatus and validity")
        expected_reason = f"fixture_failure:{stage}:{code}"
        if expected_reason not in invalidation_reasons:
            raise ReportError(f"{outcome_context} conflicts with invalidationReasons")
    else:
        expected = NOT_APPLICABLE_TERMINAL_OUTCOMES.get(operation)
        if expected is None or outcome["reason"] != expected[0]:
            raise ReportError(f"{outcome_context}.reason is not valid for this operation")
        if terminal_status != expected[1]:
            raise ReportError(f"{outcome_context} conflicts with terminalStatus")

    return kind


def validate_native_outcome(record: dict[str, Any], context: str = "record") -> str:
    """Check the recorded outcome against its operation and terminal status."""
    return _validate_native_outcome(record, context)


def _validate_record(record: Any, context: str) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ReportError(f"{context} must be a JSON object")
    _require_fields(record, RECORD_FIELDS, OPTIONAL_RECORD_FIELDS, context)
    if type(record["schemaVersion"]) is not int or record["schemaVersion"] != 1:
        raise ReportError(f"{context}.schemaVersion must be 1")
    for field in ("runId", "profileId", "operation"):
        _non_empty_string(record[field], f"{context}.{field}")
    if "processInstanceId" in record:
        process_instance_id = record["processInstanceId"]
        if not isinstance(process_instance_id, str) or not re.fullmatch(
            r"[0-9a-f]{32}", process_instance_id
        ):
            raise ReportError(f"{context}.processInstanceId must be 32 lowercase hexadecimal characters")
    sample_mode = record["sampleMode"]
    if not isinstance(sample_mode, str) or sample_mode not in SAMPLE_MODES:
        raise ReportError(f"{context}.sampleMode must be one of {', '.join(sorted(SAMPLE_MODES))}")
    _non_negative_integer(record["sampleIndex"], f"{context}.sampleIndex")
    if type(record["valid"]) is not bool:
        raise ReportError(f"{context}.valid must be a boolean")
    terminal_status = record.get("terminalStatus")
    if terminal_status is not None:
        _non_empty_string(terminal_status, f"{context}.terminalStatus")
    fixture_fields = {
        "fixtureMethodology",
        "cacheState",
        "fixtureManifestSha256",
    }
    present_fixture_fields = fixture_fields & set(record)
    if present_fixture_fields and present_fixture_fields != fixture_fields:
        raise ReportError(f"{context} must provide the complete fixture methodology identity")
    if present_fixture_fields:
        _non_empty_string(record["fixtureMethodology"], f"{context}.fixtureMethodology")
        _non_empty_string(record["cacheState"], f"{context}.cacheState")
        if not isinstance(record["fixtureManifestSha256"], str) or not re.fullmatch(
            r"[0-9a-f]{64}", record["fixtureManifestSha256"]
        ):
            raise ReportError(f"{context}.fixtureManifestSha256 must be 64 lowercase hexadecimal characters")

    reasons = record["invalidationReasons"]
    if not isinstance(reasons, list) or any(not isinstance(reason, str) for reason in reasons):
        raise ReportError(f"{context}.invalidationReasons must be an array of strings")
    if record["valid"] != (not reasons):
        raise ReportError(
            f"{context}.valid must be true exactly when invalidationReasons is empty"
        )
    validate_native_outcome(record, context)

    checkpoints = record["checkpoints"]
    if not isinstance(checkpoints, list):
        raise ReportError(f"{context}.checkpoints must be an array")
    for index, checkpoint in enumerate(checkpoints):
        checkpoint_context = f"{context}.checkpoints[{index}]"
        if not isinstance(checkpoint, dict):
            raise ReportError(f"{checkpoint_context} must be a JSON object")
        _require_fields(
            checkpoint,
            CHECKPOINT_FIELDS,
            OPTIONAL_CHECKPOINT_FIELDS,
            checkpoint_context,
        )
        _non_empty_string(checkpoint["phase"], f"{checkpoint_context}.phase")
        for field in ("elapsedRealtimeNs", "pssKb", "samplingDurationNs"):
            _non_negative_integer(checkpoint[field], f"{checkpoint_context}.{field}")
        if "periodic" in checkpoint and type(checkpoint["periodic"]) is not bool:
            raise ReportError(f"{checkpoint_context}.periodic must be a boolean")

    if "phaseMemoryObservations" in record:
        _validate_phase_memory_observations(
            record["phaseMemoryObservations"],
            f"{context}.phaseMemoryObservations",
        )

    native_report = record["nativeReport"]
    if not isinstance(native_report, dict):
        raise ReportError(f"{context}.nativeReport must be a JSON object")
    for name, value in native_report.items():
        if not isinstance(name, str) or (
            type(value) not in (str, int, float, bool) and value is not None
        ):
            raise ReportError(f"{context}.nativeReport values must be strings, numbers, booleans, or null")
    _validate_native_report_values(native_report, context)

    harness = record["harness"]
    if not isinstance(harness, dict):
        raise ReportError(f"{context}.harness must be a JSON object")
    native_outcome = record.get("nativeOutcome")
    fixture_failed_before_sampling = (
        isinstance(native_outcome, dict)
        and native_outcome.get("kind") == "fixture_failure"
    )
    required_harness_fields = (
        frozenset()
        if fixture_failed_before_sampling
        else frozenset({"pssSamplingDurationNs", "artificialGateDelayNs"})
    )
    _require_fields(
        harness,
        required_harness_fields,
        frozenset({"pssSamplingDurationNs", "artificialGateDelayNs", "notes"})
        | OPTIONAL_HARNESS_FIELDS,
        f"{context}.harness",
    )
    for field in ("pssSamplingDurationNs", "artificialGateDelayNs"):
        if field not in harness:
            continue
        value = _numeric_measurement(harness[field])
        if value is None or value < 0:
            raise ReportError(f"{context}.harness.{field} must be a non-negative number")
    for field in PSS_HARNESS_FIELDS:
        if field in harness and harness[field] is not None:
            _non_negative_integer(harness[field], f"{context}.harness.{field}")
    for field in HARNESS_COUNTER_FIELDS | HARNESS_DURATION_FIELDS:
        if field in harness:
            _non_negative_integer(harness[field], f"{context}.harness.{field}")
    if (
        "periodicPssSamplingEnabled" in harness
        and type(harness["periodicPssSamplingEnabled"]) is not bool
    ):
        raise ReportError(
            f"{context}.harness.periodicPssSamplingEnabled must be boolean"
        )
    for field in HARNESS_TIMESTAMP_FIELDS:
        if field in harness and harness[field] is not None:
            _non_negative_integer(harness[field], f"{context}.harness.{field}")
    if "peakPhase" in harness and not isinstance(harness["peakPhase"], str):
        raise ReportError(f"{context}.harness.peakPhase must be a string")
    for field in HARNESS_FD_COUNT_FIELDS:
        if field in harness:
            count = harness[field]
            if type(count) is not int or count < -1:
                raise ReportError(f"{context}.harness.{field} must be an integer greater than or equal to -1")
    if "runtimeReadyAtRecovery" in harness and type(harness["runtimeReadyAtRecovery"]) is not bool:
        raise ReportError(f"{context}.harness.runtimeReadyAtRecovery must be a boolean")
    if "notes" in harness:
        notes = harness["notes"]
        if not (isinstance(notes, str) or isinstance(notes, list) and all(isinstance(x, str) for x in notes)):
            raise ReportError(f"{context}.harness.notes must be a string or an array of strings")
    return record


def read_samples(path: Path) -> list[dict[str, Any]]:
    """Read every bounded JSONL row before producing a report."""
    rows = []
    try:
        source_lines = evidence_limits.iter_bounded_jsonl_lines(
            path,
            max_row_bytes=MAX_JSONL_ROW_BYTES,
            max_total_bytes=MAX_JSONL_TOTAL_BYTES,
            max_rows=MAX_JSONL_ROWS,
        )
        for line_number, text in source_lines:
            context = f"{path}:line {line_number}"
            if not text.strip():
                raise ReportError(f"{context}: blank lines are not valid JSONL records")
            try:
                record = json.loads(
                    text,
                    object_pairs_hook=_object_without_duplicate_keys,
                    parse_constant=_reject_non_finite_json_number,
                )
            except ReportError as error:
                raise ReportError(f"{context}: {error}") from None
            except (json.JSONDecodeError, ValueError, RecursionError) as error:
                reason = getattr(error, "msg", str(error))
                raise ReportError(f"{context}: invalid JSON: {reason}") from None
            rows.append(_validate_record(record, context))
    except evidence_limits.EvidenceLimitError as error:
        raise ReportError(str(error)) from None
    except UnicodeDecodeError as error:
        raise ReportError(str(error)) from None
    return rows


def _measurements(record: dict[str, Any]) -> dict[str, int | float]:
    values: dict[str, int | float] = {}
    for name, raw in record["nativeReport"].items():
        number = _numeric_measurement(raw)
        if number is not None:
            values[name] = number

    checkpoints = record["checkpoints"]
    if checkpoints:
        values["peakPssKb"] = max(item["pssKb"] for item in checkpoints)
        baselines = [item for item in checkpoints if item["phase"] == "baseline"]
        if baselines:
            baseline = min(baselines, key=lambda item: item["elapsedRealtimeNs"])
            values["baselinePssKb"] = baseline["pssKb"]
            values["incrementalPssKb"] = values["peakPssKb"] - baseline["pssKb"]
        recoveries = [item for item in checkpoints if item["phase"] == "recovery"]
        if recoveries:
            recovery = max(recoveries, key=lambda item: item["elapsedRealtimeNs"])
            values["recoveryPssKb"] = recovery["pssKb"]

    harness = record["harness"]
    for metric in PSS_HARNESS_FIELDS:
        if metric in harness:
            number = _numeric_measurement(harness[metric])
            if number is None:
                values.pop(metric, None)
            else:
                values[metric] = number
    for metric in (
        HARNESS_COUNTER_FIELDS
        | HARNESS_DURATION_FIELDS
        | HARNESS_TIMESTAMP_FIELDS
        | HARNESS_FD_COUNT_FIELDS
    ):
        if metric not in harness:
            continue
        number = _numeric_measurement(harness[metric])
        if number is not None and not (metric in HARNESS_FD_COUNT_FIELDS and number < 0):
            values[metric] = number

    values["harnessPssSamplingDurationNs"] = _numeric_measurement(
        harness.get("pssSamplingDurationNs")
    )  # type: ignore[assignment]
    values["artificialGateDelayNs"] = _numeric_measurement(
        harness.get("artificialGateDelayNs")
    )  # type: ignore[assignment]
    return values


def _statistics(values: list[int | float]) -> dict[str, int | float]:
    ordered = sorted(values)
    rank = math.ceil(0.95 * len(ordered))
    return {
        "sampleCount": len(ordered),
        "median": median(ordered),
        "p95NearestRank": ordered[rank - 1],
        "maximum": ordered[-1],
    }


def _difference(left: int | float, right: int | float) -> int | float:
    return left - right


def build_report(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep source rows and summarize numeric measurements from valid samples."""
    values_by_group: dict[
        tuple[str, str, str, str, str, str, str, str, str], list[int | float]
    ] = defaultdict(list)
    aggregate_exclusions = []
    for index, row in enumerate(rows):
        _validate_record(row, f"sample {index}")
        if not row["valid"]:
            continue
        terminal_status = row.get("terminalStatus")
        if terminal_status is None:
            aggregate_exclusions.append(
                {
                    "sampleIndex": row["sampleIndex"],
                    "runId": row["runId"],
                    "profileId": row["profileId"],
                    "operation": row["operation"],
                    "sampleMode": row["sampleMode"],
                    "reason": "terminal_status_unavailable",
                }
            )
            continue
        fixture_methodology = row.get("fixtureMethodology", "legacy-unspecified")
        cache_state = row.get("cacheState", "legacy-unspecified")
        native_outcome_kind = row.get("nativeOutcome", {}).get(
            "kind", "legacy_unspecified"
        )
        periodic_pss_sampling = row["harness"].get("periodicPssSamplingEnabled")
        pss_sampling_state = (
            "unspecified"
            if periodic_pss_sampling is None
            else "enabled"
            if periodic_pss_sampling
            else "disabled"
        )
        for metric, value in _measurements(row).items():
            values_by_group[
                (
                    row["profileId"],
                    row["operation"],
                    row["sampleMode"],
                    terminal_status,
                    fixture_methodology,
                    cache_state,
                    native_outcome_kind,
                    pss_sampling_state,
                    metric,
                )
            ].append(value)

    groups = []
    by_profile_operation_metric: dict[
        tuple[str, str, str, str, str, str, str], dict[str, list[dict[str, Any]]]
    ] = defaultdict(lambda: defaultdict(list))
    for key in sorted(values_by_group):
        (
            profile_id,
            operation,
            sample_mode,
            terminal_status,
            fixture_methodology,
            cache_state,
            native_outcome_kind,
            pss_sampling_state,
            metric,
        ) = key
        group = {
            "profileId": profile_id,
            "operation": operation,
            "sampleMode": sample_mode,
            "terminalStatus": terminal_status or None,
            "fixtureMethodology": fixture_methodology,
            "cacheState": cache_state,
            "nativeOutcomeKind": native_outcome_kind,
            "periodicPssSamplingEnabled": {
                "enabled": True,
                "disabled": False,
                "unspecified": None,
            }[pss_sampling_state],
            "metric": metric,
            **_statistics(values_by_group[key]),
        }
        groups.append(group)
        by_profile_operation_metric[
            (
                profile_id,
                operation,
                terminal_status,
                fixture_methodology,
                native_outcome_kind,
                pss_sampling_state,
                metric,
            )
        ][sample_mode].append(group)

    cold_warm = []
    cold_warm_exclusions = []
    for key in sorted(by_profile_operation_metric):
        modes = by_profile_operation_metric[key]
        if "fresh" not in modes or "warm" not in modes:
            continue
        if len(modes["fresh"]) != 1 or len(modes["warm"]) != 1:
            (
                profile_id,
                operation,
                terminal_status,
                fixture_methodology,
                native_outcome_kind,
                pss_sampling_state,
                metric,
            ) = key
            cold_warm_exclusions.append(
                {
                    "profileId": profile_id,
                    "operation": operation,
                    "terminalStatus": terminal_status or None,
                    "fixtureMethodology": fixture_methodology,
                    "nativeOutcomeKind": native_outcome_kind,
                    "periodicPssSamplingEnabled": {
                        "enabled": True,
                        "disabled": False,
                        "unspecified": None,
                    }[pss_sampling_state],
                    "metric": metric,
                    "reason": "multiple_cache_states_for_sample_mode",
                }
            )
            continue
        fresh = modes["fresh"][0]
        warm = modes["warm"][0]
        (
            profile_id,
            operation,
            terminal_status,
            fixture_methodology,
            native_outcome_kind,
            pss_sampling_state,
            metric,
        ) = key
        cold_warm.append(
            {
                "profileId": profile_id,
                "operation": operation,
                "terminalStatus": terminal_status or None,
                "fixtureMethodology": fixture_methodology,
                "nativeOutcomeKind": native_outcome_kind,
            "periodicPssSamplingEnabled": {
                "enabled": True,
                "disabled": False,
                "unspecified": None,
            }[pss_sampling_state],
                "freshCacheState": fresh["cacheState"],
                "warmCacheState": warm["cacheState"],
                "metric": metric,
                "freshSampleCount": fresh["sampleCount"],
                "warmSampleCount": warm["sampleCount"],
                "medianDelta": _difference(fresh["median"], warm["median"]),
                "p95NearestRankDelta": _difference(
                    fresh["p95NearestRank"], warm["p95NearestRank"]
                ),
                "maximumDelta": _difference(fresh["maximum"], warm["maximum"]),
            }
        )

    return {
        "reportSchemaVersion": REPORT_SCHEMA_VERSION,
        "samples": rows,
        "groups": groups,
        "coldMinusWarm": cold_warm,
        "coldWarmExclusions": cold_warm_exclusions,
            "aggregateExclusions": aggregate_exclusions,
        "methodology": {
            "statisticsUse": "valid samples only",
            "p95": "nearest rank: sorted value at rank ceil(0.95 * sample count)",
            "groupingDimensions": [
                "profileId",
                "operation",
                "sampleMode",
                "terminalStatus",
                "fixtureMethodology",
                "cacheState",
                "nativeOutcomeKind",
                "periodicPssSamplingEnabled",
                "metric",
            ],
            "memoryInterpretation": "Sampled PSS observations do not establish enforceable memory bounds.",
        },
    }


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Aggregate observer measurement JSONL and retain every sample row."
    )
    parser.add_argument("--input", required=True, type=Path, help="Input JSONL samples")
    parser.add_argument("--output", required=True, type=Path, help="Output JSON report")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = argument_parser().parse_args(argv)
    try:
        if args.input.resolve() == args.output.resolve():
            raise ReportError("input and output paths must differ")
        rows = read_samples(args.input)
        report = build_report(rows)
        evidence_limits.write_bounded_json(
            args.output,
            report,
            limit=evidence_limits.MAX_STRUCTURED_JSON_BYTES,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
    except (OSError, ReportError, UnicodeError, ValueError) as error:
        print(f"observer measurement report: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
