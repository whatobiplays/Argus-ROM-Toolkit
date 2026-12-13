"""Regression tests for bounded Android Release signing diagnostics."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from scripts.android_qualification import release_signing_diagnostics as diagnostics


ROOT = Path(__file__).resolve().parents[2]
ANDROID_WORKING_DIRECTORY = ROOT / "flutter" / "android"
CLASSIFIER = ROOT / "scripts" / "android_qualification" / "release_signing_diagnostics.py"
HELPER_FROM_ANDROID = "../../scripts/check_android_release_signing_result.sh"
INPUT_LIMIT = 256 * 1024
OUTPUT_LIMIT = 1024
COMPLETE_BASE = 0
TRUNCATED_BASE = 32
UNAVAILABLE_BASE = 64
FIELDS = (
    "ARGUS_RELEASE_KEYSTORE",
    "ARGUS_RELEASE_STORE_PASSWORD",
    "ARGUS_RELEASE_KEY_ALIAS",
    "ARGUS_RELEASE_KEY_PASSWORD",
)
MAVEN_URL = "https://repo.maven.apache.org/maven2/org/example/library/1.2/library-1.2.pom"
MAVEN_REPO1_URL = MAVEN_URL.replace("repo.maven.apache.org", "repo1.maven.org")
PLUGIN_RESOURCE_URL = (
    "https://plugins.gradle.org/m2/org/jetbrains/kotlin/kotlin-stdlib/"
    "2.2.0/kotlin-stdlib-2.2.0.pom"
)
NESTED_MAVEN_URL = (
    "https://repo.maven.apache.org/maven2/org/jetbrains/kotlin/kotlin-stdlib/"
    "2.2.0/kotlin-stdlib-2.2.0.pom"
)
SECRET_SENTINEL = "synthetic-sensitive-value-7f92c1"
RESOLVER_429 = f"""> Could not resolve all files for configuration ':app:classpath'.
  > Could not resolve org.example:library:1.2.
    > Could not get resource '{MAVEN_URL}'.
      > Could not GET '{MAVEN_URL}'. Received status code 429 from server: Too Many Requests
"""
NESTED_RESOLVER_429 = f"""> Could not resolve org.jetbrains.kotlin:kotlin-stdlib:2.2.0.
        Required by:
            buildscript of project ':gradle'
         > Could not resolve org.jetbrains.kotlin:kotlin-stdlib:2.2.0.
            > Could not get resource '{PLUGIN_RESOURCE_URL}'.
               > Could not GET '{NESTED_MAVEN_URL}'. Received status code 429 from server: Too Many Requests
