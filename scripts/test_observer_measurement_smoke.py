import io
import json
import re
import struct
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts import observer_measurement_smoke as smoke


def _bounded_result(
    args,
    returncode=0,
    stdout="",
    stderr="",
    *,
    timed_out=False,
    output_limit_streams=(),
    cleanup_complete=True,
):
    return smoke.BoundedProcessResult(
        list(args),
        returncode,
        stdout,
        stderr,
        timed_out,
        tuple(output_limit_streams),
        cleanup_complete,
    )


def _matrix_stage_is_valid(stage, expected_stage):
    """Parse each planned runner command and check its bounded sample contract."""
    invocations = stage.get("invocations")
    if (
        not isinstance(invocations, list)
        or not invocations
        or stage.get("invocation_count") != len(invocations)
    ):
        return False
    invocation_ids = set()
    output_directories = set()
    total_samples = 0
    for row in invocations:
        spec = smoke.ALL_TEST_METHODS.get(row.get("method"))
        if spec is None or row.get("maximum_advertised_traces") != smoke.MAX_ADVERTISED_PERFETTO_TRACES:
            return False
        invocation_id = row.get("id")
        if (
            not isinstance(invocation_id, str)
            or not invocation_id
            or invocation_id in invocation_ids
            or row.get("stage") != expected_stage
        ):
            return False
        output_directory = Path("$EVIDENCE_ROOT") / row["stage"] / invocation_id
        if output_directory in output_directories:
            return False
        command = row.get("command")
        if (
            not isinstance(command, list)
            or len(command) < 3
            or command[:2]
            != ["python3", "$TASK_WORKTREE/scripts/observer_measurement_smoke.py"]
        ):
            return False
        try:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                arguments = smoke.argument_parser().parse_args(command[2:])
            timeout_policy = smoke.timeout_policy_from_arguments(arguments)
        except SystemExit:
            return False
        except ValueError:
            return False
        counts = row.get("sample_arguments", {})
        parsed_counts = {
            "fresh_samples": arguments.fresh_samples,
            "warmed_samples": arguments.warmed_samples,
            "diagnostic_samples": arguments.diagnostic_samples,
        }
        if (
            arguments.method != row.get("method")
            or arguments.profile_id != row.get("profile_id")
            or parsed_counts != counts
            or arguments.serial != "$VERIFIED_B1_SERIAL"
            or arguments.output_dir != output_directory
            or not arguments.require_setup_diagnostics
            or row.get("sample_mode") != spec.sample_mode
        ):
            return False
        if arguments.timeout_seconds is None:
            try:
                arguments.timeout_seconds = smoke.minimum_instrumentation_timeout(
                    spec,
                    arguments.profile_id,
                    smoke.expected_sample_count(spec, arguments),
                    timeout_policy,
                )
            except ValueError:
                return False
        if smoke._configuration_error(arguments) is not None:
            return False
        expected = smoke.expected_sample_count(spec, arguments)
        if (
            row.get("expected_macrobenchmark_samples") != expected
            or expected > smoke.MAX_ADVERTISED_PERFETTO_TRACES
        ):
            return False
        invocation_ids.add(invocation_id)
        output_directories.add(output_directory)
        total_samples += expected
    declared_samples = stage.get(
        "total_macrobenchmark_samples", stage.get("macrobenchmark_sample_count")
    )
    return declared_samples == total_samples


def _fixture_progress_logcat(
    *,
    dropped_count: str | None = "0",
    failed_stage: bool = False,
    second_phase_without_elapsed: bool = False,
) -> str:
    """Build a complete setup trace with one selectable evidence defect."""
    environment = (
        "environmentCaptureVersion=1 processCpuTimeMs=100 "
        "processThreadCount=12 processReadBytes=1000 processWriteBytes=500 "
        "availableCpuCores=8 deviceCpuIdleTicks=200000 "
        "deviceCpuTotalTicks=500000 dataFreeBytes=4000000000 "
        "dataTotalBytes=64000000000 thermalStatus=0 wifiState=on"
    )
    lines = [
        "100.000 120 120 I ArgusObserverMeasure: "
        "state=runtime_ready polls=1 elapsedMs=200",
        "100.001 120 120 I ArgusObserverMeasure: "
        "state=fixture_setup_started phase=preparation "
        "profile=stress-proposed deadlineMs=1000",
        "100.002 120 120 I ArgusObserverMeasure: "
        "state=fixture_phase_started phase=preparation "
        "profile=stress-proposed progressCaptureVersion=1 "
        f"{environment} deadlineMs=1000",
        "100.003 120 120 I ArgusObserverMeasure: "
        "state=fixture_phase_progress phase=preparation "
        "profile=stress-proposed stage=membership_root_rows "
        "category=started eventSequence=1 completedCount=0 "
        "totalCount=1 elapsedMs=300",
        "100.004 120 120 I ArgusObserverMeasure: "
        "state=fixture_phase_progress phase=preparation "
        "profile=stress-proposed stage=membership_root_rows "
        "category=completed eventSequence=2 completedCount=1 "
        "totalCount=1 elapsedMs=400 stageElapsedMs=100",
    ]
    if failed_stage:
        lines.extend(
            (
                "100.005 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_progress phase=preparation "
                "profile=stress-proposed stage=fixture_verify_roots "
                "category=started eventSequence=3 completedCount=0 "
                "totalCount=1 elapsedMs=410",
                "100.006 120 120 E ArgusObserverMeasure: "
                "state=fixture_phase_progress phase=preparation "
                "profile=stress-proposed stage=fixture_verify_roots "
                "category=failed eventSequence=4 completedCount=0 "
                "totalCount=1 elapsedMs=420 stageElapsedMs=10",
            )
        )
    drop_field = "" if dropped_count is None else f" droppedCount={dropped_count}"
    sequence = 4 if failed_stage else 2
    stage = "fixture_verify_roots" if failed_stage else "membership_root_rows"
    category = "failed" if failed_stage else "completed"
    completed = 0 if failed_stage else 1
    lines.extend(
        (
            "100.007 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_heartbeat phase=preparation "
            f"profile=stress-proposed progressCaptureVersion=1 {environment} "
            f"stage={stage} category={category} eventSequence={sequence} "
            f"completedCount={completed} totalCount=1 elapsedMs=450 "
            f"lastProgressAgeMs=0{drop_field} deadlineMs=1000",
            "100.008 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_completed phase=preparation "
            "profile=stress-proposed elapsedMs=500",
        )
    )
    if second_phase_without_elapsed:
        lines.extend(
            (
                "100.009 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_started phase=validation "
                "profile=stress-proposed progressCaptureVersion=1 "
                f"{environment} deadlineMs=1000",
                "100.010 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_completed phase=validation "
                "profile=stress-proposed",
            )
        )
    lines.append(
        "100.011 120 120 I ArgusObserverMeasure: "
        "state=fixture_setup_completed phase=preparation "
        "profile=stress-proposed elapsedMs=600"
    )
    return "\n".join(lines)


def _test_logcat_capture(
    text: str,
    start_time: str,
    initial_target_pids: set[str],
    *,
    stderr: str = "",
    exit_code: int | None = 0,
    status: str | None = None,
    reason_codes: tuple[str, ...] = (),
    fixture_event_reason_codes: tuple[str, ...] = (),
    stopped_by_harness: bool = False,
) -> smoke.LogcatCaptureResult:
    filtered, counts = smoke._filter_target_logcat(
        text, start_time, initial_target_pids
    )
    target_pids = set(initial_target_pids)
    unrelated_start_pids = set()
    latest_target_start_pids = set(initial_target_pids)
    for line in text.splitlines():
        fields = smoke._logcat_pid_and_tag(line)
        if fields is None or fields[1] not in {"ActivityManager", "ActivityTaskManager"}:
            continue
        started = smoke.PROCESS_START.search(line)
        if started:
            pid = started.group(1)
            if smoke._is_target_process_name(started.group(2)):
                target_pids.add(pid)
                latest_target_start_pids.add(pid)
            else:
                unrelated_start_pids.add(pid)
                latest_target_start_pids.discard(pid)
    fixture_event_text = "".join(
        line + "\n"
        for line in filtered.splitlines()
        if smoke.FIXTURE_TIMING_STATE.search(line)
    )
    if status is None:
        status = "complete" if exit_code == 0 else "incomplete" if filtered else "unavailable"
    return smoke.LogcatCaptureResult(
        status=status,
        exit_code=exit_code,
        reason_codes=reason_codes,
        diagnostic_text=filtered,
        fixture_event_text=fixture_event_text,
        stderr=stderr,
        timestamped_entry_count=counts["timestamped_entry_count"],
        excluded_before_boundary_count=counts["excluded_before_boundary_count"],
        unparseable_entry_count=counts["unparseable_entry_count"],
        target_entry_count=counts["target_entry_count"],
        tracked_target_pids=frozenset(target_pids),
        observed_unrelated_start_pids=frozenset(unrelated_start_pids),
        latest_target_start_pids=frozenset(latest_target_start_pids),
        diagnostic_truncated=False,
        fixture_event_count=len(fixture_event_text.splitlines()),
        fixture_event_dropped_count=0,
        fixture_event_status="complete",
        fixture_event_reason_codes=fixture_event_reason_codes,
        stopped_by_harness=stopped_by_harness,
    )


@contextmanager
def _patch_logcat_capture(events=None):
    def create(_adb_args, _serial, start_time, initial_target_pids):
        capture = SimpleNamespace()

        def start():
            if events is not None:
                events.append("collector_started")
            return capture

        def stop():
            if events is not None:
                events.append("collector_stopped")
            return _test_logcat_capture(
                "",
                start_time,
                set(initial_target_pids),
                status="complete",
                stopped_by_harness=True,
            )

        capture.start = start
        capture.stop = stop
        capture.finish_crash_capture = lambda: None
        return capture

    with (
        patch.object(smoke, "InvocationLogcatCapture", side_effect=create),
        patch.object(smoke, "_dropbox_snapshot", return_value={}),
        patch.object(smoke, "_diagnostic_clock", return_value={}),
        patch.object(smoke, "_crash_buffer_coverage", return_value={}),
        patch.object(smoke, "_crash_buffer_counts", return_value={}),
        patch.object(smoke, "_read_process_table", return_value=(
            {}, {"status": "complete", "available": True, "complete": True, "processCount": 0, "reasonCodes": []},
        )),
        patch.object(smoke, "CRASH_EVENT_DRAIN_SECONDS", 0),
    ):
        yield


