import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import observer_measurement_limits as evidence_limits
from scripts import observer_measurement_report as report

DEFAULT_TERMINAL_STATUS = object()


def sample(
    *,
    sample_mode="fresh",
    sample_index=0,
    operation="full-membership",
    terminal_status=DEFAULT_TERMINAL_STATUS,
    valid=True,
    invalidation_reasons=None,
    native_report=None,
    checkpoints=None,
    harness=None,
    fixture_methodology=None,
    cache_state=None,
    fixture_manifest_sha256=None,
    native_outcome=None,
):
    record = {
        "schemaVersion": 1,
        "runId": "run-1",
        "profileId": "correctness-anchor",
        "operation": operation,
        "sampleMode": sample_mode,
        "sampleIndex": sample_index,
        "valid": valid,
        "invalidationReasons": invalidation_reasons or [],
        "checkpoints": checkpoints
        if checkpoints is not None
        else [
            {
                "phase": "baseline",
                "elapsedRealtimeNs": 100,
                "pssKb": 500,
                "samplingDurationNs": 10,
            },
            {
                "phase": "operation",
                "elapsedRealtimeNs": 200,
                "pssKb": 800,
                "samplingDurationNs": 12,
            },
            {
                "phase": "recovery",
                "elapsedRealtimeNs": 300,
                "pssKb": 520,
                "samplingDurationNs": 11,
            },
        ],
        "nativeReport": native_report or {},
        "harness": harness
        if harness is not None
        else {"pssSamplingDurationNs": 33, "artificialGateDelayNs": 0},
    }
    if terminal_status is DEFAULT_TERMINAL_STATUS:
        terminal_status = {
            "full-membership": "Complete",
            "GetJobMissing": "Typed failure complete",
            "InstrumentationControl": "Instrumentation control complete",
            "ExecutorContention": "Executor contention complete",
            "RuntimeTeardown": "Runtime teardown complete",
        }.get(operation, "Complete")
    if terminal_status is not None:
        record["terminalStatus"] = terminal_status
    if fixture_methodology is not None:
        record["fixtureMethodology"] = fixture_methodology
    if cache_state is not None:
        record["cacheState"] = cache_state
    if fixture_manifest_sha256 is not None:
        record["fixtureManifestSha256"] = fixture_manifest_sha256
    if native_outcome is not None:
        record["nativeOutcome"] = native_outcome
    return record


