"""Regression tests for targeted Slice B measurement admission."""

from __future__ import annotations

import copy
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import observer_measurement_characterization as admission


ORDINARY_METHODS = {
    "OrdinaryReadBaseline": ("Runtime::get_game", False, False),
    "OrdinaryReadMembershipOverlap": ("Runtime::get_game", False, True),
    "OrdinaryWriteBaseline": ("Runtime::update_appearance_settings", True, False),
    "OrdinaryWriteMembershipOverlap": (
        "Runtime::update_appearance_settings",
        True,
        True,
    ),
}


def _ordinary_sample(
    operation: str,
    durations: list[int],
    *,
    clock_resolution_ns: int = 20,
    run_id: str | None = None,
) -> dict:
    api, is_write, overlap = ORDINARY_METHODS[operation]
    timing_rows = []
    for index, duration in enumerate(durations):
        start = index * 100_000 + 1
        submitted = start + 10
        admitted = submitted + 5
        worker_start = admitted + 5
        worker_end = worker_start + duration - 1
        executor_api_end = worker_end + 1
        api_end = start + duration
        verification_start = api_end + 1
        verification_end = verification_start + 1
        timing_rows.append(
            f"{start},{api_end},{verification_start},{verification_end},0,"
            f"{submitted},{admitted},{worker_start},{worker_end},{executor_api_end},"
            f"true,true,{0 if overlap else -1},{str(overlap).lower()}"
        )
    native_report = {
        "ordinaryApi": api,
        "ordinaryReportComplete": "true",
        "ordinaryRestorationVerified": "true",
        "ordinaryOverlapRequired": str(overlap).lower(),
        "ordinaryTimingComplete": "true",
        "ordinaryTimingSchemaVersion": "3",
        "ordinaryRequestedSamples": "2000",
        "ordinaryObservationCount": "2000",
        "ordinarySuccessfulSamples": "2000",
        "ordinaryCommittedChangeCount": "2000" if is_write else "0",
        "ordinaryOverlapCount": "2000" if overlap else "0",
        "ordinaryCoordinationWaitTotalNs": "0",
        "ordinaryCoordinationWaitMaxNs": "0",
        "ordinaryObserverAttemptCount": "1" if overlap else "0",
        "ordinaryObserverSuccessfulCount": "1" if overlap else "0",
        "ordinaryObserverFailureCount": "0",
        "ordinaryObserverIntervalOverflow": "false",
        "ordinaryObserverIntervals": "1,1000000000000" if overlap else "",
        "ordinaryObserverAttemptIntervals": (
            f"attempt-{operation},1,1000000000000,true" if overlap else ""
        ),
        "ordinaryClockResolutionNs": str(clock_resolution_ns),
        "ordinaryTimingRows": ";".join(timing_rows),
    }
    return {
        "profileId": "stress-proposed",
        "sampleMode": "fresh",
        "operation": operation,
        "runId": run_id or operation,
        "processInstanceId": "measurement-process-1",
        "fixtureManifestSha256": "a" * 64,
        "valid": True,
        "invalidationReasons": [],
        "nativeReport": native_report,
    }


def _ordinary_samples(
    baseline_durations: list[int],
    overlap_durations: list[int],
    *,
    clock_resolution_ns: int = 20,
) -> list[dict]:
    return [
        _ordinary_sample(
            "OrdinaryReadBaseline", baseline_durations,
            clock_resolution_ns=clock_resolution_ns,
            run_id="run-0123456789abcdef",
        ),
        _ordinary_sample(
            "OrdinaryReadMembershipOverlap", overlap_durations,
            run_id="run-0123456789abcdef",
        ),
        _ordinary_sample(
            "OrdinaryWriteBaseline", baseline_durations,
            clock_resolution_ns=clock_resolution_ns,
            run_id="run-0123456789abcdef",
        ),
        _ordinary_sample(
            "OrdinaryWriteMembershipOverlap", overlap_durations,
            run_id="run-0123456789abcdef",
        ),
    ]


