#!/usr/bin/env python3
"""Run a bounded Observer instrumentation method and validate its sample records."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import math
import os
import re
from secrets import token_hex
import selectors
import signal
import shutil
import subprocess
import struct
import sys
import time
from collections import defaultdict, deque
from decimal import Decimal
from pathlib import Path
from threading import Event, Lock, Thread

if __package__:
    from . import observer_measurement_limits as evidence_limits
    from . import observer_measurement_report as measurement_report
else:
    import observer_measurement_limits as evidence_limits
    import observer_measurement_report as measurement_report


ROOT = Path(__file__).resolve().parents[1]
REPORT_SCRIPT = ROOT / "scripts" / "observer_measurement_report.py"
REPORT_SCHEMA_VERSION = measurement_report.REPORT_SCHEMA_VERSION
TIMEOUT_SECONDS: int | None = None
MIN_TIMEOUT_SECONDS = 30
MAX_TIMEOUT_SECONDS = 36 * 60 * 60
PROFILE_IDS = frozenset(
    {"correctness-anchor", "representative-proposed", "stress-proposed"}
)
MAX_FRESH_SAMPLES = 20
MAX_WARMED_SAMPLES = 60
MAX_DIAGNOSTIC_SAMPLES = 5
HOST_PREFLIGHT_TIMEOUT_SECONDS = 300
SAMPLE_PULL_TIMEOUT_SECONDS = 60
REPORT_PARSE_TIMEOUT_SECONDS = 30
DIAGNOSTIC_COMMAND_TIMEOUT_SECONDS = 30
MAX_DIAGNOSTIC_COMMANDS = 24
CRASH_EVENT_DRAIN_SECONDS = 2
PERFETTO_PULL_TIMEOUT_SECONDS = 180
APP_PACKAGE = "com.argusromtoolkit.argus.observermeasurement"
INSTRUMENTATION_PACKAGE = "com.argusromtoolkit.observermeasurement"
RUNNER = f"{INSTRUMENTATION_PACKAGE}/androidx.test.runner.AndroidJUnitRunner"
TEST_CLASS = f"{INSTRUMENTATION_PACKAGE}.ObserverResourceBenchmark"
SAMPLE_DIRECTORY = f"/sdcard/Android/data/{INSTRUMENTATION_PACKAGE}/files"
SAMPLE_NAME = re.compile(r"observer-measurement-([0-9a-f]{32})\.jsonl\Z")
MAX_DIAGNOSTIC_BYTES = 64 * 1024
MAX_SUBPROCESS_STDOUT_BYTES = evidence_limits.MAX_SUBPROCESS_STDOUT_BYTES
MAX_SUBPROCESS_STDERR_BYTES = evidence_limits.MAX_SUBPROCESS_STDERR_BYTES
PROCESS_TERMINATION_GRACE_SECONDS = 1
PROCESS_CLEANUP_TIMEOUT_SECONDS = 5
SUBPROCESS_READ_CHUNK_BYTES = evidence_limits.IO_CHUNK_BYTES
MAX_LOGCAT_CAPTURE_TEXT_BYTES = MAX_DIAGNOSTIC_BYTES
MAX_LOGCAT_LINE_BYTES = 16 * 1024
MAX_LOGCAT_STDERR_BYTES = 16 * 1024
MAX_FIXTURE_EVENT_BYTES = 1024 * 1024
MAX_FIXTURE_EVENT_COUNT = 4096
LOGCAT_STOP_TIMEOUT_SECONDS = 5
MAX_ADVERTISED_PERFETTO_TRACES = 16
FIXTURE_METHODOLOGY = "retained-verified-fixture-v1"
CACHE_STATE_BY_SAMPLE_MODE = {
    "fresh": "process-cold-os-cache-uncontrolled",
    "warm": "warm-process-os-cache-uncontrolled",
    "teardown": "process-cold-os-cache-uncontrolled",
}
EVIDENCE_COLLECTION_TIMEOUT_SECONDS = (
    MAX_ADVERTISED_PERFETTO_TRACES * PERFETTO_PULL_TIMEOUT_SECONDS
    + SAMPLE_PULL_TIMEOUT_SECONDS
    + REPORT_PARSE_TIMEOUT_SECONDS
    + MAX_DIAGNOSTIC_COMMANDS * DIAGNOSTIC_COMMAND_TIMEOUT_SECONDS
)
_ACTIVE_HOST_DEADLINE_AT: float | None = None
_ACTIVE_PHASE_DEADLINE_AT: float | None = None
PRIVATE_TARGET_REFERENCE = "<private-target-reference>"


@dataclass(frozen=True)
class MeasurementTimeoutPolicy:
    """Bound each measurement phase without treating it as a product budget."""

    macrobenchmark_preparation_seconds: int = 900
    runtime_initialization_seconds: int = 300
    fixture_preparation_seconds: int = 3 * 60 * 60
    fixture_validation_seconds: int = 15 * 60
    permission_confirmation_seconds: int = 120
    phase_wait_seconds: int = 600
    native_request_budget_seconds: int = 30 * 60
    native_cleanup_grace_seconds: int = 5
    pss_recovery_seconds: int = 1
    terminal_report_margin_seconds: int = 60
    per_iteration_orchestration_seconds: int = 120
    lifecycle_phase_gate_seconds: int = 30 * 60
    host_preflight_seconds: int = HOST_PREFLIGHT_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        bounds = {
            "macrobenchmark_preparation_seconds": (30, 3_600, "Macrobenchmark preparation"),
            "runtime_initialization_seconds": (10, 3_600, "runtime initialization"),
            "fixture_preparation_seconds": (60, 8 * 60 * 60, "fixture preparation"),
            "fixture_validation_seconds": (10, 2 * 60 * 60, "fixture validation"),
            "permission_confirmation_seconds": (1, 15 * 60, "permission confirmation"),
            "phase_wait_seconds": (10, 6 * 60 * 60, "phase wait"),
            "native_request_budget_seconds": (1, 30 * 60, "native request budget"),
            "terminal_report_margin_seconds": (1, 10 * 60, "terminal report margin"),
            "per_iteration_orchestration_seconds": (10, 10 * 60, "iteration orchestration"),
            "lifecycle_phase_gate_seconds": (1, 2 * 60 * 60, "lifecycle phase gate"),
        }
        for field, (minimum, maximum, label) in bounds.items():
            value = getattr(self, field)
            if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
                raise ValueError(f"{label} must be between {minimum} and {maximum} seconds")

    @property
    def terminal_outcome_seconds(self) -> int:
        return (
            self.native_request_budget_seconds
            + self.native_cleanup_grace_seconds
            + self.pss_recovery_seconds
            + self.terminal_report_margin_seconds
        )

    def evidence(self) -> dict[str, int]:
        return {
            **asdict(self),
            "terminal_outcome_seconds": self.terminal_outcome_seconds,
            "host_invocation_max_seconds": MAX_TIMEOUT_SECONDS,
        }


@dataclass(frozen=True)
class BoundedProcessResult:
    """Keep subprocess status separate from bounded stream and cleanup evidence."""

    args: list[str]
    returncode: int
    stdout: str | bytes
    stderr: str | bytes
    timed_out: bool
    output_limit_streams: tuple[str, ...]
    cleanup_complete: bool


DEFAULT_TIMEOUT_POLICY = MeasurementTimeoutPolicy()


def timeout_policy_from_arguments(args: argparse.Namespace) -> MeasurementTimeoutPolicy:
    """Build the bounded policy from explicit instrumentation-run settings."""
    defaults = DEFAULT_TIMEOUT_POLICY
    argument_fields = {
        "macrobenchmark_preparation_seconds": "macrobenchmark_preparation_timeout_seconds",
        "runtime_initialization_seconds": "runtime_initialization_timeout_seconds",
        "fixture_preparation_seconds": "fixture_preparation_timeout_seconds",
        "fixture_validation_seconds": "fixture_validation_timeout_seconds",
        "permission_confirmation_seconds": "permission_confirmation_timeout_seconds",
        "phase_wait_seconds": "phase_wait_timeout_seconds",
        "native_request_budget_seconds": "native_request_budget_seconds",
        "terminal_report_margin_seconds": "terminal_report_margin_seconds",
        "per_iteration_orchestration_seconds": "per_iteration_orchestration_seconds",
        "lifecycle_phase_gate_seconds": "lifecycle_phase_gate_timeout_seconds",
    }
    return MeasurementTimeoutPolicy(
        **{
            field: getattr(args, argument, getattr(defaults, field))
            for field, argument in argument_fields.items()
        }
    )
@dataclass(frozen=True)
class SampleRecordExpectation:
    """Describe one ordered record in a closed multi-operation diagnostic."""

    operation: str
    terminal_status: str
    require_cancellation_milestones: bool = False
    periodic_pss_sampling_enabled: bool | None = None
    cancel_phase: int | None = None
    snapshot_held_cancellation: bool = False
    native_request_budget_ms: int | None = None


@dataclass(frozen=True)
class MethodSpec:
    """Describe the operation and sample contract for one instrumentation method."""

    operation: str | None
    sample_mode: str
    sample_count_argument: str
    terminal_status: str
    required_profile: str | None = None
    sample_sequence: tuple[SampleRecordExpectation, ...] = ()
    require_cancellation_milestones: bool = False
    sample_sequence_repeat_count_argument: str | None = None


@dataclass(frozen=True)
class SampleExpectation:
    """Hold the expected record values for one instrumentation invocation."""

    profile_id: str
    operation: str | None
    sample_mode: str | None
    sample_count: int
    terminal_status: str | None
    fixture_methodology: str | None = None
    cache_state: str | None = None
    require_cancellation_milestones: bool = False
    sample_sequence: tuple[SampleRecordExpectation, ...] = ()


TEST_METHODS = {
    "readiness": MethodSpec("Readiness", "fresh", "diagnostic_samples", "Complete"),
    "getJob": MethodSpec("GetJob", "fresh", "diagnostic_samples", "Complete"),
    "retainedRefreshHistoryFreshProcess": MethodSpec(
        "RetainedLibraryRefreshHistory", "fresh", "fresh_samples", "Complete"
    ),
    "retainedRefreshHistoryWarmed": MethodSpec(
        "RetainedLibraryRefreshHistory", "warm", "warmed_samples", "Complete"
    ),
    "missingJobFailure": MethodSpec(
        "GetJobMissing", "fresh", "diagnostic_samples", "Typed failure complete"
    ),
    "allActiveMembershipFreshProcess": MethodSpec(
        "AllActiveLibraryMembership", "fresh", "fresh_samples", "Complete"
    ),
    "allActiveMembershipWarmed": MethodSpec(
        "AllActiveLibraryMembership", "warm", "warmed_samples", "Complete"
    ),
    "instrumentationControlFreshProcess": MethodSpec(
        "InstrumentationControl",
        "fresh",
        "fresh_samples",
        "Instrumentation control complete",
    ),
    "instrumentationControlWarmed": MethodSpec(
        "InstrumentationControl",
        "warm",
        "warmed_samples",
        "Instrumentation control complete",
    ),
    "ordinaryQueryContendsDuringObserverSql": MethodSpec(
        "ExecutorContention", "fresh", "diagnostic_samples", "Executor contention complete"
    ),
    "cancellationDuringSql": MethodSpec(
        "AllActiveLibraryMembership",
        "fresh",
        "diagnostic_samples",
        "Cancelled and executor reused",
    ),
    "cancellationDuringAssembly": MethodSpec(
        "AllActiveLibraryMembership",
        "fresh",
        "diagnostic_samples",
        "Cancelled and executor reused",
    ),
    "cancellationDuringSerialization": MethodSpec(
        "AllActiveLibraryMembership",
        "fresh",
        "diagnostic_samples",
        "Cancelled and executor reused",
    ),
    "lifecycleCancellationCompletesAndReusesExecutor": MethodSpec(
        "AllActiveLibraryMembership",
        "fresh",
        "diagnostic_samples",
        "Cancelled and executor reused",
        require_cancellation_milestones=True,
    ),
    "initializedRuntimeTeardownReleasesResources": MethodSpec(
        "RuntimeTeardown", "teardown", "diagnostic_samples", "Runtime teardown complete"
    ),
}

DIAGNOSTIC_METHODS = {
    "correctnessAnchorReadinessMembershipLifecycleDiagnostic": MethodSpec(
        None,
        "fresh",
        "diagnostic_samples",
        "Complete",
        required_profile="correctness-anchor",
        sample_sequence=(
            SampleRecordExpectation("Readiness", "Complete"),
            SampleRecordExpectation("AllActiveLibraryMembership", "Complete"),
            SampleRecordExpectation(
                "AllActiveLibraryMembership",
                "Cancelled and executor reused",
                require_cancellation_milestones=True,
            ),
        ),
    ),
    "representativeReadinessMembershipLifecycleDiagnostic": MethodSpec(
        None,
        "fresh",
        "diagnostic_samples",
        "Complete",
        required_profile="representative-proposed",
        sample_sequence=(
            SampleRecordExpectation("Readiness", "Complete"),
            SampleRecordExpectation("AllActiveLibraryMembership", "Complete"),
            SampleRecordExpectation(
                "AllActiveLibraryMembership",
                "Cancelled and executor reused",
                require_cancellation_milestones=True,
            ),
        ),
    ),
    "allActiveMembershipSamplingInterferenceDiagnostic": MethodSpec(
        None,
        "fresh",
        "diagnostic_samples",
        "Complete",
        required_profile="representative-proposed",
        sample_sequence=(
            SampleRecordExpectation(
                "AllActiveLibraryMembership",
                "Complete",
                periodic_pss_sampling_enabled=True,
            ),
            SampleRecordExpectation(
                "AllActiveLibraryMembership",
                "Complete",
                periodic_pss_sampling_enabled=False,
            ),
        ),
    ),
    "stressFixturePreparationRestartDiagnostic": MethodSpec(
        None,
        "fresh",
        "diagnostic_samples",
        "Complete",
        required_profile="stress-proposed",
        sample_sequence=(
            SampleRecordExpectation("Readiness", "Complete"),
            SampleRecordExpectation("Readiness", "Complete"),
        ),
    ),
    "ordinaryReadBaseline": MethodSpec(
        "OrdinaryReadBaseline",
        "fresh",
        "diagnostic_samples",
        "Complete",
        required_profile="stress-proposed",
    ),
    "ordinaryReadMembershipOverlap": MethodSpec(
        "OrdinaryReadMembershipOverlap",
        "fresh",
        "diagnostic_samples",
        "Complete",
        required_profile="stress-proposed",
    ),
    "ordinaryWriteBaseline": MethodSpec(
        "OrdinaryWriteBaseline",
        "fresh",
        "diagnostic_samples",
        "Complete",
        required_profile="stress-proposed",
    ),
    "ordinaryWriteMembershipOverlap": MethodSpec(
        "OrdinaryWriteMembershipOverlap",
        "fresh",
        "diagnostic_samples",
        "Complete",
        required_profile="stress-proposed",
    ),
    "retainedHistoryWalSnapshotDiagnostic": MethodSpec(
        "RetainedHistoryWalProbe",
        "fresh",
        "diagnostic_samples",
        "Complete",
        required_profile="stress-proposed",
    ),
    "retainedHistorySnapshotCancellationDiagnostic": MethodSpec(
        None,
        "fresh",
        "diagnostic_samples",
        "Cancelled and executor reused",
        required_profile="stress-proposed",
        sample_sequence=(
            SampleRecordExpectation(
                "RetainedHistorySnapshotCancellation",
                "Cancelled and executor reused",
                require_cancellation_milestones=True,
                cancel_phase=2,
                snapshot_held_cancellation=True,
            ),
        ),
    ),
    "retainedHistorySnapshotDeadlineDiagnostic": MethodSpec(
        "RetainedHistoryDeadlineProbe",
        "fresh",
        "diagnostic_samples",
        "Failed: TimedOut",
        required_profile="stress-proposed",
    ),
    "resourceAdmissionBoundariesDiagnostic": MethodSpec(
        "ResourceAdmissionBoundaries",
        "fresh",
        "diagnostic_samples",
        "Complete",
        required_profile="stress-proposed",
    ),
}
DIAGNOSTIC_METHODS.update(
    {
        "primaryFreshProcessCharacterization": MethodSpec(
            None,
            "fresh",
            "fresh_samples",
            "Complete",
            sample_sequence=(
                SampleRecordExpectation(
                    "InstrumentationControl",
                    "Instrumentation control complete",
                    periodic_pss_sampling_enabled=True,
                ),
                SampleRecordExpectation(
                    "RetainedLibraryRefreshHistory",
                    "Complete",
                    periodic_pss_sampling_enabled=True,
                ),
                SampleRecordExpectation(
                    "AllActiveLibraryMembership",
                    "Complete",
                    periodic_pss_sampling_enabled=True,
                ),
            ),
            sample_sequence_repeat_count_argument="fresh_samples",
        ),
        "primaryWarmedRetentionMembershipCharacterization": MethodSpec(
            None,
            "warm",
            "warmed_samples",
            "Complete",
            sample_sequence=(
                SampleRecordExpectation(
                    "RetainedLibraryRefreshHistory",
                    "Complete",
                    periodic_pss_sampling_enabled=True,
                ),
                SampleRecordExpectation(
                    "AllActiveLibraryMembership",
                    "Complete",
                    periodic_pss_sampling_enabled=True,
                ),
            ),
            sample_sequence_repeat_count_argument="warmed_samples",
        ),
        "diagnosticsCharacterization": MethodSpec(
            None,
            "fresh",
            "diagnostic_samples",
            "Complete",
            sample_sequence=(
                SampleRecordExpectation(
                    "Readiness", "Complete", periodic_pss_sampling_enabled=True
                ),
                SampleRecordExpectation(
                    "GetJob", "Complete", periodic_pss_sampling_enabled=True
                ),
                SampleRecordExpectation(
                    "GetJobMissing",
                    "Typed failure complete",
                    periodic_pss_sampling_enabled=True,
                ),
                SampleRecordExpectation(
                    "ExecutorContention",
                    "Executor contention complete",
                    periodic_pss_sampling_enabled=True,
                ),
                SampleRecordExpectation(
                    "AllActiveLibraryMembership",
                    "Cancelled and executor reused",
                    require_cancellation_milestones=True,
                    periodic_pss_sampling_enabled=True,
                    cancel_phase=1,
                ),
                SampleRecordExpectation(
                    "AllActiveLibraryMembership",
                    "Cancelled and executor reused",
                    require_cancellation_milestones=True,
                    periodic_pss_sampling_enabled=True,
                    cancel_phase=2,
                ),
                SampleRecordExpectation(
                    "AllActiveLibraryMembership",
                    "Cancelled and executor reused",
                    require_cancellation_milestones=True,
                    periodic_pss_sampling_enabled=True,
                    cancel_phase=3,
                ),
                SampleRecordExpectation(
                    "AllActiveLibraryMembership",
                    "Cancelled and executor reused",
                    require_cancellation_milestones=True,
                    periodic_pss_sampling_enabled=True,
                    cancel_phase=1,
                ),
            ),
            sample_sequence_repeat_count_argument="diagnostic_samples",
        ),
        "stressResourceConcurrencyCharacterization": MethodSpec(
            None,
            "fresh",
            "diagnostic_samples",
            "Complete",
            required_profile="stress-proposed",
            sample_sequence=(
                SampleRecordExpectation(
                    "OrdinaryReadBaseline", "Complete", periodic_pss_sampling_enabled=True
                ),
                SampleRecordExpectation(
                    "OrdinaryReadMembershipOverlap",
                    "Complete",
                    periodic_pss_sampling_enabled=True,
                ),
                SampleRecordExpectation(
                    "OrdinaryWriteBaseline", "Complete", periodic_pss_sampling_enabled=True
                ),
                SampleRecordExpectation(
                    "OrdinaryWriteMembershipOverlap",
                    "Complete",
                    periodic_pss_sampling_enabled=True,
                ),
                SampleRecordExpectation(
                    "RetainedHistoryWalProbe", "Complete", periodic_pss_sampling_enabled=True
                ),
                SampleRecordExpectation(
                    "RetainedHistoryWalProbe", "Complete", periodic_pss_sampling_enabled=True
                ),
                SampleRecordExpectation(
                    "RetainedHistoryWalProbe", "Complete", periodic_pss_sampling_enabled=True
                ),
                SampleRecordExpectation(
                    "RetainedHistoryWalProbe", "Complete", periodic_pss_sampling_enabled=True
                ),
                SampleRecordExpectation(
                    "RetainedHistoryWalProbe", "Complete", periodic_pss_sampling_enabled=True
                ),
                SampleRecordExpectation(
                    "RetainedHistorySnapshotCancellation",
                    "Cancelled and executor reused",
                    require_cancellation_milestones=True,
                    periodic_pss_sampling_enabled=True,
                    cancel_phase=2,
                    snapshot_held_cancellation=True,
                ),
                SampleRecordExpectation(
                    "RetainedHistoryDeadlineProbe",
                    "Failed: TimedOut",
                    periodic_pss_sampling_enabled=True,
            native_request_budget_ms=2_000,
                ),
                SampleRecordExpectation(
                    "ResourceAdmissionBoundaries",
                    "Complete",
                    periodic_pss_sampling_enabled=True,
                ),
            ),
        ),
    }
)
ALL_TEST_METHODS = {**TEST_METHODS, **DIAGNOSTIC_METHODS}


def _sample_sequence_for_count(
    spec: MethodSpec,
    sample_count: int,
) -> tuple[SampleRecordExpectation, ...]:
    """Expand a closed operation pattern to the exact recorded sample order."""
    if not spec.sample_sequence:
        return ()
    if spec.sample_sequence_repeat_count_argument is None:
        if sample_count != len(spec.sample_sequence):
            raise ValueError("sample count does not match fixed diagnostic sequence")
        return spec.sample_sequence
    if sample_count % len(spec.sample_sequence) != 0:
        raise ValueError("sample count does not match repeated operation pattern")
    if sample_count > MAX_WARMED_SAMPLES:
        raise ValueError("grouped sample count exceeds the closed sequence limit")
    return spec.sample_sequence * (sample_count // len(spec.sample_sequence))


def expected_sample_count(spec: MethodSpec, arguments: argparse.Namespace) -> int:
    if spec.sample_sequence:
        repeat_argument = spec.sample_sequence_repeat_count_argument
        if repeat_argument is None:
            if arguments.diagnostic_samples != 1:
                raise ValueError("closed diagnostic sequences require one diagnostic invocation")
            return len(spec.sample_sequence)
        repeat_count = getattr(arguments, repeat_argument)
        if isinstance(repeat_count, bool) or not isinstance(repeat_count, int) or repeat_count < 1:
            raise ValueError("grouped sequence repetition count must be a positive integer")
        sample_count = len(spec.sample_sequence) * repeat_count
        _sample_sequence_for_count(spec, sample_count)
        return sample_count
    return getattr(arguments, spec.sample_count_argument)


def minimum_instrumentation_timeout(
    spec: MethodSpec,
    profile_id: str,
    sample_count: int,
    policy: MeasurementTimeoutPolicy = DEFAULT_TIMEOUT_POLICY,
) -> int:
    """Sum configured setup, operation, recovery, and publication ceilings."""
    if spec.required_profile is not None and profile_id != spec.required_profile:
        raise ValueError("diagnostic method is bound to a different closed profile")
    if isinstance(sample_count, bool) or not isinstance(sample_count, int) or sample_count < 1:
        raise ValueError("sample count must be positive")
    expanded_sequence = _sample_sequence_for_count(spec, sample_count)

    warmup_count = (
        len(set(spec.sample_sequence))
        if spec.sample_mode == "warm" and spec.sample_sequence
        else 1 if spec.sample_mode == "warm" else 0
    )
    runtime_starts = (1 if spec.sample_mode == "warm" else sample_count) + 1
    recorded_validations = sample_count if spec.sample_mode == "warm" else max(0, sample_count - 1)
    recovery_validations = sum(
        record.require_cancellation_milestones for record in expanded_sequence
    )
    if not spec.sample_sequence and spec.require_cancellation_milestones:
        recovery_validations = sample_count
    lifecycle_recovery_waits = recovery_validations
    terminal_reports = sample_count + warmup_count
    orchestration_steps = terminal_reports + recovery_validations + 1
    return (
        policy.macrobenchmark_preparation_seconds
        + policy.fixture_preparation_seconds
        + policy.runtime_initialization_seconds * runtime_starts
        + policy.fixture_validation_seconds
        * (recorded_validations + recovery_validations + max(0, warmup_count - 1) + 2)
        + policy.terminal_outcome_seconds * terminal_reports
        + policy.lifecycle_phase_gate_seconds * lifecycle_recovery_waits
        + policy.terminal_outcome_seconds * lifecycle_recovery_waits
        + policy.per_iteration_orchestration_seconds * orchestration_steps
        + policy.permission_confirmation_seconds
        * (sample_count + max(0, warmup_count - 1) + 2)
        + policy.phase_wait_seconds * lifecycle_recovery_waits
    )


def host_invocation_timeout_seconds(
    instrumentation_timeout_seconds: int,
    policy: MeasurementTimeoutPolicy = DEFAULT_TIMEOUT_POLICY,
) -> int:
    """Reserve bounded host setup and evidence extraction around instrumentation."""
    return (
        policy.host_preflight_seconds
        + instrumentation_timeout_seconds
        + EVIDENCE_COLLECTION_TIMEOUT_SECONDS
    )


JUNIT_SUMMARY = re.compile(r"Tests run:\s*(\d+),\s*Failures:\s*(\d+)")
OK_SUMMARY = re.compile(r"OK\s*\(\s*(\d+)\s+tests?\s*\)")
LOGCAT_TAGS = (
    "ArgusObserverMeasure:V",
    "TestRunner:E",
    "flutter:E",
    "AndroidRuntime:E",
    "am_crash:I",
    "am_anr:I",
    "ActivityManager:I",
    "ActivityTaskManager:I",
    "libc:F",
    "DEBUG:F",
)
LOGCAT_ENTRY = re.compile(
    r"^\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\s+(\d+)\s+\d+\s+[VDIWEF]\s+([^:]+):"
)
LOGCAT_MONOTONIC_ENTRY = re.compile(
    r"^\s*\d+(?:\.\d+)?\s+(\d+)\s+\d+\s+[VDIWEF]\s+([^:]+):"
)
LOGCAT_MONOTONIC_TIMESTAMP = re.compile(
    r"^\s*(\d+\.\d+)\s+\d+\s+\d+\s+[VDIWEF]\s+[^:]+:"
)
FIXTURE_TIMING_STATE = re.compile(
    r"\bstate=(fixture_phase_(?:started|progress|heartbeat|completed)|"
    r"fixture_setup_(?:started|completed|timeout)|"
    r"fixture_(?:native_failure|native_call_failed|native_linkage_failed|"
    r"manifest_rejected|failure)|fixture_progress_capture_failed|runtime_ready)\b"
)
FIXTURE_TIMING_TOKEN = re.compile(r"\b([A-Za-z][A-Za-z0-9]*)=([^\s]+)")
PROCESS_START = re.compile(r"\bStart proc(?:ess)?\s+(\d+):([^/\s]+)")
SENSITIVE_ASSIGNMENT = re.compile(
    r"(?i)\b(password|passphrase|token|secret|authorization|api[_-]?key|credential)"
    r"(?P<separator>[\"']?\s*[:=]\s*)"
    r"(?P<value>\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|(?:bearer\s+)?[^\s,;]+)"
)
HOME_DIRECTORY = re.compile(r"(?i)(/(?:Users|home)/)[^/\s]+")
HOST_PATH = re.compile(
    r"(?<![\w:])(?:/private)?/(?:tmp|var/folders|Users|home|root)/[^\s\"'<>]+"
)
LAST_HARNESS_STATE = re.compile(
    r"(?:lastHarnessState\s*=|last harness state:\s*)([^\r\n]+)", re.IGNORECASE
)
DROPBOX_EXCEPTION = re.compile(
    r"^\s*([A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*(?:Exception|Error))(?::|\s|$)"
)


def _sanitize_diagnostic_text(
    text: str,
    private_values: tuple[str, ...] = (),
    *,
    max_bytes: int = MAX_DIAGNOSTIC_BYTES,
) -> str:
    """Redact private identifiers and bound text retained from Android diagnostics."""
    sanitized = text
    for value in sorted((item for item in private_values if item), key=len, reverse=True):
        sanitized = sanitized.replace(value, "[redacted]")
    sanitized = SENSITIVE_ASSIGNMENT.sub(_redact_sensitive_assignment, sanitized)
    sanitized = HOME_DIRECTORY.sub(r"\1[redacted]", sanitized)
    sanitized = HOST_PATH.sub("[host path redacted]", sanitized)
    encoded = sanitized.encode("utf-8")
    if len(encoded) > max_bytes:
        marker = b"\n[diagnostic text truncated]\n"
        retained_size = max_bytes - len(marker)
        encoded = marker + encoded[-retained_size:]
        sanitized = encoded.decode("utf-8", errors="ignore")
    return sanitized


def _redact_sensitive_assignment(match: re.Match[str]) -> str:
    """Replace a credential value while keeping quoted diagnostic syntax intact."""
    value = match.group("value")
    if value.startswith('"') and value.endswith('"'):
        replacement = '"[redacted]"'
    elif value.startswith("'") and value.endswith("'"):
        replacement = "'[redacted]'"
    else:
        replacement = "[redacted]"
    return f"{match.group(1)}{match.group('separator')}{replacement}"


def _sanitize_command(command: list[str], serial: str) -> list[str]:
    """Keep the command reproducible without publishing the private device reference."""
    sanitized: list[str] = []
    for index, argument in enumerate(command):
        if argument == serial:
            sanitized.append(PRIVATE_TARGET_REFERENCE)
        elif index == 0 and Path(argument).is_absolute():
            sanitized.append(Path(argument).name)
        else:
            sanitized.append(_sanitize_diagnostic_text(argument, (serial,)))
    return sanitized


def _safe_harness_error(error: Exception, private_values: tuple[str, ...]) -> str:
    """Keep host filesystem paths out of recorded harness failures."""
    if isinstance(error, OSError):
        detail = error.strerror or next(
            (argument for argument in error.args if isinstance(argument, str)),
            "filesystem operation failed",
        )
        errno = f" (errno {error.errno})" if error.errno is not None else ""
        return _sanitize_diagnostic_text(
            f"{type(error).__name__}: {detail}{errno}", private_values
        )
    return _sanitize_diagnostic_text(str(error), private_values)


def _filter_target_logcat(
    text: str,
    start_time: str,
    initial_target_pids: set[str] | None = None,
    invalidated_target_pids: set[str] | None = None,
) -> tuple[str, dict[str, int]]:
    """Keep target process records at or after the invocation's monotonic boundary."""
    boundary = Decimal(start_time)
    lines: list[str] = []
    timestamped_count = 0
    excluded_before_boundary = 0
    unparseable_count = 0
    for line in text.splitlines():
        if not line.strip() or line.startswith("--------- beginning of "):
            continue
        timestamp = LOGCAT_MONOTONIC_TIMESTAMP.match(line)
        if timestamp is None:
            unparseable_count += 1
            continue
        timestamped_count += 1
        if Decimal(timestamp.group(1)) < boundary:
            excluded_before_boundary += 1
            continue
        lines.append(line)

    invalidated_pids = set(invalidated_target_pids or ())
    target_pids = set(initial_target_pids or ()) - invalidated_pids
    selected: list[str] = []
    for line in lines:
        fields = _logcat_pid_and_tag(line)
        if fields is None:
            continue
        pid, tag = fields
        if tag in {"ActivityManager", "ActivityTaskManager"}:
            started = PROCESS_START.search(line)
            process_name = started.group(2) if started else ""
            if started:
                process_pid = started.group(1)
                if _is_target_process_name(process_name):
                    if process_pid not in invalidated_pids:
                        target_pids.add(process_pid)
                else:
                    target_pids.discard(process_pid)
        if pid in target_pids:
            selected.append(line)
        elif (
            tag in {"ActivityManager", "ActivityTaskManager"}
            and (APP_PACKAGE in line or INSTRUMENTATION_PACKAGE in line)
        ):
            selected.append(line)
    selected_text = "\n".join(selected) + ("\n" if selected else "")
    return selected_text, {
        "timestamped_entry_count": timestamped_count,
        "excluded_before_boundary_count": excluded_before_boundary,
        "unparseable_entry_count": unparseable_count,
        "target_entry_count": len(selected),
    }


