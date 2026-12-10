"""Check captured evidence before accepting an observer characterization run."""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import Counter
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

if __package__:
    from . import observer_measurement_report as measurement_report
else:
    import observer_measurement_report as measurement_report

try:
    from . import observer_measurement_limits as evidence_limits
    from . import observer_measurement_report as measurement_report
    from . import observer_measurement_smoke as measurement_smoke
    from .android_qualification.physical import package_inventory
except ImportError:
    import observer_measurement_limits as evidence_limits
    import observer_measurement_report as measurement_report
    import observer_measurement_smoke as measurement_smoke
    from android_qualification.physical import package_inventory

MAX_STRUCTURED_JSON_BYTES = evidence_limits.MAX_STRUCTURED_JSON_BYTES
MAX_JSONL_ROW_BYTES = evidence_limits.MAX_JSONL_ROW_BYTES
MAX_JSONL_TOTAL_BYTES = evidence_limits.MAX_JSONL_TOTAL_BYTES
MAX_JSONL_ROWS = evidence_limits.MAX_JSONL_ROWS


MEASUREMENT_PACKAGE_IDS = frozenset(
    {
        "com.argusromtoolkit.argus.observermeasurement",
        "com.argusromtoolkit.observermeasurement",
    }
)
PROTECTED_PACKAGE_IDS = frozenset(
    {
        "com.argusromtoolkit.argus",
        "com.argusromtoolkit.argus.qualification",
    }
)
PREFLIGHT_METADATA_CHECKS = frozenset({"all_required_checks_pass"})
PREFLIGHT_REQUIRED_CHECKS = frozenset(
    {
        "all_remaining_output_paths_absent",
        "android_user_is_approved",
        "api_matches_b1",
        "approved_measurement_install_record_pass",
        "approved_settings_match",
        "approved_signer_matches",
        "baseline_original_integrity_hash_matches",
        "candidate_source_delta_matches_provenance",
        "candidate_baseline_policy_match",
        "exactly_two_authorized_additions",
        "fingerprint_matches_b1",
        "instrumentation_artifact_hash_matches",
        "instrumentation_installed_bytes_match",
        "inventory_entries_well_formed_unique",
        "measurement_appop_allowed",
        "measurement_artifact_hash_matches",
        "measurement_installed_bytes_match",
        "model_matches_verified_alias",
        "normalized_package_inventory_matches",
        "ordinary_and_qualification_presence_unchanged",
        "ordinary_package_path_unchanged",
        "package_inventory_query_succeeded",
        "package_scoped_permission_setup_pass",
        "protected_package_paths_unchanged",
        "qualification_package_path_unchanged",
        "serial_matches_b1",
        "target_uniquely_online",
        "thermal_status_zero",
        "usb_powered",
        "zero_missing_baseline_packages",
    }
)


def sha256(path: Path) -> str:
    return evidence_limits.sha256_and_matches(path)[0]


def _integer_matches(value: object, expected: object) -> bool:
    """Compare counts without treating JSON booleans as integers."""
    return type(value) is int and type(expected) is int and value == expected


def _non_negative_integer(value: object) -> bool:
    """Accept a JSON count only when it is a non-negative integer."""
    return type(value) is int and value >= 0


def _canonical_name_digest(names: frozenset[str]) -> str:
    payload = "\n".join(sorted(names)) + "\n"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def session_package_inventory_evidence(
    baseline_output: str,
    observed_output: str,
    *,
    expected_additions: frozenset[str],
    pinned_baseline_sha256: str,
) -> dict:
    """Compare a session inventory with its pinned baseline and expected additions."""
    baseline_digest = hashlib.sha256(baseline_output.encode("utf-8")).hexdigest()
    observed_digest = hashlib.sha256(observed_output.encode("utf-8")).hexdigest()
    normalizer_digest = sha256(Path(package_inventory.__file__))
    evidence = {
        "baseline_original_integrity_sha256": baseline_digest,
        "baseline_original_integrity_matches": baseline_digest == pinned_baseline_sha256,
        "baseline_raw_entry_count": None,
        "live_raw_entry_count": None,
        "baseline_canonical_count": None,
        "live_canonical_count": None,
        "baseline_canonical_names_sha256": None,
        "live_canonical_names_sha256": None,
        "live_raw_output_sha256": observed_digest,
        "missing_baseline_count": None,
        "unexpected_count": None,
        "authorized_additions_match": False,
        "protected_presence_unchanged": False,
        "inventory_entries_well_formed_unique": False,
        "normalizer_source_sha256": normalizer_digest,
        "result": "FAIL",
    }
    try:
        baseline_names = package_inventory.parse_package_inventory(baseline_output)
        live_names = package_inventory.parse_package_inventory(observed_output)
        comparison = package_inventory.compare_package_inventories(
            baseline_output,
            observed_output,
            expected_additions=expected_additions,
            protected_packages=PROTECTED_PACKAGE_IDS,
        )
    except (package_inventory.PackageInventoryFormatError, ValueError):
        evidence["reason"] = "inventory_malformed_or_invalid"
        return evidence

    evidence.update(
        {
            "baseline_raw_entry_count": len(baseline_names),
            "live_raw_entry_count": len(live_names),
            "baseline_canonical_count": len(comparison.baseline_packages),
            "live_canonical_count": len(comparison.live_packages),
            "baseline_canonical_names_sha256": _canonical_name_digest(
                comparison.baseline_packages
            ),
            "live_canonical_names_sha256": _canonical_name_digest(
                comparison.live_packages
            ),
            "missing_baseline_count": len(comparison.missing_packages),
            "unexpected_count": len(comparison.unexpected_packages),
            "authorized_additions_match": (
                comparison.unexpected_packages == frozenset(expected_additions)
            ),
            "protected_presence_unchanged": not comparison.protected_presence_changes,
            "inventory_entries_well_formed_unique": True,
        }
    )
    evidence["result"] = (
        "PASS"
        if evidence["baseline_original_integrity_matches"] and comparison.passed
        else "FAIL"
    )
    return evidence


def installed_package_inventory_evidence(
    baseline_output: str,
    observed_output: str,
    *,
    pinned_baseline_sha256: str,
) -> dict:
    """Require only the two approved measurement packages beyond the baseline."""
    return session_package_inventory_evidence(
        baseline_output,
        observed_output,
        expected_additions=MEASUREMENT_PACKAGE_IDS,
        pinned_baseline_sha256=pinned_baseline_sha256,
    )


def restored_package_inventory_evidence(
    baseline_output: str,
    observed_output: str,
    *,
    pinned_baseline_sha256: str,
) -> dict:
    """Require the live package set to match the pinned baseline exactly."""
    return session_package_inventory_evidence(
        baseline_output,
        observed_output,
        expected_additions=frozenset(),
        pinned_baseline_sha256=pinned_baseline_sha256,
    )


def preflight_check_issues(checks: object) -> list[str]:
    """Check named device preflight results without treating summary metadata as a gate."""
    if not isinstance(checks, dict):
        return ["preflight_checks_missing"]
    keys = set(checks)
    missing = PREFLIGHT_REQUIRED_CHECKS - keys
    unexpected = keys - PREFLIGHT_REQUIRED_CHECKS - PREFLIGHT_METADATA_CHECKS
    failed = {key for key in PREFLIGHT_REQUIRED_CHECKS if checks.get(key) is not True}
    issues = []
    if missing:
        issues.append("preflight_substantive_check_missing")
    if unexpected:
        issues.append("preflight_check_name_unrecognized")
    if failed:
        issues.append("preflight_substantive_check_failed")
    return issues


