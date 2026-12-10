"""Bound host memory and disk work while reading observer evidence."""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator


# Slice A contains at most 330 formal samples. Its largest structured report is
# about 5.1 MB, and its largest sample row is about 34 KB.
MAX_STRUCTURED_JSON_BYTES = 16 * 1024 * 1024
MAX_JSONL_ROW_BYTES = 1024 * 1024
MAX_JSONL_TOTAL_BYTES = 16 * 1024 * 1024
MAX_JSONL_ROWS = 330

# Captured host streams top out below 0.4 MB in the retained runs. The larger
# cap leaves room for full JUnit diagnostics while keeping each stream finite.
MAX_SUBPROCESS_STDOUT_BYTES = 4 * 1024 * 1024
MAX_SUBPROCESS_STDERR_BYTES = 4 * 1024 * 1024

# Retained traces reach about 90 MB. These limits allow those historical files
# while bounding each scan and the total work for one invocation directory.
MAX_EVIDENCE_FILE_BYTES = 128 * 1024 * 1024
MAX_EVIDENCE_TREE_BYTES = 512 * 1024 * 1024
MAX_EVIDENCE_FILES = 512
IO_CHUNK_BYTES = 64 * 1024
MAX_EVIDENCE_SCAN_SECONDS = 60.0


class EvidenceLimitError(ValueError):
    """Raised when an evidence input exceeds its declared finite limit."""


class EvidenceScanDeadlineError(EvidenceLimitError):
    """Raised when chunked evidence inspection reaches its monotonic deadline."""


def read_bounded_bytes(path: Path, limit: int, label: str) -> bytes:
    """Read one small evidence file only after checking its size against a cap."""
    if limit < 0:
        raise ValueError("evidence byte limit must be non-negative")
    try:
        size = path.stat().st_size
    except OSError:
        raise
    if size > limit:
        raise EvidenceLimitError(f"{label} byte limit exceeded")
    with path.open("rb") as source:
        payload = source.read(limit + 1)
    if len(payload) > limit:
        raise EvidenceLimitError(f"{label} byte limit exceeded")
    return payload


def load_bounded_json(path: Path, *, limit: int = MAX_STRUCTURED_JSON_BYTES) -> Any:
    """Decode JSON after its complete byte length has passed the configured cap."""
    payload = read_bounded_bytes(path, limit, "structured JSON")
    return json.loads(payload.decode("utf-8"))


def iter_bounded_jsonl_lines(
    path: Path,
    *,
    max_row_bytes: int = MAX_JSONL_ROW_BYTES,
    max_total_bytes: int = MAX_JSONL_TOTAL_BYTES,
    max_rows: int = MAX_JSONL_ROWS,
) -> Iterator[tuple[int, str]]:
    """Yield every JSONL line while enforcing row, file, and record-count caps."""
    if min(max_row_bytes, max_total_bytes, max_rows) < 0:
        raise ValueError("JSONL limits must be non-negative")
    total_bytes = 0
    line_count = 0
    with path.open("rb") as source:
        while True:
            raw = source.readline(max_row_bytes + 3)
            if not raw:
                break
            total_bytes += len(raw)
            if total_bytes > max_total_bytes:
                raise EvidenceLimitError("JSONL total byte limit exceeded")
            line_count += 1
            if line_count > max_rows:
                raise EvidenceLimitError("JSONL row count limit exceeded")
            if raw.endswith(b"\r\n"):
                row = raw[:-2]
            elif raw.endswith(b"\n"):
                row = raw[:-1]
            else:
                row = raw
            if len(row) > max_row_bytes:
                raise EvidenceLimitError(
                    f"JSONL row byte limit exceeded at line {line_count}"
                )
            try:
                text = row.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ValueError(
                    f"JSONL line {line_count} is not valid UTF-8"
                ) from error
            yield line_count, text