"""
SIGNING_GUARD = "> Release signing configuration is incomplete:"
SCHEMA = "argus.release-signing-diagnostic.v1"
REPORT_KEYS = frozenset({
    "assertion_outcome",
    "diagnostic_state",
    "evidence_class",
    "evidence_subtypes",
    "gradle_exit_status",
    "missing_field",
    "schema",
})
ASSERTION_OUTCOMES = frozenset({"unexpected_success", "missing_field"})
DIAGNOSTIC_STATES = frozenset({"classified", "fallback"})
EVIDENCE_CLASSES = frozenset({
    "maven_central_resolution_observed",
    "release_signing_guard_observed",
    "mixed",
    "unknown",
    "truncated",
    "unavailable",
})
SUBTYPE_ORDER = (
    "http_429",
    "http_5xx",
    "timeout",
    "connection_reset",
)
EXPECTED_CLASSIFIED_MAVEN_JSON = (
    b'{"assertion_outcome":"missing_field","diagnostic_state":"classified",'
    b'"evidence_class":"maven_central_resolution_observed",'
    b'"evidence_subtypes":["http_429"],"gradle_exit_status":23,'
    b'"missing_field":"ARGUS_RELEASE_KEYSTORE",'
    b'"schema":"argus.release-signing-diagnostic.v1"}\n'
)
EXPECTED_SUPERVISOR_FALLBACK_JSON = (
    b'{"assertion_outcome":"missing_field","diagnostic_state":"fallback",'
    b'"evidence_class":"unavailable","evidence_subtypes":[],'
    b'"gradle_exit_status":4,"missing_field":"ARGUS_RELEASE_KEYSTORE",'
    b'"schema":"argus.release-signing-diagnostic.v1"}\n'
)
EXPECTED_CLEANUP_FALLBACK_JSON = (
    b'{"assertion_outcome":"missing_field","diagnostic_state":"fallback",'
    b'"evidence_class":"unavailable","evidence_subtypes":[],'
    b'"gradle_exit_status":5,"missing_field":"ARGUS_RELEASE_STORE_PASSWORD",'
    b'"schema":"argus.release-signing-diagnostic.v1"}\n'
)
EXPECTED_HELPER_FALLBACK_JSON = (
    b'{"assertion_outcome":"missing_field","diagnostic_state":"fallback",'
    b'"evidence_class":"unavailable","evidence_subtypes":[],'
    b'"gradle_exit_status":1,'
    b'"missing_field":"ARGUS_RELEASE_STORE_PASSWORD",'
    b'"schema":"argus.release-signing-diagnostic.v1"}\n'
)
EXPECTED_HELPER_EMPTY_LOG_FALLBACK_JSON = (
    b'{"assertion_outcome":"missing_field","diagnostic_state":"fallback",'
    b'"evidence_class":"unavailable","evidence_subtypes":[],'
    b'"gradle_exit_status":1,"missing_field":"ARGUS_RELEASE_KEYSTORE",'
    b'"schema":"argus.release-signing-diagnostic.v1"}\n'
)


def _create_log(directory: str, content: bytes) -> Path:
    path = Path(directory) / "release-signing.log"
    path.write_bytes(content)
    path.chmod(0o600)
    return path


def _classify(path: Path, capture_code: int = COMPLETE_BASE) -> dict[str, object]:
    result = subprocess.run(
        [sys.executable, str(CLASSIFIER), "classify", str(path), str(capture_code)],
        capture_output=True,
        check=False,
        timeout=10,
    )
    if result.returncode != 0:
        raise AssertionError(f"classifier exited with status {result.returncode}")
    return json.loads(result.stdout)


def _run_helper(
    gradle_status: str,
    log_path: Path,
    helper: str | Path = HELPER_FROM_ANDROID,
    environment: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["bash", str(helper), gradle_status, str(log_path)],
        cwd=ANDROID_WORKING_DIRECTORY,
        env=environment,
        capture_output=True,
        check=False,
        timeout=12,
    )


def _validate_report(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != REPORT_KEYS:
        raise AssertionError("diagnostic output did not match the approved schema")
    if value["schema"] != SCHEMA:
        raise AssertionError("diagnostic output had an invalid schema identifier")
    assertion_outcome = value["assertion_outcome"]
    if not isinstance(assertion_outcome, str) or assertion_outcome not in ASSERTION_OUTCOMES:
        raise AssertionError("diagnostic output had an invalid assertion outcome")
    diagnostic_state = value["diagnostic_state"]
    if not isinstance(diagnostic_state, str) or diagnostic_state not in DIAGNOSTIC_STATES:
        raise AssertionError("diagnostic output had an invalid state")
    evidence_class = value["evidence_class"]
    if not isinstance(evidence_class, str) or evidence_class not in EVIDENCE_CLASSES:
        raise AssertionError("diagnostic output had an invalid evidence class")
    gradle_status = value["gradle_exit_status"]
    if type(gradle_status) is not int or not 0 <= gradle_status <= 255:
        raise AssertionError("diagnostic output had an invalid Gradle status")
    missing_field = value["missing_field"]
    if missing_field is not None and (
        not isinstance(missing_field, str) or missing_field not in FIELDS
    ):
        raise AssertionError("diagnostic output had an invalid missing field")
    if assertion_outcome == "unexpected_success":
        if gradle_status != 0 or missing_field is not None:
            raise AssertionError("unexpected success did not match the gate fields")
    elif assertion_outcome == "missing_field":
        if gradle_status == 0 or missing_field is None:
            raise AssertionError("missing field did not match the gate fields")
    subtypes = value["evidence_subtypes"]
    if not isinstance(subtypes, list) or any(
        not isinstance(item, str) or item not in SUBTYPE_ORDER for item in subtypes
    ):
        raise AssertionError("diagnostic output had an invalid subtype")
    if len(set(subtypes)) != len(subtypes):
        raise AssertionError("diagnostic output repeated a subtype")
    if subtypes != [item for item in SUBTYPE_ORDER if item in subtypes]:
        raise AssertionError("diagnostic subtypes were not in the approved order")
    if evidence_class == "release_signing_guard_observed" and subtypes:
        raise AssertionError("signing-only evidence must not add a subtype")
    if evidence_class in {"maven_central_resolution_observed", "mixed"} and not subtypes:
        raise AssertionError("Maven evidence did not identify a supported subtype")
    if evidence_class in {"unknown", "truncated", "unavailable"} and subtypes:
        raise AssertionError("unclassified evidence contained a subtype")
    if diagnostic_state == "fallback" and (evidence_class != "unavailable" or subtypes):
        raise AssertionError("fallback output contained classified evidence")
    return value


def _report(result: subprocess.CompletedProcess[bytes]) -> dict[str, object]:
    lines = result.stdout.splitlines()
    if len(lines) != 1:
        raise AssertionError(f"expected one diagnostic JSON line, got {len(lines)}")
    if len(lines[0]) > OUTPUT_LIMIT:
        raise AssertionError("diagnostic output exceeded its byte limit")
    return _validate_report(json.loads(lines[0]))


def _report_line(line: str) -> dict[str, object]:
    lines = line.splitlines()
    if len(lines) != 1:
        raise AssertionError(f"expected one diagnostic JSON line, got {len(lines)}")
    if len(lines[0].encode("utf-8")) > OUTPUT_LIMIT:
        raise AssertionError("diagnostic output exceeded its byte limit")
    return _validate_report(json.loads(lines[0]))


class ClassifierTests(unittest.TestCase):
    def test_historical_multiline_maven_429_is_classified(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, RESOLVER_429.encode())
            self.assertEqual(
                _classify(path),
                {
                    "classification": "maven_central_resolution_observed",
                    "subtypes": ["http_429"],
                },
            )

    def test_observed_nested_plugin_resource_and_maven_request_are_classified(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, NESTED_RESOLVER_429.encode())
            self.assertEqual(
                _classify(path),
                {
                    "classification": "maven_central_resolution_observed",
                    "subtypes": ["http_429"],
                },
            )

    def test_nested_request_rejects_unrecognized_boundary_between_dependency_and_resource(self) -> None:
        fixture = f"""        > Could not resolve org.jetbrains.kotlin:kotlin-stdlib:2.2.0.
            Required by:
                buildscript of project ':gradle'
    > Unrecognized resolver section.
            > Could not get resource '{PLUGIN_RESOURCE_URL}'.
               > Could not GET '{NESTED_MAVEN_URL}'. Received status code 429 from server: Too Many Requests
