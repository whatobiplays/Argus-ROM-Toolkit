"""Regression tests for artifact-specific observer characterization reports."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
DRIVER_PATH = (
    ROOT
    / "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/"
    "measurements/candidate-635d0bf7/formal-20261130T065638Z/host-tools/"
    "diagnostic-availability-correction-20261203/continuation-driver-v16.py"
)
DRIVER_SPEC = importlib.util.spec_from_file_location(
    "issue76_cohort_report_driver", DRIVER_PATH
)
assert DRIVER_SPEC is not None and DRIVER_SPEC.loader is not None
DRIVER = importlib.util.module_from_spec(DRIVER_SPEC)
DRIVER_SPEC.loader.exec_module(DRIVER)


def sample(run_id: str, sample_index: int) -> dict:
    return {"runId": run_id, "sampleIndex": sample_index, "valid": True}


class ArtifactCohortReportTests(unittest.TestCase):
    def test_retrospective_invocation_uses_progress_instrumented_cohort(self):
        original_prefix = [sample(f"old-{index}", index) for index in range(285)]
        retrospective = [
            sample(f"progress-21-{index}", index) for index in range(16)
        ]
        resumed_suffix = [
            sample(f"progress-suffix-{index}", index) for index in range(29)
        ]
        retrospective_ids = frozenset(
            (row["runId"], row["sampleIndex"]) for row in retrospective
        )

        report = DRIVER.build_artifact_cohort_report_301(
            [*original_prefix, *retrospective],
            resumed_suffix,
            prefix_invocations=21,
            suffix_invocations=3,
            resumed_measurement_sha256=(
                DRIVER.EXPECTED["measurement_artifact_sha256"]
            ),
            old_measurement_sha256="a" * 64,
            retrospective_sample_identities=retrospective_ids,
            report_builder=lambda rows: {"sampleCount": len(rows)},
        )

        cohorts = report["artifactCohorts"]
        self.assertEqual(report["formalSampleCount"], 330)
        self.assertEqual(cohorts["original_measurement"]["samples"], 285)
        self.assertEqual(cohorts["original_measurement"]["invocations"], 20)
        self.assertEqual(
            cohorts["original_measurement"]["report"]["sampleCount"], 285
        )
        progress = cohorts["progress_instrumented_measurement"]
        self.assertEqual(progress["samples"], 45)
        self.assertEqual(progress["invocations"], 4)
        self.assertEqual(progress["report"]["sampleCount"], 45)
        self.assertEqual(
            progress["measurement_artifact_sha256"],
            DRIVER.EXPECTED["measurement_artifact_sha256"],
        )
        self.assertEqual(
            cohorts["crossCohortAggregation"]["status"], "NOT_AUTHORIZED"
        )

    def test_actual_continuation_aggregate_splits_all_330_records_by_apk(self):
        from scripts.test_observer_measurement_report import sample as report_sample

        driver, _ = DRIVER.install_runner_extensions()

        def samples(prefix: str, count: int, pss: int) -> list[dict]:
            result = []
            for index in range(count):
                row = report_sample()
                row["runId"] = f"{prefix}-{index}"
                row["sampleIndex"] = index
                row["checkpoints"][0]["pssKb"] = pss
                result.append(row)
            return result

        historical = samples("historical", 285, 400)
        retrospective = samples("progress-21", 16, 900)
        suffix_batches = {
            invocation: samples(f"progress-{invocation}", count, 900)
            for invocation, count in ((22, 16), (23, 8), (24, 5))
        }
        prefix = [*historical, *retrospective]
        prefix_entries = [
            {"logicalInvocation": invocation}
            for invocation in range(1, 22)
        ]
        suffix_rows = [
            {"logicalInvocation": invocation, "expectedRecords": count}
            for invocation, count in ((22, 16), (23, 8), (24, 5))
        ]
        DRIVER.RETROSPECTIVE_SAMPLE_IDENTITIES = frozenset(
            (row["runId"], row["sampleIndex"]) for row in retrospective
        )

        def read_admitted(*args):
            row = args[2]
            return suffix_batches[row["logicalInvocation"]], row

        with mock.patch.object(
            driver,
            "_verified_prefix",
            return_value=(prefix, prefix_entries, suffix_rows),
        ), mock.patch.object(
            DRIVER.CONTINUATION_PROXY, "read_admitted", side_effect=read_admitted
        ):
            report = driver._aggregate(
                Path.cwd(),
                Path("unused-run-root"),
                {},
                {
                    "measurement_artifact_sha256": DRIVER.EXPECTED[
                        "measurement_artifact_sha256"
                    ]
                },
                "private-serial-sentinel",
            )

        self.assertEqual(report["formalSampleCount"], 330)
        cohorts = report["artifactCohorts"]
        old_stats = cohorts["original_measurement"]["report"]["groups"]
        progress_stats = cohorts["progress_instrumented_measurement"]["report"][
            "groups"
        ]
        old_pss = next(row for row in old_stats if row["metric"] == "baselinePssKb")
        progress_pss = next(
            row for row in progress_stats if row["metric"] == "baselinePssKb"
        )
        self.assertEqual(old_pss["median"], 400)
        self.assertEqual(progress_pss["median"], 900)
        self.assertEqual(cohorts["original_measurement"]["samples"], 285)
        self.assertEqual(
            cohorts["progress_instrumented_measurement"]["samples"], 45
        )

    def test_cohort_report_rejects_duplicate_samples_and_wrong_artifact(self):
        original = [sample(f"old-{index}", index) for index in range(285)]
        retrospective = [
            sample(f"progress-21-{index}", index) for index in range(16)
        ]
        suffix = [sample(f"progress-suffix-{index}", index) for index in range(29)]
        retro_ids = frozenset((row["runId"], row["sampleIndex"]) for row in retrospective)
        args = {
            "prefix_invocations": 21,
            "suffix_invocations": 3,
            "resumed_measurement_sha256": DRIVER.EXPECTED[
                "measurement_artifact_sha256"
            ],
            "old_measurement_sha256": "a" * 64,
            "retrospective_sample_identities": retro_ids,
            "report_builder": lambda rows: {"sampleCount": len(rows)},
        }
        with self.assertRaisesRegex(RuntimeError, "duplicate samples"):
            DRIVER.build_artifact_cohort_report_301(
                [*original, *retrospective], [*suffix, suffix[0]], **args
            )

        args["resumed_measurement_sha256"] = "b" * 64
        with self.assertRaisesRegex(RuntimeError, "cohort boundaries or totals"):
            DRIVER.build_artifact_cohort_report_301(
                [*original, *retrospective], suffix, **args
            )


if __name__ == "__main__":
    unittest.main()