def append_bounded_jsonl_record(
    path: Path,
    value: Any,
    *,
    max_row_bytes: int = MAX_JSONL_ROW_BYTES,
    max_total_bytes: int = MAX_JSONL_TOTAL_BYTES,
    max_rows: int = MAX_JSONL_ROWS,
) -> int:
    """Append one JSONL row only when the complete file stays within all caps."""
    payload = (
        json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")
    if len(payload) - 1 > max_row_bytes:
        raise EvidenceLimitError("JSONL row byte limit exceeded")
    current_bytes = 0
    current_rows = 0
    if path.exists():
        for _, _ in iter_bounded_jsonl_lines(
            path,
            max_row_bytes=max_row_bytes,
            max_total_bytes=max_total_bytes,
            max_rows=max_rows,
        ):
            current_rows += 1
        current_bytes = path.stat().st_size
    if current_rows >= max_rows:
        raise EvidenceLimitError("JSONL row count limit exceeded")
    if current_bytes + len(payload) > max_total_bytes:
        raise EvidenceLimitError("JSONL total byte limit exceeded")
    with path.open("ab") as destination:
        written = destination.write(payload)
    if written != len(payload):
        raise OSError("could not append a complete JSONL evidence row")
    return current_rows + 1


def sha256_and_matches(
    path: Path,
    needles: dict[str, bytes] | None = None,
    *,
    max_bytes: int = MAX_EVIDENCE_FILE_BYTES,
    deadline: float | None = None,
) -> tuple[str, int, frozenset[str]]:
    """Hash and scan a file in fixed-size chunks, including cross-chunk matches."""
    if max_bytes < 0:
        raise ValueError("evidence byte limit must be non-negative")
    if deadline is None:
        deadline = time.monotonic() + MAX_EVIDENCE_SCAN_SECONDS
    elif not math.isfinite(deadline):
        raise ValueError("evidence scan deadline must be finite")
    if time.monotonic() >= deadline:
        raise EvidenceScanDeadlineError("evidence scan deadline exceeded")
    try:
        expected_size = path.stat().st_size
    except OSError:
        raise
    if expected_size > max_bytes:
        raise EvidenceLimitError("evidence file byte limit exceeded")

    named_needles = {
        name: value for name, value in (needles or {}).items() if value
    }
    overlap_size = max((len(value) for value in named_needles.values()), default=1) - 1
    digest = hashlib.sha256()
    matches: set[str] = set()
    carry = b""
    bytes_read = 0
    with path.open("rb") as source:
        while chunk := source.read(IO_CHUNK_BYTES):
            if time.monotonic() >= deadline:
                raise EvidenceScanDeadlineError("evidence scan deadline exceeded")
            bytes_read += len(chunk)
            if bytes_read > max_bytes:
                raise EvidenceLimitError("evidence file byte limit exceeded")
            digest.update(chunk)
            if named_needles:
                window = carry + chunk
                for name, needle in named_needles.items():
                    if name not in matches and needle in window:
                        matches.add(name)
                carry = window[-overlap_size:] if overlap_size else b""
    if bytes_read != expected_size:
        raise EvidenceLimitError("evidence file changed while being inspected")
    return digest.hexdigest(), bytes_read, frozenset(matches)


def write_bounded_json(
    path: Path,
    value: Any,
    *,
    limit: int = MAX_STRUCTURED_JSON_BYTES,
    indent: int = 2,
    sort_keys: bool = True,
    allow_nan: bool = False,
) -> int:
    """Serialize JSON to a temporary file and replace the destination on success."""
    if limit < 0:
        raise ValueError("structured JSON byte limit must be non-negative")
    temporary_path: Path | None = None
    total_bytes = 0
    encoder = json.JSONEncoder(
        ensure_ascii=True,
        indent=indent,
        sort_keys=sort_keys,
        allow_nan=allow_nan,
    )
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as destination:
            for text in encoder.iterencode(value):
                chunk = text.encode("utf-8")
                total_bytes += len(chunk)
                if total_bytes > limit:
                    raise EvidenceLimitError("structured JSON byte limit exceeded")
                destination.write(chunk)
            destination.write(b"\n")
            total_bytes += 1
            if total_bytes > limit:
                raise EvidenceLimitError("structured JSON byte limit exceeded")
        os.replace(temporary_path, path)
        return total_bytes
    except BaseException:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