def _exclude_invalidated_target_pids(text: str, invalidated_pids: set[str]) -> str:
    """Drop records whose process IDs now belong to unrelated applications."""
    if not invalidated_pids:
        return text
    retained = []
    for line in text.splitlines():
        fields = _logcat_pid_and_tag(line)
        if fields is None or fields[0] not in invalidated_pids:
            retained.append(line)
    return "\n".join(retained) + ("\n" if retained else "")


@dataclass(frozen=True)
class LogcatCaptureResult:
    status: str
    exit_code: int | None
    reason_codes: tuple[str, ...]
    diagnostic_text: str
    fixture_event_text: str
    stderr: str
    timestamped_entry_count: int
    excluded_before_boundary_count: int
    unparseable_entry_count: int
    target_entry_count: int
    tracked_target_pids: frozenset[str]
    observed_unrelated_start_pids: frozenset[str]
    latest_target_start_pids: frozenset[str]
    diagnostic_truncated: bool
    fixture_event_count: int
    fixture_event_dropped_count: int
    fixture_event_status: str
    fixture_event_reason_codes: tuple[str, ...]
    stopped_by_harness: bool
    crash_events: tuple[dict, ...] = ()
    crash_events_dropped: int = 0
    crash_capture_end: str | None = None


class InvocationLogcatCapture:
    """Capture selected Logcat records while an instrumentation run is active."""

    def __init__(
        self,
        adb_args: list[str],
        serial: str,
        start_time: str,
        initial_target_pids: set[str],
    ) -> None:
        self._adb_args = list(adb_args)
        self._serial = serial
        self._start_time = start_time
        self._boundary = Decimal(start_time)
        self._active_target_pids = set(initial_target_pids)
        self._tracked_target_pids = set(initial_target_pids)
        self._observed_unrelated_start_pids: set[str] = set()
        self._latest_target_start_pids = set(initial_target_pids)
        self._diagnostic_lines: deque[tuple[str, int]] = deque()
        self._diagnostic_bytes = 0
        self._diagnostic_truncated = False
        self._crash_events: list[dict] = []
        self._crash_events_dropped = 0
        self._crash_marker = token_hex(16)
        self._crash_marker_observed = Event()
        self._crash_capture_end: str | None = None
        self._fixture_event_lines: list[str] = []
        self._fixture_event_bytes = 0
        self._fixture_event_dropped_count = 0
        self._fixture_event_reason_codes: set[str] = set()
        self._stderr = bytearray()
        self._stderr_truncated = False
        self._timestamped_entry_count = 0
        self._excluded_before_boundary_count = 0
        self._unparseable_entry_count = 0
        self._target_entry_count = 0
        self._reason_codes: set[str] = set()
        self._lock = Lock()
        self._process: subprocess.Popen | None = None
        self._stdout_thread: Thread | None = None
        self._stderr_thread: Thread | None = None
        self._stopped_by_harness = False
        self._result: LogcatCaptureResult | None = None

    def start(self) -> "InvocationLogcatCapture":
        """Start the device log stream before instrumentation begins."""
        command = self._adb_args + [
            "logcat",
            "-b", "main", "-b", "system", "-b", "crash", "-b", "events",
            "-v",
            "monotonic",
            "-T",
            self._start_time,
            "-s",
            *LOGCAT_TAGS,
        ]
        try:
            self._process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as error:
            self._add_reason("collector_start_failed")
            raise RuntimeError("could not start invocation Logcat capture") from error
        if self._process.stdout is None or self._process.stderr is None:
            self._add_reason("collector_pipe_unavailable")
            raise RuntimeError("invocation Logcat capture has no output pipe")
        self._stdout_thread = Thread(
            target=self._consume_stdout,
            args=(self._process.stdout,),
            name="observer-logcat-stdout",
            daemon=True,
        )
        self._stderr_thread = Thread(
            target=self._consume_stderr,
            args=(self._process.stderr,),
            name="observer-logcat-stderr",
            daemon=True,
        )
        self._stdout_thread.start()
        self._stderr_thread.start()
        if self._process.poll() is not None:
            self._add_reason("collector_exited_before_instrumentation")
            raise RuntimeError("invocation Logcat collector exited before instrumentation")
        return self

    def finish_crash_capture(self) -> None:
        """Confirm Logcat has consumed the stream through the end of teardown."""
        try:
            result = _run_capture(self._adb_args + [
                "shell", "log", "-p", "i", "-t", "ArgusObserverMeasure",
                f"crash_capture_boundary={self._crash_marker}",
            ], timeout=5)
            marked = result.returncode == 0 and self._crash_marker_observed.wait(timeout=5)
        except OSError:
            marked = False
        if not marked:
            self._add_reason("crash_capture_end_not_observed")

    def stop(self) -> LogcatCaptureResult:
        """Stop this capture process and return its bounded evidence."""
        if self._result is not None:
            return self._result
        process = self._process
        if process is None:
            self._add_reason("collector_not_started", fixture_event_failure=True)
        else:
            if process.poll() is None:
                self._stopped_by_harness = True
                try:
                    process.terminate()
                except OSError:
                    self._add_reason(
                        "collector_termination_failed", fixture_event_failure=True
                    )
                try:
                    process.wait(timeout=LOGCAT_STOP_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    self._add_reason(
                        "collector_required_force_kill", fixture_event_failure=True
                    )
                    process.kill()
                    try:
                        process.wait(timeout=LOGCAT_STOP_TIMEOUT_SECONDS)
                    except subprocess.TimeoutExpired:
                        self._add_reason(
                            "collector_shutdown_timeout", fixture_event_failure=True
                        )
            else:
                self._add_reason(
                    "collector_exited_before_invocation_completed",
                    fixture_event_failure=True,
                )
            self._join_reader(
                self._stdout_thread,
                "stdout_reader_shutdown_timeout",
                fixture_event_failure=True,
            )
            self._join_reader(self._stderr_thread, "stderr_reader_shutdown_timeout")

        if self._timestamped_entry_count == 0:
            self._add_reason("no_timestamped_entries", fixture_event_failure=True)
        if self._target_entry_count == 0:
            self._add_reason("no_target_entries", fixture_event_failure=True)
        if self._diagnostic_truncated:
            self._add_reason("diagnostic_text_truncated")
        if self._fixture_event_dropped_count:
            self._add_reason(
                "fixture_event_capture_truncated", fixture_event_failure=True
            )
        if self._stderr_truncated:
            self._add_reason("stderr_text_truncated")

        reasons = tuple(sorted(self._reason_codes))
        status = "unavailable" if process is None else "incomplete" if reasons else "complete"
        fixture_event_status = (
            "unavailable"
            if process is None
            else "incomplete"
            if self._fixture_event_reason_codes
            else "complete"
        )
        self._result = LogcatCaptureResult(
            status=status,
            exit_code=process.returncode if process is not None else None,
            reason_codes=reasons,
            diagnostic_text=self._diagnostic_text(),
            fixture_event_text="".join(self._fixture_event_lines),
            stderr=self._stderr.decode("utf-8", errors="replace"),
            timestamped_entry_count=self._timestamped_entry_count,
            excluded_before_boundary_count=self._excluded_before_boundary_count,
            unparseable_entry_count=self._unparseable_entry_count,
            target_entry_count=self._target_entry_count,
            tracked_target_pids=frozenset(self._tracked_target_pids),
            observed_unrelated_start_pids=frozenset(
                self._observed_unrelated_start_pids
            ),
            latest_target_start_pids=frozenset(self._latest_target_start_pids),
            diagnostic_truncated=self._diagnostic_truncated,
            fixture_event_count=len(self._fixture_event_lines),
            fixture_event_dropped_count=self._fixture_event_dropped_count,
            fixture_event_status=fixture_event_status,
            fixture_event_reason_codes=tuple(
                sorted(self._fixture_event_reason_codes)
            ),
            stopped_by_harness=self._stopped_by_harness,
            crash_events=tuple(self._crash_events),
            crash_events_dropped=self._crash_events_dropped,
            crash_capture_end=self._crash_capture_end,
        )
        return self._result

    def _consume_stdout(self, stream: object) -> None:
        try:
            while True:
                raw_line = stream.readline(MAX_LOGCAT_LINE_BYTES + 1)
                if not raw_line:
                    break
                if len(raw_line) > MAX_LOGCAT_LINE_BYTES:
                    while raw_line and not raw_line.endswith(b"\n"):
                        raw_line = stream.readline(MAX_LOGCAT_LINE_BYTES + 1)
                    self._add_reason(
                        "logcat_line_exceeded_limit", fixture_event_failure=True
                    )
                    continue
                line = (
                    raw_line.decode("utf-8", errors="replace")
                    if isinstance(raw_line, bytes)
                    else raw_line
                ).rstrip("\r\n")
                if line and not line.startswith("--------- beginning of "):
                    self._accept_line(line)
        except (OSError, ValueError):
            self._add_reason("stdout_read_failed", fixture_event_failure=True)

    def _consume_stderr(self, stream: object) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                raw = chunk if isinstance(chunk, bytes) else chunk.encode()
                remaining = MAX_LOGCAT_STDERR_BYTES - len(self._stderr)
                if remaining > 0:
                    self._stderr.extend(raw[:remaining])
                if len(raw) > remaining:
                    self._stderr_truncated = True
        except (OSError, ValueError):
            self._add_reason("stderr_read_failed")

    def _accept_line(self, line: str) -> None:
        timestamp = LOGCAT_MONOTONIC_TIMESTAMP.match(line)
        if timestamp is None:
            self._unparseable_entry_count += 1
            self._add_reason("unparseable_timestamps", fixture_event_failure=True)
            return
        self._timestamped_entry_count += 1
        if Decimal(timestamp.group(1)) < self._boundary:
            self._excluded_before_boundary_count += 1
            return
        fields = _logcat_pid_and_tag(line)
        if fields is None:
            self._unparseable_entry_count += 1
            self._add_reason(
                "unparseable_logcat_entries", fixture_event_failure=True
            )
            return
        pid, tag = fields
        if tag == "ArgusObserverMeasure" and line.endswith(
            f": crash_capture_boundary={self._crash_marker}"
        ):
            self._crash_capture_end = timestamp.group(1)
            self._crash_marker_observed.set()
            return
        if tag in {"am_crash", "am_anr"}:
            # AOSP declares user then PID. Some builds reverse these two
            # fields. Preserve both; attribution uses the exact process field.
            event = re.search(r":\s*\[(\d+),(\d+),([\w.:]+),", line)
            if event is None or _is_target_process_name(event.group(3)):
                record = {
                    "tag": tag,
                    "monotonicSeconds": timestamp.group(1),
                    "identityFields": [event.group(1), event.group(2)] if event else [],
                    "process": event.group(3) if event else None,
                }
                if len(self._crash_events) < 128:
                    self._crash_events.append(record)
                else:
                    self._crash_events_dropped += 1
        if tag in {"ActivityManager", "ActivityTaskManager"}:
            started = PROCESS_START.search(line)
            if started:
                process_pid = started.group(1)
                if _is_target_process_name(started.group(2)):
                    self._active_target_pids.add(process_pid)
                    self._tracked_target_pids.add(process_pid)
                    self._latest_target_start_pids.add(process_pid)
                else:
                    self._active_target_pids.discard(process_pid)
                    self._latest_target_start_pids.discard(process_pid)
                    if process_pid in self._tracked_target_pids:
                        self._observed_unrelated_start_pids.add(process_pid)
        if pid in self._active_target_pids and (
            (tag == "AndroidRuntime" and "FATAL EXCEPTION" in line)
            or (tag == "libc" and "Fatal signal" in line)
        ):
            if len(self._crash_events) < 128:
                self._crash_events.append({
                    "tag": tag, "monotonicSeconds": timestamp.group(1), "pid": pid,
                })
            else:
                self._crash_events_dropped += 1
        if pid not in self._active_target_pids and not (
            tag in {"ActivityManager", "ActivityTaskManager"}
            and (APP_PACKAGE in line or INSTRUMENTATION_PACKAGE in line)
        ):
            return
        self._target_entry_count += 1
        safe_line = _sanitize_diagnostic_text(line, (self._serial,)) + "\n"
        encoded = len(safe_line.encode("utf-8"))
        self._diagnostic_lines.append((safe_line, encoded))
        self._diagnostic_bytes += encoded
        while self._diagnostic_bytes > MAX_LOGCAT_CAPTURE_TEXT_BYTES:
            _, removed_bytes = self._diagnostic_lines.popleft()
            self._diagnostic_bytes -= removed_bytes
            self._diagnostic_truncated = True
        if FIXTURE_TIMING_STATE.search(safe_line):
            if (
                len(self._fixture_event_lines) >= MAX_FIXTURE_EVENT_COUNT
                or self._fixture_event_bytes + encoded > MAX_FIXTURE_EVENT_BYTES
            ):
                self._fixture_event_dropped_count += 1
            else:
                self._fixture_event_lines.append(safe_line)
                self._fixture_event_bytes += encoded

    def _diagnostic_text(self) -> str:
        text = "".join(line for line, _ in self._diagnostic_lines)
        if not self._diagnostic_truncated:
            return text
        marker = "[earlier Logcat entries omitted by the bounded capture]\n"
        while (
            self._diagnostic_lines
            and len((marker + text).encode("utf-8")) > MAX_LOGCAT_CAPTURE_TEXT_BYTES
        ):
            removed, removed_bytes = self._diagnostic_lines.popleft()
            self._diagnostic_bytes -= removed_bytes
            text = "".join(line for line, _ in self._diagnostic_lines)
        return marker + text

    def _join_reader(
        self,
        thread: Thread | None,
        reason: str,
        *,
        fixture_event_failure: bool = False,
    ) -> None:
        if thread is None:
            self._add_reason(reason, fixture_event_failure=fixture_event_failure)
            return
        thread.join(timeout=LOGCAT_STOP_TIMEOUT_SECONDS)
        if thread.is_alive():
            self._add_reason(reason, fixture_event_failure=fixture_event_failure)

    def _add_reason(self, reason: str, *, fixture_event_failure: bool = False) -> None:
        with self._lock:
            self._reason_codes.add(reason)
            if fixture_event_failure:
                self._fixture_event_reason_codes.add(reason)


def _is_target_process_name(process_name: str) -> bool:
    """Match only the measurement and instrumentation APK process names."""
    return any(
        process_name == package or process_name.startswith(f"{package}:")
        for package in (APP_PACKAGE, INSTRUMENTATION_PACKAGE)
    )


def _read_process_table(
    adb_args: list[str],
) -> tuple[dict[str, str], dict[str, object]]:
    """Read process names and keep parseable rows when a snapshot is partial."""
    result = _run_capture(
        adb_args + ["shell", "ps", "-A", "-o", "PID,NAME"], timeout=15
    )
    processes: dict[str, str] = {}
    reasons: list[str] = []
    lines = result.stdout.splitlines()
    if result.returncode != 0:
        reasons.append(
            "process_list_command_failed_partial_output"
            if result.stdout.strip()
            else "process_list_command_failed"
        )
    if lines and lines[0].split()[:2] != ["PID", "NAME"]:
        reasons.append("process_list_header_missing")
    elif lines:
        for line in lines[1:]:
            if not line.strip():
                continue
            fields = re.fullmatch(r"\s*(\d+)\s+(.+?)\s*", line)
            if fields is None:
                reasons.append("unparseable_process_row")
                continue
            pid, process_name = fields.groups()
            process_name = process_name.strip()
            if not process_name:
                reasons.append("unparseable_process_row")
                continue
            processes[pid] = process_name
    if result.stderr.strip():
        reasons.append("process_list_stderr_returned")
    status = (
        "unavailable"
        if not result.stdout.strip()
        else "incomplete"
        if reasons
        else "complete"
    )
    return processes, {
        "status": status,
        "available": bool(result.stdout.strip()),
        "complete": status == "complete",
        "reasonCodes": sorted(set(reasons)),
        "exitCode": result.returncode,
        "processCount": len(processes),
    }


def _snapshot_target_pids(
    adb_args: list[str],
) -> tuple[set[str], dict[str, object]]:
    """Capture measurement process IDs at the invocation's Logcat boundary."""
    processes, evidence = _read_process_table(adb_args)
    pids = {
        pid for pid, process_name in processes.items() if _is_target_process_name(process_name)
    }
    evidence["matchedProcessCount"] = len(pids)
    return pids, evidence


FIXTURE_WORK_STAGES = frozenset(
    {
        "fixture_preflight_rows",
        "fixture_manifest_marker_insert",
        "fixture_transaction_commit",
        "fixture_post_commit_ids",
        "fixture_verify_memberships",
        "fixture_verify_roots",
        "fixture_verify_refresh_history",
        "fixture_verify_prior_ids",
        "membership_root_rows",
        "membership_insert_batches",
        "membership_redirect_rows",
        "retained_refresh_roots",
        "retained_refresh_jobs",
        "retry_link_pairs",
    }
)


def _fixture_progress_events_valid(events: list[dict[str, object]]) -> bool:
    """Check that native setup events contain ordered work measurements."""
    previous_sequence: dict[tuple[object, object], int] = {}
    previous_elapsed: dict[tuple[object, object], int] = {}
    stage_states: dict[tuple[object, object, object, object], dict[str, object]] = {}
    advanced_work = False
    for event in events:
        stage = event.get("stage")
        category = event.get("category")
        phase = event.get("phase")
        profile_id = event.get("profileId")
        phase_instance = event.get("phaseInstance")
        sequence = event.get("eventSequence")
        elapsed = event.get("elapsedMs")
        completed = event.get("completedCount")
        total = event.get("totalCount")
        if (
            not isinstance(stage, str)
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", stage)
            or category not in {"started", "progress", "completed"}
            or type(sequence) is not int
            or sequence < 1
            or type(elapsed) is not int
            or elapsed < 0
            or type(completed) is not int
            or type(total) is not int
            or total < 1
            or completed < 0
            or completed > total
        ):
            return False
        if (
            not isinstance(phase, str)
            or phase not in {"preparation", "validation"}
            or not isinstance(profile_id, str)
            or re.fullmatch(r"[a-z][a-z0-9-]*", profile_id) is None
            or type(phase_instance) is not int
            or phase_instance < 1
        ):
            return False

        phase_key = (
            phase,
            profile_id,
            phase_instance,
        )
        if (
            sequence <= previous_sequence.get(phase_key, 0)
            or elapsed < previous_elapsed.get(phase_key, 0)
        ):
            return False
        previous_sequence[phase_key] = sequence
        previous_elapsed[phase_key] = elapsed

        stage_elapsed = event.get("stageElapsedMs")
        if category == "started":
            if completed != 0 or stage_elapsed is not None:
                return False
        elif type(stage_elapsed) is not int or stage_elapsed < 0:
            return False
        admission = event.get("executorAdmissionMs")
        if admission is not None and (type(admission) is not int or admission < 0):
            return False
        if category == "completed" and completed != total:
            return False
        if category == "progress" and completed == 0:
            return False

        stage_key = (*phase_key, stage)
        stage_state = stage_states.get(stage_key)
        if category == "started":
            if stage_state is not None:
                return False
            stage_states[stage_key] = {
                "total": total,
                "completed": 0,
                "stageElapsedMs": -1,
                "terminal": False,
            }
            continue

        if (
            stage_state is None
            or stage_state["terminal"]
            or stage_state["total"] != total
            or completed < stage_state["completed"]
            or (category == "progress" and completed == stage_state["completed"])
            or stage_elapsed < stage_state["stageElapsedMs"]
        ):
            return False
        stage_state["completed"] = completed
        stage_state["stageElapsedMs"] = stage_elapsed
        if category in {"completed", "failed"}:
            stage_state["terminal"] = True
        if (
            category == "completed"
            and completed == total
            and stage in FIXTURE_WORK_STAGES
        ):
            advanced_work = True

    return (
        advanced_work
        and bool(stage_states)
        and all(state["terminal"] is True for state in stage_states.values())
    )


def _device_cpu_counter_availability(snapshot: dict[str, object]) -> str:
    """Classify the optional device-wide CPU counters in one environment sample."""
    idle = snapshot.get("deviceCpuIdleTicks")
    total = snapshot.get("deviceCpuTotalTicks")
    if idle == "unavailable" and total == "unavailable":
        return "unavailable"
    if (
        type(idle) is int
        and type(total) is int
        and idle >= 0
        and total >= 1
        and idle <= total
    ):
        return "available"
    return "invalid"


def _fixture_environment_snapshots_valid(
    snapshots: list[dict[str, object]],
) -> bool:
    """Validate required setup metrics and any reported device CPU counters."""
    numeric_fields = (
        "processCpuTimeMs",
        "processThreadCount",
        "processReadBytes",
        "processWriteBytes",
        "availableCpuCores",
        "dataFreeBytes",
        "dataTotalBytes",
        "thermalStatus",
    )
    if not snapshots:
        return False
    for snapshot in snapshots:
        if _device_cpu_counter_availability(snapshot) == "invalid":
            return False
        if any(type(snapshot.get(field)) is not int for field in numeric_fields):
            return False
        values = {field: snapshot[field] for field in numeric_fields}
        if any(value < 0 for value in values.values()):
            return False
        if (
            values["processThreadCount"] < 1
            or values["availableCpuCores"] < 1
            or values["dataTotalBytes"] < 1
            or values["dataFreeBytes"] > values["dataTotalBytes"]
            or values["thermalStatus"] > 7
            or snapshot.get("wifiState") not in {"on", "off"}
        ):
            return False
    return True


def fixture_phase_timing_evidence(
    logcat_text: str, *, require_setup_diagnostics: bool = False
) -> dict[str, object]:
    """Validate native work events, phase timings, and progress-drop evidence.

    Activity heartbeats show harness responsiveness. Native stage events count as
    work only when bound to an active phase; versioned heartbeats must also report
    a valid drop count.
    """
    events: list[dict[str, object]] = []
    for line in logcat_text.splitlines():
        if "ArgusObserverMeasure:" not in line:
            continue
        state_match = FIXTURE_TIMING_STATE.search(line)
        if state_match is None:
            continue
        fields = dict(FIXTURE_TIMING_TOKEN.findall(line))
        event: dict[str, object] = {"state": state_match.group(1)}
        phase = fields.get("phase")
        profile_id = fields.get("profile")
        if phase is not None:
            event["phase"] = phase
        if profile_id is not None:
            event["profileId"] = profile_id
        for field in (
            "elapsedMs",
            "deadlineMs",
            "polls",
            "stage",
            "category",
            "completedCount",
            "totalCount",
            "eventSequence",
            "stageElapsedMs",
            "executorAdmissionMs",
            "lastProgressAgeMs",
            "droppedCount",
            "progressCaptureVersion",
            "environmentCaptureVersion",
            "processCpuTimeMs",
            "processThreadCount",
            "processReadBytes",
            "processWriteBytes",
            "availableCpuCores",
            "deviceCpuIdleTicks",
            "deviceCpuTotalTicks",
            "dataFreeBytes",
            "dataTotalBytes",
            "thermalStatus",
            "wifiState",
        ):
            value = fields.get(field)
            if value is not None:
                if field in {"stage", "category", "wifiState"}:
                    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", value):
                        event[field] = value
                elif field == "progressCaptureVersion":
                    event[field] = int(value) if value.isdecimal() else -1
                elif value == "unavailable":
                    event[field] = value
                else:
                    number = int(value) if value.isdecimal() else None
                    if number is not None:
                        event[field] = number
        events.append(event)

    phase_started: dict[tuple[object, object], int] = defaultdict(int)
    phase_completed: dict[tuple[object, object], int] = defaultdict(int)
    setup_started: dict[tuple[object, object], int] = defaultdict(int)
    setup_completed: dict[tuple[object, object], int] = defaultdict(int)
    completed_phases: list[dict[str, object]] = []
    completed_setups: list[dict[str, object]] = []
    failure_events: list[dict[str, object]] = []
    runtime_initialization_ms: list[int] = []
    native_progress_events: list[dict[str, object]] = []
    native_progress_snapshots: list[dict[str, object]] = []
    fixture_environment_snapshots: list[dict[str, object]] = []
    progress_count = 0
    heartbeat_count = 0
    progress_drop_count = 0
    progress_capture_version: int | None = None
    progress_capture_versions: set[int] = set()
    environment_capture_version: int | None = None
    current_profile_id: str | None = None
    phase_instance_counts: dict[tuple[object, object], int] = defaultdict(int)
    current_phase_instances: dict[tuple[object, object], int] = {}
    phase_completion_timing_invalid = False
    for event in events:
        state = event["state"]
        if isinstance(event.get("profileId"), str):
            current_profile_id = event["profileId"]
        elif state in {
            "fixture_setup_timeout",
            "fixture_native_failure",
            "fixture_native_call_failed",
            "fixture_native_linkage_failed",
            "fixture_manifest_rejected",
            "fixture_failure",
            "fixture_progress_capture_failed",
        } and current_profile_id is not None:
            event["profileId"] = current_profile_id
        key = (event.get("phase"), event.get("profileId"))
        if event["state"] == "fixture_phase_started":
            phase_instance_counts[key] += 1
            current_phase_instances[key] = phase_instance_counts[key]
        elif event["state"] in {"fixture_phase_completed", "fixture_phase_finished"}:
            current_phase_instances.pop(key, None)
        if isinstance(event.get("environmentCaptureVersion"), int):
            environment_capture_version = event["environmentCaptureVersion"]
            fixture_environment_snapshots.append(
                {
                    field: event[field]
                    for field in (
                        "phase",
                        "profileId",
                        "environmentCaptureVersion",
                        "processCpuTimeMs",
                        "processThreadCount",
                        "processReadBytes",
                        "processWriteBytes",
                        "availableCpuCores",
                        "deviceCpuIdleTicks",
                        "deviceCpuTotalTicks",
                        "dataFreeBytes",
                        "dataTotalBytes",
                        "thermalStatus",
                        "wifiState",
                    )
                    if field in event
                }
            )
        if isinstance(event.get("progressCaptureVersion"), int):
            progress_capture_version = event["progressCaptureVersion"]
            progress_capture_versions.add(progress_capture_version)
        if state == "fixture_phase_progress" and event.get("category") == "failed":
            failure_events.append(
                {
                    field: event[field]
                    for field in (
                        "state",
                        "phase",
                        "profileId",
                        "stage",
                        "category",
                        "eventSequence",
                        "completedCount",
                        "totalCount",
                        "elapsedMs",
                        "stageElapsedMs",
                    )
                    if field in event
                }
            )
        if state in {
            "fixture_setup_timeout",
            "fixture_native_failure",
            "fixture_native_call_failed",
            "fixture_native_linkage_failed",
            "fixture_manifest_rejected",
            "fixture_failure",
            "fixture_progress_capture_failed",
        }:
            failure_events.append(
                {
                    field: event[field]
                    for field in (
                        "state",
                        "profileId",
                        "phase",
                        "stage",
                        "category",
                        "deadlineMs",
                        "elapsedMs",
                    )
                    if field in event
                }
            )
        if state == "fixture_phase_started":
            phase_started[key] += 1
        elif state == "fixture_phase_progress":
            progress_count += 1
            if "stage" in event and "category" in event:
                native_progress_events.append(
                    {
                        field: event[field]
                        for field in (
                            "state",
                            "phase",
                            "profileId",
                            "stage",
                            "category",
                            "eventSequence",
                            "completedCount",
                            "totalCount",
                            "elapsedMs",
                            "stageElapsedMs",
                            "executorAdmissionMs",
                        )
                        if field in event
                    }
                    | {"phaseInstance": current_phase_instances.get(key, 0)}
                )
        elif state == "fixture_phase_heartbeat":
            heartbeat_count += 1
            if isinstance(event.get("droppedCount"), int):
                progress_drop_count = max(progress_drop_count, event["droppedCount"])
            if "stage" in event and "completedCount" in event and "totalCount" in event:
                native_progress_snapshots.append(
                    {
                        field: event[field]
                        for field in (
                            "phase",
                            "profileId",
                            "stage",
                            "category",
                            "eventSequence",
                            "completedCount",
                            "totalCount",
                            "elapsedMs",
                            "stageElapsedMs",
                            "executorAdmissionMs",
                            "lastProgressAgeMs",
                            "droppedCount",
                        )
                        if field in event
                    }
                )
        elif state == "fixture_phase_completed":
            if "elapsedMs" in event:
                phase_completed[key] += 1
                completed_phases.append(
                    {
                        "phase": event.get("phase"),
                        "profileId": event.get("profileId"),
                        "elapsedMs": event["elapsedMs"],
                    }
                )
            else:
                phase_completion_timing_invalid = True
        elif state == "fixture_setup_completed" and "elapsedMs" in event:
            setup_completed[key] += 1
            completed_setups.append(
                {
                    "phase": event.get("phase"),
                    "profileId": event.get("profileId"),
                    "elapsedMs": event["elapsedMs"],
                }
            )
        elif state == "fixture_setup_started":
            setup_started[key] += 1
        elif state == "runtime_ready" and "elapsedMs" in event:
            runtime_initialization_ms.append(event["elapsedMs"])

    reason_codes: list[str] = []
    if not events:
        reason_codes.append("fixture_phase_logs_missing")
        status = "unavailable"
    else:
        has_failure = bool(failure_events)
        if 1 in progress_capture_versions:
            if not native_progress_events:
                reason_codes.append("fixture_native_progress_missing")
            elif not _fixture_progress_events_valid(native_progress_events):
                reason_codes.append("fixture_native_progress_invalid")
            if any(
                event["state"] == "fixture_phase_heartbeat"
                and (
                    event.get("progressCaptureVersion") != 1
                    or type(event.get("droppedCount")) is not int
                    or event["droppedCount"] < 0
                )
                for event in events
            ):
                reason_codes.append("fixture_progress_drop_count_invalid")
            if progress_drop_count:
                reason_codes.append("fixture_progress_events_dropped")
        capture_state_events = [
            event
            for event in events
            if event["state"] in {"fixture_phase_started", "fixture_phase_heartbeat"}
        ]
        if require_setup_diagnostics and (
            not capture_state_events
            or any(
                event.get("progressCaptureVersion") != 1
                for event in capture_state_events
            )
        ):
            reason_codes.append("fixture_progress_capture_version_invalid")
        if require_setup_diagnostics and (
            not capture_state_events
            or any(
                event.get("environmentCaptureVersion") != 1
                for event in capture_state_events
            )
        ):
            reason_codes.append("fixture_environment_capture_version_invalid")
        if environment_capture_version == 1 and not _fixture_environment_snapshots_valid(
            fixture_environment_snapshots
        ):
            reason_codes.append("fixture_environment_capture_incomplete")
        if require_setup_diagnostics and environment_capture_version == 1 and any(
            snapshot.get("wifiState") != "on"
            or snapshot.get("thermalStatus") != 0
            for snapshot in fixture_environment_snapshots
        ):
            reason_codes.append("fixture_environment_operating_conditions_changed")
        if phase_started != phase_completed and not has_failure:
            reason_codes.append("fixture_phase_start_completion_mismatch")
        if phase_completion_timing_invalid:
            reason_codes.append("fixture_phase_completion_timing_missing")
        if setup_started != setup_completed and not has_failure:
            reason_codes.append("fixture_setup_start_completion_mismatch")
        if not completed_setups and not has_failure:
            reason_codes.append("fixture_setup_completion_missing")
        if not runtime_initialization_ms:
            reason_codes.append("runtime_ready_timing_missing")
        if has_failure:
            reason_codes.append("fixture_failure_observed")
            status = "failed"
        elif progress_capture_version == 1 and not native_progress_events:
            status = "incomplete"
        elif progress_drop_count:
            status = "incomplete"
        else:
            status = "incomplete" if reason_codes else "complete"
    evidence = {
        "status": status,
        "available": bool(events),
        "complete": status == "complete",
        "reasonCodes": reason_codes,
        "eventCount": len(events),
        "progressEventCount": progress_count,
        "heartbeatEventCount": heartbeat_count,
        "completedPhases": completed_phases,
        "completedSetups": completed_setups,
        "failureEvents": failure_events,
        "runtimeInitializationMs": runtime_initialization_ms,
    }
    if progress_capture_versions:
        evidence["nativeProgressEvents"] = native_progress_events
        evidence["nativeProgressSnapshots"] = native_progress_snapshots
        evidence["progressCaptureVersion"] = progress_capture_version
        evidence["progressEventDropCount"] = progress_drop_count
        evidence["progressCaptureVersions"] = sorted(progress_capture_versions)
    if environment_capture_version is not None:
        evidence["fixtureEnvironmentSnapshots"] = fixture_environment_snapshots
        evidence["environmentCaptureVersion"] = environment_capture_version
        cpu_availability = [
            _device_cpu_counter_availability(snapshot)
            for snapshot in fixture_environment_snapshots
        ]
        available_count = cpu_availability.count("available")
        unavailable_count = cpu_availability.count("unavailable")
        invalid_count = cpu_availability.count("invalid")
        if invalid_count:
            availability_status = "invalid"
        elif available_count and unavailable_count:
            availability_status = "mixed"
        elif available_count:
            availability_status = "available"
        elif unavailable_count:
            availability_status = "unavailable"
        else:
            availability_status = "missing"
        evidence["supplementaryDiagnosticAvailability"] = {
            "deviceCpuCounters": {
                "status": availability_status,
                "availableSnapshotCount": available_count,
                "unavailableSnapshotCount": unavailable_count,
                "invalidSnapshotCount": invalid_count,
            }
        }
    if require_setup_diagnostics:
        evidence["setupDiagnosticsRequired"] = True
    return evidence


def _logcat_pid_and_tag(line: str) -> tuple[str, str] | None:
    match = LOGCAT_ENTRY.match(line) or LOGCAT_MONOTONIC_ENTRY.match(line)
    if match:
        pid, tag = match.groups()
        return pid, tag.strip()
    return None


def _last_observed_harness_state(
    *texts: str, private_values: tuple[str, ...] = ()
) -> str:
    """Extract the final readiness state without retaining unrelated failure output."""
    matches = [match for text in texts for match in LAST_HARNESS_STATE.finditer(text)]
    if not matches:
        return "unavailable"
    state = re.split(r"\s+[A-Za-z][A-Za-z0-9_-]*\s*=", matches[-1].group(1), maxsplit=1)[0]
    return _sanitize_diagnostic_text(state, private_values).strip().strip("'\"")[:160]


def classify_junit_output(stdout: str, stderr: str, timed_out: bool = False) -> str:
    """Classify the instrumentation result without consulting the host exit code."""
    if timed_out:
        return "TIMEOUT"
    output = f"{stdout}\n{stderr}"
    summaries = JUNIT_SUMMARY.findall(output)
    if (
        "FAILURES!!!" in output
        or "INSTRUMENTATION_STATUS_CODE: -2" in output
        or any(int(failures) > 0 for _, failures in summaries)
    ):
        return "FAIL"
    if any(int(failures) == 0 and int(tests) == 1 for tests, failures in summaries):
        return "PASS"
    if any(int(tests) == 1 for tests in OK_SUMMARY.findall(output)):
        return "PASS"
    return "UNKNOWN"


def overall_outcome(junit_outcome: str, host_exit_code: int | None) -> str:
    if junit_outcome != "PASS":
        return junit_outcome
    return "PASS" if host_exit_code == 0 else "HOST_FAILURE"


def apply_trace_evidence_outcome(
    current_outcome: str, trace_extraction: dict[str, object]
) -> str:
    if current_outcome != "PASS":
        return current_outcome
    if trace_extraction.get("status") == "PASS":
        return current_outcome
    return "INCOMPLETE_TRACE_EVIDENCE"


def apply_fixture_phase_timing_outcome(
    current_outcome: str, fixture_timing_status: str | None
) -> str:
    """Keep a passing run only when its fixture evidence is complete."""
    if current_outcome == "PASS" and fixture_timing_status != "complete":
        return "INCOMPLETE_FIXTURE_PHASE_TIMING_EVIDENCE"
    return current_outcome


def _default_adb() -> str:
    for variable in ("ANDROID_SDK_ROOT", "ANDROID_HOME"):
        sdk = os.environ.get(variable)
        if sdk:
            candidate = Path(sdk) / "platform-tools" / "adb"
            if candidate.is_file():
                return str(candidate)
    return shutil.which("adb") or "/opt/homebrew/bin/adb"


def _base_adb_args(adb: str, serial: str, server_port: int | None) -> list[str]:
    command = [adb]
    if server_port is not None:
        command.extend(["-P", str(server_port)])
    command.extend(["-s", serial])
    return command


def _signal_process_group(process: subprocess.Popen, signal_number: int) -> None:
    """Signal a command and descendants launched in its private process group."""
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal_number)
        else:
            process.send_signal(signal_number)
    except ProcessLookupError:
        pass
    except OSError:
        try:
            process.send_signal(signal_number)
        except OSError:
            pass


