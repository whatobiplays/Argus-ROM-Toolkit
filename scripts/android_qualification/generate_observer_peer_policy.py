"""Build a target-bound ObserverV1 peer policy from reviewed private B1 records."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping


_EXPECTED_RECORDS = {
    "formal": (
        "readiness-formal-b1-1486db1b95a0c1dfae0e6290b5c22217.json",
        "f4ce82e04127c8d0898234314ac397546a50dfad97ca990efaff01eb1bcbc217",
    ),
    "review": (
        "readiness-b1-reviewed-1486db1b95a0c1dfae0e6290b5c22217.json",
        "6364a7dd278628eeca42c4cdd2b0af054774f7a5be891e4b369f4919ad96d5ab",
    ),
    "owner_pin": (
        "readiness-b1-forward-1486db1b95a0c1dfae0e6290b5c22217-owner-pin-approved.json",
        "896c9991b7a09d2e66628ca6c01fe662f2a82bb772c2a83edbadc98281cd01c2",
    ),
    "target_binding": (
        "readiness-install-attempt-1486db1b95a0c1dfae0e6290b5c22217-0007.json",
        "2d9afbef0db4ff7ac65b958aadb4b512b33c6eb3430cc4e284a10aad92417619",
    ),
}
_RECORD_NAMES = frozenset(_EXPECTED_RECORDS)
_MAX_ANDROID_PEER_UID = (1 << 31) - 1


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _canonical_json(value: Mapping[str, Any]) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("ascii")


def _unavailable_policy(reason: str) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "schemaVersion": 1,
        "available": False,
        "peerUid": None,
        "targetBindingSha256": None,
        "sourceRecordSha256": None,
        "reasonCode": reason,
    }
    policy["policySha256"] = _sha256(_canonical_json(policy))
    return policy


def build_peer_policy_document(
    record_bytes: Mapping[str, bytes],
    expected_hashes: Mapping[str, str],
) -> dict[str, Any]:
    """Return an authorized peer policy or a closed unavailable document."""
    if set(record_bytes) != _RECORD_NAMES or set(expected_hashes) != _RECORD_NAMES:
        return _unavailable_policy("private_policy_unavailable")
    for name in _RECORD_NAMES:
        if _sha256(record_bytes[name]) != expected_hashes[name]:
            return _unavailable_policy("private_record_integrity_failed")

    try:
        formal = json.loads(record_bytes["formal"])
        review = json.loads(record_bytes["review"])
        owner_pin = json.loads(record_bytes["owner_pin"])
        target_binding = json.loads(record_bytes["target_binding"])
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _unavailable_policy("private_record_integrity_failed")

    if not all(
        isinstance(value, dict)
        for value in (formal, review, owner_pin, target_binding)
    ):
        return _unavailable_policy("private_policy_binding_failed")

    identity = target_binding.get("identity_private")
    protocol = formal.get("protocol")
    outcome = protocol.get("outcome") if isinstance(protocol, dict) else None
    result = outcome.get("result") if isinstance(outcome, dict) else None
    required = (
        isinstance(identity, dict)
        and isinstance(owner_pin, dict)
        and isinstance(formal, dict)
        and isinstance(review, dict)
        and isinstance(target_binding, dict)
        and isinstance(formal.get("session_private"), str)
        and isinstance(formal.get("target_reference"), str)
        and isinstance(formal.get("build_private"), str)
        and isinstance(identity.get("serial"), str)
        and isinstance(identity.get("build_fingerprint"), str)
        and isinstance(owner_pin.get("uid"), int)
        and not isinstance(owner_pin.get("uid"), bool)
        and owner_pin.get("uid", 0) > 0
        and owner_pin.get("uid", 0) <= _MAX_ANDROID_PEER_UID
        and owner_pin.get("owner_approved") is True
        and owner_pin.get("state") == "owner-pin-approved"
        and review.get("classification") == "PASS"
        and review.get("scope") == "formal_b1_only"
        and review.get("verified_restoration") is True
        and isinstance(outcome, dict)
        and outcome.get("kind") == "CompleteSuccess"
        and isinstance(result, dict)
        and result.get("state") == "Ready"
    )
    bindings_match = (
        required
        and owner_pin["session"] == formal["session_private"]
        and target_binding["install_attempt_id"] == formal["session_private"]
        and target_binding["target_reference"] == formal["target_reference"]
        and review["target_reference"] == formal["target_reference"]
        and owner_pin["target"] == identity["serial"]
        and owner_pin["build"] == formal["build_private"]
        and identity["build_fingerprint"] == formal["build_private"]
        and review["formal_outcome_sha256"] == expected_hashes["formal"]
        and review["artifact_sha256"] == formal["artifact_sha256"]
        and review["source_commit"] == formal["source_commit"]
    )
    if not bindings_match:
        return _unavailable_policy("private_policy_binding_failed")

    target_facts = {
        "session": formal["session_private"],
        "targetReference": formal["target_reference"],
        "serial": identity["serial"],
        "buildFingerprint": identity["build_fingerprint"],
    }
    target_binding_digest = _sha256(_canonical_json(target_facts))
    source_record_digests = {
        name: _sha256(record_bytes[name]) for name in sorted(_RECORD_NAMES)
    }
    policy: dict[str, Any] = {
        "schemaVersion": 1,
        "available": True,
        "peerUid": owner_pin["uid"],
        "targetBindingSha256": target_binding_digest,
        "sourceRecordSha256": source_record_digests,
    }
    policy["policySha256"] = _sha256(_canonical_json(policy))
    return policy


def _load_records(private_root: Path) -> tuple[dict[str, bytes], dict[str, str]] | None:
    outcomes = private_root / "outcomes"
    record_bytes: dict[str, bytes] = {}
    expected_hashes: dict[str, str] = {}
    try:
        for name, (filename, expected_hash) in _EXPECTED_RECORDS.items():
            path = outcomes / filename
            if path.is_symlink() or not path.is_file():
                return None
            record_bytes[name] = path.read_bytes()
            expected_hashes[name] = expected_hash
    except OSError:
        return None
    return record_bytes, expected_hashes


def generate_peer_policy(output: Path, private_root: Path) -> dict[str, Any]:
    """Write the policy asset without printing private identity values."""
    records = _load_records(private_root)
    if records is None:
        policy = _unavailable_policy("private_policy_unavailable")
    else:
        policy = build_peer_policy_document(*records)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="wb", dir=output.parent, prefix=f".{output.name}.", delete=False
    ) as temporary:
        temporary.write(_canonical_json(policy) + b"\n")
        temporary_path = Path(temporary.name)
    os.replace(temporary_path, output)
    return policy


def _default_private_root() -> Path:
    return Path.home() / "Library" / "Application Support" / "ArgusROMToolkit" / "private-qualification" / "issue-74"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--private-root", type=Path, default=_default_private_root())
    arguments = parser.parse_args()
    policy = generate_peer_policy(arguments.output, arguments.private_root)
    print(
        "observer_peer_policy_available="
        f"{str(policy['available']).lower()} "
        f"policy_sha256={policy['policySha256']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