def preflight_record_issues(
    record: object,
    *,
    candidate: str,
    policy_pin: str,
    pinned_baseline_sha256: str,
    authorized_measurement_installation: bool = False,
) -> list[str]:
    """Check preflight results, including an approved measurement install when present."""
    if not isinstance(record, dict):
        return ["preflight_record_missing"]
    issues = preflight_check_issues(record.get("checks"))
    if record.get("result") != "PASS":
        issues.append("preflight_record_not_pass")
    if (
        record.get("candidate_source_fingerprint") != candidate
        or record.get("policy_pin") != policy_pin
    ):
        issues.append("preflight_candidate_or_policy_mismatch")
    mutation_performed = record.get("device_mutation_performed")
    if mutation_performed is not False and not (
        mutation_performed is True and authorized_measurement_installation is True
    ):
        issues.append("preflight_mutation_metadata_invalid")
    if record.get("device_serial_recorded") is not False:
        issues.append("preflight_serial_metadata_invalid")

    inventory = record.get("package_inventory")
    if not isinstance(inventory, dict):
        issues.append("preflight_package_inventory_missing")
        return issues
    if (
        inventory.get("result") != "PASS"
        or inventory.get("baseline_original_integrity_sha256")
        != pinned_baseline_sha256
        or inventory.get("baseline_original_integrity_matches") is not True
        or inventory.get("normalizer_source_sha256")
        != sha256(Path(package_inventory.__file__))
        or type(inventory.get("missing_baseline_count")) is not int
        or inventory.get("missing_baseline_count") != 0
        or type(inventory.get("unexpected_count")) is not int
        or inventory.get("unexpected_count") != len(MEASUREMENT_PACKAGE_IDS)
        or inventory.get("authorized_additions_match") is not True
        or inventory.get("protected_presence_unchanged") is not True
        or inventory.get("inventory_entries_well_formed_unique") is not True
    ):
        issues.append("preflight_package_inventory_invalid")
    return issues


def restoration_inventory_issues(
    evidence: dict,
    *,
    pinned_baseline_sha256: str,
) -> list[str]:
    """Require exact package restoration against the unchanged original baseline."""
    if (
        not isinstance(evidence, dict)
        or evidence.get("result") != "PASS"
        or evidence.get("baseline_original_integrity_sha256")
        != pinned_baseline_sha256
        or evidence.get("baseline_original_integrity_matches") is not True
        or evidence.get("normalizer_source_sha256")
        != sha256(Path(package_inventory.__file__))
        or type(evidence.get("missing_baseline_count")) is not int
        or evidence.get("missing_baseline_count") != 0
        or type(evidence.get("unexpected_count")) is not int
        or evidence.get("unexpected_count") != 0
        or evidence.get("authorized_additions_match") is not True
        or evidence.get("protected_presence_unchanged") is not True
        or evidence.get("inventory_entries_well_formed_unique") is not True
        or evidence.get("live_canonical_count") != evidence.get("baseline_canonical_count")
        or evidence.get("live_canonical_names_sha256")
        != evidence.get("baseline_canonical_names_sha256")
    ):
        return ["restoration_package_inventory_invalid"]
    return []


def _evidence_file(root: Path, value: object) -> Path | None:
    """Resolve a recorded regular file without following symlinks or leaving the root."""
    if not isinstance(value, str) or not value:
        return None
    candidate = Path(value)
    try:
        resolved_root = root.resolve(strict=True)
        relative = (
            candidate.absolute().relative_to(resolved_root)
            if candidate.is_absolute()
            else candidate
        )
        if relative.is_absolute() or any(part in {"..", ""} for part in relative.parts):
            return None
        resolved = resolved_root
        for part in relative.parts:
            resolved = resolved / part
            if resolved.is_symlink():
                return None
        resolved = resolved.resolve(strict=True)
    except (OSError, ValueError):
        return None
    try:
        resolved.relative_to(resolved_root)
    except ValueError:
        return None
    if not resolved.is_file():
        return None
    return resolved


def _bounded_evidence_inventory(
    root: Path, private_serial: str
) -> tuple[dict[str, dict[str, object]], list[str], list[str], bool, int, int]:
    """Hash and scan a finite invocation tree without loading files into memory."""
    files: dict[str, dict[str, object]] = {}
    private_hits: list[str] = []
    issues: list[str] = []
    complete = True
    file_count = 0
    total_bytes = 0
    serial_needle = private_serial.encode("utf-8")
    scan_deadline = time.monotonic() + evidence_limits.MAX_EVIDENCE_SCAN_SECONDS

    for path in root.rglob("*"):
        if time.monotonic() >= scan_deadline:
            issues.append("evidence_scan_deadline_exceeded")
            complete = False
            break
        if path.is_symlink():
            issues.append("evidence_file_path_invalid")
            complete = False
            continue
        if not path.is_file():
            continue
        file_count += 1
        if file_count > evidence_limits.MAX_EVIDENCE_FILES:
            issues.append("evidence_file_count_limit_exceeded")
            complete = False
            break
        relative = path.relative_to(root).as_posix()
        resolved = _evidence_file(root, relative)
        if resolved is None:
            issues.append("evidence_file_path_invalid")
            complete = False
            continue
        try:
            size = resolved.stat().st_size
        except OSError:
            issues.append("evidence_file_unreadable")
            complete = False
            continue
        if size > evidence_limits.MAX_EVIDENCE_FILE_BYTES:
            issues.append("evidence_file_byte_limit_exceeded")
            complete = False
            continue
        if total_bytes + size > evidence_limits.MAX_EVIDENCE_TREE_BYTES:
            issues.append("evidence_tree_byte_limit_exceeded")
            complete = False
            break
        total_bytes += size
        try:
            digest, observed_size, matches = evidence_limits.sha256_and_matches(
                resolved,
                {"private_serial": serial_needle},
                max_bytes=evidence_limits.MAX_EVIDENCE_FILE_BYTES,
                deadline=scan_deadline,
            )
        except evidence_limits.EvidenceScanDeadlineError:
            issues.append("evidence_scan_deadline_exceeded")
            complete = False
            break
        except evidence_limits.EvidenceLimitError:
            issues.append("evidence_file_byte_limit_exceeded")
            complete = False
            continue
        except OSError:
            issues.append("evidence_file_unreadable")
            complete = False
            continue
        if observed_size != size:
            issues.append("evidence_file_changed_during_scan")
            complete = False
            continue
        files[relative] = {"bytes": observed_size, "sha256": digest}
        if "private_serial" in matches:
            private_hits.append(relative)

    return (
        dict(sorted(files.items())),
        private_hits,
        issues,
        complete,
        file_count,
        total_bytes,
    )


def _load_json_object(
    path: Path,
    issues: list[str],
    missing: str,
    invalid: str,
    oversized: str,
) -> dict:
    if path.is_symlink():
        issues.append(invalid)
        return {}
    if not path.is_file():
        issues.append(missing)
        return {}
    try:
        value = evidence_limits.load_bounded_json(
            path, limit=MAX_STRUCTURED_JSON_BYTES
        )
    except evidence_limits.EvidenceLimitError:
        issues.append(oversized)
        return {}
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        issues.append(invalid)
        return {}
    if not isinstance(value, dict):
        issues.append(invalid)
        return {}
    return value


ORDINARY_DISTRIBUTION_OPERATIONS = {
    "OrdinaryReadBaseline": ("read", "baseline"),
    "OrdinaryReadMembershipOverlap": ("read", "overlap"),
    "OrdinaryWriteBaseline": ("write", "baseline"),
    "OrdinaryWriteMembershipOverlap": ("write", "overlap"),
}
ORDINARY_OBSERVATION_COUNT = 2_000
ORDINARY_NOISE_CONTROL_BLOCK_SIZE = ORDINARY_OBSERVATION_COUNT // 2


def _nearest_rank(values: list[int], percentile: int) -> int:
    """Return the predeclared nearest-rank percentile for an integer sample."""
    if not values or not 1 <= percentile <= 100:
        raise ValueError("nearest-rank percentile requires samples and a valid percentile")
    ordered = sorted(values)
    rank = math.ceil(percentile * len(ordered) / 100)
    return ordered[rank - 1]


