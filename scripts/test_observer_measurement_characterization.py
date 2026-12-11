"""Regression tests for outer observer characterization admission."""

from __future__ import annotations

import hashlib
import io
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import observer_measurement_characterization as admission
import observer_measurement_report as measurement_report
import observer_measurement_smoke as smoke
from scripts.test_observer_measurement_smoke import _fixture_progress_logcat
from scripts.test_observer_ordinary_operation_admission import _ordinary_samples
from scripts.android_qualification.physical import package_inventory


DRIVER_PATH = (
    ROOT
    / "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
    "measurements/candidate-635d0bf7/formal-20261130T065638Z/host-tools/"
    "admission-correction-20261130/characterization-driver-resume-reconnected.py"
)
DRIVER_SPEC = importlib.util.spec_from_file_location("issue76_characterization_driver", DRIVER_PATH)
assert DRIVER_SPEC is not None and DRIVER_SPEC.loader is not None
SESSION_DRIVER = importlib.util.module_from_spec(DRIVER_SPEC)
DRIVER_SPEC.loader.exec_module(SESSION_DRIVER)
PREFLIGHT_DRIVER_PATH = (
    ROOT
    / "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
    "measurements/candidate-635d0bf7/formal-20261130T065638Z/host-tools/"
    "stress-fixture-progress-20261202/characterization-driver-progress-continuation-v7.py"
)
PREFLIGHT_DRIVER_SPEC = importlib.util.spec_from_file_location(
    "issue76_characterization_driver_preflight_v7", PREFLIGHT_DRIVER_PATH
)
assert PREFLIGHT_DRIVER_SPEC is not None and PREFLIGHT_DRIVER_SPEC.loader is not None
PREFLIGHT_DRIVER = importlib.util.module_from_spec(PREFLIGHT_DRIVER_SPEC)
PREFLIGHT_DRIVER_SPEC.loader.exec_module(PREFLIGHT_DRIVER)
CONTINUATION_DRIVER_PATH = (
    ROOT
    / "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
    "measurements/candidate-635d0bf7/formal-20261130T065638Z/host-tools/"
    "stress-fixture-progress-20261202/characterization-driver-progress-continuation-v8.py"
)
CONTINUATION_DRIVER_SPEC = importlib.util.spec_from_file_location(
    "issue76_characterization_driver_continuation_v8", CONTINUATION_DRIVER_PATH
)
assert CONTINUATION_DRIVER_SPEC is not None and CONTINUATION_DRIVER_SPEC.loader is not None
CONTINUATION_DRIVER = importlib.util.module_from_spec(CONTINUATION_DRIVER_SPEC)
CONTINUATION_DRIVER_SPEC.loader.exec_module(CONTINUATION_DRIVER)
PREFLIGHT_PRODUCER_PATH = (
    ROOT
    / "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
    "measurements/candidate-635d0bf7/formal-20261130T065638Z/host-tools/"
    "stress-fixture-progress-20261202/stress-fixture-progress-preflight-v7.py"
)
PREFLIGHT_PRODUCER_SPEC = importlib.util.spec_from_file_location(
    "issue76_stress_preflight_producer_v7", PREFLIGHT_PRODUCER_PATH
)
assert PREFLIGHT_PRODUCER_SPEC is not None and PREFLIGHT_PRODUCER_SPEC.loader is not None
PREFLIGHT_PRODUCER = importlib.util.module_from_spec(PREFLIGHT_PRODUCER_SPEC)
PREFLIGHT_PRODUCER_SPEC.loader.exec_module(PREFLIGHT_PRODUCER)

ACTIVE_DRIVER_PATH = (
    ROOT
    / "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
    "measurements/candidate-635d0bf7/formal-20261130T065638Z/host-tools/"
    "admission-correction-20261130/characterization-driver-crash-attribution-v8.py"
)
ACTIVE_DRIVER_SPEC = importlib.util.spec_from_file_location(
    "issue76_characterization_driver_v8", ACTIVE_DRIVER_PATH
)
assert ACTIVE_DRIVER_SPEC is not None and ACTIVE_DRIVER_SPEC.loader is not None
ACTIVE_DRIVER = importlib.util.module_from_spec(ACTIVE_DRIVER_SPEC)
ACTIVE_DRIVER_SPEC.loader.exec_module(ACTIVE_DRIVER)