class OrdinaryDistributionAdmissionTests(unittest.TestCase):
    def test_summary_retains_observer_attempt_identity(self) -> None:
        summary = admission.summarize_ordinary_operation_comparison(
            _ordinary_samples([1_000] * 2_000, [1_100] * 2_000)
        )

        self.assertEqual(
            ["attempt-OrdinaryReadMembershipOverlap"],
            summary["operationClasses"]["read"]["observerAttempt"]["attemptIds"],
        )

    def test_uses_nearest_rank_and_applies_separate_read_write_gates(self) -> None:
        baseline_block = [1_000 + index * 10 for index in range(1_000)]
        baseline = baseline_block + baseline_block
        overlap = [duration + 100 for duration in baseline]

        summary = admission.summarize_ordinary_operation_comparison(
            _ordinary_samples(baseline, overlap)
        )

        self.assertEqual("PASS", summary["result"])
        read = summary["operationClasses"]["read"]
        self.assertEqual(2_000, read["latencyNs"]["baseline"]["sampleCount"])
        self.assertEqual(
            sorted(baseline)[1_899], read["latencyNs"]["baseline"]["p95Ns"]
        )
        self.assertEqual(
            sorted(baseline)[1_979], read["latencyNs"]["baseline"]["p99Ns"]
        )
        self.assertEqual(20, read["noiseFloorNs"])
        self.assertEqual(1_000, read["noiseControlPairCount"])
        self.assertTrue(read["p95GatePassed"])
        self.assertTrue(read["p99GatePassed"])
        self.assertEqual(
            "OrdinaryReadMembershipOverlap",
            read["observerAttempt"]["operation"],
        )
        self.assertEqual(
            ["attempt-OrdinaryReadMembershipOverlap"],
            read["observerAttempt"]["attemptIds"],
        )

    def test_reports_unstable_relative_ratio_and_uses_noise_floor_fallback(self) -> None:
        baseline = [50] * 2_000
        overlap = [110] * 2_000
        summary = admission.summarize_ordinary_operation_comparison(
            _ordinary_samples(baseline, overlap, clock_resolution_ns=60)
        )

        read = summary["operationClasses"]["read"]
        self.assertEqual("absolute_noise_floor", read["p95GateMode"])
        self.assertFalse(read["p95RatioStable"])
        self.assertEqual(110, read["p95GateLimitNs"])
        self.assertTrue(read["p95GatePassed"])

        excessive = [111] * 2_000
        rejected = admission.summarize_ordinary_operation_comparison(
            _ordinary_samples(baseline, excessive, clock_resolution_ns=60)
        )
        self.assertEqual("FAIL", rejected["result"])
        self.assertFalse(rejected["operationClasses"]["read"]["p95GatePassed"])

    def test_stable_ratio_uses_relative_gate_even_when_control_variance_is_high(self) -> None:
        baseline = [100] * 1_000 + [190] * 1_000
        overlap = [240] * 2_000

        summary = admission.summarize_ordinary_operation_comparison(
            _ordinary_samples(baseline, overlap)
        )

        read = summary["operationClasses"]["read"]
        self.assertEqual(90, read["noiseFloorNs"])
        self.assertEqual("relative", read["p95GateMode"])
        self.assertTrue(read["p95RatioStable"])
        self.assertEqual(228, read["p95GateLimitNs"])
        self.assertFalse(read["p95GatePassed"])

    def test_rejects_missing_overlap_and_mismatched_fixture_or_observer_identity(self) -> None:
        baseline = [1_000] * 2_000
        overlap = [1_100] * 2_000
        rows = _ordinary_samples(baseline, overlap)

        missing_overlap = copy.deepcopy(rows)
        missing_overlap[1]["nativeReport"]["ordinaryOverlapCount"] = "1999"
        self.assertEqual(
            "FAIL",
            admission.summarize_ordinary_operation_comparison(missing_overlap)["result"],
        )

        mismatched_fixture = copy.deepcopy(rows)
        mismatched_fixture[3]["fixtureManifestSha256"] = "b" * 64
        self.assertIn(
            "fixture_identity_mismatch",
            admission.summarize_ordinary_operation_comparison(mismatched_fixture)["issues"],
        )

        duplicate_observer_identity = copy.deepcopy(rows)
        duplicate_observer_identity[3]["runId"] = "different-characterization-run"
        self.assertIn(
            "ordinary_run_identity_inconsistent",
            admission.summarize_ordinary_operation_comparison(
                duplicate_observer_identity
            )["issues"],
        )

    def test_rejects_overlap_evidence_without_observer_attempt_identity(self) -> None:
        rows = _ordinary_samples([1_000] * 2_000, [1_100] * 2_000)
        del rows[1]["nativeReport"]["ordinaryObserverAttemptIntervals"]

        summary = admission.summarize_ordinary_operation_comparison(rows)

        self.assertIn(
            "OrdinaryReadMembershipOverlap:sample_1_ordinary_observer_attempt_identity_missing",
            summary["issues"],
        )

    def test_rejects_overlap_flags_not_supported_by_successful_attempt_intervals(self) -> None:
        rows = _ordinary_samples([1_000] * 2_000, [1_100] * 2_000)
        rows[1]["nativeReport"]["ordinaryObserverAttemptIntervals"] = (
            "attempt-read,300000000,400000000,true"
        )

        summary = admission.summarize_ordinary_operation_comparison(rows)

        self.assertIn(
            "OrdinaryReadMembershipOverlap:sample_1_ordinary_timing_row_1_overlap_interval_mismatch",
            summary["issues"],
        )

    def test_rejects_attempt_terminal_counts_that_disagree_with_attempt_ids(self) -> None:
        rows = _ordinary_samples([1_000] * 2_000, [1_100] * 2_000)
        rows[1]["nativeReport"]["ordinaryObserverAttemptIntervals"] = (
            "attempt-read,1,1000000000000,false"
        )

        summary = admission.summarize_ordinary_operation_comparison(rows)

        self.assertIn(
            "OrdinaryReadMembershipOverlap:sample_1_ordinary_observer_attempt_success_count_mismatch",
            summary["issues"],
        )

    def test_rejects_malformed_observer_attempt_identity(self) -> None:
        rows = _ordinary_samples([1_000] * 2_000, [1_100] * 2_000)
        rows[1]["nativeReport"]["ordinaryObserverAttemptIntervals"] = (
            "attempt with spaces,1,1000000000000,true"
        )

        summary = admission.summarize_ordinary_operation_comparison(rows)

        self.assertIn(
            "OrdinaryReadMembershipOverlap:sample_1_ordinary_observer_attempt_interval_1_identity_invalid",
            summary["issues"],
        )

    def test_rejects_incomplete_samples_and_wrong_operation_set(self) -> None:
        rows = _ordinary_samples([1_000] * 2_000, [1_100] * 2_000)
        self.assertEqual(
            "FAIL", admission.summarize_ordinary_operation_comparison(rows[:3])["result"]
        )

        wrong_operation = copy.deepcopy(rows)
        wrong_operation[1]["operation"] = "AllActiveLibraryMembership"
        summary = admission.summarize_ordinary_operation_comparison(wrong_operation)
        self.assertEqual("FAIL", summary["result"])


if __name__ == "__main__":
    unittest.main()