class ObserverMeasurementMethodologyTests(unittest.TestCase):
    def test_terminal_publication_status_distinguishes_missing_and_ambiguous(self):
        first = "observer-measurement-" + "a" * 32 + ".jsonl"
        second = "observer-measurement-" + "b" * 32 + ".jsonl"

        self.assertEqual(smoke.terminal_publication_status(None), "not_observed")
        self.assertEqual(smoke.terminal_publication_status(set()), "missing")
        self.assertEqual(smoke.terminal_publication_status({first}), "exactly_one")
        self.assertEqual(
            smoke.terminal_publication_status({first, second}), "multiple"
        )

    def test_lifecycle_sample_requires_one_valid_record_and_reuse_milestones(self):
        spec = smoke.TEST_METHODS["lifecycleCancellationCompletesAndReusesExecutor"]
        self.assertEqual(
            smoke.expected_sample_count(spec, SimpleNamespace(diagnostic_samples=1)),
            1,
        )
        expected = smoke.SampleExpectation(
            profile_id="representative-proposed",
            operation=spec.operation,
            sample_mode=spec.sample_mode,
            sample_count=smoke.expected_sample_count(
                spec, SimpleNamespace(diagnostic_samples=1)
            ),
            terminal_status=spec.terminal_status,
            fixture_methodology="retained-verified-fixture-v1",
            cache_state=smoke.CACHE_STATE_BY_SAMPLE_MODE[spec.sample_mode],
            require_cancellation_milestones=spec.require_cancellation_milestones,
        )
        record = {
            "schemaVersion": 1,
            "runId": "a" * 32,
            "processInstanceId": "process-one",
            "profileId": "representative-proposed",
            "operation": "AllActiveLibraryMembership",
            "sampleMode": "fresh",
            "sampleIndex": 1,
            "fixtureMethodology": "retained-verified-fixture-v1",
            "cacheState": "process-cold-os-cache-uncontrolled",
            "fixtureManifestSha256": "b" * 64,
            "valid": True,
            "invalidationReasons": [],
            "terminalStatus": "Cancelled and executor reused",
            "nativeReport": {
                "operationStartedNs": 5,
                "cancelInitiatedNs": 10,
                "operationTerminatedNs": 50,
                "snapshotReleasedNs": 20,
                "interruptRetiredNs": 40,
                "ordinaryExecutorReuseNs": 60,
                "cancellationComplete": True,
                "ordinaryExecutorReuse": True,
                "cancelPhase": 1,
                "cancellationPhase": 1,
            },
        }

        self.assertEqual(smoke.validate_sample_records([record], expected), [])
        missing_fixture_fingerprint = {
            key: value for key, value in record.items() if key != "fixtureManifestSha256"
        }
        self.assertIn(
            "sample_1_fixture_manifest_hash_invalid",
            smoke.validate_sample_records([missing_fixture_fingerprint], expected),
        )
        self.assertIn(
            "unexpected_sample_count",
            smoke.validate_sample_records([record, record], expected),
        )
        self.assertIn(
            "unexpected_sample_count",
            smoke.validate_sample_records([], expected),
        )

        incomplete = {**record, "nativeReport": {**record["nativeReport"], "ordinaryExecutorReuse": False}}
        self.assertIn(
            "ordinary_executor_reuse_not_confirmed",
            smoke.validate_sample_records([incomplete], expected),
        )

    def test_snapshot_held_cancellation_uses_release_after_cancel_order(self):
        expectation = smoke.SampleExpectation(
            profile_id="stress-proposed",
            operation=None,
            sample_mode="fresh",
            sample_count=1,
            terminal_status="Cancelled and executor reused",
            sample_sequence=(
                smoke.SampleRecordExpectation(
                    "RetainedHistorySnapshotCancellation",
                    "Cancelled and executor reused",
                    require_cancellation_milestones=True,
                    cancel_phase=2,
                    snapshot_held_cancellation=True,
                ),
            ),
        )
        record = {
            "schemaVersion": 1,
            "runId": "a" * 32,
            "processInstanceId": "b" * 32,
            "profileId": "stress-proposed",
            "operation": "RetainedHistorySnapshotCancellation",
            "sampleMode": "fresh",
            "sampleIndex": 1,
            "valid": True,
            "invalidationReasons": [],
            "terminalStatus": "Cancelled and executor reused",
            "nativeReport": {
                "operationStartedNs": 1,
                "cancelInitiatedNs": 3,
                "interruptRetiredNs": 4,
                "snapshotReleasedNs": 5,
                "operationTerminatedNs": 6,
                "ordinaryExecutorReuseNs": 7,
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
            },
        }
        self.assertEqual(smoke.validate_sample_records([record], expectation), [])
        missing_snapshot_evidence = dict(record)
        missing_snapshot_evidence["nativeReport"] = {
            **record["nativeReport"],
            "snapshotHeldDuringCancellation": "false",
        }
        self.assertIn(
            "snapshot_held_cancellation_not_confirmed",
            smoke.validate_sample_records([missing_snapshot_evidence], expectation),
        )
        wrong_snapshot_scope = dict(record)
        wrong_snapshot_scope["nativeReport"] = {
            **record["nativeReport"],
            "snapshotCancellationScope": "after_retained_history_read",
        }
        self.assertIn(
            "snapshot_cancel_scope_mismatch",
            smoke.validate_sample_records([wrong_snapshot_scope], expectation),
        )
        missing_snapshot_owner = dict(record)
        missing_snapshot_owner["nativeReport"] = {
            **record["nativeReport"],
            "snapshotOwnershipVerified": "false",
        }
        self.assertIn(
            "snapshot_cancel_cleanup_not_confirmed:snapshotOwnershipVerified",
            smoke.validate_sample_records([missing_snapshot_owner], expectation),
        )
        incomplete_cleanup = dict(record)
        incomplete_cleanup["nativeReport"] = {
            **record["nativeReport"],
            "snapshotCancelCleanupComplete": "false",
        }
        self.assertIn(
            "snapshot_cancel_cleanup_not_confirmed:snapshotCancelCleanupComplete",
            smoke.validate_sample_records([incomplete_cleanup], expectation),
        )

    def test_targeted_measurement_reports_pass_through_sample_admission(self):
        def sample(operation, terminal_status, native_report):
            return {
                "schemaVersion": 1,
                "runId": "a" * 32,
                "processInstanceId": "b" * 32,
                "profileId": "stress-proposed",
                "operation": operation,
                "sampleMode": "fresh",
                "sampleIndex": 1,
                "valid": True,
                "invalidationReasons": [],
                "terminalStatus": terminal_status,
                "nativeReport": native_report,
            }

        def expected(operation, terminal_status="Complete"):
            return smoke.SampleExpectation(
                profile_id="stress-proposed",
                operation=operation,
                sample_mode="fresh",
                sample_count=1,
                terminal_status=terminal_status,
            )

        ordinary_operations = {
            "OrdinaryReadBaseline": (
                "Runtime::get_game",
                False,
                False,
                0,
                0,
                0,
                "",
            ),
            "OrdinaryReadMembershipOverlap": (
                "Runtime::get_game",
                False,
                True,
                2000,
                1,
                1,
                "1,30",
            ),
            "OrdinaryWriteBaseline": (
                "Runtime::update_appearance_settings",
                True,
                False,
                0,
                0,
                0,
                "",
            ),
            "OrdinaryWriteMembershipOverlap": (
                "Runtime::update_appearance_settings",
                True,
                True,
                2000,
                1,
                1,
                "1,30",
            ),
        }
        for operation, (api, is_write, overlap, overlap_count, attempts, successes, intervals) in ordinary_operations.items():
            with self.subTest(operation=operation):
                timing_row = (
                    "10,20,21,22,0,1,2,3,4,5,true,true,"
                    + ("0" if overlap else "-1")
                    + ","
                    + str(overlap).lower()
                )
                report = {
                    "ordinaryApi": api,
                    "ordinaryReportComplete": "true",
                    "ordinaryRestorationVerified": "true",
                    "ordinaryOverlapRequired": str(overlap).lower(),
                    "ordinaryTimingComplete": "true",
            "ordinaryTimingSchemaVersion": "4",
                    "ordinaryRequestedSamples": "2000",
                    "ordinaryObservationCount": "2000",
                    "ordinarySuccessfulSamples": "2000",
                    "ordinaryCommittedChangeCount": "2000" if is_write else "0",
                    "ordinaryOverlapCount": str(overlap_count),
                    "ordinaryCoordinationWaitTotalNs": "0",
                    "ordinaryCoordinationWaitMaxNs": "0",
                    "ordinaryObserverAttemptCount": str(attempts),
                    "ordinaryObserverSuccessfulCount": str(successes),
                    "ordinaryObserverFailureCount": "0",
                    "ordinaryObserverIntervalOverflow": "false",
                    "ordinaryObserverIntervals": intervals,
                    "ordinaryObserverAttemptIntervals": (
                f"attempt-{operation},1,30,true,none,none,none," + "c" * 32
                if overlap
                else ""
                    ),
                    "ordinaryTimingRows": ";".join([timing_row] * 2000),
                }
                valid = sample(operation, "Complete", report)
                self.assertEqual(
                    smoke.validate_sample_records([valid], expected(operation)), []
                )

                malformed_report = dict(report)
                malformed_report["ordinaryTimingRows"] = ";".join(
                    ["10,20,0,1,2,3,4,5,true"] * 2000
                )
                errors = smoke.validate_sample_records(
                    [sample(operation, "Complete", malformed_report)], expected(operation)
                )
                self.assertIn("sample_1_ordinary_timing_row_1_malformed", errors)

                if overlap:
                    legacy_success = dict(report)
                    legacy_success["ordinaryTimingSchemaVersion"] = "3"
                    legacy_success["ordinaryObserverAttemptIntervals"] = (
                        "a" * 32 + ",1,30,true"
                    )
                    self.assertFalse(
                        smoke.validate_sample_records(
                            [sample(operation, "Complete", legacy_success)],
                            expected(operation),
                        )
                    )

                    legacy_failure = dict(legacy_success)
                    legacy_failure["ordinaryObserverSuccessfulCount"] = "0"
                    legacy_failure["ordinaryObserverFailureCount"] = "1"
                    legacy_failure["ordinaryObserverAttemptIntervals"] = (
                        "a" * 32 + ",1,30,false"
                    )
                    errors = smoke.validate_sample_records(
                        [sample(operation, "Complete", legacy_failure)],
                        expected(operation),
                    )
                    self.assertIn(
                        "sample_1_ordinary_observer_attempt_interval_1_failure_untyped",
                        errors,
                    )

                    wrong_attempt = dict(report)
                    wrong_attempt["ordinaryTimingRows"] = ";".join(
                        [timing_row.rsplit(",", 2)[0] + ",1,true"] * 2000
                    )
                    errors = smoke.validate_sample_records(
                        [sample(operation, "Complete", wrong_attempt)], expected(operation)
                    )
                    self.assertIn(
                        "sample_1_ordinary_timing_row_1_attempt_identity_mismatch",
                        errors,
                    )

                    typed_query_failure = dict(report)
                    typed_query_failure["ordinaryReportComplete"] = "false"
                    typed_query_failure["ordinaryObserverSuccessfulCount"] = "0"
                    typed_query_failure["ordinaryObserverFailureCount"] = "1"
                    typed_query_failure["ordinaryObserverIntervals"] = "1,30"
                    typed_query_failure["ordinaryObserverAttemptIntervals"] = (
                        f"attempt-{operation},1,30,false,query,Busy,Read," + "d" * 32
                    )
                    errors = smoke.validate_sample_records(
                        [sample(operation, "Complete", typed_query_failure)],
                        expected(operation),
                    )
                    self.assertIn(
                        "sample_1_ordinary_observer_attempt_1_failure_query_Busy_Read",
                        errors,
                    )

                    typed_admission_failure = dict(typed_query_failure)
                    typed_admission_failure["ordinaryObserverAttemptIntervals"] = (
                        f"attempt-{operation},1,30,false,admission,"
                        "runtime_operation_admission_failed,Admission,none"
                    )
                    errors = smoke.validate_sample_records(
                        [sample(operation, "Complete", typed_admission_failure)],
                        expected(operation),
                    )
                    self.assertIn(
                        "sample_1_ordinary_observer_attempt_1_failure_admission_"
                        "runtime_operation_admission_failed_Admission",
                        errors,
                    )

                    malformed_failure = dict(typed_query_failure)
                    malformed_failure["ordinaryObserverAttemptIntervals"] = (
                        f"attempt-{operation},1,30,false,query,untrusted-detail,Read,"
                        + "d" * 32
                    )
                    errors = smoke.validate_sample_records(
                        [sample(operation, "Complete", malformed_failure)],
                        expected(operation),
                    )
                    self.assertIn(
                        "sample_1_ordinary_observer_attempt_1_failure_invalid", errors
                    )

                    verification_only = dict(report)
                    verification_only["ordinaryObserverIntervals"] = "21,22"
                    verification_only["ordinaryObserverAttemptIntervals"] = (
                        f"attempt-{operation},21,22,true"
                    )
                    errors = smoke.validate_sample_records(
                        [sample(operation, "Complete", verification_only)], expected(operation)
                    )
                    self.assertIn(
                        "sample_1_ordinary_timing_row_1_overlap_interval_mismatch",
                        errors,
                    )
            if is_write:
                uncommitted = dict(report)
                uncommitted["ordinaryCommittedChangeCount"] = "1999"
                self.assertTrue(
                    smoke.validate_sample_records(
                        [sample(operation, "Complete", uncommitted)],
                        expected(operation),
                    )
                )

        boundary_report = {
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
            for name, (dimension, outcome, succeeded) in smoke.RESOURCE_BOUNDARY_CASES.items():
                report_case = f"{name}Rep{repetition}"
                boundary_report[f"resourceCase{report_case}Dimension"] = dimension
                boundary_report[f"resourceCase{report_case}Outcome"] = outcome
                boundary_report[f"resourceCase{report_case}Valid"] = "true"
                boundary_report[f"resourceCase{report_case}EstimateMatches"] = str(succeeded).lower()
                limit = {
                    "ResponseBelow": 2099,
                    "ResponseAt": 2100,
                    "ResponseAbove": 2101,
                    "AllocationBelow": 4199,
                    "AllocationAt": 4200,
                    "AllocationAbove": 4201,
                }[name]
                boundary_report[f"resourceCase{report_case}Limit"] = str(limit)
                boundary_report[
                    f"resourceCase{report_case}ActualLimitingDimension"
                ] = dimension if not succeeded else "none"
                boundary_report[
                    f"resourceCase{report_case}NoPartialResponse"
                ] = str(not succeeded).lower()
                boundary_report[
                    f"resourceCase{report_case}MeasuredResponseEstimateBytes"
                ] = "2101" if name == "ResponseBelow" else "2100"
                boundary_report[
                    f"resourceCase{report_case}MeasuredAllocationEstimateBytes"
                ] = "4201" if name == "AllocationBelow" else "4200"
                value = "1800" if succeeded else "unavailable"
                boundary_report[f"resourceCase{report_case}ResultJsonBytes"] = value
                boundary_report[f"resourceCase{report_case}ResponseBodyBytes"] = value
                boundary_report[f"resourceCase{report_case}ResponseFrameBytes"] = value
        valid_boundaries = sample(
            "ResourceAdmissionBoundaries", "Complete", boundary_report
        )
        self.assertEqual(
            smoke.validate_sample_records(
                [valid_boundaries], expected("ResourceAdmissionBoundaries")
            ),
            [],
        )
        bad_boundaries = dict(boundary_report)
        bad_boundaries["resourceCaseResponseBelowRep2Outcome"] = "Complete"
        self.assertTrue(
            smoke.validate_sample_records(
                [sample("ResourceAdmissionBoundaries", "Complete", bad_boundaries)],
                expected("ResourceAdmissionBoundaries"),
            )
        )
        wrong_dimension = dict(boundary_report)
        wrong_dimension["resourceCaseResponseBelowRep2Dimension"] = "accounted_allocation"
        self.assertTrue(
            smoke.validate_sample_records(
                [sample("ResourceAdmissionBoundaries", "Complete", wrong_dimension)],
                expected("ResourceAdmissionBoundaries"),
            )
        )

        wal_report = {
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
            "snapshotProbeWriteApi": "Runtime::update_appearance_settings",
            "snapshotProbeWritesRequired": "3",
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
        }
        for prefix in (
            "walBeforeSnapshot",
            "walWhileSnapshotHeld",
            "walWhileSnapshotHeldAfterRestore",
            "walAfterSnapshotRelease",
        ):
            wal_report[prefix + "Available"] = "true"
            wal_report[prefix + "Busy"] = "0"
            wal_report[prefix + "LogFrames"] = "4"
            wal_report[prefix + "CheckpointedFrames"] = "4"
            wal_report[prefix + "WalFileBytes"] = "4096"
        valid_wal = sample("RetainedHistoryWalProbe", "Complete", wal_report)
        self.assertEqual(
            smoke.validate_sample_records(
                [valid_wal], expected("RetainedHistoryWalProbe")
            ),
            [],
        )
        missing_write_timings = dict(wal_report)
        missing_write_timings.pop("snapshotProbeWriteTimingRows")
        self.assertTrue(
            smoke.validate_sample_records(
                [sample("RetainedHistoryWalProbe", "Complete", missing_write_timings)],
                expected("RetainedHistoryWalProbe"),
            )
        )
        malformed_write_timings = dict(wal_report)
        malformed_write_timings["snapshotProbeWriteTimingRows"] = (
            "10,20,21,22,0,15,12,13,18,19,true,true,false"
        )
        self.assertTrue(
            smoke.validate_sample_records(
                [sample("RetainedHistoryWalProbe", "Complete", malformed_write_timings)],
                expected("RetainedHistoryWalProbe"),
            )
        )

        actual_timing_rows = wal_report["snapshotProbeWriteTimingRows"].split(";")

        def validate_wal_rows(rows):
            report = dict(wal_report)
            report["snapshotProbeWriteTimingRows"] = ";".join(rows)
            return smoke.validate_sample_records(
                [sample("RetainedHistoryWalProbe", "Complete", report)],
                expected("RetainedHistoryWalProbe"),
            )

        self.assertIn(
            "sample_1_history_wal_write_timing_row_count_mismatch",
            validate_wal_rows(actual_timing_rows[:-1]),
        )
        self.assertIn(
            "sample_1_history_wal_write_timing_row_count_mismatch",
            validate_wal_rows(actual_timing_rows + [actual_timing_rows[-1]]),
        )

        malformed_field_count = actual_timing_rows.copy()
        malformed_field_count[0] = ",".join(actual_timing_rows[0].split(",")[:-1])
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_malformed",
            validate_wal_rows(malformed_field_count),
        )
        malformed_numeric_value = actual_timing_rows.copy()
        malformed_fields = malformed_numeric_value[0].split(",")
        malformed_fields[5] = "missing"
        malformed_numeric_value[0] = ",".join(malformed_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_malformed",
            validate_wal_rows(malformed_numeric_value),
        )
        missing_api_boundary = actual_timing_rows.copy()
        missing_fields = missing_api_boundary[0].split(",")
        missing_fields[0] = "18446744073709551615"
        missing_api_boundary[0] = ",".join(missing_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_missing_boundary",
            validate_wal_rows(missing_api_boundary),
        )
        missing_executor_boundary = actual_timing_rows.copy()
        missing_fields = missing_executor_boundary[0].split(",")
        missing_fields[8] = "18446744073709551615"
        missing_executor_boundary[0] = ",".join(missing_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_missing_boundary",
            validate_wal_rows(missing_executor_boundary),
        )

        invalid_api_order = actual_timing_rows.copy()
        invalid_fields = invalid_api_order[0].split(",")
        invalid_fields[1] = str(int(invalid_fields[0]) - 1)
        invalid_api_order[0] = ",".join(invalid_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_invalid",
            validate_wal_rows(invalid_api_order),
        )
        invalid_executor_order = actual_timing_rows.copy()
        invalid_fields = invalid_executor_order[0].split(",")
        invalid_fields[7] = str(int(invalid_fields[6]) - 1)
        invalid_executor_order[0] = ",".join(invalid_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_invalid",
            validate_wal_rows(invalid_executor_order),
        )

        overlapping_api_rows = actual_timing_rows.copy()
        overlapping_fields = overlapping_api_rows[1].split(",")
        prior_verification_terminal = int(actual_timing_rows[0].split(",")[3])
        overlapping_fields[0] = str(prior_verification_terminal - 1)
        overlapping_api_rows[1] = ",".join(overlapping_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_2_invalid",
            validate_wal_rows(overlapping_api_rows),
        )

        oversized_numeric_value = actual_timing_rows.copy()
        oversized_fields = oversized_numeric_value[0].split(",")
        oversized_fields[0] = "9" * 5000
        oversized_numeric_value[0] = ",".join(oversized_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_malformed",
            validate_wal_rows(oversized_numeric_value),
        )

        failed_write = actual_timing_rows.copy()
        failed_fields = failed_write[0].split(",")
        failed_fields[10] = "false"
        failed_write[0] = ",".join(failed_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_invalid",
            validate_wal_rows(failed_write),
        )
        unverified_result = actual_timing_rows.copy()
        unverified_fields = unverified_result[0].split(",")
        unverified_fields[11] = "false"
        unverified_result[0] = ",".join(unverified_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_invalid",
            validate_wal_rows(unverified_result),
        )
        unexpected_attempt = actual_timing_rows.copy()
        unexpected_fields = unexpected_attempt[0].split(",")
        unexpected_fields[12] = "0"
        unexpected_attempt[0] = ",".join(unexpected_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_invalid",
            validate_wal_rows(unexpected_attempt),
        )
        missing_overlap = actual_timing_rows.copy()
        overlap_fields = missing_overlap[0].split(",")
        overlap_fields[13] = "false"
        missing_overlap[0] = ",".join(overlap_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_invalid",
            validate_wal_rows(missing_overlap),
        )

        artificial_wait = actual_timing_rows.copy()
        wait_fields = artificial_wait[0].split(",")
        wait_fields[4] = "1"
        artificial_wait[0] = ",".join(wait_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_invalid",
            validate_wal_rows(artificial_wait),
        )
        excessive_admission_wait = actual_timing_rows.copy()
        admission_fields = excessive_admission_wait[0].split(",")
        submitted = int(admission_fields[5])
        admission_fields[6] = str(submitted + 250_000_001)
        admission_fields[7] = str(submitted + 250_050_771)
        admission_fields[8] = str(submitted + 256_604_001)
        admission_fields[9] = str(submitted + 256_665_848)
        excessive_admission_wait[0] = ",".join(admission_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_invalid",
            validate_wal_rows(excessive_admission_wait),
        )

        reordered_timing_rows = actual_timing_rows[::-1]
        self.assertIn(
            "sample_1_history_wal_write_timing_row_2_invalid",
            validate_wal_rows(reordered_timing_rows),
        )

        non_ascii_numeric_field = actual_timing_rows.copy()
        non_ascii_fields = non_ascii_numeric_field[0].split(",")
        non_ascii_fields[0] = "٦" + non_ascii_fields[0][1:]
        non_ascii_numeric_field[0] = ",".join(non_ascii_fields)
        self.assertIn(
            "sample_1_history_wal_write_timing_row_1_malformed",
            validate_wal_rows(non_ascii_numeric_field),
        )

        missing_wal = dict(wal_report)
        missing_wal["walWhileSnapshotHeldAvailable"] = "false"
        self.assertTrue(
            smoke.validate_sample_records(
                [sample("RetainedHistoryWalProbe", "Complete", missing_wal)],
                expected("RetainedHistoryWalProbe"),
            )
        )

        deadline_report = {
            "scenarioType": "retained_history_deadline",
            "scenarioReportComplete": "true",
            "snapshotDeadlineOutcome": "ObserverTimedOut",
            "snapshotDeadlineMs": "2000",
            "snapshotDeadlineElapsedNs": "2000000000",
            "snapshotDeadlineArtificialWait": "true",
            "snapshotReleasedBeforeReturn": "true",
            "snapshotReleasedNs": "5",
            "interruptRetiredNs": "4",
            "operationTerminatedNs": "6",
            "ordinaryExecutorReuse": "true",
        }
        valid_deadline = sample(
            "RetainedHistoryDeadlineProbe", "Failed: TimedOut", deadline_report
        )
        self.assertEqual(
            smoke.validate_sample_records(
                [valid_deadline],
                expected("RetainedHistoryDeadlineProbe", "Failed: TimedOut"),
            ),
            [],
        )
        valid_deadline["nativeOutcome"] = {
            "kind": "native_request_timeout",
            "failureCode": "TimedOut",
            "configuredDeadlineMs": 2000,
        }
        deadline_expectation = smoke.SampleExpectation(
            profile_id="stress-proposed",
            operation="RetainedHistoryDeadlineProbe",
            sample_mode="fresh",
            sample_count=1,
            terminal_status="Failed: TimedOut",
            sample_sequence=(
                smoke.SampleRecordExpectation(
                    "RetainedHistoryDeadlineProbe",
                    "Failed: TimedOut",
                    native_request_budget_ms=2000,
                ),
            ),
        )
        self.assertEqual(
            smoke.validate_sample_records([valid_deadline], deadline_expectation),
            [],
        )
        wrong_native_deadline = dict(valid_deadline)
        wrong_native_deadline["nativeOutcome"] = {
            **valid_deadline["nativeOutcome"],
            "configuredDeadlineMs": 120000,
        }
        self.assertIn(
            "sample_1_native_request_budget_mismatch",
            smoke.validate_sample_records(
                [wrong_native_deadline], deadline_expectation
            ),
        )
        missing_deadline = dict(deadline_report)
        missing_deadline["snapshotDeadlineOutcome"] = "Complete"
        self.assertTrue(
            smoke.validate_sample_records(
                [sample("RetainedHistoryDeadlineProbe", "Failed: TimedOut", missing_deadline)],
                expected("RetainedHistoryDeadlineProbe", "Failed: TimedOut"),
            )
        )

    def test_correctness_anchor_diagnostic_has_closed_ordered_sample_contract(self):
        spec = smoke.DIAGNOSTIC_METHODS[
            "correctnessAnchorReadinessMembershipLifecycleDiagnostic"
        ]

        self.assertEqual(spec.required_profile, "correctness-anchor")
        self.assertEqual(
            spec.sample_sequence,
            (
                smoke.SampleRecordExpectation("Readiness", "Complete"),
                smoke.SampleRecordExpectation("AllActiveLibraryMembership", "Complete"),
                smoke.SampleRecordExpectation(
                    "AllActiveLibraryMembership",
                    "Cancelled and executor reused",
                    require_cancellation_milestones=True,
                ),
            ),
        )
        self.assertEqual(
            smoke.expected_sample_count(
                spec, SimpleNamespace(diagnostic_samples=1)
            ),
            3,
        )

    def test_composite_diagnostic_has_closed_ordered_sample_contract(self):
        spec = smoke.DIAGNOSTIC_METHODS["representativeReadinessMembershipLifecycleDiagnostic"]

        self.assertEqual(
            [(row.operation, row.terminal_status) for row in spec.sample_sequence],
            [
                ("Readiness", "Complete"),
                ("AllActiveLibraryMembership", "Complete"),
                ("AllActiveLibraryMembership", "Cancelled and executor reused"),
            ],
        )
        self.assertEqual(spec.required_profile, "representative-proposed")

    def test_sampling_interference_diagnostic_requires_both_pss_modes(self):
        spec = smoke.DIAGNOSTIC_METHODS[
            "allActiveMembershipSamplingInterferenceDiagnostic"
        ]
        expected = smoke.SampleExpectation(
            profile_id="representative-proposed",
            operation=None,
            sample_mode="fresh",
            sample_count=2,
            terminal_status="Complete",
            fixture_methodology="retained-verified-fixture-v1",
            cache_state="process-cold-os-cache-uncontrolled",
            sample_sequence=spec.sample_sequence,
        )
        rows = [
            {
                "profileId": "representative-proposed",
                "operation": "AllActiveLibraryMembership",
                "sampleMode": "fresh",
                "sampleIndex": index,
                "runId": "a" * 32,
                "processInstanceId": f"process-{index}",
                "fixtureMethodology": "retained-verified-fixture-v1",
                "cacheState": "process-cold-os-cache-uncontrolled",
                "fixtureManifestSha256": "b" * 64,
                "terminalStatus": "Complete",
                "valid": True,
                "invalidationReasons": [],
                "harness": {"periodicPssSamplingEnabled": enabled},
            }
            for index, enabled in enumerate((True, False), start=1)
        ]

        self.assertEqual([], smoke.validate_sample_records(rows, expected))
        mixed = [
            rows[0],
            {**rows[1], "harness": {"periodicPssSamplingEnabled": True}},
        ]
        self.assertIn(
            "sample_2_periodic_pss_sampling_mode_mismatch",
            smoke.validate_sample_records(mixed, expected),
        )

    def test_deadline_covers_fixture_setup_iterations_and_evidence_collection(self):
        spec = smoke.DIAGNOSTIC_METHODS["representativeReadinessMembershipLifecycleDiagnostic"]
        policy = smoke.MeasurementTimeoutPolicy(
            native_request_budget_seconds=120,
            fixture_preparation_seconds=3_600,
            fixture_validation_seconds=300,
        )

        instrumentation_seconds = smoke.minimum_instrumentation_timeout(
            spec, "representative-proposed", sample_count=3, policy=policy
        )
        host_seconds = smoke.host_invocation_timeout_seconds(instrumentation_seconds, policy)

        self.assertEqual(
            instrumentation_seconds,
            policy.macrobenchmark_preparation_seconds
            + policy.fixture_preparation_seconds
            + policy.runtime_initialization_seconds * 4
            + policy.fixture_validation_seconds * 5
            + policy.terminal_outcome_seconds * 4
            + policy.lifecycle_phase_gate_seconds
            + policy.per_iteration_orchestration_seconds * 5
            + policy.permission_confirmation_seconds * 5
            + policy.phase_wait_seconds,
        )
        self.assertGreater(instrumentation_seconds, 360)
        self.assertGreaterEqual(
            instrumentation_seconds,
            policy.fixture_preparation_seconds
            + policy.macrobenchmark_preparation_seconds,
        )
        self.assertGreaterEqual(
            host_seconds,
            instrumentation_seconds
            + policy.host_preflight_seconds
            + smoke.EVIDENCE_COLLECTION_TIMEOUT_SECONDS,
        )

    def test_exploratory_timeout_defaults_exceed_the_old_request_ceiling(self):
        policy = smoke.MeasurementTimeoutPolicy()

        self.assertGreater(policy.native_request_budget_seconds, 120)
        self.assertGreater(policy.fixture_preparation_seconds, 30 * 60)

    def test_default_thirty_warm_samples_fit_the_host_watchdog(self):
        policy = smoke.MeasurementTimeoutPolicy()
        spec = smoke.TEST_METHODS["allActiveMembershipWarmed"]
        instrumentation_seconds = smoke.minimum_instrumentation_timeout(
            spec, "correctness-anchor", sample_count=30, policy=policy
        )
        host_seconds = smoke.host_invocation_timeout_seconds(
            instrumentation_seconds, policy
        )

        self.assertLessEqual(host_seconds, smoke.MAX_TIMEOUT_SECONDS)
        self.assertGreater(policy.terminal_outcome_seconds, policy.native_request_budget_seconds)
        self.assertLessEqual(
            policy.native_request_budget_seconds + policy.native_cleanup_grace_seconds
            + policy.pss_recovery_seconds + policy.terminal_report_margin_seconds,
            policy.terminal_outcome_seconds,
        )

    def test_explicit_120_second_request_budget_remains_available_for_timeout_tests(self):
        args = smoke.argument_parser().parse_args(
            [
                "--serial", "emulator-1234",
                "--method", "readiness",
                "--output-dir", "unused-output",
                "--allow-emulator",
                "--native-request-budget-seconds", "120",
                "--fixture-preparation-timeout-seconds", "300",
                "--require-setup-diagnostics",
            ]
        )

        policy = smoke.timeout_policy_from_arguments(args)

        self.assertEqual(policy.native_request_budget_seconds, 120)
        self.assertEqual(policy.fixture_preparation_seconds, 300)
        self.assertTrue(args.require_setup_diagnostics)

    def test_timeout_policy_rejects_values_outside_bounded_ranges(self):
        with self.assertRaisesRegex(ValueError, "native request budget"):
            smoke.MeasurementTimeoutPolicy(native_request_budget_seconds=0)
        with self.assertRaisesRegex(ValueError, "fixture preparation"):
            smoke.MeasurementTimeoutPolicy(fixture_preparation_seconds=10_000_000)

    def test_fixture_phase_evidence_separates_heartbeat_from_work_progress(self):
        logcat = "\n".join(
            (
                "11-29 08:59:59.000 120 120 I ArgusObserverMeasure: "
                "state=runtime_ready polls=1 elapsedMs=200",
                "11-29 09:00:00.000 120 120 I ArgusObserverMeasure: "
                "state=fixture_setup_started profile=representative-proposed "
                "phase=preparation deadlineMs=1800000",
                "11-29 09:00:00.000 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_started phase=preparation "
                "profile=representative-proposed deadlineMs=1800000",
                "11-29 09:06:00.000 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_heartbeat phase=preparation "
                "profile=representative-proposed elapsedMs=360000 deadlineMs=1800000",
                "11-29 09:06:30.400 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_completed phase=preparation "
                "profile=representative-proposed elapsedMs=390400",
                "11-29 09:06:30.401 120 120 I ArgusObserverMeasure: "
                "state=fixture_setup_completed profile=representative-proposed "
                "phase=preparation elapsedMs=390401",
            )
        )

        evidence = smoke.fixture_phase_timing_evidence(logcat)

        self.assertEqual(evidence["status"], "complete")
        self.assertEqual(evidence["progressEventCount"], 0)
        self.assertEqual(evidence["heartbeatEventCount"], 1)
        self.assertNotIn("nativeProgressEvents", evidence)
        self.assertNotIn("nativeProgressSnapshots", evidence)
        self.assertNotIn("progressCaptureVersion", evidence)
        self.assertNotIn("progressEventDropCount", evidence)
        self.assertEqual(
            evidence["completedPhases"],
            [
                {
                    "phase": "preparation",
                    "profileId": "representative-proposed",
                    "elapsedMs": 390400,
                }
            ],
        )

    def test_fixture_phase_evidence_preserves_native_work_milestones(self):
        logcat = "\n".join(
            (
                "11-29 09:00:00.000 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_progress phase=preparation "
                "profile=stress-proposed stage=sqlite_executor_admission "
            "category=completed progressCaptureVersion=1 "
            "eventSequence=1 elapsedMs=900 "
                "stageElapsedMs=42 executorAdmissionMs=42",
                "11-29 09:00:30.000 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_heartbeat phase=preparation "
                "profile=stress-proposed stage=membership_insert_batches "
                "completedCount=128 totalCount=196 elapsedMs=30000 "
                "deadlineMs=10800000",
                "11-29 09:00:31.000 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_progress phase=preparation "
                "profile=stress-proposed stage=membership_insert_batches "
                "category=progress eventSequence=2 completedCount=196 "
                "totalCount=196 elapsedMs=31000",
                "11-29 09:00:32.000 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_progress phase=preparation "
                "profile=stress-proposed stage=fixture_verify_memberships "
                "category=completed eventSequence=3 completedCount=1 "
                "totalCount=1 elapsedMs=32000 stageElapsedMs=242",
                "11-29 09:00:33.000 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_progress phase=preparation "
                "profile=stress-proposed stage=fixture_transaction_commit "
                "category=completed eventSequence=4 completedCount=1 "
                "totalCount=1 elapsedMs=33000 stageElapsedMs=321",
            )
        )

        evidence = smoke.fixture_phase_timing_evidence(logcat)

        self.assertEqual(evidence["progressEventCount"], 4)
        self.assertEqual(evidence["heartbeatEventCount"], 1)
        self.assertEqual(
            evidence["nativeProgressEvents"][0],
            {
                "state": "fixture_phase_progress",
                "phase": "preparation",
                "profileId": "stress-proposed",
                "stage": "sqlite_executor_admission",
                "category": "completed",
                "eventSequence": 1,
                "elapsedMs": 900,
                "stageElapsedMs": 42,
                "executorAdmissionMs": 42,
                "phaseInstance": 0,
            },
        )
        self.assertEqual(
            evidence["nativeProgressSnapshots"],
            [
                {
                    "phase": "preparation",
                    "profileId": "stress-proposed",
                    "stage": "membership_insert_batches",
                    "completedCount": 128,
                    "totalCount": 196,
                    "elapsedMs": 30000,
                }
            ],
        )

    def test_fixture_phase_evidence_preserves_setup_environment_snapshots(self):
        logcat = "\n".join(
            (
                "11-29 09:00:00.000 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_started phase=preparation "
                "profile=stress-proposed environmentCaptureVersion=1 "
                "processCpuTimeMs=8120 processThreadCount=17 "
                "processReadBytes=4096 processWriteBytes=2048 "
                "availableCpuCores=8 deviceCpuIdleTicks=300000 "
                "deviceCpuTotalTicks=1000000 "
                "dataFreeBytes=4000000000 dataTotalBytes=64000000000 "
                "thermalStatus=1 wifiState=on",
                "11-29 09:00:30.000 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_heartbeat phase=preparation "
                "profile=stress-proposed environmentCaptureVersion=1 "
                "processCpuTimeMs=8100 processThreadCount=18 "
                "processReadBytes=unavailable processWriteBytes=4096 "
                "availableCpuCores=8 deviceCpuIdleTicks=301000 "
                "deviceCpuTotalTicks=1005000 "
                "dataFreeBytes=3999000000 dataTotalBytes=64000000000 "
                "thermalStatus=2 wifiState=off progressCaptureVersion=1 "
                "stage=membership_insert_batches category=progress "
                "eventSequence=16 completedCount=128 totalCount=196 "
                "elapsedMs=30000 deadlineMs=10800000",
            )
        )

        evidence = smoke.fixture_phase_timing_evidence(logcat)

        self.assertEqual(
            evidence["fixtureEnvironmentSnapshots"],
            [
                {
                    "phase": "preparation",
                    "profileId": "stress-proposed",
                    "environmentCaptureVersion": 1,
                    "processCpuTimeMs": 8120,
                    "processThreadCount": 17,
                    "processReadBytes": 4096,
                    "processWriteBytes": 2048,
                    "availableCpuCores": 8,
                    "deviceCpuIdleTicks": 300000,
                    "deviceCpuTotalTicks": 1000000,
                    "dataFreeBytes": 4000000000,
                    "dataTotalBytes": 64000000000,
                    "thermalStatus": 1,
                    "wifiState": "on",
                },
                {
                    "phase": "preparation",
                    "profileId": "stress-proposed",
                    "environmentCaptureVersion": 1,
                    "processCpuTimeMs": 8100,
                    "processThreadCount": 18,
                    "processReadBytes": "unavailable",
                    "processWriteBytes": 4096,
                    "availableCpuCores": 8,
                    "deviceCpuIdleTicks": 301000,
                    "deviceCpuTotalTicks": 1005000,
                    "dataFreeBytes": 3999000000,
                    "dataTotalBytes": 64000000000,
                    "thermalStatus": 2,
                    "wifiState": "off",
                },
            ],
        )

    def test_fixture_environment_capture_requires_explicit_metric_values(self):
        evidence = smoke.fixture_phase_timing_evidence(
            "11-29 09:00:00.000 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_started phase=preparation "
            "profile=stress-proposed environmentCaptureVersion=1 "
            "processCpuTimeMs=unavailable"
        )

        self.assertEqual(evidence["status"], "incomplete")
        self.assertIn(
            "fixture_environment_capture_incomplete", evidence["reasonCodes"]
        )

    def test_device_cpu_counters_are_supplementary_in_smoke_outcome(self):
        available_logcat = _fixture_progress_logcat()
        unavailable_logcat = available_logcat.replace(
            "deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000",
            "deviceCpuIdleTicks=unavailable deviceCpuTotalTicks=unavailable",
        )

        available = smoke.fixture_phase_timing_evidence(
            available_logcat, require_setup_diagnostics=True
        )
        unavailable = smoke.fixture_phase_timing_evidence(
            unavailable_logcat, require_setup_diagnostics=True
        )

        self.assertEqual(available["status"], "complete")
        self.assertEqual(
            available["supplementaryDiagnosticAvailability"]["deviceCpuCounters"][
                "status"
            ],
            "available",
        )
        self.assertEqual(unavailable["status"], "complete")
        self.assertEqual(
            unavailable["supplementaryDiagnosticAvailability"]["deviceCpuCounters"][
                "status"
            ],
            "unavailable",
        )
        self.assertEqual(
            smoke.apply_fixture_phase_timing_outcome("PASS", unavailable["status"]),
            "PASS",
        )

    def test_device_cpu_counter_pair_rejects_partial_malformed_and_missing_values(self):
        available_logcat = _fixture_progress_logcat()
        invalid_logs = {
            "partial": available_logcat.replace(
                "deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000",
                "deviceCpuIdleTicks=unavailable deviceCpuTotalTicks=500000",
            ),
            "malformed": available_logcat.replace(
                "deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000",
                "deviceCpuIdleTicks=twohundred deviceCpuTotalTicks=500000",
            ),
            "missing": available_logcat.replace(
                "deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000 ", ""
            ),
        }

        for name, logcat in invalid_logs.items():
            with self.subTest(name=name):
                evidence = smoke.fixture_phase_timing_evidence(
                    logcat, require_setup_diagnostics=True
                )
                self.assertEqual(evidence["status"], "incomplete")
                self.assertIn(
                    "fixture_environment_capture_incomplete",
                    evidence["reasonCodes"],
                )

    def test_fixture_outcome_keeps_existing_failures_and_rejects_incomplete_evidence(self):
        self.assertEqual(
            smoke.apply_fixture_phase_timing_outcome("PASS", "complete"), "PASS"
        )
        self.assertEqual(
            smoke.apply_fixture_phase_timing_outcome("PASS", "incomplete"),
            "INCOMPLETE_FIXTURE_PHASE_TIMING_EVIDENCE",
        )
        self.assertEqual(
            smoke.apply_fixture_phase_timing_outcome("HOST_FAILURE", "complete"),
            "HOST_FAILURE",
        )

    def test_versioned_setup_diagnostics_reject_wifi_or_thermal_drift(self):
        def capture(wifi_state="on", thermal_status=0):
            fields = (
                "processCpuTimeMs=100 processThreadCount=12 processReadBytes=1000 "
                "processWriteBytes=500 availableCpuCores=8 deviceCpuIdleTicks=200000 "
                "deviceCpuTotalTicks=500000 dataFreeBytes=4000000000 "
                "dataTotalBytes=64000000000"
            )
            lines = [
                "100.000 120 120 I ArgusObserverMeasure: state=runtime_ready polls=1 elapsedMs=200",
                "100.001 120 120 I ArgusObserverMeasure: state=fixture_setup_started phase=preparation profile=stress-proposed deadlineMs=10800000",
                "100.002 120 120 I ArgusObserverMeasure: state=fixture_phase_started phase=preparation profile=stress-proposed progressCaptureVersion=1 environmentCaptureVersion=1 "
                + fields
                + f" thermalStatus={thermal_status} wifiState={wifi_state} deadlineMs=10800000",
        "100.003 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_verify_roots category=started eventSequence=1 completedCount=0 totalCount=1 elapsedMs=2500",
        "100.003 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_verify_roots category=completed eventSequence=2 completedCount=1 totalCount=1 elapsedMs=3000 stageElapsedMs=20",
                "100.004 120 120 I ArgusObserverMeasure: state=fixture_phase_heartbeat phase=preparation profile=stress-proposed progressCaptureVersion=1 environmentCaptureVersion=1 "
                + fields
        + f" thermalStatus={thermal_status} wifiState={wifi_state} stage=fixture_verify_roots category=completed eventSequence=2 completedCount=1 totalCount=1 elapsedMs=4000 stageElapsedMs=20 lastProgressAgeMs=1000 droppedCount=0",
                "100.005 120 120 I ArgusObserverMeasure: state=fixture_phase_completed phase=preparation profile=stress-proposed elapsedMs=5000",
                "100.006 120 120 I ArgusObserverMeasure: state=fixture_setup_completed phase=preparation profile=stress-proposed elapsedMs=5001",
            ]
            return smoke.fixture_phase_timing_evidence(
                "\n".join(lines), require_setup_diagnostics=True
            )

        self.assertEqual(capture()["status"], "complete")
        for evidence in (capture(wifi_state="off"), capture(thermal_status=2)):
            self.assertEqual(evidence["status"], "incomplete")
            self.assertIn(
                "fixture_environment_operating_conditions_changed",
                evidence["reasonCodes"],
            )

    def test_executor_admission_events_do_not_count_as_fixture_work(self):
        environment = (
            "processCpuTimeMs=100 processThreadCount=12 processReadBytes=1000 "
            "processWriteBytes=500 availableCpuCores=8 deviceCpuIdleTicks=200000 "
            "deviceCpuTotalTicks=500000 dataFreeBytes=4000000000 "
            "dataTotalBytes=64000000000 thermalStatus=0 wifiState=on"
        )
        lines = [
            "100.000 120 120 I ArgusObserverMeasure: state=runtime_ready polls=1 elapsedMs=200",
            "100.001 120 120 I ArgusObserverMeasure: state=fixture_setup_started phase=preparation profile=stress-proposed deadlineMs=10800000",
            "100.002 120 120 I ArgusObserverMeasure: state=fixture_phase_started phase=preparation profile=stress-proposed progressCaptureVersion=1 environmentCaptureVersion=1 "
            + environment
            + " deadlineMs=10800000",
            "100.003 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_seed_lock category=completed eventSequence=1 completedCount=1 totalCount=1 elapsedMs=500 stageElapsedMs=50",
            "100.004 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_preflight_executor category=completed eventSequence=2 completedCount=1 totalCount=1 elapsedMs=600 stageElapsedMs=20 executorAdmissionMs=20",
            "100.005 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_transaction_executor_admission category=completed eventSequence=3 completedCount=1 totalCount=1 elapsedMs=700 stageElapsedMs=20 executorAdmissionMs=20",
            "100.006 120 120 I ArgusObserverMeasure: state=fixture_phase_heartbeat phase=preparation profile=stress-proposed progressCaptureVersion=1 environmentCaptureVersion=1 "
            + environment
            + " stage=fixture_transaction_executor_admission category=completed eventSequence=3 completedCount=1 totalCount=1 elapsedMs=1000 stageElapsedMs=20 executorAdmissionMs=20 lastProgressAgeMs=200 droppedCount=0",
            "100.007 120 120 I ArgusObserverMeasure: state=fixture_phase_completed phase=preparation profile=stress-proposed elapsedMs=1100",
            "100.008 120 120 I ArgusObserverMeasure: state=fixture_setup_completed phase=preparation profile=stress-proposed elapsedMs=1101",
        ]

        evidence = smoke.fixture_phase_timing_evidence(
            "\n".join(lines), require_setup_diagnostics=True
        )

        self.assertEqual(evidence["status"], "incomplete")
        self.assertIn("fixture_native_progress_invalid", evidence["reasonCodes"])

    def test_invocation_diagnostics_forward_required_setup_capture(self):
        logcat_capture = _test_logcat_capture(
            "", "0.000", set(), status="complete"
        )
        complete_process_snapshot = {
            "status": "complete",
            "available": True,
            "complete": True,
            "reasonCodes": [],
            "exitCode": 0,
            "matchedProcessCount": 0,
        }
        crash_records = {
            tag: {"status": "clear", "entryCount": 0, "querySucceeded": True}
            for tag in smoke.DROPBOX_TAGS
        }
        crash_buffer_coverage = {
            "events": {"complete": True, "currentTargetCount": 0},
            "crash": {"complete": True, "currentTargetCount": 0},
        }

        with tempfile.TemporaryDirectory() as temporary:
            with (
                patch.object(
                    smoke,
                    "_run_capture",
                    return_value=subprocess.CompletedProcess([], 0, "", ""),
                ),
                patch.object(
                    smoke,
                    "fixture_phase_timing_evidence",
                    wraps=smoke.fixture_phase_timing_evidence,
                ) as parse_fixture_timing,
            ):
                smoke._capture_diagnostics(
                    ["adb", "-s", "device"],
                    Path(temporary),
                    "device",
                    "",
                    "0.000",
                    process_snapshot_evidence=complete_process_snapshot,
                    post_run_process_snapshot_evidence=complete_process_snapshot,
                    logcat_capture=logcat_capture,
                    crash_records=crash_records,
                    crash_buffer_coverage=crash_buffer_coverage,
                    require_setup_diagnostics=True,
                )

        self.assertIs(
            parse_fixture_timing.call_args.kwargs["require_setup_diagnostics"], True
        )

    def test_versioned_terminal_activity_heartbeat_includes_environment(self):
        environment = (
            "processCpuTimeMs=250 processThreadCount=12 processReadBytes=2000 "
            "processWriteBytes=1000 availableCpuCores=8 deviceCpuIdleTicks=201000 "
            "deviceCpuTotalTicks=501000 dataFreeBytes=3999990000 "
            "dataTotalBytes=64000000000 thermalStatus=0 wifiState=on"
        )
        events = "\n".join(
            (
                "100.000 120 120 I ArgusObserverMeasure: state=runtime_ready polls=1 elapsedMs=200",
                "100.001 120 120 I ArgusObserverMeasure: state=fixture_setup_started phase=preparation profile=stress-proposed deadlineMs=10800000",
                "100.002 120 120 I ArgusObserverMeasure: state=fixture_phase_started phase=preparation profile=stress-proposed progressCaptureVersion=1 environmentCaptureVersion=1 processCpuTimeMs=100 processThreadCount=12 processReadBytes=1000 processWriteBytes=500 availableCpuCores=8 deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000 dataFreeBytes=4000000000 dataTotalBytes=64000000000 thermalStatus=0 wifiState=on deadlineMs=10800000",
        "100.003 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_transaction_commit category=started eventSequence=1 completedCount=0 totalCount=1 elapsedMs=2500",
        "100.003 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_transaction_commit category=completed eventSequence=2 completedCount=1 totalCount=1 elapsedMs=3000 stageElapsedMs=100",
        "100.004 120 120 I ArgusObserverMeasure: state=fixture_phase_heartbeat phase=preparation profile=stress-proposed elapsedMs=4000 deadlineMs=10800000 progressCaptureVersion=1 stage=fixture_transaction_commit category=completed eventSequence=2 completedCount=1 totalCount=1 stageElapsedMs=100 executorAdmissionMs=2 lastProgressAgeMs=1000 droppedCount=0 "
                + environment
                + " environmentCaptureVersion=1",
                "100.005 120 120 I ArgusObserverMeasure: state=fixture_phase_completed phase=preparation profile=stress-proposed elapsedMs=5000",
                "100.006 120 120 I ArgusObserverMeasure: state=fixture_setup_completed phase=preparation profile=stress-proposed elapsedMs=5001",
            )
        )

        evidence = smoke.fixture_phase_timing_evidence(
            events, require_setup_diagnostics=True
        )

        self.assertEqual(evidence["status"], "complete")
        terminal_heartbeat = next(
            line for line in events.splitlines()
            if "state=fixture_phase_heartbeat" in line
        )
        self.assertIn("environmentCaptureVersion=1", terminal_heartbeat)
        self.assertIn("wifiState=on", terminal_heartbeat)

    def test_new_measurement_artifact_requires_versioned_setup_diagnostics(self):
        lines = [
            "11-29 09:00:00.000 120 120 I ArgusObserverMeasure: "
            "state=runtime_ready polls=1 elapsedMs=200",
            "11-29 09:00:01.000 120 120 I ArgusObserverMeasure: "
            "state=fixture_setup_started phase=preparation "
            "profile=stress-proposed deadlineMs=10800000",
            "11-29 09:00:02.000 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_started phase=preparation "
            "profile=stress-proposed progressCaptureVersion=1 "
            "environmentCaptureVersion=1 processCpuTimeMs=100 "
            "processThreadCount=12 processReadBytes=1000 "
            "processWriteBytes=500 availableCpuCores=8 "
            "deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000 "
            "dataFreeBytes=4000000000 dataTotalBytes=64000000000 "
                "thermalStatus=0 wifiState=on deadlineMs=10800000",
            "11-29 09:00:03.000 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_progress phase=preparation "
        "profile=stress-proposed category=started stage=fixture_transaction_commit "
        "eventSequence=1 completedCount=0 totalCount=1 elapsedMs=2500",
        "11-29 09:00:03.500 120 120 I ArgusObserverMeasure: "
        "state=fixture_phase_progress phase=preparation "
            "profile=stress-proposed category=completed stage=fixture_transaction_commit "
        "eventSequence=2 completedCount=1 totalCount=1 elapsedMs=3000 "
            "stageElapsedMs=100 executorAdmissionMs=2",
            "11-29 09:00:04.000 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_heartbeat phase=preparation "
            "profile=stress-proposed progressCaptureVersion=1 "
            "environmentCaptureVersion=1 processCpuTimeMs=150 "
            "processThreadCount=12 processReadBytes=1500 "
            "processWriteBytes=700 availableCpuCores=8 "
            "deviceCpuIdleTicks=201000 deviceCpuTotalTicks=501000 "
            "dataFreeBytes=3999990000 dataTotalBytes=64000000000 "
                "thermalStatus=0 wifiState=on stage=fixture_transaction_commit "
        "category=completed eventSequence=2 completedCount=1 "
            "totalCount=1 elapsedMs=4000 stageElapsedMs=100 "
            "executorAdmissionMs=2 lastProgressAgeMs=1000 droppedCount=0",
            "11-29 09:00:05.000 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_completed phase=preparation "
            "profile=stress-proposed elapsedMs=5000",
            "11-29 09:00:06.000 120 120 I ArgusObserverMeasure: "
            "state=fixture_setup_completed phase=preparation "
            "profile=stress-proposed elapsedMs=5001",
        ]

        valid = smoke.fixture_phase_timing_evidence(
            "\n".join(lines), require_setup_diagnostics=True
        )
        self.assertEqual(valid["status"], "complete")

        missing_version = [
            line.replace(" progressCaptureVersion=1", "") for line in lines
        ]
        malformed_version = [
            line.replace("progressCaptureVersion=1", "progressCaptureVersion=broken")
            for line in lines
        ]
        missing_environment_version = [
            line.replace("environmentCaptureVersion=1", "") for line in lines
        ]
        missing_heartbeat_environment_version = [
            line.replace("environmentCaptureVersion=1", "")
            if "state=fixture_phase_heartbeat" in line
            else line
            for line in lines
        ]
        for altered in (
            missing_version,
            malformed_version,
            missing_environment_version,
            missing_heartbeat_environment_version,
        ):
            evidence = smoke.fixture_phase_timing_evidence(
                "\n".join(altered), require_setup_diagnostics=True
            )
            self.assertEqual(evidence["status"], "incomplete")
            self.assertTrue(
                any(
                    reason in evidence["reasonCodes"]
                    for reason in (
                        "fixture_progress_capture_version_invalid",
                        "fixture_environment_capture_version_invalid",
                    )
                )
            )

    def test_version_one_setup_diagnostics_reject_invalid_progress_and_environment(self):
        lines = [
            "100.000 120 120 I ArgusObserverMeasure: "
            "state=runtime_ready polls=1 elapsedMs=200",
            "100.001 120 120 I ArgusObserverMeasure: "
            "state=fixture_setup_started profile=stress-proposed "
            "phase=preparation deadlineMs=10800000",
            "100.002 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_started phase=preparation "
            "profile=stress-proposed progressCaptureVersion=1 "
            "environmentCaptureVersion=1 processCpuTimeMs=100 "
            "processThreadCount=12 processReadBytes=1000 "
            "processWriteBytes=500 availableCpuCores=8 "
            "deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000 "
            "dataFreeBytes=4000000000 dataTotalBytes=64000000000 "
            "thermalStatus=0 wifiState=on deadlineMs=10800000",
        "100.003 120 120 I ArgusObserverMeasure: "
        "state=fixture_phase_progress phase=preparation "
        "profile=stress-proposed stage=fixture_verify_roots "
        "category=started eventSequence=1 completedCount=0 totalCount=1 "
        "elapsedMs=2500",
        "100.003 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_progress phase=preparation "
            "profile=stress-proposed stage=fixture_verify_roots "
        "category=completed eventSequence=2 completedCount=1 "
            "totalCount=1 elapsedMs=3000 stageElapsedMs=20",
            "100.004 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_completed phase=preparation "
            "profile=stress-proposed elapsedMs=4000",
            "100.005 120 120 I ArgusObserverMeasure: "
            "state=fixture_setup_completed phase=preparation "
            "profile=stress-proposed elapsedMs=4001",
        ]

        valid = smoke.fixture_phase_timing_evidence(
            "\n".join(lines), require_setup_diagnostics=True
        )
        self.assertEqual(valid["status"], "complete")

        invalid_progress = [
            line.replace("eventSequence=1 ", "")
            if "state=fixture_phase_progress" in line
            else line
            for line in lines
        ]
        progress_evidence = smoke.fixture_phase_timing_evidence(
            "\n".join(invalid_progress), require_setup_diagnostics=True
        )
        self.assertEqual(progress_evidence["status"], "incomplete")
        self.assertIn(
            "fixture_native_progress_invalid", progress_evidence["reasonCodes"]
        )

        unavailable_environment = [
            line.replace("processReadBytes=1000", "processReadBytes=unavailable")
            for line in lines
        ]
        environment_evidence = smoke.fixture_phase_timing_evidence(
            "\n".join(unavailable_environment), require_setup_diagnostics=True
        )
        self.assertEqual(environment_evidence["status"], "incomplete")
        self.assertIn(
            "fixture_environment_capture_incomplete",
            environment_evidence["reasonCodes"],
        )

        inconsistent_environment = [
            line.replace("deviceCpuIdleTicks=200000", "deviceCpuIdleTicks=600000")
            for line in lines
        ]
        relationship_evidence = smoke.fixture_phase_timing_evidence(
            "\n".join(inconsistent_environment), require_setup_diagnostics=True
        )
        self.assertEqual(relationship_evidence["status"], "incomplete")
        self.assertIn(
            "fixture_environment_capture_incomplete",
            relationship_evidence["reasonCodes"],
        )

    def test_native_progress_requires_a_complete_stage_lifecycle(self):
        event = {
            "state": "fixture_phase_progress",
            "phase": "preparation",
            "profileId": "stress-proposed",
            "phaseInstance": 1,
            "stage": "membership_insert_batches",
            "category": "progress",
            "eventSequence": 1,
            "completedCount": 1,
            "totalCount": 1,
            "elapsedMs": 300,
            "stageElapsedMs": 20,
        }

        self.assertFalse(smoke._fixture_progress_events_valid([event]))

    def test_native_progress_rejects_failed_stage_after_completed_work(self):
        logcat = _fixture_progress_logcat(failed_stage=True)

        progress = smoke.fixture_phase_timing_evidence(logcat)

        self.assertFalse(
            smoke._fixture_progress_events_valid(progress["nativeProgressEvents"])
        )
        self.assertEqual(progress["status"], "failed")
        self.assertTrue(
            any(
                event.get("stage") == "fixture_verify_roots"
                and event.get("category") == "failed"
                for event in progress["failureEvents"]
            )
        )

    def test_native_progress_after_phase_completion_is_invalid(self):
        lines = [
            "100.000 120 120 I ArgusObserverMeasure: state=runtime_ready polls=1 elapsedMs=200",
            "100.001 120 120 I ArgusObserverMeasure: state=fixture_setup_started phase=preparation profile=stress-proposed deadlineMs=1000",
            "100.002 120 120 I ArgusObserverMeasure: state=fixture_phase_started phase=preparation profile=stress-proposed progressCaptureVersion=1 environmentCaptureVersion=1 processCpuTimeMs=100 processThreadCount=12 processReadBytes=1000 processWriteBytes=500 availableCpuCores=8 deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000 dataFreeBytes=4000000000 dataTotalBytes=64000000000 thermalStatus=0 wifiState=on deadlineMs=1000",
            "100.003 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_verify_roots category=started eventSequence=1 completedCount=0 totalCount=1 elapsedMs=300",
            "100.004 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_verify_roots category=completed eventSequence=2 completedCount=1 totalCount=1 elapsedMs=400 stageElapsedMs=100",
            "100.005 120 120 I ArgusObserverMeasure: state=fixture_phase_completed phase=preparation profile=stress-proposed elapsedMs=500",
            "100.006 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_transaction_commit category=started eventSequence=3 completedCount=0 totalCount=1 elapsedMs=600",
            "100.007 120 120 I ArgusObserverMeasure: state=fixture_phase_progress phase=preparation profile=stress-proposed stage=fixture_transaction_commit category=completed eventSequence=4 completedCount=1 totalCount=1 elapsedMs=700 stageElapsedMs=100",
            "100.008 120 120 I ArgusObserverMeasure: state=fixture_setup_completed phase=preparation profile=stress-proposed elapsedMs=800",
        ]

        evidence = smoke.fixture_phase_timing_evidence(
            "\n".join(lines), require_setup_diagnostics=True
        )

        self.assertEqual(evidence["status"], "incomplete")
        self.assertIn("fixture_native_progress_invalid", evidence["reasonCodes"])

    def test_fixture_phase_evidence_rejects_missing_or_dropped_native_progress(self):
        header = (
            "100.000 120 120 I ArgusObserverMeasure: "
            "state=runtime_ready polls=1 elapsedMs=200",
            "100.001 120 120 I ArgusObserverMeasure: "
            "state=fixture_setup_started profile=stress-proposed "
            "phase=preparation deadlineMs=10800000",
            "100.002 120 120 I ArgusObserverMeasure: "
            "state=fixture_phase_started phase=preparation "
            "profile=stress-proposed deadlineMs=10800000",
        )
        missing = smoke.fixture_phase_timing_evidence(
            "\n".join(
                (*header,
                 "100.003 120 120 I ArgusObserverMeasure: "
                 "state=fixture_phase_heartbeat phase=preparation "
                 "profile=stress-proposed progressCaptureVersion=1 "
                 "stage=unavailable category=unavailable droppedCount=0 "
                 "elapsedMs=30000 deadlineMs=10800000")
            )
        )
        self.assertEqual(missing["status"], "incomplete")
        self.assertIn("fixture_native_progress_missing", missing["reasonCodes"])

        dropped = smoke.fixture_phase_timing_evidence(
            "\n".join(
                (*header,
                 "100.003 120 120 I ArgusObserverMeasure: "
                 "state=fixture_phase_progress phase=preparation "
                 "profile=stress-proposed stage=membership_insert_batches "
                 "category=progress eventSequence=2 completedCount=32 "
                 "totalCount=196 elapsedMs=30000",
                 "100.004 120 120 I ArgusObserverMeasure: "
                 "state=fixture_phase_heartbeat phase=preparation "
                 "profile=stress-proposed progressCaptureVersion=1 "
                 "stage=membership_insert_batches category=progress "
                 "eventSequence=2 completedCount=32 totalCount=196 "
                 "droppedCount=1 elapsedMs=30001 deadlineMs=10800000")
            )
        )
        self.assertEqual(dropped["status"], "incomplete")
        self.assertIn("fixture_progress_events_dropped", dropped["reasonCodes"])

        capture_failed = smoke.fixture_phase_timing_evidence(
            "\n".join(
                (*header,
                 "100.003 120 120 E ArgusObserverMeasure: "
                 "state=fixture_progress_capture_failed phase=preparation "
                 "category=linkage errorType=UnsatisfiedLinkError")
            )
        )
        self.assertEqual(capture_failed["status"], "failed")

    def test_fixture_phase_completion_requires_elapsed_time_for_each_phase(self):
        evidence = smoke.fixture_phase_timing_evidence(
            _fixture_progress_logcat(second_phase_without_elapsed=True),
            require_setup_diagnostics=True,
        )

        self.assertEqual(evidence["status"], "incomplete")
        self.assertIn(
            "fixture_phase_completion_timing_missing", evidence["reasonCodes"]
        )
        self.assertEqual(
            [phase["phase"] for phase in evidence["completedPhases"]],
            ["preparation"],
        )

    def test_fixture_phase_heartbeat_requires_a_valid_native_drop_count(self):
        for dropped_count in (None, "unavailable"):
            with self.subTest(dropped_count=dropped_count):
                evidence = smoke.fixture_phase_timing_evidence(
                    _fixture_progress_logcat(dropped_count=dropped_count),
                    require_setup_diagnostics=True,
                )

                self.assertEqual(evidence["status"], "incomplete")
                self.assertIn(
                    "fixture_progress_drop_count_invalid", evidence["reasonCodes"]
                )

    def test_missing_fixture_phase_logs_are_explicitly_unavailable(self):
        evidence = smoke.fixture_phase_timing_evidence("")

        self.assertEqual(evidence["status"], "unavailable")
        self.assertEqual(evidence["reasonCodes"], ["fixture_phase_logs_missing"])

    def test_fixture_timing_evidence_rejects_unfinished_setup(self):
        logcat = "\n".join(
            (
                "100.000 120 120 I ArgusObserverMeasure: "
                "state=runtime_ready polls=1 elapsedMs=200",
                "100.001 120 120 I ArgusObserverMeasure: "
                "state=fixture_setup_started profile=representative-proposed "
                "phase=validation deadlineMs=120000",
                "100.002 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_started phase=validation "
                "profile=representative-proposed deadlineMs=120000",
                "100.010 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_completed phase=validation "
                "profile=representative-proposed elapsedMs=8",
            )
        )

        evidence = smoke.fixture_phase_timing_evidence(logcat)

        self.assertEqual(evidence["status"], "incomplete")
        self.assertIn(
            "fixture_setup_start_completion_mismatch",
            evidence["reasonCodes"],
        )

    def test_fixture_failure_is_terminal_and_keeps_its_stage_and_category(self):
        logcat = "\n".join(
            (
                "100.000 120 120 I ArgusObserverMeasure: "
                "state=runtime_ready polls=1 elapsedMs=200",
                "100.001 120 120 I ArgusObserverMeasure: "
                "state=fixture_setup_started profile=correctness-anchor "
                "phase=validation deadlineMs=900000",
                "100.002 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_started phase=validation "
                "profile=correctness-anchor deadlineMs=900000",
                "100.010 120 120 I ArgusObserverMeasure: "
                "state=fixture_phase_completed phase=validation "
                "profile=correctness-anchor elapsedMs=8",
                "100.011 120 120 E ArgusObserverMeasure: "
                "state=fixture_failure reason=fixture_native_failure "
                "stage=retained_fixture_validation "
                "category=FixtureManifestMismatch deadlineMs=900000 elapsedMs=2",
            )
        )

        evidence = smoke.fixture_phase_timing_evidence(logcat)

        self.assertEqual(evidence["status"], "failed")
        self.assertEqual(
            evidence["failureEvents"],
            [
                {
                    "state": "fixture_failure",
                    "profileId": "correctness-anchor",
                    "stage": "retained_fixture_validation",
                    "category": "FixtureManifestMismatch",
                    "deadlineMs": 900000,
                    "elapsedMs": 2,
                }
            ],
        )
        self.assertNotIn(
            "fixture_setup_start_completion_mismatch",
            evidence["reasonCodes"],
        )