def _write_json(path: Path, value: object) -> bytes:
    encoded = (json.dumps(value, sort_keys=True) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(encoded)
    return encoded


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


EXPECTED_CANDIDATE_SOURCE_FINGERPRINT = (
    "635d0bf7dcf7f12bf1d87355484de8f2be6640b72ac9106e6625a1ee7c441478"
)


def _validate_invocation(repo, row, output, host_record, serial, *, expected_candidate=None):
    return admission.validate_invocation(
        repo,
        row,
        output,
        host_record,
        serial,
        expected_candidate_fingerprint=(
            EXPECTED_CANDIDATE_SOURCE_FINGERPRINT
            if expected_candidate is None
            else expected_candidate
        ),
    )


def _rebind_method_fixture(
    output: Path,
    row: dict,
    host_record: dict,
    method: str,
    *,
    profile: str = "stress-proposed",
    sample_count: int = 1,
    sample_counts: dict | None = None,
    native_kind_override: str | None = None,
    native_reason_override: str | None = None,
) -> None:
    """Make the captured invocation exercise another registered method contract."""
    spec = smoke.ALL_TEST_METHODS[method]
    counts = sample_counts or {}
    if spec.sample_sequence_repeat_count_argument:
        count_key = {
            "fresh_samples": "freshSamples",
            "warmed_samples": "warmedSamples",
            "diagnostic_samples": "diagnosticSamples",
        }[spec.sample_sequence_repeat_count_argument]
        if len(spec.sample_sequence) * counts.get(count_key, 0) != sample_count:
            raise ValueError("sample count does not match the planned repetitions")
    sequence = (
        smoke._sample_sequence_for_count(spec, sample_count)
        if spec.sample_sequence
        else tuple(
            smoke.SampleRecordExpectation(
                spec.operation,
                spec.terminal_status,
                require_cancellation_milestones=spec.require_cancellation_milestones,
            )
            for _ in range(sample_count)
        )
    )
    if len(sequence) != sample_count:
        raise ValueError("sample count does not match the registered method sequence")
    source_path = output / "instrumentation-files" / "sample.jsonl"
    source_samples = [
        json.loads(line)
        for line in source_path.read_text().splitlines()
        if line.strip()
    ]
    template = source_samples[0]
    samples = []
    for index, expected in enumerate(sequence, 1):
        sample = deepcopy(template)
        operation = expected.operation
        status = expected.terminal_status
        if operation in {"RuntimeTeardown", "InstrumentationControl"}:
            kind = "not_applicable"
            reason = (
                "runtime_teardown"
                if operation == "RuntimeTeardown"
                else "instrumentation_control"
            )
            native = {"kind": kind, "reason": reason}
        elif status in {"Cancelled", "Cancelled and executor reused"}:
            native = {
                "kind": "typed_failure",
                "failureCode": "Cancelled",
                "failureStage": "Cancel",
            }
        elif status == "Typed failure complete":
            native = {
                "kind": "typed_failure",
                "failureCode": "IncompleteHistory",
                "failureStage": "Read",
            }
        else:
            native = {"kind": "complete_success"}
        if native_kind_override is not None:
            native["kind"] = native_kind_override
        if native_reason_override is not None:
            native["reason"] = native_reason_override
        native_report = {}
        if operation == "RuntimeTeardown":
            native_report = {
                "shutdownResult": "ok",
                "shutdownWasIncomplete": False,
                "runtimeReadyAfter": False,
                "processFileDescriptorCountBefore": 12,
                "processFileDescriptorCountAfter": 8,
            }
            sample["harness"].update(
                {
                    "runtimeReadyAtRecovery": False,
                    "processFileDescriptorCountBefore": 12,
                    "processFileDescriptorCountAfter": 8,
                    "processFileDescriptorCountRecovery": 9,
                }
            )
        if native.get("failureCode") == "Cancelled":
            cancel_phase = expected.cancel_phase or 1
            snapshot_before_cancel = cancel_phase in (2, 3)
            native_report = {
                "operationStartedNs": 5,
                "cancelInitiatedNs": 30 if snapshot_before_cancel else 10,
                "operationTerminatedNs": 50,
                "snapshotReleasedNs": 20,
                "interruptRetiredNs": 40,
                "ordinaryExecutorReuseNs": 60,
                "cancellationComplete": True,
                "ordinaryExecutorReuse": True,
                "cancelPhase": cancel_phase,
                "cancellationPhase": cancel_phase,
            }
        sample.update(
            {
                "profileId": profile,
                "operation": operation,
                "sampleMode": spec.sample_mode,
                "sampleIndex": index,
                "terminalStatus": status,
                "fixtureMethodology": smoke.FIXTURE_METHODOLOGY,
                "cacheState": smoke.CACHE_STATE_BY_SAMPLE_MODE[spec.sample_mode],
                "processInstanceId": (
                    "process-warm"
                    if spec.sample_mode.startswith("warm")
                    else f"process-{index}"
                ),
                "nativeOutcome": native,
                "nativeReport": native_report,
                "valid": True,
                "invalidationReasons": [],
            }
        )
        if expected.periodic_pss_sampling_enabled is not None:
            sample["harness"]["periodicPssSamplingEnabled"] = (
                expected.periodic_pss_sampling_enabled
            )
        samples.append(sample)

    raw_bytes = b"".join(
        (json.dumps(sample, sort_keys=True) + "\n").encode() for sample in samples
    )
    source_path.write_bytes(raw_bytes)
    report_path = output / "sample.jsonl.report.json"
    report = json.loads(report_path.read_text())
    report["samples"] = samples
    report["groups"] = [
        {
            "nativeOutcomeKind": sample["nativeOutcome"]["kind"],
            "terminalStatus": sample["terminalStatus"],
        }
        for sample in samples
    ]
    report_bytes = _write_json(report_path, report)

    row.update(
        {
            "method": method,
            "profile": profile,
            "expectedRecords": sample_count,
            "maxTraceFiles": sample_count,
            "counts": counts
            or {
                {
                    "fresh_samples": "freshSamples",
                    "warmed_samples": "warmedSamples",
                    "diagnostic_samples": "diagnosticSamples",
                }[spec.sample_count_argument]: sample_count
            },
        }
    )
    result_path = output / "result.json"
    result = json.loads(result_path.read_text())
    result.update(
        {
            "expectedSampleCount": sample_count,
            "profileId": profile,
            "testMethod": method,
            "sampleMode": spec.sample_mode,
        }
    )
    result["sampleValidation"][0].update(
        {
            "sampleCount": sample_count,
            "sampleSha256": _digest(raw_bytes),
            "reportSha256": _digest(report_bytes),
        }
    )
    _write_json(result_path, result)

    trace_path = output / "result.json"
    trace_result = json.loads(trace_path.read_text())
    trace_directory = output / "instrumentation-files" / "perfetto-traces"
    trace_records = []
    for old in trace_directory.glob("*"):
        old.unlink()
    for index in range(sample_count):
        name = f"trace-{index:03}.perfetto-trace"
        payload = f"trace {index}\n".encode()
        destination = trace_directory / name
        destination.write_bytes(payload)
        trace_records.append(
            {
                "file": name,
                "bytes": len(payload),
                "sha256": _digest(payload),
                "extraction": {
                    "destination": str(destination.relative_to(output)),
                    "exitCode": 0,
                },
            }
        )
    trace_result["perfettoTraceExtraction"].update(
        {
            "advertisedCount": sample_count,
            "pulledCount": sample_count,
            "unprocessedCount": 0,
            "traces": trace_records,
        }
    )
    _write_json(trace_path, trace_result)

    command_path = output / "command.json"
    command = json.loads(command_path.read_text())
    command.update(
        {
            "expectedSampleCount": sample_count,
            "profileId": profile,
            "sampleMode": spec.sample_mode,
            "operation": spec.operation,
        }
    )
    policy = smoke.DEFAULT_TIMEOUT_POLICY
    instrumentation_timeout = smoke.minimum_instrumentation_timeout(
        spec, profile, sample_count, policy
    )
    command.update(
        {
            "timeoutSeconds": instrumentation_timeout,
            "effectiveInstrumentationTimeoutSeconds": instrumentation_timeout,
            "hostInvocationDeadlineSeconds": (
                smoke.host_invocation_timeout_seconds(instrumentation_timeout, policy)
            ),
            "evidenceCollectionTimeoutSeconds": (
                smoke.EVIDENCE_COLLECTION_TIMEOUT_SECONDS
            ),
            "timeoutPolicy": policy.evidence(),
        }
    )
    _write_json(command_path, command)
    host_record.update(
        {
            "method": method,
            "profile": profile,
            "expected_records": sample_count,
            "expected_trace_files_max": sample_count,
            "native_request_budget_seconds": policy.native_request_budget_seconds,
        }
    )


def _set_initial_process_count(
    output: Path, *, count: int, total_processes: int
) -> None:
    logcat_path = output / "logcat-evidence.json"
    logcat = json.loads(logcat_path.read_text())
    logcat["initialTargetProcessCount"] = count
    _write_json(logcat_path, logcat)

    process_path = output / "process-snapshot-evidence.json"
    process = json.loads(process_path.read_text())
    process["atInvocationBoundary"]["matchedProcessCount"] = count
    process["atInvocationBoundary"]["processCount"] = total_processes
    _write_json(process_path, process)

    command_path = output / "command.json"
    command = json.loads(command_path.read_text())
    command["initialTargetProcessCount"] = count
    _write_json(command_path, command)


def _fixture(root: Path):
    repo = root / "repo"
    output = repo / "invocation"
    output.mkdir(parents=True)
    sample_count = 8
    spec = smoke.DIAGNOSTIC_METHODS["diagnosticsCharacterization"]
    sequence = smoke._sample_sequence_for_count(spec, sample_count)
    manifest_hash = "a" * 64
    run_id = "run-0123456789abcdef"
    samples = []
    for index, expected in enumerate(sequence, 1):
        is_cancelled = expected.terminal_status == "Cancelled and executor reused"
        is_typed_failure = expected.terminal_status == "Typed failure complete"
        native = {
            "kind": "typed_failure" if is_cancelled or is_typed_failure else "complete_success"
        }
        native_report = {}
        if is_cancelled:
            native["failureCode"] = "Cancelled"
            native["failureStage"] = "Cancel"
            snapshot_before_cancel = expected.cancel_phase in (2, 3)
            native_report = {
                "operationStartedNs": 5,
                "cancelInitiatedNs": 30 if snapshot_before_cancel else 10,
                "operationTerminatedNs": 50,
                "snapshotReleasedNs": 20,
                "interruptRetiredNs": 40,
                "ordinaryExecutorReuseNs": 60,
                "cancellationComplete": True,
                "ordinaryExecutorReuse": True,
                "cancelPhase": expected.cancel_phase,
                "cancellationPhase": expected.cancel_phase,
            }
        elif is_typed_failure:
            native.update({"failureCode": "IncompleteHistory", "failureStage": "Read"})
        samples.append(
            {
                "profileId": "stress-proposed",
                "operation": expected.operation,
                "sampleMode": "fresh",
                "sampleIndex": index,
                "terminalStatus": expected.terminal_status,
                "fixtureMethodology": smoke.FIXTURE_METHODOLOGY,
                "cacheState": smoke.CACHE_STATE_BY_SAMPLE_MODE["fresh"],
                "fixtureManifestSha256": manifest_hash,
                "processInstanceId": f"process-{index}",
                "runId": run_id,
                "valid": True,
                "invalidationReasons": [],
                "nativeOutcome": native,
                "nativeReport": native_report,
                "harness": {"periodicPssSamplingEnabled": True},
            }
        )

    raw_path = output / "instrumentation-files" / "sample.jsonl"
    raw_bytes = b"".join(
        (json.dumps(sample, sort_keys=True) + "\n").encode() for sample in samples
    )
    raw_path.parent.mkdir(parents=True)
    raw_path.write_bytes(raw_bytes)
    report = {
        "reportSchemaVersion": measurement_report.REPORT_SCHEMA_VERSION,
        "samples": samples,
        "groups": [{"nativeOutcomeKind": "complete_success", "terminalStatus": "Complete"}],
    }
    report_path = output / "sample.jsonl.report.json"
    report_bytes = _write_json(report_path, report)

    fixture_event_lines = [
        "230.001 1 1 I ArgusObserverMeasure: state=runtime_ready polls=0 elapsedMs=10",
        "230.002 1 1 I ArgusObserverMeasure: state=fixture_setup_started profile=stress-proposed phase=preparation deadlineMs=1000",
        "230.003 1 1 I ArgusObserverMeasure: state=fixture_phase_started phase=preparation profile=stress-proposed deadlineMs=1000",
        "230.004 1 1 I ArgusObserverMeasure: state=fixture_phase_completed phase=preparation profile=stress-proposed elapsedMs=1",
        "230.005 1 1 I ArgusObserverMeasure: state=fixture_setup_completed profile=stress-proposed phase=preparation elapsedMs=2",
    ]
    fixture_event_text = "\n".join(fixture_event_lines) + "\n"
    fixture_event_bytes = fixture_event_text.encode()
    (output / "fixture-events.jsonl").write_bytes(fixture_event_bytes)
    timings = smoke.fixture_phase_timing_evidence(fixture_event_text)
    timings["fixtureEventCapture"] = {
        "status": "complete",
        "eventCount": len(fixture_event_lines),
        "droppedEventCount": 0,
        "reasonCodes": [],
    }
    logcat = {
        "available": True,
        "captureMode": "continuous_invocation_stream",
        "status": "incomplete",
        "complete": False,
        "diagnosticTextTruncated": True,
        "reasonCodes": ["diagnostic_text_truncated"],
        "stoppedByHarness": True,
        "exitCode": -15,
        "fixtureEventCaptureStatus": "complete",
        "fixtureEventCount": len(fixture_event_lines),
        "fixtureEventDroppedCount": 0,
        "fixtureEventReasonCodes": [],
        "unparseableEntryCount": 0,
        "unresolvedPidReuseCount": 0,
        "timestampedEntryCount": 50,
        "excludedBeforeInvocationCount": 10,
        "targetEntryCount": 20,
        "initialTargetProcessCount": 1,
        "processSnapshotStatus": "complete",
        "processSnapshotReasonCodes": [],
        "postRunProcessSnapshotStatus": "complete",
        "postRunProcessSnapshotReasonCodes": [],
    }
    activity = {
        "available": True,
        "status": "complete",
        "complete": True,
        "exitCode": 0,
        "reasonCodes": [],
    }
    process = {
        "atInvocationBoundary": {
            "available": True,
            "status": "complete",
            "complete": True,
            "matchedProcessCount": 1,
            "processCount": 4,
            "reasonCodes": [],
        },
        "afterInstrumentation": {
            "available": True,
            "status": "complete",
            "complete": True,
            "processCount": 1,
            "reasonCodes": [],
        },
    }
    logcat["startMonotonicSeconds"] = "100.000"
    _write_json(output / "logcat-evidence.json", logcat)
    _write_json(output / "activity-evidence.json", activity)
    _write_json(output / "process-snapshot-evidence.json", process)
    _write_json(output / "fixture-phase-timings.json", timings)
    clock = {"epochMs": 1796132137000, "uptimeMs": 300000000, "bootDigest": "a" * 64}
    snapshot = {"exitCode": 0, "complete": True, "entries": []}
    for filename, tag in (("app-crash.txt", "data_app_crash"), ("app-anr.txt", "data_app_anr")):
        _write_json(output / filename, {
            "schema": "observer-invocation-dropbox-v1", "tag": tag,
            "baseline": snapshot, "collection": snapshot,
            "start": clock, "end": clock, "status": "clear",
        })
    critical = {
        "startMonotonicSeconds": logcat.get("startMonotonicSeconds"),
        "endMonotonicSeconds": "300.000",
        "buffers": {
            name: {"complete": True, "exitCode": 0, "oldestEpochMs": clock["epochMs"] - 1000,
                   "retainedEntryCount": 1, "currentTargetCount": 0,
                   "countAtStart": 10, "countAfterDump": 10, "invocationEntryCount": 0, "binaryRecordCount": 1}
            for name in ("events", "crash")
        },
        "complete": True, "droppedCount": 0, "events": [],
    }
    _write_json(output / "crash-logcat-evidence.json", critical)

    traces = []
    trace_dir = output / "instrumentation-files" / "perfetto-traces"
    trace_dir.mkdir(parents=True)
    for index in range(sample_count):
        name = f"trace-{index:03}.perfetto-trace"
        payload = f"trace {index}\n".encode()
        destination = trace_dir / name
        destination.write_bytes(payload)
        traces.append(
            {
                "file": name,
                "bytes": len(payload),
                "sha256": _digest(payload),
                "extraction": {
                    "destination": str(destination.relative_to(output)),
                    "exitCode": 0,
                },
            }
        )

    result = {
        "hostExitCode": 0,
        "hostTimedOut": False,
        "outcome": "PASS",
        "junitOutcome": "PASS",
        "terminalPublicationStatus": "exactly_one",
        "expectedSampleCount": sample_count,
        "profileId": "stress-proposed",
        "testMethod": "diagnosticsCharacterization",
        "sampleMode": "fresh",
        "testsRun": 1,
        "sampleValidation": [
            {
                "valid": True,
                "validationErrors": [],
                "sampleCount": sample_count,
                "sampleSha256": _digest(raw_bytes),
                "reportSha256": _digest(report_bytes),
                "extraction": {
                    "exitCode": 0,
                    "destination": str(raw_path.relative_to(output)),
                },
            }
        ],
        "perfettoTraceExtraction": {
            "status": "PASS",
            "advertisedCount": sample_count,
            "pulledCount": sample_count,
            "unprocessedCount": 0,
            "traces": traces,
        },
        "diagnosticCapture": {
            "crashLogcatEvidence": critical,
            "crashQuerySucceeded": True,
            "anrQuerySucceeded": True,
            "crashEntryFound": False,
            "anrEntryFound": False,
            "fixturePhaseTimingStatus": "complete",
            "fixturePhaseTimings": timings,
            "logcatEvidenceAvailable": True,
            "logcatEvidenceComplete": False,
            "logcatEvidenceStatus": "incomplete",
            "logcatEvidenceReasonCodes": ["diagnostic_text_truncated"],
            "logcatEntriesUnparseable": 0,
            "logcatEntriesExcludedBeforeInvocation": 10,
            "logcatEntriesTimestamped": 50,
            "activityEvidenceStatus": "complete",
            "activityEvidenceComplete": True,
        },
    }
    _write_json(output / "result.json", result)
    policy = smoke.DEFAULT_TIMEOUT_POLICY
    instrumentation_timeout = smoke.minimum_instrumentation_timeout(
        spec, "stress-proposed", sample_count, policy
    )
    command = {
        "expectedSampleCount": sample_count,
        "profileId": "stress-proposed",
        "sampleMode": "fresh",
        "operation": None,
        "initialTargetProcessCount": 1,
        "processSnapshotStatus": "complete",
        "timeoutSeconds": instrumentation_timeout,
        "effectiveInstrumentationTimeoutSeconds": instrumentation_timeout,
        "hostInvocationDeadlineSeconds": smoke.host_invocation_timeout_seconds(
            instrumentation_timeout, policy
        ),
        "evidenceCollectionTimeoutSeconds": smoke.EVIDENCE_COLLECTION_TIMEOUT_SECONDS,
        "logcatStartMonotonicSeconds": "100.000",
        "crashBufferCountsAtStart": {"events": 10, "crash": 10},
        "crashBufferStartEpochMs": clock["epochMs"],
        "afterInstrumentationMonotonicSeconds": "280.000",
        "instrumentationDurationSeconds": 180.0,
        "logcatCaptureMode": "continuous-invocation-stream",
        "timeoutPolicy": policy.evidence(),
    }
    _write_json(output / "command.json", command)
    row = {
        "method": "diagnosticsCharacterization",
        "profile": "stress-proposed",
        "phase": "pilot",
        "expectedRecords": sample_count,
        "maxTraceFiles": sample_count,
        "counts": {"diagnosticSamples": 1},
    }
    host_output = repo / "host.log"
    host_output.write_text("instrumentation completed\n", encoding="utf-8")
    host_record = {
        "command_exit_code": 0,
        "host_output_path": "host.log",
        "host_output_sha256": _digest(host_output.read_bytes()),
        "candidate_source_fingerprint": EXPECTED_CANDIDATE_SOURCE_FINGERPRINT,
        "baseline": "1823686d39f72b6d5701a7f25bdeed83cdcf727b",
        "policy_pin": "2026.11.25",
        "measurement_artifact_sha256": "6dd47d6c71e0bd0812dfe0aa3e7e3f19cb703c57140768a5ec0e568871df82b7",
        "instrumentation_artifact_sha256": "cecdf353930f570ee4cba4b3dc961a889f29292216e77b2304157072ddec6aee",
        "signer_sha256": "85b9cb0cc6d2e790abb052a9b3ae9eb5889f331bab39cacba4b5a169a96df28c",
        "native_request_budget_seconds": policy.native_request_budget_seconds,
        "method": "diagnosticsCharacterization",
        "profile": "stress-proposed",
        "expected_records": sample_count,
        "expected_trace_files_max": sample_count,
        "native_request_budget_seconds": policy.native_request_budget_seconds,
    }
    return repo, output, row, host_record, "private-serial-sentinel"


def _admit_fixture_progress_logcat(logcat_text: str) -> tuple[dict, dict]:
    """Run a fixture timing trace through the complete outer admission path."""
    with tempfile.TemporaryDirectory() as temporary:
        repo, output, row, host_record, serial = _fixture(Path(temporary))
        row["requiredFixtureDiagnosticVersion"] = 1
        command_path = output / "command.json"
        command = json.loads(command_path.read_text())
        command["requireSetupDiagnostics"] = True
        _write_json(command_path, command)

        fixture_lines = logcat_text.splitlines()
        (output / "fixture-events.jsonl").write_text(logcat_text + "\n")
        timings = smoke.fixture_phase_timing_evidence(
            logcat_text, require_setup_diagnostics=True
        )
        timings["fixtureEventCapture"] = {
            "status": "complete",
            "eventCount": len(fixture_lines),
            "droppedEventCount": 0,
            "reasonCodes": [],
        }
        _write_json(output / "fixture-phase-timings.json", timings)

        result_path = output / "result.json"
        result = json.loads(result_path.read_text())
        result["diagnosticCapture"]["fixturePhaseTimingStatus"] = timings["status"]
        result["diagnosticCapture"]["fixturePhaseTimings"] = timings
        _write_json(result_path, result)

        logcat_path = output / "logcat-evidence.json"
        logcat = json.loads(logcat_path.read_text())
        logcat["fixtureEventCount"] = len(fixture_lines)
        _write_json(logcat_path, logcat)

        disposition = _validate_invocation(
            repo, row, output, host_record, serial
        )
        return timings, disposition


class ObserverMeasurementCharacterizationAdmissionTests(unittest.TestCase):
    def _validate(self, root: Path):
        repo, output, row, host_record, serial = _fixture(root)
        return _validate_invocation(repo, row, output, host_record, serial)

    def test_candidate_fingerprint_must_match_session_plan_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))

            result = _validate_invocation(
                repo,
                row,
                output,
                host_record,
                serial,
                expected_candidate="a" * 64,
            )

        self.assertEqual(result["result"], "FAIL")
        self.assertIn("host_candidate_source_fingerprint_mismatch", result["issues"])

    def test_candidate_fingerprint_expectation_is_required(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))

            result = admission.validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertEqual(result["result"], "FAIL")
        self.assertIn("expected_candidate_source_fingerprint_missing", result["issues"])

    def test_preserved_invocation_replay_rejects_another_candidate(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            recorded = _validate_invocation(repo, row, output, host_record, serial)

            with self.assertRaisesRegex(ValueError, "preserved invocation evidence"):
                admission.verify_preserved_invocation(
                    repo,
                    row,
                    output,
                    host_record,
                    serial,
                    recorded,
                    expected_candidate_fingerprint="a" * 64,
                )

    def test_host_output_path_outside_repository_is_rejected_before_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            repo, output, row, host_record, serial = _fixture(root)
            outside = Path(temporary) / "outside-host.log"
            outside.write_text(f"private target {serial}\n", encoding="utf-8")
            host_record["host_output_path"] = "../outside-host.log"

            result = _validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertIn("host_output_path_invalid", result["issues"])
        self.assertNotIn("private_device_serial_in_evidence", result["issues"])

    def test_host_output_symlink_is_rejected_before_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repo, output, row, host_record, serial = _fixture(root / "repo")
            outside = root / "outside-host.log"
            outside.write_text(f"private target {serial}\n", encoding="utf-8")
            (repo / "host-link.log").symlink_to(outside)
            host_record["host_output_path"] = "host-link.log"

            result = _validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertIn("host_output_path_invalid", result["issues"])
        self.assertNotIn("private_device_serial_in_evidence", result["issues"])

    def test_missing_host_output_path_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            host_record["host_output_path"] = "missing-host.log"

            result = _validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertIn("host_output_path_invalid", result["issues"])

    def test_host_output_hash_mismatch_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            host_record["host_output_sha256"] = "0" * 64

            result = _validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertIn("host_output_hash_mismatch", result["issues"])

    def test_missing_host_output_hash_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            host_record.pop("host_output_sha256")

            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertIn("host_output_hash_missing_or_invalid", result["issues"])

    def test_host_privacy_scan_and_hash_stream_across_chunk_boundaries(self):
        serial = "private-serial-sentinel"
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, _ = _fixture(Path(temporary))
            host = repo / "host.log"
            boundary = 64 * 1024 - 7
            host.write_bytes(b"x" * boundary + serial.encode() + b"tail\n")
            host_record["host_output_path"] = host.name
            host_record["host_output_sha256"] = _digest(host.read_bytes())
            original_read_bytes = Path.read_bytes

            def reject_host_read_bytes(path: Path) -> bytes:
                if path.resolve() == host.resolve():
                    raise AssertionError("host log was materialized as one byte string")
                return original_read_bytes(path)

            with mock.patch.object(Path, "read_bytes", reject_host_read_bytes):
                result = _validate_invocation(
                    repo, row, output, host_record, serial
                )

        self.assertIn("private_device_serial_in_evidence", result["issues"])

    def test_oversized_structured_runner_result_is_rejected_before_json_load(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            result_path = output / "result.json"
            original = result_path.read_bytes()
            with mock.patch.object(
                admission, "MAX_STRUCTURED_JSON_BYTES", 1024, create=True
            ):
                result_path.write_bytes(original + b" " * (1025 - len(original)))
                disposition = _validate_invocation(
                    repo, row, output, host_record, serial
                )

        self.assertIn("runner_result_oversized", disposition["issues"])

    def test_outer_admission_accepts_the_current_report_schema(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            report_path = output / "sample.jsonl.report.json"
            parsed_report = json.loads(report_path.read_text())

            self.assertEqual(
                parsed_report["reportSchemaVersion"],
                measurement_report.REPORT_SCHEMA_VERSION,
            )
            result = _validate_invocation(
                repo, row, output, host_record, serial
            )

            self.assertEqual(result["result"], "PASS", result["issues"])

    def test_outer_admission_rejects_an_unsupported_report_schema(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            report_path = output / "sample.jsonl.report.json"
            parsed_report = json.loads(report_path.read_text())
            parsed_report["reportSchemaVersion"] = (
                measurement_report.REPORT_SCHEMA_VERSION + 1
            )
            report_bytes = _write_json(report_path, parsed_report)

            result_path = output / "result.json"
            runner_result = json.loads(result_path.read_text())
            runner_result["sampleValidation"][0]["reportSha256"] = _digest(
                report_bytes
            )
            _write_json(result_path, runner_result)

            result = _validate_invocation(
                repo, row, output, host_record, serial
            )

            self.assertIn("parser_report_schema_invalid", result["issues"])

    def test_outer_admission_requires_setup_diagnostics_only_for_bound_new_rows(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))

            legacy = _validate_invocation(
                repo, row, output, host_record, serial
            )
            self.assertEqual(legacy["result"], "PASS", legacy["issues"])

            row["requiredFixtureDiagnosticVersion"] = 1
            strict = _validate_invocation(
                repo, row, output, host_record, serial
            )
            command_path = output / "command.json"
            command = json.loads(command_path.read_text())
            command["requireSetupDiagnostics"] = True
            _write_json(command_path, command)
            strict_with_requirement = _validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertEqual(strict["result"], "FAIL")
        self.assertIn("fixture_phase_evidence_incomplete", strict["issues"])
        self.assertIn("setup_diagnostic_requirement_mismatch", strict["issues"])
        self.assertNotIn(
            "setup_diagnostic_requirement_mismatch", strict_with_requirement["issues"]
        )

    def test_outer_admission_accepts_explicitly_unavailable_device_cpu_counters(self):
        logcat = _fixture_progress_logcat().replace(
            "deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000",
            "deviceCpuIdleTicks=unavailable deviceCpuTotalTicks=unavailable",
        )

        timings, disposition = _admit_fixture_progress_logcat(logcat)

        self.assertEqual(timings["status"], "complete", timings["reasonCodes"])
        self.assertEqual(
            timings["supplementaryDiagnosticAvailability"]["deviceCpuCounters"][
                "status"
            ],
            "unavailable",
        )
        self.assertEqual(disposition["result"], "PASS", disposition["issues"])

    def test_unavailable_device_cpu_counters_do_not_waive_required_metrics(self):
        logcat = _fixture_progress_logcat().replace(
            "deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000",
            "deviceCpuIdleTicks=unavailable deviceCpuTotalTicks=unavailable",
        ).replace("processReadBytes=1000", "processReadBytes=unavailable")

        timings, disposition = _admit_fixture_progress_logcat(logcat)

        self.assertEqual(timings["status"], "incomplete")
        self.assertIn(
            "fixture_environment_capture_incomplete", timings["reasonCodes"]
        )
        self.assertEqual(disposition["result"], "FAIL")
        self.assertIn("fixture_phase_evidence_incomplete", disposition["issues"])

    def test_outer_admission_rejects_unbound_native_progress_stage(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            row["requiredFixtureDiagnosticVersion"] = 1
            command_path = output / "command.json"
            command = json.loads(command_path.read_text())
            command["requireSetupDiagnostics"] = True
            _write_json(command_path, command)

            lines = [
                "230.001 1 1 I ArgusObserverMeasure: state=runtime_ready polls=1 elapsedMs=10",
                "230.002 1 1 I ArgusObserverMeasure: state=fixture_setup_started profile=stress-proposed phase=preparation deadlineMs=1000",
                "230.003 1 1 I ArgusObserverMeasure: state=fixture_phase_started phase=preparation profile=stress-proposed progressCaptureVersion=1 environmentCaptureVersion=1 processCpuTimeMs=100 processThreadCount=12 processReadBytes=1000 processWriteBytes=500 availableCpuCores=8 deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000 dataFreeBytes=4000000000 dataTotalBytes=64000000000 thermalStatus=0 wifiState=on deadlineMs=1000",
                "230.004 1 1 I ArgusObserverMeasure: state=fixture_phase_progress stage=membership_insert_batches category=progress eventSequence=1 completedCount=1 totalCount=1 elapsedMs=300 stageElapsedMs=20",
                "230.005 1 1 I ArgusObserverMeasure: state=fixture_phase_completed phase=preparation profile=stress-proposed elapsedMs=400",
                "230.006 1 1 I ArgusObserverMeasure: state=fixture_setup_completed phase=preparation profile=stress-proposed elapsedMs=401",
            ]
            fixture_text = "\n".join(lines) + "\n"
            fixture_path = output / "fixture-events.jsonl"
            fixture_path.write_text(fixture_text)
            timings = smoke.fixture_phase_timing_evidence(
                fixture_text, require_setup_diagnostics=True
            )
            timings["fixtureEventCapture"] = {
                "status": "complete",
                "eventCount": len(lines),
                "droppedEventCount": 0,
                "reasonCodes": [],
            }
            _write_json(output / "fixture-phase-timings.json", timings)

            result_path = output / "result.json"
            result = json.loads(result_path.read_text())
            diagnostic = result["diagnosticCapture"]
            diagnostic["fixturePhaseTimingStatus"] = timings["status"]
            diagnostic["fixturePhaseTimings"] = timings
            _write_json(result_path, result)

            logcat_path = output / "logcat-evidence.json"
            logcat = json.loads(logcat_path.read_text())
            logcat["fixtureEventCount"] = len(lines)
            _write_json(logcat_path, logcat)
            disposition = _validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertEqual(timings["status"], "incomplete")
        self.assertIn("fixture_native_progress_invalid", timings["reasonCodes"])
        self.assertIn("fixture_phase_evidence_incomplete", disposition["issues"])

    def test_outer_admission_rejects_native_progress_after_phase_completion(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            row["requiredFixtureDiagnosticVersion"] = 1
            command_path = output / "command.json"
            command = json.loads(command_path.read_text())
            command["requireSetupDiagnostics"] = True
            _write_json(command_path, command)

            lines = (output / "fixture-events.jsonl").read_text().splitlines()
            lines = [
                line.replace(
                    "deadlineMs=1000",
                    "progressCaptureVersion=1 environmentCaptureVersion=1 "
                    "processCpuTimeMs=100 processThreadCount=12 "
                    "processReadBytes=1000 processWriteBytes=500 "
                    "availableCpuCores=8 deviceCpuIdleTicks=200000 "
                    "deviceCpuTotalTicks=500000 dataFreeBytes=4000000000 "
                    "dataTotalBytes=64000000000 thermalStatus=0 wifiState=on "
                    "deadlineMs=1000",
                )
                if "state=fixture_phase_started" in line
                else line
                for line in lines
            ]
            completed_index = next(
                index
                for index, line in enumerate(lines)
                if "state=fixture_phase_completed" in line
            )
            lines[completed_index + 1:completed_index + 1] = [
                "230.0045 1 1 I ArgusObserverMeasure: "
                "state=fixture_phase_progress phase=preparation "
                "profile=stress-proposed stage=fixture_transaction_commit "
                "category=started eventSequence=1 completedCount=0 totalCount=1 "
                "elapsedMs=3000",
                "230.0046 1 1 I ArgusObserverMeasure: "
                "state=fixture_phase_progress phase=preparation "
                "profile=stress-proposed stage=fixture_transaction_commit "
                "category=completed eventSequence=2 completedCount=1 totalCount=1 "
                "elapsedMs=3100 stageElapsedMs=100",
            ]
            fixture_text = "\n".join(lines) + "\n"
            fixture_path = output / "fixture-events.jsonl"
            fixture_path.write_text(fixture_text)
            timings = smoke.fixture_phase_timing_evidence(
                fixture_text, require_setup_diagnostics=True
            )
            timings["fixtureEventCapture"] = {
                "status": "complete",
                "eventCount": len(lines),
                "droppedEventCount": 0,
                "reasonCodes": [],
            }
            _write_json(output / "fixture-phase-timings.json", timings)

            result_path = output / "result.json"
            result = json.loads(result_path.read_text())
            diagnostic = result["diagnosticCapture"]
            diagnostic["fixturePhaseTimingStatus"] = timings["status"]
            diagnostic["fixturePhaseTimings"] = timings
            _write_json(result_path, result)
            logcat_path = output / "logcat-evidence.json"
            logcat = json.loads(logcat_path.read_text())
            logcat["fixtureEventCount"] = len(lines)
            _write_json(logcat_path, logcat)
            disposition = _validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertEqual(timings["status"], "incomplete")
        self.assertIn("fixture_native_progress_invalid", timings["reasonCodes"])
        self.assertIn("fixture_phase_evidence_incomplete", disposition["issues"])

    def test_outer_admission_rejects_failed_or_incomplete_native_progress(self):
        cases = (
            (
                "failed stage",
                _fixture_progress_logcat(failed_stage=True),
            ),
            (
                "phase completion without timing",
                _fixture_progress_logcat(second_phase_without_elapsed=True),
            ),
            (
                "missing drop count",
                _fixture_progress_logcat(dropped_count=None),
            ),
            (
                "malformed drop count",
                _fixture_progress_logcat(dropped_count="unavailable"),
            ),
        )
        for description, logcat_text in cases:
            with self.subTest(description=description):
                timings, disposition = _admit_fixture_progress_logcat(logcat_text)

                self.assertNotEqual(timings["status"], "complete")
                self.assertIn(
                    "fixture_phase_evidence_incomplete", disposition["issues"]
                )

    def test_execution_driver_forwards_only_supported_setup_diagnostic_version(self):
        self.assertEqual(
            ACTIVE_DRIVER.setup_diagnostic_arguments({"method": "readiness"}), []
        )
        self.assertEqual(
            ACTIVE_DRIVER.setup_diagnostic_arguments(
                {"requiredFixtureDiagnosticVersion": 1}
            ),
            ["--require-setup-diagnostics"],
        )
        with self.assertRaisesRegex(RuntimeError, "unsupported required fixture diagnostic"):
            ACTIVE_DRIVER.setup_diagnostic_arguments(
                {"requiredFixtureDiagnosticVersion": 2}
            )

    def test_progress_artifact_requires_native_setup_diagnostics_for_remaining_stress_rows(self):
        evidence_root = ROOT / (
            "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
            "measurements/candidate-635d0bf7/formal-20261130T065638Z"
        )
        plan_path = evidence_root / "session-plan.json"
        plan_bytes = plan_path.read_bytes()
        self.assertEqual(
            hashlib.sha256(plan_bytes).hexdigest(),
            "a6d630cf598024bbc23cd8442ca85831f7bd94877c20798ec427866d9b4e92f8",
        )
        plan = json.loads(plan_bytes)
        remaining_rows = plan["formal_invocations"][20:]
        self.assertEqual(len(remaining_rows), 4)
        self.assertTrue(
            all(row.get("requiredFixtureDiagnosticVersion") is None for row in remaining_rows)
        )

        validator_path = evidence_root / (
            "host-tools/admission-correction-20261202/"
            "characterization-driver-crash-attribution-v13.py"
        )
        spec = importlib.util.spec_from_file_location(
            "issue76_characterization_driver_progress_v13", validator_path
        )
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        validator = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(validator)

        progress_artifact_sha256 = (
            "c79e00707af0c1956a850ae9cc7d18ddc6937ddd2b0d499d25fa36059e0255ff"
        )
        old_artifact_sha256 = (
            "6dd47d6c71e0bd0812dfe0aa3e7e3f19cb703c57140768a5ec0e568871df82b7"
        )
        for row in remaining_rows:
            with self.subTest(method=row["method"]):
                self.assertEqual(
                    validator.setup_diagnostic_arguments(
                        row, measurement_artifact_sha256=progress_artifact_sha256
                    ),
                    ["--require-setup-diagnostics"],
                )
                self.assertEqual(
                    validator.setup_diagnostic_arguments(
                        row, measurement_artifact_sha256=old_artifact_sha256
                    ),
                    [],
                )

        commands = []
        validated = []

        class CompletedProcess:
            stdout = io.StringIO()

            @staticmethod
            def poll():
                return 0

            @staticmethod
            def wait():
                return 0

        def record_conditions(session, serial, label, reference):
            path = session / f"{label}-operating-conditions.json"
            path.write_text('{"result":"PASS"}\n', encoding="utf-8")
            return {"result": "PASS"}

        def record_command(command, **kwargs):
            commands.append(command)
            return CompletedProcess()

        def admit_execution(repo, row, output, host_record, serial):
            validated.append((row, host_record))
            return {
                "result": "PASS",
                "issues": [],
                "actual_samples": row["expectedRecords"],
                "expected_samples": row["expectedRecords"],
            }

        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            session = repo / "attempt"
            session.mkdir()
            plan_for_execution = {
                "measurement_artifact_sha256": progress_artifact_sha256,
                "native_request_budget_seconds": 120,
                "candidate_source_fingerprint": "6" * 64,
                "baseline": "baseline",
                "policy_pin": "2026.11.25",
                "instrumentation_artifact_sha256": "7" * 64,
                "signer_sha256": "8" * 64,
            }
            with (
                mock.patch.object(
                    validator,
                    "formal_output_path",
                    side_effect=lambda root, _session, row: root / f"{row['method']}.jsonl",
                ),
                mock.patch.object(
                    validator,
                    "verify_formal_operating_conditions",
                    side_effect=record_conditions,
                ),
                mock.patch.object(validator, "validate_invocation", side_effect=admit_execution),
                mock.patch.object(validator.subprocess, "Popen", side_effect=record_command),
            ):
                admitted_samples = validator.run_rows(
                    repo,
                    session,
                    plan_for_execution,
                    "TEST_SERIAL",
                    remaining_rows,
                    "progress-regression",
                    {},
                )

        self.assertEqual(admitted_samples, sum(row["expectedRecords"] for row in remaining_rows))
        self.assertEqual(len(commands), 4)
        self.assertTrue(
            all("--require-setup-diagnostics" in command for command in commands)
        )
        self.assertEqual(len(validated), 4)
        for row, host_record in validated:
            self.assertEqual(row["requiredFixtureDiagnosticVersion"], 1)
            self.assertIsNone(host_record["session_plan_required_fixture_diagnostic_version"])
            self.assertEqual(host_record["required_fixture_diagnostic_version"], 1)
            self.assertEqual(
                host_record["setup_diagnostics_artifact_sha256"],
                progress_artifact_sha256,
            )

    def test_outer_admission_rechecks_parsed_dropbox_evidence(self):
        # Header and filename layout come from KONKR dumpsys dropbox output.
        for tag, filename in (("data_app_crash", "app-crash.txt"), ("data_app_anr", "app-anr.txt")):
            for case in ("historical", "current_app", "current_runner", "unrelated",
                         "unknown_time", "ambiguous_process", "query_failure", "partial", "partial_io"):
                with self.subTest(tag=tag, case=case), tempfile.TemporaryDirectory() as temporary:
                    repo, output, row, host_record, serial = _fixture(Path(temporary))
                    evidence = json.loads((output / filename).read_text())
                    stamp = evidence["start"]["epochMs"]
                    if case in ("historical", "unknown_time"):
                        stamp -= 1000
                    process = smoke.APP_PACKAGE
                    package = process
                    if case == "current_runner":
                        process = package = smoke.INSTRUMENTATION_PACKAGE
                    if case == "unrelated":
                        process = package = "unrelated.app"
                    if case == "ambiguous_process":
                        process = "other.app"
                    platform = (
                        f"Drop box contents: 1 entries\nSearching for: {tag}\n"
                        "========================================\n"
                        f"2026-12-01 05:35:37 {tag} (text, 100 bytes)\n"
                        f"/data/system/dropbox/{tag}@{stamp}.txt\n"
                        f"Process: {process}\nPID: 2784\nPackage: {package} v0\n"
                        f"java.lang.RuntimeException: example mentioning {smoke.APP_PACKAGE}\n"
                    )
                    if case == "partial_io":
                        platform += "*** java.io.IOException: read failed\n"
                    if case == "partial":
                        platform = platform.split("PID:")[0]
                    capture = subprocess.CompletedProcess([], 124 if case == "query_failure" else 0, platform, "")
                    with mock.patch.object(smoke, "_run_capture", return_value=capture):
                        snapshot = smoke._dropbox_snapshot(["adb"], tag)
                    evidence["collection"] = snapshot
                    if case == "historical":
                        evidence["baseline"] = snapshot
                    _write_json(output / filename, evidence)
                    result = _validate_invocation(repo, row, output, host_record, serial)
                    expected = "PASS" if case in ("historical", "unrelated") else "FAIL"
                    self.assertEqual(result["result"], expected, result["issues"])

    def test_outer_admission_rejects_retained_crash_event_even_with_tail_truncation(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            capture = smoke.InvocationLogcatCapture(["adb"], serial, "100.000", {"2784"})
            for line in (
                f"099.001 935 7696 I am_crash: [2784,0,{smoke.INSTRUMENTATION_PACKAGE},545832518]",
                f"100.001 935 7696 I am_crash: [2784,0,{smoke.INSTRUMENTATION_PACKAGE},545832518]",
                f"100.002 935 7696 I am_anr  : [0,2784,{smoke.APP_PACKAGE},0,Reason]",
                "100.003 2784 7696 F libc    : Fatal signal 11",
            ):
                capture._accept_line(line)
            path = output / "crash-logcat-evidence.json"
            critical = json.loads(path.read_text())
            critical["events"] = capture._crash_events
            self.assertEqual([event["tag"] for event in critical["events"]],
                             ["am_crash", "am_anr", "libc"])
            _write_json(path, critical)
            result_path = output / "result.json"
            runner_result = json.loads(result_path.read_text())
            runner_result["diagnosticCapture"]["crashLogcatEvidence"] = critical
            _write_json(result_path, runner_result)
            result = _validate_invocation(repo, row, output, host_record, serial)
            self.assertIn("crash_logcat_evidence_failed", result["issues"])

    def test_outer_admission_requires_window_and_buffer_coverage(self):
        for case in ("short_window", "pruned_buffer", "empty_crash_buffer", "missing_recent_entry", "unframed_extra_entry"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                repo, output, row, host_record, serial = _fixture(Path(temporary))
                path = output / "crash-logcat-evidence.json"
                evidence = json.loads(path.read_text())
                if case == "short_window":
                    evidence["endMonotonicSeconds"] = "100.001"
                elif case == "pruned_buffer":
                    evidence["buffers"]["events"]["oldestEpochMs"] = 1796132138000
                elif case == "empty_crash_buffer":
                    evidence["buffers"]["crash"].update(
                        oldestEpochMs=None, retainedEntryCount=0
                    )
                elif case == "missing_recent_entry":
                    evidence["buffers"]["events"]["countAfterDump"] += 1
                else:
                    evidence["buffers"]["events"].update(
                        retainedEntryCount=2, countAfterDump=11, invocationEntryCount=1
                    )
                _write_json(path, evidence)
                result_path = output / "result.json"
                result = json.loads(result_path.read_text())
                result["diagnosticCapture"]["crashLogcatEvidence"] = evidence
                _write_json(result_path, result)
                admitted = _validate_invocation(repo, row, output, host_record, serial)
                self.assertIn("crash_logcat_evidence_failed", admitted["issues"])

    def test_diagnostic_tail_truncation_alone_allows_outer_admission(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = self._validate(Path(temporary))

        self.assertEqual(result["result"], "PASS", result["issues"])
        self.assertEqual(result["logcat_status"], "incomplete")
        self.assertFalse(result["diagnostic_text_complete"])
        self.assertTrue(result["diagnostic_text_truncated"])
        self.assertEqual(result["logcat_reason_codes"], ["diagnostic_text_truncated"])

    def test_runtime_teardown_uses_the_registered_terminal_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            _rebind_method_fixture(
                output,
                row,
                host_record,
                "initializedRuntimeTeardownReleasesResources",
            )
            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertEqual(result["result"], "PASS", result["issues"])
        self.assertEqual(result["native_outcome_counts"], {"not_applicable": 1})

    def test_runtime_teardown_requires_verified_shutdown_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            _rebind_method_fixture(
                output,
                row,
                host_record,
                "initializedRuntimeTeardownReleasesResources",
            )
            raw_path = output / "instrumentation-files" / "sample.jsonl"
            sample = json.loads(raw_path.read_text().splitlines()[0])
            sample["nativeReport"]["shutdownResult"] = "failed"
            raw_bytes = (json.dumps(sample, sort_keys=True) + "\n").encode()
            raw_path.write_bytes(raw_bytes)
            report_path = output / "sample.jsonl.report.json"
            report = json.loads(report_path.read_text())
            report["samples"] = [sample]
            report_bytes = _write_json(report_path, report)
            result_path = output / "result.json"
            result_json = json.loads(result_path.read_text())
            result_json["sampleValidation"][0].update(
                {"sampleSha256": _digest(raw_bytes), "reportSha256": _digest(report_bytes)}
            )
            _write_json(result_path, result_json)
            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertIn("runtime_teardown_shutdown_evidence_incomplete", result["issues"])


class OrdinaryDistributionOuterAdmissionTests(unittest.TestCase):
    def test_grouped_ordinary_reports_are_compared_at_outer_admission(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            _rebind_method_fixture(
                output,
                row,
                host_record,
                "stressResourceConcurrencyCharacterization",
                profile="stress-proposed",
        sample_count=12,
                sample_counts={"diagnosticSamples": 1},
            )
            sample_path = output / "instrumentation-files" / "sample.jsonl"
            rows = [json.loads(line) for line in sample_path.read_text().splitlines()]
            ordinary_rows = _ordinary_samples([1_000] * 2_000, [1_100] * 2_000)
            ordinary_by_operation = {
                sample["operation"]: sample for sample in ordinary_rows
            }
            for sample in rows:
                if sample["operation"] in ordinary_by_operation:
                    measured = ordinary_by_operation[sample["operation"]]
                    sample["runId"] = measured["runId"]
                    sample["nativeReport"] = measured["nativeReport"]
                elif sample["operation"] == "RetainedHistoryWalProbe":
                    sample["nativeReport"] = {
                        "scenarioType": "retained_history_wal_snapshot",
                        "scenarioReportComplete": "true",
                        "historyOperationComplete": "true",
                        "historyReaderScopeClosedBeforeCheckpoint": "true",
                    "historySnapshotOwner": "operation_scoped_read_only_transaction",
                    "historySnapshotOwnedDuringHook": "true",
                    "historySnapshotReleasedBeforeCheckpoint": "true",
                        "snapshotProbeRestorationVerified": "true",
                        "walGrowthObserved": "true",
                        "walCheckpointInterferenceObserved": "true",
                        "walCheckpointProgressAfterRelease": "true",
                        "snapshotProbeWriteCount": "3",
                    "snapshotProbeWritesRequired": "3",
                    "snapshotProbeWriteApi": "Runtime::update_appearance_settings",
                    "snapshotProbeWriteTimingComplete": "true",
                    "snapshotProbeWriteTimingRows": ";".join(
                        (
                            "606283384,612947692,612950692,613212846,0,16309,27463,50771,6604001,6665848,true,true,-1,true",
                            "613220538,616511077,616512846,616658077,0,10155,17616,35155,3233309,3291462,true,true,-1,true",
                            "616661154,620337461,620338461,620519384,0,4616,11770,30155,3634770,3676693,true,true,-1,true",
                        )
                    ),
                    "snapshotHookWorkDurationNs": "20",
                    "snapshotProbeArtificialCoordinationDelayNs": "0",
                        **{
                            f"{prefix}{suffix}": value
                            for prefix in (
                                "walBeforeSnapshot",
                                "walWhileSnapshotHeld",
                                "walWhileSnapshotHeldAfterRestore",
                                "walAfterSnapshotRelease",
                            )
                            for suffix, value in (
                                ("Available", "true"),
                                ("Busy", "0"),
                                ("LogFrames", "4"),
                                ("CheckpointedFrames", "4"),
                                ("WalFileBytes", "4096"),
                            )
                        },
                    }
                elif sample["operation"] == "RetainedHistorySnapshotCancellation":
                    report = sample["nativeReport"]
                    report.update(
                        {
                            "operationStartedNs": 5,
                            "cancelInitiatedNs": 10,
                            "snapshotReleasedNs": 20,
                            "interruptRetiredNs": 15,
                            "operationTerminatedNs": 25,
                            "ordinaryExecutorReuseNs": 35,
                            "cancellationComplete": True,
                            "ordinaryExecutorReuse": True,
                            "cancelPhase": 2,
                            "cancellationPhase": 2,
                            "snapshotCancellationScope": "inside_retained_history_read_transaction",
                            "snapshotOwner": "operation_scoped_read_only_connection",
                            "snapshotOwnershipVerified": "true",
                            "snapshotHeldDuringCancellation": "true",
                            "snapshotReleaseAfterCancellation": "true",
                            "snapshotCancelCleanupComplete": "true",
                            "snapshotReleasedBeforeReturn": "true",
                            "scenarioReportComplete": "true",
                        }
                    )
                    sample["nativeReport"] = report
                elif sample["operation"] == "RetainedHistoryDeadlineProbe":
                    sample["nativeOutcome"] = {
                        "kind": "native_request_timeout",
                        "failureCode": "TimedOut",
                        "failureStage": "Read",
                        "configuredDeadlineMs": 2_000,
                        "elapsedMs": 2_000,
                    }
                    sample["nativeReport"] = {
                        "scenarioType": "retained_history_deadline",
                        "scenarioReportComplete": "true",
                        "snapshotDeadlineOutcome": "ObserverTimedOut",
                        "snapshotDeadlineMs": "2000",
                        "snapshotDeadlineElapsedNs": "2000000000",
                        "snapshotDeadlineArtificialWait": "true",
                        "snapshotReleasedBeforeReturn": "true",
                        "ordinaryExecutorReuse": "true",
                        "snapshotReleasedNs": "10",
                        "interruptRetiredNs": "20",
                        "operationTerminatedNs": "30",
                    }
                elif sample["operation"] == "ResourceAdmissionBoundaries":
                    sample["nativeReport"] = _resource_boundary_report()

            raw_bytes = b"".join(
                (json.dumps(sample, sort_keys=True) + "\n").encode() for sample in rows
            )
            sample_path.write_bytes(raw_bytes)
            report_path = output / "sample.jsonl.report.json"
            parser_report = json.loads(report_path.read_text())
            parser_report["samples"] = rows
            parser_report["groups"] = [
                {
                    "nativeOutcomeKind": sample["nativeOutcome"]["kind"],
                    "terminalStatus": sample["terminalStatus"],
                }
                for sample in rows
            ]
            report_bytes = _write_json(report_path, parser_report)
            result_path = output / "result.json"
            runner_result = json.loads(result_path.read_text())
            runner_result["sampleValidation"][0].update(
                {
                    "sampleSha256": _digest(raw_bytes),
                    "reportSha256": _digest(report_bytes),
                }
            )
            _write_json(result_path, runner_result)

            grouped_spec = smoke.DIAGNOSTIC_METHODS[
                "stressResourceConcurrencyCharacterization"
            ]
            grouped_expectation = smoke.SampleExpectation(
                profile_id="stress-proposed",
                operation=None,
                sample_mode="fresh",
        sample_count=12,
                terminal_status=None,
                fixture_methodology=smoke.FIXTURE_METHODOLOGY,
                cache_state=smoke.CACHE_STATE_BY_SAMPLE_MODE["fresh"],
        sample_sequence=smoke._sample_sequence_for_count(grouped_spec, 12),
            )
            self.assertEqual(
                [], smoke.validate_sample_records(rows, grouped_expectation)
            )

            disposition = _validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertEqual("PASS", disposition["result"], disposition["issues"])
        self.assertEqual(
            "PASS", disposition["ordinary_operation_comparison"]["result"]
        )
        self.assertEqual(
            host_record["candidate_source_fingerprint"],
            disposition["ordinary_operation_comparison"][
                "candidateSourceFingerprint"
            ],
        )


def _resource_boundary_report() -> dict:
    report = {
        "scenarioType": "resource_admission_boundaries",
        "resourceBoundaryClassification": "lowered_measurement_limits",
        "scenarioReportComplete": "true",
        "resourceAdmissionComplete": "true",
        "resourceAdmissionReadOnly": "true",
        "resourceAdmissionRepetitionCount": str(smoke.RESOURCE_BOUNDARY_REPETITIONS),
        "resourceAdmissionCaseCount": str(
            len(smoke.RESOURCE_BOUNDARY_CASES) * smoke.RESOURCE_BOUNDARY_REPETITIONS
        ),
        "resourceAdmissionExecutorReuse": "true",
        "baselineMembershipResultJsonBytes": "2000",
        "resourceEstimateResponseBytes": "2100",
        "resourceEstimateAccountedAllocationBytes": "4200",
        "resourceResponseLimitBytes": str(32 * 1024 * 1024),
        "resourceAccountedAllocationLimitBytes": str(128 * 1024 * 1024),
        "resourceResponseEnvelopeReached": "false",
        "resourceAllocationEnvelopeReached": "false",
    }
    for repetition in range(1, smoke.RESOURCE_BOUNDARY_REPETITIONS + 1):
        for case, (dimension, outcome, success) in smoke.RESOURCE_BOUNDARY_CASES.items():
            name = f"{case}Rep{repetition}"
            report[f"resourceCase{name}Dimension"] = dimension
            report[f"resourceCase{name}Outcome"] = outcome
            report[f"resourceCase{name}Valid"] = "true"
            report[f"resourceCase{name}EstimateMatches"] = str(success).lower()
            limit = {
                "ResponseBelow": 2099,
                "ResponseAt": 2100,
                "ResponseAbove": 2101,
                "AllocationBelow": 4199,
                "AllocationAt": 4200,
                "AllocationAbove": 4201,
            }[case]
            report[f"resourceCase{name}Limit"] = str(limit)
            report[f"resourceCase{name}ActualLimitingDimension"] = (
                dimension if not success else "none"
            )
            report[f"resourceCase{name}NoPartialResponse"] = str(not success).lower()
            report[f"resourceCase{name}MeasuredResponseEstimateBytes"] = (
                "2101" if case == "ResponseBelow" else "2100"
            )
            report[f"resourceCase{name}MeasuredAllocationEstimateBytes"] = (
                "4201" if case == "AllocationBelow" else "4200"
            )
            size = "1800" if success else "unavailable"
            report[f"resourceCase{name}ResultJsonBytes"] = size
            report[f"resourceCase{name}ResponseBodyBytes"] = size
            report[f"resourceCase{name}ResponseFrameBytes"] = size
    return report

    def test_instrumentation_control_uses_the_registered_terminal_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            _rebind_method_fixture(
                output, row, host_record, "instrumentationControlWarmed"
            )
            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertEqual(result["result"], "PASS", result["issues"])
        self.assertEqual(result["native_outcome_counts"], {"not_applicable": 1})

    def test_not_applicable_is_rejected_for_observer_queries(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            _rebind_method_fixture(
                output,
                row,
                host_record,
                "readiness",
                native_kind_override="not_applicable",
                native_reason_override="runtime_teardown",
            )
            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertEqual(result["result"], "FAIL")
        self.assertIn("native_terminal_outcome_mismatch", result["issues"])

    def test_report_parser_rejects_unexpected_missing_job_failure_code(self):
        record = {
            "operation": "GetJobMissing",
            "terminalStatus": "Typed failure complete",
            "valid": True,
            "invalidationReasons": [],
            "nativeOutcome": {
                "kind": "typed_failure",
                "failureCode": "Busy",
                "failureStage": "Read",
            },
        }

        with self.assertRaises(admission.measurement_report.ReportError):
            admission.measurement_report.validate_native_outcome(record)

    def test_report_parser_rejects_complete_success_for_non_observer_operations(self):
        for operation in ("RuntimeTeardown", "InstrumentationControl"):
            with self.subTest(operation=operation):
                record = {
                    "operation": operation,
                    "terminalStatus": "Complete",
                    "valid": True,
                    "invalidationReasons": [],
                    "nativeOutcome": {"kind": "complete_success"},
                }
                with self.assertRaises(admission.measurement_report.ReportError):
                    admission.measurement_report.validate_native_outcome(record)

    def test_report_parser_requires_cancel_stage_for_cancelled_outcome(self):
        record = {
            "operation": "AllActiveLibraryMembership",
            "terminalStatus": "Cancelled and executor reused",
            "valid": True,
            "invalidationReasons": [],
            "nativeOutcome": {
                "kind": "typed_failure",
                "failureCode": "Cancelled",
                "failureStage": "Read",
            },
        }

        with self.assertRaises(admission.measurement_report.ReportError):
            admission.measurement_report.validate_native_outcome(record)

    def test_report_parser_accepts_scoped_history_cancellation_outcome(self):
        record = {
            "operation": "RetainedHistorySnapshotCancellation",
            "terminalStatus": "Cancelled and executor reused",
            "valid": True,
            "invalidationReasons": [],
            "nativeOutcome": {
                "kind": "typed_failure",
                "failureCode": "Cancelled",
                "failureStage": "Cancel",
            },
        }

        self.assertEqual(
            "typed_failure", admission.measurement_report.validate_native_outcome(record)
        )

    def test_parser_valid_cleanup_incomplete_outcome_is_not_reclassified(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            _rebind_method_fixture(output, row, host_record, "readiness")
            sample_path = output / "instrumentation-files" / "sample.jsonl"
            sample = json.loads(sample_path.read_text().splitlines()[0])
            sample.update(
                {
                    "terminalStatus": "Measurement incomplete; native work remains quarantined",
                    "valid": False,
                    "invalidationReasons": ["native_operation_incomplete"],
                    "nativeOutcome": {
                        "kind": "native_cleanup_incomplete",
                        "workerQuarantined": True,
                        "activePhaseAtCollection": "sql",
                        "cancellationGateWaiting": False,
                        "configuredDeadlineMs": 500,
                        "elapsedMs": 500,
                    },
                }
            )
            raw_bytes = (json.dumps(sample, sort_keys=True) + "\n").encode()
            sample_path.write_bytes(raw_bytes)
            report_path = output / "sample.jsonl.report.json"
            report = json.loads(report_path.read_text())
            report["samples"] = [sample]
            report["groups"] = [
                {
                    "nativeOutcomeKind": "native_cleanup_incomplete",
                    "terminalStatus": sample["terminalStatus"],
                }
            ]
            report_bytes = _write_json(report_path, report)
            result_path = output / "result.json"
            result = json.loads(result_path.read_text())
            result["sampleValidation"][0].update(
                {
                    "valid": False,
                    "validationErrors": ["native_cleanup_incomplete"],
                    "sampleSha256": _digest(raw_bytes),
                    "reportSha256": _digest(report_bytes),
                }
            )
            _write_json(result_path, result)

            validation = _validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertEqual(
            validation["native_outcome_counts"], {"native_cleanup_incomplete": 1}
        )
        self.assertNotIn("native_terminal_outcome_mismatch", validation["issues"])
        self.assertIn("sample_contract_mismatch", validation["issues"])

    def test_clean_install_with_zero_initial_processes_is_admitted(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            _set_initial_process_count(output, count=0, total_processes=479)
            logcat_path = output / "logcat-evidence.json"
            logcat = json.loads(logcat_path.read_text())
            logcat["targetEntryCount"] = 222
            logcat["timestampedEntryCount"] = 627
            _write_json(logcat_path, logcat)
            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertEqual(result["result"], "PASS", result["issues"])
        self.assertEqual(result["process_snapshot_identity_count"], 0)

    def test_one_process_at_the_pre_instrumentation_boundary_is_admitted(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = self._validate(Path(temporary))

        self.assertEqual(result["result"], "PASS", result["issues"])
        self.assertEqual(result["process_snapshot_identity_count"], 1)

    def test_multiple_initial_processes_are_rejected_when_counts_agree(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            _set_initial_process_count(output, count=2, total_processes=479)
            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertIn("process_snapshot_identity_ambiguous", result["issues"])

    def test_process_counts_must_match_the_complete_snapshot(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            _set_initial_process_count(output, count=2, total_processes=4)
            process_path = output / "process-snapshot-evidence.json"
            process = json.loads(process_path.read_text())
            process["atInvocationBoundary"]["matchedProcessCount"] = 1
            _write_json(process_path, process)
            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertIn("process_snapshot_identity_ambiguous", result["issues"])

    def test_zero_initial_processes_require_invocation_scoped_attribution(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            _set_initial_process_count(output, count=0, total_processes=479)
            logcat_path = output / "logcat-evidence.json"
            logcat = json.loads(logcat_path.read_text())
            logcat["targetEntryCount"] = 0
            _write_json(logcat_path, logcat)
            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertIn("process_snapshot_identity_ambiguous", result["issues"])

    def test_all_formal_rows_pass_the_outer_admission_contract_offline(self):
        plan_path = (
            ROOT
            / "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
            "measurements/candidate-635d0bf7/formal-20261130T065638Z/session-plan.json"
        )
        plan = json.loads(plan_path.read_text())
        self.assertEqual(len(plan["formal_invocations"]), 24)
        self.assertEqual(
            sum(row["expectedRecords"] for row in plan["formal_invocations"]), 330
        )

        with tempfile.TemporaryDirectory() as temporary:
            for index, planned_row in enumerate(plan["formal_invocations"], 1):
                with self.subTest(index=index, method=planned_row["method"]):
                    repo, output, row, host_record, serial = _fixture(
                        Path(temporary) / f"invocation-{index:02d}"
                    )
                    row["phase"] = planned_row["phase"]
                    row["maxTraceFiles"] = planned_row["maxTraceFiles"]
                    _rebind_method_fixture(
                        output,
                        row,
                        host_record,
                        planned_row["method"],
                        profile=planned_row["profile"],
                        sample_count=planned_row["expectedRecords"],
                        sample_counts=planned_row.get("counts"),
                    )
                    result = _validate_invocation(
                        repo, planned_row, output, host_record, serial
                    )
                    self.assertEqual(
                        result["actual_samples"], planned_row["expectedRecords"]
                    )
                    self.assertEqual(result["result"], "PASS", result["issues"])

    def test_execution_driver_rejects_formal_matrix_shape_drift(self):
        plan_path = (
            ROOT
            / "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
            "measurements/candidate-635d0bf7/formal-20261130T065638Z/session-plan.json"
        )
        plan = json.loads(plan_path.read_text())
        validator = getattr(SESSION_DRIVER, "formal_matrix_issues", None)
        self.assertTrue(callable(validator), "the driver must expose its matrix admission check")
        self.assertEqual(validator(plan), [])

        changed = deepcopy(plan)
        changed["formal_invocations"][0]["counts"]["freshSamples"] = 4
        self.assertIn(
            "formal_invocation_shape_mismatch",
            validator(changed),
        )
        changed = deepcopy(plan)
        changed["formal_invocations"][0], changed["formal_invocations"][1] = (
            changed["formal_invocations"][1],
            changed["formal_invocations"][0],
        )
        self.assertIn("formal_invocation_shape_mismatch", validator(changed))
        changed = deepcopy(plan)
        changed["formal_invocations"][0]["maxTraceFiles"] = 16
        self.assertIn("formal_invocation_shape_mismatch", validator(changed))

    def test_execution_driver_maps_formal_outputs_to_a_new_run_root(self):
        resolver = getattr(SESSION_DRIVER, "formal_output_path", None)
        self.assertTrue(callable(resolver), "the driver must resolve outputs from the run root")

        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            run_root = (
                repo
                / SESSION_DRIVER.CANDIDATE_EVIDENCE_REL
                / "formal-replay-test"
            )
            row = {"output": "formal/representative/fresh-primary-01"}
            output = resolver(repo, run_root, row)
            historical = repo / SESSION_DRIVER.SESSION_REL / row["output"]

        self.assertEqual(output, run_root / row["output"])
        self.assertNotEqual(output, historical)
        with self.assertRaisesRegex(RuntimeError, "output path"):
            resolver(repo, run_root, {"output": "../outside"})
        with self.assertRaisesRegex(RuntimeError, "formal run root"):
            resolver(
                repo,
                repo / SESSION_DRIVER.SESSION_REL,
                {"output": "formal/representative/fresh-primary-01"},
            )

    def test_execution_driver_requires_current_preflight_and_a_new_run_root(self):
        with mock.patch.object(SESSION_DRIVER.sys, "argv", ["driver"]):
            with self.assertRaisesRegex(RuntimeError, "current preflight"):
                SESSION_DRIVER.main()

        with tempfile.TemporaryDirectory():
            preflight_path = (
                Path.cwd()
                / SESSION_DRIVER.CANDIDATE_EVIDENCE_REL
                / "preflight-for-driver-test.json"
            )
            with (
                mock.patch.object(
                    SESSION_DRIVER,
                    "load_and_check",
                    return_value=(
                        Path.cwd() / SESSION_DRIVER.SESSION_REL,
                        {"formal_invocations": []},
                        "private-serial-sentinel",
                        "baseline",
                        "pinned-hash",
                    ),
            ) as load,
                mock.patch.object(
                    SESSION_DRIVER.sys,
                    "argv",
                    ["driver", "--current-preflight-record", str(preflight_path)],
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "new run output root"):
                    SESSION_DRIVER.main()
            self.assertTrue(load.call_args.kwargs["require_fresh_preflight"])

    def test_package_preflight_and_restoration_share_the_maintained_normalizer(self):
        baseline = (
            "package:/data/app/~~x==/com.example.reader-A==/base.apk="
            "com.example.reader\r\n"
            "package:/system/priv-app/Settings/android.apk=android\r\n"
        )
        installed = (
            "package:com.example.reader\n"
            "package:android\n"
            "package:com.argusromtoolkit.argus.observermeasurement\n"
            "package:com.argusromtoolkit.observermeasurement\n"
        )
        baseline_hash = _digest(baseline.encode())
        installed_evidence = admission.session_package_inventory_evidence(
            baseline,
            installed,
            expected_additions=admission.MEASUREMENT_PACKAGE_IDS,
            pinned_baseline_sha256=baseline_hash,
        )
        restored_evidence = admission.session_package_inventory_evidence(
            baseline,
            "package:android\npackage:com.example.reader\n",
            expected_additions=frozenset(),
            pinned_baseline_sha256=baseline_hash,
        )

        self.assertEqual(installed_evidence["result"], "PASS")
        self.assertEqual(installed_evidence["missing_baseline_count"], 0)
        self.assertEqual(installed_evidence["unexpected_count"], 2)
        self.assertEqual(admission.restoration_inventory_issues(
            restored_evidence, pinned_baseline_sha256=baseline_hash
        ), [])

    def test_malformed_package_inventory_fails_closed(self):
        baseline = "package:android\n"
        malformed = "package:android\npackage:android\n"
        evidence = admission.session_package_inventory_evidence(
            baseline,
            malformed,
            expected_additions=frozenset(),
            pinned_baseline_sha256=_digest(baseline.encode()),
        )

        self.assertEqual(evidence["result"], "FAIL")
        self.assertEqual(evidence["reason"], "inventory_malformed_or_invalid")

    def test_preflight_ignores_aggregate_metadata_but_requires_each_named_result(self):
        checks = {name: True for name in admission.PREFLIGHT_REQUIRED_CHECKS}
        checks["all_required_checks_pass"] = False
        self.assertEqual(admission.preflight_check_issues(checks), [])

        checks["usb_powered"] = False
        self.assertIn(
            "preflight_substantive_check_failed",
            admission.preflight_check_issues(checks),
        )

        del checks["usb_powered"]
        self.assertIn(
            "preflight_substantive_check_missing",
            admission.preflight_check_issues(checks),
        )

    def test_preflight_record_checks_package_evidence_and_candidate_binding(self):
        baseline = "package:/system/priv-app/Settings/android.apk=android\n"
        installed = (
            "package:android\n"
            "package:com.argusromtoolkit.argus.observermeasurement\n"
            "package:com.argusromtoolkit.observermeasurement\n"
        )
        baseline_hash = _digest(baseline.encode())
        record = {
            "result": "PASS",
            "candidate_source_fingerprint": "candidate",
            "policy_pin": "policy",
            "device_mutation_performed": False,
            "device_serial_recorded": False,
            "checks": {
                **{name: True for name in admission.PREFLIGHT_REQUIRED_CHECKS},
                "all_required_checks_pass": False,
            },
            "package_inventory": admission.session_package_inventory_evidence(
                baseline,
                installed,
                expected_additions=admission.MEASUREMENT_PACKAGE_IDS,
                pinned_baseline_sha256=baseline_hash,
            ),
        }

        self.assertEqual(
            admission.preflight_record_issues(
                record,
                candidate="candidate",
                policy_pin="policy",
                pinned_baseline_sha256=baseline_hash,
            ),
            [],
        )
        self.assertIn(
            "preflight_candidate_or_policy_mismatch",
            admission.preflight_record_issues(
                record,
                candidate="different-candidate",
                policy_pin="policy",
                pinned_baseline_sha256=baseline_hash,
            ),
        )

    def test_invocation_rejects_undercomputed_instrumentation_timeout(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            policy = smoke.DEFAULT_TIMEOUT_POLICY
            command_path = output / "command.json"
            command = json.loads(command_path.read_text())
            command.update(
                {
                    "timeoutSeconds": 100,
                    "effectiveInstrumentationTimeoutSeconds": 100,
                    "hostInvocationDeadlineSeconds": (
                        smoke.host_invocation_timeout_seconds(100, policy)
                    ),
                    "evidenceCollectionTimeoutSeconds": (
                        smoke.EVIDENCE_COLLECTION_TIMEOUT_SECONDS
                    ),
                    "timeoutPolicy": policy.evidence(),
                }
            )
            host_record["native_request_budget_seconds"] = (
                policy.native_request_budget_seconds
            )
            _write_json(command_path, command)
            result = _validate_invocation(
                repo, row, output, host_record, serial
            )

        self.assertIn("instrumentation_timeout_not_composed", result["issues"])

    def test_execution_driver_preflight_uses_named_checks_and_inventory_helper(self):
        baseline = "package:/system/priv-app/Settings/android.apk=android\n"
        live = (
            "package:android\n"
            "package:com.argusromtoolkit.argus.observermeasurement\n"
            "package:com.argusromtoolkit.observermeasurement\n"
        )
        baseline_hash = _digest(baseline.encode())
        record = {
            "result": "PASS",
            "candidate_source_fingerprint": "635d0bf7dcf7f12bf1d87355484de8f2be6640b72ac9106e6625a1ee7c441478",
            "policy_pin": "2026.11.25",
            "device_mutation_performed": False,
            "device_serial_recorded": False,
            "checks": {
                **{name: True for name in admission.PREFLIGHT_REQUIRED_CHECKS},
                "all_required_checks_pass": False,
            },
            "package_inventory": SESSION_DRIVER.preflight_inventory_evidence(
                baseline, live, baseline_hash
            ),
        }
        now = SESSION_DRIVER.datetime(2026, 12, 1, 12, 0, tzinfo=SESSION_DRIVER.timezone.utc)
        record["recorded_at_utc"] = now.isoformat()

        self.assertEqual(
            SESSION_DRIVER.admit_live_preflight(record, baseline_hash, now_utc=now), []
        )
        record.pop("recorded_at_utc")
        self.assertIn(
            "preflight_record_timestamp_invalid",
            SESSION_DRIVER.admit_live_preflight(record, baseline_hash, now_utc=now),
        )
        record["recorded_at_utc"] = (
            now - SESSION_DRIVER.LIVE_PREFLIGHT_MAX_AGE - SESSION_DRIVER.timedelta(seconds=1)
        ).isoformat()
        self.assertIn(
            "preflight_record_stale",
            SESSION_DRIVER.admit_live_preflight(record, baseline_hash, now_utc=now),
        )
        record["recorded_at_utc"] = (now + SESSION_DRIVER.timedelta(minutes=2)).isoformat()
        self.assertIn(
            "preflight_record_timestamp_in_future",
            SESSION_DRIVER.admit_live_preflight(record, baseline_hash, now_utc=now),
        )
        record["recorded_at_utc"] = now.isoformat()
        record["checks"]["usb_powered"] = False
        self.assertIn(
            "preflight_substantive_check_failed",
            SESSION_DRIVER.admit_live_preflight(record, baseline_hash, now_utc=now),
        )

    def test_post_install_receipt_requires_both_baseline_matched_protected_paths(self):
        baseline = (
            "package:android\n"
            "package:com.argusromtoolkit.argus\n"
            "package:com.argusromtoolkit.argus.qualification\n"
        )
        installed = baseline + "".join(
            f"package:{package}\n"
            for package in sorted(admission.MEASUREMENT_PACKAGE_IDS)
        )
        baseline_hash = _digest(baseline.encode())
        now = SESSION_DRIVER.datetime(
            2026, 12, 2, 12, 0, tzinfo=SESSION_DRIVER.timezone.utc
        )
        source_root = Path(__file__).resolve().parents[1]
        v14_directory = source_root / (
            "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
            "measurements/candidate-635d0bf7/formal-20261130T065638Z/host-tools/"
            "stress-fixture-progress-20261202-admission-v14"
        )
        preflight_driver_path = (
            v14_directory / "characterization-driver-progress-continuation-v14.py"
        )
        preflight_producer_path = (
            v14_directory / "stress-fixture-progress-preflight-v14.py"
        )

        def load_module(name, path):
            spec = importlib.util.spec_from_file_location(name, path)
            self.assertIsNotNone(spec)
            self.assertIsNotNone(spec.loader)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            return module

        preflight_driver_v14 = load_module(
            "issue76_characterization_driver_progress_v14",
            preflight_driver_path,
        )
        preflight_producer_v14 = load_module(
            "issue76_stress_fixture_preflight_v14",
            preflight_producer_path,
        )

        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            session = repo / (
                "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
                "measurements/candidate-635d0bf7/formal-20261130T065638Z"
            )
            session.mkdir(parents=True)
            receipt_path = session / "install-crash-attribution-test.json"
            command_evidence = {
                label: {
                    "exit_code": 0,
                    "stdout_sha256": "a" * 64,
                    "stderr_sha256": "b" * 64,
                }
                for label in preflight_driver_v14._ADMISSION.APPROVED_PREFLIGHT_COMMAND_LABELS
            }
            receipt = preflight_producer_v14.build_installation_record(command_evidence)
            _write_json(receipt_path, receipt)
            receipt_digest = _digest(receipt_path.read_bytes())
            expected_producer_sha256 = preflight_driver_v14.sha256(
                preflight_producer_path
            )
            record = {
                "result": "PASS",
                "candidate_source_fingerprint": (
                    "635d0bf7dcf7f12bf1d87355484de8f2be6640b72ac9106e6625a1ee7c441478"
                ),
                "policy_pin": "2026.11.25",
                "recorded_at_utc": now.isoformat(),
                "device_mutation_performed": True,
                "device_serial_recorded": False,
                "installation_record_path": receipt_path.relative_to(repo).as_posix(),
                "installation_record_sha256": receipt_digest,
                "preflight_producer_sha256": expected_producer_sha256,
                "checks": {
                    **{name: True for name in admission.PREFLIGHT_REQUIRED_CHECKS},
                    "all_required_checks_pass": False,
                },
                "package_inventory": admission.session_package_inventory_evidence(
                    baseline,
                    installed,
                    expected_additions=admission.MEASUREMENT_PACKAGE_IDS,
                    pinned_baseline_sha256=baseline_hash,
                ),
            }

            def admit():
                provenance = {
                    "reviewed_source_files": [
                        {
                            "path": preflight_driver_v14.PREFLIGHT_REL.as_posix(),
                            "sha256": expected_producer_sha256,
                        }
                    ]
                }
                with mock.patch.object(
                    preflight_driver_v14,
                    "verify_source_provenance",
                    return_value=provenance,
                ):
                    return preflight_driver_v14.admit_live_preflight(
                        record,
                        baseline_hash,
                        now_utc=now,
                        repo=repo,
                    )

            self.assertEqual(admit(), [])

            baseline_matched_path_status = deepcopy(receipt)
            for label in ("path_ordinary", "path_qualification"):
                baseline_matched_path_status["command_evidence"][label]["exit_code"] = 1
            _write_json(receipt_path, baseline_matched_path_status)
            record["installation_record_sha256"] = _digest(
                receipt_path.read_bytes()
            )
            self.assertEqual(admit(), [])

            raw_receipt = json.dumps(baseline_matched_path_status, sort_keys=True)
            duplicate_probe = (
                '"path_ordinary": {"exit_code": 0, "stdout_sha256": "'
                + "a" * 64
                + '", "stderr_sha256": "'
                + "b" * 64
                + '"},'
            )
            self.assertIn('"path_ordinary":', raw_receipt)
            raw_receipt = raw_receipt.replace(
                '"path_ordinary":', duplicate_probe + '"path_ordinary":', 1
            )
            receipt_path.write_text(raw_receipt, encoding="utf-8")
            record["installation_record_sha256"] = _digest(
                receipt_path.read_bytes()
            )
            self.assertIn("preflight_installation_record_invalid", admit())
            _write_json(receipt_path, baseline_matched_path_status)
            record["installation_record_sha256"] = _digest(
                receipt_path.read_bytes()
            )

            record["checks"]["ordinary_package_path_unchanged"] = False
            self.assertIn(
                "preflight_substantive_check_failed",
                admit(),
            )
            record["checks"]["ordinary_package_path_unchanged"] = True

            record["checks"]["qualification_package_path_unchanged"] = False
            self.assertIn(
                "preflight_substantive_check_failed",
                admit(),
            )
            record["checks"]["qualification_package_path_unchanged"] = True

            del record["checks"]["qualification_package_path_unchanged"]
            self.assertIn("preflight_substantive_check_missing", admit())
            record["checks"]["qualification_package_path_unchanged"] = True

            for label in ("path_ordinary", "path_qualification"):
                unexpected_path_status = deepcopy(baseline_matched_path_status)
                unexpected_path_status["command_evidence"][label]["exit_code"] = 2
                _write_json(receipt_path, unexpected_path_status)
                record["installation_record_sha256"] = _digest(
                    receipt_path.read_bytes()
                )
                self.assertIn("preflight_installation_record_invalid", admit())

            incomplete_command_evidence = deepcopy(baseline_matched_path_status)
            del incomplete_command_evidence["command_evidence"]["path_qualification"]
            _write_json(receipt_path, incomplete_command_evidence)
            record["installation_record_sha256"] = _digest(
                receipt_path.read_bytes()
            )
            self.assertIn("preflight_installation_record_invalid", admit())

            unapproved_failure = deepcopy(baseline_matched_path_status)
            unapproved_failure["command_evidence"]["install_measurement"]["exit_code"] = 1
            _write_json(receipt_path, unapproved_failure)
            record["installation_record_sha256"] = _digest(
                receipt_path.read_bytes()
            )
            self.assertIn("preflight_installation_record_invalid", admit())

            _write_json(receipt_path, receipt)
            record["installation_record_sha256"] = receipt_digest

            unexpected_mutation_receipt = deepcopy(receipt)
            unexpected_mutation_receipt["command_evidence"]["pm_clear_measurement"] = {
                "exit_code": 0,
                "stdout_sha256": "d" * 64,
                "stderr_sha256": "e" * 64,
            }
            _write_json(receipt_path, unexpected_mutation_receipt)
            record["installation_record_sha256"] = _digest(
                receipt_path.read_bytes()
            )
            self.assertIn("preflight_installation_record_invalid", admit())

            record["installation_record_sha256"] = receipt_digest
            record["preflight_producer_sha256"] = "0" * 64
            _write_json(receipt_path, receipt)
            record["installation_record_sha256"] = receipt_digest
            self.assertIn("preflight_installation_record_invalid", admit())

            record["preflight_producer_sha256"] = expected_producer_sha256
            record["installation_record_sha256"] = "f" * 64
            self.assertIn("preflight_installation_record_invalid", admit())

            record["installation_record_sha256"] = receipt_digest
            record["installation_record_path"] = "../outside/install-crash-attribution.json"
            self.assertIn("preflight_installation_record_invalid", admit())

    def test_actual_preflight_producer_admits_mocked_device_evidence(self):
        from types import SimpleNamespace

        source_root = Path(__file__).resolve().parents[1]
        session_relative = Path(
            "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
            "measurements/candidate-635d0bf7/formal-20261130T065638Z"
        )
        v14_directory = source_root / session_relative / "host-tools/"
        v14_directory /= "stress-fixture-progress-20261202-admission-v14"
        driver_path = v14_directory / "characterization-driver-progress-continuation-v14.py"
        producer_path = v14_directory / "stress-fixture-progress-preflight-v14.py"

        def load_module(name, path):
            spec = importlib.util.spec_from_file_location(name, path)
            self.assertIsNotNone(spec)
            self.assertIsNotNone(spec.loader)
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            return module

        driver = load_module("issue76_characterization_driver_v14_integration", driver_path)
        producer = load_module("issue76_stress_preflight_v14_integration", producer_path)
        sha = lambda data: hashlib.sha256(data).hexdigest()
        digest_text = lambda text: sha(text.encode())

        baseline = (
            "package:android\n"
            "package:com.argusromtoolkit.argus\n"
            "package:com.argusromtoolkit.argus.qualification\n"
        )
        baseline_hash = digest_text(baseline)
        serial = "TEST_SERIAL_ONLY"
        signer = "85b9cb0cc6d2e790abb052a9b3ae9eb5889f331bab39cacba4b5a169a96df28c"
        measurement_bytes = b"measurement artifact fixture"
        instrumentation_bytes = b"instrumentation artifact fixture"
        measurement_hash = sha(measurement_bytes)
        instrumentation_hash = sha(instrumentation_bytes)
        package_measurement = "com.argusromtoolkit.argus.observermeasurement"
        package_instrumentation = "com.argusromtoolkit.observermeasurement"
        package_baseline = baseline
        package_installed = baseline + (
            f"package:{package_measurement}\npackage:{package_instrumentation}\n"
        )
        operation_outputs = {
            "current_user": "0\n",
            "setting_airplane_mode_on": "0\n",
            "setting_low_power": "0\n",
            "setting_mobile_data": "1\n",
            "setting_wifi_on": "1\n",
            "permissions_measurement": "requested permissions: measurement\n",
            "permissions_instrumentation": "requested permissions: instrumentation\n",
        }
        protected_stderr = {
            "path_ordinary": "Error: package path is absent\n",
            "path_qualification": "Error: package path is absent\n",
        }
        device_evidence = {
            name: {
                "exit_code": 0,
                "stdout_sha256": digest_text(output),
                "stderr_sha256": digest_text(""),
            }
            for name, output in operation_outputs.items()
        }
        for name, stderr in protected_stderr.items():
            device_evidence[name] = {
                "exit_code": 1,
                "stdout_sha256": digest_text(""),
                "stderr_sha256": digest_text(stderr),
            }
        old_reference = {
            "model_alias_evidence_sha256": "a" * 64,
            "device_command_evidence": device_evidence,
        }

        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            session = repo / session_relative
            session.mkdir(parents=True)
            (session / "session-plan.json").write_text("{}\n", encoding="utf-8")
            restoration = session / "verified-restoration.json"
            restoration.write_text("{}\n", encoding="utf-8")
            old_path = session / "operating-reference.json"
            old_path.write_text(json.dumps(old_reference), encoding="utf-8")
            driver.OPERATING_REFERENCE_FILENAME = old_path.name
            driver.OPERATING_REFERENCE_SHA256 = sha(old_path.read_bytes())

            provenance_path = session / "source-provenance-v12.json"
            provenance_bytes = b"synthetic source provenance for offline integration"
            provenance_path.write_bytes(provenance_bytes)
            producer.PROVENANCE_PATH = provenance_path
            producer.SESSION_DIR = session
            producer.FORMAL_DRIVER_PATH = driver_path
            producer.FORMAL_DRIVER_SHA256 = sha(driver_path.read_bytes())

            artifact_parent = (
                repo / "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
                "artifacts/candidate-635d0bf7"
            )
            measurement_path = artifact_parent / "stress-fixture-progress-v2/measurement.apk"
            instrumentation_path = artifact_parent / "instrumentation.apk"
            measurement_path.parent.mkdir(parents=True)
            measurement_path.write_bytes(measurement_bytes)
            instrumentation_path.write_bytes(instrumentation_bytes)

            plan = {
                "candidate_source_fingerprint": (
                    "635d0bf7dcf7f12bf1d87355484de8f2be6640b72ac9106e6625a1ee7c441478"
                ),
                "baseline": "1823686d39f72b6d5701a7f25bdeed83cdcf727b",
                "policy_pin": "2026.11.25",
                "measurement_artifact_sha256": measurement_hash,
                "instrumentation_artifact_sha256": instrumentation_hash,
                "signer_sha256": signer,
                "formal_invocations": [{"logical_id": "offline-preflight"}],
            }
            continuation = SimpleNamespace(
                PREVIOUS_ATTEMPT="previous-attempt",
                verify_prefix=lambda *args: None,
                recovery_paths=lambda *args: [restoration],
            )
            source_fingerprint = "c" * 64
            preflight_sha = sha(producer_path.read_bytes())
            synthetic_provenance = {
                "reviewed_source_files": [
                    {"path": driver.PREFLIGHT_REL.as_posix(), "sha256": preflight_sha}
                ]
            }

            driver.verify_source_provenance = lambda _repo: synthetic_provenance
            driver.correction_source_fingerprint = lambda _repo: source_fingerprint
            driver.verify_candidate_source_delta = lambda _repo: True
            driver.verify_measurement_build = lambda _repo: True
            driver.continuation_module = lambda: continuation
            driver.formal_output_path = lambda _repo, root, _row: root / "formal.jsonl"
            driver.validate_invocation = lambda *args: {"issues": []}

            def load_and_check(_repo, current_preflight_path=None, *, require_fresh_preflight=False):
                if current_preflight_path is not None:
                    current_path = Path(current_preflight_path)
                    record = json.loads(current_path.read_text(encoding="utf-8"))
                    issues = driver.admit_live_preflight(
                        record, baseline_hash, repo=repo
                    )
                    self.assertEqual(issues, [])
                    self.assertTrue(require_fresh_preflight)
                return session, plan, serial, baseline, baseline_hash

            driver.load_and_check = load_and_check
            producer.load_driver = lambda _path: driver
            producer.verified_alias = lambda _private, _alias_digest, selected_serial: {
                "serial": selected_serial,
                "api": "31",
                "fingerprint": "test/fingerprint",
                "model": "KONKR Pocket Advance alias",
            }
            inventory_calls = 0
            protected_path_calls = []
            command_calls = []

            def fake_run(argv, **_kwargs):
                nonlocal inventory_calls
                args = [str(value) for value in argv]
                command_calls.append(args)

                def done(code=0, stdout="", stderr=""):
                    return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)

                if args[0].endswith("/adb") and args[1:] == ["devices"]:
                    return done(stdout=f"List of devices attached\n{serial}\tdevice\n")
                if "pull" in args:
                    target = Path(args[-1])
                    target.write_bytes(
                        measurement_bytes if "measurement.apk" in str(target)
                        else instrumentation_bytes
                    )
                    return done(stdout="1 file pulled\n")
                if args[0].endswith("/aapt") and args[1:3] == ["dump", "badging"]:
                    package = package_instrumentation if "instrumentation.apk" in args[-1] else package_measurement
                    return done(stdout=f"package: name='{package}' versionCode='1'\n")
                if args[0].endswith("/aapt") and args[1:3] == ["dump", "permissions"]:
                    kind = "instrumentation" if "instrumentation.apk" in args[-1] else "measurement"
                    return done(stdout=operation_outputs[f"permissions_{kind}"])
                if args[0].endswith("/apksigner"):
                    return done(stdout=f"Signer #1 certificate SHA-256 digest: {signer}\n")
                if "install" in args or ("appops" in args and "set" in args):
                    return done()
                if "shell" in args:
                    shell = args[args.index("shell") + 1:]
                    if shell[:1] == ["getprop"]:
                        return done(stdout={
                            "ro.build.version.sdk": "31\n",
                            "ro.build.fingerprint": "test/fingerprint\n",
                            "ro.product.model": "KONKR Pocket Advance alias\n",
                        }[shell[1]])
                    if shell[:2] == ["am", "get-current-user"]:
                        return done(stdout=operation_outputs["current_user"])
                    if shell[:2] == ["settings", "get"]:
                        return done(stdout=operation_outputs[f"setting_{shell[-1]}"])
                    if shell[:1] == ["dumpsys"] and shell[1:2] == ["battery"]:
                        return done(stdout="USB powered: true\n")
                    if shell[:1] == ["dumpsys"] and shell[1:2] == ["thermalservice"]:
                        return done(stdout="Thermal Status: 0\n")
                    if shell[:2] == ["pm", "path"]:
                        package = shell[2]
                        if package in ("com.argusromtoolkit.argus", "com.argusromtoolkit.argus.qualification"):
                            label = "path_ordinary" if package.endswith(".argus") else "path_qualification"
                            protected_path_calls.append(label)
                            return done(1, stderr=protected_stderr[label])
                        return done(stdout=f"package:/data/app/{package}/base.apk\n")
                    if shell[:3] == ["pm", "list", "packages"]:
                        inventory_calls += 1
                        return done(stdout=package_baseline if inventory_calls == 1 else package_installed)
                    if shell[:2] == ["appops", "get"]:
                        if "--uid" in shell:
                            return done(stdout="No operations.\n")
                        return done(stdout="MANAGE_EXTERNAL_STORAGE: allow\n")
                if args[0] == sys.executable:
                    return done()
                raise AssertionError(f"unexpected mocked preflight command: {args}")

            with (
                mock.patch.object(producer.subprocess, "run", side_effect=fake_run),
                mock.patch.object(Path, "home", return_value=repo / "fake-home"),
            ):
                result = producer.execute_preflight(
                    repo,
                    execute=True,
                    reviewed_source_fingerprint=source_fingerprint,
                    source_provenance_sha256=sha(provenance_bytes),
                )

            self.assertEqual(result, 0)
            self.assertEqual(
                protected_path_calls,
                ["path_ordinary", "path_qualification"] * 2,
            )
            self.assertEqual(inventory_calls, 2)
            preflight_records = list(session.glob("live-preflight-crash-attribution-*.json"))
            self.assertEqual(len(preflight_records), 1)
            admitted = json.loads(preflight_records[0].read_text(encoding="utf-8"))
            self.assertTrue(admitted["checks"]["ordinary_package_path_unchanged"])
            self.assertTrue(admitted["checks"]["qualification_package_path_unchanged"])
            install_path = repo / admitted["installation_record_path"]
            install_record = json.loads(install_path.read_text(encoding="utf-8"))
            self.assertEqual(
                install_record["command_evidence"]["path_ordinary"]["exit_code"], 1
            )
            self.assertEqual(
                install_record["command_evidence"]["path_qualification"]["exit_code"], 1
            )
            self.assertTrue(any("install" in call for call in command_calls))

    def test_preflight_evidence_paths_and_json_writer_preserve_existing_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            existing = Path(temporary) / "install-crash-attribution-existing.json"
            existing.write_text("historical evidence\n", encoding="utf-8")

            with self.assertRaisesRegex(
                RuntimeError, "planned preflight evidence path already exists"
            ):
                PREFLIGHT_PRODUCER.assert_new_evidence_paths([existing])

            with self.assertRaises(FileExistsError):
                PREFLIGHT_DRIVER.write_json(existing, {"result": "replacement"})
            self.assertEqual(existing.read_text(encoding="utf-8"), "historical evidence\n")

    def test_formal_aggregate_keeps_measurement_artifact_statistics_separate(self):
        from types import SimpleNamespace

        from scripts.test_observer_measurement_report import sample as report_sample

        prefix_samples = []
        for index in range(285):
            row = report_sample()
            row["checkpoints"][0]["pssKb"] = 400
            row["runId"] = f"prefix-{index}"
            row["sampleIndex"] = index
            prefix_samples.append(row)

        suffix_batches = {}
        suffix_rows = []
        for index, count in enumerate((12, 12, 12, 9), start=21):
            batch = []
            for sample_index in range(count):
                row = report_sample()
                row["checkpoints"][0]["pssKb"] = 900
                row["runId"] = f"suffix-{index}-{sample_index}"
                row["sampleIndex"] = sample_index
                batch.append(row)
            suffix_batches[index] = batch
            suffix_rows.append({"logicalInvocation": index, "expectedRecords": count})

        class Continuation:
            @staticmethod
            def add_samples(records, identities, samples):
                for row in samples:
                    identity = row["runId"]
                    if identity in identities:
                        raise AssertionError("duplicate test sample identity")
                    identities.add(identity)
                    records.append(row)

            @staticmethod
            def read_admitted(*args):
                row = args[2]
                return suffix_batches[row["logicalInvocation"]], row

        driver = SimpleNamespace(formal_output_path=lambda *args: Path("unused"))
        prefix_entries = [{"logicalInvocation": index} for index in range(1, 21)]
        with mock.patch.object(
            CONTINUATION_DRIVER, "_modules", return_value=(driver, Continuation)
        ), mock.patch.object(
            CONTINUATION_DRIVER,
            "_verified_prefix",
            return_value=(prefix_samples, prefix_entries, suffix_rows),
        ):
            report = CONTINUATION_DRIVER._aggregate(
                Path.cwd(),
                Path("unused-run-root"),
                {},
                {"measurement_artifact_sha256": "c" * 64},
                "synthetic-target",
            )

        self.assertFalse("groups" in report, "cohort report must not expose pooled statistics")
        cohorts = report["artifactCohorts"]
        prefix_stats = cohorts["preserved_prefix"]["report"]["groups"]
        suffix_stats = cohorts["resumed_suffix"]["report"]["groups"]
        prefix_pss = next(row for row in prefix_stats if row["metric"] == "baselinePssKb")
        suffix_pss = next(row for row in suffix_stats if row["metric"] == "baselinePssKb")
        self.assertEqual(prefix_pss["median"], 400)
        self.assertEqual(suffix_pss["median"], 900)
        self.assertEqual(report["formalSampleCount"], 330)
        self.assertEqual(
            report["crossCohortAggregation"]["status"], "NOT_AUTHORIZED"
        )

    def test_execution_driver_preserves_list_baseline_integrity_before_normalizing(self):
        baseline_lines = [
            " package:/data/app/~~x==/com.example.reader-B==/base.apk=com.example.reader ",
            "package:android",
        ]
        baseline_text = "\n".join(baseline_lines) + "\n"
        baseline_hash = _digest(baseline_text.encode())
        baseline_record = {
            "raw_inventory": baseline_lines,
            "integrity_sha256": baseline_hash,
        }

        reconstructed, pinned_hash = SESSION_DRIVER.verified_baseline_inventory(
            baseline_record
        )
        self.assertEqual(reconstructed, baseline_text)
        self.assertEqual(_digest(reconstructed.encode()), pinned_hash)

        live = (
            "package:android\n"
            "package:com.example.reader\n"
            "package:com.argusromtoolkit.argus.observermeasurement\n"
            "package:com.argusromtoolkit.observermeasurement\n"
        )
        package_evidence = SESSION_DRIVER.preflight_inventory_evidence(
            reconstructed, live, pinned_hash
        )
        self.assertEqual(package_evidence["result"], "PASS")

        baseline_record["integrity_sha256"] = "0" * 64
        with self.assertRaisesRegex(RuntimeError, "baseline integrity"):
            SESSION_DRIVER.verified_baseline_inventory(baseline_record)

    def test_execution_driver_keeps_host_tools_out_of_application_source_admission(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            host_tool = repo / "scripts" / "observer_measurement_report.py"
            app_source = repo / "app" / "Observer.kt"
            host_tool.parent.mkdir(parents=True)
            app_source.parent.mkdir(parents=True)
            host_tool.write_text("current host parser\n")
            app_source.write_text("application source v1\n")
            inventory = [
                {
                    "path": "scripts/observer_measurement_report.py",
                    "bytes": 1,
                    "sha256": "0" * 64,
                    "status": "??",
                },
                {
                    "path": "app/Observer.kt",
                    "bytes": len(app_source.read_bytes()),
                    "sha256": _digest(app_source.read_bytes()),
                    "status": " M",
                },
            ]

            issues = SESSION_DRIVER.application_source_inventory_issues(repo, inventory)
            self.assertEqual(issues, [])

            app_source.write_text("application source changed\n")
            issues = SESSION_DRIVER.application_source_inventory_issues(repo, inventory)

        self.assertEqual(issues, ["candidate_application_source_changed"])

    def test_execution_driver_binds_host_tool_identity_separately(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            source_paths = (
                "scripts/observer_measurement_characterization.py",
                "scripts/observer_measurement_report.py",
                "scripts/observer_measurement_smoke.py",
                "scripts/test_observer_measurement_characterization.py",
                "scripts/test_observer_measurement_report.py",
                "scripts/test_observer_measurement_smoke.py",
                "scripts/android_qualification/physical/package_inventory.py",
                "scripts/android_qualification/physical/test_package_inventory.py",
                DRIVER_PATH.relative_to(ROOT).as_posix(),
            )
            entries = []
            for index, relative in enumerate(source_paths):
                path = repo / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                payload = f"source {index}\n".encode()
                path.write_bytes(payload)
                entries.append(
                    {
                        "path": relative,
                        "bytes": len(payload),
                        "sha256": _digest(payload),
                    }
                )
            record = {
                "result": "PASS",
                "candidate_source_fingerprint": "635d0bf7dcf7f12bf1d87355484de8f2be6640b72ac9106e6625a1ee7c441478",
                "baseline": "1823686d39f72b6d5701a7f25bdeed83cdcf727b",
                "policy_pin": "2026.11.25",
                "device_serial_recorded": False,
                "sources": entries,
            }

            self.assertEqual(
                SESSION_DRIVER.host_source_provenance_issues(repo, record), []
            )
            (repo / source_paths[1]).write_text("changed host parser\n")
            issues = SESSION_DRIVER.host_source_provenance_issues(repo, record)

        self.assertEqual(issues, ["host_source_provenance_invalid"])

    def test_execution_driver_cleanup_uses_exact_restoration_comparison(self):
        baseline = (
            "package:/data/app/~~a==/com.example.reader-B==/base.apk="
            "com.example.reader\n"
            "package:/system/priv-app/Settings/android.apk=android\n"
        )
        baseline_hash = _digest(baseline.encode())
        restored = "package:android\npackage:com.example.reader\n"
        evidence, issues = SESSION_DRIVER.cleanup_inventory_evidence(
            baseline, restored, baseline_hash
        )
        self.assertEqual(evidence["result"], "PASS")
        self.assertEqual(issues, [])

        evidence, issues = SESSION_DRIVER.cleanup_inventory_evidence(
            baseline, "package:android\n", baseline_hash
        )
        self.assertEqual(evidence["result"], "FAIL")
        self.assertTrue(issues)

    def test_execution_driver_restores_only_measurement_packages_after_failure(self):
        baseline = "package:android\n"
        baseline_hash = _digest(baseline.encode())
        installed = (
            "package:android\n"
            "package:com.argusromtoolkit.argus.observermeasurement\n"
            "package:com.argusromtoolkit.observermeasurement\n"
        )
        inventory_outputs = iter((installed, installed, baseline))
        calls = []

        def command_runner(command, **kwargs):
            calls.append(command)
            if "uninstall" in command:
                return SESSION_DRIVER.subprocess.CompletedProcess(
                    command, 0, stdout="Success\n", stderr=""
                )
            if command[-6:] == ["shell", "pm", "list", "packages", "--user", "0"]:
                return SESSION_DRIVER.subprocess.CompletedProcess(
                    command, 0, stdout=next(inventory_outputs), stderr=""
                )
            raise AssertionError("unexpected device command")

        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            session = repo / "session"
            session.mkdir()
            plan = {
                "candidate_source_fingerprint": "635d0bf7dcf7f12bf1d87355484de8f2be6640b72ac9106e6625a1ee7c441478",
                "baseline": "1823686d39f72b6d5701a7f25bdeed83cdcf727b",
                "policy_pin": "2026.11.25",
                "measurement_artifact_sha256": "1" * 64,
                "instrumentation_artifact_sha256": "2" * 64,
                "signer_sha256": "3" * 64,
            }
            with mock.patch.object(SESSION_DRIVER, "run_rows", return_value=-1) as run_rows:
                result = SESSION_DRIVER.run_formal_rows_with_cleanup(
                    repo,
                    session,
                    plan,
                    "private-device-sentinel",
                    [],
                    "formal",
                    baseline,
                    baseline_hash,
                    command_runner=command_runner,
                )

        self.assertEqual(result, -1)
        run_rows.assert_called_once()
        uninstall_packages = {
            command[-1] for command in calls if "uninstall" in command
        }
        self.assertEqual(uninstall_packages, set(SESSION_DRIVER.MEASUREMENT_PACKAGE_IDS))
        self.assertTrue(all("private-device-sentinel" in command for command in calls))

    def test_execution_driver_requires_every_planned_pilot_row(self):
        plan = {
            "pilot_invocations": [
                {
                    "profile": "representative-proposed" if index < 4 else "stress-proposed",
                    "method": f"method-{index}",
                    "output": f"pilot/{index}",
                    "expectedRecords": 1,
                }
                for index in range(9)
            ]
        }

        SESSION_DRIVER.require_all_pilots_admitted(plan, plan["pilot_invocations"])
        with self.assertRaisesRegex(RuntimeError, "all nine pilot rows"):
            SESSION_DRIVER.require_all_pilots_admitted(
                plan, plan["pilot_invocations"][:-1]
            )
        with self.assertRaisesRegex(RuntimeError, "all nine pilot rows"):
            SESSION_DRIVER.require_all_pilots_admitted(
                plan, plan["pilot_invocations"][:-1] + [plan["pilot_invocations"][0]]
            )

    def test_execution_driver_accepts_replay_bound_stress_diagnostic_host_record(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            session = repo / "session"
            session.mkdir()
            host_result_path = session / "host-result.json"
            host_output_path = session / "host.log"
            host_output_path.write_text("instrumentation completed\n")
            host_result_path.write_text("preserved host result\n")
            row = {"output": "pilot/stress/diagnostics-01"}
            expected_output = SESSION_DRIVER.session_path(repo, row["output"])
            host_result = {
                "output_path": str(expected_output.relative_to(repo)),
                "host_output_path": host_output_path.name,
                "host_output_sha256": _digest(host_output_path.read_bytes()),
            }
            corrected_validation = {
                "replay_host_record_source_path": str(host_result_path.relative_to(repo)),
                "replay_host_record_source_sha256": _digest(host_result_path.read_bytes()),
            }

            self.assertTrue(
                SESSION_DRIVER.stress_diagnostics_host_evidence_matches(
                    repo,
                    session,
                    row,
                    corrected_validation,
                    host_result_path,
                    host_result,
                )
            )

            corrected_validation["replay_host_record_source_sha256"] = "0" * 64
            self.assertFalse(
                SESSION_DRIVER.stress_diagnostics_host_evidence_matches(
                    repo,
                    session,
                    row,
                    corrected_validation,
                    host_result_path,
                    host_result,
                )
            )

    def test_execution_driver_binds_corrected_admission_to_unchanged_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo = Path(temporary)
            session = repo / "session"
            output = repo / "output"
            output.mkdir()
            sample = output / "sample.jsonl"
            sample.write_text("{}\n")
            file_manifest = {
                "sample.jsonl": {"bytes": sample.stat().st_size, "sha256": _digest(sample.read_bytes())}
            }
            manifest_sha256 = _digest(
                json.dumps(file_manifest, sort_keys=True, separators=(",", ":")).encode()
            )
            validator = repo / "validator.py"
            validator.write_text("validator source\n")
            original_path = session / "original-validation.json"
            original_bytes = _write_json(
                original_path,
                {
                    "result": "FAIL",
                    "checks": {"fixture_manifest_matches_warm_primary": False},
                    "candidate_source_fingerprint": "635d0bf7dcf7f12bf1d87355484de8f2be6640b72ac9106e6625a1ee7c441478",
                    "baseline": "1823686d39f72b6d5701a7f25bdeed83cdcf727b",
                    "policy_pin": "2026.11.25",
                    "profile": "representative-proposed",
                    "method": "instrumentationControlWarmed",
                    "sample_mode": "warm",
                    "device_serial_recorded": False,
                },
            )
            corrected_path = session / "corrected-validation.json"
            corrected = {
                "result": "PASS",
                "candidate_source_fingerprint": "635d0bf7dcf7f12bf1d87355484de8f2be6640b72ac9106e6625a1ee7c441478",
                "baseline": "1823686d39f72b6d5701a7f25bdeed83cdcf727b",
                "policy_pin": "2026.11.25",
                "profile": "representative-proposed",
                "method": "instrumentationControlWarmed",
                "sample_mode": "warm",
                "expected_samples": 1,
                "actual_samples": 1,
                "device_serial_recorded": False,
                "issues": [],
                "validator_sha256": _digest(validator.read_bytes()),
                "checks": {"outer_invocation_validation_passed": True},
                "file_manifest": file_manifest,
                "file_manifest_sha256": manifest_sha256,
            }
            _write_json(corrected_path, corrected)
            disposition_path = session / "admission-disposition.json"
            _write_json(
                disposition_path,
                {
                    "schema": "issue76-pilot-corrected-admission-v1",
                    "result": "PASS",
                    "candidate_source_fingerprint": "635d0bf7dcf7f12bf1d87355484de8f2be6640b72ac9106e6625a1ee7c441478",
                    "baseline": "1823686d39f72b6d5701a7f25bdeed83cdcf727b",
                    "policy_pin": "2026.11.25",
                    "profile": "representative-proposed",
                    "method": "instrumentationControlWarmed",
                    "sample_mode": "warm",
                    "expected_samples": 1,
                    "admitted_samples": 1,
                    "original_validation_path": "session/original-validation.json",
                    "original_validation_sha256": _digest(original_bytes),
                    "corrected_validation_path": "session/corrected-validation.json",
                    "corrected_validation_sha256": _digest(corrected_path.read_bytes()),
                    "validator_path": "validator.py",
                    "validator_sha256": _digest(validator.read_bytes()),
                    "output_path": "output",
                    "output_file_manifest_sha256": manifest_sha256,
                    "original_failed_check_names": ["fixture_manifest_matches_warm_primary"],
                    "checks": {
                        "original_failure_identity_matches": True,
                        "corrected_validation_passes": True,
                        "output_manifest_matches": True,
                        "validator_identity_matches": True,
                    },
                },
            )

            SESSION_DRIVER.validate_corrected_pilot_disposition(
                repo,
                session,
                "admission-disposition.json",
                "original-validation.json",
                "corrected-validation.json",
                validator,
                profile="representative-proposed",
                method="instrumentationControlWarmed",
                sample_mode="warm",
                expected_count=1,
                output=output,
                expected_original_validation_sha256=_digest(original_bytes),
                expected_original_check_failures={"fixture_manifest_matches_warm_primary"},
            )

            original_path.write_text("{}\n")
            with self.assertRaisesRegex(RuntimeError, "historical failure identity"):
                SESSION_DRIVER.validate_corrected_pilot_disposition(
                    repo,
                    session,
                    "admission-disposition.json",
                    "original-validation.json",
                    "corrected-validation.json",
                    validator,
                    profile="representative-proposed",
                    method="instrumentationControlWarmed",
                    sample_mode="warm",
                    expected_count=1,
                    output=output,
                    expected_original_validation_sha256=_digest(original_bytes),
                    expected_original_check_failures={"fixture_manifest_matches_warm_primary"},
                )

    def test_truncation_with_fixture_event_loss_blocks_admission(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            path = output / "logcat-evidence.json"
            logcat = json.loads(path.read_text())
            logcat["fixtureEventDroppedCount"] = 1
            logcat["fixtureEventReasonCodes"] = ["fixture_event_dropped"]
            _write_json(path, logcat)
            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertEqual(result["result"], "FAIL")
        self.assertIn("fixture_event_capture_incomplete", result["issues"])

    def test_truncation_with_collector_interruption_blocks_admission(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            path = output / "logcat-evidence.json"
            logcat = json.loads(path.read_text())
            logcat["stoppedByHarness"] = False
            logcat["reasonCodes"] = ["diagnostic_text_truncated", "capture_interrupted"]
            _write_json(path, logcat)
            result = _validate_invocation(repo, row, output, host_record, serial)

        self.assertEqual(result["result"], "FAIL")
        self.assertIn("logcat_capture_interrupted", result["issues"])

    def test_missing_or_ambiguous_process_identity_blocks_admission(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            (output / "process-snapshot-evidence.json").unlink()
            result = _validate_invocation(repo, row, output, host_record, serial)
        self.assertIn("process_snapshot_evidence_missing", result["issues"])

        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            path = output / "process-snapshot-evidence.json"
            process = json.loads(path.read_text())
            process["atInvocationBoundary"]["matchedProcessCount"] = 2
            _write_json(path, process)
            result = _validate_invocation(repo, row, output, host_record, serial)
        self.assertIn("process_snapshot_identity_ambiguous", result["issues"])

    def test_booleans_cannot_satisfy_mandatory_numeric_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            path = output / "logcat-evidence.json"
            logcat = json.loads(path.read_text())
            logcat["fixtureEventDroppedCount"] = False
            _write_json(path, logcat)
            result = _validate_invocation(repo, row, output, host_record, serial)
        self.assertIn("fixture_event_capture_incomplete", result["issues"])

        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            path = output / "process-snapshot-evidence.json"
            process = json.loads(path.read_text())
            process["atInvocationBoundary"]["matchedProcessCount"] = True
            _write_json(path, process)
            result = _validate_invocation(repo, row, output, host_record, serial)
        self.assertIn("process_snapshot_identity_ambiguous", result["issues"])

    def test_preserved_invocation_replay_rejects_changed_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            recorded = _validate_invocation(repo, row, output, host_record, serial)
            self.assertEqual(recorded["result"], "PASS")

            sample_path = next(output.glob("*.jsonl"))
            sample_path.write_bytes(sample_path.read_bytes() + b"\n")
            with self.assertRaisesRegex(ValueError, "preserved invocation evidence"):
                admission.verify_preserved_invocation(
                    repo,
                    row,
                    output,
                    host_record,
                    serial,
                    recorded,
                    expected_candidate_fingerprint=EXPECTED_CANDIDATE_SOURCE_FINGERPRINT,
                )

    def test_preserved_invocation_replay_accepts_unchanged_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            recorded = _validate_invocation(repo, row, output, host_record, serial)
            replayed = admission.verify_preserved_invocation(
                repo,
                row,
                output,
                host_record,
                serial,
                recorded,
                expected_candidate_fingerprint=EXPECTED_CANDIDATE_SOURCE_FINGERPRINT,
            )
        self.assertEqual(replayed, recorded)

    def test_preserved_invocation_replay_accepts_bound_historical_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            repo, output, row, host_record, serial = _fixture(Path(temporary))
            recorded = _validate_invocation(repo, row, output, host_record, serial)
            recorded.update(
                {
                    "schema": "observer-measurement-invocation-validation-v1",
                    "candidate_source_fingerprint": "635d0bf7dcf7f12bf1d87355484de8f2be6640b72ac9106e6625a1ee7c441478",
                    "host_output_sha256": "a" * 64,
                }
            )
            replayed = admission.verify_preserved_invocation(
                repo,
                row,
                output,
                host_record,
                serial,
                recorded,
                expected_candidate_fingerprint=EXPECTED_CANDIDATE_SOURCE_FINGERPRINT,
            )
        self.assertEqual(replayed["result"], "PASS")


if __name__ == "__main__":
    unittest.main()
