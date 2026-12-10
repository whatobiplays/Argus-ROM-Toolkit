"""Normalize Android package inventories before comparing installed packages.

Package-manager output may contain package IDs alone or APK paths paired with
package IDs. These helpers convert both forms to package IDs and reject entries
that cannot be compared safely.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Iterable


_PACKAGE_NAME = re.compile(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*\Z")
_PACKAGE_PREFIX = "package:"


class PackageInventoryFormatError(ValueError):
    """Raised when an inventory entry is malformed or duplicated."""


@dataclass(frozen=True)
class PackageInventoryComparison:
    """Describe the package changes between a saved baseline and a live query."""

    baseline_packages: frozenset[str]
    live_packages: frozenset[str]
    expected_additions: frozenset[str]
    missing_packages: frozenset[str]
    unexpected_packages: frozenset[str]
    protected_presence_changes: frozenset[str]

    @property
    def passed(self) -> bool:
        """Return whether the only additions are the approved packages."""

        return (
            not self.missing_packages
            and self.unexpected_packages == self.expected_additions
            and not self.protected_presence_changes
        )


def _is_package_name(value: str) -> bool:
    return _PACKAGE_NAME.fullmatch(value) is not None


def _canonical_package_name(line: str, line_number: int) -> str:
    entry = line.strip()
    if not entry:
        raise PackageInventoryFormatError(
            f"malformed package inventory entry at line {line_number}"
        )

    if entry.startswith(_PACKAGE_PREFIX):
        entry = entry[len(_PACKAGE_PREFIX) :].strip()

    if "=" in entry:
        apk_path, package_name = entry.rsplit("=", 1)
        apk_path = apk_path.strip()
        if not apk_path.startswith("/") or not apk_path.endswith(".apk"):
            raise PackageInventoryFormatError(
                f"malformed package inventory entry at line {line_number}"
            )
        entry = package_name.strip()

    if not _is_package_name(entry):
        raise PackageInventoryFormatError(
            f"malformed package inventory entry at line {line_number}"
        )
    return entry


def parse_package_inventory(output: str) -> tuple[str, ...]:
    """Return package IDs from plain or APK-path package-manager output.

    ``splitlines`` removes CRLF and other line endings. APK-path records use
    their final equals sign as the package-name separator because Android's
    randomized path components can contain equals signs too.
    """

    names: list[str] = []
    seen: set[str] = set()
    for line_number, line in enumerate(output.splitlines(), start=1):
        package_name = _canonical_package_name(line, line_number)
        if package_name in seen:
            raise PackageInventoryFormatError(
                f"duplicate package inventory entry at line {line_number}"
            )
        seen.add(package_name)
        names.append(package_name)
    return tuple(names)


def baseline_inventory_text(
    raw_inventory: object, pinned_integrity_sha256: str
) -> str:
    """Reconstruct and verify a saved baseline before normalizing its entries."""
    if isinstance(raw_inventory, str):
        output = raw_inventory
    elif isinstance(raw_inventory, list) and all(
        isinstance(line, str) and "\n" not in line and "\r" not in line
        for line in raw_inventory
    ):
        output = "\n".join(raw_inventory)
        if raw_inventory:
            output += "\n"
    else:
        raise ValueError("package baseline format is unsupported")

    actual_integrity = hashlib.sha256(output.encode("utf-8")).hexdigest()
    if actual_integrity != pinned_integrity_sha256:
        raise ValueError("package baseline integrity hash does not match")
    if not parse_package_inventory(output):
        raise PackageInventoryFormatError("package baseline is empty")
    return output


def compare_package_inventories(
    baseline_output: str,
    live_output: str,
    *,
    expected_additions: Iterable[str],
    protected_packages: Iterable[str],
) -> PackageInventoryComparison:
    """Compare package sets while checking additions and protected presence.

    Protected packages may be present or absent in the baseline. Their state
    must stay the same in the live inventory.
    """

    baseline = frozenset(parse_package_inventory(baseline_output))
    live = frozenset(parse_package_inventory(live_output))
    additions = frozenset(expected_additions)
    protected = frozenset(protected_packages)

    invalid_expected = additions | protected
    if any(not _is_package_name(name) for name in invalid_expected):
        raise ValueError("package comparison arguments contain an invalid package ID")

    return PackageInventoryComparison(
        baseline_packages=baseline,
        live_packages=live,
        expected_additions=additions,
        missing_packages=baseline - live,
        unexpected_packages=live - baseline,
        protected_presence_changes=frozenset(
            name for name in protected if (name in baseline) != (name in live)
        ),
    )
