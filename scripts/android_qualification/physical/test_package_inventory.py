import hashlib
import unittest

from . import package_inventory


class PackageInventoryTests(unittest.TestCase):
    def test_accepts_single_component_android_package_name(self) -> None:
        self.assertEqual(
            package_inventory.parse_package_inventory(
                "package:/system/priv-app/Settings/android.apk=android\r\n"
            ),
            ("android",),
        )

    def test_normalizes_full_path_and_name_records_before_comparison(self) -> None:
        baseline = (
            " package:/data/app/~~f3A==/org.example.catalog-X==/base.apk "
            "=org.example.catalog\r\n"
            "package:/data/app/~~j9B==/org.example.viewer-Y==/base.apk="
            "org.example.viewer\r\n"
        )
        live = (
            " package: org.example.catalog \r\n"
            "package:org.example.viewer\n"
            "package: com.argusromtoolkit.argus.observermeasurement\r\n"
            "package:com.argusromtoolkit.observermeasurement\n"
        )

        comparison = package_inventory.compare_package_inventories(
            baseline,
            live,
            expected_additions={
                "com.argusromtoolkit.argus.observermeasurement",
                "com.argusromtoolkit.observermeasurement",
            },
            protected_packages={
                "com.argusromtoolkit.argus",
                "com.argusromtoolkit.argus.qualification",
            },
        )

        self.assertTrue(comparison.passed)
        self.assertEqual(comparison.missing_packages, frozenset())
        self.assertEqual(
            comparison.unexpected_packages,
            frozenset(
                {
                    "com.argusromtoolkit.argus.observermeasurement",
                    "com.argusromtoolkit.observermeasurement",
                }
            ),
        )
        self.assertEqual(comparison.protected_presence_changes, frozenset())

    def test_rejects_duplicate_canonical_names(self) -> None:
        duplicate_live_entries = (
            "package:/data/app/~~k2C==/org.example.catalog-Z==/base.apk="
            "org.example.catalog\n"
            "package: org.example.catalog\n"
        )

        with self.assertRaises(package_inventory.PackageInventoryFormatError):
            package_inventory.parse_package_inventory(duplicate_live_entries)

    def test_rejects_malformed_path_records(self) -> None:
        with self.assertRaises(package_inventory.PackageInventoryFormatError):
            package_inventory.parse_package_inventory(
                "package:/data/app/~~m4D==/base.apk\n"
            )

    def test_reports_missing_unexpected_and_changed_protected_packages(self) -> None:
        baseline = "package: org.example.catalog\npackage: com.argusromtoolkit.argus\n"
        live = "package: org.example.catalog\npackage: org.example.injected\n"

        comparison = package_inventory.compare_package_inventories(
            baseline,
            live,
            expected_additions={"com.argusromtoolkit.argus.observermeasurement"},
            protected_packages={"com.argusromtoolkit.argus"},
        )

        self.assertFalse(comparison.passed)
        self.assertEqual(
            comparison.missing_packages,
            frozenset({"com.argusromtoolkit.argus"}),
        )
        self.assertEqual(
            comparison.unexpected_packages,
            frozenset({"org.example.injected"}),
        )
        self.assertEqual(
            comparison.protected_presence_changes,
            frozenset({"com.argusromtoolkit.argus"}),
        )

    def test_exact_restoration_accepts_path_baseline_and_bare_live_names(self) -> None:
        baseline = (
            "package:/system/priv-app/Settings/android.apk=android\r\n"
            "package:/data/app/~~x==/org.example.reader-Z==/base.apk="
            "org.example.reader\r\n"
        )
        live = "package:android\npackage:org.example.reader\n"

        comparison = package_inventory.compare_package_inventories(
            baseline,
            live,
            expected_additions=set(),
            protected_packages={"android"},
        )

        self.assertTrue(comparison.passed)
        self.assertEqual(comparison.baseline_packages, comparison.live_packages)
        self.assertEqual(comparison.missing_packages, frozenset())
        self.assertEqual(comparison.unexpected_packages, frozenset())
        self.assertEqual(comparison.protected_presence_changes, frozenset())

    def test_baseline_inventory_text_preserves_integrity_before_normalization(self) -> None:
        lines = [
            " package:/data/app/~~x==/com.example.reader-B==/base.apk=com.example.reader ",
            "package:android",
        ]
        expected = "\n".join(lines) + "\n"
        digest = hashlib.sha256(expected.encode("utf-8")).hexdigest()

        self.assertEqual(
            package_inventory.baseline_inventory_text(lines, digest), expected
        )
        self.assertEqual(
            package_inventory.parse_package_inventory(expected),
            ("com.example.reader", "android"),
        )

        line_endings = "package:android\r\npackage:com.example.reader\r\n"
        line_ending_digest = hashlib.sha256(line_endings.encode("utf-8")).hexdigest()
        self.assertEqual(
            package_inventory.baseline_inventory_text(line_endings, line_ending_digest),
            line_endings,
        )

        with self.assertRaisesRegex(ValueError, "integrity"):
            package_inventory.baseline_inventory_text(lines, "0" * 64)
        duplicate = ["package:android", "package:android"]
        duplicate_text = "\n".join(duplicate) + "\n"
        duplicate_digest = hashlib.sha256(duplicate_text.encode()).hexdigest()
        with self.assertRaises(package_inventory.PackageInventoryFormatError):
            package_inventory.baseline_inventory_text(duplicate, duplicate_digest)