def _ordinary_timing_values(native_report: dict) -> tuple[list[int], list[int], list[int]]:
    """Extract Runtime API latency, admission wait, and worker time from validated rows."""
    rows = native_report["ordinaryTimingRows"].split(";")
    latency: list[int] = []
    admission_wait: list[int] = []
    worker_execution: list[int] = []
    for row in rows:
        fields = [int(value) for value in row.split(",")[:10]]
        api_started, api_terminal = fields[:2]
        submitted, admitted, worker_start, worker_end = fields[5:9]
        latency.append(api_terminal - api_started)
        admission_wait.append(admitted - submitted)
        worker_execution.append(worker_end - worker_start)
    return latency, admission_wait, worker_execution


def _duration_summary(values: list[int]) -> dict:
    return {
        "sampleCount": len(values),
        "minimumNs": min(values),
        "p95Ns": _nearest_rank(values, 95),
        "p99Ns": _nearest_rank(values, 99),
        "maximumNs": max(values),
    }


def summarize_ordinary_operation_comparison(samples: list[object]) -> dict:
    """Compare matched read/write baseline and membership-overlap distributions."""
    issues: list[str] = []
    ordinary_samples = [
        sample
        for sample in samples
        if isinstance(sample, dict)
        and sample.get("operation") in ORDINARY_DISTRIBUTION_OPERATIONS
    ]
    counts = Counter(sample["operation"] for sample in ordinary_samples)
    if set(counts) != set(ORDINARY_DISTRIBUTION_OPERATIONS) or any(
        counts[operation] != 1 for operation in ORDINARY_DISTRIBUTION_OPERATIONS
    ):
        issues.append("ordinary_operation_sample_set_incomplete_or_duplicated")

    run_ids = [sample.get("runId") for sample in ordinary_samples]
    if any(not isinstance(run_id, str) or not run_id for run_id in run_ids):
        issues.append("ordinary_run_identity_missing")
    if len({run_id for run_id in run_ids if isinstance(run_id, str)}) != 1:
        issues.append("ordinary_run_identity_inconsistent")

    fixture_values = [sample.get("fixtureManifestSha256") for sample in ordinary_samples]
    fixture_ids = {value for value in fixture_values if isinstance(value, str)}
    if (
        any(not isinstance(value, str) for value in fixture_values)
        or len(fixture_ids) != 1
        or any(re.fullmatch(r"[0-9a-f]{64}", value) is None for value in fixture_ids)
    ):
        issues.append("fixture_identity_mismatch")
    if any(
        sample.get("profileId") != "stress-proposed"
        or sample.get("sampleMode") != "fresh"
        or sample.get("valid") is not True
        or sample.get("invalidationReasons") != []
        or not isinstance(sample.get("processInstanceId"), str)
        or not sample.get("processInstanceId")
        for sample in ordinary_samples
    ):
        issues.append("ordinary_sample_identity_or_validity_mismatch")

    by_operation = {sample.get("operation"): sample for sample in ordinary_samples}
    reports: dict[str, dict] = {}
    timing: dict[str, tuple[list[int], list[int], list[int]]] = {}
    for operation, sample in by_operation.items():
        if operation not in ORDINARY_DISTRIBUTION_OPERATIONS:
            continue
        native_report = sample.get("nativeReport")
        if not isinstance(native_report, dict):
            issues.append(f"{operation}:ordinary_native_report_missing")
            continue
        errors = measurement_smoke._validate_ordinary_measurement_report(
            native_report, operation, 1
        )
        issues.extend(f"{operation}:{error}" for error in errors)
        if errors:
            continue
        reports[operation] = native_report
        timing[operation] = _ordinary_timing_values(native_report)

    operation_classes: dict[str, dict] = {}
    for operation_class in ("read", "write"):
        baseline_operation = (
            "OrdinaryReadBaseline"
            if operation_class == "read"
            else "OrdinaryWriteBaseline"
        )
        overlap_operation = (
            "OrdinaryReadMembershipOverlap"
            if operation_class == "read"
            else "OrdinaryWriteMembershipOverlap"
        )
        if baseline_operation not in timing or overlap_operation not in timing:
            continue

        baseline_latency, baseline_wait, baseline_worker = timing[baseline_operation]
        overlap_latency, overlap_wait, overlap_worker = timing[overlap_operation]
        baseline_report = reports[baseline_operation]
        clock_resolution = measurement_smoke._scenario_integer(
            baseline_report, "ordinaryClockResolutionNs"
        )
        if clock_resolution is None or clock_resolution <= 0:
            issues.append(f"{operation_class}_baseline_clock_resolution_missing")
            continue
        block_size = ORDINARY_NOISE_CONTROL_BLOCK_SIZE
        paired_differences = [
            abs(baseline_latency[index] - baseline_latency[index + block_size])
            for index in range(block_size)
        ]
        noise_floor = max(clock_resolution, _nearest_rank(paired_differences, 95))
        latency_stats = {
            "baseline": _duration_summary(baseline_latency),
            "overlap": _duration_summary(overlap_latency),
        }
        queue_stats = {
            "baseline": _duration_summary(baseline_wait),
            "overlap": _duration_summary(overlap_wait),
        }
        worker_stats = {
            "baseline": _duration_summary(baseline_worker),
            "overlap": _duration_summary(overlap_worker),
        }

        gates: dict[str, dict] = {}
        for percentile, multiplier in ((95, Decimal("1.20")), (99, Decimal("1.50"))):
            baseline_value = latency_stats["baseline"][f"p{percentile}Ns"]
            overlap_value = latency_stats["overlap"][f"p{percentile}Ns"]
            relative_limit = int(
                (Decimal(baseline_value) * multiplier).to_integral_value(
                    rounding=ROUND_CEILING
                )
            )
            noise_limit = baseline_value + noise_floor
            ratio_stable = baseline_value > noise_floor
            allowed = relative_limit if ratio_stable else max(relative_limit, noise_limit)
            gates[f"p{percentile}"] = {
                "baselineNs": baseline_value,
                "overlapNs": overlap_value,
                "ratio": (
                    format(Decimal(overlap_value) / Decimal(baseline_value), ".6f")
                    if baseline_value > 0
                    else None
                ),
                "ratioStable": ratio_stable,
                "gateMode": (
                    "relative"
                    if ratio_stable
                    else "absolute_noise_floor"
                ),
                "relativeLimitNs": relative_limit,
                "noiseFloorLimitNs": noise_limit,
                "acceptedLimitNs": allowed,
                "passed": overlap_value <= allowed,
            }
            if overlap_value > allowed:
                issues.append(f"{operation_class}_p{percentile}_latency_gate_failed")

        baseline_wait_max = queue_stats["baseline"]["maximumNs"]
        overlap_wait_max = queue_stats["overlap"]["maximumNs"]
        if max(baseline_wait_max, overlap_wait_max) > 250_000_000:
            issues.append(f"{operation_class}_admission_wait_gate_failed")
        overlap_report = reports[overlap_operation]
        observer_failures = measurement_smoke._scenario_integer(
            overlap_report, "ordinaryObserverFailureCount"
        )
        observer_successes = measurement_smoke._scenario_integer(
            overlap_report, "ordinaryObserverSuccessfulCount"
        )
        observer_attempt_rows = overlap_report.get("ordinaryObserverAttemptIntervals")
        observer_attempt_ids = (
            [row.split(",", 1)[0] for row in observer_attempt_rows.split(";") if row]
            if isinstance(observer_attempt_rows, str)
            else []
        )
        if observer_failures != 0:
            issues.append(f"{operation_class}_observer_induced_failure")
        if observer_successes is None or observer_successes < 1:
            issues.append(f"{operation_class}_observer_starvation")
        operation_classes[operation_class] = {
            "sampleCountPerDistribution": ORDINARY_OBSERVATION_COUNT,
            "latencyNs": latency_stats,
            "admissionWaitNs": queue_stats,
            "workerExecutionNs": worker_stats,
            "noiseFloorNs": noise_floor,
            "noiseControlPairCount": block_size,
            "clockResolutionNs": clock_resolution,
            "p95GateMode": gates["p95"]["gateMode"],
            "p95RatioStable": gates["p95"]["ratioStable"],
            "p95GateLimitNs": gates["p95"]["acceptedLimitNs"],
            "p95GatePassed": gates["p95"]["passed"],
            "p99GateMode": gates["p99"]["gateMode"],
            "p99RatioStable": gates["p99"]["ratioStable"],
            "p99GateLimitNs": gates["p99"]["acceptedLimitNs"],
            "p99GatePassed": gates["p99"]["passed"],
            "admissionWaitPassed": max(baseline_wait_max, overlap_wait_max)
            <= 250_000_000,
            "observerFailures": observer_failures,
            "observerSucceeded": observer_successes,
            "observerAttempt": {
                "runId": by_operation[overlap_operation].get("runId"),
                "identity": (
                    f"{by_operation[overlap_operation].get('runId')}:{overlap_operation}"
                ),
                "operation": overlap_operation,
                "attemptIds": observer_attempt_ids,
                "verifiedIntervals": overlap_report.get("ordinaryObserverIntervals"),
            },
        }

    return {
        "schema": "argus.issue-76.ordinary-operation-comparison.v2",
        "result": "PASS" if not issues and set(operation_classes) == {"read", "write"} else "FAIL",
        "issues": issues,
        "profile": "stress-proposed",
        "fixtureManifestSha256": next(iter(fixture_ids)) if len(fixture_ids) == 1 else None,
        "operationClasses": operation_classes,
        "methodology": {
            "latency": "executor submission through API terminal",
            "noiseFloor": (
                "max(monotonic clock resolution, nearest-rank p95 absolute difference "
                "between matched first and second baseline-only 1000-call blocks)"
            ),
            "p95RatioThreshold": "1.20",
            "p99RatioThreshold": "1.50",
            "admissionWaitMaximumNs": 250_000_000,
        },
    }