"""
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {"classification": "unknown", "subtypes": []},
            )

    def test_nested_request_rejects_unrecognized_boundary_between_resource_and_request(self) -> None:
        fixture = f"""    > Could not resolve org.jetbrains.kotlin:kotlin-stdlib:2.2.0.
        > Could not get resource '{PLUGIN_RESOURCE_URL}'.
      > Unrecognized resolver section.
            > Could not GET '{NESTED_MAVEN_URL}'. Received status code 429 from server: Too Many Requests
"""
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {"classification": "unknown", "subtypes": []},
            )

    def test_nested_request_rejects_heading_between_dependency_and_resource(self) -> None:
        fixture = f"""        > Could not resolve org.jetbrains.kotlin:kotlin-stdlib:2.2.0.
            Required by:
                buildscript of project ':gradle'
    Resolution details:
        > Could not get resource '{PLUGIN_RESOURCE_URL}'.
               > Could not GET '{NESTED_MAVEN_URL}'. Received status code 429 from server: Too Many Requests
"""
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {"classification": "unknown", "subtypes": []},
            )

    def test_nested_request_rejects_heading_between_resource_and_request(self) -> None:
        fixture = f"""    > Could not resolve org.jetbrains.kotlin:kotlin-stdlib:2.2.0.
        > Could not get resource '{PLUGIN_RESOURCE_URL}'.
    Repository fallback:
               > Could not GET '{NESTED_MAVEN_URL}'. Received status code 429 from server: Too Many Requests
"""
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {"classification": "unknown", "subtypes": []},
            )

    def test_nested_maven_request_rejects_mismatched_artifact(self) -> None:
        request_url = NESTED_MAVEN_URL.replace(
            "kotlin-stdlib/2.2.0/kotlin-stdlib-2.2.0.pom",
            "kotlin-gradle-plugin/2.2.20/kotlin-gradle-plugin-2.2.20.pom",
        )
        fixture = NESTED_RESOLVER_429.replace(NESTED_MAVEN_URL, request_url)
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {"classification": "unknown", "subtypes": []},
            )

    def test_nested_request_rejects_unrelated_adjacent_status(self) -> None:
        fixture = NESTED_RESOLVER_429.replace(
            " Received status code 429 from server: Too Many Requests",
            ".\n> Received status code 429 from server: Too Many Requests",
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {"classification": "unknown", "subtypes": []},
            )

    def test_nested_request_ignores_failure_after_unrelated_section_boundary(self) -> None:
        fixture = NESTED_RESOLVER_429.replace(
            " Received status code 429 from server: Too Many Requests", "."
        )
        fixture += (
            "                > Could not resolve org.example:unrelated:9.9.\n"
            "                  Caused by: java.net.SocketTimeoutException: Read timed out\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {"classification": "unknown", "subtypes": []},
            )

    def test_nested_request_rejects_ambiguous_maven_nesting(self) -> None:
        second_request_url = NESTED_MAVEN_URL.replace(
            "repo.maven.apache.org", "repo1.maven.org"
        )
        fixture = NESTED_RESOLVER_429.replace(
            " Received status code 429 from server: Too Many Requests",
            ".\n"
            f"               > Could not GET '{second_request_url}'. "
            "Received status code 503 from server",
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {"classification": "unknown", "subtypes": []},
            )

    def test_nested_request_rejects_misleading_maven_hostname(self) -> None:
        fixture = NESTED_RESOLVER_429.replace(
            "repo.maven.apache.org", "repo.maven.apache.org.evil.invalid"
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {"classification": "unknown", "subtypes": []},
            )

    def test_nested_http_status_on_following_line_is_bound_to_request(self) -> None:
        fixture = RESOLVER_429.replace(
            f"> Could not GET '{MAVEN_URL}'. Received status code 429 from server: Too Many Requests",
            f"> Could not GET '{MAVEN_URL}'.\n        > Received status code 429 from server: Too Many Requests",
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {
                    "classification": "maven_central_resolution_observed",
                    "subtypes": ["http_429"],
                },
            )

    def test_supported_http_5xx_timeout_and_reset_are_distinguished(self) -> None:
        fixtures = (
            (
                f"""> Could not resolve org.example:library:1.2.
  > Could not get resource '{MAVEN_URL}'.
    > Could not GET '{MAVEN_URL}'. Received status code 503 from server.
