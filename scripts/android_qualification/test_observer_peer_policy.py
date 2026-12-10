from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts.android_qualification.generate_observer_peer_policy import (
    build_peer_policy_document,
    generate_peer_policy,
)


def _encoded(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _records() -> dict[str, bytes]:
    formal = {
        "target_reference": "target-reference-fixture",
        "build_private": "build-fingerprint-fixture",
        "session_private": "session-fixture",
        "artifact_sha256": "a" * 64,
        "source_commit": "b" * 40,
        "protocol": {
            "outcome": {
                "kind": "CompleteSuccess",
                "result": {"state": "Ready"},
            }
        },
    }
    formal_bytes = _encoded(formal)
    review = {
        "classification": "PASS",
        "scope": "formal_b1_only",
        "target_reference": formal["target_reference"],
        "formal_outcome_sha256": hashlib.sha256(formal_bytes).hexdigest(),
        "artifact_sha256": formal["artifact_sha256"],
        "source_commit": formal["source_commit"],
        "verified_restoration": True,
    }
    owner_pin = {
        "state": "owner-pin-approved",
        "owner_approved": True,
        "target": "device-serial-fixture",
        "build": "build-fingerprint-fixture",
        "session": "session-fixture",
        "uid": 12045,
    }
    target_binding = {
        "install_attempt_id": "session-fixture",
        "target_reference": "target-reference-fixture",
        "identity_private": {
            "serial": "device-serial-fixture",
            "build_fingerprint": "build-fingerprint-fixture",
        },
    }
    return {
        "formal": formal_bytes,
        "review": _encoded(review),
        "owner_pin": _encoded(owner_pin),
        "target_binding": _encoded(target_binding),
    }


class ObserverPeerPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.records = _records()
        self.expected_hashes = {
            name: hashlib.sha256(content).hexdigest()
            for name, content in self.records.items()
        }

    def test_valid_reviewed_b1_binding_generates_target_scoped_policy(self) -> None:
        policy = build_peer_policy_document(self.records, self.expected_hashes)

        self.assertTrue(policy["available"])
        self.assertEqual(policy["peerUid"], 12045)
        self.assertRegex(policy["policySha256"], r"^[0-9a-f]{64}$")
        serialized = json.dumps(policy)
        self.assertNotIn("device-serial-fixture", serialized)
        self.assertNotIn("build-fingerprint-fixture", serialized)
        self.assertNotIn("session-fixture", serialized)

    def test_record_digest_mismatch_fails_closed(self) -> None:
        changed = dict(self.records)
        changed["owner_pin"] += b" "

        policy = build_peer_policy_document(changed, self.expected_hashes)

        self.assertFalse(policy["available"])
        self.assertIsNone(policy["peerUid"])

    def test_unreviewed_or_mismatched_target_fails_closed(self) -> None:
        changed = dict(self.records)
        owner_pin = json.loads(changed["owner_pin"])
        owner_pin["target"] = "different-target-fixture"
        changed["owner_pin"] = _encoded(owner_pin)
        expected_hashes = {
            name: hashlib.sha256(content).hexdigest()
            for name, content in changed.items()
        }
        policy = build_peer_policy_document(changed, expected_hashes)

        self.assertFalse(policy["available"])
        self.assertIsNone(policy["peerUid"])

        changed = dict(self.records)
        review = json.loads(changed["review"])
        review["classification"] = "REVIEW_REQUIRED"
        changed["review"] = _encoded(review)
        expected_hashes = {
            name: hashlib.sha256(content).hexdigest()
            for name, content in changed.items()
        }
        policy = build_peer_policy_document(changed, expected_hashes)

        self.assertFalse(policy["available"])
        self.assertIsNone(policy["peerUid"])

    def test_invalid_or_nonpositive_peer_uid_fails_closed(self) -> None:
        changed = dict(self.records)
        owner_pin = json.loads(changed["owner_pin"])
        owner_pin["uid"] = 0
        changed["owner_pin"] = _encoded(owner_pin)
        expected_hashes = {
            name: hashlib.sha256(content).hexdigest()
            for name, content in changed.items()
        }

        policy = build_peer_policy_document(changed, expected_hashes)

        self.assertFalse(policy["available"])
        self.assertIsNone(policy["peerUid"])

        owner_pin["uid"] = 1 << 31
        changed["owner_pin"] = _encoded(owner_pin)
        expected_hashes = {
            key: hashlib.sha256(content).hexdigest()
            for key, content in changed.items()
        }
        policy = build_peer_policy_document(changed, expected_hashes)

        self.assertFalse(policy["available"])
        self.assertIsNone(policy["peerUid"])

    def test_valid_json_with_non_object_record_fails_closed(self) -> None:
        for name in ("formal", "review", "owner_pin", "target_binding"):
            with self.subTest(record=name):
                changed = dict(self.records)
                changed[name] = b"[]"
                expected_hashes = {
                    key: hashlib.sha256(content).hexdigest()
                    for key, content in changed.items()
                }

                policy = build_peer_policy_document(changed, expected_hashes)

                self.assertFalse(policy["available"])
                self.assertIsNone(policy["peerUid"])

    def test_malformed_protocol_shape_fails_closed(self) -> None:
        changed = dict(self.records)
        formal = json.loads(changed["formal"])
        formal["protocol"] = []
        changed["formal"] = _encoded(formal)
        expected_hashes = {
            key: hashlib.sha256(content).hexdigest()
            for key, content in changed.items()
        }

        policy = build_peer_policy_document(changed, expected_hashes)

        self.assertFalse(policy["available"])
        self.assertIsNone(policy["peerUid"])

    def test_missing_private_records_write_an_unavailable_asset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "generated" / "observer-peer-policy.json"

            policy = generate_peer_policy(output, root / "private")

            self.assertFalse(policy["available"])
            self.assertIsNone(policy["peerUid"])
            decoded = json.loads(output.read_bytes())
            self.assertFalse(decoded["available"])
            self.assertEqual(decoded["policySha256"], policy["policySha256"])


if __name__ == "__main__":
    unittest.main()