def validate_invocation(
    repo: Path,
    row: dict,
    output: Path,
    host_record: dict,
    serial: str,
    *,
    expected_candidate_fingerprint: str | None = None,
    replay_legacy_crash_evidence: bool = False,
) -> dict:
    """Validate invocation evidence against the candidate pinned by its session plan."""
    issues: list[str] = []
    result_path = _evidence_file(output, "result.json")
    if result_path is None:
        issues.append("runner_result_path_invalid")
        result = {}
    else:
        result = _load_json_object(
            result_path,
            issues,
            "runner_result_missing",
            "runner_result_invalid",
            "runner_result_oversized",
        )

    if not _integer_matches(host_record.get("command_exit_code"), 0):
        issues.append("host_runner_nonzero_exit")
    if not _integer_matches(result.get("hostExitCode"), 0) or result.get("hostTimedOut") is not False:
        issues.append("instrumentation_host_status_not_success")
    if result.get("outcome") != "PASS" or result.get("junitOutcome") != "PASS":
        issues.append("instrumentation_or_junit_not_pass")
    if result.get("terminalPublicationStatus") != "exactly_one":
        issues.append("terminal_report_not_published_exactly_once")
    if not _integer_matches(result.get("expectedSampleCount"), row.get("expectedRecords")):
        issues.append("runner_expected_sample_count_mismatch")
    if result.get("profileId") != row["profile"]:
        issues.append("runner_profile_mismatch")
    if not _integer_matches(result.get("testsRun"), 1):
        issues.append("junit_test_count_mismatch")
    if result.get("testMethod") != row.get("method"):
        issues.append("runner_method_mismatch")

    validation_entries = result.get("sampleValidation")
    all_samples: list[dict] = []
    raw_files: list[dict] = []
    if not isinstance(validation_entries, list) or not validation_entries:
        issues.append("sample_validation_missing")
        validation_entries = []

    for entry in validation_entries:
        if not isinstance(entry, dict):
            issues.append("sample_validation_entry_invalid")
            continue
        if entry.get("valid") is not True or entry.get("validationErrors") != []:
            issues.append("sample_validation_failed")
        extraction = entry.get("extraction", {})
        if not isinstance(extraction, dict):
            issues.append("sample_extraction_metadata_missing")
            continue
        if not _integer_matches(extraction.get("exitCode"), 0):
            issues.append("sample_extraction_failed")
        raw_path = _evidence_file(output, extraction.get("destination"))
        if raw_path is None:
            issues.append("raw_sample_path_invalid")
            continue
        if not raw_path.is_file():
            issues.append("raw_sample_file_missing")
            continue
        raw_digest = sha256(raw_path)
        if raw_digest != entry.get("sampleSha256"):
            issues.append("raw_sample_hash_mismatch")
        raw_rows = []
        raw_record_count = 0
        try:
            for line_number, line in evidence_limits.iter_bounded_jsonl_lines(
                raw_path,
                max_row_bytes=MAX_JSONL_ROW_BYTES,
                max_total_bytes=MAX_JSONL_TOTAL_BYTES,
                max_rows=MAX_JSONL_ROWS,
            ):
                raw_record_count += 1
                if not line.strip():
                    issues.append("raw_sample_jsonl_invalid")
                    continue
                try:
                    raw_rows.append(json.loads(line))
                except (json.JSONDecodeError, ValueError, RecursionError):
                    issues.append("raw_sample_jsonl_invalid")
        except evidence_limits.EvidenceLimitError:
            issues.append("raw_sample_jsonl_limit_exceeded")
        except (OSError, UnicodeError, ValueError):
            issues.append("raw_sample_jsonl_invalid")
        report_path = _evidence_file(output, raw_path.name + ".report.json")
        if report_path is None:
            issues.append("parser_report_path_invalid")
            continue
        if not report_path.is_file():
            issues.append("parser_report_missing")
            continue
        try:
            report_bytes = evidence_limits.read_bounded_bytes(
                report_path,
                MAX_STRUCTURED_JSON_BYTES,
                "parser report JSON",
            )
        except evidence_limits.EvidenceLimitError:
            issues.append("parser_report_oversized")
            continue
        except OSError:
            issues.append("parser_report_invalid")
            continue
        if hashlib.sha256(report_bytes).hexdigest() != entry.get("reportSha256"):
            issues.append("parser_report_hash_mismatch")
        try:
            report = json.loads(report_bytes)
        except (UnicodeError, json.JSONDecodeError):
            issues.append("parser_report_invalid")
            continue
        if not isinstance(report, dict) or not _integer_matches(
            report.get("reportSchemaVersion"), measurement_report.REPORT_SCHEMA_VERSION
        ):
            issues.append("parser_report_schema_invalid")
            continue
        samples = report.get("samples", [])
        if not isinstance(samples, list):
            issues.append("parser_report_samples_missing")
            continue
        if (
            not _integer_matches(entry.get("sampleCount"), raw_record_count)
            or not _integer_matches(entry.get("sampleCount"), len(samples))
        ):
            issues.append("raw_and_parsed_sample_count_mismatch")
        if samples != raw_rows:
            issues.append("parser_report_samples_do_not_match_jsonl")
        groups = report.get("groups")
        if not isinstance(groups, list) or not groups:
            issues.append("parser_report_groups_missing")
        elif any(
            not isinstance(group, dict)
            or "nativeOutcomeKind" not in group
            or "terminalStatus" not in group
            for group in groups
        ):
            issues.append("typed_outcomes_not_separated_in_aggregates")
        raw_files.append({
            "path": str(raw_path.relative_to(repo)) if raw_path.is_relative_to(repo) else str(raw_path),
            "sha256": raw_digest,
            "sampleCount": raw_record_count,
            "reportPath": str(report_path.relative_to(repo)) if report_path.is_relative_to(repo) else str(report_path),
            "reportSha256": hashlib.sha256(report_bytes).hexdigest(),
        })
        all_samples.extend(samples)

    expected_count = row["expectedRecords"]
    if len(all_samples) != expected_count:
        issues.append("actual_sample_count_mismatch")

    object_samples = [sample for sample in all_samples if isinstance(sample, dict)]
    if len(object_samples) != len(all_samples):
        issues.append("sample_record_not_object")
    if any(
        not isinstance(sample.get(field), str)
        for sample in object_samples
        for field in ("sampleMode", "profileId", "fixtureManifestSha256")
    ):
        issues.append("sample_identity_field_invalid")

    def sample_strings(field: str) -> set[str]:
        return {sample[field] for sample in object_samples if isinstance(sample.get(field), str)}

    modes = sample_strings("sampleMode")
    profiles = sample_strings("profileId")
    manifest_hashes = sample_strings("fixtureManifestSha256")
    if len(profiles) != 1 or profiles != {row["profile"]}:
        issues.append("sample_profile_mismatch")
    if len(modes) != 1 or None in modes:
        issues.append("sample_mode_mismatch")
    if len(manifest_hashes) != 1 or None in manifest_hashes:
        issues.append("fixture_manifest_identity_mismatch")
    if any(sample.get("valid") is not True for sample in object_samples):
        issues.append("invalid_sample")
    if any(sample.get("invalidationReasons") for sample in object_samples):
        issues.append("sample_invalidation_present")
    if any(not sample.get("operation") for sample in object_samples):
        issues.append("sample_operation_missing")

    ordinary_comparison = None
    spec = measurement_smoke.ALL_TEST_METHODS.get(row.get("method"))
    if spec is None:
        issues.append("method_contract_unknown")
    else:
        try:
            expected_sequence = measurement_smoke._sample_sequence_for_count(
                spec, expected_count
            )
            expectation = measurement_smoke.SampleExpectation(
                profile_id=row["profile"],
                operation=spec.operation,
                sample_mode=spec.sample_mode,
                sample_count=expected_count,
                terminal_status=None if spec.sample_sequence else spec.terminal_status,
                fixture_methodology=measurement_smoke.FIXTURE_METHODOLOGY,
                cache_state=measurement_smoke.CACHE_STATE_BY_SAMPLE_MODE[spec.sample_mode],
                require_cancellation_milestones=spec.require_cancellation_milestones,
                sample_sequence=expected_sequence,
            )
            if measurement_smoke.validate_sample_records(all_samples, expectation):
                issues.append("sample_contract_mismatch")
        except (KeyError, TypeError, ValueError):
            issues.append("sample_contract_could_not_be_resolved")

        if row.get("method") == "stressResourceConcurrencyCharacterization":
            ordinary_comparison = summarize_ordinary_operation_comparison(all_samples)
            ordinary_comparison.update(
                {
                    "candidateSourceFingerprint": host_record.get(
                        "candidate_source_fingerprint"
                    ),
                    "measurementArtifactSha256": host_record.get(
                        "measurement_artifact_sha256"
                    ),
                    "instrumentationArtifactSha256": host_record.get(
                        "instrumentation_artifact_sha256"
                    ),
                    "signerSha256": host_record.get("signer_sha256"),
                }
            )
            if ordinary_comparison.get("result") != "PASS":
                issues.append("ordinary_operation_comparison_not_admitted")

        if spec.sample_mode != next(iter(modes), None):
            issues.append("sample_mode_does_not_match_method")
        if result.get("testMethod") != row.get("method"):
            issues.append("sample_method_does_not_match_invocation")
        if result.get("sampleMode") != spec.sample_mode:
            issues.append("runner_sample_mode_mismatch")

    for sample in object_samples:
        native_outcome = sample.get("nativeOutcome")
        if not isinstance(native_outcome, dict):
            issues.append("native_terminal_outcome_missing")
            continue
        try:
            native_kind = measurement_report.validate_native_outcome(sample)
        except measurement_report.ReportError:
            issues.append("native_terminal_outcome_mismatch")
            continue

        operation = sample.get("operation")
        if operation == "RuntimeTeardown":
            native_report = sample.get("nativeReport")
            harness = sample.get("harness")
            shutdown_counts = (
                native_report.get("processFileDescriptorCountBefore")
                if isinstance(native_report, dict)
                else None,
                native_report.get("processFileDescriptorCountAfter")
                if isinstance(native_report, dict)
                else None,
                harness.get("processFileDescriptorCountBefore")
                if isinstance(harness, dict)
                else None,
                harness.get("processFileDescriptorCountAfter")
                if isinstance(harness, dict)
                else None,
                harness.get("processFileDescriptorCountRecovery")
                if isinstance(harness, dict)
                else None,
            )
            if (
                not isinstance(native_report, dict)
                or native_report.get("shutdownResult") != "ok"
                or native_report.get("shutdownWasIncomplete") is not False
                or native_report.get("runtimeReadyAfter") is not False
                or not isinstance(harness, dict)
                or harness.get("runtimeReadyAtRecovery") is not False
                or any(type(value) is not int or value < 0 for value in shutdown_counts)
                or shutdown_counts[1] >= shutdown_counts[0]
            ):
                issues.append("runtime_teardown_shutdown_evidence_incomplete")

    process_ids = [sample.get("processInstanceId") for sample in object_samples]
    valid_process_ids = [value for value in process_ids if isinstance(value, str) and value]
    if len(valid_process_ids) != len(object_samples):
        issues.append("process_instance_identity_missing")
    mode = next(iter(modes), "")
    counts = row.get("counts", {})
    if "freshSamples" in counts or mode == "fresh":
        if len(set(valid_process_ids)) != len(object_samples):
            issues.append("fresh_samples_reused_process_instance")
    if "warmedSamples" in counts:
        if not mode.startswith("warm") or len(set(valid_process_ids)) != 1:
            issues.append("warmed_samples_process_instance_mismatch")

    for sample in object_samples:
        outcome = sample.get("nativeOutcome", {})
        if outcome.get("failureCode") == "Cancelled":
            native = sample.get("nativeReport", {})
            required = (
                "cancelInitiatedNs", "operationTerminatedNs", "snapshotReleasedNs",
                "interruptRetiredNs", "ordinaryExecutorReuseNs",
            )
            if (
                not sample.get("terminalStatus", "").lower().startswith("cancelled")
                or not all(type(native.get(key)) is int and native[key] > 0 for key in required)
                or native.get("cancellationComplete") is not True
                or native.get("ordinaryExecutorReuse") is not True
            ):
                issues.append("cancellation_milestones_or_reuse_incomplete")

    command_path = _evidence_file(output, "command.json")
    if command_path is None:
        command_data = {}
        issues.append("command_metadata_path_invalid")
    else:
        command_data = _load_json_object(
            command_path,
            issues,
            "command_metadata_missing",
            "command_metadata_invalid",
            "command_metadata_oversized",
        )
    if not isinstance(command_data, dict):
        command_data = {}
        issues.append("command_metadata_invalid")
    if not command_data:
        issues.append("command_metadata_missing")
    else:
        policy = command_data.get("timeoutPolicy")
        if not isinstance(policy, dict):
            policy = {}
            issues.append("timeout_policy_missing_or_invalid")
        expected_policy = measurement_smoke.DEFAULT_TIMEOUT_POLICY.evidence()
        if policy != expected_policy:
            issues.append("timeout_policy_mismatch")
        if not _integer_matches(command_data.get("expectedSampleCount"), expected_count):
            issues.append("command_sample_count_mismatch")
        if command_data.get("profileId") != row["profile"]:
            issues.append("command_profile_mismatch")
        if command_data.get("sampleMode") != mode:
            issues.append("command_sample_mode_mismatch")
        if command_data.get("operation") != (spec.operation if spec is not None else None):
            issues.append("command_operation_mismatch")
        setup_diagnostics_required = row.get("requiredFixtureDiagnosticVersion") == 1
        if command_data.get("requireSetupDiagnostics", False) is not setup_diagnostics_required:
            issues.append("setup_diagnostic_requirement_mismatch")
        expected_native_budget = (
            measurement_smoke.DEFAULT_TIMEOUT_POLICY.native_request_budget_seconds
        )
        if not _integer_matches(
            policy.get("native_request_budget_seconds"), expected_native_budget
        ) or not _integer_matches(
            host_record.get("native_request_budget_seconds"), expected_native_budget
        ):
            issues.append("native_budget_changed")
        timeout_seconds = command_data.get("timeoutSeconds")
        effective_timeout = command_data.get("effectiveInstrumentationTimeoutSeconds")
        outer_deadline = command_data.get("hostInvocationDeadlineSeconds")
        evidence_timeout = command_data.get("evidenceCollectionTimeoutSeconds")
        host_maximum = expected_policy["host_invocation_max_seconds"]
        required_instrumentation_timeout = None
        if spec is not None:
            try:
                required_instrumentation_timeout = (
                    measurement_smoke.minimum_instrumentation_timeout(
                        spec,
                        row["profile"],
                        expected_count,
                        measurement_smoke.DEFAULT_TIMEOUT_POLICY,
                    )
                )
            except (KeyError, TypeError, ValueError):
                issues.append("instrumentation_timeout_could_not_be_computed")
        if (
            required_instrumentation_timeout is not None
            and not _integer_matches(timeout_seconds, required_instrumentation_timeout)
        ):
            issues.append("instrumentation_timeout_not_composed")
        if (
            required_instrumentation_timeout is None
            or isinstance(effective_timeout, bool)
            or not isinstance(effective_timeout, int)
            or effective_timeout < required_instrumentation_timeout
            or not _integer_matches(effective_timeout, timeout_seconds)
        ):
            issues.append("effective_instrumentation_timeout_invalid")
        if (
            not _integer_matches(
                evidence_timeout,
                measurement_smoke.EVIDENCE_COLLECTION_TIMEOUT_SECONDS,
            )
            or not _integer_matches(
                outer_deadline,
                measurement_smoke.host_invocation_timeout_seconds(
                    timeout_seconds
                    if isinstance(timeout_seconds, int) and not isinstance(timeout_seconds, bool)
                    else 0,
                    measurement_smoke.DEFAULT_TIMEOUT_POLICY,
                ),
            )
        ):
            issues.append("computed_outer_deadline_invalid")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or isinstance(outer_deadline, bool)
            or not isinstance(outer_deadline, int)
            or isinstance(evidence_timeout, bool)
            or not isinstance(evidence_timeout, int)
            or isinstance(host_maximum, bool)
            or not isinstance(host_maximum, int)
            or outer_deadline > host_maximum
        ):
            if "computed_outer_deadline_invalid" not in issues:
                issues.append("computed_outer_deadline_invalid")
        try:
            _, _, command_matches = evidence_limits.sha256_and_matches(
                command_path, {"private_serial": serial.encode()}
            )
            if "private_serial" in command_matches:
                issues.append("device_serial_written_to_command_metadata")
        except evidence_limits.EvidenceScanDeadlineError:
            issues.append("command_metadata_scan_deadline_exceeded")
        except evidence_limits.EvidenceLimitError:
            issues.append("command_metadata_oversized")
        except OSError:
            issues.append("command_metadata_invalid")
        if command_data.get("logcatCaptureMode") not in {
            "continuous-invocation-stream",
            "continuous_invocation_stream",
        }:
            issues.append("logcat_capture_mode_unexpected")

    if (
        not isinstance(expected_candidate_fingerprint, str)
        or re.fullmatch(r"[0-9a-f]{64}", expected_candidate_fingerprint) is None
    ):
        issues.append("expected_candidate_source_fingerprint_missing")
    elif host_record.get("candidate_source_fingerprint") != expected_candidate_fingerprint:
        issues.append("host_candidate_source_fingerprint_mismatch")
    for field in ("baseline", "policy_pin"):
        if not isinstance(host_record.get(field), str) or not host_record[field]:
            issues.append(f"host_{field}_missing")
    for field in ("measurement_artifact_sha256", "instrumentation_artifact_sha256", "signer_sha256"):
        value = host_record.get(field)
        if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
            issues.append(f"host_{field}_invalid")
    if host_record.get("method") != row.get("method"):
        issues.append("host_method_mismatch")
    if host_record.get("profile") != row.get("profile"):
        issues.append("host_profile_mismatch")
    if not _integer_matches(host_record.get("expected_records"), expected_count):
        issues.append("host_sample_count_mismatch")

    trace = result.get("perfettoTraceExtraction", {})
    trace_records = trace.get("traces")
    expected_trace_count = row.get("maxTraceFiles", host_record.get("expected_trace_files_max"))
    if not isinstance(trace_records, list):
        trace_records = []
    if (
        trace.get("status") != "PASS"
        or not _integer_matches(trace.get("advertisedCount"), len(trace_records))
        or not _integer_matches(trace.get("pulledCount"), len(trace_records))
        or not _integer_matches(trace.get("unprocessedCount"), 0)
        or not _integer_matches(expected_trace_count, expected_count)
    ):
        issues.append("advertised_trace_not_fully_extracted")
    trace_names: set[str] = set()
    for item in trace_records:
        if not isinstance(item, dict):
            issues.append("trace_record_invalid")
            continue
        extraction = item.get("extraction")
        destination = extraction.get("destination") if isinstance(extraction, dict) else None
        trace_path = _evidence_file(output, destination)
        expected_hash = item.get("sha256")
        if (
            not isinstance(item.get("file"), str)
            or item["file"] in trace_names
            or not isinstance(expected_hash, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_hash) is None
            or not isinstance(item.get("bytes"), int)
            or isinstance(item.get("bytes"), bool)
            or not isinstance(extraction, dict)
            or not _integer_matches(extraction.get("exitCode"), 0)
            or trace_path is None
            or not trace_path.is_file()
        ):
            issues.append("trace_evidence_missing_or_invalid")
            continue
        trace_names.add(item["file"])
        if trace_path.name != item["file"] or trace_path.stat().st_size != item["bytes"]:
            issues.append("trace_metadata_mismatch")
        if sha256(trace_path) != expected_hash:
            issues.append("trace_hash_mismatch")

    logcat_path = output / "logcat-evidence.json"
    activity_path = output / "activity-evidence.json"
    fixture_timing_path = output / "fixture-phase-timings.json"
    process_snapshot_path = output / "process-snapshot-evidence.json"
    logcat = _load_json_object(
        logcat_path,
        issues,
        "logcat_evidence_missing",
        "logcat_evidence_invalid",
        "logcat_evidence_oversized",
    )
    activity = _load_json_object(
        activity_path,
        issues,
        "activity_evidence_missing",
        "activity_evidence_invalid",
        "activity_evidence_oversized",
    )
    timings = _load_json_object(
        fixture_timing_path,
        issues,
        "fixture_phase_evidence_missing",
        "fixture_phase_evidence_invalid",
        "fixture_phase_evidence_oversized",
    )
    process_snapshots = _load_json_object(
        process_snapshot_path,
        issues,
        "process_snapshot_evidence_missing",
        "process_snapshot_evidence_invalid",
        "process_snapshot_evidence_oversized",
    )

    capture_reasons = logcat.get("reasonCodes")
    diagnostic_text_truncated = logcat.get("diagnosticTextTruncated") is True
    sole_tail_truncation = (
        logcat.get("status") == "incomplete"
        and logcat.get("complete") is False
        and diagnostic_text_truncated
        and capture_reasons == ["diagnostic_text_truncated"]
    )
    if logcat.get("status") == "complete":
        if logcat.get("complete") is not True or diagnostic_text_truncated or capture_reasons != []:
            issues.append("logcat_completion_metadata_inconsistent")
    elif not sole_tail_truncation:
        issues.append("logcat_capture_incomplete")
    if logcat.get("available") is not True:
        issues.append("logcat_evidence_unavailable")
    if logcat.get("captureMode") != "continuous_invocation_stream":
        issues.append("logcat_capture_mode_unexpected")
    if logcat.get("stoppedByHarness") is not True:
        issues.append("logcat_capture_interrupted")
    if (
        logcat.get("fixtureEventCaptureStatus") != "complete"
        or not _integer_matches(logcat.get("fixtureEventDroppedCount"), 0)
        or logcat.get("fixtureEventReasonCodes") != []
    ):
        issues.append("fixture_event_capture_incomplete")
    if (
        not _integer_matches(logcat.get("unparseableEntryCount"), 0)
        or not _integer_matches(logcat.get("unresolvedPidReuseCount"), 0)
        or logcat.get("processSnapshotStatus") != "complete"
        or logcat.get("processSnapshotReasonCodes") != []
        or logcat.get("postRunProcessSnapshotStatus") != "complete"
        or logcat.get("postRunProcessSnapshotReasonCodes") != []
    ):
        issues.append("logcat_mandatory_evidence_incomplete")
    if (
        not isinstance(logcat.get("timestampedEntryCount"), int)
        or isinstance(logcat.get("timestampedEntryCount"), bool)
        or logcat.get("timestampedEntryCount", 0) <= 0
        or not _non_negative_integer(logcat.get("excludedBeforeInvocationCount"))
        or not _non_negative_integer(logcat.get("initialTargetProcessCount"))
        or not _non_negative_integer(logcat.get("targetEntryCount"))
        or logcat.get("targetEntryCount", 0) > logcat.get("timestampedEntryCount", 0)
    ):
        issues.append("logcat_timestamp_or_process_identity_invalid")

    if (
        activity.get("status") != "complete"
        or activity.get("available") is not True
        or activity.get("complete") is not True
        or not _integer_matches(activity.get("exitCode"), 0)
        or activity.get("reasonCodes") != []
    ):
        issues.append("activity_evidence_incomplete")

    fixture_event_path = _evidence_file(output, "fixture-events.jsonl")
    fixture_event_text = ""
    fixture_event_line_count = 0
    if fixture_event_path is None:
        issues.append("fixture_event_path_invalid")
    elif not fixture_event_path.is_file():
        issues.append("fixture_event_evidence_missing")
    else:
        try:
            fixture_bytes = evidence_limits.read_bounded_bytes(
                fixture_event_path,
                measurement_smoke.MAX_FIXTURE_EVENT_BYTES,
                "fixture event JSONL",
            )
            fixture_event_text = fixture_bytes.decode("utf-8")
            fixture_lines = fixture_event_text.splitlines()
            fixture_event_line_count = sum(bool(line.strip()) for line in fixture_lines)
            if len(fixture_lines) > measurement_smoke.MAX_FIXTURE_EVENT_COUNT:
                issues.append("fixture_event_count_limit_exceeded")
        except evidence_limits.EvidenceLimitError:
            issues.append("fixture_event_byte_limit_exceeded")
        except (OSError, UnicodeError):
            issues.append("fixture_event_evidence_invalid")
    derived_timings = measurement_smoke.fixture_phase_timing_evidence(
        fixture_event_text,
        require_setup_diagnostics=row.get("requiredFixtureDiagnosticVersion") == 1,
    )
    fixture_capture = timings.get("fixtureEventCapture")
    if not isinstance(fixture_capture, dict):
        fixture_capture = {}
    derived_timings["fixtureEventCapture"] = fixture_capture
    if (
        timings.get("status") != "complete"
        or timings.get("available") is not True
        or timings.get("complete") is not True
        or not isinstance(timings.get("completedPhases"), list)
        or not timings.get("completedPhases")
        or not isinstance(timings.get("completedSetups"), list)
        or not timings.get("completedSetups")
        or timings.get("failureEvents") != []
        or not _integer_matches(timings.get("eventCount"), fixture_event_line_count)
        or derived_timings != timings
        or fixture_capture.get("status") != "complete"
        or not _integer_matches(fixture_capture.get("eventCount"), fixture_event_line_count)
        or not _integer_matches(fixture_capture.get("droppedEventCount"), 0)
        or fixture_capture.get("reasonCodes") != []
        or not _integer_matches(logcat.get("fixtureEventCount"), fixture_event_line_count)
    ):
        issues.append("fixture_phase_evidence_incomplete")

    for key in ("atInvocationBoundary", "afterInstrumentation"):
        snapshot = process_snapshots.get(key)
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("available") is not True
            or snapshot.get("complete") is not True
            or snapshot.get("status") != "complete"
            or snapshot.get("reasonCodes") != []
        ):
            issues.append("process_snapshot_incomplete")
            break
    boundary = process_snapshots.get("atInvocationBoundary", {})
    after_instrumentation = process_snapshots.get("afterInstrumentation", {})
    if not isinstance(boundary, dict):
        boundary = {}
    if not isinstance(after_instrumentation, dict):
        after_instrumentation = {}
    boundary_matches = (
        boundary.get("matchedProcessCount")
    )
    boundary_total = boundary.get("processCount")
    after_total = after_instrumentation.get("processCount")
    if (
        not _non_negative_integer(boundary_matches)
        or not _non_negative_integer(boundary_total)
        or not _non_negative_integer(after_total)
            or boundary_matches > boundary_total
            or boundary_matches > 1
        or not _integer_matches(boundary_matches, logcat.get("initialTargetProcessCount"))
        or not _integer_matches(
            boundary_matches, command_data.get("initialTargetProcessCount")
        )
        or logcat.get("targetEntryCount", 0) <= 0
        or command_data.get("processSnapshotStatus") != "complete"
        or logcat.get("processSnapshotStatus") != boundary.get("status")
        or logcat.get("postRunProcessSnapshotStatus")
        != after_instrumentation.get("status")
    ):
        issues.append("process_snapshot_identity_ambiguous")

    diagnostics = result.get("diagnosticCapture", {})
    if not isinstance(diagnostics, dict):
        diagnostics = {}
    if (
        diagnostics.get("logcatEvidenceStatus") != logcat.get("status")
        or diagnostics.get("logcatEvidenceComplete") != logcat.get("complete")
        or diagnostics.get("logcatEvidenceReasonCodes") != capture_reasons
        or diagnostics.get("logcatEntriesUnparseable") != logcat.get("unparseableEntryCount")
        or diagnostics.get("logcatEntriesExcludedBeforeInvocation")
        != logcat.get("excludedBeforeInvocationCount")
        or diagnostics.get("fixturePhaseTimings") != timings
        or diagnostics.get("fixturePhaseTimingStatus") != timings.get("status")
        or diagnostics.get("activityEvidenceStatus") != activity.get("status")
        or diagnostics.get("activityEvidenceComplete") != activity.get("complete")
    ):
        issues.append("diagnostic_summary_mismatch")
    crash_buffer_start = command_data.get("crashBufferStartEpochMs")
    for name, tag, prefix in (
        ("app-crash.txt", "data_app_crash", "crash"),
        ("app-anr.txt", "data_app_anr", "anr"),
    ):
        evidence = _load_json_object(
            output / name,
            issues,
            "crash_or_anr_output_missing",
            "crash_or_anr_output_invalid",
            "crash_or_anr_output_oversized",
        )
        if replay_legacy_crash_evidence and evidence.get("schema") is None:
            clear = (
                evidence.get("tag") == tag
                and evidence.get("querySucceeded") is True
                and _integer_matches(evidence.get("exitCode"), 0)
                and _integer_matches(evidence.get("entryCount"), 0)
                and evidence.get("entries") == []
            )
        else:
            clear = (
                evidence.get("schema") == "observer-invocation-dropbox-v1"
                and evidence.get("tag") == tag
                and evidence.get("status") == "clear"
                and isinstance(evidence.get("start"), dict)
                and _integer_matches(evidence["start"].get("epochMs"), crash_buffer_start)
                and measurement_smoke.dropbox_disposition(
                    evidence.get("baseline"), evidence.get("collection"),
                    evidence.get("start"), evidence.get("end"),
                ) == "clear"
            )
        if (
            not clear or diagnostics.get(prefix + "QuerySucceeded") is not True
            or diagnostics.get(prefix + "EntryFound") is not False
        ):
            if "crash_or_anr_evidence_failed" not in issues:
                issues.append("crash_or_anr_evidence_failed")
    critical_path = output / "crash-logcat-evidence.json"
    if not replay_legacy_crash_evidence or critical_path.exists():
        critical = _load_json_object(
            critical_path,
            issues,
            "crash_logcat_missing",
            "crash_logcat_invalid",
            "crash_logcat_oversized",
        )
        start = critical.get("startMonotonicSeconds")
        end = critical.get("endMonotonicSeconds")
        after_instrument = command_data.get("afterInstrumentationMonotonicSeconds")
        duration = command_data.get("instrumentationDurationSeconds")
        valid_window = (
            all(isinstance(value, str) and re.fullmatch(r"\d+\.\d+", value)
                for value in (start, end, after_instrument))
            and type(duration) in (int, float) and 0 <= duration < 36 * 3600
            and start is not None and end is not None and after_instrument is not None
            and Decimal(start) <= Decimal(after_instrument) <= Decimal(end)
            and Decimal(end) - Decimal(start) >= Decimal(str(duration))
        )
        buffers = critical.get("buffers")
        counts = command_data.get("crashBufferCountsAtStart")
        expected_buffers = {"events", "crash"}
        buffers_clear = (
            isinstance(buffers, dict) and set(buffers) == expected_buffers
            and isinstance(counts, dict) and set(counts) == expected_buffers
        )
        if buffers_clear and valid_window:
            for name, record in buffers.items():
                if not isinstance(record, dict):
                    buffers_clear = False
                    break
                oldest = record.get("oldestEpochMs")
                retained = record.get("retainedEntryCount")
                reaches_start = (
                    _non_negative_integer(oldest) and _non_negative_integer(crash_buffer_start)
                    and oldest < crash_buffer_start and _non_negative_integer(retained)
                    and retained > 0
                )
                count_before = record.get("countAtStart")
                count_after = record.get("countAfterDump")
                observed = record.get("invocationEntryCount")
                counts_match = (
                    all(_non_negative_integer(value) for value in (count_before, count_after, observed))
                    and _integer_matches(counts.get(name), count_before)
                    and observed <= retained and count_after - count_before == observed
                ) if _non_negative_integer(retained) else False
                buffers_clear = buffers_clear and (
                    record.get("complete") is True and reaches_start and counts_match
                    and _integer_matches(record.get("binaryRecordCount"), retained)
                    and _integer_matches(record.get("exitCode"), 0)
                    and _integer_matches(record.get("currentTargetCount"), 0)
                )
        if (
            not valid_window
            or not buffers_clear
            or start != command_data.get("logcatStartMonotonicSeconds")
            or critical.get("complete") is not True
            or not _integer_matches(critical.get("droppedCount"), 0)
            or critical.get("events") != []
            or critical.get("startMonotonicSeconds") != logcat.get("startMonotonicSeconds")
            or diagnostics.get("crashLogcatEvidence") != critical
        ):
            issues.append("crash_logcat_evidence_failed")

    files, serial_hits, file_scan_issues, files_complete, evidence_file_count, evidence_tree_bytes = (
        _bounded_evidence_inventory(output, serial)
    )
    issues.extend(file_scan_issues)
    host_log = _evidence_file(repo, host_record.get("host_output_path"))
    if host_log is None:
        issues.append("host_output_path_invalid")
    else:
        try:
            host_digest, _, host_matches = evidence_limits.sha256_and_matches(
                host_log,
                {"private_serial": serial.encode("utf-8")} if serial else {},
                max_bytes=evidence_limits.MAX_EVIDENCE_FILE_BYTES,
                deadline=time.monotonic() + evidence_limits.MAX_EVIDENCE_SCAN_SECONDS,
            )
            if "private_serial" in host_matches:
                serial_hits.append("host_output")
            expected_host_digest = host_record.get("host_output_sha256")
            if (
                not isinstance(expected_host_digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", expected_host_digest) is None
            ):
                issues.append("host_output_hash_missing_or_invalid")
            elif expected_host_digest != host_digest:
                issues.append("host_output_hash_mismatch")
        except evidence_limits.EvidenceScanDeadlineError:
            issues.append("host_output_scan_deadline_exceeded")
        except evidence_limits.EvidenceLimitError:
            issues.append("host_output_byte_limit_exceeded")
        except OSError:
            issues.append("host_output_unreadable")
    if serial_hits:
        issues.append("private_device_serial_in_evidence")
    return {
        "result": "PASS" if not issues else "FAIL",
        "issues": issues,
        "candidate_source_fingerprint": host_record.get("candidate_source_fingerprint"),
        "profile": row["profile"],
        "method": row["method"],
        "phase": row.get("phase"),
        "expected_samples": expected_count,
        "actual_samples": len(all_samples),
        "sample_mode": mode,
        "operation_counts": dict(Counter(sample.get("operation") for sample in object_samples)),
        "ordinary_operation_comparison": ordinary_comparison,
        "native_outcome_counts": dict(Counter(
            sample.get("nativeOutcome", {}).get("kind")
            for sample in object_samples
            if isinstance(sample.get("nativeOutcome"), dict)
        )),
        "distinct_process_instances": len(set(valid_process_ids)),
        "distinct_fixture_manifests": len(manifest_hashes),
        "typed_failure_codes": dict(Counter(
            sample.get("nativeOutcome", {}).get("failureCode")
            for sample in object_samples
            if isinstance(sample.get("nativeOutcome"), dict)
            and sample.get("nativeOutcome", {}).get("kind") == "typed_failure"
        )),
        "raw_sample_files": raw_files,
        "perfetto_advertised_count": trace.get("advertisedCount"),
        "perfetto_extracted_count": trace.get("pulledCount"),
        "fixture_event_count": logcat.get("fixtureEventCount"),
        "excluded_pre_invocation_log_entries": logcat.get("excludedBeforeInvocationCount"),
        "fixture_phase_count": len(timings.get("completedPhases", [])),
        "logcat_status": logcat.get("status"),
        "logcat_reason_codes": capture_reasons,
        "diagnostic_text_truncated": diagnostic_text_truncated,
        "diagnostic_text_complete": logcat.get("status") == "complete",
        "evidence_files_complete": files_complete,
        "evidence_file_count": evidence_file_count,
        "evidence_tree_bytes": evidence_tree_bytes,
        "process_snapshot_identity_count": boundary.get("matchedProcessCount")
        if isinstance(boundary, dict)
        else None,
        "file_manifest": files,
    }


def verify_preserved_invocation(
    repo: Path,
    row: dict,
    output: Path,
    host_record: dict,
    serial: str,
    recorded_validation: object,
    *,
    expected_candidate_fingerprint: str | None = None,
) -> dict:
    """Replay admitted evidence against the candidate pinned by its session plan."""
    if not isinstance(recorded_validation, dict):
        raise ValueError("preserved invocation evidence record is missing")

    replayed = validate_invocation(
        repo, row, output, host_record, serial,
        expected_candidate_fingerprint=expected_candidate_fingerprint,
        replay_legacy_crash_evidence=row.get("phase") == "pilot",
    )
    if replayed.get("result") != "PASS" or replayed.get("issues") != []:
        raise ValueError("preserved invocation evidence no longer passes validation")
    required_fields = {"result", "issues", "actual_samples", "expected_samples", "file_manifest"}
    if not required_fields.issubset(recorded_validation):
        raise ValueError("preserved invocation validation is incomplete")
    shared_fields = recorded_validation.keys() & replayed.keys()
    if any(recorded_validation[key] != replayed[key] for key in shared_fields):
        raise ValueError("preserved invocation evidence changed after admission")
    return replayed