class ObserverMeasurementSmokeResultTests(unittest.TestCase):
    def test_diagnostic_text_redacts_private_serial_credentials_and_home_user(self):
        serial = "test-device-serial-sentinel"
        text = (
            f"device={serial} token=secret-value password: hunter2 "
            "/Users/example-user/measurement.log "
            'payload={"token":"json-secret","password": "quoted password"}'
        )

        sanitized = smoke._sanitize_diagnostic_text(text, (serial,))

        self.assertNotIn(serial, sanitized)
        self.assertNotIn("secret-value", sanitized)
        self.assertNotIn("hunter2", sanitized)
        self.assertNotIn("json-secret", sanitized)
        self.assertNotIn("quoted password", sanitized)
        self.assertIn('"token":"[redacted]"', sanitized)
        self.assertIn('"password": "[redacted]"', sanitized)
        self.assertNotIn("/Users/example-user", sanitized)
        self.assertIn("[redacted]", sanitized)

    def test_diagnostic_text_is_bounded_and_marks_truncation(self):
        sanitized = smoke._sanitize_diagnostic_text(
            "diagnostic-entry " * smoke.MAX_DIAGNOSTIC_BYTES
        )

        self.assertLessEqual(
            len(sanitized.encode("utf-8")), smoke.MAX_DIAGNOSTIC_BYTES
        )
        self.assertTrue(sanitized.startswith("\n[diagnostic text truncated]\n"))

    def test_command_evidence_redacts_device_serial(self):
        serial = "test-device-serial-sentinel"

        sanitized = smoke._sanitize_command(
            ["adb", "-s", serial, "shell", "am", "instrument"], serial
        )

        self.assertNotIn(serial, sanitized)
        self.assertEqual(sanitized[2], "<private-target-reference>")

    def test_command_evidence_removes_absolute_adb_executable_path(self):
        serial = "test-device-serial-sentinel"
        executable = "/opt/android-sdk/platform-tools/adb"

        sanitized = smoke._sanitize_command(
            [executable, "-s", serial, "shell", "am", "instrument"], serial
        )

        self.assertEqual(sanitized[0], "adb")
        self.assertNotIn("/opt/android-sdk", json.dumps(sanitized))

    def test_helper_kills_process_group_when_stdout_limit_is_exceeded(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "escaped-child-survived"
            child = (
                "import pathlib,time; time.sleep(0.4); "
                f"pathlib.Path({str(marker)!r}).write_text('survived')"
            )
            parent = (
                "import subprocess,sys,time; "
                f"subprocess.Popen([sys.executable,'-c',{child!r}]); "
                "print('child-started',flush=True); "
                "sys.stdout.write('x'*1000000); sys.stdout.flush(); time.sleep(5)"
            )
            started = time.monotonic()
            with patch.object(smoke, "MAX_SUBPROCESS_STDOUT_BYTES", 4096, create=True):
                result = smoke._run_capture([sys.executable, "-c", parent], timeout=8)
            elapsed = time.monotonic() - started
            time.sleep(0.6)

        self.assertEqual(result.returncode, 125)
        self.assertIn("stdout output limit exceeded", result.stderr)
        self.assertLessEqual(len(result.stdout.encode("utf-8")), 4096)
        self.assertLess(elapsed, 3)
        self.assertFalse(marker.exists(), "the subprocess group must be cleaned up")

    def test_helper_accepts_stdout_and_stderr_at_exact_limits(self):
        code = (
            "import sys; sys.stdout.write('four'); sys.stderr.write('tri')"
        )
        with (
            patch.object(smoke, "MAX_SUBPROCESS_STDOUT_BYTES", 4, create=True),
            patch.object(smoke, "MAX_SUBPROCESS_STDERR_BYTES", 3, create=True),
        ):
            result = smoke._run_capture([sys.executable, "-c", code], timeout=2)

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "four")
        self.assertEqual(result.stderr, "tri")

    def test_helper_kills_process_group_when_stderr_limit_is_exceeded(self):
        code = "import sys,time; sys.stderr.write('x'*1000000); sys.stderr.flush(); time.sleep(5)"
        with patch.object(smoke, "MAX_SUBPROCESS_STDERR_BYTES", 4096, create=True):
            result = smoke._run_capture([sys.executable, "-c", code], timeout=8)

        self.assertEqual(result.returncode, 125)
        self.assertIn("stderr output limit exceeded", result.stderr)
        self.assertLessEqual(len(result.stderr.encode("utf-8")), 4096 + 256)

    def test_helper_timeout_terminates_and_reaps_process_group_with_partial_output(self):
        code = "import sys,time; print('partial before timeout',flush=True); time.sleep(5)"
        result = smoke._run_capture([sys.executable, "-c", code], timeout=0.1)

        self.assertEqual(result.returncode, 124)
        self.assertIn("partial before timeout", result.stdout)
        self.assertIn("timed out", result.stderr)

    def test_helper_reaps_child_when_pipe_registration_fails(self):
        spawned = []
        real_popen = smoke.subprocess.Popen

        def track_process(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            spawned.append(process)
            return process

        try:
            with (
                patch.object(smoke.subprocess, "Popen", side_effect=track_process),
                patch.object(
                    smoke.selectors.DefaultSelector,
                    "register",
                    side_effect=OSError("synthetic selector setup failure"),
                ),
            ):
                result = smoke._run_bounded_capture(
                    [sys.executable, "-c", "import time; time.sleep(30)"], timeout=5
                )
        finally:
            for process in spawned:
                if process.poll() is None:
                    smoke._signal_process_group(process, signal.SIGKILL)
                    process.wait(timeout=smoke.PROCESS_CLEANUP_TIMEOUT_SECONDS)

        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll(), "the spawned child must be reaped")
        self.assertEqual(result.returncode, 126)
        self.assertTrue(result.cleanup_complete)
        self.assertIn("capture setup failed", result.stderr)

    def test_helper_rejects_nonfinite_or_negative_timeout_before_spawn(self):
        for timeout in (-1, float("inf"), float("nan")):
            with self.subTest(timeout=timeout), patch.object(
                smoke.subprocess, "Popen"
            ) as popen:
                with self.assertRaisesRegex(ValueError, "finite range"):
                    smoke._run_bounded_capture([sys.executable, "-c", "pass"], timeout)
                popen.assert_not_called()

    def test_helper_does_not_rearm_force_kill_while_pipe_owner_is_detached(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_path = Path(directory) / "detached-child.pid"
            child = (
                "import os,pathlib,signal,time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"pathlib.Path({str(pid_path)!r}).write_text(str(os.getpid())); "
                "time.sleep(2)"
            )
            parent = (
                "import subprocess,sys,time; "
                f"subprocess.Popen([sys.executable,'-c',{child!r}], "
                "start_new_session=True, stdout=sys.stdout, stderr=sys.stderr); "
                "print('detached child started',flush=True); time.sleep(5)"
            )
            started = time.monotonic()
            try:
                with (
                    patch.object(smoke, "PROCESS_TERMINATION_GRACE_SECONDS", 0.02),
                    patch.object(smoke, "PROCESS_CLEANUP_TIMEOUT_SECONDS", 0.1),
                ):
                    result = smoke._run_capture(
                        [sys.executable, "-c", parent], timeout=0.2
                    )
            finally:
                if pid_path.exists():
                    try:
                        os.kill(int(pid_path.read_text(encoding="utf-8")), signal.SIGKILL)
                    except (OSError, ValueError):
                        pass
            elapsed = time.monotonic() - started

        self.assertEqual(result.returncode, 124)
        self.assertIn("subprocess cleanup incomplete", result.stderr)
        self.assertLess(elapsed, 1.0)

    def test_helper_bounds_pipe_drain_after_parent_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            pid_path = Path(directory) / "detached-child.pid"
            child = (
                "import os,pathlib,signal,time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"pathlib.Path({str(pid_path)!r}).write_text(str(os.getpid())); "
                "time.sleep(2)"
            )
            parent = (
                "import subprocess,sys; "
                f"subprocess.Popen([sys.executable,'-c',{child!r}], "
                "start_new_session=True, stdout=sys.stdout, stderr=sys.stderr); "
                "print('detached child started',flush=True)"
            )
            started = time.monotonic()
            try:
                with (
                    patch.object(smoke, "PROCESS_TERMINATION_GRACE_SECONDS", 0.02),
                    patch.object(smoke, "PROCESS_CLEANUP_TIMEOUT_SECONDS", 0.1),
                ):
                    result = smoke._run_capture(
                        [sys.executable, "-c", parent], timeout=5
                    )
            finally:
                if pid_path.exists():
                    try:
                        os.kill(int(pid_path.read_text(encoding="utf-8")), signal.SIGKILL)
                    except (OSError, ValueError):
                        pass
            elapsed = time.monotonic() - started

        self.assertEqual(result.returncode, 126)
        self.assertIn("subprocess cleanup incomplete", result.stderr)
        self.assertLess(elapsed, 1.0)

    def test_helper_timeout_returns_sanitized_structured_failure(self):
        serial = "test-device-serial-sentinel"
        command = ["adb", "-s", serial, "shell", "dumpsys", "activity"]
        timeout = subprocess.TimeoutExpired(
            command,
            2,
            output=f"partial output for {serial}".encode(),
            stderr=f"device {serial} did not respond".encode(),
        )

        with patch.object(
            smoke,
            "_run_bounded_capture",
            return_value=smoke.BoundedProcessResult(
                args=command,
                returncode=124,
                stdout=timeout.output.decode(),
                stderr=timeout.stderr.decode(),
                timed_out=True,
                output_limit_streams=(),
                cleanup_complete=True,
            ),
        ):
            result = smoke._run_capture(command, timeout=2)

        self.assertEqual(result.returncode, 124)
        self.assertEqual(result.args[2], smoke.PRIVATE_TARGET_REFERENCE)
        self.assertIn("partial output", result.stdout)
        self.assertIn("did not respond", result.stderr)
        self.assertNotIn(serial, str(result.args))
        self.assertNotIn(serial, result.stdout + result.stderr)
        self.assertIn("timed out", result.stderr)

    def test_helper_timeout_retains_latest_state_within_diagnostic_bound(self):
        command = ["adb", "-s", "test-device-serial-sentinel", "shell", "logcat"]
        latest_state = "last harness state: Runtime unavailable"
        output = "early diagnostic entry\n" + (
            "x" * (smoke.MAX_DIAGNOSTIC_BYTES + len(latest_state))
        ) + latest_state
        timeout = subprocess.TimeoutExpired(command, 2, output=output.encode())

        with patch.object(
            smoke,
            "_run_bounded_capture",
            return_value=smoke.BoundedProcessResult(
                args=command,
                returncode=124,
                stdout=output,
                stderr="",
                timed_out=True,
                output_limit_streams=(),
                cleanup_complete=True,
            ),
        ):
            result = smoke._run_capture(command, timeout=2)

        self.assertLessEqual(
            len(result.stdout.encode("utf-8")), smoke.MAX_DIAGNOSTIC_BYTES
        )
        self.assertIn(latest_state, result.stdout)
        self.assertNotIn("early diagnostic entry", result.stdout)

    def test_streamed_logcat_keeps_fixture_events_when_diagnostic_tail_truncates(self):
        start = (
            "100.100 55 55 I ArgusObserverMeasure: "
            "state=fixture_setup_started profileId=correctness-anchor phase=preparation\n"
        )
        noise = "".join(
            f"100.{index + 200:03d} 55 55 I ArgusObserverMeasure: detail={'x' * 80}\n"
            for index in range(20)
        )
        complete = (
            "100.500 55 55 I ArgusObserverMeasure: "
            "state=fixture_setup_completed profileId=correctness-anchor "
            "phase=preparation elapsedMs=400\n"
        )

        class Process:
            def __init__(self):
                self.stdout = io.BytesIO((start + noise + complete).encode())
                self.stderr = io.BytesIO()
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = -15

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

        process = Process()
        with (
            patch.object(smoke, "MAX_LOGCAT_CAPTURE_TEXT_BYTES", 512),
            patch.object(smoke.subprocess, "Popen", return_value=process),
        ):
            capture = smoke.InvocationLogcatCapture(
                ["adb", "-s", "test-device"],
                "test-device",
                "100.000",
                {"55"},
            )
            capture.start()
            result = capture.stop()

        self.assertEqual("incomplete", result.status)
        self.assertTrue(result.diagnostic_truncated)
        self.assertEqual("complete", result.fixture_event_status)
        self.assertLessEqual(
            len(result.diagnostic_text.encode("utf-8")),
            smoke.MAX_LOGCAT_CAPTURE_TEXT_BYTES,
        )
        self.assertIn("state=fixture_setup_started", result.fixture_event_text)
        self.assertIn("state=fixture_setup_completed", result.fixture_event_text)
        timing = smoke.fixture_phase_timing_evidence(result.fixture_event_text)
        self.assertEqual(1, len(timing["completedSetups"]))

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with (
                patch.object(
                    smoke,
                    "_run_capture",
                    return_value=subprocess.CompletedProcess(
                        ["adb", "shell"], 0, "", ""
                    ),
                ),
                patch.object(
                    smoke,
                    "_filtered_dropbox_output",
                    return_value=json.dumps(
                        {"querySucceeded": True, "entryCount": 0, "entries": []}
                    ),
                ),
            ):
                smoke._capture_diagnostics(
                    ["adb", "-s", "test-device"],
                    output_dir,
                    "test-device",
                    "JUnit pass",
                    "100.000",
                    {"55"},
                    {"status": "complete", "reasonCodes": [], "matchedProcessCount": 1},
                    {},
                    {"status": "complete", "reasonCodes": [], "processCount": 0},
                    result,
                )
            retained_events = (output_dir / "fixture-events.jsonl").read_text()
            logcat_evidence = json.loads(
                (output_dir / "logcat-evidence.json").read_text()
            )
            self.assertIn("state=fixture_setup_started", retained_events)
            self.assertNotIn(
                "state=fixture_setup_started",
                (output_dir / "logcat-relevant.txt").read_text(),
            )
            self.assertEqual("complete", logcat_evidence["fixtureEventCaptureStatus"])
            self.assertTrue(logcat_evidence["diagnosticTextTruncated"])

    def test_interrupted_logcat_marks_fixture_events_incomplete(self) -> None:
        event = (
            "100.100 55 55 I ArgusObserverMeasure: "
            "state=fixture_setup_started profileId=correctness-anchor phase=preparation\n"
        )

        class Process:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(event.encode())
                self.stderr = io.BytesIO()
                self.returncode: int | None = None

            def poll(self) -> int | None:
                return self.returncode

        process = Process()
        with patch.object(smoke.subprocess, "Popen", return_value=process):
            capture = smoke.InvocationLogcatCapture(
                ["adb", "-s", "test-device"],
                "test-device",
                "100.000",
                {"55"},
            )
            capture.start()
            assert capture._stdout_thread is not None
            capture._stdout_thread.join(timeout=1)
            process.returncode = 1
            result = capture.stop()

        self.assertEqual("incomplete", result.fixture_event_status)
        self.assertEqual(1, result.fixture_event_count)
        self.assertIn(
            "collector_exited_before_invocation_completed",
            result.fixture_event_reason_codes,
        )

    def test_logcat_start_boundary_uses_latest_monotonic_timestamp(self):
        command = ["adb", "-s", "test-device-serial-sentinel", "logcat", "-d", "-t", "1"]
        output = (
            "--------- beginning of main\n"
            "  8912.864   763   763 I wpa_supplicant: previous device log\n"
        )

        with patch.object(
            smoke,
            "_run_capture",
            return_value=subprocess.CompletedProcess(command, 0, output, ""),
        ) as run_capture:
            boundary = smoke._logcat_start_time(command[:3])

        self.assertEqual(boundary, "8912.865")
        self.assertEqual(run_capture.call_args.args[0][3:], ["logcat", "-d", "-t", "1", "-v", "monotonic"])

    def test_logcat_start_boundary_rejects_unparseable_buffer_entries(self):
        command = ["adb", "-s", "test-device-serial-sentinel", "logcat", "-d", "-t", "1"]
        result = subprocess.CompletedProcess(
            command,
            0,
            "  8912.864   763   763 I old-process: earlier entry\n"
            "not a monotonic logcat entry\n",
            "",
        )

        with patch.object(smoke, "_run_capture", return_value=result):
            with self.assertRaisesRegex(RuntimeError, "could not parse"):
                smoke._logcat_start_time(command[:3])

    def test_empty_logcat_buffer_has_a_valid_zero_boundary(self):
        command = ["adb", "-s", "test-device-serial-sentinel", "logcat", "-d", "-t", "1"]
        result = subprocess.CompletedProcess(
            command, 0, "--------- beginning of main\n", ""
        )

        with patch.object(smoke, "_run_capture", return_value=result):
            boundary = smoke._logcat_start_time(command[:3])

        self.assertEqual(boundary, "0.000")

    def test_failed_sample_pull_does_not_persist_host_paths(self):
        serial = "test-device-serial-sentinel"
        sample_name = "observer-measurement-0123456789abcdef0123456789abcdef.jsonl"
        command = ["adb", "-s", serial, "pull", "remote", "/tmp/private-sample.jsonl"]
        failure = subprocess.CompletedProcess(
            command,
            1,
            "",
            f"failed to copy from /sdcard/{serial} to /tmp/private-sample.jsonl",
        )

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with patch.object(smoke, "_run_capture", return_value=failure):
                validations = smoke._validate_new_samples(
                    ["adb", "-s", serial], {sample_name}, output_dir
                )
            persisted = (output_dir / "sample-extraction.txt").read_text(
                encoding="utf-8"
            )

        self.assertEqual(validations[0]["extractionError"], "sample extraction failed")
        extraction = validations[0]["extraction"]
        self.assertEqual(extraction["exitCode"], 1)
        self.assertIn("failed to copy", extraction["stderr"])
        self.assertNotIn(serial, json.dumps(extraction))
        self.assertNotIn("/tmp/private-sample.jsonl", json.dumps(extraction))
        self.assertNotIn(serial, persisted)
        self.assertNotIn("/tmp/private-sample.jsonl", persisted)

    def test_pull_result_survives_destination_outside_evidence_root(self):
        serial = "test-device-serial-sentinel"
        command = ["adb", "-s", serial, "pull", "remote", "/tmp/private-sample.jsonl"]
        pull = subprocess.CompletedProcess(
            command,
            23,
            f"copy attempted for {serial} to /tmp/private-sample.jsonl",
            f"pull failed for {serial} at /tmp/private-sample.jsonl",
        )

        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as other:
            destination = Path(other) / "private-sample.jsonl"
            result = smoke._serialize_pull_result(
                pull, destination, Path(root), (serial,)
            )

        self.assertEqual(result["exitCode"], 23)
        self.assertEqual(result["destination"], "private-sample.jsonl")
        self.assertNotIn(serial, json.dumps(result))
        self.assertNotIn(str(destination), json.dumps(result))
        self.assertIn("copy attempted", result["stdout"])
        self.assertIn("pull failed", result["stderr"])

    def test_filesystem_harness_error_keeps_cause_without_host_path(self):
        error = PermissionError(13, "Permission denied", "/opt/private/output.json")

        message = smoke._safe_harness_error(error, ())

        self.assertIn("PermissionError", message)
        self.assertIn("Permission denied", message)
        self.assertNotIn("/opt/private", message)

    def test_message_only_filesystem_error_keeps_its_cause(self):
        message = smoke._safe_harness_error(OSError("database unavailable"), ())

        self.assertIn("database unavailable", message)

    def test_failed_sample_report_does_not_persist_host_paths(self):
        serial = "test-device-serial-sentinel"
        sample_name = "observer-measurement-0123456789abcdef0123456789abcdef.jsonl"

        def fake_run_capture(command, timeout=30):
            if "pull" in command:
                Path(command[-1]).write_text("sample", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, "", "")
            report_path = Path(command[command.index("--output") + 1])
            report_path.write_text(
                "partial report contains /tmp/private-report.json",
                encoding="utf-8",
            )
            return subprocess.CompletedProcess(
                command, 1, "", "failed to write /tmp/private-report.json"
            )

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with patch.object(smoke, "_run_capture", side_effect=fake_run_capture):
                validations = smoke._validate_new_samples(
                    ["adb", "-s", serial], {sample_name}, output_dir
                )
            report_path = output_dir / f"{sample_name}.report.json"
            partial_report_removed = not report_path.exists()
            persisted = (output_dir / "sample-extraction.txt").read_text(
                encoding="utf-8"
            ) + json.dumps(validations)

        self.assertEqual(
            validations[0]["reportError"], "sample report validation failed"
        )
        self.assertTrue(partial_report_removed)
        self.assertNotIn("/tmp/private-report.json", persisted)

    def test_logcat_evidence_keeps_only_measurement_processes(self):
        app_pid = 424
        runner_pid = 525
        text = "\n".join(
            [
                f"10.000 100 100 I ActivityManager: Start proc {app_pid}:{smoke.APP_PACKAGE}/u0a1 for activity",
                f"10.010 {app_pid} {app_pid} I ArgusObserverMeasure: state=runtime_ready",
                f"10.020 {app_pid} {app_pid} E flutter: native bridge initialization failed",
                f"10.030 100 100 I ActivityManager: Start proc {runner_pid}:{smoke.INSTRUMENTATION_PACKAGE}/u0a2 for instrumentation",
                f"10.040 {runner_pid} {runner_pid} E TestRunner: instrumentation failure",
                "10.050 100 100 I ActivityManager: Start proc 777:unrelated.app/u0a3 for activity",
                "10.060 777 777 E flutter: unrelated process data",
                "10.070 777 777 E ArgusObserverMeasure: spoofed measurement tag",
                f"10.080 100 100 I ActivityTaskManager: Displayed {smoke.APP_PACKAGE}/.ObserverMeasurementActivity",
                f"12.100 100 100 I ActivityManager: Start proc 888:{smoke.APP_PACKAGE}/u0a4 for activity",
                "12.110 888 888 E ArgusObserverMeasure: monotonic initialization failure",
                "12.120 777 777 E ArgusObserverMeasure: monotonic spoofed tag",
            ]
        )

        filtered, counts = smoke._filter_target_logcat(text, "9.000")

        self.assertIn("state=runtime_ready", filtered)
        self.assertIn("native bridge initialization failed", filtered)
        self.assertIn("monotonic initialization failure", filtered)
        self.assertIn("instrumentation failure", filtered)
        self.assertIn("Displayed " + smoke.APP_PACKAGE, filtered)
        self.assertNotIn("unrelated process data", filtered)
        self.assertNotIn("spoofed measurement tag", filtered)
        self.assertNotIn("monotonic spoofed tag", filtered)
        self.assertEqual(counts["unparseable_entry_count"], 0)

    def test_logcat_keeps_current_failure_from_process_started_before_boundary(self):
        app_pid = 424
        text = "\n".join(
            [
                f"10.000 100 100 I ActivityManager: Start proc {app_pid}:{smoke.APP_PACKAGE}/u0a1 for activity",
                f"11.010 {app_pid} {app_pid} E flutter: current initialization failure",
            ]
        )

        filtered, counts = smoke._filter_target_logcat(
            text, "11.000", initial_target_pids={str(app_pid)}
        )

        self.assertNotIn("Start proc", filtered)
        self.assertIn("current initialization failure", filtered)
        self.assertEqual(counts["excluded_before_boundary_count"], 1)

    def test_logcat_drops_pid_after_it_is_reused_by_an_unrelated_process(self):
        app_pid = "424"
        text = "\n".join(
            [
                f"11.010 100 100 I ActivityManager: Start proc {app_pid}:{smoke.APP_PACKAGE}/u0a1 for activity",
                f"11.020 {app_pid} {app_pid} E flutter: current initialization failure",
                f"11.030 100 100 I ActivityManager: Start proc {app_pid}:unrelated.app/u0a2 for activity",
                f"11.040 {app_pid} {app_pid} E flutter: unrelated reused-pid data",
            ]
        )

        filtered, _ = smoke._filter_target_logcat(
            text, "11.000", initial_target_pids={app_pid}
        )

        self.assertIn("current initialization failure", filtered)
        self.assertNotIn("unrelated reused-pid data", filtered)

    def test_capture_diagnostics_rejects_pid_reuse_without_a_lifecycle_record(self):
        logcat = "\n".join(
            [
                f"100.010 100 100 I ActivityManager: Start proc 424:{smoke.APP_PACKAGE}/u0a1 for activity",
                "100.020 424 424 E flutter: unrelated reused-pid data",
                "100.030 425 425 E flutter: second reused-pid record",
            ]
        )

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with (
                patch.object(
                    smoke,
                    "_run_capture",
                    side_effect=[
                        subprocess.CompletedProcess(["adb", "logcat"], 0, logcat, ""),
                        subprocess.CompletedProcess(["adb", "activities"], 0, "", ""),
                    ],
                ),
                patch.object(
                    smoke,
                    "_filtered_dropbox_output",
                    return_value=json.dumps(
                        {"querySucceeded": True, "entryCount": 0, "entries": []}
                    ),
                ),
            ):
                result = smoke._capture_diagnostics(
                    ["adb", "-s", "test-device"],
                    output_dir,
                    "test-device",
                    "JUnit failure",
                    "100.000",
                    {"425"},
                    {"status": "complete", "reasonCodes": [], "matchedProcessCount": 1},
                    {"424": "unrelated.app", "425": "unrelated.app"},
                    {"status": "complete", "reasonCodes": [], "processCount": 2},
                    _test_logcat_capture(logcat, "100.000", {"425"}),
                )
            persisted = (output_dir / "logcat-relevant.txt").read_text(
                encoding="utf-8"
            )

        self.assertNotIn("unrelated reused-pid data", persisted)
        self.assertNotIn("second reused-pid record", persisted)
        self.assertEqual(result["logcatEvidenceStatus"], "incomplete")
        self.assertIn(
            "target_pid_identity_changed_without_start_event",
            result["logcatEvidenceReasonCodes"],
        )

    def test_capture_diagnostics_rejects_target_restart_before_unrelated_snapshot(self):
        logcat = "\n".join(
            [
                f"100.010 100 100 I ActivityManager: Start proc 424:{smoke.APP_PACKAGE}/u0a1 for activity",
                "100.020 424 424 I ArgusObserverMeasure: state=runtime_ready polls=0 elapsedMs=10",
                "100.030 100 100 I ActivityManager: Start proc 424:unrelated.app/u0a2 for service",
                f"100.040 100 100 I ActivityManager: Start proc 424:{smoke.APP_PACKAGE}/u0a1 for activity",
                "100.050 424 424 I ArgusObserverMeasure: state=fixture_setup_started profile=stress-proposed phase=preparation deadlineMs=1000",
            ]
        )

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with (
                patch.object(
                    smoke,
                    "_run_capture",
                    side_effect=[
                        subprocess.CompletedProcess(["adb", "logcat"], 0, logcat, ""),
                        subprocess.CompletedProcess(["adb", "activities"], 0, "", ""),
                    ],
                ),
                patch.object(
                    smoke,
                    "_filtered_dropbox_output",
                    return_value=json.dumps(
                        {"querySucceeded": True, "entryCount": 0, "entries": []}
                    ),
                ),
            ):
                result = smoke._capture_diagnostics(
                    ["adb", "-s", "test-device"],
                    output_dir,
                    "test-device",
                    "JUnit failure",
                    "100.000",
                    set(),
                    {
                        "status": "complete",
                        "available": True,
                        "complete": True,
                        "reasonCodes": [],
                        "processCount": 479,
                        "matchedProcessCount": 0,
                    },
                    {"424": "unrelated.app"},
                    {
                        "status": "complete",
                        "available": True,
                        "complete": True,
                        "reasonCodes": [],
                        "processCount": 479,
                    },
                    _test_logcat_capture(logcat, "100.000", set()),
                )
                logcat_evidence = json.loads(
                    (output_dir / "logcat-evidence.json").read_text(encoding="utf-8")
                )

        self.assertEqual(logcat_evidence["unresolvedPidReuseCount"], 1)
        self.assertIn(
            "target_pid_identity_changed_without_start_event",
            result["logcatEvidenceReasonCodes"],
        )

    def test_process_snapshot_parses_api31_ps_output_and_package_processes(self):
        output = "\n".join(
            [
                "PID NAME",
                f"424 {smoke.APP_PACKAGE}",
                f"425 {smoke.APP_PACKAGE}:measurement",
                f"525 {smoke.INSTRUMENTATION_PACKAGE}",
                "777 unrelated.app",
                "778 process name with spaces",
            ]
        )
        command = ["adb", "-s", "emulator-5554", "shell", "ps", "-A", "-o", "PID,NAME"]

        with patch.object(
            smoke,
            "_run_capture",
            return_value=subprocess.CompletedProcess(command, 0, output, ""),
        ) as run_capture:
            pids, evidence = smoke._snapshot_target_pids(command[:3])

        self.assertEqual(pids, {"424", "425", "525"})
        self.assertEqual(evidence["status"], "complete")
        self.assertEqual(evidence["matchedProcessCount"], 3)
        self.assertEqual(run_capture.call_args.args[0], command)

    def test_process_snapshot_keeps_rows_from_timed_out_partial_output(self):
        output = "\n".join(
            [
                "PID NAME",
                f"424 {smoke.APP_PACKAGE}",
            ]
        )
        command = ["adb", "-s", "emulator-5554", "shell", "ps", "-A", "-o", "PID,NAME"]

        with patch.object(
            smoke,
            "_run_capture",
            return_value=subprocess.CompletedProcess(
                command, 124, output, "command timed out after 15 seconds"
            ),
        ):
            pids, evidence = smoke._snapshot_target_pids(command[:3])

        self.assertEqual(pids, {"424"})
        self.assertEqual(evidence["status"], "incomplete")
        self.assertTrue(evidence["available"])
        self.assertFalse(evidence["complete"])
        self.assertEqual(evidence["exitCode"], 124)
        self.assertIn("process_list_command_failed_partial_output", evidence["reasonCodes"])

    def test_binary_crash_capture_does_not_count_headers_in_messages(self):
        def record(seconds, payload):
            return struct.pack("<HH6I", len(payload), 28, 100, 101, seconds, 0, 4, 1000) + payload

        old = record(100, b"\x06Odd]Tag\x00Process: unrelated.app, PID: 100\x00")
        message = b"\x06AndroidRuntime\x00Process: unrelated.app, PID: 100\n"
        message += b"[ 200.100  100: 101 E/AndroidRuntime ]\n"
        raw = old + record(200, message + b"\x00")
        records = smoke._binary_log_records(raw, 4)
        self.assertEqual(len(records), 2)
        self.assertIsNone(smoke._binary_log_records(raw[:-1], 4))
        self.assertEqual(smoke._binary_crash_process("crash", records[1][1]), "unrelated.app")
        with (
            patch.object(smoke, "_read_binary_crash_buffer", return_value=records),
            patch.object(smoke, "_crash_buffer_counts", return_value={"events": 2, "crash": 2}),
        ):
            coverage = smoke._crash_buffer_coverage(
                ["adb"], {"epochMs": 190000}, {"events": 0, "crash": 0}
            )
        self.assertFalse(coverage["crash"]["complete"])
        self.assertEqual(coverage["crash"]["invocationEntryCount"], 1)

    def test_dropbox_evidence_is_package_scoped_and_sanitized(self):
        serial = "test-device-serial-sentinel"
        text = (
            "=== data_app_crash ===\n"
            f"Process: {smoke.APP_PACKAGE}\n"
            f"device={serial} token=secret-value\n"
            "java.lang.IllegalStateException: token=secret-value\n"
            "=== unrelated crash ===\nProcess: unrelated.app\nprivate data\n"
        )
        command = ["adb", "-s", serial, "shell", "dumpsys", "dropbox"]

        with patch.object(
            smoke,
            "_run_capture",
            return_value=subprocess.CompletedProcess(command, 0, text, ""),
        ):
            captured = smoke._filtered_dropbox_output(command[:3], "data_app_crash")

        self.assertIn(smoke.APP_PACKAGE, captured)
        self.assertIn("java.lang.IllegalStateException", captured)
        self.assertNotIn("unrelated.app", captured)
        self.assertNotIn("private data", captured)
        self.assertNotIn(serial, captured)
        self.assertNotIn("secret-value", captured)

    def test_dropbox_evidence_distinguishes_query_failure_from_no_entries(self):
        serial = "test-device-serial-sentinel"
        command = ["adb", "-s", serial, "shell", "dumpsys", "dropbox"]
        failed = subprocess.CompletedProcess(
            command, 124, "", f"device {serial} did not respond"
        )

        with patch.object(smoke, "_run_capture", return_value=failed):
            captured = smoke._filtered_dropbox_output(command[:3], "data_app_crash")

        summary = json.loads(captured)
        self.assertFalse(summary["querySucceeded"])
        self.assertEqual(summary["exitCode"], 124)
        self.assertEqual(summary["entryCount"], 0)
        self.assertNotIn(serial, captured)

    def test_last_harness_state_is_extracted_from_junit_failure(self):
        output = "Observer measurement did not reach 'Fixture ready'; last harness state: Runtime unavailable"

        self.assertEqual(
            smoke._last_observed_harness_state(output), "Runtime unavailable"
        )

    def test_host_deadline_stops_helper_commands_before_they_start(self):
        with (
            patch.object(smoke, "_ACTIVE_HOST_DEADLINE_AT", smoke.time.monotonic() - 1),
            patch.object(smoke, "_ACTIVE_PHASE_DEADLINE_AT", None),
            patch("scripts.observer_measurement_smoke._run_bounded_capture") as capture,
        ):
            result = smoke._run_capture(["adb", "shell", "getprop"], timeout=30)

        self.assertEqual(result.returncode, 124)
        self.assertIn("host invocation deadline expired", result.stderr)
        capture.assert_not_called()

    def test_main_writes_sanitized_result_for_helper_failure(self):
        serial = "test-device-serial-sentinel"
        arguments = SimpleNamespace(
            serial=serial,
            allow_emulator=False,
            adb="adb",
            adb_server_port=None,
            output_dir=None,
            method="instrumentationControlFreshProcess",
        )

        with tempfile.TemporaryDirectory() as directory:
            arguments.output_dir = Path(directory) / "run"
            with (
                patch.object(smoke, "argument_parser") as parser,
                _patch_logcat_capture(),
                patch.object(
                    smoke,
                    "_sample_names",
                    side_effect=RuntimeError(f"device {serial} did not respond"),
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                parser.return_value.parse_args.return_value = arguments
                exit_code = smoke.main([])

            result_text = (arguments.output_dir / "result.json").read_text(
                encoding="utf-8"
            )
            result = json.loads(result_text)

        self.assertEqual(exit_code, 2)
        self.assertEqual(result["outcome"], "HARNESS_ERROR")
        self.assertNotIn(serial, result_text)
        self.assertIn("[redacted]", result["error"])
        self.assertEqual(result["junitOutcome"], "NOT_RUN")

    def test_output_directory_failure_does_not_publish_host_path(self):
        arguments = SimpleNamespace(
            serial="test-device-serial-sentinel",
            allow_emulator=False,
            adb="adb",
            adb_server_port=None,
            output_dir=Path("/Users/private-owner/secret/evidence"),
            method="instrumentationControlFreshProcess",
        )
        stderr = io.StringIO()

        with (
            patch.object(smoke, "argument_parser") as parser,
            _patch_logcat_capture(),
            patch.object(
                Path,
                "mkdir",
                side_effect=OSError("permission denied: /Users/private-owner/secret/evidence"),
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(stderr),
        ):
            parser.return_value.parse_args.return_value = arguments
            exit_code = smoke.main([])

        self.assertEqual(exit_code, 2)
        self.assertIn("output directory must be new and writable", stderr.getvalue())
        self.assertNotIn("/Users/", stderr.getvalue())
        self.assertNotIn("private-owner", stderr.getvalue())

    def test_main_retains_junit_state_without_publishing_private_serial(self):
        serial = "test-device-serial-sentinel"
        arguments = SimpleNamespace(
            serial=serial,
            allow_emulator=False,
            adb="adb",
            adb_server_port=None,
            output_dir=None,
            method="instrumentationControlFreshProcess",
        )
        junit_output = (
            "OK (1 test)\nTests run: 1, Failures: 0\n"
            f"diagnostic serial={serial} token=secret-value\n"
        )
        diagnostics = {
            "lastObservedHarnessState": "Fixture ready",
            "logcatExitCode": 0,
            "fixturePhaseTimingStatus": "complete",
            "crashEntryFound": False,
            "anrEntryFound": False,
            "activityStateExitCode": 0,
        }

        with tempfile.TemporaryDirectory() as directory:
            arguments.output_dir = Path(directory) / "run"
            output = io.StringIO()
            with (
                patch.object(smoke, "argument_parser") as parser,
                _patch_logcat_capture(),
                patch.object(smoke, "_sample_names", side_effect=[set(), set()]),
                patch.object(
                    smoke,
                    "_extract_advertised_perfetto_traces",
                    return_value={"status": "PASS", "pulledCount": 1, "traces": []},
                ),
                patch.object(
                    smoke,
                    "_run_capture",
                    return_value=subprocess.CompletedProcess(
                        [], 0, "--------- beginning of main\n", ""
                    ),
                ),
                patch.object(
                    smoke,
                    "_validate_new_samples",
                    return_value=[{"valid": True, "sampleCount": 1}],
                ),
                patch.object(smoke, "_capture_diagnostics", return_value=diagnostics),
                patch(
                    "scripts.observer_measurement_smoke._run_bounded_capture",
                    return_value=smoke.BoundedProcessResult(
                        args=[],
                        returncode=0,
                        stdout=junit_output,
                        stderr=f"instrumentation diagnostic serial={serial} token=secret-value",
                        timed_out=False,
                        output_limit_streams=(),
                        cleanup_complete=True,
                    ),
                ),
                redirect_stdout(output),
            ):
                parser.return_value.parse_args.return_value = arguments
                exit_code = smoke.main([])

            command = (arguments.output_dir / "command.json").read_text(encoding="utf-8")
            persisted_output = (
                arguments.output_dir / "instrumentation.stdout.txt"
            ).read_text(encoding="utf-8")
            persisted_error = (
                arguments.output_dir / "instrumentation.stderr.txt"
            ).read_text(encoding="utf-8")
            result = json.loads(
                (arguments.output_dir / "result.json").read_text(encoding="utf-8")
            )

        self.assertEqual(exit_code, 0)
        self.assertNotIn(serial, command)
        self.assertIn(smoke.PRIVATE_TARGET_REFERENCE, command)
        self.assertNotIn(serial, persisted_output)
        self.assertNotIn("secret-value", persisted_output)
        self.assertIn("instrumentation diagnostic", persisted_error)
        self.assertNotIn(serial, persisted_error)
        self.assertNotIn("secret-value", persisted_error)
        self.assertEqual(result["junitOutcome"], "PASS")
        self.assertEqual(result["diagnosticCapture"], diagnostics)
        self.assertEqual(result["evidenceDirectory"], ".")

    def test_main_establishes_logcat_boundary_before_process_snapshot(self):
        serial = "test-device-serial-sentinel"
        events = []
        required_setup_diagnostics = []
        arguments = SimpleNamespace(
            serial=serial,
            allow_emulator=False,
            adb="adb",
            adb_server_port=None,
            output_dir=None,
            method="instrumentationControlFreshProcess",
            require_setup_diagnostics=True,
        )

        def snapshot(_adb_args):
            events.append("process_snapshot")
            return {"424"}, {
                "status": "complete",
                "reasonCodes": [],
                "matchedProcessCount": 1,
            }

        def boundary(_adb_args):
            events.append("boundary")
            return "100.000"

        with tempfile.TemporaryDirectory() as directory:
            arguments.output_dir = Path(directory) / "run"
            with (
                patch.object(smoke, "argument_parser") as parser,
                _patch_logcat_capture(events),
                patch.object(smoke, "_sample_names", side_effect=[set(), set()]),
                patch.object(
                    smoke,
                    "_extract_advertised_perfetto_traces",
                    return_value={"status": "PASS", "pulledCount": 1, "traces": []},
                ),
                patch.object(smoke, "_snapshot_target_pids", side_effect=snapshot),
                patch.object(smoke, "_logcat_start_time", side_effect=boundary),
                patch.object(
                    smoke,
                    "_validate_new_samples",
                    return_value=[{"valid": True, "sampleCount": 1}],
                ),
                patch.object(
                    smoke,
                    "_capture_diagnostics",
                    side_effect=lambda *args, **kwargs: (
                        required_setup_diagnostics.append(
                            kwargs["require_setup_diagnostics"]
                        )
                        or events.append("diagnostics")
                    )
                    or {"fixturePhaseTimingStatus": "complete"},
                ),
                patch(
                    "scripts.observer_measurement_smoke._run_bounded_capture",
                    side_effect=lambda command, timeout, text=True: events.append("instrumentation")
                    or smoke.BoundedProcessResult(
                        args=command,
                        returncode=0,
                        stdout="OK (1 test)\nTests run: 1, Failures: 0\n",
                        stderr="",
                        timed_out=False,
                        output_limit_streams=(),
                        cleanup_complete=True,
                    ),
                ),
                redirect_stdout(io.StringIO()),
            ):
                parser.return_value.parse_args.return_value = arguments
                exit_code = smoke.main([])

        self.assertEqual(exit_code, 0)
        self.assertLess(events.index("boundary"), events.index("process_snapshot"))
        self.assertLess(events.index("process_snapshot"), events.index("collector_started"))
        self.assertLess(events.index("collector_started"), events.index("instrumentation"))
        self.assertLess(events.index("instrumentation"), events.index("collector_stopped"))
        self.assertLess(events.index("collector_stopped"), events.index("diagnostics"))
        self.assertEqual(required_setup_diagnostics, [True])

    def test_main_persists_sanitized_stderr_after_instrumentation_timeout(self):
        serial = "test-device-serial-sentinel"
        arguments = SimpleNamespace(
            serial=serial,
            allow_emulator=False,
            adb="adb",
            adb_server_port=None,
            output_dir=None,
            method="instrumentationControlFreshProcess",
        )
        timeout = subprocess.TimeoutExpired(
            ["adb", "-s", serial, "shell", "am", "instrument"],
            smoke.TIMEOUT_SECONDS,
            output=f"partial stdout serial={serial}".encode(),
            stderr=f"partial instrumentation stderr serial={serial} token=secret-value".encode(),
        )
        diagnostics = {
            "lastObservedHarnessState": "Fixture preparation",
            "logcatExitCode": 0,
            "crashEntryFound": False,
            "anrEntryFound": False,
            "activityStateExitCode": 0,
        }

        with tempfile.TemporaryDirectory() as directory:
            arguments.output_dir = Path(directory) / "run"
            output = io.StringIO()
            with (
                patch.object(smoke, "argument_parser") as parser,
                _patch_logcat_capture(),
                patch.object(smoke, "_sample_names", side_effect=[set(), set()]),
                patch.object(smoke, "_logcat_start_time", return_value="100.000"),
                patch.object(smoke, "_validate_new_samples", return_value=[]),
                patch.object(smoke, "_capture_diagnostics", return_value=diagnostics),
                patch(
                    "scripts.observer_measurement_smoke._run_bounded_capture",
                    return_value=smoke.BoundedProcessResult(
                        args=timeout.cmd,
                        returncode=124,
                        stdout=timeout.output.decode(),
                        stderr=timeout.stderr.decode(),
                        timed_out=True,
                        output_limit_streams=(),
                        cleanup_complete=True,
                    ),
                ),
                redirect_stdout(output),
            ):
                parser.return_value.parse_args.return_value = arguments
                exit_code = smoke.main([])

            persisted_error = (
                arguments.output_dir / "instrumentation.stderr.txt"
            ).read_text(encoding="utf-8")
            result = json.loads(
                (arguments.output_dir / "result.json").read_text(encoding="utf-8")
            )

        self.assertEqual(exit_code, 1)
        self.assertIn("partial instrumentation stderr", persisted_error)
        self.assertNotIn(serial, persisted_error)
        self.assertNotIn("secret-value", persisted_error)
        self.assertTrue(result["hostTimedOut"])
        self.assertIsNone(result["hostExitCode"])
        self.assertEqual(result["diagnosticCapture"], diagnostics)

    def test_capture_diagnostics_writes_sanitized_target_scoped_evidence(self):
        serial = "test-device-serial-sentinel"
        app_pid = 424
        runner_pid = 525
        logcat = "\n".join(
            [
                f"99.000 100 100 I ActivityManager: Start proc 999:{smoke.APP_PACKAGE}/u0a1 for prior activity",
                f"99.010 999 999 E ArgusObserverMeasure: stale timeout from an earlier invocation serial={serial}",
                f"100.001 100 100 I ActivityManager: Start proc {app_pid}:{smoke.APP_PACKAGE}/u0a1 for activity",
                f"100.010 {app_pid} {app_pid} E ArgusObserverMeasure: state=wait_timeout lastHarnessState=Runtime unavailable serial={serial} token=secret-value",
                f"100.020 {app_pid} {app_pid} E flutter: native bridge initialization failed",
                f"100.030 100 100 I ActivityManager: Start proc {runner_pid}:{smoke.INSTRUMENTATION_PACKAGE}/u0a2 for instrumentation",
                f"100.040 {runner_pid} {runner_pid} E TestRunner: instrumentation failed",
                "100.050 100 100 I ActivityManager: Start proc 777:unrelated.app/u0a3 for activity",
                "100.060 777 777 E flutter: unrelated process data",
            ]
        )
        crash = (
            "=== data_app_crash ===\n"
            f"Process: {smoke.APP_PACKAGE}\nserial={serial} token=secret-value\n"
            "=== other crash ===\nProcess: unrelated.app\nprivate data\n"
        )
        anr = (
            "=== data_app_anr ===\n"
            f"Process: {smoke.INSTRUMENTATION_PACKAGE}\nserial={serial}\n"
        )
        activity = (
            f"ActivityRecord{{1 {smoke.APP_PACKAGE}/.ObserverMeasurementActivity}}\n"
            f"ActivityRecord{{2 {smoke.INSTRUMENTATION_PACKAGE}/.TestRunner}}\n"
            "ActivityRecord{3 unrelated.app/.MainActivity}\n"
        )
        captured_commands = []

        def fake_run_capture(command, timeout=30):
            captured_commands.append(command)
            if "logcat" in command:
                return subprocess.CompletedProcess(command, 0, logcat, "")
            if "dropbox" in command:
                return subprocess.CompletedProcess(
                    command, 0, crash if command[-1] == "data_app_crash" else anr, ""
                )
            if "activities" in command:
                return subprocess.CompletedProcess(command, 0, activity, "")
            return subprocess.CompletedProcess(command, 0, "", "")

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with patch.object(smoke, "_run_capture", side_effect=fake_run_capture):
                result = smoke._capture_diagnostics(
                    ["adb", "-s", serial],
                    output_dir,
                    serial,
                    "JUnit failure: last harness state: Runtime unavailable",
                    "100.000",
                    set(),
                    {"status": "complete", "reasonCodes": [], "matchedProcessCount": 0},
                    {},
                    {"status": "complete", "reasonCodes": [], "processCount": 0},
                    _test_logcat_capture(logcat, "100.000", set()),
                )

            persisted = {
                name: (output_dir / name).read_text(encoding="utf-8")
                for name in [
                    "logcat-relevant.txt",
                    "app-crash.txt",
                    "app-anr.txt",
                    "activity-state.txt",
                ]
            }
            logcat_evidence = json.loads(
                (output_dir / "logcat-evidence.json").read_text(encoding="utf-8")
            )

        for text in persisted.values():
            self.assertNotIn(serial, text)
            self.assertNotIn("secret-value", text)
        self.assertIn("state=wait_timeout", persisted["logcat-relevant.txt"])
        self.assertIn("native bridge initialization failed", persisted["logcat-relevant.txt"])
        self.assertIn("instrumentation failed", persisted["logcat-relevant.txt"])
        self.assertNotIn("unrelated process data", persisted["logcat-relevant.txt"])
        self.assertNotIn("private data", persisted["app-crash.txt"])
        self.assertNotIn("unrelated.app", persisted["activity-state.txt"])
        self.assertNotIn("stale timeout from an earlier invocation", persisted["logcat-relevant.txt"])
        self.assertTrue(result["crashEntryFound"])
        self.assertTrue(result["crashQuerySucceeded"])
        self.assertTrue(result["anrEntryFound"])
        self.assertTrue(result["anrQuerySucceeded"])
        self.assertEqual(result["logcatStartMonotonicSeconds"], "100.000")
        self.assertEqual(result["logcatEvidenceStatus"], "complete")
        self.assertEqual(result["logcatEntriesExcludedBeforeInvocation"], 2)
        self.assertEqual(result["lastObservedHarnessState"], "Runtime unavailable")
        self.assertEqual(
            logcat_evidence["captureMode"], "continuous_invocation_stream"
        )
        self.assertFalse(any("logcat" in command for command in captured_commands))

    def test_capture_diagnostics_filters_stale_records_from_saved_logcat(self):
        fixture_path = (
            Path(__file__).parent
            / "fixtures/observer_measurement_logcat_boundary.txt"
        )
        logcat = fixture_path.read_text(encoding="utf-8")
        timestamped = re.compile(
            r"^\s*(\d+(?:\.\d+)?)\s+\d+\s+\d+\s+([VDIWEF])\s+[^:]+:"
        )
        records = []
        for line in logcat.splitlines():
            match = timestamped.match(line)
            if match:
                records.append((Decimal(match.group(1)), match.group(2), line))

        first_target_start = next(
            record
            for record in records
            if (start := smoke.PROCESS_START.search(record[2]))
            and smoke._is_target_process_name(start.group(2))
        )
        failure = next(
            record
            for record in records
            if record[0] >= first_target_start[0]
            and record[1] in {"E", "F"}
            and "TestRunner: failed:" in record[2]
        )
        self.assertIn("TestRunner: failed:", failure[2])
        stale = next(
            record
            for record in reversed(records)
            if record[0] < first_target_start[0]
        )
        boundary = f"{first_target_start[0]:.3f}"
        stale_line = stale[2]
        current_failure = failure[2]

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with (
                patch.object(
                    smoke,
                    "_run_capture",
                    side_effect=[
                        subprocess.CompletedProcess(["adb", "logcat"], 0, logcat, ""),
                        subprocess.CompletedProcess(["adb", "shell"], 0, "", ""),
                    ],
                ),
                patch.object(
                    smoke,
                    "_filtered_dropbox_output",
                    return_value=json.dumps(
                        {"querySucceeded": True, "entryCount": 0, "entries": []}
                    ),
                ),
            ):
                result = smoke._capture_diagnostics(
                    ["adb", "-s", "test-device"],
                    output_dir,
                    "test-device",
                    "JUnit failure: current harness state is known",
                    boundary,
                    set(),
                    {"status": "complete", "reasonCodes": [], "matchedProcessCount": 0},
                    {},
                    {"status": "complete", "reasonCodes": [], "processCount": 0},
                    _test_logcat_capture(logcat, boundary, set()),
                )
            persisted = (output_dir / "logcat-relevant.txt").read_text(encoding="utf-8")

        self.assertFalse(stale_line in persisted, "pre-invocation Logcat record was retained")
        self.assertTrue(current_failure in persisted, "current failure record was lost")
        self.assertEqual(result["logcatEvidenceStatus"], "incomplete")
        self.assertGreater(result["logcatEntriesExcludedBeforeInvocation"], 0)
        self.assertIn("unparseable_timestamps", result["logcatEvidenceReasonCodes"])

    def test_capture_diagnostics_marks_unparseable_logcat_incomplete(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with (
                patch.object(
                    smoke,
                    "_run_capture",
                    side_effect=[
                        subprocess.CompletedProcess(
                            ["adb", "logcat"],
                            0,
                            "11-28 10:00:00.000 123 123 E TestRunner: failure\n",
                            "",
                        ),
                        subprocess.CompletedProcess(["adb", "shell"], 0, "", ""),
                    ],
                ),
                patch.object(
                    smoke,
                    "_filtered_dropbox_output",
                    return_value=json.dumps(
                        {"querySucceeded": True, "entryCount": 0, "entries": []}
                    ),
                ),
            ):
                result = smoke._capture_diagnostics(
                    ["adb", "-s", "test-device"],
                    output_dir,
                    "test-device",
                    "JUnit failure",
                    "100.000",
                    set(),
                    {"status": "complete", "reasonCodes": [], "matchedProcessCount": 0},
                    {},
                    {"status": "complete", "reasonCodes": [], "processCount": 0},
                    _test_logcat_capture(
                        "11-28 10:00:00.000 123 123 E TestRunner: failure\n",
                        "100.000",
                        set(),
                    ),
                )
            evidence = json.loads(
                (output_dir / "logcat-evidence.json").read_text(encoding="utf-8")
            )

        self.assertEqual(result["logcatEvidenceStatus"], "incomplete")
        self.assertEqual(evidence["unparseableEntryCount"], 1)
        self.assertIn("unparseable_timestamps", evidence["reasonCodes"])

    def test_capture_diagnostics_reports_incomplete_process_snapshot(self):
        logcat = (
            f"100.010 100 100 I ActivityManager: Start proc 424:{smoke.APP_PACKAGE}/u0a1 for activity\n"
            "100.020 424 424 E flutter: initialization failure\n"
        )
        process_snapshot = {
            "status": "incomplete",
            "available": True,
            "complete": False,
            "reasonCodes": ["unparseable_process_row"],
            "exitCode": 0,
            "matchedProcessCount": 1,
        }

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with (
                patch.object(
                    smoke,
                    "_run_capture",
                    side_effect=[
                        subprocess.CompletedProcess(["adb", "logcat"], 0, logcat, ""),
                        subprocess.CompletedProcess(["adb", "activities"], 0, "", ""),
                    ],
                ),
                patch.object(
                    smoke,
                    "_filtered_dropbox_output",
                    return_value=json.dumps(
                        {"querySucceeded": True, "entryCount": 0, "entries": []}
                    ),
                ),
            ):
                result = smoke._capture_diagnostics(
                    ["adb", "-s", "test-device"],
                    output_dir,
                    "test-device",
                    "JUnit failure",
                    "100.000",
                    {"424"},
                    process_snapshot,
                    {},
                    {"status": "complete", "reasonCodes": [], "processCount": 0},
                    _test_logcat_capture(logcat, "100.000", {"424"}),
                )

            evidence = json.loads(
                (output_dir / "logcat-evidence.json").read_text(encoding="utf-8")
            )
            snapshot = json.loads(
                (output_dir / "process-snapshot-evidence.json").read_text(
                    encoding="utf-8"
                )
            )

        self.assertEqual(result["logcatEvidenceStatus"], "incomplete")
        self.assertIn(
            "target_process_snapshot_incomplete", evidence["reasonCodes"]
        )
        self.assertEqual(evidence["processSnapshotStatus"], "incomplete")
        self.assertEqual(
            snapshot["atInvocationBoundary"]["matchedProcessCount"], 1
        )
        self.assertNotIn("424", json.dumps(snapshot))

    def test_capture_diagnostics_marks_failed_logcat_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with (
                patch.object(
                    smoke,
                    "_run_capture",
                    side_effect=[
                        subprocess.CompletedProcess(
                            ["adb", "logcat"], 1, "", "logcat: permission denied\n"
                        ),
                        subprocess.CompletedProcess(["adb", "shell"], 0, "", ""),
                    ],
                ),
                patch.object(
                    smoke,
                    "_filtered_dropbox_output",
                    return_value=json.dumps(
                        {"querySucceeded": True, "entryCount": 0, "entries": []}
                    ),
                ),
            ):
                result = smoke._capture_diagnostics(
                    ["adb", "-s", "test-device"],
                    output_dir,
                    "test-device",
                    "JUnit failure",
                    "100.000",
                    set(),
                    {"status": "complete", "reasonCodes": [], "matchedProcessCount": 0},
                    {},
                    {"status": "complete", "reasonCodes": [], "processCount": 0},
                    _test_logcat_capture(
                        "",
                        "100.000",
                        set(),
                        stderr="logcat: permission denied\n",
                        exit_code=1,
                        status="unavailable",
                        reason_codes=("command_failed",),
                    ),
                )
            evidence = json.loads(
                (output_dir / "logcat-evidence.json").read_text(encoding="utf-8")
            )
            stderr = (output_dir / "logcat-stderr.txt").read_text(encoding="utf-8")

        self.assertEqual(result["logcatEvidenceStatus"], "unavailable")
        self.assertIn("command_failed", evidence["reasonCodes"])
        self.assertIn("permission denied", stderr)

    def test_capture_diagnostics_marks_restricted_kernel_log_unavailable(self):
        fixture_directory = Path(__file__).resolve().parent / "fixtures"
        logcat = (fixture_directory / "observer_measurement_api31_logcat_excerpt.txt").read_text(
            encoding="utf-8"
        )
        stderr = (
            fixture_directory / "observer_measurement_api31_kernel_log_permission.stderr.txt"
        ).read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with patch.object(
                smoke,
                "_run_capture",
                side_effect=[
                    subprocess.CompletedProcess(["adb", "logcat"], 0, logcat, stderr),
                    subprocess.CompletedProcess(["adb", "shell"], 0, "", ""),
                ],
            ), patch.object(
                smoke,
                "_filtered_dropbox_output",
                return_value=json.dumps(
                    {"querySucceeded": True, "entryCount": 0, "entries": []}
                ),
            ):
                result = smoke._capture_diagnostics(
                    ["adb", "-s", "test-device"],
                    output_dir,
                    "test-device",
                    "JUnit failure",
                    "1934.000",
                    {"9550", "8709"},
                    {"status": "complete", "reasonCodes": [], "matchedProcessCount": 0},
                    {},
                    {"status": "complete", "reasonCodes": [], "processCount": 0},
                    _test_logcat_capture(
                        logcat, "1934.000", {"9550", "8709"}, stderr=stderr
                    ),
                )

            evidence = json.loads(
                (output_dir / "logcat-evidence.json").read_text(encoding="utf-8")
            )
            self.assertEqual("complete", evidence["status"])
            self.assertEqual(
                {"status": "unavailable", "reasonCodes": ["permission_denied"]},
                evidence["kernelLogDiagnostic"],
            )
            self.assertNotIn("stderr_returned", evidence["reasonCodes"])
            persisted_logcat = (output_dir / "logcat-relevant.txt").read_text(
                encoding="utf-8"
            )
            self.assertIn("state=terminal_report_wait_timeout", persisted_logcat)
            self.assertEqual(stderr, (output_dir / "logcat-stderr.txt").read_text())

    def test_capture_diagnostics_keeps_unclassified_logcat_stderr_incomplete(self):
        fixture_directory = Path(__file__).resolve().parent / "fixtures"
        logcat = (fixture_directory / "observer_measurement_api31_logcat_excerpt.txt").read_text(
            encoding="utf-8"
        )
        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with patch.object(
                smoke,
                "_run_capture",
                side_effect=[
                    subprocess.CompletedProcess(
                        ["adb", "logcat"], 0, logcat, "unexpected logcat warning\n"
                    ),
                    subprocess.CompletedProcess(["adb", "shell"], 0, "", ""),
                ],
            ), patch.object(
                smoke,
                "_filtered_dropbox_output",
                return_value=json.dumps(
                    {"querySucceeded": True, "entryCount": 0, "entries": []}
                ),
            ):
                smoke._capture_diagnostics(
                    ["adb", "-s", "test-device"],
                    output_dir,
                    "test-device",
                    "JUnit failure",
                    "1934.000",
                    {"9550", "8709"},
                    {"status": "complete", "reasonCodes": [], "matchedProcessCount": 0},
                    {},
                    {"status": "complete", "reasonCodes": [], "processCount": 0},
                    _test_logcat_capture(
                        logcat,
                        "1934.000",
                        {"9550", "8709"},
                        stderr="unexpected logcat warning\n",
                    ),
                )

            evidence = json.loads(
                (output_dir / "logcat-evidence.json").read_text(encoding="utf-8")
            )
            self.assertEqual("incomplete", evidence["status"])
            self.assertIn("stderr_returned", evidence["reasonCodes"])
            self.assertIsNone(evidence["kernelLogDiagnostic"])

    def test_capture_diagnostics_keeps_partial_logcat_after_helper_timeout(self):
        serial = "test-device-serial-sentinel"
        logcat = "\n".join(
            [
                f"  200.000 100 100 I ActivityManager: Start proc 424:{smoke.APP_PACKAGE}/u0a1 for activity",
                "  200.010 424 424 E ArgusObserverMeasure: state=wait_timeout lastHarnessState=Runtime unavailable",
            ]
        )
        activity = f"ActivityRecord{{1 {smoke.APP_PACKAGE}/.ObserverMeasurementActivity}}"

        def fake_subprocess(command, **kwargs):
            if "logcat" in command:
                raise subprocess.TimeoutExpired(
                    command,
                    kwargs["timeout"],
                    output=logcat.encode(),
                    stderr=f"device {serial} token=private-value".encode(),
                )
            if "dropbox" in command:
                return subprocess.CompletedProcess(command, 0, "", "")
            if "activities" in command:
                return subprocess.CompletedProcess(command, 0, activity, "")
            raise AssertionError(f"unexpected diagnostic command: {command}")

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            def fake_bounded_capture(command, timeout, text=True):
                try:
                    result = fake_subprocess(command, timeout=timeout)
                except subprocess.TimeoutExpired as error:
                    stdout = error.output or ""
                    stderr = error.stderr or ""
                    return smoke.BoundedProcessResult(
                        args=command,
                        returncode=124,
                        stdout=(
                            stdout.decode(errors="replace")
                            if isinstance(stdout, bytes)
                            else stdout
                        ),
                        stderr=(
                            stderr.decode(errors="replace")
                            if isinstance(stderr, bytes)
                            else stderr
                        ),
                        timed_out=True,
                        output_limit_streams=(),
                        cleanup_complete=True,
                    )
                return smoke.BoundedProcessResult(
                    args=command,
                    returncode=result.returncode,
                    stdout=result.stdout,
                    stderr=result.stderr,
                    timed_out=False,
                    output_limit_streams=(),
                    cleanup_complete=True,
                )

            with patch.object(
                smoke, "_run_bounded_capture", side_effect=fake_bounded_capture
            ):
                result = smoke._capture_diagnostics(
                    ["adb", "-s", serial],
                    output_dir,
                    serial,
                    "JUnit failure: instrumentation timed out",
                    "199.000",
                    set(),
                    {"status": "complete", "reasonCodes": [], "matchedProcessCount": 0},
                    {},
                    {"status": "complete", "reasonCodes": [], "processCount": 0},
                    _test_logcat_capture(
                        logcat,
                        "199.000",
                        set(),
                        exit_code=124,
                        status="incomplete",
                    ),
                )
            persisted_logcat = (output_dir / "logcat-relevant.txt").read_text(
                encoding="utf-8"
            )

        self.assertEqual(result["logcatExitCode"], 124)
        self.assertEqual(result["logcatEvidenceStatus"], "incomplete")
        self.assertIn(
            "command_timed_out_partial_capture",
            result["logcatEvidenceReasonCodes"],
        )
        self.assertEqual(result["lastObservedHarnessState"], "Runtime unavailable")
        self.assertIn("state=wait_timeout", persisted_logcat)
        self.assertNotIn(serial, persisted_logcat)
        self.assertNotIn("private-value", persisted_logcat)

    def test_capture_diagnostics_marks_activity_query_failure_unavailable(self):
        logcat = (
            f"100.010 100 100 I ActivityManager: Start proc 424:{smoke.APP_PACKAGE}/u0a1 for activity\n"
            "100.020 424 424 E flutter: initialization failure\n"
        )
        activity_failure = subprocess.CompletedProcess(
            ["adb", "shell", "dumpsys", "activity"], 1, "", "activity dump failed"
        )

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with (
                patch.object(
                    smoke,
                    "_run_capture",
                    side_effect=[
                        activity_failure,
                    ],
                ),
                patch.object(
                    smoke,
                    "_filtered_dropbox_output",
                    return_value=json.dumps(
                        {"querySucceeded": True, "entryCount": 0, "entries": []}
                    ),
                ),
            ):
                result = smoke._capture_diagnostics(
                    ["adb", "-s", "test-device"],
                    output_dir,
                    "test-device",
                    "JUnit failure",
                    "100.000",
                    {"424"},
                    {"status": "complete", "reasonCodes": [], "matchedProcessCount": 1},
                    {},
                    {"status": "complete", "reasonCodes": [], "processCount": 1},
                    _test_logcat_capture(logcat, "100.000", {"424"}),
                )

            activity_text = (output_dir / "activity-state.txt").read_text(
                encoding="utf-8"
            )

        self.assertEqual(result["activityEvidenceStatus"], "unavailable")
        self.assertIn("activity_query_failed", result["activityEvidenceReasonCodes"])
        self.assertIn("query unavailable", activity_text)
        self.assertNotIn("No measurement activity listed", activity_text)

    def test_junit_failure_is_detected_when_adb_returns_zero(self):
        output = """There was 1 failure:
1) instrumentationControlFreshProcess
FAILURES!!!
Tests run: 1,  Failures: 1
INSTRUMENTATION_CODE: -1
"""

        junit_outcome = smoke.classify_junit_output(output, "")

        self.assertEqual(junit_outcome, "FAIL")
        self.assertEqual(smoke.overall_outcome(junit_outcome, 0), "FAIL")

    def test_host_failure_is_retained_when_junit_passes(self):
        output = "OK (1 test)\nTests run: 1, Failures: 0\n"

        junit_outcome = smoke.classify_junit_output(output, "")

        self.assertEqual(junit_outcome, "PASS")
        self.assertEqual(smoke.overall_outcome(junit_outcome, 1), "HOST_FAILURE")

    def test_missing_junit_result_is_not_assumed_to_pass(self):
        self.assertEqual(smoke.classify_junit_output("", "adb disconnected"), "UNKNOWN")

    def test_timeout_is_reported_separately(self):
        self.assertEqual(smoke.classify_junit_output("", "", timed_out=True), "TIMEOUT")

    def test_sample_extraction_pulls_the_exact_jsonl_file_and_validates_it(self):
        self.assertEqual(
            smoke.REPORT_SCHEMA_VERSION,
            smoke.measurement_report.REPORT_SCHEMA_VERSION,
        )
        name = "observer-measurement-0123456789abcdef0123456789abcdef.jsonl"
        record = {
            "schemaVersion": 1,
            "runId": "0123456789abcdef0123456789abcdef",
            "processInstanceId": "a" * 32,
            "profileId": "correctness-anchor",
            "operation": "InstrumentationControl",
            "sampleMode": "fresh",
            "sampleIndex": 1,
            "valid": True,
            "invalidationReasons": [],
            "terminalStatus": "Instrumentation control complete",
            "checkpoints": [
                {"phase": "baseline", "elapsedRealtimeNs": 100, "pssKb": 500, "samplingDurationNs": 10},
                {"phase": "terminal", "elapsedRealtimeNs": 200, "pssKb": 510, "samplingDurationNs": 11},
                {"phase": "recovery", "elapsedRealtimeNs": 300, "pssKb": 505, "samplingDurationNs": 12},
            ],
            "phaseMemoryObservations": [],
            "nativeReport": {},
            "harness": {
                "pssSamplingDurationNs": 33,
                "artificialGateDelayNs": 0,
            },
        }
        original_run_capture = smoke._run_capture

        def fake_run_capture(command, timeout=30):
            if "pull" in command:
                self.assertEqual(command[-2], f"{smoke.SAMPLE_DIRECTORY}/{name}")
                Path(command[-1]).write_text(json.dumps(record) + "\n", encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, "1 file pulled", "")
            return original_run_capture(command, timeout)

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with patch.object(smoke, "_run_capture", side_effect=fake_run_capture):
                result = smoke._validate_new_samples(["adb", "-s", "emulator-test"], {name}, output_dir)

        self.assertEqual(len(result), 1)
        self.assertTrue(result[0]["valid"])
        self.assertEqual(result[0]["sampleCount"], 1)

    def test_advertised_perfetto_trace_is_pulled_from_the_instrumentation_package(self):
        output = (
            Path(smoke.__file__).resolve().parent
            / "fixtures"
            / "observer_measurement_perfetto_status.txt"
        ).read_text(encoding="utf-8")
        remote_path = (
            "/storage/emulated/0/Android/media/"
            f"{smoke.INSTRUMENTATION_PACKAGE}/"
            "ObserverResourceBenchmark_allActiveMembershipFreshProcess_iter000_"
            "2026-11-29-10-27-29.perfetto-trace"
        )
        trace_bytes = b"sanitized perfetto trace fixture"
        serial = "emulator-test"

        def fake_run_capture(command, timeout=30):
            self.assertEqual(command[-3:], ["pull", remote_path, command[-1]])
            Path(command[-1]).write_bytes(trace_bytes)
            return subprocess.CompletedProcess(command, 0, "1 file pulled", "")

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with patch.object(smoke, "_run_capture", side_effect=fake_run_capture):
                result = smoke._extract_advertised_perfetto_traces(
                    ["adb", "-s", serial], output, output_dir, (serial,)
                )

            self.assertEqual(result["status"], "PASS")
            self.assertEqual(result["pulledCount"], 1)
            trace = result["traces"][0]
            extracted = output_dir / "instrumentation-files" / "perfetto-traces" / Path(remote_path).name
            self.assertEqual(trace["file"], Path(remote_path).name)
            self.assertEqual(trace["sha256"], smoke.sha256(trace_bytes).hexdigest())
            self.assertEqual(extracted.read_bytes(), trace_bytes)
            self.assertNotIn(serial, json.dumps(result))

    def test_unadvertised_perfetto_trace_is_reported_as_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(smoke, "_run_capture") as run_capture:
                result = smoke._extract_advertised_perfetto_traces(
                    ["adb", "-s", "emulator-test"], "JUnit passed", Path(directory)
                )

        self.assertEqual(result["status"], "NOT_ADVERTISED")
        self.assertEqual(result["pulledCount"], 0)
        run_capture.assert_not_called()

    def test_failed_advertised_trace_prevents_pass_without_hiding_junit_failure(self):
        self.assertEqual(
            smoke.apply_trace_evidence_outcome("PASS", {"status": "INCOMPLETE"}),
            "INCOMPLETE_TRACE_EVIDENCE",
        )
        self.assertEqual(
            smoke.apply_trace_evidence_outcome("PASS", {"status": "NOT_ADVERTISED"}),
            "INCOMPLETE_TRACE_EVIDENCE",
        )
        self.assertEqual(
            smoke.apply_trace_evidence_outcome("PASS", {"status": "PASS"}),
            "PASS",
        )
        self.assertEqual(
            smoke.apply_trace_evidence_outcome("FAIL", {"status": "INCOMPLETE"}),
            "FAIL",
        )

    def test_empty_perfetto_pull_is_recorded_as_incomplete(self):
        output = (
            "/storage/emulated/0/Android/media/"
            f"{smoke.INSTRUMENTATION_PACKAGE}/sample.perfetto-trace"
        )

        def fake_run_capture(command, timeout=30):
            Path(command[-1]).write_bytes(b"")
            return subprocess.CompletedProcess(command, 0, "1 file pulled", "")

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            with patch.object(smoke, "_run_capture", side_effect=fake_run_capture):
                result = smoke._extract_advertised_perfetto_traces(
                    ["adb", "-s", "emulator-test"], output, output_dir
                )

        self.assertEqual(result["status"], "INCOMPLETE")
        self.assertEqual(result["pulledCount"], 0)
        self.assertEqual(result["traces"][0]["status"], "UNAVAILABLE")
        self.assertEqual(result["traces"][0]["reason"], "empty_file")
        self.assertEqual(result["traces"][0]["bytes"], 0)

    def test_preexisting_perfetto_destination_is_not_counted_as_a_pull(self):
        output = (
            "/storage/emulated/0/Android/media/"
            f"{smoke.INSTRUMENTATION_PACKAGE}/sample.perfetto-trace"
        )
        stale = b"stale trace from another operation"

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory)
            trace_dir = output_dir / "instrumentation-files" / "perfetto-traces"
            trace_dir.mkdir(parents=True)
            destination = trace_dir / "sample.perfetto-trace"
            destination.write_bytes(stale)
            with patch.object(smoke, "_run_capture") as run_capture:
                result = smoke._extract_advertised_perfetto_traces(
                    ["adb", "-s", "emulator-test"], output, output_dir
                )

            self.assertEqual(result["status"], "INCOMPLETE")
            self.assertEqual(result["pulledCount"], 0)
            self.assertEqual(result["traces"][0]["status"], "UNAVAILABLE")
            self.assertEqual(
                result["traces"][0]["reason"], "destination_exists_before_pull"
            )
            self.assertEqual(
                result["traces"][0]["existingSha256"], smoke.sha256(stale).hexdigest()
            )
            run_capture.assert_not_called()


class ObserverMeasurementCharacterizationRunnerTests(unittest.TestCase):
    def test_method_catalog_covers_the_closed_measurement_entry_points(self):
        expected = {
            "readiness": ("Readiness", "fresh", "diagnostic_samples", "Complete"),
            "getJob": ("GetJob", "fresh", "diagnostic_samples", "Complete"),
            "retainedRefreshHistoryFreshProcess": (
                "RetainedLibraryRefreshHistory", "fresh", "fresh_samples", "Complete"
            ),
            "retainedRefreshHistoryWarmed": (
                "RetainedLibraryRefreshHistory", "warm", "warmed_samples", "Complete"
            ),
            "missingJobFailure": (
                "GetJobMissing", "fresh", "diagnostic_samples", "Typed failure complete"
            ),
            "allActiveMembershipFreshProcess": (
                "AllActiveLibraryMembership", "fresh", "fresh_samples", "Complete"
            ),
            "allActiveMembershipWarmed": (
                "AllActiveLibraryMembership", "warm", "warmed_samples", "Complete"
            ),
            "instrumentationControlFreshProcess": (
                "InstrumentationControl", "fresh", "fresh_samples",
                "Instrumentation control complete",
            ),
            "instrumentationControlWarmed": (
                "InstrumentationControl", "warm", "warmed_samples",
                "Instrumentation control complete",
            ),
            "ordinaryQueryContendsDuringObserverSql": (
                "ExecutorContention", "fresh", "diagnostic_samples",
                "Executor contention complete",
            ),
            "cancellationDuringSql": (
                "AllActiveLibraryMembership", "fresh", "diagnostic_samples",
                "Cancelled and executor reused",
            ),
            "cancellationDuringAssembly": (
                "AllActiveLibraryMembership", "fresh", "diagnostic_samples",
                "Cancelled and executor reused",
            ),
            "cancellationDuringSerialization": (
                "AllActiveLibraryMembership", "fresh", "diagnostic_samples",
                "Cancelled and executor reused",
            ),
            "lifecycleCancellationCompletesAndReusesExecutor": (
                "AllActiveLibraryMembership", "fresh", "diagnostic_samples",
                "Cancelled and executor reused",
            ),
            "initializedRuntimeTeardownReleasesResources": (
                "RuntimeTeardown", "teardown", "diagnostic_samples",
                "Runtime teardown complete",
            ),
        }

        self.assertEqual(set(smoke.TEST_METHODS), set(expected))
        self.assertIsInstance(smoke.TEST_METHODS, dict)
        actual = {
            name: (
                spec.operation,
                spec.sample_mode,
                spec.sample_count_argument,
                spec.terminal_status,
            )
            for name, spec in smoke.TEST_METHODS.items()
        }
        self.assertEqual(actual, expected)

    def test_diagnostic_methods_have_closed_profile_and_operation_sequences(self):
        self.assertEqual(
            set(smoke.DIAGNOSTIC_METHODS),
            {
            "correctnessAnchorReadinessMembershipLifecycleDiagnostic",
                "representativeReadinessMembershipLifecycleDiagnostic",
                "allActiveMembershipSamplingInterferenceDiagnostic",
                "stressFixturePreparationRestartDiagnostic",
                "ordinaryReadBaseline",
                "ordinaryReadMembershipOverlap",
                "ordinaryWriteBaseline",
                "ordinaryWriteMembershipOverlap",
                "retainedHistoryWalSnapshotDiagnostic",
                "retainedHistorySnapshotCancellationDiagnostic",
                "retainedHistorySnapshotDeadlineDiagnostic",
                "resourceAdmissionBoundariesDiagnostic",
                "primaryFreshProcessCharacterization",
                "primaryWarmedRetentionMembershipCharacterization",
                "diagnosticsCharacterization",
                "stressResourceConcurrencyCharacterization",
            },
        )
        self.assertEqual(
            set(smoke.ALL_TEST_METHODS),
            set(smoke.TEST_METHODS) | set(smoke.DIAGNOSTIC_METHODS),
        )

    def test_every_runner_method_is_an_android_instrumentation_test(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "flutter/android/observer-measurement/src/main/java/com/argusromtoolkit/observermeasurement/ObserverResourceBenchmark.kt"
        ).read_text(encoding="utf-8")
        declared = set(
            re.findall(r"@Test\s+fun\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", source)
        )

        self.assertEqual(
            set(smoke.ALL_TEST_METHODS) - declared,
            set(),
            "the host method catalog must dispatch only to real @Test methods",
        )

    def test_closed_method_counts_allow_zero_for_unused_modes(self):
        cases = (
            ("primaryFreshProcessCharacterization", "representative-proposed", 5, 0, 0),
            ("primaryWarmedRetentionMembershipCharacterization", "stress-proposed", 0, 8, 0),
            ("diagnosticsCharacterization", "representative-proposed", 0, 0, 2),
            ("ordinaryReadBaseline", "stress-proposed", 0, 0, 1),
        )
        for method, profile_id, fresh, warmed, diagnostic in cases:
            with self.subTest(method=method):
                arguments = SimpleNamespace(
                    method=method,
                    profile_id=profile_id,
                    fresh_samples=fresh,
                    warmed_samples=warmed,
                    diagnostic_samples=diagnostic,
                    timeout_seconds=smoke.MAX_TIMEOUT_SECONDS,
                )
                self.assertIsNone(smoke._configuration_error(arguments))

    def test_closed_group_is_rejected_when_its_trace_partition_exceeds_sixteen(self):
        arguments = SimpleNamespace(
            method="diagnosticsCharacterization",
            profile_id="stress-proposed",
            fresh_samples=0,
            warmed_samples=0,
            diagnostic_samples=3,
            timeout_seconds=smoke.MAX_TIMEOUT_SECONDS,
        )

        self.assertIn(
            "expected samples exceed the per-invocation Perfetto trace limit",
            smoke._configuration_error(arguments),
        )

    def test_corrected_android_matrix_matches_method_contracts_and_totals(self):
        matrix_path = (
            Path(__file__).resolve().parents[1]
            / "docs/qualification/issue-76-slice-b-evidence/correction-20261205/targeted-capabilities/android-qualification-matrix-v3.json"
        )
        matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
        pilot = matrix["pilot_stage"]
        formal = matrix["formal_stage"]

        self.assertTrue(_matrix_stage_is_valid(pilot, "pilot"))
        self.assertTrue(_matrix_stage_is_valid(formal, "formal"))
        self.assertEqual((6, 28), (pilot["invocation_count"], pilot["macrobenchmark_sample_count"]))
        self.assertEqual(30, formal["invocation_count"])
        self.assertEqual(364, formal["total_macrobenchmark_samples"])
        core_rows = [
            row for row in formal["invocations"]
            if row["id"]
            not in {
                "stress-slice-b-targeted-01",
                "representative-sampling-interference-pilot-01",
                "representative-sampling-interference-formal-01",
            }
        ]
        targeted = [
            row for row in formal["invocations"]
            if row["id"]
            in {
                "stress-slice-b-targeted-01",
                "representative-sampling-interference-pilot-01",
                "representative-sampling-interference-formal-01",
            }
        ]
        self.assertEqual((28, 350), (
            len(core_rows),
            sum(row["expected_macrobenchmark_samples"] for row in core_rows),
        ))
        self.assertEqual((2, 14), (
            len(targeted),
            sum(row["expected_macrobenchmark_samples"] for row in targeted),
        ))
        self.assertEqual(8000, formal["ordinary_api_observations"]["total"])
        self.assertEqual(5, formal["scoped_history_wal_lifecycle"]["wal_probe_macrobenchmark_samples"])
        self.assertEqual(18, formal["resource_admission_boundaries"]["report_cases"])

        invalid_invocation_count = dict(formal)
        invalid_invocation_count["invocation_count"] -= 1
        self.assertFalse(_matrix_stage_is_valid(invalid_invocation_count, "formal"))

        invalid_trace_partition = dict(formal)
        invalid_rows = list(formal["invocations"])
        invalid_row = dict(invalid_rows[0])
        invalid_row["sample_arguments"] = {
            "fresh_samples": 6,
            "warmed_samples": 0,
            "diagnostic_samples": 0,
        }
        invalid_row["expected_macrobenchmark_samples"] = 18
        invalid_rows[0] = invalid_row
        invalid_trace_partition["invocations"] = invalid_rows
        self.assertFalse(_matrix_stage_is_valid(invalid_trace_partition, "formal"))

        invalid_cli_stage = dict(formal)
        invalid_cli_rows = [dict(row) for row in formal["invocations"]]
        invalid_cli_row = dict(invalid_cli_rows[0])
        invalid_cli = list(invalid_cli_row["command"])
        sample_count_index = invalid_cli.index("--fresh-samples") + 1
        invalid_cli[sample_count_index] = "not-an-integer"
        invalid_cli_row["command"] = invalid_cli
        invalid_cli_rows[0] = invalid_cli_row
        invalid_cli_stage["invocations"] = invalid_cli_rows
        self.assertFalse(_matrix_stage_is_valid(invalid_cli_stage, "formal"))

        duplicate_output_stage = dict(formal)
        duplicate_output_rows = [dict(row) for row in formal["invocations"]]
        duplicate_output_rows[1]["command"] = list(duplicate_output_rows[1]["command"])
        output_index = duplicate_output_rows[1]["command"].index("--output-dir") + 1
        duplicate_output_rows[1]["command"][output_index] = duplicate_output_rows[0]["command"][
            duplicate_output_rows[0]["command"].index("--output-dir") + 1
        ]
        duplicate_output_rows[1]["id"] = duplicate_output_rows[0]["id"]
        duplicate_output_stage["invocations"] = duplicate_output_rows
        self.assertFalse(_matrix_stage_is_valid(duplicate_output_stage, "formal"))

        invalid_total_stage = dict(formal)
        invalid_total_stage["total_macrobenchmark_samples"] += 1
        self.assertFalse(_matrix_stage_is_valid(invalid_total_stage, "formal"))

        wrong_stage = dict(pilot)
        wrong_stage["invocations"] = [dict(row) for row in pilot["invocations"]]
        wrong_stage["invocations"][0]["stage"] = "formal"
        self.assertFalse(_matrix_stage_is_valid(wrong_stage, "pilot"))

    def test_android_matrix_covers_sampling_interference_in_pilot_and_formal_stages(self):
        matrix_path = (
            Path(__file__).resolve().parents[1]
            / "docs/qualification/issue-76-slice-b-evidence/correction-20261205/targeted-capabilities/android-qualification-matrix-v3.json"
        )
        matrix = json.loads(matrix_path.read_text(encoding="utf-8"))
        method = "allActiveMembershipSamplingInterferenceDiagnostic"

        for stage_name in ("pilot_stage", "formal_stage"):
            rows = [
                row
                for row in matrix[stage_name]["invocations"]
                if row["method"] == method
            ]
            self.assertEqual(1, len(rows), stage_name)
            row = rows[0]
            self.assertEqual("representative-proposed", row["profile_id"])
            self.assertEqual(
                {"fresh_samples": 0, "warmed_samples": 0, "diagnostic_samples": 1},
                row["sample_arguments"],
            )
            self.assertEqual(2, row["expected_macrobenchmark_samples"])
            self.assertIn(method, row["command"])

    def test_stress_resource_characterization_is_closed_and_within_trace_cap(self):
        spec = smoke.DIAGNOSTIC_METHODS["stressResourceConcurrencyCharacterization"]
        self.assertEqual(spec.required_profile, "stress-proposed")
        self.assertEqual(
            tuple(item.operation for item in spec.sample_sequence),
            (
                "OrdinaryReadBaseline",
                "OrdinaryReadMembershipOverlap",
                "OrdinaryWriteBaseline",
                "OrdinaryWriteMembershipOverlap",
                "RetainedHistoryWalProbe",
                "RetainedHistoryWalProbe",
                "RetainedHistoryWalProbe",
                "RetainedHistoryWalProbe",
                "RetainedHistoryWalProbe",
                "RetainedHistorySnapshotCancellation",
                "RetainedHistoryDeadlineProbe",
                "ResourceAdmissionBoundaries",
            ),
        )
        arguments = SimpleNamespace(
            method="stressResourceConcurrencyCharacterization",
            profile_id="stress-proposed",
            fresh_samples=0,
            warmed_samples=0,
            diagnostic_samples=1,
            timeout_seconds=smoke.MAX_TIMEOUT_SECONDS,
        )
        self.assertEqual(smoke.expected_sample_count(spec, arguments), 12)
        self.assertEqual(
            spec.sample_sequence[10].native_request_budget_ms,
            2_000,
        )
        self.assertEqual(
            sum(
                item.operation == "RetainedHistoryWalProbe"
                for item in spec.sample_sequence
            ),
            5,
        )
        self.assertIsNone(smoke._configuration_error(arguments))
        self.assertEqual(arguments.fresh_samples, 0)
        self.assertEqual(arguments.warmed_samples, 0)
        arguments.diagnostic_samples = 2
        self.assertIsNotNone(smoke._configuration_error(arguments))

    def test_grouped_characterization_sequences_repeat_and_validate_each_operation(self):
        cases = {
            "primaryFreshProcessCharacterization": (
                "fresh",
                "fresh_samples",
                [
                    ("InstrumentationControl", "Instrumentation control complete", False, None),
                    ("RetainedLibraryRefreshHistory", "Complete", False, None),
                    ("AllActiveLibraryMembership", "Complete", False, None),
                ],
            ),
            "primaryWarmedRetentionMembershipCharacterization": (
                "warm",
                "warmed_samples",
                [
                    ("RetainedLibraryRefreshHistory", "Complete", False, None),
                    ("AllActiveLibraryMembership", "Complete", False, None),
                ],
            ),
            "diagnosticsCharacterization": (
                "fresh",
                "diagnostic_samples",
                [
                    ("Readiness", "Complete", False, None),
                    ("GetJob", "Complete", False, None),
                    ("GetJobMissing", "Typed failure complete", False, None),
                    ("ExecutorContention", "Executor contention complete", False, None),
                    ("AllActiveLibraryMembership", "Cancelled and executor reused", True, 1),
                    ("AllActiveLibraryMembership", "Cancelled and executor reused", True, 2),
                    ("AllActiveLibraryMembership", "Cancelled and executor reused", True, 3),
                    ("AllActiveLibraryMembership", "Cancelled and executor reused", True, 1),
                ],
            ),
        }
        self.assertTrue(set(cases) <= smoke.ALL_TEST_METHODS.keys())

        for method, (sample_mode, count_argument, operation_sequence) in cases.items():
            with self.subTest(method=method):
                spec = smoke.ALL_TEST_METHODS[method]
                self.assertEqual(spec.sample_sequence_repeat_count_argument, count_argument)
                self.assertEqual(spec.sample_mode, sample_mode)
                self.assertEqual(
                    [
                        (
                            item.operation,
                            item.terminal_status,
                            item.require_cancellation_milestones,
                            item.cancel_phase,
                        )
                        for item in spec.sample_sequence
                    ],
                    operation_sequence,
                )
                self.assertTrue(
                    all(item.periodic_pss_sampling_enabled is True for item in spec.sample_sequence)
                )
                args = SimpleNamespace(
                    fresh_samples=2,
                    warmed_samples=2,
                    diagnostic_samples=2,
                )
                expected_count = len(operation_sequence) * 2
                self.assertEqual(smoke.expected_sample_count(spec, args), expected_count)
                if sample_mode == "warm":
                    policy = smoke.DEFAULT_TIMEOUT_POLICY
                    self.assertEqual(
                        smoke.minimum_instrumentation_timeout(
                            spec,
                            "representative-proposed",
                            expected_count,
                            policy,
                        ),
                        policy.macrobenchmark_preparation_seconds
                        + policy.fixture_preparation_seconds
                        + policy.runtime_initialization_seconds * 2
                        + policy.fixture_validation_seconds * 7
                        + policy.terminal_outcome_seconds * 6
                        + policy.per_iteration_orchestration_seconds * 7
                        + policy.permission_confirmation_seconds * 7,
                    )
                rows = []
                for index, (operation, status, requires_cancellation, cancel_phase) in enumerate(
                    operation_sequence * 2, start=1
                ):
                    row = self._record(
                        index,
                        operation=operation,
                        sample_mode=sample_mode,
                        process_id=("a" * 32 if sample_mode == "warm" else f"{index:032x}"),
                        terminal_status=status,
                    )
                    row["harness"]["periodicPssSamplingEnabled"] = True
                    if requires_cancellation:
                        snapshot_before_cancel = cancel_phase in (2, 3)
                        row["nativeReport"] = {
                            "cancelPhase": cancel_phase,
                            "cancellationPhase": cancel_phase,
                            "operationStartedNs": 1,
                            "cancelInitiatedNs": 3 if snapshot_before_cancel else 2,
                            "operationTerminatedNs": 5,
                            "snapshotReleasedNs": 2 if snapshot_before_cancel else 3,
                            "interruptRetiredNs": 4,
                            "ordinaryExecutorReuseNs": 6,
                            "cancellationComplete": True,
                            "ordinaryExecutorReuse": True,
                        }
                    rows.append(row)

                exit_code, result, _, _ = self._run_sample_records(
                    rows,
                    method=method,
                    fresh_samples=2,
                    warmed_samples=2,
                    diagnostic_samples=2,
                )
                self.assertEqual(exit_code, 0)
                self.assertEqual(result["outcome"], "PASS")
                self.assertEqual(result["expectedSampleCount"], expected_count)
                self.assertTrue(result["sampleValidation"][0]["valid"])

                if method == "primaryFreshProcessCharacterization":
                    wrong_order = list(rows)
                    wrong_order[0], wrong_order[1] = wrong_order[1], wrong_order[0]
                    bad_exit, bad_result, _, _ = self._run_sample_records(
                        wrong_order,
                        method=method,
                        fresh_samples=2,
                        warmed_samples=2,
                        diagnostic_samples=2,
                    )
                    self.assertEqual(bad_exit, 1)
                    self.assertIn(
                        "sample_1_operation_mismatch",
                        bad_result["sampleValidation"][0]["validationErrors"],
                    )
                if method == "diagnosticsCharacterization":
                    wrong_phase = list(rows)
                    wrong_phase[4] = dict(rows[4])
                    wrong_phase[4]["nativeReport"] = dict(rows[4]["nativeReport"])
                    wrong_phase[4]["nativeReport"]["cancelPhase"] = 3
                    bad_exit, bad_result, _, _ = self._run_sample_records(
                        wrong_phase,
                        method=method,
                        fresh_samples=2,
                        warmed_samples=2,
                        diagnostic_samples=2,
                    )
                    self.assertEqual(bad_exit, 1)
                    self.assertIn(
                        "sample_5_cancellation_phase_mismatch",
                        bad_result["sampleValidation"][0]["validationErrors"],
                    )
                    impossible_order = list(rows)
                    impossible_order[4] = dict(rows[4])
                    impossible_order[4]["nativeReport"] = dict(rows[4]["nativeReport"])
                    impossible_order[4]["nativeReport"]["operationTerminatedNs"] = 2
                    bad_exit, bad_result, _, _ = self._run_sample_records(
                        impossible_order,
                        method=method,
                        fresh_samples=2,
                        warmed_samples=2,
                        diagnostic_samples=2,
                    )
                    self.assertEqual(bad_exit, 1)
                    self.assertIn(
                        "cancellation_milestone_order_invalid",
                        bad_result["sampleValidation"][0]["validationErrors"],
                    )

        oversized = SimpleNamespace(
            method="primaryWarmedRetentionMembershipCharacterization",
            fresh_samples=1,
            warmed_samples=31,
            diagnostic_samples=1,
            profile_id="representative-proposed",
            timeout_seconds=smoke.MAX_TIMEOUT_SECONDS,
        )
        self.assertIsNotNone(smoke._configuration_error(oversized))

    def test_unused_sample_count_arguments_may_be_zero(self):
        arguments = SimpleNamespace(
            method="allActiveMembershipFreshProcess",
            fresh_samples=10,
            warmed_samples=0,
            diagnostic_samples=0,
            profile_id="representative-proposed",
            timeout_seconds=smoke.MAX_TIMEOUT_SECONDS,
        )

        self.assertIsNone(smoke._configuration_error(arguments))

    def test_invocation_sample_count_cannot_exceed_advertised_trace_limit(self):
        arguments = SimpleNamespace(
            method="allActiveMembershipWarmed",
            fresh_samples=1,
            warmed_samples=17,
            diagnostic_samples=1,
            profile_id="representative-proposed",
            timeout_seconds=smoke.MAX_TIMEOUT_SECONDS,
        )

        self.assertEqual(
            smoke._configuration_error(arguments),
            "expected samples exceed the per-invocation Perfetto trace limit (16)",
        )

    @staticmethod
    def _record(
        index,
        *,
        profile_id="representative-proposed",
        operation="AllActiveLibraryMembership",
        sample_mode="warm",
            process_id="a" * 32,
        run_id="0123456789abcdef0123456789abcdef",
        terminal_status="Complete",
        valid=True,
        invalidation_reasons=None,
        fixture_fingerprint="a" * 64,
    ):
        return {
            "schemaVersion": 1,
            "runId": run_id,
            "processInstanceId": process_id,
            "profileId": profile_id,
            "operation": operation,
            "sampleMode": sample_mode,
            "fixtureMethodology": smoke.FIXTURE_METHODOLOGY,
            "cacheState": smoke.CACHE_STATE_BY_SAMPLE_MODE[sample_mode],
            "fixtureManifestSha256": fixture_fingerprint,
            "sampleIndex": index,
            "valid": valid,
            "invalidationReasons": invalidation_reasons or [],
            "terminalStatus": terminal_status,
            "checkpoints": [
                {
                    "phase": "baseline",
                    "elapsedRealtimeNs": 100,
                    "pssKb": 500,
                    "samplingDurationNs": 10,
                },
                {
                    "phase": "terminal",
                    "elapsedRealtimeNs": 200,
                    "pssKb": 510,
                    "samplingDurationNs": 11,
                },
                {
                    "phase": "recovery",
                    "elapsedRealtimeNs": 300,
                    "pssKb": 505,
                    "samplingDurationNs": 12,
                },
            ],
            "phaseMemoryObservations": [],
            "nativeReport": {},
            "harness": {
                "pssSamplingDurationNs": 33,
                "artificialGateDelayNs": 0,
            },
        }

    def _run_sample_records(
        self,
        rows,
        *,
        method="allActiveMembershipWarmed",
        profile_id="representative-proposed",
        fresh_samples=10,
        warmed_samples=2,
        diagnostic_samples=5,
        timeout_seconds=None,
        missing_after_boundary=False,
    ):
        serial = "test-device-serial-sentinel"
        sample_name = "observer-measurement-0123456789abcdef0123456789abcdef.jsonl"
        arguments = SimpleNamespace(
            serial=serial,
            allow_emulator=False,
            adb="adb",
            adb_server_port=None,
            output_dir=None,
            method=method,
            profile_id=profile_id,
            fresh_samples=fresh_samples,
            warmed_samples=warmed_samples,
            diagnostic_samples=diagnostic_samples,
            timeout_seconds=timeout_seconds,
        )
        original_bounded_capture = smoke._run_bounded_capture
        original_run_capture = smoke._run_capture
        instrumentation = {}

        def fake_bounded_capture(command, timeout, text=True):
            if "am" in command and "instrument" in command:
                instrumentation["command"] = command
                instrumentation["timeout"] = timeout
                output = "OK (1 test)\nTests run: 1, Failures: 0\n"
                return smoke.BoundedProcessResult(
                    args=command,
                    returncode=0,
                    stdout=output,
                    stderr="",
                    timed_out=False,
                    output_limit_streams=(),
                    cleanup_complete=True,
                )
            if Path(command[0]).name == "adb":
                self.fail("test unexpectedly attempted an ADB subprocess")
            return original_bounded_capture(command, timeout, text=text)

        def fake_run_capture(command, timeout=30):
            if "pull" in command:
                Path(command[-1]).write_text(
                    "".join(json.dumps(row) + "\n" for row in rows),
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0, "sample pulled", "")
            return original_run_capture(command, timeout)

        with tempfile.TemporaryDirectory() as directory:
            arguments.output_dir = Path(directory) / "run"
            with (
                patch.object(smoke, "argument_parser") as parser,
                _patch_logcat_capture(),
                patch.object(smoke, "_sample_names", side_effect=[set(), {sample_name}]),
                patch.object(smoke, "_logcat_start_time", side_effect=[
                    "100.000",
                    RuntimeError("device clock unavailable") if missing_after_boundary else "100.000",
                ]),
                patch.object(
                    smoke,
                    "_snapshot_target_pids",
                    return_value=(set(), {"matchedProcessCount": 0, "status": "complete"}),
                ),
                patch.object(smoke, "_run_capture", side_effect=fake_run_capture),
                patch.object(
                    smoke,
                    "_extract_advertised_perfetto_traces",
                    return_value={"status": "PASS", "pulledCount": 1, "traces": []},
                ),
                patch.object(
                    smoke,
                    "_capture_diagnostics",
                    return_value={"fixturePhaseTimingStatus": "complete"},
                ),
                patch.object(smoke, "_run_bounded_capture", side_effect=fake_bounded_capture),
                redirect_stdout(io.StringIO()),
            ):
                parser.return_value.parse_args.return_value = arguments
                exit_code = smoke.main([])

            result = json.loads(
                (arguments.output_dir / "result.json").read_text(encoding="utf-8")
            )
            command = json.loads(
                (arguments.output_dir / "command.json").read_text(encoding="utf-8")
            )

        return exit_code, result, command, instrumentation

    def test_smoke_preserves_junit_pass_but_rejects_missing_end_boundary(self):
        exit_code, result, command, _ = self._run_sample_records(
            [self._record(1), self._record(2)], missing_after_boundary=True
        )
        self.assertNotEqual(exit_code, 0)
        self.assertEqual(result["junitOutcome"], "PASS")
        self.assertEqual(result["outcome"], "CRASH_OR_ANR_EVIDENCE_FAILED")
        self.assertIsNone(command["afterInstrumentationMonotonicSeconds"])

    def test_runner_checks_profile_counts_timeout_and_every_sample_field(self):
        valid_rows = [self._record(1), self._record(2)]
        exit_code, result, command, instrumentation = self._run_sample_records(valid_rows)

        self.assertEqual(exit_code, 0)
        self.assertEqual(result["outcome"], "PASS")
        self.assertEqual(result["profileId"], "representative-proposed")
        self.assertEqual(result["operation"], "AllActiveLibraryMembership")
        self.assertEqual(result["sampleMode"], "warm")
        self.assertEqual(result["expectedSampleCount"], 2)
        self.assertEqual(result["sampleValidation"][0]["sampleCount"], 2)
        self.assertTrue(result["sampleValidation"][0]["valid"])
        self.assertIn("representative-proposed", instrumentation["command"])
        self.assertIn("10", instrumentation["command"])
        self.assertIn("2", instrumentation["command"])
        self.assertIn("5", instrumentation["command"])
        self.assertEqual(
            instrumentation["timeout"],
            result["minimumInstrumentationTimeoutSeconds"],
        )
        self.assertEqual(command["timeoutSeconds"], result["minimumInstrumentationTimeoutSeconds"])

        invalid_cases = [
            [self._record(1, profile_id="correctness-anchor"), self._record(2, profile_id="correctness-anchor")],
            [self._record(1, operation="GetJob"), self._record(2, operation="GetJob")],
            [self._record(1, sample_mode="fresh"), self._record(2, sample_mode="fresh")],
            [self._record(1), self._record(1)],
            [self._record(1, terminal_status="Typed failure complete"), self._record(2)],
            [self._record(1), self._record(2, run_id="fedcba9876543210fedcba9876543210")],
            [self._record(1), self._record(2, process_id="b" * 32)],
            [self._record(1), self._record(2, fixture_fingerprint="b" * 64)],
            [self._record(1, valid=False, invalidation_reasons=["incomplete_phase"])],
        ]
        for rows in invalid_cases:
            with self.subTest(rows=rows):
                bad_exit, bad_result, _, _ = self._run_sample_records(rows)
                self.assertEqual(bad_exit, 1)
                self.assertEqual(bad_result["outcome"], "INVALID_SAMPLE_EVIDENCE")
                self.assertFalse(bad_result["sampleValidation"][0]["valid"])

    def test_fresh_process_samples_must_have_distinct_process_instances(self):
        rows = [
            self._record(
                1,
                operation="InstrumentationControl",
                sample_mode="fresh",
                process_id="b" * 32,
                terminal_status="Instrumentation control complete",
            ),
            self._record(
                2,
                operation="InstrumentationControl",
                sample_mode="fresh",
                process_id="c" * 32,
                terminal_status="Instrumentation control complete",
            ),
        ]
        exit_code, result, _, _ = self._run_sample_records(
            rows,
            method="instrumentationControlFreshProcess",
            fresh_samples=2,
            warmed_samples=30,
        )

        self.assertEqual(exit_code, 0)
        self.assertEqual(result["operation"], "InstrumentationControl")
        self.assertTrue(result["sampleValidation"][0]["valid"])

        rows[1]["processInstanceId"] = rows[0]["processInstanceId"]
        bad_exit, bad_result, _, _ = self._run_sample_records(
            rows,
            method="instrumentationControlFreshProcess",
            fresh_samples=2,
            warmed_samples=30,
        )
        self.assertEqual(bad_exit, 1)
        self.assertFalse(bad_result["sampleValidation"][0]["valid"])

    def test_measurement_configuration_enforces_closed_profiles_and_bounds(self):
        args = SimpleNamespace(
            profile_id="representative-proposed",
            fresh_samples=10,
            warmed_samples=30,
            diagnostic_samples=5,
            timeout_seconds=900,
        )

        self.assertIsNone(smoke._configuration_error(args))
        for field, value in (
            ("profile_id", "external-profile"),
            ("fresh_samples", smoke.MAX_FRESH_SAMPLES + 1),
            ("warmed_samples", smoke.MAX_WARMED_SAMPLES + 1),
            ("diagnostic_samples", smoke.MAX_DIAGNOSTIC_SAMPLES + 1),
            ("timeout_seconds", smoke.MAX_TIMEOUT_SECONDS + 1),
            ("timeout_seconds", smoke.MIN_TIMEOUT_SECONDS - 1),
        ):
            with self.subTest(field=field, value=value):
                setattr(args, field, value)
                self.assertIsNotNone(smoke._configuration_error(args))
                setattr(
                    args,
                    field,
                    {
                        "profile_id": "representative-proposed",
                        "fresh_samples": 10,
                        "warmed_samples": 30,
                        "diagnostic_samples": 5,
                        "timeout_seconds": 900,
                    }[field],
                )


if __name__ == "__main__":
    unittest.main()