""",
                "http_5xx",
            ),
            (
                f"""> Could not resolve org.example:library:1.2.
  > Could not get resource '{MAVEN_URL}'.
    > Could not GET '{MAVEN_URL}'.
      Caused by: java.net.SocketTimeoutException: Read timed out
""",
                "timeout",
            ),
            (
                f"""> Could not resolve org.example:library:1.2.
  > Could not get resource '{MAVEN_URL}'.
    > Could not GET '{MAVEN_URL}'.
      Caused by: java.net.SocketException: Connection reset
""",
                "connection_reset",
            ),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for index, (fixture, subtype) in enumerate(fixtures):
                with self.subTest(subtype=subtype):
                    path = Path(temporary) / f"resolver-{index}.log"
                    path.write_text(fixture)
                    path.chmod(0o600)
                    self.assertEqual(
                        _classify(path),
                        {
                            "classification": "maven_central_resolution_observed",
                            "subtypes": [subtype],
                        },
                    )

    def test_multiple_supported_observations_are_preserved(self) -> None:
        fixture = RESOLVER_429 + RESOLVER_429.replace("429", "503")
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {
                    "classification": "maven_central_resolution_observed",
                    "subtypes": ["http_429", "http_5xx"],
                },
            )

    def test_maven_and_signing_guard_evidence_remain_mixed(self) -> None:
        fixture = RESOLVER_429 + f"{SIGNING_GUARD} ARGUS_RELEASE_KEYSTORE\n"
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, fixture.encode())
            self.assertEqual(
                _classify(path),
                {
                    "classification": "mixed",
                    "subtypes": ["http_429"],
                },
            )

    def test_signing_guard_marker_has_no_subtype(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(
                temporary,
                f"{SIGNING_GUARD} ARGUS_RELEASE_KEYSTORE, ARGUS_RELEASE_KEY_ALIAS\n".encode(),
            )
            self.assertEqual(
                _classify(path),
                {
                    "classification": "release_signing_guard_observed",
                    "subtypes": [],
                },
            )

    def test_misleading_hosts_and_unrelated_adjacent_records_are_unknown(self) -> None:
        fixtures = (
            RESOLVER_429.replace("repo.maven.apache.org", "repo.maven.apache.org.evil.invalid"),
            RESOLVER_429.replace("repo.maven.apache.org", "repo1.maven.org.evil.invalid"),
            f"""> Could not resolve org.example:first:1.0.
> Could not get resource '{MAVEN_URL}'.
> Could not GET '{MAVEN_URL}'.
> Could not resolve org.example:second:1.0.
> Received status code 429 from server: Too Many Requests
""",
            f"""> Could not resolve org.example:library:1.2.
  > Could not get resource '{MAVEN_URL}'.
    > Could not GET '{MAVEN_URL}'.
> Received status code 429 from server: Too Many Requests
""",
            f"""> Could not resolve org.example:library:1.2.
  > Could not get resource '{MAVEN_URL}'.
    > Could not GET '{MAVEN_URL}'.
    > Received status code 429 from server: Too Many Requests
