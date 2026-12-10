import importlib.util
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
CORRECTION = ROOT / (
    "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/measurements/"
    "candidate-635d0bf7/formal-20261130T065638Z/host-tools/"
    "diagnostic-availability-correction-20261203"
)
V16_DRIVER_PATH = CORRECTION / "continuation-driver-v16.py"
EXECUTION = ROOT / (
    "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/measurements/"
    "candidate-635d0bf7/formal-20261130T065638Z/host-tools/"
    "diagnostic-execution-correction-20261203"
)
DRIVER_PATH = EXECUTION / "continuation-driver-v17.py"
SUPERVISOR_PATH = EXECUTION / "run-v17-supervised.py"
LAUNCHER_PATH = EXECUTION / "run-v17-preflight.command"
PROVENANCE_PATH = CORRECTION / "source-provenance-cohort-v3.json"
CANDIDATE_ROOT_REL = Path(
    "docs/qualification/issue-76-slice-a-evidence/diagnosis/current/measurements/"
    "candidate-635d0bf7"
)


def load_module(path: Path):
    spec = importlib.util.spec_from_file_location("issue76_execution_driver_test", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("execution driver could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ObserverMeasurementExecutionTests(unittest.TestCase):
    def test_preflight_adapter_preserves_restoration_and_continuation_driver(self):
        module = load_module(DRIVER_PATH)
        reviewed_driver = load_module(V16_DRIVER_PATH)
        module.install_runner_extensions(reviewed_driver)

        driver, preflight = reviewed_driver.install_runner_extensions()
        continuation = driver.continuation_module()

        self.assertTrue(callable(getattr(continuation, "recovery_paths", None)))
        self.assertIsNot(
            reviewed_driver.BASE_CONTINUATION.v2.recovery_paths,
            continuation.recovery_paths,
        )
        self.assertTrue(callable(reviewed_driver.BASE_CONTINUATION.v2.recovery_paths))
        self.assertEqual(Path(preflight.FORMAL_DRIVER_PATH).resolve(), DRIVER_PATH.resolve())
        self.assertEqual(
            hashlib.sha256(DRIVER_PATH.read_bytes()).hexdigest(),
            preflight.FORMAL_DRIVER_SHA256,
        )
        self.assertIs(preflight.load_driver(DRIVER_PATH), driver)

        _, plan, _, _, baseline_digest = driver.load_and_check(
            ROOT, None, require_fresh_preflight=False
        )
        previous = ROOT / CANDIDATE_ROOT_REL / continuation.PREVIOUS_ATTEMPT
        restorations = continuation.recovery_paths(
            previous,
            plan,
            driver._ADMISSION.restoration_inventory_issues,
            baseline_digest,
        )
        self.assertEqual(len(restorations), 1)
        self.assertEqual(restorations[0].name, "formal-cleanup-20261203T041622Z.json")
        self.assertTrue(restorations[0].is_file())

    def test_recovery_adapter_rejects_changed_four_attempt_history(self):
        module = load_module(DRIVER_PATH)
        reviewed_driver = load_module(V16_DRIVER_PATH)
        module.install_runner_extensions(reviewed_driver)
        driver, _preflight = reviewed_driver.install_runner_extensions()
        continuation = driver.continuation_module()
        _, plan, _, _, baseline_digest = driver.load_and_check(
            ROOT, None, require_fresh_preflight=False
        )
        previous = ROOT / CANDIDATE_ROOT_REL / continuation.PREVIOUS_ATTEMPT

        with mock.patch.object(reviewed_driver, "HISTORY_SHA256", "0" * 64):
            with self.assertRaisesRegex(RuntimeError, "history binding changed"):
                continuation.recovery_paths(
                    previous,
                    plan,
                    driver._ADMISSION.restoration_inventory_issues,
                    baseline_digest,
                )

    def test_recovery_adapter_rejects_missing_restoration_identity_fields(self):
        module = load_module(DRIVER_PATH)
        reviewed_driver = load_module(V16_DRIVER_PATH)
        module.install_runner_extensions(reviewed_driver)
        driver, _preflight = reviewed_driver.install_runner_extensions()
        _, plan, _, _, baseline_digest = driver.load_and_check(
            ROOT, None, require_fresh_preflight=False
        )
        continuation = driver.continuation_module()
        previous = ROOT / CANDIDATE_ROOT_REL / continuation.PREVIOUS_ATTEMPT
        first_cleanup_name = reviewed_driver.BASE_CONTINUATION.v2.ORIGINAL_CLEANUP
        read_record = module._read_record

        for missing_field in (
            "candidate_source_fingerprint",
            "baseline",
            "policy_pin",
        ):
            with self.subTest(missing_field=missing_field):
                def omit_identity_field(path):
                    record = read_record(path)
                    if Path(path).name == first_cleanup_name:
                        record.pop(missing_field, None)
                    return record

                with mock.patch.object(module, "_read_record", side_effect=omit_identity_field):
                    with self.assertRaisesRegex(RuntimeError, "restoration identity"):
                        continuation.recovery_paths(
                            previous,
                            plan,
                            driver._ADMISSION.restoration_inventory_issues,
                            baseline_digest,
                        )

    def test_preflight_adapter_replays_prefix_before_final_restoration_check(self):
        module = load_module(DRIVER_PATH)
        reviewed_driver = load_module(V16_DRIVER_PATH)
        module.install_runner_extensions(reviewed_driver)
        driver, _preflight = reviewed_driver.install_runner_extensions()
        _, plan, serial, _, baseline_digest = driver.load_and_check(
            ROOT, None, require_fresh_preflight=False
        )
        continuation = driver.continuation_module()
        plan_path = ROOT / driver.SESSION_REL / "session-plan.json"
        original_plan = json.loads(plan_path.read_text(encoding="utf-8"))
        report = SimpleNamespace(
            build_report=driver.report_module.build_report,
            read_samples=driver.report_module.read_samples,
        )
        attempt = ROOT / driver.CANDIDATE_ROOT_REL / continuation.PREVIOUS_ATTEMPT

        records, entries, suffix = continuation.verify_prefix(
            ROOT,
            attempt,
            plan_path,
            original_plan,
            driver.formal_output_path,
            driver.validate_invocation,
            report,
            serial,
        )
        restorations = continuation.recovery_paths(
            attempt,
            original_plan,
            driver._ADMISSION.restoration_inventory_issues,
            baseline_digest,
        )

        self.assertEqual(len(records), 301)
        self.assertEqual(
            len({(sample["runId"], sample["sampleIndex"]) for sample in records}),
            301,
        )
        self.assertEqual(len(entries), 21)
        self.assertEqual([entry["logical_invocation"] for entry in entries], list(range(1, 22)))
        self.assertEqual([row["expectedRecords"] for row in suffix], [16, 8, 5])
        self.assertEqual(sum(row["expectedRecords"] for row in suffix), 29)
        self.assertEqual(len(restorations), 1)
        self.assertEqual(restorations[0].name, "formal-cleanup-20261203T041622Z.json")

    def test_preflight_restart_binding_uses_the_verified_four_attempt_restoration(self):
        module = load_module(DRIVER_PATH)
        reviewed_driver = load_module(V16_DRIVER_PATH)
        module.install_runner_extensions(reviewed_driver)
        driver, _preflight = reviewed_driver.install_runner_extensions()
        _, _plan, _, _, baseline_digest = driver.load_and_check(
            ROOT, None, require_fresh_preflight=False
        )
        continuation = driver.continuation_module()
        plan_path = ROOT / driver.SESSION_REL / "session-plan.json"
        original_plan = json.loads(plan_path.read_text(encoding="utf-8"))
        preflight_path = (
            ROOT
            / CANDIDATE_ROOT_REL
            / "formal-20261130T065638Z"
            / "live-preflight-crash-attribution-20261203T120053Z.json"
        )
        preflight = json.loads(preflight_path.read_text(encoding="utf-8"))
        run_root = ROOT / preflight["planned_run_output_root"]
        previous = ROOT / CANDIDATE_ROOT_REL / continuation.PREVIOUS_ATTEMPT

        self.assertFalse(run_root.exists())
        continuation.check_restart_binding(
            ROOT,
            previous,
            preflight_path,
            run_root,
            original_plan,
            driver._ADMISSION.restoration_inventory_issues,
            baseline_digest,
        )

    def test_launcher_pins_the_reviewed_source_and_provenance(self):
        provenance = json.loads(PROVENANCE_PATH.read_text(encoding="utf-8"))
        provenance_sha = hashlib.sha256(PROVENANCE_PATH.read_bytes()).hexdigest()
        launcher = LAUNCHER_PATH.read_text(encoding="utf-8")
        driver_hash = hashlib.sha256(DRIVER_PATH.read_bytes()).hexdigest()
        supervisor_hash = hashlib.sha256(SUPERVISOR_PATH.read_bytes()).hexdigest()
        driver_module = load_module(DRIVER_PATH)

        self.assertIn(
            f'REVIEWED_SOURCE_FINGERPRINT="{provenance["source_fingerprint"]}"',
            launcher,
        )
        self.assertIn(f'SOURCE_PROVENANCE_SHA256="{provenance_sha}"', launcher)
        self.assertNotIn('source_fingerprint=$(', launcher)
        self.assertIn("/usr/bin/caffeinate -dimsu", launcher)
        self.assertIn(f'RUNNER_SHA256="{driver_hash}"', launcher)
        self.assertIn(f'SUPERVISOR_SHA256="{supervisor_hash}"', launcher)
        self.assertEqual(driver_module.SOURCE_FINGERPRINT, provenance["source_fingerprint"])
        self.assertEqual(driver_module.PROVENANCE_SHA256, provenance_sha)

    def test_preflight_child_reenters_pinned_continuation_mode(self):
        module = load_module(DRIVER_PATH)
        calls = []
        driver_hash = hashlib.sha256(DRIVER_PATH.read_bytes()).hexdigest()
        delegate = SimpleNamespace(
            sha256=lambda _path: driver_hash,
            main=lambda args: calls.append(list(args)) or 0,
        )
        module.load_v16 = lambda: delegate
        module.verify_pins = lambda *_args: None
        module.install_runner_extensions = lambda _driver: None

        with mock.patch.dict(
            os.environ,
            {module.EXECUTION_DRIVER_SHA256_ENV: driver_hash},
        ):
            result = module.main(
                [
                    "--current-preflight-record",
                    "preflight-record.json",
                    "--run-output-root",
                    "formal-run-root",
                ]
            )

        self.assertEqual(result, 0)
        self.assertEqual(
            calls,
            [[
                "--run",
                "--current-preflight-record",
                "preflight-record.json",
                "--run-output-root",
                "formal-run-root",
            ]],
        )

    def test_unpinned_preflight_mode_is_rejected(self):
        module = load_module(DRIVER_PATH)

        with self.assertRaisesRegex(SystemExit, "unpinned preflight"):
            module.main(["--preflight"])

    def test_invalid_device_cpu_counter_relationship_is_incomplete(self):
        from scripts import observer_measurement_smoke as smoke
        from scripts.test_observer_measurement_characterization import (
            _fixture_progress_logcat,
        )

        logcat = _fixture_progress_logcat().replace(
            "deviceCpuIdleTicks=200000 deviceCpuTotalTicks=500000",
            "deviceCpuIdleTicks=600000 deviceCpuTotalTicks=500000",
        )
        timings = smoke.fixture_phase_timing_evidence(
            logcat,
            require_setup_diagnostics=True,
        )

        self.assertEqual(timings["status"], "incomplete")
        self.assertIn("fixture_environment_capture_incomplete", timings["reasonCodes"])

    def test_supervisor_fails_closed_on_malformed_private_json(self):
        module = load_module(SUPERVISOR_PATH)

        with tempfile.TemporaryDirectory() as temporary:
            outcomes = Path(temporary)
            identity = outcomes / module.TARGET_IDENTITY_FILENAME
            identity.write_text(
                json.dumps({"identity_private": {"serial": "SERIAL_SENTINEL"}}),
                encoding="utf-8",
            )
            (outcomes / "broken.json").write_text("{", encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "redaction evidence is incomplete") as error:
                module.read_serials(outcomes)

        self.assertNotIn("SERIAL_SENTINEL", str(error.exception))

    def test_supervisor_requires_private_serials_before_claiming_redaction(self):
        module = load_module(SUPERVISOR_PATH)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with self.assertRaisesRegex(RuntimeError, "redaction evidence is unavailable"):
                module.run_supervised(
                    [sys.executable, "-c", "pass"],
                    log_path=root / "child.log",
                    status_path=root / "status.json",
                    private_serials=set(),
                )
            self.assertFalse((root / "status.json").exists())

    def test_supervisor_entry_point_binds_execution_hash_from_child_environment(self):
        module = load_module(SUPERVISOR_PATH)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outcomes = root / "private-outcomes"
            outcomes.mkdir()
            (outcomes / module.TARGET_IDENTITY_FILENAME).write_text(
                json.dumps({"identity_private": {"serial": "SERIAL_SENTINEL"}}),
                encoding="utf-8",
            )
            preflight = root / "fake-preflight.py"
            preflight.write_text(
                "print('physical preflight passed', flush=True)\n",
                encoding="utf-8",
            )
            code = module.main(
                [
                    "--preflight",
                    str(preflight),
                    "--reviewed-source-fingerprint",
                    "a" * 64,
                    "--source-provenance-sha256",
                    "b" * 64,
                    "--execution-driver-sha256",
                    "c" * 64,
                    "--private-outcomes",
                    str(outcomes),
                    "--log",
                    str(root / "child.log"),
                    "--status",
                    str(root / "status.json"),
                ]
            )
            status = json.loads((root / "status.json").read_text(encoding="utf-8"))

        self.assertEqual(code, 0)
        self.assertEqual(status["execution_driver_sha256"], "c" * 64)
        self.assertEqual(status["state"], "PASS")

    def test_supervisor_enforces_setup_deadline_before_completion_marker(self):
        module = load_module(SUPERVISOR_PATH)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = (
                "import time; print('setup started', flush=True); "
                "time.sleep(5)"
            )
            command = [
                sys.executable,
                "-c",
                script,
                "--reviewed-source-fingerprint",
                "a" * 64,
                "--source-provenance-sha256",
                "b" * 64,
                "--execution-driver-sha256",
                "c" * 64,
            ]
            code, status = module.run_supervised(
                command,
                log_path=root / "child.log",
                status_path=root / "status.json",
                private_serials={"SERIAL_SENTINEL"},
                setup_deadline_seconds=0.1,
                cleanup_grace_seconds=1,
                terminate_grace_seconds=1,
            )

        self.assertEqual(code, 124)
        self.assertEqual(status["state"], "SETUP_TIMEOUT")
        self.assertEqual(status["phase"], "preflight")
        self.assertTrue(status["preflight_deadline_exceeded"])

    def test_supervisor_switches_to_characterization_after_preflight_marker(self):
        module = load_module(SUPERVISOR_PATH)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = (
                "import time; print('physical preflight passed', flush=True); "
                "time.sleep(0.2)"
            )
            command = [
                sys.executable,
                "-c",
                script,
                "--reviewed-source-fingerprint",
                "a" * 64,
                "--source-provenance-sha256",
                "b" * 64,
                "--execution-driver-sha256",
                "c" * 64,
            ]
            code, status = module.run_supervised(
                command,
                log_path=root / "child.log",
                status_path=root / "status.json",
                private_serials={"SERIAL_SENTINEL"},
                setup_deadline_seconds=0.05,
                cleanup_grace_seconds=1,
                terminate_grace_seconds=1,
            )

        self.assertEqual(code, 0)
        self.assertEqual(status["state"], "PASS")
        self.assertEqual(status["phase"], "characterization")
        self.assertFalse(status["preflight_deadline_exceeded"])

    def test_supervisor_redacts_private_serial_from_status_and_output(self):
        module = load_module(SUPERVISOR_PATH)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            script = (
                "print('SERIAL_SENTINEL', flush=True); "
                "print('physical preflight passed', flush=True)"
            )
            command = [
                sys.executable,
                "-c",
                script,
                "--device=SERIAL_SENTINEL",
                "--reviewed-source-fingerprint",
                "a" * 64,
                "--source-provenance-sha256",
                "b" * 64,
                "--execution-driver-sha256",
                "c" * 64,
            ]
            code, status = module.run_supervised(
                command,
                log_path=root / "child.log",
                status_path=root / "status.json",
                private_serials={"SERIAL_SENTINEL"},
            )
            status_text = (root / "status.json").read_text(encoding="utf-8")
            log_text = (root / "child.log").read_text(encoding="utf-8")

        self.assertEqual(code, 0)
        self.assertEqual(status["state"], "PASS")
        self.assertNotIn("SERIAL_SENTINEL", status_text)
        self.assertNotIn("SERIAL_SENTINEL", log_text)
        self.assertIn("[REDACTED_DEVICE_SERIAL]", status_text)
        self.assertIn("[REDACTED_DEVICE_SERIAL]", log_text)

    def test_supervisor_forwards_signal_received_while_child_starts(self):
        module = load_module(SUPERVISOR_PATH)
        registered_handlers = {}
        original_popen = module.subprocess.Popen
        original_signal = module.signal.signal

        def capture_signal(signum, handler):
            registered_handlers[signum] = handler
            return original_signal(signum, handler)

        def start_child_then_signal(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            handler = registered_handlers.get(signal.SIGTERM)
            if handler is None:
                os.killpg(child.pid, signal.SIGTERM)
            else:
                handler(signal.SIGTERM, None)
            return child

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            command = [
                sys.executable,
                "-c",
                "import time; time.sleep(10)",
                "--reviewed-source-fingerprint",
                "a" * 64,
                "--source-provenance-sha256",
                "b" * 64,
                "--execution-driver-sha256",
                "c" * 64,
            ]
            with (
                mock.patch.object(module.subprocess, "Popen", side_effect=start_child_then_signal),
                mock.patch.object(module.signal, "signal", side_effect=capture_signal),
            ):
                code, status = module.run_supervised(
                    command,
                    log_path=root / "child.log",
                    status_path=root / "status.json",
                    private_serials={"SERIAL_SENTINEL"},
                    cleanup_grace_seconds=1,
                    terminate_grace_seconds=1,
                )

        self.assertNotEqual(code, 0)
        self.assertEqual(status["state"], "FAIL")
        self.assertEqual(status["signals_received"], ["SIGTERM"])
        self.assertEqual(status["failure_reason"], "execution interrupted; cleanup path completed")


if __name__ == "__main__":
    unittest.main()
