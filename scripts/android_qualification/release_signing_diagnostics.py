"""Classify a bounded excerpt from the Android Release signing log."""

from __future__ import annotations

import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import BinaryIO
from urllib.parse import urlsplit


INPUT_LIMIT = 256 * 1024
OUTPUT_LIMIT = 1024
DIAGNOSTIC_SCHEMA = "argus.release-signing-diagnostic.v1"
COMPLETE = 0
TRUNCATED = 32
UNAVAILABLE = 64
CLASSIFIER_TIMEOUT_SECONDS = 5.0
KILL_GRACE_SECONDS = 1.0
MAVEN_HOSTS = frozenset({"repo.maven.apache.org", "repo1.maven.org"})
PLUGIN_HOST = "plugins.gradle.org"
SIGNING_MARKER = "Release signing configuration is incomplete:"
MAVEN_SUBTYPES = ("http_429", "http_5xx", "timeout", "connection_reset")
ALL_SUBTYPES = MAVEN_SUBTYPES
FIELDS = (
    "ARGUS_RELEASE_KEYSTORE",
    "ARGUS_RELEASE_STORE_PASSWORD",
    "ARGUS_RELEASE_KEY_ALIAS",
    "ARGUS_RELEASE_KEY_PASSWORD",
)
DEPENDENCY_RE = re.compile(
    r"^\s*>\s+Could not resolve "
    r"([A-Za-z0-9_.-]+):([A-Za-z0-9_.+-]+):([A-Za-z0-9_.+-]+)\.$"
)
RESOURCE_RE = re.compile(r"^\s*>\s+Could not get resource '([^']+)'\.$")
REQUEST_RE = re.compile(
    r"^\s*>\s+Could not (?:GET|HEAD) '([^']+)'\.(?:\s*(.*))?$"
)
STATUS_RE = re.compile(r"\bReceived status code\s+(429|5[0-9]{2})\b")
STATUS_LINE_RE = re.compile(r"^\s*>\s+Received status code\s+(429|5[0-9]{2})\b")
TIMEOUT_CAUSE_RE = re.compile(
    r"^\s*Caused by:\s*(?:java\.net\.)?SocketTimeoutException:.*$"
)
RESET_CAUSE_RE = re.compile(
    r"^\s*Caused by:\s*java\.net\.SocketException:\s*Connection reset(?: by peer)?\b"
)
SIGNING_LINE_RE = re.compile(
    r"^\s*>\s*" + re.escape(SIGNING_MARKER) + r"\s*(.*)$"
)
FIELD_RE = re.compile(r"\bARGUS_RELEASE_(?:KEYSTORE|STORE_PASSWORD|KEY_ALIAS|KEY_PASSWORD)\b")
CLASSIFICATIONS = frozenset({
    "maven_central_resolution_observed",
    "release_signing_guard_observed",
    "mixed",
    "unknown",
    "truncated",
    "unavailable",
})
ASSERTION_OUTCOMES = frozenset({"unexpected_success", "missing_field"})
DIAGNOSTIC_STATES = frozenset({"classified", "fallback"})
MAVEN_SUBTYPE_SET = frozenset(MAVEN_SUBTYPES)
ALLOWED_SUBTYPES = MAVEN_SUBTYPE_SET


def _read_limit(fd: int) -> bytes:
    """Read no more than one byte beyond the diagnostic limit."""
    result = bytearray()
    while len(result) <= INPUT_LIMIT:
        chunk = os.read(fd, min(8192, INPUT_LIMIT + 1 - len(result)))
        if not chunk:
            break
        result.extend(chunk)
    return bytes(result)