class ObserverMeasurementReportTests(unittest.TestCase):
    def test_bounded_byte_reader_accepts_boundary_and_rejects_one_over(self):
        payload = b'{"sample":1}'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "record.json"
            path.write_bytes(payload)

            self.assertEqual(
                evidence_limits.read_bounded_bytes(path, len(payload), "test JSON"),
                payload,
            )
            with self.assertRaisesRegex(
                evidence_limits.EvidenceLimitError, "byte limit exceeded"
            ):
                evidence_limits.read_bounded_bytes(
                    path, len(payload) - 1, "test JSON"
                )

    def test_privacy_scan_finds_values_split_across_chunks(self):
        needle = b"private-sentinel"
        payload = b"x" * 15 + needle + b"tail"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "host.log"
            path.write_bytes(payload)
            with mock.patch.object(evidence_limits, "IO_CHUNK_BYTES", 16):
                digest, byte_count, matches = evidence_limits.sha256_and_matches(
                    path, {"serial": needle}, max_bytes=len(payload)
                )

        self.assertEqual(byte_count, len(payload))
        self.assertEqual(digest, hashlib.sha256(payload).hexdigest())
        self.assertEqual(matches, frozenset({"serial"}))

    def test_privacy_scan_rejects_an_expired_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "host.log"
            path.write_text("safe evidence\n", encoding="utf-8")
            with self.assertRaisesRegex(
                evidence_limits.EvidenceScanDeadlineError, "deadline exceeded"
            ):
                evidence_limits.sha256_and_matches(path, deadline=0.0)

    def test_jsonl_row_byte_limit_accepts_exact_boundary_and_rejects_overflow(self):
        row = sample()
        row["harness"]["notes"] = "x" * 4096
        encoded = json.dumps(row, sort_keys=True, separators=(",", ":")).encode()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "samples.jsonl"
            path.write_bytes(encoded + b"\n")

            with mock.patch.object(report, "MAX_JSONL_ROW_BYTES", len(encoded), create=True):
                self.assertEqual(len(report.read_samples(path)), 1)
            with mock.patch.object(report, "MAX_JSONL_ROW_BYTES", len(encoded) - 1, create=True):
                with self.assertRaisesRegex(report.ReportError, "row byte limit"):
                    report.read_samples(path)

    def test_jsonl_total_byte_limit_is_checked_before_returning_rows(self):
        rows = [sample(sample_index=index) for index in range(2)]
        payload = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows).encode()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "samples.jsonl"
            path.write_bytes(payload)

            with mock.patch.object(report, "MAX_JSONL_TOTAL_BYTES", len(payload), create=True):
                self.assertEqual(len(report.read_samples(path)), 2)
            with mock.patch.object(report, "MAX_JSONL_TOTAL_BYTES", len(payload) - 1, create=True):
                with self.assertRaisesRegex(report.ReportError, "total byte limit"):
                    report.read_samples(path)

    def test_jsonl_record_count_limit_counts_invalid_samples_without_dropping_them(self):
        rows = [
            sample(
                sample_index=index,
                valid=index == 0,
                invalidation_reasons=[] if index == 0 else ["retained_invalid_row"],
            )
            for index in range(3)
        ]
        payload = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "samples.jsonl"
            path.write_text(payload, encoding="utf-8")

            with mock.patch.object(report, "MAX_JSONL_ROWS", 3, create=True):
                admitted_rows = report.read_samples(path)
            self.assertEqual(len(admitted_rows), 3)
            self.assertFalse(admitted_rows[1]["valid"])
            with mock.patch.object(report, "MAX_JSONL_ROWS", 2, create=True):
                with self.assertRaisesRegex(report.ReportError, "row count limit"):
                    report.read_samples(path)

    def test_captured_android_readiness_record_accepts_native_outcome(self):
        fixture_path = (
            Path(__file__).parent
            / "fixtures"
            / "observer_measurement_readiness_native_outcome.jsonl"
        )

        rows = report.read_samples(fixture_path)
        result = report.build_report(rows)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["nativeOutcome"], {"kind": "complete_success"})
        self.assertTrue(
            any(
                group["metric"] == "responseSerializationNs"
                and group["nativeOutcomeKind"] == "complete_success"
                for group in result["groups"]
            )
        )

    def test_captured_android_fixture_failure_without_pss_is_preserved(self):
        fixture_path = (
            Path(__file__).parent
            / "fixtures"
            / "observer_measurement_api31_retained_fixture_failure.jsonl"
        )

        rows = report.read_samples(fixture_path)
        result = report.build_report(rows)

        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["valid"])
        self.assertEqual(
            rows[0]["nativeOutcome"],
            {
                "kind": "fixture_failure",
                "stage": "retained_fixture_validation",
                "code": "FixtureManifestMismatch",
                "configuredDeadlineMs": 900_000,
                "elapsedMs": 2,
            },
        )
        self.assertEqual(result["samples"], rows)
        self.assertEqual(result["groups"], [])

    def test_native_outcome_rejects_unknown_kind_and_inconsistent_terminal_status(self):
        unknown = sample(native_outcome={"kind": "future_outcome"})
        with self.assertRaisesRegex(report.ReportError, "nativeOutcome.kind"):
            report.build_report([unknown])

        inconsistent = sample(
            native_outcome={"kind": "complete_success"},
            terminal_status="Failed: Busy",
        )
        with self.assertRaisesRegex(report.ReportError, "nativeOutcome.*terminalStatus"):
            report.build_report([inconsistent])

    def test_native_outcome_variants_validate_and_keep_failure_groups_separate(self):
        cases = [
            (
                sample(
                    operation="AllActiveLibraryMembership",
                    native_outcome={"kind": "complete_success"},
                    native_report={"queryDurationNs": 10},
                ),
                "complete_success",
            ),
            (
                sample(
                    sample_index=1,
                    operation="AllActiveLibraryMembership",
                    terminal_status="Failed: TimedOut",
                    native_outcome={
                        "kind": "native_request_timeout",
                        "failureCode": "TimedOut",
                        "failureStage": "Read",
                "configuredDeadlineMs": 120_000,
                "elapsedMs": 121_250,
                    },
                    native_report={"queryDurationNs": 100},
                ),
                "native_request_timeout",
            ),
            (
                sample(
                    sample_index=2,
                    terminal_status="Typed failure complete",
                    operation="GetJobMissing",
                    native_outcome={
                        "kind": "typed_failure",
                        "failureCode": "IncompleteHistory",
                        "failureStage": "Read",
                    },
                ),
                "typed_failure",
            ),
            (
                sample(
                    sample_index=3,
                    operation="AllActiveLibraryMembership",
                    terminal_status="Failed: ResourceLimitExceeded",
                    native_outcome={
                        "kind": "resource_limit_rejection",
                        "failureCode": "ResourceLimitExceeded",
                        "failureStage": "Assemble",
                    },
                ),
                "resource_limit_rejection",
            ),
            (
                sample(
                    sample_index=4,
                    operation="AllActiveLibraryMembership",
                    terminal_status="Failed: InternalError",
                    native_outcome={
                        "kind": "response_serialization_failure",
                        "failureCode": "InternalError",
                        "failureStage": "Serialize",
                    },
                ),
                "response_serialization_failure",
            ),
            (
                sample(
                    sample_index=5,
                    operation="AllActiveLibraryMembership",
                    terminal_status="Measurement incomplete; native work remains quarantined",
                    valid=False,
                    invalidation_reasons=["native_operation_incomplete"],
                    native_outcome={
                        "kind": "native_cleanup_incomplete",
                        "workerQuarantined": True,
                        "activePhaseAtCollection": "sql",
                        "cancellationGateWaiting": False,
                "configuredDeadlineMs": 120_000,
                "elapsedMs": 126_000,
                    },
                ),
                "native_cleanup_incomplete",
            ),
            (
                sample(
                    sample_index=6,
                    terminal_status="Invalid ObserverV1 response",
                    valid=False,
                    invalidation_reasons=["invalid_native_response"],
                    native_outcome={"kind": "native_bridge_error", "code": "RuntimeNotReady"},
                ),
                "native_bridge_error",
            ),
            (
                sample(
                    sample_index=7,
                    terminal_status="Invalid ObserverV1 response",
                    valid=False,
                    invalidation_reasons=["invalid_native_response"],
                    native_outcome={"kind": "invalid_response"},
                ),
                "invalid_response",
            ),
            (
                sample(
                    sample_index=8,
                    operation="InstrumentationControl",
                    terminal_status="Instrumentation control complete",
                    native_outcome={"kind": "not_applicable", "reason": "instrumentation_control"},
                ),
                "not_applicable",
            ),
            (
                sample(
                    sample_index=9,
                    operation="RuntimeTeardown",
                    sample_mode="teardown",
                    terminal_status="Runtime teardown complete",
                    native_outcome={"kind": "not_applicable", "reason": "runtime_teardown"},
                ),
                "not_applicable",
            ),
            (
                sample(
                    sample_index=10,
                    operation="Readiness",
                    terminal_status="Fixture setup failed",
                    valid=False,
                    invalidation_reasons=[
                        "fixture_failure:retained_fixture_validation:FixtureProfileConflict"
                    ],
                    native_outcome={
                        "kind": "fixture_failure",
                        "stage": "retained_fixture_validation",
                        "code": "FixtureProfileConflict",
                        "configuredDeadlineMs": 600_000,
                        "elapsedMs": 14,
                    },
                ),
                "fixture_failure",
            ),
        ]

        result = report.build_report([row for row, _ in cases])

        self.assertEqual(
            {row["nativeOutcome"]["kind"] for row, _ in cases},
            {kind for _, kind in cases},
        )
        self.assertEqual(
            {
                (group["terminalStatus"], group["nativeOutcomeKind"])
                for group in result["groups"]
                if group["operation"] == "AllActiveLibraryMembership"
            },
            {
                ("Complete", "complete_success"),
                ("Failed: TimedOut", "native_request_timeout"),
                ("Failed: ResourceLimitExceeded", "resource_limit_rejection"),
                ("Failed: InternalError", "response_serialization_failure"),
            },
        )
        self.assertEqual(len(result["samples"]), len(cases))

    def test_native_cleanup_incomplete_requires_quarantined_worker(self):
        contradictory = sample(
            operation="AllActiveLibraryMembership",
            terminal_status="Measurement incomplete; native work remains quarantined",
            valid=False,
            invalidation_reasons=["native_operation_incomplete"],
            native_outcome={
                "kind": "native_cleanup_incomplete",
                "workerQuarantined": False,
                "activePhaseAtCollection": "sql",
                "cancellationGateWaiting": False,
                "configuredDeadlineMs": 120_000,
                "elapsedMs": 126_000,
            },
        )

        with self.assertRaisesRegex(report.ReportError, "workerQuarantined"):
            report.build_report([contradictory])

    def test_native_timeout_requires_bounded_deadline_and_elapsed_evidence(self):
        missing_deadline = sample(
            operation="AllActiveLibraryMembership",
            terminal_status="Failed: TimedOut",
            native_outcome={
                "kind": "native_request_timeout",
                "failureCode": "TimedOut",
                "failureStage": "Read",
                "elapsedMs": 121_250,
            },
        )
        with self.assertRaisesRegex(report.ReportError, "configuredDeadlineMs"):
            report.build_report([missing_deadline])

        invalid_elapsed = sample(
            operation="AllActiveLibraryMembership",
            terminal_status="Failed: TimedOut",
            native_outcome={
                "kind": "native_request_timeout",
                "failureCode": "TimedOut",
                "failureStage": "Read",
                "configuredDeadlineMs": 120_000,
                "elapsedMs": -1,
            },
        )
        with self.assertRaisesRegex(report.ReportError, "elapsedMs"):
            report.build_report([invalid_elapsed])

    def test_historical_sample_without_native_outcome_remains_readable(self):
        row = sample(native_report={"queryDurationNs": 20})

        result = report.build_report([row])

        self.assertEqual(result["samples"], [row])
        self.assertTrue(
            all(group["nativeOutcomeKind"] == "legacy_unspecified" for group in result["groups"])
        )

    def test_native_report_rejects_negative_numeric_measurements(self):
        for value in (-1, -0.5, "-1", "-0.5"):
            with self.subTest(value=value), self.assertRaisesRegex(
                report.ReportError,
                "nativeReport.*non-negative",
            ):
                report.build_report(
                    [sample(native_report={"queryDurationNs": value})]
                )

    def test_native_report_rejects_malformed_numeric_measurements(self):
        for value in (
            "not-a-number",
            "1e999",
            "NaN",
            10**1000,
            "9" * 400,
            float("inf"),
            True,
        ):
            with self.subTest(value=value), self.assertRaisesRegex(
                report.ReportError,
                "nativeReport.*numeric",
            ):
                report.build_report(
                    [sample(native_report={"queryDurationNs": value})]
                )

    def test_native_report_keeps_text_and_aggregates_nonnegative_numeric_strings(self):
        row = sample(
            native_report={
                "queryDurationNs": "125",
                "shutdownResult": "runtime_released",
            }
        )

        result = report.build_report([row])

        self.assertEqual(result["samples"], [row])
        self.assertEqual(
            [group["median"] for group in result["groups"] if group["metric"] == "queryDurationNs"],
            [125],
        )

    def test_validity_must_match_invalidation_reasons(self):
        for valid, reasons in ((True, ["operation timed out"]), (False, [])):
            with self.subTest(valid=valid, reasons=reasons):
                with self.assertRaisesRegex(
                    report.ReportError,
                    "valid must be true exactly when invalidationReasons is empty",
                ):
                    report.build_report(
                        [sample(valid=valid, invalidation_reasons=reasons)]
                    )

    def test_valid_samples_without_terminal_outcome_are_preserved_but_excluded(self):
        row = sample(terminal_status=None, native_report={"queryDurationNs": 900})

        result = report.build_report([row])

        self.assertEqual(result["samples"], [row])
        self.assertEqual(result["groups"], [])
        self.assertEqual(
            result["aggregateExclusions"],
            [
                {
                    "sampleIndex": 0,
                    "runId": "run-1",
                    "profileId": "correctness-anchor",
                    "operation": "full-membership",
                    "sampleMode": "fresh",
                    "reason": "terminal_status_unavailable",
                }
            ],
        )

    def test_full_membership_failure_is_not_grouped_as_completion_latency(self):
        complete = sample(
            operation="AllActiveLibraryMembership",
            terminal_status="Complete",
            native_report={"queryDurationNs": 100},
        )
        failure = sample(
            sample_index=1,
            operation="AllActiveLibraryMembership",
            terminal_status="Failed: ResponseTooLarge",
            native_report={"queryDurationNs": 900},
        )

        result = report.build_report([complete, failure])

        query_groups = {
            group["terminalStatus"]: group["maximum"]
            for group in result["groups"]
            if group["metric"] == "queryDurationNs"
        }
        self.assertEqual(
            query_groups,
            {"Complete": 100, "Failed: ResponseTooLarge": 900},
        )

    def test_terminal_outcomes_are_kept_in_separate_aggregates(self):
        complete = sample(
            operation="AllActiveLibraryMembership",
            terminal_status="Complete",
            native_report={"queryDurationNs": 100},
        )
        cancelled = sample(
            sample_index=1,
            operation="AllActiveLibraryMembership",
            terminal_status="Cancelled and executor reused",
            native_report={"queryDurationNs": 20},
        )

        result = report.build_report([complete, cancelled])

        query_groups = [
            group for group in result["groups"] if group["metric"] == "queryDurationNs"
        ]
        self.assertEqual(
            {group["terminalStatus"]: group["maximum"] for group in query_groups},
            {"Complete": 100, "Cancelled and executor reused": 20},
        )
        self.assertEqual(result["coldMinusWarm"], [])

    def test_typed_failure_is_preserved_as_its_own_outcome(self):
        row = sample(
            operation="GetJobMissing",
            terminal_status="Typed failure complete",
            native_report={"queryDurationNs": 7},
        )

        result = report.build_report([row])

        query = next(
            group for group in result["groups"] if group["metric"] == "queryDurationNs"
        )
        self.assertEqual(query["terminalStatus"], "Typed failure complete")

    def test_invalid_rows_are_preserved_and_excluded_from_statistics(self):
        accepted = sample(native_report={"queryDurationNs": "100"})
        rejected = sample(
            sample_index=1,
            valid=False,
            invalidation_reasons=["operation timed out"],
            native_report={"queryDurationNs": 9000},
        )

        result = report.build_report([accepted, rejected])

        self.assertEqual(result["samples"], [accepted, rejected])
        query = next(
            group for group in result["groups"] if group["metric"] == "queryDurationNs"
        )
        self.assertEqual(query["sampleCount"], 1)
        self.assertEqual(query["maximum"], 100)
        self.assertEqual(result["samples"][1]["invalidationReasons"], ["operation timed out"])

    def test_p95_uses_nearest_rank(self):
        rows = [
            sample(sample_index=index, native_report={"queryDurationNs": index})
            for index in range(1, 21)
        ]

        result = report.build_report(rows)

        query = next(
            group for group in result["groups"] if group["metric"] == "queryDurationNs"
        )
        self.assertEqual(query["median"], 10.5)
        self.assertEqual(query["p95NearestRank"], 19)
        self.assertEqual(query["maximum"], 20)

    def test_checkpoint_and_harness_measurements_are_summarized(self):
        row = sample(
            native_report={"queryDurationNs": "101", "responseSerializationNs": 17}
        )

        result = report.build_report([row])

        maximums = {group["metric"]: group["maximum"] for group in result["groups"]}
        self.assertEqual(maximums["queryDurationNs"], 101)
        self.assertEqual(maximums["responseSerializationNs"], 17)
        self.assertEqual(maximums["baselinePssKb"], 500)
        self.assertEqual(maximums["peakPssKb"], 800)
        self.assertEqual(maximums["incrementalPssKb"], 300)
        self.assertEqual(maximums["recoveryPssKb"], 520)
        self.assertEqual(maximums["harnessPssSamplingDurationNs"], 33)
        self.assertEqual(maximums["artificialGateDelayNs"], 0)

    def test_phase_memory_observations_preserve_unavailable_samples(self):
        observations = [
            {
                "phase": "sql",
                "available": False,
                "unavailableReason": "not_observed_by_async_pss_sampler",
                "checkpoint": None,
            },
            {
                "phase": "assembly",
                "available": True,
                "unavailableReason": None,
                "checkpoint": {
                    "phase": "phase:assembly",
                    "elapsedRealtimeNs": 175,
                    "pssKb": 610,
                    "samplingDurationNs": 9,
                },
            },
        ]
        row = sample()
        row["phaseMemoryObservations"] = observations

        result = report.build_report([row])

        self.assertEqual(result["samples"][0]["phaseMemoryObservations"], observations)

    def test_cold_minus_warm_compares_matching_groups(self):
        rows = [
            sample(sample_index=0, native_report={"queryDurationNs": 10}),
            sample(sample_index=1, native_report={"queryDurationNs": 20}),
            sample(
                sample_mode="warm",
                sample_index=0,
                native_report={"queryDurationNs": 6},
            ),
            sample(
                sample_mode="warm",
                sample_index=1,
                native_report={"queryDurationNs": 14},
            ),
        ]

        result = report.build_report(rows)

        comparison = next(
            item
            for item in result["coldMinusWarm"]
            if item["metric"] == "queryDurationNs"
        )
        self.assertEqual(comparison["medianDelta"], 5)
        self.assertEqual(comparison["p95NearestRankDelta"], 6)
        self.assertEqual(comparison["maximumDelta"], 6)

    def test_fixture_and_cache_methodologies_remain_separate_in_reports(self):
        rows = [
            sample(
                sample_mode="fresh",
                operation="AllActiveLibraryMembership",
                native_report={"queryDurationNs": 100},
                fixture_methodology="retained-verified-fixture-v1",
                cache_state="process-cold-os-cache-uncontrolled",
                fixture_manifest_sha256="a" * 64,
            ),
            sample(
                sample_mode="fresh",
                operation="AllActiveLibraryMembership",
                native_report={"queryDurationNs": 1000},
                fixture_methodology="regenerated-each-sample-v1",
                cache_state="process-cold-os-cache-uncontrolled",
                fixture_manifest_sha256="b" * 64,
            ),
            sample(
                sample_mode="warm",
                operation="AllActiveLibraryMembership",
                native_report={"queryDurationNs": 50},
                fixture_methodology="retained-verified-fixture-v1",
                cache_state="warm-process-os-cache-uncontrolled",
                fixture_manifest_sha256="a" * 64,
            ),
            sample(
                sample_mode="warm",
                operation="AllActiveLibraryMembership",
                native_report={"queryDurationNs": 500},
                fixture_methodology="regenerated-each-sample-v1",
                cache_state="warm-process-os-cache-uncontrolled",
                fixture_manifest_sha256="b" * 64,
            ),
            sample(
                sample_mode="fresh",
                operation="AllActiveLibraryMembership",
                native_report={"queryDurationNs": 5000},
            ),
        ]

        result = report.build_report(rows)
        query_groups = [
            group for group in result["groups"] if group["metric"] == "queryDurationNs"
        ]

        self.assertEqual(
            {
                (group["fixtureMethodology"], group["cacheState"], group["maximum"])
                for group in query_groups
            },
            {
                ("retained-verified-fixture-v1", "process-cold-os-cache-uncontrolled", 100),
                ("regenerated-each-sample-v1", "process-cold-os-cache-uncontrolled", 1000),
                ("retained-verified-fixture-v1", "warm-process-os-cache-uncontrolled", 50),
                ("regenerated-each-sample-v1", "warm-process-os-cache-uncontrolled", 500),
                ("legacy-unspecified", "legacy-unspecified", 5000),
            },
        )
        self.assertEqual(
            {item["fixtureMethodology"] for item in result["coldMinusWarm"]},
            {"retained-verified-fixture-v1", "regenerated-each-sample-v1"},
        )
        retained_pair = next(
            item
            for item in result["coldMinusWarm"]
            if item["fixtureMethodology"] == "retained-verified-fixture-v1"
            and item["metric"] == "queryDurationNs"
        )
        self.assertEqual(
            retained_pair["freshCacheState"],
            "process-cold-os-cache-uncontrolled",
        )
        self.assertEqual(
            retained_pair["warmCacheState"],
            "warm-process-os-cache-uncontrolled",
        )

    def test_periodic_pss_sampling_modes_remain_separate_in_report_groups(self):
        rows = [
            sample(
                sample_index=1,
                operation="AllActiveLibraryMembership",
                native_report={"queryDurationNs": 100},
            ),
            sample(
                sample_index=2,
                operation="AllActiveLibraryMembership",
                native_report={"queryDurationNs": 200},
            ),
            sample(
                sample_index=3,
                operation="AllActiveLibraryMembership",
                native_report={"queryDurationNs": 300},
            ),
        ]
        for row, enabled in zip(rows[:2], (True, False), strict=True):
            row["harness"]["periodicPssSamplingEnabled"] = enabled

        result = report.build_report(rows)
        query_groups = [
            group
            for group in result["groups"]
            if group["metric"] == "queryDurationNs"
        ]

        self.assertEqual(
            {
                (
                    group["periodicPssSamplingEnabled"],
                    group["sampleCount"],
                    group["maximum"],
                )
                for group in query_groups
            },
            {(True, 1, 100), (False, 1, 200), (None, 1, 300)},
        )
        self.assertEqual(2, report.REPORT_SCHEMA_VERSION)

    def test_partial_fixture_methodology_identity_is_rejected(self):
        row = sample(
            fixture_methodology="retained-verified-fixture-v1",
        )

        with self.assertRaisesRegex(
            report.ReportError,
            "complete fixture methodology identity",
        ):
            report.build_report([row])

    def test_malformed_jsonl_leaves_existing_output_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "samples.jsonl"
            output_path = Path(directory) / "report.json"
            input_path.write_text('{"schemaVersion":1,,}\n', encoding="utf-8")
            output_path.write_text("previous report\n", encoding="utf-8")
            errors = io.StringIO()

            with contextlib.redirect_stderr(errors):
                result = report.main(["--input", str(input_path), "--output", str(output_path)])

            self.assertEqual(result, 2)
            self.assertIn("line 1", errors.getvalue())
            self.assertEqual(output_path.read_text(encoding="utf-8"), "previous report\n")

    def test_wrongly_typed_schema_value_is_reported_as_invalid_input(self):
        with tempfile.TemporaryDirectory() as directory:
            input_path = Path(directory) / "samples.jsonl"
            output_path = Path(directory) / "report.json"
            row = sample()
            row["sampleMode"] = []
            input_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
            errors = io.StringIO()

            with contextlib.redirect_stderr(errors):
                result = report.main(["--input", str(input_path), "--output", str(output_path)])

            self.assertEqual(result, 2)
            self.assertIn("sampleMode", errors.getvalue())
            self.assertFalse(output_path.exists())

    def test_missing_optional_metrics_do_not_create_empty_groups(self):
        row = sample(
            native_report={},
            checkpoints=[
                {
                    "phase": "sql",
                    "elapsedRealtimeNs": 200,
                    "pssKb": 700,
                    "samplingDurationNs": 9,
                }
            ],
        )

        result = report.build_report([row])

        metrics = {group["metric"] for group in result["groups"]}
        self.assertIn("peakPssKb", metrics)
        self.assertIn("harnessPssSamplingDurationNs", metrics)
        self.assertIn("artificialGateDelayNs", metrics)
        self.assertNotIn("queryDurationNs", metrics)
        self.assertNotIn("baselinePssKb", metrics)
        self.assertNotIn("incrementalPssKb", metrics)
        self.assertNotIn("recoveryPssKb", metrics)

    def test_android_optional_row_checkpoint_and_harness_fields_are_accepted(self):
        row = sample(operation="RuntimeTeardown")
        row["processInstanceId"] = "a" * 32
        row["terminalStatus"] = "Runtime teardown complete"
        row["checkpoints"][1]["periodic"] = False
        row["harness"].update(
            {
                "baselinePssKb": 510,
                "peakPssKb": 840,
                "peakPhase": "sampled:assembly",
                "peakElapsedRealtimeNs": 250,
                "incrementalPssKb": 330,
                "recoveryPssKb": 515,
                "pssSampleCount": 7,
                "periodicPssSampleCount": 4,
                "phasePollingCount": 2,
                "phasePollingDurationNs": 22,
                "controlWindowNs": 200,
                "processFileDescriptorCountBefore": 10,
                "processFileDescriptorCountAfter": 6,
                "processFileDescriptorCountRecovery": 5,
                "runtimeReadyAtRecovery": False,
            }
        )
        nullable_memory = sample(
            sample_index=1,
            operation="RuntimeTeardown",
            checkpoints=[],
            harness={
                "pssSamplingDurationNs": 0,
                "artificialGateDelayNs": 0,
                "baselinePssKb": None,
                "peakPssKb": None,
                "peakPhase": "",
                "peakElapsedRealtimeNs": None,
                "incrementalPssKb": None,
                "recoveryPssKb": None,
                "pssSampleCount": 0,
                "periodicPssSampleCount": 0,
                "phasePollingCount": 0,
                "phasePollingDurationNs": 0,
                "processFileDescriptorCountBefore": -1,
                "processFileDescriptorCountAfter": -1,
                "processFileDescriptorCountRecovery": -1,
                "runtimeReadyAtRecovery": True,
            },
        )

        result = report.build_report([row, nullable_memory])

        self.assertEqual(result["samples"][0], row)
        self.assertEqual(result["samples"][1]["harness"]["baselinePssKb"], None)
        maximums = {group["metric"]: group["maximum"] for group in result["groups"]}
        self.assertEqual(maximums["baselinePssKb"], 510)
        self.assertEqual(maximums["peakPssKb"], 840)
        self.assertEqual(maximums["incrementalPssKb"], 330)
        self.assertEqual(maximums["recoveryPssKb"], 515)
        self.assertEqual(maximums["peakElapsedRealtimeNs"], 250)
        self.assertEqual(maximums["pssSampleCount"], 7)
        self.assertEqual(maximums["periodicPssSampleCount"], 4)
        self.assertEqual(maximums["phasePollingCount"], 2)
        self.assertEqual(maximums["phasePollingDurationNs"], 22)
        self.assertEqual(maximums["controlWindowNs"], 200)
        self.assertEqual(maximums["processFileDescriptorCountBefore"], 10)
        self.assertEqual(maximums["processFileDescriptorCountAfter"], 6)
        self.assertEqual(maximums["processFileDescriptorCountRecovery"], 5)
        self.assertEqual(row["harness"]["peakPhase"], "sampled:assembly")

    def test_checkpoint_pss_fallback_when_harness_summaries_are_absent(self):
        row = sample(
            harness={"pssSamplingDurationNs": 33, "artificialGateDelayNs": 0}
        )

        result = report.build_report([row])

        maximums = {group["metric"]: group["maximum"] for group in result["groups"]}
        self.assertEqual(maximums["baselinePssKb"], 500)
        self.assertEqual(maximums["peakPssKb"], 800)
        self.assertEqual(maximums["incrementalPssKb"], 300)
        self.assertEqual(maximums["recoveryPssKb"], 520)

    def test_instrumentation_control_uses_fresh_and_warm_and_control_mode_stays_valid(self):
        fresh = sample(
            operation="InstrumentationControl",
            sample_mode="fresh",
            sample_index=0,
            harness={"pssSamplingDurationNs": 10, "artificialGateDelayNs": 0, "controlWindowNs": 100},
        )
        warm = sample(
            operation="InstrumentationControl",
            sample_mode="warm",
            sample_index=1,
            harness={"pssSamplingDurationNs": 10, "artificialGateDelayNs": 0, "controlWindowNs": 50},
        )
        control_mode = sample(
            operation="InstrumentationControl",
            sample_mode="control",
            sample_index=2,
            harness={"pssSamplingDurationNs": 10, "artificialGateDelayNs": 0},
        )

        result = report.build_report([fresh, warm, control_mode])

        modes = {
            group["sampleMode"]
            for group in result["groups"]
            if group["operation"] == "InstrumentationControl"
        }
        self.assertEqual(modes, {"fresh", "warm", "control"})
        window = next(
            item
            for item in result["coldMinusWarm"]
            if item["operation"] == "InstrumentationControl"
            and item["metric"] == "controlWindowNs"
        )
        self.assertEqual(window["medianDelta"], 50)

    def test_runtime_teardown_duration_is_summarized(self):
        row = sample(
            operation="RuntimeTeardown",
            sample_mode="teardown",
            harness={
                "pssSamplingDurationNs": 10,
                "artificialGateDelayNs": 0,
                "runtimeTeardownDurationNs": 250,
            },
        )
        result = report.build_report([row])

        teardown = next(
            group
            for group in result["groups"]
            if group["operation"] == "RuntimeTeardown"
            and group["metric"] == "runtimeTeardownDurationNs"
        )
        self.assertEqual(teardown["median"], 250)
        self.assertEqual(teardown["p95NearestRank"], 250)
        self.assertEqual(teardown["maximum"], 250)

    def test_new_fields_keep_strict_types_and_reject_unknown_keys(self):
        cases = []
        bad_process_id = sample()
        bad_process_id["processInstanceId"] = "not-an-id"
        cases.append(("processInstanceId", bad_process_id))

        bad_status = sample()
        bad_status["terminalStatus"] = True
        cases.append(("terminalStatus", bad_status))

        bad_periodic = sample()
        bad_periodic["checkpoints"][0]["periodic"] = 1
        cases.append(("periodic", bad_periodic))

        bad_pss_count = sample()
        bad_pss_count["harness"]["pssSampleCount"] = True
        cases.append(("pssSampleCount", bad_pss_count))

        bad_duration = sample()
        bad_duration["harness"]["phasePollingDurationNs"] = -1
        cases.append(("phasePollingDurationNs", bad_duration))

        bad_peak_phase = sample()
        bad_peak_phase["harness"]["peakPhase"] = 7
        cases.append(("peakPhase", bad_peak_phase))

        bad_peak_time = sample()
        bad_peak_time["harness"]["peakElapsedRealtimeNs"] = -1
        cases.append(("peakElapsedRealtimeNs", bad_peak_time))

        bad_periodic_count = sample()
        bad_periodic_count["harness"]["periodicPssSampleCount"] = -1
        cases.append(("periodicPssSampleCount", bad_periodic_count))

        bad_sampling_mode = sample()
        bad_sampling_mode["harness"]["periodicPssSamplingEnabled"] = 1
        cases.append(("periodicPssSamplingEnabled", bad_sampling_mode))

        bad_fd_count = sample()
        bad_fd_count["harness"]["processFileDescriptorCountAfter"] = -2
        cases.append(("processFileDescriptorCountAfter", bad_fd_count))

        bad_runtime_state = sample()
        bad_runtime_state["harness"]["runtimeReadyAtRecovery"] = 1
        cases.append(("runtimeReadyAtRecovery", bad_runtime_state))

        bad_phase_memory_availability = sample()
        bad_phase_memory_availability["phaseMemoryObservations"] = [
            {
                "phase": "sql",
                "available": 1,
                "unavailableReason": "not_observed_by_async_pss_sampler",
                "checkpoint": None,
            }
        ]
        cases.append(("phaseMemoryObservations.available", bad_phase_memory_availability))

        unknown_phase_memory_key = sample()
        unknown_phase_memory_key["phaseMemoryObservations"] = [
            {
                "phase": "sql",
                "available": False,
                "unavailableReason": "not_observed_by_async_pss_sampler",
                "checkpoint": None,
                "unreviewedMetric": 1,
            }
        ]
        cases.append(("phaseMemoryObservations.unreviewedMetric", unknown_phase_memory_key))

        unknown_harness_key = sample()
        unknown_harness_key["harness"]["unreviewedMetric"] = 1
        cases.append(("unreviewedMetric", unknown_harness_key))

        explicit_sampling_mode = sample()
        explicit_sampling_mode["harness"]["periodicPssSamplingEnabled"] = False
        self.assertEqual(
            [explicit_sampling_mode],
            report.build_report([explicit_sampling_mode])["samples"],
        )

        for field, row in cases:
            with self.subTest(field=field), self.assertRaises(report.ReportError):
                report.build_report([row])


if __name__ == "__main__":
    unittest.main()