""",
            "HTTP 429\nRead timed out\nConnection reset by peer\n",
            RESOLVER_429.replace("status code 429", "status code 418"),
        )
        with tempfile.TemporaryDirectory() as temporary:
            for index, fixture in enumerate(fixtures):
                with self.subTest(index=index):
                    path = Path(temporary) / f"unknown-{index}.log"
                    path.write_text(fixture)
                    path.chmod(0o600)
                    self.assertEqual(
                        _classify(path),
                        {"classification": "unknown", "subtypes": []},
                    )

    def test_empty_input_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, b"")
            self.assertEqual(
                _classify(path),
                {"classification": "unavailable", "subtypes": []},
            )

    def test_unavailable_and_truncated_inputs_have_no_cause_subtypes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "missing.log"
            self.assertEqual(
                _classify(missing),
                {"classification": "unavailable", "subtypes": []},
            )
            path = _create_log(temporary, RESOLVER_429.encode())
            self.assertEqual(
                _classify(path, TRUNCATED_BASE),
                {"classification": "truncated", "subtypes": []},
            )
            path.write_bytes(RESOLVER_429.encode() + b"x" * INPUT_LIMIT)
            self.assertEqual(
                _classify(path),
                {"classification": "truncated", "subtypes": []},
            )

    def test_malicious_log_content_never_enters_classifier_output(self) -> None:
        payload = (
            RESOLVER_429
            + f"\n{SECRET_SENTINEL}\n::warning::injected\n"
            + "{\"classification\":\"maven_central_resolution_observed\"}\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            path = _create_log(temporary, payload.encode())
            result = subprocess.run(
                [sys.executable, str(CLASSIFIER), "classify", str(path), "0"],
                capture_output=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0)
            self.assertNotIn(SECRET_SENTINEL.encode(), result.stdout)
            self.assertNotIn(b"::warning::", result.stdout)
            self.assertEqual(len(result.stdout.splitlines()), 1)
            self.assertLessEqual(len(result.stdout.rstrip(b"\n")), OUTPUT_LIMIT)


class CaptureTests(unittest.TestCase):
    def test_capture_is_bounded_and_marks_oversized_input(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.log"
            destination = Path(temporary) / "bounded.log"
            source.write_bytes(b"x" * INPUT_LIMIT + (" ".join(FIELDS)).encode())
            result = subprocess.run(
                [sys.executable, str(CLASSIFIER), "capture", str(source), str(destination)],
                capture_output=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, TRUNCATED_BASE)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"")
            self.assertEqual(destination.stat().st_size, INPUT_LIMIT)
            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)

    def test_capture_keeps_exact_limit_complete(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.log"
            destination = Path(temporary) / "bounded.log"
            source.write_bytes(b"x" * INPUT_LIMIT)
            result = subprocess.run(
                [sys.executable, str(CLASSIFIER), "capture", str(source), str(destination)],
                capture_output=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, COMPLETE_BASE)
            self.assertEqual(destination.stat().st_size, INPUT_LIMIT)

    def test_capture_failure_is_silent_and_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            result = subprocess.run(
                [
                    sys.executable,
                    str(CLASSIFIER),
                    "capture",
                    str(Path(temporary) / "missing.log"),
                    str(Path(temporary) / "out.log"),
                ],
                capture_output=True,
                check=False,
                timeout=10,
            )
            self.assertEqual(result.returncode, UNAVAILABLE_BASE)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"")


class SigningResultHelperTests(unittest.TestCase):
    def test_supervisor_rejects_missing_field_outcome_without_a_field(self) -> None:
        with self.assertRaisesRegex(ValueError, "invalid gate result"):
            diagnostics.supervise(
                1,
                "missing_field",
                None,
                "unused.log",
            )

    def test_actual_helper_emits_exact_classified_json_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, NESTED_RESOLVER_429.encode())
            result = _run_helper("23", log)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, EXPECTED_CLASSIFIED_MAVEN_JSON)

    def test_actual_helper_emits_exact_fallback_json_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, b"")
            environment = os.environ.copy()
            environment["RUNNER_TEMP"] = str(
                Path(temporary) / "missing-runner-temp"
            )
            result = _run_helper("1", log, environment=environment)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stdout, EXPECTED_HELPER_EMPTY_LOG_FALLBACK_JSON)

    def test_actual_helper_accepts_full_log_assertions_with_truncated_capture(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, b"x" * INPUT_LIMIT + (" ".join(FIELDS)).encode())
            result = _run_helper("23", log)
            self.assertEqual(result.returncode, 0, result.stderr.decode())
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"")

    def test_actual_helper_reports_truncated_evidence_when_assertion_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, b"x" * (INPUT_LIMIT + 1) + (" ".join(FIELDS[:-1])).encode())
            result = _run_helper("23", log)
            self.assertEqual(result.returncode, 1)
            self.assertIn(
                b"release failure did not identify ARGUS_RELEASE_KEY_PASSWORD",
                result.stderr,
            )
            report = _report(result)
            self.assertEqual(report["gradle_exit_status"], 23)
            self.assertEqual(report["assertion_outcome"], "missing_field")
            self.assertEqual(report["missing_field"], "ARGUS_RELEASE_KEY_PASSWORD")
            self.assertEqual(report["evidence_class"], "truncated")
            self.assertEqual(report["evidence_subtypes"], [])

    def test_actual_helper_preserves_unexpected_success_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, RESOLVER_429.encode())
            result = _run_helper("0", log)
            self.assertEqual(result.returncode, 1)
            self.assertIn(
                b"ordinary packageRelease unexpectedly succeeded without signing values",
                result.stderr,
            )
            report = _report(result)
            self.assertEqual(report["gradle_exit_status"], 0)
            self.assertEqual(report["assertion_outcome"], "unexpected_success")
            self.assertEqual(
                report["evidence_class"],
                "maven_central_resolution_observed",
            )

    def test_actual_helper_recognizes_both_maven_central_hosts_and_empty_input(self) -> None:
        for url in (MAVEN_URL, MAVEN_REPO1_URL):
            with self.subTest(host=url.split("/")[2]):
                with tempfile.TemporaryDirectory() as temporary:
                    fixture = RESOLVER_429.replace(MAVEN_URL, url)
                    log = _create_log(temporary, fixture.encode())
                    result = _run_helper("0", log)
                    self.assertEqual(result.returncode, 1)
                    report = _report(result)
                    self.assertEqual(
                        report["evidence_class"],
                        "maven_central_resolution_observed",
                    )
                    self.assertEqual(report["evidence_subtypes"], ["http_429"])

        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, b"")
            result = _run_helper("0", log)
            self.assertEqual(result.returncode, 1)
            report = _report(result)
            self.assertEqual(report["assertion_outcome"], "unexpected_success")
            self.assertEqual(report["evidence_class"], "unavailable")
            self.assertEqual(report["evidence_subtypes"], [])

    def test_actual_helper_preserves_failure_and_fixed_subtype_order(self) -> None:
        timeout = RESOLVER_429.replace(
            f"> Could not GET '{MAVEN_URL}'. Received status code 429 from server: Too Many Requests",
            f"> Could not GET '{MAVEN_URL}'.\n        Caused by: java.net.SocketTimeoutException: Read timed out",
        )
        reset = RESOLVER_429.replace(
            f"> Could not GET '{MAVEN_URL}'. Received status code 429 from server: Too Many Requests",
            f"> Could not GET '{MAVEN_URL}'.\n        Caused by: java.net.SocketException: Connection reset by peer",
        )
        fixture = (
            RESOLVER_429
            + RESOLVER_429.replace("429", "503")
            + timeout
            + reset
            + f"{SIGNING_GUARD} ARGUS_RELEASE_KEYSTORE\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, fixture.encode())
            result = _run_helper("0", log)
            self.assertEqual(result.returncode, 1)
            report = _report(result)
            self.assertEqual(report["evidence_class"], "mixed")
            self.assertEqual(report["evidence_subtypes"], list(SUBTYPE_ORDER))

    def test_actual_helper_successful_assertion_skips_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, (SIGNING_GUARD + " " + ", ".join(FIELDS) + "\n").encode())
            binary_directory = Path(temporary) / "bin"
            binary_directory.mkdir()
            marker = Path(temporary) / "diagnostics-invoked"
            fake_python = binary_directory / "python3"
            fake_python.write_text(
                "#!/bin/sh\n: > \"$DIAGNOSTIC_MARKER\"\nexit 99\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{binary_directory}:/usr/bin:/bin"
            environment["DIAGNOSTIC_MARKER"] = str(marker)
            result = _run_helper("1", log, environment=environment)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"")
            self.assertFalse(marker.exists())

    def test_actual_helper_preserves_each_missing_field_assertion(self) -> None:
        for missing_index, missing in enumerate(FIELDS):
            with self.subTest(missing=missing):
                included = [field for field in FIELDS if field != missing]
                payload = (
                    SIGNING_GUARD + " " + ", ".join(included) + "\n"
                ).encode()
                with tempfile.TemporaryDirectory() as temporary:
                    log = _create_log(temporary, payload)
                    result = _run_helper("1", log)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(
                        f"release failure did not identify {missing}".encode(),
                        result.stderr,
                    )
                    report = _report(result)
                    self.assertEqual(report["assertion_outcome"], "missing_field")
                    self.assertEqual(report["missing_field"], missing)

    def test_actual_helper_preserves_gate_failure_when_input_is_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = Path(temporary) / "missing.log"
            result = _run_helper("1", log)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b"release failure did not identify ARGUS_RELEASE_KEYSTORE", result.stderr)
            report = _report(result)
            self.assertEqual(report["evidence_class"], "unavailable")

    def test_temporary_capture_failure_uses_fixed_fallback_and_keeps_gate_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, f"{SIGNING_GUARD} ARGUS_RELEASE_KEYSTORE\n".encode())
            environment = os.environ.copy()
            environment["RUNNER_TEMP"] = str(Path(temporary) / "missing-runner-temp")
            result = _run_helper("1", log, environment=environment)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn(str(log).encode(), result.stdout + result.stderr)
            self.assertEqual(result.stdout, EXPECTED_HELPER_FALLBACK_JSON)
            report = _report(result)
            self.assertEqual(report["diagnostic_state"], "fallback")
            self.assertEqual(report["evidence_class"], "unavailable")
            self.assertEqual(report["evidence_subtypes"], [])
            self.assertEqual(report["gradle_exit_status"], 1)

    def test_helper_supervisor_failure_uses_fixed_fallback_and_keeps_gate_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, f"{SIGNING_GUARD} ARGUS_RELEASE_KEYSTORE\n".encode())
            binary_directory = Path(temporary) / "bin"
            binary_directory.mkdir()
            fake_python = binary_directory / "python3"
            fake_python.write_text(
                "#!/bin/sh\nprintf '%s\\n' 'partial-" + SECRET_SENTINEL + "'\n"
                "printf '%s\\n' 'private exception' >&2\nexit 1\n",
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            environment = os.environ.copy()
            environment["PATH"] = f"{binary_directory}:/usr/bin:/bin"
            result = _run_helper("1", log, environment=environment)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn(SECRET_SENTINEL.encode(), result.stdout + result.stderr)
            self.assertNotIn(b"private exception", result.stdout + result.stderr)
            self.assertEqual(result.stdout, EXPECTED_HELPER_FALLBACK_JSON)
            report = _report(result)
            self.assertEqual(report["diagnostic_state"], "fallback")
            self.assertEqual(report["evidence_class"], "unavailable")
            self.assertEqual(report["evidence_subtypes"], [])
            self.assertEqual(report["gradle_exit_status"], 1)

    def test_classifier_output_over_limit_is_replaced_with_fixed_fallback(self) -> None:
        source = "print('sensitive-output-' * 512)\n"
        with tempfile.TemporaryDirectory() as temporary:
            result = self._supervise_with_classifier(source, temporary)
            self.assertEqual(
                result.encode("utf-8"), EXPECTED_SUPERVISOR_FALLBACK_JSON
            )
            self.assertNotIn("sensitive-output", result)
            report = _report_line(result)
            self.assertEqual(report["diagnostic_state"], "fallback")
            self.assertEqual(report["evidence_class"], "unavailable")
            self.assertEqual(report["evidence_subtypes"], [])

    def test_actual_helper_fails_closed_on_invalid_status_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, b"")
            for gradle_status in ("256", "1;echo leak", "-1", "999"):
                with self.subTest(gradle_status=gradle_status):
                    result = _run_helper(gradle_status, log)
                    self.assertEqual(result.returncode, 2)
                    self.assertNotIn(b"leak", result.stdout + result.stderr)
                    self.assertEqual(result.stdout, b"")

    def _supervise_with_classifier(
        self,
        source: str,
        temporary: str,
        log_content: bytes = b"unrecognized failure\n",
    ) -> str:
        classifier = Path(temporary) / "fake_classifier.py"
        classifier.write_text(source, encoding="utf-8")
        log_directory = Path(temporary) / "logs"
        log_directory.mkdir()
        log = _create_log(str(log_directory), log_content)
        return diagnostics.supervise(
            4,
            "missing_field",
            FIELDS[0],
            str(log),
            classifier_path=classifier,
        )

    def test_classifier_failure_uses_fixed_fallback_and_keeps_gate_failure(self) -> None:
        source = "import sys\nprint('partial-' + 'sensitive-data')\nprint('private error', file=sys.stderr)\nsys.exit(7)\n"
        with tempfile.TemporaryDirectory() as temporary:
            result = self._supervise_with_classifier(source, temporary)
            self.assertNotIn("sensitive-data", result)
            self.assertNotIn("private error", result)
            self.assertEqual(
                result.encode("utf-8"), EXPECTED_SUPERVISOR_FALLBACK_JSON
            )
            report = _report_line(result)
            self.assertEqual(report["diagnostic_state"], "fallback")
            self.assertEqual(report["evidence_class"], "unavailable")
            self.assertEqual(report["evidence_subtypes"], [])
            self.assertEqual(report["gradle_exit_status"], 4)
            self.assertEqual(report["assertion_outcome"], "missing_field")

    def test_cleanup_failure_uses_fixed_fallback_and_keeps_gate_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            log = _create_log(temporary, f"{SIGNING_GUARD} ARGUS_RELEASE_KEYSTORE\n".encode())
            attempted_paths: list[str] = []
            real_unlink = os.unlink

            def fail_cleanup(path: str | bytes | os.PathLike[str] | os.PathLike[bytes]) -> None:
                attempted_paths.append(os.fspath(path))
                raise OSError(f"private cleanup error for {path}")

            try:
                with mock.patch.object(diagnostics.os, "unlink", side_effect=fail_cleanup):
                    line = diagnostics.supervise(
                        5, "missing_field", FIELDS[1], str(log)
                    )
            finally:
                for path in attempted_paths:
                    try:
                        real_unlink(path)
                    except FileNotFoundError:
                        pass

            self.assertEqual(len(attempted_paths), 1)
            self.assertEqual(line.encode("utf-8"), EXPECTED_CLEANUP_FALLBACK_JSON)
            self.assertNotIn(str(log), line)
            self.assertNotIn("private cleanup error", line)
            self.assertNotIn(attempted_paths[0], line)
            report = _report_line(line)
            self.assertEqual(report["diagnostic_state"], "fallback")
            self.assertEqual(report["evidence_class"], "unavailable")
            self.assertEqual(report["evidence_subtypes"], [])
            self.assertEqual(report["gradle_exit_status"], 5)
            self.assertEqual(report["assertion_outcome"], "missing_field")
            self.assertEqual(report["missing_field"], FIELDS[1])

    def test_malformed_classifier_output_is_not_forwarded(self) -> None:
        source = (
            f"print('partial {SECRET_SENTINEL}')\n"
            "print('{\"classification\":\"unknown\","
            "\"classification\":\"maven_central_resolution_observed\","
            "\"subtypes\":[]}')\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            result = self._supervise_with_classifier(source, temporary)
            self.assertNotIn(SECRET_SENTINEL, result)
            self.assertEqual(
                result.encode("utf-8"), EXPECTED_SUPERVISOR_FALLBACK_JSON
            )
            report = _report_line(result)
            self.assertEqual(report["diagnostic_state"], "fallback")
            self.assertEqual(report["evidence_class"], "unavailable")
            self.assertEqual(report["evidence_subtypes"], [])

    def test_classifier_cannot_report_mixed_without_signing_evidence(self) -> None:
        source = (
            "print('{\"classification\":\"mixed\","
            "\"subtypes\":[\"http_429\"]}')\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            result = self._supervise_with_classifier(source, temporary)
            self.assertEqual(
                result.encode("utf-8"), EXPECTED_SUPERVISOR_FALLBACK_JSON
            )
            report = _report_line(result)
            self.assertEqual(report["diagnostic_state"], "fallback")
            self.assertEqual(report["evidence_class"], "unavailable")
            self.assertEqual(report["evidence_subtypes"], [])
            self.assertEqual(report["gradle_exit_status"], 4)
            self.assertEqual(report["assertion_outcome"], "missing_field")

    def test_classifier_cannot_hide_signing_evidence_from_maven_result(self) -> None:
        source = (
            "print('{\"classification\":\"maven_central_resolution_observed\","
            "\"subtypes\":[\"http_429\"]}')\n"
        )
        log_content = (RESOLVER_429 + f"{SIGNING_GUARD} ARGUS_RELEASE_KEYSTORE\n").encode()
        with tempfile.TemporaryDirectory() as temporary:
            result = self._supervise_with_classifier(source, temporary, log_content)
            self.assertEqual(
                result.encode("utf-8"), EXPECTED_SUPERVISOR_FALLBACK_JSON
            )
            report = _report_line(result)
            self.assertEqual(report["diagnostic_state"], "fallback")
            self.assertEqual(report["evidence_class"], "unavailable")
            self.assertEqual(report["evidence_subtypes"], [])
            self.assertEqual(report["gradle_exit_status"], 4)

    def test_report_serializer_rejects_mixed_without_signing_evidence(self) -> None:
        with self.assertRaises(ValueError):
            diagnostics._report_line(
                4,
                "missing_field",
                FIELDS[0],
                "mixed",
                ["http_429"],
            )

    def test_classifier_timeout_uses_kill_grace_and_fixed_fallback(self) -> None:
        source = (
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('partial diagnostic', flush=True)\n"
            "while True: time.sleep(0.1)\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            started = time.monotonic()
            result = self._supervise_with_classifier(source, temporary)
            self.assertLess(time.monotonic() - started, 9.0)
            self.assertEqual(
                result.encode("utf-8"), EXPECTED_SUPERVISOR_FALLBACK_JSON
            )
            self.assertNotIn("partial diagnostic", result)
            report = _report_line(result)
            self.assertEqual(report["diagnostic_state"], "fallback")
            self.assertEqual(report["evidence_class"], "unavailable")
            self.assertEqual(report["evidence_subtypes"], [])


if __name__ == "__main__":
    unittest.main()
