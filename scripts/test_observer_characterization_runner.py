import hashlib
import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
RUNNER_PATH = (
    ROOT
    / "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/measurements/"
    / "characterization-20261129T041730Z/run_phase.py"
)
PROVENANCE_PATH = (
    ROOT
    / "docs/qualification/issue-76-slice-a-evidence/diagnosis/"
    / "permission-correction-20261128T221114Z/artifact-provenance.json"
)
HOST_RUNNER_FINGERPRINT = "1be749824af9988f3e82fa9aad9e35ed78028d9fbd2283d5af323a10b4cfdfcd"
APPLICATION_FINGERPRINT = "84420dbef10c0b89ba91897186587cc8e410787d53becbc65ef2be29e9bd7873"
BASELINE = "1823686d39f72b6d5701a7f25bdeed83cdcf727b"
POLICY_PIN = "2026.11.25"
SIGNER_SHA256 = "85b9cb0cc6d2e790abb052a9b3ae9eb5889f331bab39cacba4b5a169a96df28c"
PRIVATE_SERIAL = "test-device-serial-sentinel"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_json(path: Path, value: dict[str, object]) -> str:
    data = (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return digest(data)


class ObserverCharacterizationRunnerGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "observer_characterization_phase_runner_under_test", RUNNER_PATH
        )
        cls.phase = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.phase)
        cls.artifact_fixture = tempfile.TemporaryDirectory(dir=ROOT)
        fixture_root = Path(cls.artifact_fixture.name)
        fixture_bytes = {
            "measurement": b"sanitized measurement artifact fixture\n",
            "instrumentation": b"sanitized instrumentation artifact fixture\n",
        }
        packages = {
            "measurement": "com.argusromtoolkit.argus.observermeasurement",
            "instrumentation": "com.argusromtoolkit.observermeasurement",
        }
        cls.provenance = {
            "candidate_source_fingerprint": APPLICATION_FINGERPRINT,
            "baseline": BASELINE,
            "policy_pin": POLICY_PIN,
            "artifacts": {},
        }
        cls.phase.EXPECTED_ARTIFACTS = {}
        for role, payload in fixture_bytes.items():
            artifact = fixture_root / f"{role}.apk.fixture"
            artifact.write_bytes(payload)
            artifact_hash = digest(payload)
            cls.provenance["artifacts"][role] = {
                "path": artifact.relative_to(ROOT).as_posix(),
                "sha256": artifact_hash,
                "package": packages[role],
            }
            cls.phase.EXPECTED_ARTIFACTS[role] = {
                "sha256": artifact_hash,
                "package": packages[role],
            }

        original_load_json = cls.phase.load_json

        def load_json_with_artifact_fixture(path):
            if Path(path).resolve() == PROVENANCE_PATH.resolve():
                return cls.provenance
            return original_load_json(path)

        cls.phase.load_json = load_json_with_artifact_fixture

    @classmethod
    def tearDownClass(cls):
        cls.artifact_fixture.cleanup()

    def _session(self, *, phase="pilots", invalid_artifact=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        session = Path(temporary.name) / "session"
        private = Path(temporary.name) / "private"
        session.mkdir()
        private.mkdir()
        (session / "run_phase.py").write_bytes(RUNNER_PATH.read_bytes())
        artifacts = self.provenance["artifacts"]
        artifact_checks = {}
        for role, record in artifacts.items():
            path = Path(record["path"])
            if not path.is_absolute():
                path = ROOT / path
            if invalid_artifact and role == "measurement":
                path = Path(temporary.name) / "wrong-measurement.apk"
                path.write_bytes(b"not the approved APK")
            artifact_checks[role] = {
                "actualSha256": record["sha256"],
                "expectedSha256": record["sha256"],
                "matches": True,
                "package": record["package"],
                "path": str(path),
            }

        preflight = {
            "candidate_source_fingerprint": HOST_RUNNER_FINGERPRINT,
            "identity_private": {"serial": PRIVATE_SERIAL},
            "package_states": {
                "ordinary": {
                    "package_id": "com.argusromtoolkit.argus",
                    "pm_path": "",
                    "pm_path_returncode": 1,
                },
                "qualification": {
                    "package_id": "com.argusromtoolkit.argus.qualification",
                    "pm_path": "",
                    "pm_path_returncode": 1,
                },
            },
            "environment_private": {},
        }
        preflight_path = private / "preflight-private.json"
        preflight_hash = write_json(preflight_path, preflight)
        install = {
            "status": "INSTALLED_AND_VERIFIED",
            "preflightSha256": preflight_hash,
            "artifactChecks": artifact_checks,
        }
        install_path = private / "install-and-verification-private.json"
        install_hash = write_json(install_path, install)
        package_baseline = self._package_baseline(preflight_hash, install_hash)
        baseline_path = private / "protected-package-baseline-private.json"
        baseline_hash = write_json(baseline_path, package_baseline)

        base_manifest = {
            "schema": "issue76-characterization-session-v1",
            "hostRunnerSourceFingerprint": HOST_RUNNER_FINGERPRINT,
            "applicationSourceFingerprint": APPLICATION_FINGERPRINT,
            "baseline": BASELINE,
            "policyPin": POLICY_PIN,
            "signerSha256": SIGNER_SHA256,
            "methodOrder": list(self.phase.METHOD_ORDER),
            "preflightRecordSha256": preflight_hash,
            "installRecordSha256": install_hash,
        }
        base_manifest_path = session / "session-manifest.json"
        base_manifest_hash = write_json(base_manifest_path, base_manifest)
        correction_manifest = {
            "schema": "issue76-characterization-session-correction-v1",
            "baseSessionManifestSha256": base_manifest_hash,
            "phaseRunnerSha256": digest(RUNNER_PATH.read_bytes()),
            "hostRunnerSourceFingerprint": HOST_RUNNER_FINGERPRINT,
            "applicationSourceFingerprint": APPLICATION_FINGERPRINT,
            "baseline": BASELINE,
            "policyPin": POLICY_PIN,
            "signerSha256": SIGNER_SHA256,
            "methodOrder": list(self.phase.METHOD_ORDER),
            "preflightRecordSha256": preflight_hash,
            "installRecordSha256": install_hash,
            "protectedPackageBaselineSha256": baseline_hash,
        }
        correction_path = session / "session-manifest-runner-correction.json"
        write_json(correction_path, correction_manifest)
        args = SimpleNamespace(
            private_preflight=preflight_path,
            profile_id="representative-proposed",
            phase=phase,
            execute=False,
        )
        return {
            "session": session,
            "private": private,
            "preflight_path": preflight_path,
            "install_path": install_path,
            "baseline_path": baseline_path,
            "base_manifest_path": base_manifest_path,
            "correction_path": correction_path,
            "args": args,
            "artifacts": artifacts,
        }

    @staticmethod
    def _package_baseline(preflight_hash, install_hash):
        return {
            "schema": "observer-protected-package-baseline-v1",
            "preflightRecordSha256": preflight_hash,
            "installRecordSha256": install_hash,
            "targetSerialSha256": digest(PRIVATE_SERIAL.encode()),
            "packages": {
                "ordinary": {
                    "packageId": "com.argusromtoolkit.argus",
                "pm_path_returncode": 1,
                    "pm_path": "",
                    "dumpsys_package": {
                        "returncode": 0,
                        "stdout": "Package [com.argusromtoolkit.argus] not found",
                        "stderr": "",
                    },
                },
                "qualification": {
                    "packageId": "com.argusromtoolkit.argus.qualification",
                "pm_path_returncode": 1,
                    "pm_path": "",
                    "dumpsys_package": {
                        "returncode": 0,
                        "stdout": "Package [com.argusromtoolkit.argus.qualification] not found",
                        "stderr": "",
                    },
                },
            },
        }

    def _run_main(self, fixture):
        phase = self.phase
        with (
            patch.object(phase, "__file__", str(fixture["session"] / "run_phase.py")),
            patch.object(phase, "repo_root", return_value=ROOT),
            patch.object(
                phase,
                "argument_parser",
                return_value=SimpleNamespace(parse_args=lambda: fixture["args"]),
            ),
        ):
            with redirect_stdout(io.StringIO()):
                return phase.main()

    def _assert_stops(self, fixture):
        with self.assertRaises((OSError, RuntimeError, ValueError, SystemExit)):
            self._run_main(fixture)

    def test_matching_session_and_artifact_provenance_allows_a_dry_run(self):
        fixture = self._session()
        self.assertEqual(self._run_main(fixture), 0)
        self.assertFalse(
            (fixture["session"] / "representative-proposed" / "pilots").exists()
        )
        self.assertFalse(
            (fixture["session"] / "phase-attempt-representative-proposed-pilots.json").exists()
        )

    def test_first_phase_event_syncs_its_parent_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            event_path = Path(temporary) / "phase-events.jsonl"
            directory_syncs = []
            original_fsync = os.fsync

            def record_fsync(fd):
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    directory_syncs.append(True)
                return original_fsync(fd)

            with patch.object(self.phase.os, "fsync", side_effect=record_fsync):
                self.phase.write_phase_event(
                    event_path, {"event": "phase_started"}, first=True
                )

            self.assertEqual(directory_syncs, [True])

    def test_session_record_hashes_must_match_the_session_manifest(self):
        for key in (
            "preflightRecordSha256",
            "installRecordSha256",
            "signerSha256",
            "phaseRunnerSha256",
        ):
            with self.subTest(record=key):
                fixture = self._session()
                correction = json.loads(fixture["correction_path"].read_text())
                correction[key] = "f" * 64
                write_json(fixture["correction_path"], correction)
                self._assert_stops(fixture)

    def test_missing_protected_package_details_block_an_installed_baseline(self):
        preflight_hash = "a" * 64
        install_hash = "b" * 64
        baseline = self._package_baseline(preflight_hash, install_hash)
        preflight = {
            "package_states": {
                "ordinary": {
                    "package_id": "com.argusromtoolkit.argus",
                    "pm_path_returncode": 0,
                    "pm_path": "package:/data/app/ordinary/base.apk\n",
                },
                "qualification": {
                    "package_id": "com.argusromtoolkit.argus.qualification",
                    "pm_path_returncode": 1,
                    "pm_path": "",
                },
            }
        }
        baseline["packages"]["ordinary"]["pm_path_returncode"] = 0
        baseline["packages"]["ordinary"]["pm_path"] = (
            "package:/data/app/ordinary/base.apk\n"
        )
        del baseline["packages"]["ordinary"]["dumpsys_package"]

        with self.assertRaisesRegex(
            RuntimeError, "detail baseline is incomplete for ordinary"
        ):
            self.phase.validate_protected_package_baseline(
                baseline,
                preflight,
                preflight_hash,
                install_hash,
                PRIVATE_SERIAL,
            )

    def test_absent_protected_package_baseline_does_not_require_details(self):
        preflight_hash = "a" * 64
        install_hash = "b" * 64
        baseline = self._package_baseline(preflight_hash, install_hash)
        preflight = {
            "package_states": {
                role: {
                    "package_id": package["packageId"],
                    "pm_path_returncode": 1,
                    "pm_path": "",
                }
                for role, package in baseline["packages"].items()
            }
        }
        for package in baseline["packages"].values():
            package.pop("dumpsys_package")

        self.assertIs(
            self.phase.validate_protected_package_baseline(
                baseline,
                preflight,
                preflight_hash,
                install_hash,
                PRIVATE_SERIAL,
            ),
            baseline,
        )

    def test_unrecognized_protected_package_path_failure_is_not_absence(self):
        for returncode, output in ((127, ""), (1, " \n")):
            with self.subTest(returncode=returncode, output=repr(output)):
                preflight_hash = "a" * 64
                install_hash = "b" * 64
                baseline = self._package_baseline(preflight_hash, install_hash)
                baseline["packages"]["ordinary"]["pm_path_returncode"] = returncode
                baseline["packages"]["ordinary"]["pm_path"] = output
                baseline["packages"]["ordinary"].pop("dumpsys_package")
                preflight = {
                    "package_states": {
                        "ordinary": {
                            "package_id": "com.argusromtoolkit.argus",
                            "pm_path_returncode": returncode,
                            "pm_path": output,
                        },
                        "qualification": {
                            "package_id": "com.argusromtoolkit.argus.qualification",
                            "pm_path_returncode": 1,
                            "pm_path": "",
                        },
                    }
                }

                with self.assertRaisesRegex(
                    RuntimeError, "protected-package path baseline is inconsistent"
                ):
                    self.phase.validate_protected_package_baseline(
                        baseline,
                        preflight,
                        preflight_hash,
                        install_hash,
                        PRIVATE_SERIAL,
                    )

    def test_absent_protected_packages_ignore_dynamic_global_dump_output(self):
        baseline = self._package_baseline("a" * 64, "b" * 64)
        for package in baseline["packages"].values():
            package["pm_path_returncode"] = 1
            package["pm_path"] = ""
            package["dumpsys_package"] = {
                "returncode": 0,
                "stdout": "DUMP OF SERVICE package\nCompiler stats: before\n",
                "stderr": "",
            }

        def package_manager_command(_adb, _serial, *arguments):
            self.assertEqual(arguments[:3], ("shell", "pm", "path"))
            return SimpleNamespace(returncode=1, stdout="", stderr="")

        with patch.object(
            self.phase, "run_adb", side_effect=package_manager_command
        ) as run_adb:
            checks = self.phase.protected_package_state(
                "adb", PRIVATE_SERIAL, baseline
            )

        self.assertEqual(run_adb.call_count, 2)
        self.assertTrue(checks["ordinaryPathUnchanged"])
        self.assertTrue(checks["ordinaryDetailsNotApplicableBecauseAbsent"])
        self.assertTrue(checks["qualificationPathUnchanged"])
        self.assertTrue(checks["qualificationDetailsNotApplicableBecauseAbsent"])

    def test_new_protected_package_installation_fails_closed(self):
        baseline = self._package_baseline("a" * 64, "b" * 64)
        for package in baseline["packages"].values():
            package["pm_path_returncode"] = 1
            package["pm_path"] = ""

        def package_manager_command(_adb, _serial, *arguments):
            package = arguments[-1]
            if package == "com.argusromtoolkit.argus":
                return SimpleNamespace(
                    returncode=0,
                    stdout="package:/data/app/ordinary/base.apk\n",
                    stderr="",
                )
            return SimpleNamespace(returncode=1, stdout="", stderr="")

        with patch.object(
            self.phase, "run_adb", side_effect=package_manager_command
        ) as run_adb:
            checks = self.phase.protected_package_state(
                "adb", PRIVATE_SERIAL, baseline
            )

        self.assertEqual(run_adb.call_count, 2)
        self.assertFalse(checks["ordinaryPathUnchanged"])
        self.assertFalse(checks["ordinaryDetailsNotApplicableBecauseAbsent"])
        self.assertTrue(checks["qualificationPathUnchanged"])

    def test_existing_phase_events_block_a_second_attempt(self):
        fixture = self._session()
        phase_output = fixture["session"] / "representative-proposed" / "pilots"
        phase_output.mkdir(parents=True)
        (phase_output / "phase-events.jsonl").write_text(
            '{"event":"phase_started"}\n', encoding="utf-8"
        )

        self._assert_stops(fixture)

    def test_durable_attempt_marker_blocks_a_retry_without_phase_events(self):
        fixture = self._session()
        marker = fixture["session"] / "phase-attempt-representative-proposed-pilots.json"
        marker.write_text('{"event":"phase_started"}\n', encoding="utf-8")

        self._assert_stops(fixture)

    def test_failed_device_precheck_does_not_invoke_instrumentation(self):
        fixture = self._session()
        fixture["args"].execute = True
        with (
            patch.object(
                self.phase,
                "check_device_state",
                return_value={"checks": {"target": False}},
            ) as check_state,
            patch.object(self.phase.subprocess, "run") as invoke,
        ):
            self.assertEqual(self._run_main(fixture), 1)

        check_state.assert_called_once()
        invoke.assert_not_called()
        events = [
            json.loads(line)
            for line in (
                fixture["session"]
                / "representative-proposed"
                / "pilots"
                / "phase-events.jsonl"
            ).read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([event["event"] for event in events], ["phase_started", "device_precheck"])

    def test_failed_invocation_stops_before_the_next_method(self):
        fixture = self._session()
        fixture["args"].execute = True

        def fail_first_invocation(command, **_kwargs):
            output = Path(command[command.index("--output-dir") + 1])
            output.mkdir(parents=True)
            (output / "result.json").write_text('{"outcome":"FAIL"}\n', encoding="utf-8")
            return SimpleNamespace(returncode=1, stdout="", stderr="JUnit failed")

        with (
            patch.object(
                self.phase,
                "check_device_state",
                return_value={"checks": {"target": True}},
            ) as check_state,
            patch.object(
                self.phase.subprocess,
                "run",
                side_effect=fail_first_invocation,
            ) as invoke,
        ):
            self.assertEqual(self._run_main(fixture), 1)

        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(check_state.call_count, 2)
        phase_output = fixture["session"] / "representative-proposed" / "pilots"
        self.assertTrue((phase_output / self.phase.METHOD_ORDER[0]).is_dir())
        self.assertFalse((phase_output / self.phase.METHOD_ORDER[1]).exists())

    def test_install_artifact_bytes_are_rehashed_before_execution(self):
        fixture = self._session(invalid_artifact=True)
        install = json.loads(fixture["install_path"].read_text())
        install_hash = write_json(fixture["install_path"], install)
        base = json.loads(fixture["base_manifest_path"].read_text())
        base["installRecordSha256"] = install_hash
        base_hash = write_json(fixture["base_manifest_path"], base)
        correction = json.loads(fixture["correction_path"].read_text())
        correction["baseSessionManifestSha256"] = base_hash
        correction["installRecordSha256"] = install_hash
        write_json(fixture["correction_path"], correction)

        self._assert_stops(fixture)

    def test_formal_timeout_rejects_pilot_for_another_method_or_changed_result(self):
        for defect in ("method", "result_hash", "report", "valid"):
            with self.subTest(defect=defect):
                fixture = self._session(phase="formal")
                pilot_root = (
                    fixture["session"]
                    / "representative-proposed"
                    / "pilots"
                )
                methods = {}
                for method_index, method in enumerate(self.phase.METHOD_ORDER, start=1):
                    output = pilot_root / method
                    sample_name = f"observer-measurement-{method_index:032x}.jsonl"
                    sample_row = {"profileId": "representative-proposed", "sampleIndex": 1}
                    sample_path = output / "instrumentation-files" / sample_name
                    sample_path.parent.mkdir(parents=True, exist_ok=True)
                    sample_path.write_text(json.dumps(sample_row) + "\n", encoding="utf-8")
                    sample_hash = digest(sample_path.read_bytes())
                    report_path = output / f"{sample_name}.report.json"
                    report_hash = write_json(
                        report_path,
                        {"reportSchemaVersion": 1, "samples": [sample_row]},
                    )
                    result = {
                        "outcome": "PASS",
                        "profileId": "representative-proposed",
                        "testMethod": method,
                        "instrumentationDurationSeconds": 1.0,
                        "expectedSampleCount": 1,
                        "newSampleFiles": [sample_name],
                        "sampleValidation": [
                            {
                                "file": sample_name,
                                "valid": True,
                                "reportExitCode": 0,
                                "sampleCount": 1,
                                "sampleSha256": sample_hash,
                                "reportSha256": report_hash,
                            }
                        ],
                    }
                    if defect == "method" and method == self.phase.METHOD_ORDER[0]:
                        result["testMethod"] = self.phase.METHOD_ORDER[1]
                    result_hash = write_json(output / "result.json", result)
                    result_size = (output / "result.json").stat().st_size
                    integrity_hash = write_json(
                        output / "integrity-manifest.json",
                        {
                            "schema": "issue76-invocation-integrity-v1",
                            "files": [
                                {
                                    "path": f"instrumentation-files/{sample_name}",
                                    "sizeBytes": sample_path.stat().st_size,
                                    "sha256": sample_hash,
                                },
                                {
                                    "path": f"{sample_name}.report.json",
                                    "sizeBytes": report_path.stat().st_size,
                                    "sha256": report_hash,
                                },
                                {
                                    "path": "result.json",
                                    "sizeBytes": result_size,
                                    "sha256": result_hash,
                                }
                            ],
                        },
                    )
                    (output / "integrity-manifest.sha256").write_text(
                        integrity_hash + "\n", encoding="utf-8"
                    )
                    methods[method] = {
                        "durationSeconds": 1.0,
                        "timeoutSeconds": 180,
                        "expectedSamples": 1,
                        "resultSha256": result_hash,
                        "integrityManifestSha256": integrity_hash,
                    }
                if defect == "result_hash":
                    methods[self.phase.METHOD_ORDER[0]]["resultSha256"] = "0" * 64
                if defect == "report":
                    first_method = self.phase.METHOD_ORDER[0]
                    sample_name = "observer-measurement-" + f"{1:032x}" + ".jsonl"
                    report_path = pilot_root / first_method / f"{sample_name}.report.json"
                    report_path.write_text('{"reportSchemaVersion":1,"samples":[]}\n', encoding="utf-8")
                write_json(
                    pilot_root / "pilot-summary.json",
                    {
                        "schema": "issue76-pilot-summary-v1",
                        "profileId": "representative-proposed",
                        "status": "ALL_PILOTS_PASS",
                        "methods": methods,
                    },
                )

                if defect == "valid":
                    self.assertEqual(self._run_main(fixture), 0)
                else:
                    self._assert_stops(fixture)


if __name__ == "__main__":
    unittest.main()