def _open_regular(path: str | os.PathLike[str]) -> tuple[int, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(fd)
        raise OSError("unavailable input")
    return fd, info


def capture(source: str, destination: str) -> int:
    """Copy a bounded prefix, returning only a fixed capture state."""
    source_fd = -1
    destination_fd = -1
    try:
        source_fd, _ = _open_regular(source)
        destination_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_TRUNC
            | getattr(os, "O_NOFOLLOW", 0)
        )
        destination_fd = os.open(destination, destination_flags, 0o600)
        destination_info = os.fstat(destination_fd)
        if (
            not stat.S_ISREG(destination_info.st_mode)
            or destination_info.st_uid != os.getuid()
        ):
            return UNAVAILABLE
        os.fchmod(destination_fd, 0o600)
        data = _read_limit(source_fd)
        view = memoryview(data[:INPUT_LIMIT])
        while view:
            written = os.write(destination_fd, view)
            if written <= 0:
                return UNAVAILABLE
            view = view[written:]
        return TRUNCATED if len(data) > INPUT_LIMIT else COMPLETE
    except (OSError, ValueError):
        return UNAVAILABLE
    finally:
        for fd in (source_fd, destination_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _recognized_maven_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        return (
            parsed.scheme == "https"
            and parsed.netloc == parsed.hostname
            and parsed.hostname in MAVEN_HOSTS
            and parsed.path.startswith("/maven2/")
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        return False


def _resource_artifact_suffix(value: str) -> tuple[str, str] | None:
    """Return an exact supported repository type and relative artifact path."""
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or parsed.netloc != parsed.hostname
            or parsed.query
            or parsed.fragment
        ):
            return None
        if parsed.hostname == PLUGIN_HOST and parsed.path.startswith("/m2/"):
            return "plugin", parsed.path[len("/m2/") :]
        if (
            parsed.hostname in MAVEN_HOSTS
            and parsed.path.startswith("/maven2/")
        ):
            return "maven", parsed.path[len("/maven2/") :]
    except ValueError:
        return None
    return None


def _artifact_suffix_matches(
    suffix: str, coordinate: tuple[str, str, str]
) -> bool:
    group, artifact, version = coordinate
    directory = f"{group.replace('.', '/')}/{artifact}/{version}/"
    if not suffix.startswith(directory):
        return False
    filename = suffix[len(directory) :]
    if not filename or "/" in filename:
        return False
    artifact_stem = f"{artifact}-{version}"
    if not filename.startswith(artifact_stem):
        return False
    remainder = filename[len(artifact_stem) :]
    if remainder in {".pom", ".module", ".jar", ".aar"}:
        return True
    return (
        remainder.startswith("-")
        and remainder.endswith((".pom", ".module", ".jar", ".aar"))
    )


def _line_indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _resolver_parent_indexes(
    lines: list[str],
    records: list[tuple[int, int, str, re.Match[str]]],
) -> dict[int, dict[str, int | None]]:
    """Track recognized records across Gradle's nested resolver sections."""
    active: list[tuple[int, int, str, re.Match[str]]] = []
    active_by_kind: dict[str, list[tuple[int, int, str, re.Match[str]]]] = {
        "dependency": [],
        "resource": [],
        "request": [],
    }
    parents: dict[int, dict[str, int | None]] = {}
    records_by_index = {record[0]: record for record in records}
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        record = records_by_index.get(index)
        if record is None:
            # Unrecognized lines close resolver records when they dedent.
            indent = _line_indent(line)
            while active and active[-1][1] >= indent:
                removed = active.pop()
                active_by_kind[removed[2]].pop()
            continue
        index, indent, kind, _ = record
        while active and active[-1][1] >= indent:
            removed = active.pop()
            active_by_kind[removed[2]].pop()
        parents[index] = {
            parent_kind: active_by_kind[parent_kind][-1][0]
            if active_by_kind[parent_kind]
            else None
            for parent_kind in active_by_kind
        }
        active.append(record)
        active_by_kind[kind].append(record)
    return parents


def _failure_subtypes(
    lines: list[str],
    request: tuple[int, int, str, re.Match[str]],
    record_indexes: set[int],
) -> set[str]:
    request_index, request_indent, _, request_match = request
    observed: set[str] = set()
    inline_status = STATUS_RE.search(request_match.group(2) or "")
    if inline_status:
        observed.add("http_429" if inline_status.group(1) == "429" else "http_5xx")

    for line_index in range(request_index + 1, len(lines)):
        if line_index in record_indexes:
            break
        line = lines[line_index]
        if not line.strip():
            continue
        if _line_indent(line) <= request_indent:
            break
        status = STATUS_LINE_RE.match(line)
        if status:
            observed.add("http_429" if status.group(1) == "429" else "http_5xx")
        if TIMEOUT_CAUSE_RE.fullmatch(line):
            observed.add("timeout")
        elif RESET_CAUSE_RE.fullmatch(line):
            observed.add("connection_reset")
    return observed


def _signing_guard_observed(lines: list[str]) -> bool:
    for line in lines:
        match = SIGNING_LINE_RE.fullmatch(line)
        if match and FIELD_RE.search(match.group(1)):
            return True
    return False


def _open_classifier_input(path: str) -> tuple[BinaryIO, bool] | None:
    fd = -1
    try:
        fd, info = _open_regular(path)
        if info.st_mode & 0o077:
            return None
        data = _read_limit(fd)
        if len(data) > INPUT_LIMIT:
            return None
        signing_evidence = _signing_guard_observed(
            data.decode("utf-8", errors="replace").splitlines()
        )
        os.lseek(fd, 0, os.SEEK_SET)
        stream = os.fdopen(fd, "rb")
        fd = -1
        return stream, signing_evidence
    except (OSError, ValueError):
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
def _maven_subtypes(lines: list[str]) -> set[str]:
    """Classify only a uniquely nested resolver resource and Maven request."""
    observed: set[str] = set()
    records: list[tuple[int, int, str, re.Match[str]]] = []
    for index, line in enumerate(lines):
        for kind, pattern in (
            ("dependency", DEPENDENCY_RE),
            ("resource", RESOURCE_RE),
            ("request", REQUEST_RE),
        ):
            match = pattern.fullmatch(line)
            if match:
                records.append((index, _line_indent(line), kind, match))
                break

    dependencies = [record for record in records if record[2] == "dependency"]
    resources = [record for record in records if record[2] == "resource"]
    requests = [record for record in records if record[2] == "request"]
    record_indexes = {record[0] for record in records}
    parents = _resolver_parent_indexes(lines, records)
    dependencies_by_index = {record[0]: record for record in dependencies}
    requests_by_resource: dict[int, list[tuple[int, int, str, re.Match[str]]]] = {}
    for request in requests:
        resource_index = parents[request[0]]["resource"]
        if resource_index is not None:
            requests_by_resource.setdefault(resource_index, []).append(request)

    for resource in resources:
        dependency_index = parents[resource[0]]["dependency"]
        if dependency_index is None:
            continue
        dependency = dependencies_by_index[dependency_index]
        coordinate = dependency[3].groups()
        resource_suffix = _resource_artifact_suffix(resource[3].group(1))
        if resource_suffix is None or not _artifact_suffix_matches(
            resource_suffix[1], coordinate
        ):
            continue

        nested_requests = [
            request
            for request in requests_by_resource.get(resource[0], [])
            if parents[request[0]]["dependency"] == dependency_index
        ]
        if len(nested_requests) != 1:
            continue
        request = nested_requests[0]
        request_url = request[3].group(1)
        if not _recognized_maven_url(request_url):
            continue
        request_suffix = _resource_artifact_suffix(request_url)
        if request_suffix is None or request_suffix[0] != "maven":
            continue
        if resource_suffix[1] != request_suffix[1]:
            continue
        if resource_suffix[0] == "maven":
            resource_url = urlsplit(resource[3].group(1))
            request_host = urlsplit(request_url).hostname
            if resource_url.hostname != request_host:
                continue
        observed.update(_failure_subtypes(lines, request, record_indexes))
    return observed


def classify_bytes(data: bytes) -> dict[str, object]:
    """Classify a complete bounded excerpt; empty input is unavailable."""
    if not data:
        return {"classification": "unavailable", "subtypes": []}
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    maven = _maven_subtypes(lines)
    signing = _signing_guard_observed(lines)
    subtypes = [
        name
        for name in ALL_SUBTYPES
        if name in maven
    ]
    if maven and signing:
        classification = "mixed"
    elif maven:
        classification = "maven_central_resolution_observed"
    elif signing:
        classification = "release_signing_guard_observed"
    else:
        classification = "unknown"
    return {"classification": classification, "subtypes": subtypes}


def classify(path: str, capture_status: int) -> dict[str, object]:
    if capture_status == TRUNCATED:
        return {"classification": "truncated", "subtypes": []}
    if capture_status == UNAVAILABLE:
        return {"classification": "unavailable", "subtypes": []}
    if capture_status != COMPLETE:
        raise ValueError("invalid capture state")
    fd = -1
    try:
        fd, info = _open_regular(path)
        if info.st_mode & 0o077:
            return {"classification": "unavailable", "subtypes": []}
        data = _read_limit(fd)
    except (OSError, ValueError):
        return {"classification": "unavailable", "subtypes": []}
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(data) > INPUT_LIMIT:
        return {"classification": "truncated", "subtypes": []}
    return classify_bytes(data)


def _validate_gate_fields(
    status: int, assertion_outcome: str, missing_field: str | None
) -> None:
    """Accept only the fixed result fields produced by the signing gate."""
    if type(status) is not int or not 0 <= status <= 255:
        raise ValueError("invalid gate status")
    if assertion_outcome not in ASSERTION_OUTCOMES:
        raise ValueError("invalid gate result")
    if assertion_outcome == "unexpected_success":
        if status != 0 or missing_field is not None:
            raise ValueError("invalid gate result")
    elif assertion_outcome == "missing_field":
        if status == 0:
            raise ValueError("invalid gate result")
        if not isinstance(missing_field, str) or missing_field not in FIELDS:
            raise ValueError("invalid gate result")
    else:
        raise ValueError("invalid gate result")


def _report_line(
    status: int,
    assertion_outcome: str,
    missing_field: str | None,
    classification: str,
    subtypes: list[str],
    diagnostic_state: str = "classified",
    signing_evidence: bool = False,
) -> str:
    _validate_gate_fields(status, assertion_outcome, missing_field)
    if classification not in CLASSIFICATIONS or diagnostic_state not in DIAGNOSTIC_STATES:
        raise ValueError("invalid diagnostic result")
    if any(name not in ALLOWED_SUBTYPES for name in subtypes):
        raise ValueError("invalid diagnostic subtype")
    if len(set(subtypes)) != len(subtypes):
        raise ValueError("duplicate diagnostic subtype")
    subtype_set = set(subtypes)
    ordered_subtypes = [name for name in ALL_SUBTYPES if name in subtype_set]
    if classification in {
        "unknown",
        "truncated",
        "unavailable",
        "release_signing_guard_observed",
    } and ordered_subtypes:
        raise ValueError("unexpected diagnostic subtype")
    if classification in {
        "maven_central_resolution_observed",
        "mixed",
    } and not ordered_subtypes:
        raise ValueError("Maven evidence lacked a supported subtype")
    if signing_evidence:
        expected_classification = (
            "mixed" if ordered_subtypes else "release_signing_guard_observed"
        )
        if classification != expected_classification:
            raise ValueError("signing evidence did not match diagnostic class")
    elif classification in {"mixed", "release_signing_guard_observed"}:
        raise ValueError("diagnostic class lacked signing evidence")

    value = {
        "assertion_outcome": assertion_outcome,
        "diagnostic_state": diagnostic_state,
        "evidence_class": classification,
        "evidence_subtypes": ordered_subtypes,
        "gradle_exit_status": status,
        "missing_field": missing_field,
        "schema": DIAGNOSTIC_SCHEMA,
    }
    line = json.dumps(value, separators=(",", ":"), sort_keys=True)
    if len(line.encode("ascii")) > OUTPUT_LIMIT:
        raise ValueError("diagnostic output exceeded limit")
    return line + "\n"


def _fallback_line(
    status: int, assertion_outcome: str, missing_field: str | None
) -> str:
    return _report_line(
        status,
        assertion_outcome,
        missing_field,
        "unavailable",
        [],
        "fallback",
    )


def _valid_classifier_result(
    raw: bytes, signing_evidence: bool
) -> tuple[str, list[str]] | None:
    if not raw.endswith(b"\n") or raw.count(b"\n") != 1:
        return None

    def unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate classifier field")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=unique_pairs)
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(value, dict) or set(value) != {"classification", "subtypes"}:
        return None
    classification = value["classification"]
    subtypes = value["subtypes"]
    if not isinstance(classification, str) or classification not in CLASSIFICATIONS:
        return None
    if not isinstance(subtypes, list) or any(
        not isinstance(item, str) or item not in ALLOWED_SUBTYPES for item in subtypes
    ):
        return None
    if len(set(subtypes)) != len(subtypes):
        return None
    maven = set(subtypes) & MAVEN_SUBTYPE_SET
    if classification in {
        "truncated",
        "unavailable",
        "unknown",
        "release_signing_guard_observed",
    } and subtypes:
        return None
    if classification == "maven_central_resolution_observed" and not maven:
        return None
    if classification == "release_signing_guard_observed" and maven:
        return None
    if classification == "mixed" and not maven:
        return None
    if signing_evidence:
        expected_classification = (
            "mixed" if maven else "release_signing_guard_observed"
        )
        if classification != expected_classification:
            return None
    elif classification in {"mixed", "release_signing_guard_observed"}:
        return None
    ordered_subtypes = [name for name in ALL_SUBTYPES if name in set(subtypes)]
    return classification, ordered_subtypes


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except OSError:
        pass
    try:
        process.wait(timeout=KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            process.wait()
        except OSError:
            pass


def _run_classifier(
    classifier_path: str | os.PathLike[str], excerpt_path: str
) -> tuple[str, list[str], bool] | None:
    process: subprocess.Popen[bytes] | None = None
    selector: selectors.BaseSelector | None = None
    classifier_input: BinaryIO | None = None
    try:
        opened_input = _open_classifier_input(excerpt_path)
        if opened_input is None:
            return None
        classifier_input, signing_evidence = opened_input
        process = subprocess.Popen(
            [sys.executable, os.fspath(classifier_path), "classify-stdin"],
            stdin=classifier_input,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            bufsize=0,
        )
        assert process.stdout is not None
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        output = bytearray()
        deadline = time.monotonic() + CLASSIFIER_TIMEOUT_SECONDS
        timed_out = False
        oversized = False
        while selector.get_map() or process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            events = selector.select(remaining) if selector.get_map() else ()
            if not events and selector.get_map():
                timed_out = True
                break
            if not events:
                time.sleep(min(0.05, remaining))
                continue
            for key, _ in events:
                chunk = os.read(key.fd, min(4096, OUTPUT_LIMIT + 1 - len(output)))
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                output.extend(chunk)
                if len(output) > OUTPUT_LIMIT:
                    oversized = True
                    break
            if oversized:
                break
        if timed_out or oversized:
            _stop_process(process)
        else:
            process.wait(timeout=KILL_GRACE_SECONDS)
        if timed_out or oversized:
            return None
        if process.returncode != 0:
            return None
        result = _valid_classifier_result(bytes(output), signing_evidence)
        if result is None:
            return None
        return result[0], result[1], signing_evidence
    except BaseException:
        if process is not None and process.poll() is None:
            _stop_process(process)
        return None
    finally:
        if selector is not None:
            selector.close()
        if process is not None and process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass
        if classifier_input is not None:
            try:
                classifier_input.close()
            except OSError:
                pass


def supervise(
    status: int,
    assertion_outcome: str,
    missing_field: str | None,
    log_path: str,
    *,
    classifier_path: str | os.PathLike[str] | None = None,
) -> str:
    """Bound capture and classification, then serialize only trusted fields."""
    _validate_gate_fields(status, assertion_outcome, missing_field)

    temporary_path: str | None = None
    temporary_fd = -1
    result: tuple[str, list[str], bool] | None = None
    try:
        temporary_fd, temporary_path = tempfile.mkstemp(
            prefix="argus-release-signing-",
            dir=os.environ.get("RUNNER_TEMP") or None,
        )
        os.fchmod(temporary_fd, 0o600)
        os.close(temporary_fd)
        temporary_fd = -1
        capture_status = capture(log_path, temporary_path)
        if capture_status == TRUNCATED:
            result = ("truncated", [], False)
        elif capture_status == UNAVAILABLE:
            result = ("unavailable", [], False)
        elif capture_status == COMPLETE:
            classifier = classifier_path or __file__
            result = _run_classifier(classifier, temporary_path)
    except BaseException:
        result = None
    finally:
        if temporary_fd >= 0:
            try:
                os.close(temporary_fd)
            except OSError:
                pass
        cleanup_failed = False
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except OSError:
                cleanup_failed = True
        if cleanup_failed:
            result = None

    if result is None:
        return _fallback_line(status, assertion_outcome, missing_field)
    return _report_line(
        status,
        assertion_outcome,
        missing_field,
        result[0],
        result[1],
        signing_evidence=result[2],
    )


def _emit(value: dict[str, object]) -> None:
    sys.stdout.write(json.dumps(value, separators=(",", ":"), sort_keys=True) + "\n")


def main(arguments: list[str]) -> int:
    if len(arguments) == 5 and arguments[0] == "report":
        try:
            status = int(arguments[1], 10)
            if str(status) != arguments[1] or not 0 <= status <= 255:
                return 2
            assertion_outcome = arguments[2]
            missing_field = arguments[3] or None
            if missing_field not in (None, *FIELDS):
                return 2
            sys.stdout.write(
                supervise(status, assertion_outcome, missing_field, arguments[4])
            )
            return 0
        except BaseException:
            return 2
    if len(arguments) == 3 and arguments[0] == "capture":
        return capture(arguments[1], arguments[2])
    if len(arguments) == 3 and arguments[0] == "classify":
        try:
            status = int(arguments[2], 10)
            if str(status) != arguments[2] or status not in (COMPLETE, TRUNCATED, UNAVAILABLE):
                return 2
            _emit(classify(arguments[1], status))
            return 0
        except (ValueError, OSError):
            return 2
    if len(arguments) == 1 and arguments[0] == "classify-stdin":
        try:
            data = _read_limit(sys.stdin.fileno())
            result = (
                {"classification": "truncated", "subtypes": []}
                if len(data) > INPUT_LIMIT
                else classify_bytes(data)
            )
            _emit(result)
            return 0
        except (ValueError, OSError):
            return 2
    return 2


if __name__ == "__main__":
    try:
        result = main(sys.argv[1:])
    except BaseException:
        result = 2
    raise SystemExit(result)
