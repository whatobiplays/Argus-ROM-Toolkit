"""Source contract checks for the Android production ObserverV1 endpoint."""

from __future__ import annotations

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
ENDPOINT_SOURCE = (
    ROOT
    / "flutter/android/app/src/main/kotlin/com/argusromtoolkit/argus/ObserverV1Endpoint.kt"
)


class ObserverV1EndpointTokenOwnershipTests(unittest.TestCase):
    def test_endpoint_generations_share_a_controller_owned_token_allocator(self) -> None:
        source = ENDPOINT_SOURCE.read_text(encoding="utf-8")
        controller, generation = source.split(
            "private inner class EndpointGeneration(", maxsplit=1
        )

        self.assertIsNotNone(
            re.search(
                r"private val requestTokens\s*=\s*ObserverV1RequestTokenAllocator\(\)",
                controller,
            ),
            "the endpoint controller must own the token sequence",
        )
        self.assertIsNone(
            re.search(r"AtomicLong\(0\)", generation),
            "endpoint generations must not restart token numbering",
        )
        self.assertIsNotNone(
            re.search(r"requestTokens\.nextOrNull\(\)", generation),
            "each generation must request identities from the controller sequence",
        )


if __name__ == "__main__":
    unittest.main()
