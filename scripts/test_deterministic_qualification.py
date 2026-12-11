"""Tests for the offline qualification runner's command and result contract."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


RUNNER = Path(__file__).resolve().with_name("run_deterministic_qualification.sh")


class DeterministicQualificationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "test checkout"
        self.scripts = self.root / "scripts"
        self.scripts.mkdir(parents=True)
        self.flutter = self.root / "flutter"
        self.flutter.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("bash", "dirname", "mkdir"):
            executable = shutil.which(name)
            self.assertIsNotNone(executable, name)
            (self.bin / name).symlink_to(executable)
        self.runner = self.scripts / RUNNER.name
        shutil.copyfile(RUNNER, self.runner)

        self.invocations = self.root / "invocations.log"
        self.evidence = self.root / "build" / "deterministic-qualification"
        self.write_suite(self.scripts / "run_rust.sh", "rust", "RUST_STATUS")
        self.write_suite(self.bin / "fvm", "flutter", "FLUTTER_STATUS")
        rustup = self.bin / "rustup"
        rustup.write_text("#!/bin/bash\nexit 99\n", encoding="utf-8")
        rustup.chmod(0o755)

    def write_suite(self, path, name, status_variable):
        path.write_text(
            "#!/bin/bash\n"
            f'printf "%s\\n" {name} "$PWD" "$@" >> "$INVOCATIONS"\n'
            f'printf "%s stdout\\n" {name}\n'
            f'printf "%s stderr\\n" {name} >&2\n'
            f'exit "${status_variable}"\n',
            encoding="utf-8",
        )
        path.chmod(0o755)

    def run_qualification(self, rust=0, flutter=0):
        return subprocess.run(
            [str(self.bin / "bash"), str(self.runner)],
            cwd=self.root,
            env={
                "PATH": str(self.bin),
                "INVOCATIONS": str(self.invocations),
                "RUST_STATUS": str(rust),
                "FLUTTER_STATUS": str(flutter),
            },
            capture_output=True,
            text=True,
            check=False,
        )

    def rust_invocation(self):
        return [
            "rust",
            str(self.root.resolve()),
            "cargo",
            "test",
            "--manifest-path",
            str(self.root.resolve() / "rust" / "Cargo.toml"),
            "--workspace",
            "--all-features",
            "--locked",
        ]

    def assert_result(self, result, status, record):
        self.assertEqual(result.returncode, status, result.stderr)
        lines = (self.evidence / "qualification.txt").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual([line for line in lines if line.startswith("result=")], [record])

    def test_reports_first_suite_failure_after_attempting_both_suites(self):
        for rust, flutter, status in ((0, 0, 0), (23, 0, 23), (0, 17, 17), (23, 17, 23)):
            with self.subTest(rust=rust, flutter=flutter):
                self.invocations.unlink(missing_ok=True)
                result = self.run_qualification(rust, flutter)
                record = f"result=FAIL|exit_code={status}" if status else "result=PASS"
                self.assert_result(result, status, record)
                self.assertEqual(
                    self.invocations.read_text(encoding="utf-8").splitlines(),
                    self.rust_invocation()
                    + ["flutter", str(self.flutter.resolve()), "flutter", "test", "--no-pub"],
                )
                self.assertEqual(
                    (self.evidence / "test.log").read_text(encoding="utf-8").splitlines(),
                    ["rust stdout", "rust stderr", "flutter stdout", "flutter stderr"],
                )

    def test_failed_flutter_directory_entry_does_not_run_flutter(self):
        self.flutter.rmdir()
        self.flutter.touch()
        result = self.run_qualification()
        self.assert_result(result, 1, "result=FAIL|exit_code=1")
        self.assertEqual(
            self.invocations.read_text(encoding="utf-8").splitlines(), self.rust_invocation()
        )
        log = (self.evidence / "test.log").read_text(encoding="utf-8")
        self.assertIn("rust stdout\nrust stderr\n", log)
        self.assertIn(str(self.flutter.resolve()), log)

    def test_missing_prerequisite_skips_both_suites(self):
        for tool in ("rustup", "fvm"):
            with self.subTest(tool=tool):
                executable = self.bin / tool
                disabled = executable.with_suffix(".disabled")
                executable.rename(disabled)
                try:
                    result = self.run_qualification()
                finally:
                    disabled.rename(executable)
                self.assert_result(
                    result, 2, f"result=NOT RUN|reason=Required developer tool is missing: {tool}"
                )
                self.assertFalse(self.invocations.exists())
                self.assertFalse((self.evidence / "test.log").exists())


if __name__ == "__main__":
    unittest.main()