def _terminate_capture_process_group(process: subprocess.Popen) -> bool:
    """Stop the dedicated capture process group within the cleanup bound."""
    _signal_process_group(process, signal.SIGTERM)
    try:
        process.wait(timeout=PROCESS_TERMINATION_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass

    _signal_process_group(process, signal.SIGKILL)
    try:
        process.wait(timeout=PROCESS_CLEANUP_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return False
    if process.poll() is None:
        return False

    if os.name != "posix":
        return True
    deadline = time.monotonic() + PROCESS_CLEANUP_TIMEOUT_SECONDS
    while True:
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.01, remaining))


def _run_bounded_capture(
    command: list[str], timeout: float, *, text: bool = True
) -> BoundedProcessResult:
    """Capture capped output and stop its process group on timeout, overflow,
    or setup failure."""
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or not 0 <= timeout <= MAX_TIMEOUT_SECONDS
    ):
        raise ValueError("subprocess timeout is outside the supported finite range")
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name == "posix",
    )
    if process.stdout is None or process.stderr is None:
        _signal_process_group(process, signal.SIGKILL)
        process.wait(timeout=PROCESS_CLEANUP_TIMEOUT_SECONDS)
        raise RuntimeError("subprocess output pipes were unavailable")

    selector: selectors.BaseSelector | None = None
    outputs = {"stdout": bytearray(), "stderr": bytearray()}
    caps = {
        "stdout": MAX_SUBPROCESS_STDOUT_BYTES,
        "stderr": MAX_SUBPROCESS_STDERR_BYTES,
    }
    overflow: set[str] = set()
    timed_out = False
    cleanup_complete = True
    termination_started: float | None = None
    force_kill_at: float | None = None
    force_kill_sent = False
    cleanup_deadline: float | None = None
    deadline = time.monotonic() + max(0.0, timeout)
    pipes = {"stdout": process.stdout, "stderr": process.stderr}
    setup_failed = False
    try:
        active_selector = selectors.DefaultSelector()
        selector = active_selector
        for name, pipe in pipes.items():
            os.set_blocking(pipe.fileno(), False)
            active_selector.register(pipe, selectors.EVENT_READ, name)

        while active_selector.get_map() or process.poll() is None:
            now = time.monotonic()
            if (
                process.poll() is not None
                and active_selector.get_map()
                and termination_started is None
            ):
                termination_started = now
                force_kill_at = now + PROCESS_TERMINATION_GRACE_SECONDS
                _signal_process_group(process, signal.SIGTERM)
            if process.poll() is None and termination_started is None:
                if now >= deadline:
                    timed_out = True
                    termination_started = now
                    force_kill_at = now + PROCESS_TERMINATION_GRACE_SECONDS
                    _signal_process_group(process, signal.SIGTERM)

            if (
                force_kill_at is not None
                and not force_kill_sent
                and now >= force_kill_at
            ):
                _signal_process_group(process, signal.SIGKILL)
                force_kill_sent = True
                force_kill_at = None
                cleanup_deadline = now + PROCESS_CLEANUP_TIMEOUT_SECONDS

            if cleanup_deadline is not None and now >= cleanup_deadline:
                cleanup_complete = process.poll() is not None and not active_selector.get_map()
                for key in list(active_selector.get_map().values()):
                    active_selector.unregister(key.fileobj)
                    try:
                        key.fileobj.close()
                    except OSError:
                        pass
                break

            wait_seconds = 0.05
            if termination_started is None:
                wait_seconds = min(wait_seconds, max(0.0, deadline - now))
            if active_selector.get_map():
                for key, _ in active_selector.select(wait_seconds):
                    name = key.data
                    try:
                        chunk = os.read(key.fileobj.fileno(), SUBPROCESS_READ_CHUNK_BYTES)
                    except BlockingIOError:
                        continue
                    except OSError:
                        cleanup_complete = False
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    if not chunk:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue

                    output = outputs[name]
                    limit = caps[name]
                    if name in overflow or len(output) + len(chunk) > limit:
                        overflow.add(name)
                        if limit:
                            output.extend(chunk)
                            if len(output) > limit:
                                del output[:-limit]
                        else:
                            output.clear()
                        if termination_started is None:
                            termination_started = time.monotonic()
                            force_kill_at = (
                                termination_started + PROCESS_TERMINATION_GRACE_SECONDS
                            )
                            _signal_process_group(process, signal.SIGTERM)
                    else:
                        output.extend(chunk)
            elif process.poll() is None:
                time.sleep(wait_seconds)

        if process.poll() is None:
            _signal_process_group(process, signal.SIGKILL)
            try:
                process.wait(timeout=PROCESS_CLEANUP_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                cleanup_complete = False
        else:
            process.wait()
    except (OSError, ValueError):
        setup_failed = True
        cleanup_complete = _terminate_capture_process_group(process)
    finally:
        if selector is not None:
            selector.close()
        for pipe in pipes.values():
            if not pipe.closed:
                pipe.close()

    if setup_failed:
        returncode = 126
    elif timed_out:
        returncode = 124
    elif overflow:
        returncode = 125
    elif not cleanup_complete:
        returncode = 126
    else:
        returncode = process.returncode
    stdout_bytes = bytes(outputs["stdout"])
    stderr_bytes = (
        b"subprocess capture setup failed\n"
        if setup_failed
        else bytes(outputs["stderr"])
    )
    if text:
        stdout_value: str | bytes = stdout_bytes.decode("utf-8", errors="replace")
        stderr_value: str | bytes = stderr_bytes.decode("utf-8", errors="replace")
    else:
        stdout_value = stdout_bytes
        stderr_value = stderr_bytes
    return BoundedProcessResult(
        args=command,
        returncode=returncode,
        stdout=stdout_value,
        stderr=stderr_value,
        timed_out=timed_out,
        output_limit_streams=tuple(sorted(overflow)),
        cleanup_complete=cleanup_complete,
    )


def _run_capture(command: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    """Return bounded, sanitized output from one helper command."""
    deadlines = [
        deadline
        for deadline in (_ACTIVE_HOST_DEADLINE_AT, _ACTIVE_PHASE_DEADLINE_AT)
        if deadline is not None
    ]
    effective_timeout = timeout
    if deadlines:
        remaining = min(deadlines) - time.monotonic()
        if remaining <= 0:
            serial = ""
            if "-s" in command:
                serial_index = command.index("-s") + 1
                if serial_index < len(command):
                    serial = command[serial_index]
            return subprocess.CompletedProcess(
                _sanitize_command(command, serial),
                124,
                "",
                "host invocation deadline expired before command started",
            )
        effective_timeout = min(timeout, max(1, int(remaining)))
    serial = ""
    if "-s" in command:
        serial_index = command.index("-s") + 1
        if serial_index < len(command):
            serial = command[serial_index]
    captured = _run_bounded_capture(command, effective_timeout)
    stdout = _sanitize_diagnostic_text(captured.stdout, (serial,))
    stderr = _sanitize_diagnostic_text(captured.stderr, (serial,))
    markers = []
    if captured.timed_out:
        markers.append(f"command timed out after {effective_timeout} seconds")
    markers.extend(f"{name} output limit exceeded; process group terminated" for name in captured.output_limit_streams)
    if not captured.cleanup_complete:
        markers.append("subprocess cleanup incomplete")
    if markers:
        stderr = _sanitize_diagnostic_text(
            f"{stderr.rstrip()}\n{' ; '.join(markers)}".strip(),
            (serial,),
        )
    return subprocess.CompletedProcess(
        _sanitize_command(command, serial), captured.returncode, stdout, stderr
    )


def _logcat_start_time(adb_args: list[str]) -> str:
    """Return a device-monotonic Logcat boundary after the most recent buffered entry."""
    result = _run_capture(
        adb_args + ["logcat", "-d", "-t", "1", "-v", "monotonic"], timeout=30
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"could not establish a run-specific Logcat boundary (exit {result.returncode})"
        )
    lines = [
        line
        for line in result.stdout.splitlines()
        if line.strip() and not line.startswith("--------- beginning of ")
    ]
    if not lines:
        return "0.000"
    match = LOGCAT_MONOTONIC_TIMESTAMP.match(lines[-1])
    if not match:
        raise RuntimeError("could not parse device-monotonic Logcat boundary")
    boundary = Decimal(match.group(1)) + Decimal("0.001")
    return f"{boundary:.3f}"


def _sample_names(adb_args: list[str]) -> set[str]:
    result = _run_capture(adb_args + ["shell", "ls", "-1", SAMPLE_DIRECTORY])
    output = f"{result.stdout}\n{result.stderr}"
    if result.returncode != 0:
        if "No such file or directory" in output:
            return set()
        raise RuntimeError(f"could not list measurement sample directory (exit {result.returncode})")
    return {line.strip() for line in result.stdout.splitlines() if SAMPLE_NAME.fullmatch(line.strip())}


def terminal_publication_status(new_names: set[str] | None) -> str:
    """Describe whether the invocation exposed its expected terminal sample file."""
    if new_names is None:
        return "not_observed"
    if not new_names:
        return "missing"
    if len(new_names) == 1:
        return "exactly_one"
    return "multiple"


def _filtered_dropbox_output(adb_args: list[str], tag: str) -> str:
    result = _run_capture(adb_args + ["shell", "dumpsys", "dropbox", "--print", tag])
    output = f"{result.stdout}\n{result.stderr}".strip()
    target_packages = (APP_PACKAGE, INSTRUMENTATION_PACKAGE)
    blocks = re.split(r"(?=^=== )", output, flags=re.MULTILINE)
    matching = [block for block in blocks if any(package in block for package in target_packages)]
    entries = []
    for block in matching:
        packages = [package for package in target_packages if package in block]
        exception_types = sorted(
            {
                match.group(1)
                for line in block.splitlines()
                if (match := DROPBOX_EXCEPTION.match(line))
            }
        )
        entries.append({"packages": packages, "exceptionTypes": exception_types[:5]})
    summary = {"tag": tag, "entryCount": len(entries), "entries": entries}
    summary["exitCode"] = result.returncode
    summary["querySucceeded"] = result.returncode == 0
    return json.dumps(summary, indent=2, sort_keys=True) + "\n"


DROPBOX_TAGS = ("data_app_crash", "data_app_anr")


def _dropbox_snapshot(adb_args: list[str], tag: str) -> dict:
    """Capture exact process attribution and the device epoch from DropBox filenames."""
    result = _run_capture(
        adb_args + ["shell", "dumpsys", "dropbox", "--print", "--file", tag]
    )
    output = result.stdout
    snapshot = {"exitCode": result.returncode, "complete": False, "entries": []}
    if (
        result.returncode or result.stderr.strip() or len(output) > 4 * 1024 * 1024
        or re.search(r"(?m)^\s*\*\*\*", output)
    ):
        return snapshot
    blocks = re.split(r"(?m)^={5,} *$", output)
    if not re.search(rf"(?m)^Searching for: {tag}$", blocks[0]):
        return snapshot
    if len(blocks) == 1:
        snapshot["complete"] = "(No entries found.)" in blocks[0]
        return snapshot
    records = []
    for block in blocks[1:]:
        event = re.search(rf"(?m)^/data/system/dropbox/{tag}@(\d{{13}})\.txt(?:\.gz)?$", block)
        process = re.findall(r"(?m)^Process: ([\w.:]+)$", block)
        pid = re.findall(r"(?m)^PID: ([1-9]\d*)$", block)
        packages = re.findall(r"(?m)^Package: ([\w.]+)(?: .*)?$", block)
        if event is None or len(process) != 1 or len(pid) != 1 or not packages:
            return snapshot
        target_process = _is_target_process_name(process[0])
        target_packages = sorted(set(packages) & {APP_PACKAGE, INSTRUMENTATION_PACKAGE})
        if target_process or target_packages:
            records.append({
                "epochMs": int(event.group(1)),
                "process": process[0] if target_process else None,
                "pid": pid[0],
                "targetPackages": target_packages,
                "consistent": target_process and process[0].split(":")[0] in target_packages,
            })
    snapshot["entries"] = records
    snapshot["complete"] = len({record["epochMs"] for record in records}) == len(records)
    return snapshot


def _diagnostic_clock(adb_args: list[str]) -> dict:
    result = _run_capture(adb_args + [
        "shell", "date +%s%3N && cat /proc/uptime && cat /proc/sys/kernel/random/boot_id"
    ])
    fields = result.stdout.split()
    if (
        result.returncode or result.stderr.strip() or len(fields) != 4
        or not re.fullmatch(r"\d{13}", fields[0])
        or not re.fullmatch(r"\d+\.\d+", fields[1])
        or not re.fullmatch(r"[a-f0-9-]{36}", fields[3])
    ):
        return {}
    return {
        "epochMs": int(fields[0]),
        "uptimeMs": int(Decimal(fields[1]) * 1000),
        "bootDigest": sha256(fields[3].encode()).hexdigest(),
    }


def dropbox_disposition(before: dict, after: dict, start: dict, end: dict) -> str:
    """Compare device clocks and snapshots without using host wall time."""
    for clock in (start, end):
        if (
            not isinstance(clock, dict)
            or type(clock.get("epochMs")) is not int
            or type(clock.get("uptimeMs")) is not int
            or not re.fullmatch(r"[a-f0-9]{64}", str(clock.get("bootDigest")))
        ):
            return "ambiguous"
    wall_ms = end["epochMs"] - start["epochMs"]
    uptime_ms = end["uptimeMs"] - start["uptimeMs"]
    if start["bootDigest"] != end["bootDigest"] or min(wall_ms, uptime_ms) < 0 or abs(wall_ms - uptime_ms) > 2000:
        return "ambiguous"
    snapshots = []
    for snapshot in (before, after):
        if not isinstance(snapshot, dict) or type(snapshot.get("exitCode")) is not int or snapshot["exitCode"] != 0:
            return "unavailable"
        if snapshot.get("complete") is not True or not isinstance(snapshot.get("entries"), list):
            return "incomplete"
        by_time = {}
        for record in snapshot["entries"]:
            if (
                not isinstance(record, dict)
                or type(record.get("epochMs")) is not int
                or record.get("consistent") is not True
                or not isinstance(record.get("process"), str)
                or not _is_target_process_name(record["process"])
                or not re.fullmatch(r"[1-9]\d*", str(record.get("pid")))
                or not isinstance(record.get("targetPackages"), list)
                or record["process"].split(":")[0] not in record["targetPackages"]
                or record["epochMs"] in by_time
            ):
                return "ambiguous"
            by_time[record["epochMs"]] = record
        snapshots.append(by_time)
    baseline, collected = snapshots
    if any(collected.get(key) != record or key >= start["epochMs"] for key, record in baseline.items()):
        return "ambiguous"
    new_events = collected.keys() - baseline.keys()
    if any(not start["epochMs"] <= epoch <= end["epochMs"] for epoch in new_events):
        return "ambiguous"
    # DropBox timestamps publication. A new target report without occurrence
    # evidence is ambiguous even if publication fell inside the invocation.
    return "new_target_report" if new_events else "clear"


def _invocation_dropbox(adb_args: list[str], tag: str, baseline: dict, start: dict) -> dict:
    after = _dropbox_snapshot(adb_args, tag)
    end = _diagnostic_clock(adb_args)
    return {
        "schema": "observer-invocation-dropbox-v1",
        "tag": tag,
        "baseline": baseline,
        "collection": after,
        "start": start,
        "end": end,
        "status": dropbox_disposition(baseline, after, start, end),
    }


def _crash_buffer_counts(adb_args: list[str]) -> dict[str, int]:
    """Read logd's cumulative accepted-entry counts, including pruned entries."""
    result = _run_capture(adb_args + ["logcat", "-b", "events", "-b", "crash", "-S"])
    if result.returncode or result.stderr.strip():
        return {}
    if not re.search(r"(?m)^size/num\s+events\s+crash\s+Total\s*$", result.stdout):
        return {}
    match = re.search(r"(?m)^Total\s+\d+/(\d+)\s+\d+/(\d+)\s+\d+/(\d+)\s*$", result.stdout)
    if match is None:
        return {}
    events, crash, total = map(int, match.groups())
    return {"events": events, "crash": crash} if total == events + crash else {}


def _binary_log_records(payload: bytes, buffer_id: int) -> list[tuple[int, bytes]] | None:
    """Read timestamp and payload from each Android logger_entry_v4 packet."""
    offset = 0
    records = []
    while offset < len(payload):
        if len(payload) - offset < 28:
            return None
        size, header_size, _, _, seconds, nanos, log_id, _ = struct.unpack_from(
            "<HH6I", payload, offset
        )
        end = offset + header_size + size
        if (
            header_size != 28 or not 0 < size <= 5120 or end > len(payload)
            or nanos >= 1_000_000_000 or log_id != buffer_id
        ):
            return None
        records.append((seconds * 1000 + nanos // 1_000_000, payload[offset + header_size:end]))
        offset = end
    return records


def _read_binary_crash_buffer(adb_args: list[str], buffer: str) -> list[tuple[int, bytes]] | None:
    deadlines = [value for value in (_ACTIVE_HOST_DEADLINE_AT, _ACTIVE_PHASE_DEADLINE_AT)
                 if value is not None]
    timeout = min(30, min(deadlines) - time.monotonic()) if deadlines else 30
    if timeout <= 0:
        return None
    try:
        result = _run_bounded_capture(
            adb_args + ["logcat", "-b", buffer, "-d", "-B"],
            timeout,
            text=False,
        )
    except OSError:
        return None
    if result.returncode or result.timed_out or result.output_limit_streams or any(
        line != b"dmesg: klogctl: Permission denied"
        for line in result.stderr.strip().splitlines()
    ):
        return None
    if not isinstance(result.stdout, bytes):
        return None
    return _binary_log_records(result.stdout, {"events": 2, "crash": 4}[buffer])


def _binary_crash_process(buffer: str, payload: bytes) -> str | None:
    """Return an exact process, an empty string for other events, or None."""
    if buffer == "events":
        if len(payload) < 4:
            return None
        if struct.unpack_from("<I", payload)[0] not in {30008, 30039}:
            return ""
        # Event log list: two integer fields followed by the process string.
        if len(payload) < 21 or payload[4] != 3 or payload[6] != 0 or payload[11] != 0 or payload[16] != 2:
            return None
        length = struct.unpack_from("<I", payload, 17)[0]
        if not 0 < length <= len(payload) - 21:
            return None
        process = payload[21:21 + length].decode("utf-8", errors="replace")
    else:
        _, separator, message = payload[1:].partition(b"\0")
        if not separator or not message.endswith(b"\0"):
            return None
        process_fields = set(re.findall(
            rb"(?:^|\n)Process: ([\w.:]+), PID: [1-9]\d*\b|>>> ([\w.:]+) <<<",
            message[:-1],
        ))
        processes = {value.decode() for fields in process_fields for value in fields if value}
        if len(processes) != 1:
            return None
        process = processes.pop()
    return process if re.fullmatch(r"[\w.:]+", process) else None


def _crash_buffer_coverage(adb_args: list[str], start: dict, baseline_counts: dict) -> dict:
    """Reconcile device epoch timestamps with logd's cumulative entry counts."""
    coverage = {}
    boundary = start.get("epochMs")
    for buffer in ("events", "crash"):
        records = _read_binary_crash_buffer(adb_args, buffer)
        retained = records or []
        oldest = min((stamp for stamp, _ in retained), default=None)
        current = [payload for stamp, payload in retained if boundary is not None and stamp >= boundary]
        processes = [_binary_crash_process(buffer, payload) for payload in current]
        target_count = sum(bool(process and _is_target_process_name(process)) for process in processes)
        count_before = baseline_counts.get(buffer)
        count_after = _crash_buffer_counts(adb_args).get(buffer)
        accounted_for = (
            count_before is not None and count_after is not None
            and count_after - count_before == len(current)
        )
        coverage[buffer] = {
            "exitCode": 1 if records is None else 0,
            "countAtStart": count_before,
            "countAfterDump": count_after,
            "invocationEntryCount": len(current),
            "binaryRecordCount": len(retained),
            "oldestEpochMs": oldest,
            "retainedEntryCount": len(retained),
            "currentTargetCount": target_count,
            "complete": (
                oldest is not None and boundary is not None and oldest < boundary
                and None not in processes and accounted_for
            ),
        }
    return coverage


def _capture_diagnostics(
    adb_args: list[str],
    output_dir: Path,
    serial: str,
    instrumentation_output: str,
    logcat_start_time: str,
    initial_target_pids: set[str] | None = None,
    process_snapshot_evidence: dict[str, object] | None = None,
    post_run_process_names: dict[str, str] | None = None,
    post_run_process_snapshot_evidence: dict[str, object] | None = None,
    logcat_capture: LogcatCaptureResult | None = None,
    crash_records: dict | None = None,
    crash_buffer_coverage: dict | None = None,
    *,
    require_setup_diagnostics: bool = False,
) -> dict[str, object]:
    process_snapshot = process_snapshot_evidence or {
        "status": "unavailable",
        "available": False,
        "complete": False,
        "reasonCodes": ["process_snapshot_not_supplied"],
        "exitCode": None,
        "matchedProcessCount": 0,
    }
    post_run_snapshot = post_run_process_snapshot_evidence or {
        "status": "unavailable",
        "available": False,
        "complete": False,
        "reasonCodes": ["post_run_process_snapshot_not_supplied"],
        "exitCode": None,
        "processCount": 0,
    }
    process_snapshot_record = {
        "atInvocationBoundary": process_snapshot,
        "afterInstrumentation": post_run_snapshot,
    }
    evidence_limits.write_bounded_json(
        output_dir / "process-snapshot-evidence.json", process_snapshot_record
    )
    if logcat_capture is None:
        logcat_capture = LogcatCaptureResult(
            status="unavailable",
            exit_code=None,
            reason_codes=("invocation_capture_not_supplied",),
            diagnostic_text="",
            fixture_event_text="",
            stderr="",
            timestamped_entry_count=0,
            excluded_before_boundary_count=0,
            unparseable_entry_count=0,
            target_entry_count=0,
            tracked_target_pids=frozenset(initial_target_pids or ()),
            observed_unrelated_start_pids=frozenset(),
            latest_target_start_pids=frozenset(),
            diagnostic_truncated=False,
            fixture_event_count=0,
            fixture_event_dropped_count=0,
            fixture_event_status="unavailable",
            fixture_event_reason_codes=("invocation_capture_not_supplied",),
            stopped_by_harness=False,
        )
    logcat = subprocess.CompletedProcess(
        [*adb_args, "logcat"],
        0
        if logcat_capture.stopped_by_harness
        else logcat_capture.exit_code
        if logcat_capture.exit_code is not None
        else 1,
        logcat_capture.diagnostic_text,
        logcat_capture.stderr,
    )
    logcat_counts = {
        "timestamped_entry_count": logcat_capture.timestamped_entry_count,
        "excluded_before_boundary_count": logcat_capture.excluded_before_boundary_count,
        "unparseable_entry_count": logcat_capture.unparseable_entry_count,
        "target_entry_count": logcat_capture.target_entry_count,
    }
    tracked_target_pids = set(logcat_capture.tracked_target_pids)
    observed_unrelated_start_pids = set(
        logcat_capture.observed_unrelated_start_pids
    )
    latest_target_start_pids = set(logcat_capture.latest_target_start_pids)
    post_processes = post_run_process_names or {}
    unobserved_pid_reuse = {
        pid
        for pid in tracked_target_pids
        if pid in post_processes
        and not _is_target_process_name(post_processes[pid])
        and (
            pid not in observed_unrelated_start_pids
            or pid in latest_target_start_pids
        )
    }
    relevant_logcat = _exclude_invalidated_target_pids(
        logcat_capture.diagnostic_text, unobserved_pid_reuse
    )
    fixture_event_text = _exclude_invalidated_target_pids(
        logcat_capture.fixture_event_text, unobserved_pid_reuse
    )
    fixture_timing = fixture_phase_timing_evidence(
        fixture_event_text,
        require_setup_diagnostics=require_setup_diagnostics,
    )
    fixture_timing["fixtureEventCapture"] = {
        "status": logcat_capture.fixture_event_status,
        "eventCount": logcat_capture.fixture_event_count,
        "droppedEventCount": logcat_capture.fixture_event_dropped_count,
        "reasonCodes": list(logcat_capture.fixture_event_reason_codes),
    }
    if logcat_capture.fixture_event_status != "complete":
        fixture_timing["complete"] = False
        fixture_timing["reasonCodes"] = sorted(
            set(fixture_timing["reasonCodes"])
            | set(logcat_capture.fixture_event_reason_codes)
            | {"fixture_event_capture_incomplete"}
        )
    if len(fixture_event_text.encode("utf-8")) > MAX_FIXTURE_EVENT_BYTES:
        raise evidence_limits.EvidenceLimitError(
            "fixture event byte limit exceeded before evidence write"
        )
    if len(fixture_event_text.splitlines()) > MAX_FIXTURE_EVENT_COUNT:
        raise evidence_limits.EvidenceLimitError(
            "fixture event count limit exceeded before evidence write"
        )
    (output_dir / "fixture-events.jsonl").write_text(
        fixture_event_text, encoding="utf-8"
    )
    evidence_limits.write_bounded_json(
        output_dir / "fixture-phase-timings.json", fixture_timing
    )
    (output_dir / "logcat-relevant.txt").write_text(
        _sanitize_diagnostic_text(relevant_logcat, (serial,)),
        encoding="utf-8",
    )
    logcat_reasons: list[str] = []
    logcat_reasons.extend(logcat_capture.reason_codes)
    has_logcat_output = bool(logcat.stdout.strip())
    if logcat.returncode != 0:
        if has_logcat_output:
            logcat_reasons.append(
                "command_timed_out_partial_capture"
                if logcat.returncode == 124
                else "command_failed_partial_capture"
            )
        else:
            logcat_reasons.append("command_failed")
    elif not has_logcat_output:
        logcat_reasons.append("no_entries_returned")
    if logcat_counts["timestamped_entry_count"] == 0:
        logcat_reasons.append("no_timestamped_entries")
    if logcat_counts["unparseable_entry_count"]:
        logcat_reasons.append("unparseable_timestamps")
    if process_snapshot.get("status") != "complete":
        logcat_reasons.append("target_process_snapshot_incomplete")
    if post_run_snapshot.get("status") != "complete":
        logcat_reasons.append("post_run_process_snapshot_incomplete")
    if unobserved_pid_reuse:
        logcat_reasons.append("target_pid_identity_changed_without_start_event")
    stderr_lines = [line.strip() for line in logcat.stderr.splitlines() if line.strip()]
    kernel_log_diagnostic = None
    if stderr_lines and all(
        line == "dmesg: klogctl: Permission denied" for line in stderr_lines
    ):
        kernel_log_diagnostic = {
            "status": "unavailable",
            "reasonCodes": ["permission_denied"],
        }
    elif stderr_lines:
        logcat_reasons.append("stderr_returned")
    logcat_reasons = sorted(set(logcat_reasons))
    logcat_status = (
        "unavailable"
        if logcat_capture.status == "unavailable"
        else "incomplete"
        if logcat_reasons or logcat_capture.status != "complete"
        else "complete"
    )
    logcat_evidence = {
        "status": logcat_status,
        "available": logcat_capture.status != "unavailable",
        "complete": logcat_status == "complete",
        "reasonCodes": logcat_reasons,
        "exitCode": logcat_capture.exit_code,
        "startMonotonicSeconds": logcat_start_time,
        "captureMode": "continuous_invocation_stream",
        "stoppedByHarness": logcat_capture.stopped_by_harness,
        "diagnosticTextTruncated": logcat_capture.diagnostic_truncated,
        "fixtureEventCaptureStatus": logcat_capture.fixture_event_status,
        "fixtureEventReasonCodes": list(
            logcat_capture.fixture_event_reason_codes
        ),
        "fixtureEventCount": logcat_capture.fixture_event_count,
        "fixtureEventDroppedCount": logcat_capture.fixture_event_dropped_count,
        "timestampedEntryCount": logcat_counts["timestamped_entry_count"],
        "excludedBeforeInvocationCount": logcat_counts[
            "excluded_before_boundary_count"
        ],
        "unparseableEntryCount": logcat_counts["unparseable_entry_count"],
        "targetEntryCount": logcat_counts["target_entry_count"],
        "stderrCaptured": bool(logcat.stderr.strip()),
        "kernelLogDiagnostic": kernel_log_diagnostic,
        "processSnapshotStatus": process_snapshot.get("status"),
        "processSnapshotReasonCodes": process_snapshot.get("reasonCodes", []),
        "initialTargetProcessCount": process_snapshot.get("matchedProcessCount", 0),
        "postRunProcessSnapshotStatus": post_run_snapshot.get("status"),
        "postRunProcessSnapshotReasonCodes": post_run_snapshot.get("reasonCodes", []),
        "unresolvedPidReuseCount": len(unobserved_pid_reuse),
    }
    evidence_limits.write_bounded_json(
        output_dir / "logcat-evidence.json", logcat_evidence
    )
    logcat_stderr = _sanitize_diagnostic_text(logcat.stderr, (serial,))
    (output_dir / "logcat-stderr.txt").write_text(
        logcat_stderr or "No Logcat stderr.\n",
        encoding="utf-8",
    )
    # Callers that lack invocation evidence can still produce legacy diagnostics.
    if crash_records is None:
        crash_summary, anr_summary = [
            json.loads(_filtered_dropbox_output(adb_args, tag)) for tag in DROPBOX_TAGS
        ]
    else:
        crash_summary, anr_summary = [crash_records[tag] for tag in DROPBOX_TAGS]
    for name, evidence in (("app-crash.txt", crash_summary), ("app-anr.txt", anr_summary)):
        evidence_limits.write_bounded_json(output_dir / name, evidence)
    critical = {
        "startMonotonicSeconds": logcat_start_time,
        "endMonotonicSeconds": logcat_capture.crash_capture_end,
        "buffers": crash_buffer_coverage,
        "complete": logcat_capture.crash_capture_end is not None and logcat_capture.stopped_by_harness and not (
            set(logcat_capture.reason_codes) - {"diagnostic_text_truncated"}
        ) and logcat_capture.crash_events_dropped == 0,
        "droppedCount": logcat_capture.crash_events_dropped,
        "events": list(logcat_capture.crash_events),
    }
    evidence_limits.write_bounded_json(
        output_dir / "crash-logcat-evidence.json", critical
    )
    activities = _run_capture(adb_args + ["shell", "dumpsys", "activity", "activities"])
    relevant_lines = [
        line
        for line in activities.stdout.splitlines()
        if APP_PACKAGE in line or INSTRUMENTATION_PACKAGE in line
    ]
    activity_reasons: list[str] = []
    if activities.returncode != 0:
        activity_reasons.append(
            "activity_query_failed_partial_output"
            if activities.stdout.strip()
            else "activity_query_failed"
        )
    activity_status = (
        "unavailable"
        if activities.returncode != 0 and not activities.stdout.strip()
        else "incomplete"
        if activity_reasons
        else "complete"
    )
    activity_evidence = {
        "status": activity_status,
        "available": activities.returncode == 0 or bool(activities.stdout.strip()),
        "complete": activity_status == "complete",
        "reasonCodes": activity_reasons,
        "exitCode": activities.returncode,
        "measurementActivityCount": len(relevant_lines),
        "stderrCaptured": bool(activities.stderr.strip()),
    }
    if activities.stderr.strip():
        activity_evidence["stderrCaptured"] = True
    evidence_limits.write_bounded_json(
        output_dir / "activity-evidence.json", activity_evidence
    )
    activity_state = (
        "\n".join(relevant_lines) + "\n"
        if relevant_lines
        else "No measurement activity listed.\n"
    )
    if activities.returncode != 0:
        state_label = f"Activity query unavailable (exit code {activities.returncode}).\n"
        activity_state = state_label + (
            activity_state
            if relevant_lines
            else "No measurement activity state was captured.\n"
        )
    (output_dir / "activity-state.txt").write_text(
        _sanitize_diagnostic_text(
            activity_state,
            (serial,),
        ),
        encoding="utf-8",
    )
    activity_stderr = _sanitize_diagnostic_text(activities.stderr, (serial,))
    (output_dir / "activity-query-stderr.txt").write_text(
        activity_stderr or "No Activity query stderr.\n",
        encoding="utf-8",
    )
    return {
        "logcatExitCode": logcat.returncode,
        "logcatStartMonotonicSeconds": logcat_start_time,
        "logcatEvidenceStatus": logcat_status,
        "logcatEvidenceAvailable": logcat_evidence["available"],
        "logcatEvidenceComplete": logcat_evidence["complete"],
        "logcatEvidenceReasonCodes": logcat_reasons,
        "kernelLogDiagnostic": kernel_log_diagnostic,
        "logcatEntriesTimestamped": logcat_counts["timestamped_entry_count"],
        "logcatEntriesExcludedBeforeInvocation": logcat_counts[
            "excluded_before_boundary_count"
        ],
        "logcatEntriesUnparseable": logcat_counts["unparseable_entry_count"],
        "fixturePhaseTimingStatus": fixture_timing["status"],
        "fixturePhaseTimings": fixture_timing,
        "crashQuerySucceeded": crash_summary.get("querySucceeded", crash_summary.get("status") in {"clear", "new_target_report"}),
        "crashEntryFound": crash_summary.get("entryCount", 0) > 0 or crash_summary.get("status") == "new_target_report",
        "anrQuerySucceeded": anr_summary.get("querySucceeded", anr_summary.get("status") in {"clear", "new_target_report"}),
        "anrEntryFound": anr_summary.get("entryCount", 0) > 0 or anr_summary.get("status") == "new_target_report",
        "crashLogcatEvidence": critical,
        "activityStateExitCode": activities.returncode,
        "activityEvidenceStatus": activity_status,
        "activityEvidenceAvailable": activity_evidence["available"],
        "activityEvidenceComplete": activity_evidence["complete"],
        "activityEvidenceReasonCodes": activity_reasons,
        "lastObservedHarnessState": _last_observed_harness_state(
            instrumentation_output, relevant_logcat, private_values=(serial,)
        ),
    }


def _serialize_pull_result(
    result: subprocess.CompletedProcess[str],
    destination: Path,
    evidence_root: Path,
    private_values: tuple[str, ...] = (),
) -> dict[str, object]:
    """Record the pull result and use only the filename for an external destination."""
    try:
        destination_name = destination.resolve().relative_to(evidence_root.resolve()).as_posix()
    except (OSError, RuntimeError, ValueError):
        destination_name = destination.name or "unavailable"

    redactions = private_values + (str(destination), str(evidence_root))
    return {
        "exitCode": result.returncode,
        "stdout": _sanitize_diagnostic_text(result.stdout or "", redactions),
        "stderr": _sanitize_diagnostic_text(result.stderr or "", redactions),
        "destination": destination_name,
    }


def _extract_advertised_perfetto_traces(
    adb_args: list[str],
    instrumentation_output: str,
    output_dir: Path,
    private_values: tuple[str, ...] = (),
) -> dict[str, object]:
    """Pull only Perfetto traces named by this invocation's instrumentation output."""
    media_root = f"/storage/emulated/0/Android/media/{INSTRUMENTATION_PACKAGE}/"
    advertised_paths = set(
        re.findall(
            r"/storage/emulated/0/Android/media/[A-Za-z0-9._/-]+",
            instrumentation_output,
        )
    )
    package_paths = sorted(path for path in advertised_paths if path.startswith(media_root))
    trace_paths = [
        path
        for path in package_paths
        if path.startswith(media_root)
        and re.fullmatch(r"[A-Za-z0-9_.-]+\.perfetto-trace", path[len(media_root) :])
    ]
    if not package_paths:
        return {"status": "NOT_ADVERTISED", "pulledCount": 0, "traces": []}
    if not trace_paths:
        return {
            "status": "INVALID_ADVERTISEMENT",
            "pulledCount": 0,
            "traces": [],
            "reason": "package_media_path_did_not_name_a_supported_perfetto_trace",
        }

    trace_dir = output_dir / "instrumentation-files" / "perfetto-traces"
    trace_dir.mkdir(parents=True, exist_ok=True)
    selected = trace_paths[:MAX_ADVERTISED_PERFETTO_TRACES]
    records: list[dict[str, object]] = []
    all_pulled = len(selected) == len(trace_paths)
    for remote_path in selected:
        name = remote_path[len(media_root) :]
        destination = trace_dir / name
        record: dict[str, object] = {"file": name}
        if destination.exists():
            try:
                existing_digest, existing_size, _ = evidence_limits.sha256_and_matches(
                    destination
                )
            except evidence_limits.EvidenceLimitError:
                record.update(
                    {
                        "status": "UNAVAILABLE",
                        "reason": "existing_trace_exceeds_evidence_limit",
                    }
                )
            else:
                record.update(
                    {
                        "status": "UNAVAILABLE",
                        "reason": "destination_exists_before_pull",
                        "existingBytes": existing_size,
                        "existingSha256": existing_digest,
                    }
                )
            records.append(record)
            all_pulled = False
            continue
        pull = _run_capture(
            adb_args + ["pull", remote_path, str(destination)], timeout=180
        )
        evidence = _serialize_pull_result(pull, destination, output_dir, private_values)
        record["extraction"] = evidence
        if pull.returncode == 0 and destination.is_file():
            try:
                digest, size_bytes, _ = evidence_limits.sha256_and_matches(destination)
            except evidence_limits.EvidenceLimitError:
                record["status"] = "UNAVAILABLE"
                record["reason"] = "trace_exceeds_evidence_limit"
                all_pulled = False
            else:
                record["bytes"] = size_bytes
                if size_bytes > 0:
                    record["sha256"] = digest
                else:
                    record["status"] = "UNAVAILABLE"
                    record["reason"] = "empty_file"
                    all_pulled = False
        else:
            record["status"] = "UNAVAILABLE"
            record["reason"] = "pull_failed_or_missing_destination"
            try:
                partial_digest, partial_size, _ = evidence_limits.sha256_and_matches(
                    destination
                )
            except (OSError, evidence_limits.EvidenceLimitError):
                pass
            else:
                record["partialBytes"] = partial_size
                if partial_size:
                    record["partialSha256"] = partial_digest
            all_pulled = False
        records.append(record)
    return {
        "status": "PASS" if all_pulled else "INCOMPLETE",
        "advertisedCount": len(trace_paths),
        "pulledCount": sum("sha256" in record for record in records),
        "unprocessedCount": max(0, len(trace_paths) - len(selected)),
        "traces": records,
    }


ORDINARY_MEASUREMENT_REPORTS = {
    "OrdinaryReadBaseline": ("Runtime::get_game", False, False),
    "OrdinaryReadMembershipOverlap": ("Runtime::get_game", False, True),
    "OrdinaryWriteBaseline": (
        "Runtime::update_appearance_settings",
        True,
        False,
    ),
    "OrdinaryWriteMembershipOverlap": (
        "Runtime::update_appearance_settings",
        True,
        True,
    ),
}

RESOURCE_BOUNDARY_CASES = {
    "ResponseBelow": ("response", "ResourceLimitExceeded", False),
    "ResponseAt": ("response", "Complete", True),
    "ResponseAbove": ("response", "Complete", True),
    "AllocationBelow": ("allocation", "ResourceLimitExceeded", False),
    "AllocationAt": ("allocation", "Complete", True),
    "AllocationAbove": ("allocation", "Complete", True),
}
RESOURCE_BOUNDARY_REPETITIONS = 3


def _validate_resource_boundary_report(
    native_report: object, sample_number: int
) -> list[str]:
    """Require isolated below, exact-boundary, and above-boundary outcomes."""
    prefix = f"sample_{sample_number}_resource_boundary_"
    if not isinstance(native_report, dict):
        return [prefix + "native_report_missing"]
    errors: list[str] = []
    if native_report.get("scenarioType") != "resource_admission_boundaries":
        errors.append(prefix + "scenario_identity_mismatch")
    if native_report.get("resourceBoundaryClassification") != "lowered_measurement_limits":
        errors.append(prefix + "boundary_methodology_missing")
    for field in (
        "resourceResponseLimitBytes",
        "resourceAccountedAllocationLimitBytes",
        "resourceEstimateResponseBytes",
        "resourceEstimateAccountedAllocationBytes",
    ):
        if _scenario_integer(native_report, field) is None:
            errors.append(prefix + field + "_missing")
    for field in (
        "resourceResponseEnvelopeReached",
        "resourceAllocationEnvelopeReached",
    ):
        if _scenario_boolean(native_report, field) is None:
            errors.append(prefix + field + "_missing")
    if _scenario_boolean(native_report, "scenarioReportComplete") is not True:
        errors.append(prefix + "scenario_incomplete")
    if _scenario_boolean(native_report, "resourceAdmissionComplete") is not True:
        errors.append(prefix + "admission_incomplete")
    if _scenario_boolean(native_report, "resourceAdmissionReadOnly") is not True:
        errors.append(prefix + "read_only_contract_missing")
    if _scenario_integer(native_report, "resourceAdmissionRepetitionCount") != RESOURCE_BOUNDARY_REPETITIONS:
        errors.append(prefix + "repetition_count_mismatch")
    expected_case_count = len(RESOURCE_BOUNDARY_CASES) * RESOURCE_BOUNDARY_REPETITIONS
    if _scenario_integer(native_report, "resourceAdmissionCaseCount") != expected_case_count:
        errors.append(prefix + "case_count_mismatch")
    if _scenario_boolean(native_report, "resourceAdmissionExecutorReuse") is not True:
        errors.append(prefix + "executor_reuse_not_confirmed")
    for repetition in range(1, RESOURCE_BOUNDARY_REPETITIONS + 1):
        for case, (dimension, outcome, expect_success) in RESOURCE_BOUNDARY_CASES.items():
            report_case = f"{case}Rep{repetition}"
            if native_report.get(f"resourceCase{report_case}Dimension") != dimension:
                errors.append(prefix + f"{report_case}_dimension_mismatch")
            if native_report.get(f"resourceCase{report_case}Outcome") != outcome:
                errors.append(prefix + f"{report_case}_outcome_mismatch")
            if _scenario_boolean(native_report, f"resourceCase{report_case}Valid") is not True:
                errors.append(prefix + f"{report_case}_not_validated")
            estimate_matches = _scenario_boolean(
                native_report, f"resourceCase{report_case}EstimateMatches"
            )
            if expect_success and estimate_matches is not True:
                errors.append(prefix + f"{report_case}_estimate_evidence_mismatch")
            expected_limiting_dimension = "none" if expect_success else dimension
            if native_report.get(
                f"resourceCase{report_case}ActualLimitingDimension"
            ) != expected_limiting_dimension:
                errors.append(prefix + f"{report_case}_limiting_dimension_mismatch")
            if _scenario_boolean(
                native_report, f"resourceCase{report_case}NoPartialResponse"
            ) is not (not expect_success):
                errors.append(prefix + f"{report_case}_partial_response_contract_mismatch")
            measured_response = _scenario_integer(
                native_report,
                f"resourceCase{report_case}MeasuredResponseEstimateBytes",
            )
            measured_allocation = _scenario_integer(
                native_report,
                f"resourceCase{report_case}MeasuredAllocationEstimateBytes",
            )
            if measured_response is None or measured_allocation is None:
                errors.append(prefix + f"{report_case}_measured_estimate_missing")
            elif not expect_success:
                case_limit = _scenario_integer(
                    native_report, f"resourceCase{report_case}Limit"
                )
                if dimension == "response":
                    allocation_cap = _scenario_integer(
                        native_report, "resourceAccountedAllocationLimitBytes"
                    )
                    if (
                        case_limit is None
                        or allocation_cap is None
                        or measured_response <= case_limit
                        or measured_allocation > allocation_cap
                    ):
                        errors.append(prefix + f"{report_case}_response_limit_not_proven")
                else:
                    response_cap = _scenario_integer(
                        native_report, "resourceResponseLimitBytes"
                    )
                    if (
                        case_limit is None
                        or response_cap is None
                        or measured_allocation <= case_limit
                        or measured_response > response_cap
                    ):
                        errors.append(prefix + f"{report_case}_allocation_limit_not_proven")
            result_bytes = native_report.get(f"resourceCase{report_case}ResultJsonBytes")
            response_bytes = native_report.get(f"resourceCase{report_case}ResponseBodyBytes")
            frame_bytes = native_report.get(f"resourceCase{report_case}ResponseFrameBytes")
            if expect_success:
                if _scenario_integer(native_report, f"resourceCase{report_case}ResultJsonBytes") is None:
                    errors.append(prefix + f"{report_case}_result_size_missing")
                if _scenario_integer(native_report, f"resourceCase{report_case}ResponseBodyBytes") is None:
                    errors.append(prefix + f"{report_case}_response_size_missing")
                if _scenario_integer(native_report, f"resourceCase{report_case}ResponseFrameBytes") is None:
                    errors.append(prefix + f"{report_case}_frame_size_missing")
            elif (result_bytes, response_bytes, frame_bytes) != (
                "unavailable",
                "unavailable",
                "unavailable",
            ):
                errors.append(prefix + f"{report_case}_partial_result_present")
    for field in (
        "baselineMembershipResultJsonBytes",
        "resourceEstimateResponseBytes",
        "resourceEstimateAccountedAllocationBytes",
    ):
        if _scenario_integer(native_report, field) is None:
            errors.append(prefix + field + "_missing")
    return errors


def _validate_history_wal_report(
    native_report: object, sample_number: int
) -> list[str]:
    """Validate WAL evidence without mixing its two timing origins."""
    prefix = f"sample_{sample_number}_history_wal_"
    if not isinstance(native_report, dict):
        return [prefix + "native_report_missing"]
    errors: list[str] = []
    if native_report.get("scenarioType") != "retained_history_wal_snapshot":
        errors.append(prefix + "scenario_identity_mismatch")
    for field in (
        "scenarioReportComplete",
        "historyOperationComplete",
        "historyReaderScopeClosedBeforeCheckpoint",
        "historySnapshotOwnedDuringHook",
        "historySnapshotReleasedBeforeCheckpoint",
        "snapshotProbeRestorationVerified",
        "walGrowthObserved",
        "walCheckpointInterferenceObserved",
        "walCheckpointProgressAfterRelease",
    ):
        if _scenario_boolean(native_report, field) is not True:
            errors.append(prefix + field + "_not_confirmed")
    if native_report.get("historySnapshotOwner") != "operation_scoped_read_only_transaction":
        errors.append(prefix + "snapshot_owner_mismatch")
    if _scenario_integer(native_report, "snapshotProbeWriteCount") != 3:
        errors.append(prefix + "write_count_mismatch")
    if native_report.get("snapshotProbeWriteApi") != "Runtime::update_appearance_settings":
        errors.append(prefix + "write_api_mismatch")
    if _scenario_integer(native_report, "snapshotProbeWritesRequired") != 3:
        errors.append(prefix + "write_requirement_mismatch")
    if _scenario_boolean(native_report, "snapshotProbeWriteTimingComplete") is not True:
        errors.append(prefix + "write_timing_incomplete")
    if _scenario_integer(native_report, "snapshotHookWorkDurationNs") is None:
        errors.append(prefix + "snapshot_work_timing_missing")
    if _scenario_integer(native_report, "snapshotProbeArtificialCoordinationDelayNs") != 0:
        errors.append(prefix + "artificial_coordination_delay_unexpected")
    timing_rows = native_report.get("snapshotProbeWriteTimingRows")
    parsed_rows: list[list[str]] = []
    if isinstance(timing_rows, str):
        parsed_rows = [row.split(",") for row in timing_rows.split(";")]
    if len(parsed_rows) != 3:
        errors.append(prefix + "write_timing_row_count_mismatch")
    # API timestamps share one clock across rows; worker timestamps do not.
    previous_api_verification_terminal_ns: int | None = None
    for index, fields in enumerate(parsed_rows, start=1):
        if len(fields) != 14:
            errors.append(prefix + f"write_timing_row_{index}_malformed")
            continue
        numeric_fields = fields[:10]
        if any(
            not field.isascii() or not field.isdigit() or len(field) > 20
            for field in numeric_fields
        ):
            errors.append(prefix + f"write_timing_row_{index}_malformed")
            continue
        values = [int(field) for field in numeric_fields]
        api_times = values[:4]
        work_times = values[5:10]
        missing_boundary = (1 << 64) - 1
        if any(value == missing_boundary for value in api_times + work_times):
            errors.append(prefix + f"write_timing_row_{index}_missing_boundary")
            continue
        if (
            any(value <= 0 or value > missing_boundary for value in api_times + work_times)
            or not api_times[0] <= api_times[1] <= api_times[2] <= api_times[3]
            or not work_times[0] <= work_times[1] <= work_times[2] <= work_times[3] <= work_times[4]
            or (
                previous_api_verification_terminal_ns is not None
                and api_times[0] < previous_api_verification_terminal_ns
            )
            or values[4] != 0
            or work_times[1] - work_times[0] > 250_000_000
            or fields[10] != "true"
            or fields[11] != "true"
            or fields[12] != "-1"
            or fields[13] != "true"
        ):
            errors.append(prefix + f"write_timing_row_{index}_invalid")
        else:
            previous_api_verification_terminal_ns = api_times[3]
    for checkpoint in (
        "walBeforeSnapshot",
        "walWhileSnapshotHeld",
        "walWhileSnapshotHeldAfterRestore",
        "walAfterSnapshotRelease",
    ):
        for suffix in ("Available",):
            if _scenario_boolean(native_report, checkpoint + suffix) is not True:
                errors.append(prefix + checkpoint + "_unavailable")
        for suffix in ("Busy", "LogFrames", "CheckpointedFrames", "WalFileBytes"):
            if _scenario_integer(native_report, checkpoint + suffix) is None:
                errors.append(prefix + checkpoint + "_" + suffix + "_missing")
    return errors


def _validate_history_deadline_report(
    native_report: object, sample_number: int
) -> list[str]:
    """Keep the artificial snapshot hold distinct from natural history timing."""
    prefix = f"sample_{sample_number}_history_deadline_"
    if not isinstance(native_report, dict):
        return [prefix + "native_report_missing"]
    errors: list[str] = []
    if native_report.get("scenarioType") != "retained_history_deadline":
        errors.append(prefix + "scenario_identity_mismatch")
    if _scenario_boolean(native_report, "scenarioReportComplete") is not True:
        errors.append(prefix + "scenario_incomplete")
    if native_report.get("snapshotDeadlineOutcome") != "ObserverTimedOut":
        errors.append(prefix + "typed_timeout_missing")
    if _scenario_integer(native_report, "snapshotDeadlineMs") != 2_000:
        errors.append(prefix + "deadline_mismatch")
    elapsed_ns = _scenario_integer(native_report, "snapshotDeadlineElapsedNs")
    if elapsed_ns is None or not 1_000_000_000 <= elapsed_ns <= 5_000_000_000:
        errors.append(prefix + "deadline_observation_out_of_bounds")
    if _scenario_boolean(native_report, "snapshotDeadlineArtificialWait") is not True:
        errors.append(prefix + "artificial_wait_not_identified")
    if _scenario_boolean(native_report, "snapshotReleasedBeforeReturn") is not True:
        errors.append(prefix + "snapshot_release_not_confirmed")
    if _scenario_boolean(native_report, "ordinaryExecutorReuse") is not True:
        errors.append(prefix + "ordinary_executor_reuse_not_confirmed")
    cleanup_times = {
        field: _scenario_integer(native_report, field)
        for field in (
            "snapshotReleasedNs",
            "interruptRetiredNs",
            "operationTerminatedNs",
        )
    }
    if any(value is None or value <= 0 for value in cleanup_times.values()):
        errors.append(prefix + "cleanup_timing_missing")
    elif not (
        cleanup_times["snapshotReleasedNs"] <= cleanup_times["operationTerminatedNs"]
        and cleanup_times["interruptRetiredNs"] <= cleanup_times["operationTerminatedNs"]
    ):
        errors.append(prefix + "cleanup_timing_order_invalid")
    return errors


def _scenario_integer(report: dict[str, Any], field: str) -> int | None:
    value = report.get(field)
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def _scenario_boolean(report: dict[str, Any], field: str) -> bool | None:
    value = report.get(field)
    if value is True or value == "true":
        return True
    if value is False or value == "false":
        return False
    return None


def _validate_ordinary_measurement_report(
    native_report: object, operation: str, sample_number: int
) -> list[str]:
    """Validate Runtime API, verification, executor, and observer-overlap timings."""
    prefix = f"sample_{sample_number}_ordinary_"
    if not isinstance(native_report, dict):
        return [prefix + "native_report_missing"]
    api, is_write, requires_overlap = ORDINARY_MEASUREMENT_REPORTS[operation]
    errors: list[str] = []
    if native_report.get("ordinaryApi") != api:
        errors.append(prefix + "api_identity_mismatch")
    if _scenario_boolean(native_report, "ordinaryReportComplete") is not True:
        errors.append(prefix + "scenario_incomplete")
    if _scenario_boolean(native_report, "ordinaryRestorationVerified") is not True:
        errors.append(prefix + "restoration_not_verified")
    if _scenario_boolean(native_report, "ordinaryOverlapRequired") is not requires_overlap:
        errors.append(prefix + "overlap_mode_mismatch")
    if _scenario_boolean(native_report, "ordinaryTimingComplete") is not True:
        errors.append(prefix + "timing_report_incomplete")
    timing_schema_version = _scenario_integer(
        native_report, "ordinaryTimingSchemaVersion"
    )
    if timing_schema_version not in {3, 4}:
        errors.append(prefix + "timing_schema_version_mismatch")

    for field, expected_value in (
        ("ordinaryRequestedSamples", 2_000),
        ("ordinaryObservationCount", 2_000),
        ("ordinarySuccessfulSamples", 2_000),
        ("ordinaryCommittedChangeCount", 2_000 if is_write else 0),
        ("ordinaryOverlapCount", 2_000 if requires_overlap else 0),
    ):
        if _scenario_integer(native_report, field) != expected_value:
            errors.append(prefix + field + "_mismatch")

    rows_value = native_report.get("ordinaryTimingRows")
    if not isinstance(rows_value, str):
        return errors + [prefix + "timing_rows_missing"]
    rows = rows_value.split(";") if rows_value else []
    if len(rows) != 2_000:
        errors.append(prefix + "timing_row_count_mismatch")
    max_queue_wait_ns = 0
    coordination_wait_total_ns = 0
    coordination_wait_max_ns = 0
    observed_overlap_count = 0
    timing_overlap_rows: list[tuple[int, int, int, bool]] = []
    for index, row in enumerate(rows):
        fields = row.split(",")
        if len(fields) != 14:
            errors.append(prefix + f"timing_row_{index + 1}_malformed")
            continue
        try:
            (
                api_start_ns,
                api_terminal_ns,
                verification_start_ns,
                verification_terminal_ns,
                coordination_wait_ns,
                submitted,
                admitted,
                worker_start,
                worker_end,
                executor_api_end,
            ) = (int(value) for value in fields[:10])
        except ValueError:
            errors.append(prefix + f"timing_row_{index + 1}_malformed")
            continue
        try:
            observer_attempt_index = int(fields[12])
        except ValueError:
            errors.append(prefix + f"timing_row_{index + 1}_malformed")
            continue
        if min(
            api_start_ns,
            api_terminal_ns,
            verification_start_ns,
            verification_terminal_ns,
            coordination_wait_ns,
            submitted,
            admitted,
            worker_start,
            worker_end,
            executor_api_end,
        ) < 0:
            errors.append(prefix + f"timing_row_{index + 1}_invalid_time")
            continue
        if max(
            submitted, admitted, worker_start, worker_end, executor_api_end
        ) >= (1 << 64) - 1:
            errors.append(prefix + f"timing_row_{index + 1}_missing_executor_boundary")
        if not (
            api_start_ns <= api_terminal_ns <= verification_start_ns
            <= verification_terminal_ns
            and submitted <= admitted <= worker_start <= worker_end <= executor_api_end
        ):
            errors.append(prefix + f"timing_row_{index + 1}_non_monotonic")
        else:
            max_queue_wait_ns = max(max_queue_wait_ns, admitted - submitted)
        coordination_wait_total_ns += coordination_wait_ns
        coordination_wait_max_ns = max(
            coordination_wait_max_ns, coordination_wait_ns
        )
        if fields[10] != "true":
            errors.append(prefix + f"timing_row_{index + 1}_ordinary_failure")
        if fields[11] != "true":
            errors.append(prefix + f"timing_row_{index + 1}_ordinary_result_unverified")
        overlap = fields[13] == "true"
        if fields[13] not in {"true", "false"}:
            errors.append(prefix + f"timing_row_{index + 1}_overlap_flag_invalid")
        if overlap:
            observed_overlap_count += 1
        timing_overlap_rows.append(
            (api_start_ns, api_terminal_ns, observer_attempt_index, overlap)
        )
        if overlap is not requires_overlap:
            errors.append(prefix + f"timing_row_{index + 1}_overlap_mismatch")
    if max_queue_wait_ns > 250_000_000:
        errors.append(prefix + "admission_wait_exceeds_250ms")
    if _scenario_integer(native_report, "ordinaryCoordinationWaitTotalNs") != coordination_wait_total_ns:
        errors.append(prefix + "coordination_wait_total_mismatch")
    if _scenario_integer(native_report, "ordinaryCoordinationWaitMaxNs") != coordination_wait_max_ns:
        errors.append(prefix + "coordination_wait_max_mismatch")

    observer_successes = _scenario_integer(native_report, "ordinaryObserverSuccessfulCount")
    observer_failures = _scenario_integer(native_report, "ordinaryObserverFailureCount")
    observer_attempts = _scenario_integer(native_report, "ordinaryObserverAttemptCount")
    intervals_value = native_report.get("ordinaryObserverIntervals")
    intervals = intervals_value.split(";") if isinstance(intervals_value, str) and intervals_value else []
    attempt_intervals_value = native_report.get("ordinaryObserverAttemptIntervals")
    if not isinstance(attempt_intervals_value, str):
        errors.append(prefix + "observer_attempt_identity_missing")
        attempt_intervals: list[tuple[str, int, int, bool]] = []
    else:
        attempt_intervals = []
        seen_attempt_ids: set[str] = set()
        previous_attempt_start = -1
        for index, attempt_interval in enumerate(
            attempt_intervals_value.split(";") if attempt_intervals_value else []
        ):
            fields = attempt_interval.split(",")
            expected_field_count = 4 if timing_schema_version == 3 else 8
            if len(fields) != expected_field_count:
                errors.append(prefix + f"observer_attempt_interval_{index + 1}_malformed")
                continue
            attempt_id, start_text, terminal_text, success_text = fields[:4]
            try:
                start_ns = int(start_text)
                terminal_ns = int(terminal_text)
            except ValueError:
                errors.append(prefix + f"observer_attempt_interval_{index + 1}_malformed")
                continue
            if (
                re.fullmatch(r"[A-Za-z0-9-]{1,64}", attempt_id) is None
                or attempt_id in seen_attempt_ids
            ):
                errors.append(prefix + f"observer_attempt_interval_{index + 1}_identity_invalid")
            if (
                start_ns <= 0
                or terminal_ns < start_ns
                or start_ns < previous_attempt_start
                or success_text not in {"true", "false"}
            ):
                errors.append(prefix + f"observer_attempt_interval_{index + 1}_invalid")
            if timing_schema_version == 3 and success_text == "false":
                errors.append(
                    prefix
                    + f"observer_attempt_interval_{index + 1}_failure_untyped"
                )
            elif timing_schema_version == 4:
                failure_kind, failure_code, failure_stage, runtime_trace_id = fields[4:]
                trace_id_valid = re.fullmatch(r"[0-9a-f]{32}", runtime_trace_id) is not None
                if success_text == "true":
                    if (
                        (failure_kind, failure_code, failure_stage) != ("none", "none", "none")
                        or not trace_id_valid
                    ):
                        errors.append(
                            prefix
                            + f"observer_attempt_{index + 1}_failure_invalid"
                        )
                elif failure_kind == "query":
                    valid_codes = {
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
                    valid_stages = {"Validate", "Read", "Assemble", "Serialize", "Cancel"}
                    if (
                        failure_code not in valid_codes
                        or failure_stage not in valid_stages
                        or not trace_id_valid
                    ):
                        errors.append(
                            prefix
                            + f"observer_attempt_{index + 1}_failure_invalid"
                        )
                    else:
                        errors.append(
                            prefix
                            + f"observer_attempt_{index + 1}_failure_query_"
                            + f"{failure_code}_{failure_stage}"
                        )
                elif failure_kind == "admission":
                    admission_failures = {
                        "runtime_operation_admission_failed": runtime_trace_id == "none",
                        "scenario_cancelled_or_attempt_not_retired": trace_id_valid,
                    }
                    if (
                        failure_code not in admission_failures
                        or failure_stage != "Admission"
                        or not admission_failures.get(failure_code, False)
                    ):
                        errors.append(
                            prefix
                            + f"observer_attempt_interval_{index + 1}_failure_invalid"
                        )
                    else:
                        errors.append(
                            prefix
                            + f"observer_attempt_{index + 1}_failure_admission_"
                            + f"{failure_code}_{failure_stage}"
                        )
                else:
                    errors.append(
                        prefix
                        + f"observer_attempt_{index + 1}_failure_invalid"
                    )
            seen_attempt_ids.add(attempt_id)
            previous_attempt_start = start_ns
            attempt_intervals.append(
                (attempt_id, start_ns, terminal_ns, success_text == "true")
            )
    successful_attempt_count = sum(
        succeeded for _, _, _, succeeded in attempt_intervals
    )
    failed_attempt_count = len(attempt_intervals) - successful_attempt_count
    if observer_successes != successful_attempt_count:
        errors.append(prefix + "observer_attempt_success_count_mismatch")
    if observer_failures != failed_attempt_count:
        errors.append(prefix + "observer_attempt_failure_count_mismatch")
    if requires_overlap:
        if not attempt_intervals and isinstance(attempt_intervals_value, str):
            errors.append(prefix + "observer_attempt_identity_missing")
        if not observer_successes or observer_successes < 1:
            errors.append(prefix + "observer_completion_missing")
        if observer_failures != 0 or _scenario_boolean(
            native_report, "ordinaryObserverIntervalOverflow"
        ) is not False:
            errors.append(prefix + "observer_interval_evidence_incomplete")
        if observer_attempts != len(intervals) or len(intervals) < 1:
            errors.append(prefix + "observer_interval_count_mismatch")
        if observer_attempts != len(attempt_intervals) or len(attempt_intervals) < 1:
            errors.append(prefix + "observer_attempt_interval_count_mismatch")
        if observed_overlap_count != 2_000:
            errors.append(prefix + "verified_overlap_incomplete")
        previous_start = -1
        for index, interval in enumerate(intervals):
            try:
                start_ns, terminal_ns = (int(value) for value in interval.split(","))
            except ValueError:
                errors.append(prefix + f"observer_interval_{index + 1}_malformed")
                continue
            if start_ns <= 0 or terminal_ns < start_ns or start_ns < previous_start:
                errors.append(prefix + f"observer_interval_{index + 1}_invalid")
            previous_start = start_ns
        if len(intervals) == len(attempt_intervals):
            try:
                parsed_intervals = [
                    tuple(int(value) for value in interval.split(","))
                    for interval in intervals
                ]
            except ValueError:
                parsed_intervals = []
            attempt_times = [(start, terminal) for _, start, terminal, _ in attempt_intervals]
            if parsed_intervals != attempt_times:
                errors.append(prefix + "observer_attempt_interval_time_mismatch")
        for index, (
            sample_start,
            sample_terminal,
            reported_attempt_index,
            reported_overlap,
        ) in enumerate(timing_overlap_rows):
            overlapping_attempts = [
                attempt_index
                for attempt_index, (_, observer_start, observer_terminal, _) in enumerate(
                    attempt_intervals
                )
                if sample_start < observer_terminal
                and sample_terminal > observer_start
            ]
            successful_overlaps = [
                attempt_index
                for attempt_index in overlapping_attempts
                if attempt_intervals[attempt_index][3]
            ]
            expected_attempt_index = (
                successful_overlaps[0]
                if successful_overlaps
                else overlapping_attempts[0]
                if overlapping_attempts
                else -1
            )
            expected_overlap = bool(successful_overlaps)
            if reported_attempt_index != expected_attempt_index:
                errors.append(
                    prefix + f"timing_row_{index + 1}_attempt_identity_mismatch"
                )
            if reported_overlap != expected_overlap:
                errors.append(
                    prefix + f"timing_row_{index + 1}_overlap_interval_mismatch"
                )
                break
    elif (
        observer_attempts != 0
        or observer_successes != 0
        or observer_failures != 0
        or _scenario_boolean(native_report, "ordinaryObserverIntervalOverflow") is not False
        or intervals
        or attempt_intervals_value != ""
    ):
        errors.append(prefix + "baseline_contains_observer_load")
    elif any(attempt_index != -1 for _, _, attempt_index, _ in timing_overlap_rows):
        errors.append(prefix + "baseline_contains_observer_attempt_identity")
    return errors


def validate_sample_records(
    rows: list[object], expected: SampleExpectation
) -> list[str]:
    """Check record count, per-sample identity, methodology, and terminal evidence."""
    errors: list[str] = []
    if len(rows) != expected.sample_count:
        errors.append("unexpected_sample_count")
    if expected.sample_sequence and len(expected.sample_sequence) != expected.sample_count:
        errors.append("sample_sequence_count_mismatch")

    process_ids: list[str] = []
    run_ids: list[str] = []
    fixture_fingerprints: list[str] = []
    cancellation_milestones = (
        "operationStartedNs",
        "cancelInitiatedNs",
        "operationTerminatedNs",
        "snapshotReleasedNs",
        "interruptRetiredNs",
        "ordinaryExecutorReuseNs",
    )
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            errors.append(f"sample_{index + 1}_not_object")
            continue
        record_expectation = (
            expected.sample_sequence[index]
            if index < len(expected.sample_sequence)
            else None
        )
        expected_fields = {
            "profileId": expected.profile_id,
            "operation": (
                record_expectation.operation
                if record_expectation is not None
                else expected.operation
            ),
            "sampleMode": expected.sample_mode,
            "sampleIndex": index + 1,
            "terminalStatus": (
                record_expectation.terminal_status
                if record_expectation is not None
                else expected.terminal_status
            ),
            "fixtureMethodology": expected.fixture_methodology,
            "cacheState": expected.cache_state,
        }
        for field, value in expected_fields.items():
            if value is not None and row.get(field) != value:
                errors.append(f"sample_{index + 1}_{field}_mismatch")
        if (
            record_expectation is not None
            and record_expectation.native_request_budget_ms is not None
        ):
            native_outcome = row.get("nativeOutcome")
            if (
                not isinstance(native_outcome, dict)
                or native_outcome.get("kind") != "native_request_timeout"
                or native_outcome.get("failureCode") != "TimedOut"
                or native_outcome.get("configuredDeadlineMs")
                != record_expectation.native_request_budget_ms
            ):
                errors.append(f"sample_{index + 1}_native_request_budget_mismatch")
        if row.get("valid") is not True:
            errors.append(f"sample_{index + 1}_invalid")
        if row.get("invalidationReasons") != []:
            errors.append(f"sample_{index + 1}_invalidation_reasons_present")
        if expected.fixture_methodology is not None:
            fixture_fingerprint = row.get("fixtureManifestSha256")
            if not isinstance(fixture_fingerprint, str) or not re.fullmatch(
                r"[0-9a-f]{64}", fixture_fingerprint
            ):
                errors.append(f"sample_{index + 1}_fixture_manifest_hash_invalid")
            else:
                fixture_fingerprints.append(fixture_fingerprint)

        process_id = row.get("processInstanceId")
        if not isinstance(process_id, str) or not process_id:
            errors.append(f"sample_{index + 1}_process_instance_missing")
        else:
            process_ids.append(process_id)
        run_id = row.get("runId")
        if not isinstance(run_id, str) or not run_id:
            errors.append(f"sample_{index + 1}_run_id_missing")
        else:
            run_ids.append(run_id)

        sample_operation = expected_fields["operation"]
        if isinstance(sample_operation, str) and sample_operation in ORDINARY_MEASUREMENT_REPORTS:
            errors.extend(
                _validate_ordinary_measurement_report(
                    row.get("nativeReport"), sample_operation, index + 1
                )
            )
        elif sample_operation == "ResourceAdmissionBoundaries":
            errors.extend(
                _validate_resource_boundary_report(row.get("nativeReport"), index + 1)
            )
        elif sample_operation == "RetainedHistoryWalProbe":
            errors.extend(_validate_history_wal_report(row.get("nativeReport"), index + 1))
        elif sample_operation == "RetainedHistoryDeadlineProbe":
            errors.extend(
                _validate_history_deadline_report(row.get("nativeReport"), index + 1)
            )

        requires_cancellation = expected.require_cancellation_milestones or (
            record_expectation is not None
            and record_expectation.require_cancellation_milestones
        )
        if (
            record_expectation is not None
            and record_expectation.periodic_pss_sampling_enabled is not None
        ):
            harness = row.get("harness")
            if (
                not isinstance(harness, dict)
                or harness.get("periodicPssSamplingEnabled")
                is not record_expectation.periodic_pss_sampling_enabled
            ):
                errors.append(
                    f"sample_{index + 1}_periodic_pss_sampling_mode_mismatch"
                )
        if requires_cancellation:
            native_report = row.get("nativeReport")
            if not isinstance(native_report, dict):
                errors.append("cancellation_native_report_missing")
                continue
            for field in cancellation_milestones:
                value = native_report.get(field)
                if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                    errors.append(f"cancellation_milestone_missing:{field}")
            if native_report.get("cancellationComplete") is not True:
                errors.append("cancellation_completion_not_confirmed")
            if native_report.get("ordinaryExecutorReuse") is not True:
                errors.append("ordinary_executor_reuse_not_confirmed")
            snapshot_held_cancellation = (
                record_expectation is not None
                and record_expectation.snapshot_held_cancellation
            )
            if snapshot_held_cancellation and _scenario_boolean(
                native_report, "snapshotHeldDuringCancellation"
            ) is not True:
                errors.append("snapshot_held_cancellation_not_confirmed")
            if snapshot_held_cancellation:
                if native_report.get("snapshotCancellationScope") != (
                    "inside_retained_history_read_transaction"
                ):
                    errors.append("snapshot_cancel_scope_mismatch")
                if native_report.get("snapshotOwner") != (
                    "operation_scoped_read_only_connection"
                ):
                    errors.append("snapshot_cancel_owner_mismatch")
                for field in (
                    "snapshotOwnershipVerified",
                    "snapshotReleaseAfterCancellation",
                    "scenarioReportComplete",
                    "snapshotCancelCleanupComplete",
                    "snapshotReleasedBeforeReturn",
                ):
                    if _scenario_boolean(native_report, field) is not True:
                        errors.append(f"snapshot_cancel_cleanup_not_confirmed:{field}")
            milestone_values = {
                name: native_report.get(name) for name in cancellation_milestones
            }
            if all(type(value) is int and value > 0 for value in milestone_values.values()):
                phase = native_report.get("cancelPhase")
                snapshot_order_is_valid = (
                    phase == 1
                    and milestone_values["cancelInitiatedNs"]
                    <= milestone_values["snapshotReleasedNs"]
                ) or (
                    phase in (2, 3)
                    and (
                        milestone_values["cancelInitiatedNs"]
                        <= milestone_values["snapshotReleasedNs"]
                        if snapshot_held_cancellation
                        else milestone_values["snapshotReleasedNs"]
                        <= milestone_values["cancelInitiatedNs"]
                    )
                )
                if not (
                    milestone_values["operationStartedNs"]
                    <= milestone_values["cancelInitiatedNs"]
                    and milestone_values["operationStartedNs"]
                    <= milestone_values["snapshotReleasedNs"]
                    and snapshot_order_is_valid
                    and milestone_values["cancelInitiatedNs"]
                    <= milestone_values["interruptRetiredNs"]
                    and milestone_values["snapshotReleasedNs"]
                    <= milestone_values["operationTerminatedNs"]
                    and milestone_values["interruptRetiredNs"]
                    <= milestone_values["operationTerminatedNs"]
                ):
                    errors.append("cancellation_milestone_order_invalid")
        if record_expectation is not None and record_expectation.cancel_phase is not None:
            native_report = row.get("nativeReport")
            if (
                not isinstance(native_report, dict)
                or native_report.get("cancelPhase") != record_expectation.cancel_phase
                or native_report.get("cancellationPhase") != record_expectation.cancel_phase
            ):
                errors.append(f"sample_{index + 1}_cancellation_phase_mismatch")

    if len(run_ids) != len(rows) or len(set(run_ids)) != 1:
        errors.append("run_id_not_consistent")
    if len(fixture_fingerprints) == len(rows) and len(set(fixture_fingerprints)) != 1:
        errors.append("fixture_manifest_changed_during_run_set")
    if expected.sample_mode == "warm" and len(process_ids) == len(rows):
        if len(set(process_ids)) != 1:
            errors.append("warm_samples_changed_process_instance")
    elif expected.sample_mode in {"fresh", "teardown"} and len(process_ids) == len(rows):
        if len(set(process_ids)) != len(rows):
            errors.append("isolated_samples_reused_process_instance")
    return sorted(set(errors))


def _validate_new_samples(
    adb_args: list[str],
    new_names: set[str],
    output_dir: Path,
    expected: SampleExpectation | None = None,
) -> list[dict[str, object]]:
    """Extract sample files and verify their rows against the invocation contract."""
    if not new_names:
        return []
    if expected is None:
        expected = SampleExpectation(
            profile_id="correctness-anchor",
            operation=None,
            sample_mode=None,
            sample_count=1,
            terminal_status=None,
        )
    sample_dir = output_dir / "instrumentation-files"
    sample_dir.mkdir(exist_ok=True)
    validations: list[dict[str, object]] = []
    extraction_log = output_dir / "sample-extraction.txt"
    for name in sorted(new_names):
        sample = sample_dir / name
        item: dict[str, object] = {"file": name, "valid": False}
        errors: list[str] = []
        if SAMPLE_NAME.fullmatch(name) is None:
            errors.append("unexpected_sample_filename")
        pull = _run_capture(
            adb_args + ["pull", f"{SAMPLE_DIRECTORY}/{name}", str(sample)],
            timeout=60,
        )
        pull_evidence = _serialize_pull_result(
            pull, sample, output_dir, (adb_args[-1],)
        )
        item["extraction"] = pull_evidence
        extracted = pull.returncode == 0 and sample.is_file()
        try:
            evidence_limits.append_bounded_jsonl_record(
                extraction_log,
                {"file": name, **pull_evidence},
                max_rows=MAX_ADVERTISED_PERFETTO_TRACES,
            )
        except (OSError, evidence_limits.EvidenceLimitError):
            errors.append("sample_extraction_log_limit_exceeded")
        if not extracted:
            item["extractionExitCode"] = pull.returncode
            item["extractionError"] = "sample extraction failed"
            validations.append(item)
            continue

        try:
            item["sampleSha256"] = evidence_limits.sha256_and_matches(sample)[0]
        except evidence_limits.EvidenceLimitError:
            errors.append("sample_file_byte_limit_exceeded")
        report_path = output_dir / f"{name}.report.json"
        report = _run_capture(
            [
                sys.executable,
                str(REPORT_SCRIPT),
                "--input",
                str(sample),
                "--output",
                str(report_path),
            ],
            timeout=30,
        )
        item["reportExitCode"] = report.returncode
        if report.returncode == 0 and report_path.is_file():
            try:
                report_bytes = evidence_limits.read_bounded_bytes(
                    report_path,
                    evidence_limits.MAX_STRUCTURED_JSON_BYTES,
                    "sample report JSON",
                )
                item["reportSha256"] = sha256(report_bytes).hexdigest()
                parsed = json.loads(report_bytes.decode("utf-8"))
            except evidence_limits.EvidenceLimitError:
                errors.append("report_json_byte_limit_exceeded")
                parsed = {}
            except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
                errors.append("sample_report_json_invalid")
                parsed = {}
            rows = parsed.get("samples") if isinstance(parsed, dict) else None
            if (
                not isinstance(parsed, dict)
                or parsed.get("reportSchemaVersion") != REPORT_SCHEMA_VERSION
            ):
                errors.append("unsupported_report_schema")
            if not isinstance(rows, list):
                rows = []
                errors.append("report_samples_missing")
            item["sampleCount"] = len(rows)
            source_rows = []
            source_row_count = 0
            try:
                for _, line in evidence_limits.iter_bounded_jsonl_lines(sample):
                    source_row_count += 1
                    if not line.strip():
                        errors.append("sample_jsonl_blank_row")
                        continue
                    try:
                        source_rows.append(json.loads(line))
                    except (json.JSONDecodeError, ValueError, RecursionError):
                        errors.append("sample_jsonl_invalid_row")
            except evidence_limits.EvidenceLimitError:
                errors.append("sample_jsonl_limit_exceeded")
            except (OSError, UnicodeError, ValueError):
                errors.append("sample_jsonl_unreadable")
            if rows != source_rows:
                errors.append("report_samples_do_not_match_jsonl")
            if source_row_count != len(source_rows):
                errors.append("sample_jsonl_rows_not_fully_parsed")
            if len(rows) != expected.sample_count:
                errors.append("unexpected_sample_count")
            errors.extend(validate_sample_records(rows, expected))

            filename_match = SAMPLE_NAME.fullmatch(name)
            filename_run_id = filename_match.group(1) if filename_match else None
            process_ids: list[str] = []
            run_ids: list[str] = []
            invalid_samples: list[dict[str, object]] = []
            for index, row in enumerate(rows):
                if not isinstance(row, dict):
                    errors.append(f"sample_{index + 1}_not_object")
                    continue
                expected_fields = {
                    "profileId": expected.profile_id,
                    "operation": expected.operation,
                    "sampleMode": expected.sample_mode,
                    "sampleIndex": index + 1,
                    "terminalStatus": expected.terminal_status,
                }
                for field, value in expected_fields.items():
                    if value is not None and row.get(field) != value:
                        errors.append(f"sample_{index + 1}_{field}_mismatch")
                if row.get("valid") is not True:
                    errors.append(f"sample_{index + 1}_invalid")
                    invalid_samples.append(
                        {
                            "sampleIndex": row.get("sampleIndex"),
                            "invalidationReasons": row.get("invalidationReasons"),
                        }
                    )
                elif row.get("invalidationReasons") != []:
                    errors.append(f"sample_{index + 1}_invalidation_reasons_present")
                process_id = row.get("processInstanceId")
                run_id = row.get("runId")
                if not isinstance(process_id, str) or not process_id:
                    errors.append(f"sample_{index + 1}_process_instance_missing")
                else:
                    process_ids.append(process_id)
                if not isinstance(run_id, str) or not run_id:
                    errors.append(f"sample_{index + 1}_run_id_missing")
                else:
                    run_ids.append(run_id)
                    if filename_run_id is not None and run_id != filename_run_id:
                        errors.append(f"sample_{index + 1}_run_id_filename_mismatch")
            if len(run_ids) != len(rows) or len(set(run_ids)) != 1:
                errors.append("run_id_not_consistent")
            if expected.sample_mode == "warm" and len(process_ids) == len(rows):
                if len(set(process_ids)) != 1:
                    errors.append("warm_samples_changed_process_instance")
            elif expected.sample_mode in {"fresh", "teardown"} and len(process_ids) == len(rows):
                if len(set(process_ids)) != len(rows):
                    errors.append("isolated_samples_reused_process_instance")
            if invalid_samples:
                item["invalidSamples"] = invalid_samples
            item["validationErrors"] = sorted(set(errors))
            item["valid"] = not errors
        else:
            item["reportError"] = "sample report validation failed"
            item["validationErrors"] = ["report_parser_failed"]
            report_path.unlink(missing_ok=True)
        validations.append(item)
    return validations


def _configuration_error(args: argparse.Namespace) -> str | None:
    """Reject sample settings outside the closed profiles and configured bounds."""
    if args.profile_id not in PROFILE_IDS:
        return "profile is not in the closed measurement profile set"
    spec = ALL_TEST_METHODS.get(getattr(args, "method", ""))
    if spec is not None and spec.required_profile is not None:
        if args.profile_id != spec.required_profile:
            return "diagnostic method requires its approved fixture profile"
    for attribute, maximum in (
        ("fresh_samples", MAX_FRESH_SAMPLES),
        ("warmed_samples", MAX_WARMED_SAMPLES),
        ("diagnostic_samples", MAX_DIAGNOSTIC_SAMPLES),
    ):
        value = getattr(args, attribute)
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
            return f"{attribute.replace('_', '-')} must be between 0 and {maximum}"
    if getattr(args, "method", "") in {
        "ordinaryReadBaseline",
        "ordinaryReadMembershipOverlap",
        "ordinaryWriteBaseline",
        "ordinaryWriteMembershipOverlap",
        "retainedHistoryWalSnapshotDiagnostic",
        "retainedHistorySnapshotCancellationDiagnostic",
        "retainedHistorySnapshotDeadlineDiagnostic",
        "resourceAdmissionBoundariesDiagnostic",
    } and args.diagnostic_samples != 1:
        return "targeted measurement scenario requires exactly one instrumentation sample"
    try:
        policy = timeout_policy_from_arguments(args)
    except ValueError as error:
        return str(error)
    if (
        isinstance(args.timeout_seconds, bool)
        or not isinstance(args.timeout_seconds, int)
        or not MIN_TIMEOUT_SECONDS <= args.timeout_seconds <= MAX_TIMEOUT_SECONDS
    ):
        return (
            f"timeout-seconds must be between {MIN_TIMEOUT_SECONDS} "
            f"and {MAX_TIMEOUT_SECONDS}"
        )
    if spec is not None:
        try:
            sample_count = expected_sample_count(spec, args)
            if sample_count > MAX_ADVERTISED_PERFETTO_TRACES:
                return (
                    "expected samples exceed the per-invocation Perfetto trace limit "
                    f"({MAX_ADVERTISED_PERFETTO_TRACES})"
                )
            required_timeout = minimum_instrumentation_timeout(
                spec, args.profile_id, sample_count, policy
            )
        except (AttributeError, ValueError) as error:
            return str(error)
        if args.timeout_seconds < required_timeout:
            return (
                f"timeout-seconds is below the calculated instrumentation minimum "
                f"({required_timeout}s) for the bounded setup and sample sequence"
            )
    return None


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run one bounded Observer measurement invocation and retain evidence."
    )
    parser.add_argument("--serial", required=True, help="Exact ADB device serial")
    parser.add_argument("--method", required=True, choices=sorted(ALL_TEST_METHODS))
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--profile-id", choices=sorted(PROFILE_IDS), default="correctness-anchor")
    parser.add_argument("--fresh-samples", type=int, default=1)
    parser.add_argument("--warmed-samples", type=int, default=1)
    parser.add_argument("--diagnostic-samples", type=int, default=1)
    parser.add_argument("--macrobenchmark-preparation-timeout-seconds", type=int, default=900)
    parser.add_argument("--runtime-initialization-timeout-seconds", type=int, default=300)
    parser.add_argument("--fixture-preparation-timeout-seconds", type=int, default=3 * 60 * 60)
    parser.add_argument("--fixture-validation-timeout-seconds", type=int, default=15 * 60)
    parser.add_argument("--permission-confirmation-timeout-seconds", type=int, default=120)
    parser.add_argument("--phase-wait-timeout-seconds", type=int, default=600)
    parser.add_argument("--native-request-budget-seconds", type=int, default=30 * 60)
    parser.add_argument("--terminal-report-margin-seconds", type=int, default=60)
    parser.add_argument("--per-iteration-orchestration-seconds", type=int, default=120)
    parser.add_argument("--lifecycle-phase-gate-timeout-seconds", type=int, default=30 * 60)
    parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=TIMEOUT_SECONDS,
        help=(
            "Instrumentation timeout. If omitted, calculate it from Macrobenchmark preparation, "
            "fixture setup and verification, recorded samples, cancellation recovery, and report publication."
        ),
    )
    parser.add_argument(
        "--require-setup-diagnostics",
        action="store_true",
        help="Require versioned native progress and environment evidence for this invocation.",
    )
    parser.add_argument("--adb", default=_default_adb())
    parser.add_argument("--adb-server-port", type=int)
    parser.add_argument(
        "--allow-emulator",
        action="store_true",
        help="Pass Macrobenchmark's emulator-only error suppression for a local emulator run.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    global _ACTIVE_HOST_DEADLINE_AT, _ACTIVE_PHASE_DEADLINE_AT
    _ACTIVE_HOST_DEADLINE_AT = None
    _ACTIVE_PHASE_DEADLINE_AT = None
    args = argument_parser().parse_args(argv)
    for attribute, default in (
        ("profile_id", "correctness-anchor"),
        ("fresh_samples", 1),
        ("warmed_samples", 1),
        ("diagnostic_samples", 1),
        ("timeout_seconds", TIMEOUT_SECONDS),
    ):
        if not hasattr(args, attribute):
            setattr(args, attribute, default)
    try:
        timeout_policy = timeout_policy_from_arguments(args)
    except ValueError as error:
        print(f"observer measurement smoke: {error}", file=sys.stderr)
        return 2
    if args.timeout_seconds is None and args.method in ALL_TEST_METHODS:
        spec = ALL_TEST_METHODS[args.method]
        try:
            args.timeout_seconds = minimum_instrumentation_timeout(
                spec,
                args.profile_id,
                expected_sample_count(spec, args),
                timeout_policy,
            )
        except ValueError as error:
            print(f"observer measurement smoke: {error}", file=sys.stderr)
            return 2
    if args.serial.startswith("emulator-") != args.allow_emulator:
        print("--allow-emulator must be set only for emulator serials", file=sys.stderr)
        return 2
    config_error = _configuration_error(args)
    if config_error:
        print(f"observer measurement smoke: {config_error}", file=sys.stderr)
        return 2
    try:
        args.output_dir.mkdir(parents=True, exist_ok=False)
    except OSError:
        print("output directory must be new and writable", file=sys.stderr)
        return 2

    host_started_at = time.monotonic()
    adb_args = _base_adb_args(args.adb, args.serial, args.adb_server_port)
    junit_outcome = "NOT_RUN"
    host_exit_code: int | None = None
    timed_out = False
    output_limit_streams: tuple[str, ...] = ()
    process_cleanup_complete = True
    output_text_truncated = False
    stdout = ""
    stderr = ""
    diagnostics: dict[str, object] = {}
    new_names: set[str] | None = None
    trace_extraction: dict[str, object] = {"status": "NOT_RUN", "pulledCount": 0, "traces": []}
    spec = ALL_TEST_METHODS[args.method]
    expected_count = expected_sample_count(spec, args)
    expected = SampleExpectation(
        profile_id=args.profile_id,
        operation=spec.operation,
        sample_mode=spec.sample_mode,
        sample_count=expected_count,
        terminal_status=None if spec.sample_sequence else spec.terminal_status,
        fixture_methodology=FIXTURE_METHODOLOGY,
        cache_state=CACHE_STATE_BY_SAMPLE_MODE[spec.sample_mode],
        require_cancellation_milestones=spec.require_cancellation_milestones,
        sample_sequence=_sample_sequence_for_count(spec, expected_count),
    )
    minimum_instrumentation_seconds = minimum_instrumentation_timeout(
        spec, args.profile_id, expected_count, timeout_policy
    )
    host_deadline_seconds = host_invocation_timeout_seconds(
        args.timeout_seconds, timeout_policy
    )
    _ACTIVE_HOST_DEADLINE_AT = host_started_at + host_deadline_seconds
    _ACTIVE_PHASE_DEADLINE_AT = host_started_at + timeout_policy.host_preflight_seconds
    instrumentation_duration: float | None = None
    initial_target_pids: set[str] = set()
    process_snapshot_evidence: dict[str, object] = {
        "status": "unavailable",
        "available": False,
        "complete": False,
        "reasonCodes": ["process_snapshot_not_captured"],
        "exitCode": None,
        "matchedProcessCount": 0,
    }
    post_run_process_names: dict[str, str] = {}
    post_run_process_snapshot_evidence: dict[str, object] = {
        "status": "unavailable",
        "available": False,
        "complete": False,
        "reasonCodes": ["post_run_process_snapshot_not_captured"],
        "exitCode": None,
        "processCount": 0,
    }
    effective_instrumentation_timeout: int | None = None
    logcat_start_time = "0.000"
    logcat_collector: InvocationLogcatCapture | None = None
    logcat_capture_result: LogcatCaptureResult | None = None
    try:
        before = _sample_names(adb_args)
        evidence_limits.write_bounded_json(
            args.output_dir / "preexisting-sample-files.json",
            sorted(before),
            sort_keys=False,
        )
        dropbox_baseline = {tag: _dropbox_snapshot(adb_args, tag) for tag in DROPBOX_TAGS}
        # Read the counters before obtaining the boundary. Races on either
        # side of the retained dumps can only make this proof incomplete.
        crash_buffer_counts = _crash_buffer_counts(adb_args)
        diagnostic_start = _diagnostic_clock(adb_args)
        logcat_start_time = _logcat_start_time(adb_args)
        initial_target_pids, process_snapshot_evidence = _snapshot_target_pids(
            adb_args
        )
        logcat_collector = InvocationLogcatCapture(
            adb_args,
            args.serial,
            logcat_start_time,
            initial_target_pids,
        )
        logcat_collector.start()
        command = adb_args + [
            "shell",
            "am",
            "instrument",
            "-w",
            "-r",
            "-e",
            "class",
            f"{TEST_CLASS}#{args.method}",
            "-e",
            "profileId",
            args.profile_id,
            "-e",
            "freshSamples",
            str(args.fresh_samples),
            "-e",
            "warmedSamples",
            str(args.warmed_samples),
            "-e",
            "diagnosticSamples",
            str(args.diagnostic_samples),
        ]
        for argument_name, timeout_seconds in (
            ("macrobenchmarkPreparationTimeoutSeconds", timeout_policy.macrobenchmark_preparation_seconds),
            ("runtimeInitializationTimeoutSeconds", timeout_policy.runtime_initialization_seconds),
            ("fixturePreparationTimeoutSeconds", timeout_policy.fixture_preparation_seconds),
            ("fixtureValidationTimeoutSeconds", timeout_policy.fixture_validation_seconds),
            ("permissionConfirmationTimeoutSeconds", timeout_policy.permission_confirmation_seconds),
            ("phaseWaitTimeoutSeconds", timeout_policy.phase_wait_seconds),
            ("nativeRequestBudgetSeconds", timeout_policy.native_request_budget_seconds),
            ("terminalReportMarginSeconds", timeout_policy.terminal_report_margin_seconds),
            ("perIterationOrchestrationSeconds", timeout_policy.per_iteration_orchestration_seconds),
            ("lifecyclePhaseGateTimeoutSeconds", timeout_policy.lifecycle_phase_gate_seconds),
        ):
            command.extend(["-e", argument_name, str(timeout_seconds)])
        if args.allow_emulator:
            command.extend(["-e", "androidx.benchmark.suppressErrors", "EMULATOR"])
        command.append(RUNNER)
        instrumentation_deadline_at = (
            _ACTIVE_HOST_DEADLINE_AT - EVIDENCE_COLLECTION_TIMEOUT_SECONDS
            if _ACTIVE_HOST_DEADLINE_AT is not None
            else time.monotonic() + args.timeout_seconds
        )
        instrumentation_remaining = int(instrumentation_deadline_at - time.monotonic())
        effective_instrumentation_timeout = min(
            args.timeout_seconds,
            instrumentation_remaining,
        )
        if effective_instrumentation_timeout < minimum_instrumentation_seconds:
            raise RuntimeError(
                "preflight consumed the reserved instrumentation or evidence collection budget"
            )
        _ACTIVE_PHASE_DEADLINE_AT = instrumentation_deadline_at
        command_evidence: dict[str, object] = {
            "argv": _sanitize_command(command, args.serial),
            "timeoutSeconds": args.timeout_seconds,
            "effectiveInstrumentationTimeoutSeconds": effective_instrumentation_timeout,
            "minimumInstrumentationTimeoutSeconds": minimum_instrumentation_seconds,
            "hostInvocationDeadlineSeconds": host_deadline_seconds,
            "evidenceCollectionTimeoutSeconds": EVIDENCE_COLLECTION_TIMEOUT_SECONDS,
            "timeoutPolicy": timeout_policy.evidence(),
            "profileId": args.profile_id,
            "operation": spec.operation,
            "sampleMode": spec.sample_mode,
            "expectedSampleCount": expected_count,
            "requireSetupDiagnostics": getattr(args, "require_setup_diagnostics", False),
            "logcatStartMonotonicSeconds": logcat_start_time,
            "crashBufferCountsAtStart": crash_buffer_counts,
            "crashBufferStartEpochMs": diagnostic_start.get("epochMs"),
            "initialTargetProcessCount": process_snapshot_evidence[
                "matchedProcessCount"
            ],
            "processSnapshotStatus": process_snapshot_evidence["status"],
            "logcatCaptureMode": "continuous-invocation-stream",
        }
        command_path = args.output_dir / "command.json"
        evidence_limits.write_bounded_json(
            command_path,
            command_evidence,
            indent=2,
            sort_keys=False,
        )
        instrumentation_started = time.monotonic()
        try:
            process_result = _run_bounded_capture(
                command, effective_instrumentation_timeout
            )
            timed_out = process_result.timed_out
            host_exit_code = None if timed_out else process_result.returncode
            output_limit_streams = process_result.output_limit_streams
            process_cleanup_complete = process_result.cleanup_complete
            stdout = process_result.stdout
            stderr = process_result.stderr
            if not isinstance(stdout, str) or not isinstance(stderr, str):
                raise RuntimeError("instrumentation output was not decoded as text")
        finally:
            instrumentation_duration = round(time.monotonic() - instrumentation_started, 3)
            _ACTIVE_PHASE_DEADLINE_AT = _ACTIVE_HOST_DEADLINE_AT
            try:
                after_instrumentation_logcat = _logcat_start_time(adb_args)
            except (OSError, RuntimeError):
                after_instrumentation_logcat = None
            if logcat_collector is not None:
                # Android can publish instrumentation teardown events after am instrument returns.
                time.sleep(CRASH_EVENT_DRAIN_SECONDS)
                try:
                    logcat_collector.finish_crash_capture()
                finally:
                    logcat_capture_result = logcat_collector.stop()
        command_evidence["instrumentationDurationSeconds"] = instrumentation_duration
        command_evidence["afterInstrumentationMonotonicSeconds"] = after_instrumentation_logcat
        evidence_limits.write_bounded_json(
            command_path,
            command_evidence,
            indent=2,
            sort_keys=False,
        )
        sanitized_stdout = _sanitize_diagnostic_text(
            stdout, (args.serial,), max_bytes=MAX_SUBPROCESS_STDOUT_BYTES
        )
        sanitized_stderr = _sanitize_diagnostic_text(
            stderr, (args.serial,), max_bytes=MAX_SUBPROCESS_STDERR_BYTES
        )
        output_text_truncated = any(
            value.startswith("\n[diagnostic text truncated]\n")
            for value in (sanitized_stdout, sanitized_stderr)
        )
        (args.output_dir / "instrumentation.stdout.txt").write_bytes(
            sanitized_stdout.encode("utf-8")
        )
        (args.output_dir / "instrumentation.stderr.txt").write_bytes(
            sanitized_stderr.encode("utf-8")
        )
        crash_records = {
            tag: _invocation_dropbox(adb_args, tag, dropbox_baseline[tag], diagnostic_start)
            for tag in DROPBOX_TAGS
        }
        crash_buffer_coverage = _crash_buffer_coverage(adb_args, diagnostic_start, crash_buffer_counts)
        trace_extraction = _extract_advertised_perfetto_traces(
            adb_args,
            f"{stdout}\n{stderr}",
            args.output_dir,
            (args.serial,),
        )
        post_run_process_names, post_run_process_snapshot_evidence = (
            _read_process_table(adb_args)
        )
        junit_outcome = classify_junit_output(stdout, stderr, timed_out)
        host_outcome = overall_outcome(junit_outcome, host_exit_code)
        if output_limit_streams:
            host_outcome = "SUBPROCESS_OUTPUT_LIMIT_EXCEEDED"
        elif not process_cleanup_complete:
            host_outcome = "SUBPROCESS_CLEANUP_INCOMPLETE"
        elif output_text_truncated:
            host_outcome = "HOST_OUTPUT_EVIDENCE_TRUNCATED"
        after = _sample_names(adb_args)
        new_names = after - before
        validations = _validate_new_samples(
            adb_args, new_names, args.output_dir, expected
        )
        diagnostics = _capture_diagnostics(
            adb_args,
            args.output_dir,
            args.serial,
            f"{stdout}\n{stderr}",
            logcat_start_time,
            initial_target_pids,
            process_snapshot_evidence,
            post_run_process_names,
            post_run_process_snapshot_evidence,
            logcat_capture_result,
            crash_records,
            crash_buffer_coverage,
            require_setup_diagnostics=getattr(args, "require_setup_diagnostics", False),
        )
        if host_outcome == "PASS" and (
            len(validations) != 1 or validations[0].get("valid") is not True
        ):
            host_outcome = "INVALID_SAMPLE_EVIDENCE"
        host_outcome = apply_fixture_phase_timing_outcome(
            host_outcome, diagnostics.get("fixturePhaseTimingStatus")
        )
        if host_outcome == "PASS" and after_instrumentation_logcat is None:
            host_outcome = "CRASH_OR_ANR_EVIDENCE_FAILED"
        if host_outcome == "PASS" and "crashLogcatEvidence" in diagnostics:
            critical = diagnostics["crashLogcatEvidence"]
            if (
                not critical["complete"] or critical["events"]
                or any(not record["complete"] or record["currentTargetCount"]
                       for record in crash_buffer_coverage.values())
                or any(record["status"] != "clear" for record in crash_records.values())
            ):
                host_outcome = "CRASH_OR_ANR_EVIDENCE_FAILED"
        host_outcome = apply_trace_evidence_outcome(host_outcome, trace_extraction)
        summary = {
            "outcome": host_outcome,
            "junitOutcome": junit_outcome,
            "terminalPublicationStatus": terminal_publication_status(new_names),
            "hostExitCode": host_exit_code,
            "hostTimedOut": timed_out,
            "hostOutputLimitStreams": list(output_limit_streams),
            "hostOutputEvidenceTruncated": output_text_truncated,
            "processCleanupComplete": process_cleanup_complete,
            "testMethod": args.method,
            "profileId": args.profile_id,
            "operation": spec.operation,
            "sampleMode": spec.sample_mode,
            "expectedSampleCount": expected_count,
            "timeoutSeconds": args.timeout_seconds,
            "effectiveInstrumentationTimeoutSeconds": effective_instrumentation_timeout,
            "minimumInstrumentationTimeoutSeconds": minimum_instrumentation_seconds,
            "hostInvocationDeadlineSeconds": host_deadline_seconds,
            "evidenceCollectionTimeoutSeconds": EVIDENCE_COLLECTION_TIMEOUT_SECONDS,
            "timeoutPolicy": timeout_policy.evidence(),
            "instrumentationDurationSeconds": instrumentation_duration,
            "testsRun": 1,
            "newSampleFiles": sorted(new_names),
            "sampleValidation": validations,
            "perfettoTraceExtraction": trace_extraction,
            "diagnosticCapture": diagnostics,
            "evidenceDirectory": ".",
        }
        evidence_limits.write_bounded_json(
            args.output_dir / "result.json",
            summary,
            indent=2,
            sort_keys=True,
        )
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0 if host_outcome == "PASS" else 1
    except (
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
        json.JSONDecodeError,
        evidence_limits.EvidenceLimitError,
    ) as error:
        if logcat_collector is not None and logcat_capture_result is None:
            try:
                logcat_capture_result = logcat_collector.stop()
            except (OSError, RuntimeError, subprocess.SubprocessError):
                logcat_capture_result = None
        safe_error = _safe_harness_error(error, (args.serial,))
        failure_result = {
            "outcome": "HARNESS_ERROR",
            "junitOutcome": junit_outcome,
            "terminalPublicationStatus": terminal_publication_status(new_names),
            "hostExitCode": host_exit_code,
            "hostTimedOut": timed_out,
            "hostOutputLimitStreams": list(output_limit_streams),
            "hostOutputEvidenceTruncated": output_text_truncated,
            "processCleanupComplete": process_cleanup_complete,
            "testMethod": args.method,
            "profileId": args.profile_id,
            "operation": spec.operation,
            "sampleMode": spec.sample_mode,
            "expectedSampleCount": expected_count,
            "timeoutSeconds": args.timeout_seconds,
            "effectiveInstrumentationTimeoutSeconds": effective_instrumentation_timeout,
            "minimumInstrumentationTimeoutSeconds": minimum_instrumentation_seconds,
            "hostInvocationDeadlineSeconds": host_deadline_seconds,
            "evidenceCollectionTimeoutSeconds": EVIDENCE_COLLECTION_TIMEOUT_SECONDS,
            "timeoutPolicy": timeout_policy.evidence(),
            "instrumentationDurationSeconds": instrumentation_duration,
            "testsRun": 1 if junit_outcome != "NOT_RUN" else 0,
            "perfettoTraceExtraction": trace_extraction,
            "logcatCaptureStatus": (
                logcat_capture_result.status
                if logcat_capture_result is not None
                else "unavailable"
            ),
            "logcatCaptureReasonCodes": (
                list(logcat_capture_result.reason_codes)
                if logcat_capture_result is not None
                else ["collector_not_started"]
            ),
            "error": safe_error,
            "diagnosticCapture": diagnostics or {
                "status": "incomplete",
                "lastObservedHarnessState": _last_observed_harness_state(
                    f"{stdout}\n{stderr}", private_values=(args.serial,)
                ),
            },
            "evidenceDirectory": ".",
        }
        try:
            evidence_limits.write_bounded_json(
                args.output_dir / "result.json",
                failure_result,
                indent=2,
                sort_keys=True,
            )
        except OSError:
            pass
        print(f"observer measurement smoke: {safe_error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
