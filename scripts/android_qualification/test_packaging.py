"""Host-only tests for Android qualification artifact verification.

These tests build immutable fact objects directly so every rejection path can
run without an Android SDK, a device, or a packaged artifact. The separate
qualification build script exercises the same verifier against a real APK.
"""

from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import warnings
import zipfile

from scripts.android_qualification import packaging


ROOT = Path(__file__).resolve().parents[2]


def _qualification_shell_environment(
    root: Path, fvm_body: str
) -> tuple[Path, dict[str, str]]:
    """Create a disposable script tree with a stub ``fvm`` executable.

    The build script derives its repository root from its own location, so a
    temporary copy exercises the real script without touching the checkout or
    requiring Flutter. ``local.properties`` already exists to skip dependency
    resolution, and ``ANDROID_NDK_HOME`` is set to skip host NDK discovery.
    """
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for name in ("build_android_qualification.sh", "android_sdk_common.sh"):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    local_properties = root / "flutter" / "android" / "local.properties"
    local_properties.parent.mkdir(parents=True)
    local_properties.write_text("", encoding="utf-8")
    bin_directory = root / "bin"
    bin_directory.mkdir()
    fvm = bin_directory / "fvm"
    fvm.write_text(f"#!/bin/sh\n{fvm_body}\n", encoding="utf-8")
    fvm.chmod(0o755)
    environment = os.environ.copy()
    environment["PATH"] = (
        f"{bin_directory}{os.pathsep}{environment.get('PATH', '')}"
    )
    environment["ANDROID_NDK_HOME"] = str(root / "ndk")
    return scripts / "build_android_qualification.sh", environment


def _release_shell_environment(
    root: Path,
) -> tuple[Path, dict[str, str], Path]:
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for name in (
        "build_android_release.sh",
        "android_sdk_common.sh",
        "check_android_package.sh",
    ):
        shutil.copy2(ROOT / "scripts" / name, scripts / name)
    qualification_scripts = scripts / "android_qualification"
    qualification_scripts.mkdir()
    shutil.copy2(
        ROOT / "scripts/android_qualification/packaging.py",
        qualification_scripts / "packaging.py",
    )
    (scripts / "__init__.py").write_text("", encoding="utf-8")
    (qualification_scripts / "__init__.py").write_text("", encoding="utf-8")
    flutter = root / "flutter"
    flutter.mkdir()
    shutil.copy2(ROOT / "flutter/pubspec.yaml", flutter / "pubspec.yaml")
    version_name, version_code = packaging.read_pubspec_version(ROOT)
    bin_directory = root / "bin"
    bin_directory.mkdir()
    fvm = bin_directory / "fvm"
    fvm.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fvm.chmod(0o755)
    verifier_arguments = root / "verifier-arguments.txt"
    source_state_log = root / ".source-state.log"
    python = bin_directory / "python3"
    python.write_text(
        "#!/bin/sh\n"
        'if [ "$3" = "source-state" ]; then\n'
        '  printf "source-state\\n" >> "$ARGUS_TEST_SOURCE_STATE_LOG"\n'
        '  exec "$ARGUS_TEST_REAL_PYTHON" "$@"\n'
        "fi\n"
        'printf "%s\\n" "$@" > "$ARGUS_TEST_VERIFIER_ARGUMENTS"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    aapt2 = bin_directory / "aapt2"
    aapt2.write_text(
        "#!/bin/sh\n"
        'apk="$3"\n'
        'case "$apk" in\n'
        '  */outputs/flutter-apk/app-release.apk) package="com.argusromtoolkit.argus.observermeasurement" ;;\n'
        '  *) package="com.argusromtoolkit.argus" ;;\n'
        "esac\n"
        'printf "package: name=\\047%s\\047 versionCode=\\047%s\\047 versionName=\\047%s\\047\\n" "$package" "'
        + str(version_code)
        + '" "'
        + version_name
        + '"\n'
        "printf \"minSdkVersion:'30'\\n\"\n",
        encoding="utf-8",
    )
    aapt2.chmod(0o755)
    apksigner = bin_directory / "apksigner"
    apksigner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    apksigner.chmod(0o755)
    keystore = root / "placeholder-not-a-key"
    keystore.write_bytes(b"synthetic placeholder")
    environment = os.environ.copy()
    environment.update(
        {
            "PATH": f"{bin_directory}{os.pathsep}{environment.get('PATH', '')}",
            "ARGUS_RELEASE_KEYSTORE": str(keystore),
            "ARGUS_RELEASE_STORE_PASSWORD": "synthetic-store-value",
            "ARGUS_RELEASE_KEY_ALIAS": "synthetic-alias",
            "ARGUS_RELEASE_KEY_PASSWORD": "synthetic-key-value",
            "ARGUS_RELEASE_CERTIFICATE_SHA256": "a" * 64,
            "ARGUS_TEST_VERIFIER_ARGUMENTS": str(verifier_arguments),
            "ARGUS_TEST_REAL_PYTHON": sys.executable,
            "ARGUS_TEST_SOURCE_STATE_LOG": str(source_state_log),
        }
    )
    (root / ".gitignore").write_text(
        ".source-state.log\nflutter/build/\n",
        encoding="utf-8",
    )
    _git(root, "init", "--quiet")
    _git(root, "add", "--all")
    _git(root, "commit", "--quiet", "-m", "Release build fixture")
    return scripts / "build_android_release.sh", environment, verifier_arguments
REVISION = "a" * 40
OTHER_REVISION = "b" * 40
FINGERPRINT = "c" * 64
BRIDGE_SHA256 = "1" * 64
KEYRING_SHA256 = "2" * 64
SEVENZ_SHA256 = "7" * 64
SIGNER_SHA256 = "3" * 64
QUALIFICATION_APK_SHA256 = "4" * 64
RELEASE_APK_SHA256 = "5" * 64


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Qualification Test",
            "-c",
            "user.email=qualification-test@example.invalid",
            *arguments,
        ],
        cwd=root,
        check=True,
        capture_output=True,
    )


def _elf(machine: int = packaging.ELF_MACHINE_AARCH64) -> packaging.ElfInfo:
    return packaging.ElfInfo(
        elf_class=2,
        little_endian=True,
        elf_type=packaging.ELF_TYPE_SHARED,
        machine=machine,
    )


def _dex_with_class(descriptor: str) -> bytes:
    encoded_descriptor = descriptor.encode("ascii")
    string_ids_offset = 112
    type_ids_offset = string_ids_offset + 4
    class_defs_offset = type_ids_offset + 4
    string_data_offset = class_defs_offset + 32
    data = bytearray(string_data_offset + 1 + len(encoded_descriptor) + 1)
    data[:8] = b"dex\n039\0"

    def write_u32(offset: int, value: int) -> None:
        data[offset : offset + 4] = value.to_bytes(4, "little")

    write_u32(32, len(data))
    write_u32(36, 112)
    write_u32(40, 0x12345678)
    write_u32(56, 1)
    write_u32(60, string_ids_offset)
    write_u32(64, 1)
    write_u32(68, type_ids_offset)
    write_u32(96, 1)
    write_u32(100, class_defs_offset)
    write_u32(104, len(data) - string_data_offset)
    write_u32(108, string_data_offset)
    write_u32(string_ids_offset, string_data_offset)
    write_u32(type_ids_offset, 0)
    write_u32(class_defs_offset, 0)
    data[string_data_offset] = len(encoded_descriptor)
    data[string_data_offset + 1 : -1] = encoded_descriptor
    return bytes(data)


def _elf_with_sections(names: tuple[str, ...]) -> bytes:
    """Build a minimal ELF64 little-endian object with named sections."""

    string_table = bytearray(b"\0")
    name_offsets: dict[str, int] = {}
    for name in names:
        name_offsets[name] = len(string_table)
        string_table += name.encode("ascii") + b"\0"
    shstr_index = 1
    shstr_name = len(string_table)
    string_table += b".shstrtab\0"
    section_offset = 64 + len(string_table)
    data = bytearray(64)
    data[0:4] = b"\x7fELF"
    data[4:7] = bytes((2, 1, 1))
    data[40:48] = section_offset.to_bytes(8, "little")
    data[58:60] = (64).to_bytes(2, "little")
    data[60:62] = (len(names) + 2).to_bytes(2, "little")
    data[62:64] = shstr_index.to_bytes(2, "little")
    data += string_table

    def header(name_offset: int, offset: int, size: int) -> bytes:
        section = bytearray(64)
        section[0:4] = name_offset.to_bytes(4, "little")
        section[4:8] = (1).to_bytes(4, "little")
        section[24:32] = offset.to_bytes(8, "little")
        section[32:40] = size.to_bytes(8, "little")
        return bytes(section)

    data += header(0, 0, 0)
    data += header(shstr_name, 64, len(string_table))
    for name in names:
        data += header(name_offsets[name], 0, 0)
    return bytes(data)


def _elf_with_dynamic_symbols(
    symbols: tuple[tuple[str, int, int, int], ...],
) -> bytes:
    """Build a small ELF64 shared object with selected dynamic symbols."""

    dynamic_strings = bytearray(b"\0")
    dynamic_symbols = bytearray(24)
    for name, binding, visibility, section_index in symbols:
        name_offset = len(dynamic_strings)
        dynamic_strings += name.encode("ascii") + b"\0"
        symbol = bytearray(24)
        symbol[0:4] = name_offset.to_bytes(4, "little")
        symbol[4] = (binding << 4) | 2
        symbol[5] = visibility
        symbol[6:8] = section_index.to_bytes(2, "little")
        symbol[8:16] = (0x1000).to_bytes(8, "little")
        symbol[16:24] = (4).to_bytes(8, "little")
        dynamic_symbols += symbol

    section_names = bytearray(b"\0.dynstr\0.dynsym\0.shstrtab\0")
    name_offsets = {
        name: section_names.index(name.encode("ascii"))
        for name in (".dynstr", ".dynsym", ".shstrtab")
    }

    def align(value: int) -> int:
        return (value + 7) & ~7

    dynamic_strings_offset = 64
    dynamic_symbols_offset = align(dynamic_strings_offset + len(dynamic_strings))
    section_names_offset = dynamic_symbols_offset + len(dynamic_symbols)
    section_table_offset = align(section_names_offset + len(section_names))
    data = bytearray(section_table_offset + 4 * 64)
    data[0:7] = b"\x7fELF" + bytes((2, 1, 1))
    data[16:18] = (packaging.ELF_TYPE_SHARED).to_bytes(2, "little")
    data[18:20] = (packaging.ELF_MACHINE_AARCH64).to_bytes(2, "little")
    data[20:24] = (1).to_bytes(4, "little")
    data[40:48] = section_table_offset.to_bytes(8, "little")
    data[52:54] = (64).to_bytes(2, "little")
    data[58:60] = (64).to_bytes(2, "little")
    data[60:62] = (4).to_bytes(2, "little")
    data[62:64] = (3).to_bytes(2, "little")
    data[dynamic_strings_offset : dynamic_strings_offset + len(dynamic_strings)] = (
        dynamic_strings
    )
    data[dynamic_symbols_offset : dynamic_symbols_offset + len(dynamic_symbols)] = (
        dynamic_symbols
    )
    data[section_names_offset : section_names_offset + len(section_names)] = (
        section_names
    )

    def section_header(
        name_offset: int,
        section_type: int,
        offset: int,
        size: int,
        link: int,
        info: int,
        alignment: int,
        entry_size: int,
    ) -> bytes:
        fields = (
            name_offset,
            section_type,
            0,
            0,
            offset,
            size,
            link,
            info,
            alignment,
            entry_size,
        )
        widths = (4, 4, 8, 8, 8, 8, 4, 4, 8, 8)
        return b"".join(
            value.to_bytes(width, "little")
            for value, width in zip(fields, widths)
        )

    headers = (
        bytes(64),
        section_header(
            name_offsets[".dynstr"], 3, dynamic_strings_offset,
            len(dynamic_strings), 0, 0, 1, 0,
        ),
        section_header(
            name_offsets[".dynsym"], 11, dynamic_symbols_offset,
            len(dynamic_symbols), 1, 1, 8, 24,
        ),
        section_header(
            name_offsets[".shstrtab"], 3, section_names_offset,
            len(section_names), 0, 0, 1, 0,
        ),
    )
    for index, header in enumerate(headers):
        start = section_table_offset + index * 64
        data[start : start + 64] = header
    return bytes(data)


def _component(
    kind: str,
    name: str,
    *,
    exported: bool | None,
    permission: str | None = None,
    grant_uri_permissions: bool | None = None,
    foreground_service_type: int | None = None,
    authorities: tuple[str, ...] = (),
    actions: tuple[str, ...] = (),
    categories: tuple[str, ...] = (),
    meta_data_names: tuple[str, ...] = (),
) -> packaging.ComponentFacts:
    return packaging.ComponentFacts(
        kind=kind,
        name=name,
        exported=exported,
        permission=permission,
        grant_uri_permissions=grant_uri_permissions,
        foreground_service_type=foreground_service_type,
        authorities=authorities,
        intent_actions=actions,
        intent_categories=categories,
        meta_data_names=meta_data_names,
        meta_data_resources=(),
    )


def _valid_manifest() -> packaging.ManifestFacts:
    qualification_id = packaging.QUALIFICATION_APPLICATION_ID
    return packaging.ManifestFacts(
        application_name=packaging.EXPECTED_APPLICATION,
        debuggable=False,
        activities=(
            _component(
                "activity",
                packaging.EXPECTED_MAIN_ACTIVITY,
                exported=True,
                actions=("android.intent.action.MAIN",),
                categories=("android.intent.category.LAUNCHER",),
            ),
        ),
        services=(
            _component(
                "service",
                packaging.EXPECTED_FOREGROUND_SERVICE,
                exported=False,
                foreground_service_type=1,
            ),
        ),
        providers=(
            _component(
                "provider",
                packaging.EXPECTED_FILE_PROVIDER,
                exported=False,
                grant_uri_permissions=True,
                authorities=(qualification_id + ".diagnostics",),
                meta_data_names=("android.support.FILE_PROVIDER_PATHS",),
            ),
            _component(
                "provider",
                packaging.EXPECTED_STARTUP_PROVIDER,
                exported=False,
                authorities=(qualification_id + ".androidx-startup",),
            ),
        ),
        receivers=(
            _component(
                "receiver",
                packaging.EXPECTED_PROFILE_RECEIVER,
                exported=True,
                permission="android.permission.DUMP",
            ),
        ),
        permissions=packaging.QUALIFICATION_PERMISSIONS,
    )


def _valid_native(source: packaging.SourceState) -> packaging.NativeMetadata:
    return packaging.NativeMetadata(
        profile="release",
        command=(
            "cargo",
            "ndk",
            "-t",
            "arm64-v8a",
            "--manifest-path",
            "rust/Cargo.toml",
            "build",
            "--package",
            "argus-bridge",
            "--locked",
            "--release",
        ),
        features="default",
        rust_toolchain=packaging.read_rust_channel(ROOT),
        rustc_version=f"rustc {packaging.read_rust_channel(ROOT)} (test toolchain)",
        cargo_ndk_version=f"cargo-ndk {packaging.read_cargo_ndk_version(ROOT)}",
        cargo_ndk_platform="30",
        cargo_lock_sha256=packaging.sha256_file(ROOT / "rust/Cargo.lock"),
        source_revision=source.revision,
        source_dirty=source.dirty,
        source_fingerprint=source.fingerprint,
        libraries={
            packaging.BRIDGE_LIBRARY: packaging.DeclaredLibrary(BRIDGE_SHA256, 101),
            packaging.KEYRING_LIBRARY: packaging.DeclaredLibrary(KEYRING_SHA256, 202),
            "lib/arm64-v8a/libsevenz_rust2-test.so": packaging.DeclaredLibrary(
                SEVENZ_SHA256,
                303,
            ),
        },
        output_directory="flutter/build/native-jni/release",
    )


def _valid_native_json(source: packaging.SourceState) -> dict[str, object]:
    native = _valid_native(source)
    return {
        "schema_version": 1,
        "build_profile": native.profile,
        "cargo_command": list(native.command),
        "features": native.features,
        "rust_toolchain": native.rust_toolchain,
        "rustc_version": native.rustc_version,
        "cargo_ndk_version": native.cargo_ndk_version,
        "cargo_ndk_platform": native.cargo_ndk_platform,
        "cargo_lock_sha256": native.cargo_lock_sha256,
        "source_revision": native.source_revision,
        "source_dirty": native.source_dirty,
        "source_fingerprint": native.source_fingerprint,
        "output_directory": native.output_directory,
        "libraries": {
            name: {"sha256": facts.sha256, "size_bytes": facts.size_bytes}
            for name, facts in native.libraries.items()
        },
    }


def _valid_record(source: packaging.SourceState) -> dict[str, object]:
    version_name, version_code = packaging.read_pubspec_version(ROOT)
    return {
        "schema_version": packaging.SCHEMA_VERSION,
        "application_id": packaging.QUALIFICATION_APPLICATION_ID,
        "version_name": version_name,
        "version_code": version_code,
        "android_build_type": packaging.QUALIFICATION_BUILD_TYPE,
        "flutter_build_mode": packaging.FLUTTER_BUILD_MODE,
        "source": packaging.source_state_document(source),
        "prebuild_source": packaging.source_state_document(source),
        "pinned_build_inputs": {
            "flutter_version": packaging.read_flutter_version(ROOT),
            "android_gradle_plugin": packaging.read_android_gradle_plugin_version(ROOT),
            "rust_channel": packaging.read_rust_channel(ROOT),
            "native_profile": "release",
            "native_features": "default",
            "basis": "repository pins; Flutter version is not recoverable from the APK",
        },
    }


def _valid_source(*, dirty: bool = False) -> packaging.SourceState:
    return packaging.SourceState(
        revision=REVISION,
        dirty=dirty,
        fingerprint=FINGERPRINT,
        changed_path_count=3 if dirty else 0,
    )


def _valid_expected() -> packaging.ExpectedArtifact:
    version_name, version_code = packaging.read_pubspec_version(ROOT)
    return packaging.ExpectedArtifact(
        application_id=packaging.QUALIFICATION_APPLICATION_ID,
        version_code=version_code,
        version_name=version_name,
        signer_sha256=SIGNER_SHA256,
    )


def _valid_facts(
    source: packaging.SourceState | None = None,
) -> packaging.ApkFacts:
    source = source or _valid_source()
    version_name, version_code = packaging.read_pubspec_version(ROOT)
    return packaging.ApkFacts(
        path=Path("flutter/build/qualification/argus-qualification.apk"),
        sha256=QUALIFICATION_APK_SHA256,
        size_bytes=4096,
        entries=(
            packaging.BRIDGE_LIBRARY,
            packaging.KEYRING_LIBRARY,
            "lib/arm64-v8a/libsevenz_rust2-test.so",
            packaging.FLUTTER_APP_LIBRARY,
            packaging.FLUTTER_ENGINE_LIBRARY,
            "assets/qualification-build.json",
        ),
        badging=packaging.BadgingFacts(
            package_id=packaging.QUALIFICATION_APPLICATION_ID,
            version_code=version_code,
            version_name=version_name,
            min_sdk=packaging.MINIMUM_SDK,
            target_sdk=36,
            debuggable_line=False,
            launchable_activity=packaging.EXPECTED_MAIN_ACTIVITY,
            native_codes=("arm64-v8a",),
        ),
        manifest=_valid_manifest(),
        signatures=packaging.SignatureFacts(
            verified=True,
            schemes=("v2", "v3"),
            signer_count=1,
            certificate_sha256=SIGNER_SHA256,
        ),
        alignment_ok=True,
        flutter_release=packaging.FlutterReleaseFacts(
            libapp_present=True,
            libflutter_present=True,
            vmservice_snapshot_present=False,
            kernel_blob_present=False,
            isolate_snapshot_present=False,
            vm_snapshot_present=False,
        ),
        native_libraries={
            packaging.BRIDGE_LIBRARY: packaging.NativeLibraryFacts(
                path=packaging.BRIDGE_LIBRARY,
                sha256=BRIDGE_SHA256,
                size_bytes=101,
                elf=_elf(),
            ),
            packaging.KEYRING_LIBRARY: packaging.NativeLibraryFacts(
                path=packaging.KEYRING_LIBRARY,
                sha256=KEYRING_SHA256,
                size_bytes=202,
                elf=_elf(),
            ),
            "lib/arm64-v8a/libsevenz_rust2-test.so": packaging.NativeLibraryFacts(
                path="lib/arm64-v8a/libsevenz_rust2-test.so",
                sha256=SEVENZ_SHA256,
                size_bytes=303,
                elf=_elf(),
            ),
        },
        build_record=_valid_record(source),
        apk_metadata={
            "appMetadataVersion": "1.1",
            "androidGradlePluginVersion": packaging.read_android_gradle_plugin_version(
                ROOT
            ),
        },
        provider_paths=(("files-path", "diagnostics", "argus/diagnostics/"),),
        provider_paths_resource="xml/argus_file_paths",
    )


def _with_observer_measurement_jni_symbol(
    facts: packaging.ApkFacts,
) -> packaging.ApkFacts:
    native_libraries = dict(facts.native_libraries)
    library = native_libraries[packaging.BRIDGE_LIBRARY]
    library_fields = vars(library).copy()
    library_fields["observer_measurement_jni_symbols"] = (
        "Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeRun",
    )
    native_libraries[packaging.BRIDGE_LIBRARY] = SimpleNamespace(**library_fields)
    return replace(facts, native_libraries=native_libraries)


def _valid_release_expected() -> packaging.ExpectedArtifact:
    version_name, version_code = packaging.read_pubspec_version(ROOT)
    return packaging.ExpectedArtifact(
        application_id=packaging.ORDINARY_APPLICATION_ID,
        version_code=version_code,
        version_name=version_name,
        signer_sha256=SIGNER_SHA256,
    )


def _valid_release_output_metadata() -> dict[str, object]:
    expected = _valid_release_expected()
    return {
        "version": 3,
        "artifactType": {"type": "APK", "kind": "Directory"},
        "applicationId": expected.application_id,
        "variantName": "release",
        "elements": [
            {
                "type": "SINGLE",
                "filters": [],
                "attributes": [],
                "versionCode": expected.version_code,
                "versionName": expected.version_name,
                "outputFile": "app-release.apk",
            }
        ],
    }


def _valid_release_facts(
    source: packaging.SourceState | None = None,
) -> packaging.ApkFacts:
    facts = _valid_facts(source)
    return replace(
        facts,
        path=Path("flutter/build/app/outputs/apk/release/app-release.apk"),
        entries=tuple(
            entry
            for entry in facts.entries
            if entry != "assets/qualification-build.json"
        ),
        badging=replace(
            facts.badging,
            package_id=packaging.ORDINARY_APPLICATION_ID,
        ),
        build_record={},
    )


def _valid_comparison(facts: packaging.ApkFacts) -> packaging.ComparisonFacts:
    return packaging.ComparisonFacts(
        path=Path("flutter/build/app/outputs/flutter-apk/app-release.apk"),
        sha256=RELEASE_APK_SHA256,
        size_bytes=8192,
        package_id=packaging.ORDINARY_APPLICATION_ID,
        version_code=facts.badging.version_code,
        version_name=facts.badging.version_name,
        debuggable=False,
        signatures=packaging.SignatureFacts(
            verified=True,
            schemes=("v2", "v3"),
            signer_count=1,
            certificate_sha256="6" * 64,
        ),
        flutter_release=replace(facts.flutter_release),
        native_libraries=dict(facts.native_libraries),
        revision=REVISION,
    )


class ArtifactValidationTests(unittest.TestCase):
    def assertRejected(self, facts: packaging.ApkFacts, expected_message: str) -> None:
        errors = packaging.validate_artifact(
            facts,
            _valid_expected(),
            _valid_native(_valid_source()),
            _valid_source(),
            ROOT,
        )
        self.assertTrue(errors)
        self.assertTrue(
            any(expected_message in error for error in errors),
            msg=f"expected {expected_message!r} in {errors!r}",
        )

    def test_valid_artifact_has_no_errors(self) -> None:
        self.assertEqual(
            packaging.validate_artifact(
                _valid_facts(),
                _valid_expected(),
                _valid_native(_valid_source()),
                _valid_source(),
                ROOT,
            ),
            [],
        )

    def test_rejects_observer_measurement_dex_class(self) -> None:
        facts = replace(
            _valid_facts(),
            dex_classes=(
                "Lcom/argusromtoolkit/argus/ObserverMeasurementNative;",
            ),
        )

        self.assertRejected(facts, "prohibited measurement class")

    def test_rejects_observer_measurement_asset(self) -> None:
        asset = "assets/observer-measurement-native-build.json"
        facts = replace(
            _valid_facts(),
            entries=(*_valid_facts().entries, asset),
            measurement_assets=(asset,),
        )

        self.assertRejected(facts, "prohibited measurement asset or record")

    def test_rejects_observer_measurement_jni_symbol(self) -> None:
        self.assertRejected(
            _with_observer_measurement_jni_symbol(_valid_facts()),
            "ObserverMeasurementNative JNI symbol",
        )

    def test_omitted_debuggable_attribute_is_effectively_false(self) -> None:
        facts = replace(
            _valid_facts(),
            manifest=replace(_valid_manifest(), debuggable=None),
        )
        self.assertEqual(
            packaging.validate_artifact(
                facts,
                _valid_expected(),
                _valid_native(_valid_source()),
                _valid_source(),
                ROOT,
            ),
            [],
        )

    def test_rejects_wrong_identity_version_and_signer(self) -> None:
        facts = replace(
            _valid_facts(),
            badging=replace(
                _valid_facts().badging,
                package_id=packaging.ORDINARY_APPLICATION_ID,
                version_code=999,
                version_name="9.9.9",
            ),
            signatures=replace(
                _valid_facts().signatures,
                certificate_sha256="0" * 64,
            ),
        )
        errors = packaging.validate_artifact(
            facts,
            _valid_expected(),
            _valid_native(_valid_source()),
            _valid_source(),
            ROOT,
        )
        for expected in (
            "application ID mismatch",
            "versionCode mismatch",
            "versionName mismatch",
            "signer certificate fingerprint mismatch",
        ):
            self.assertIn(expected, "\n".join(errors))

    def test_rejects_effectively_debuggable_artifacts(self) -> None:
        self.assertRejected(
            replace(
                _valid_facts(),
                badging=replace(_valid_facts().badging, debuggable_line=True),
            ),
            "badging reports a debuggable application",
        )
        self.assertRejected(
            replace(
                _valid_facts(),
                manifest=replace(_valid_manifest(), debuggable=True),
            ),
            "merged manifest is effectively debuggable",
        )

    def test_rejects_wrong_activity_service_provider_and_exported_flags(self) -> None:
        manifest = _valid_manifest()
        wrong_activity = replace(
            manifest.activities[0],
            exported=False,
            intent_actions=(),
            intent_categories=(),
        )
        self.assertRejected(
            replace(
                _valid_facts(),
                manifest=replace(manifest, activities=(wrong_activity,)),
            ),
            "launch Activity",
        )
        wrong_service = replace(manifest.services[0], exported=True)
        self.assertRejected(
            replace(
                _valid_facts(),
                manifest=replace(manifest, services=(wrong_service,)),
            ),
            "foreground Service is exported",
        )
        wrong_provider = replace(
            manifest.providers[0],
            authorities=(packaging.ORDINARY_APPLICATION_ID + ".diagnostics",),
            exported=True,
        )
        providers = (wrong_provider, manifest.providers[1])
        self.assertRejected(
            replace(
                _valid_facts(),
                manifest=replace(manifest, providers=providers),
            ),
            "FileProvider authority mismatch",
        )

    def test_rejects_extra_packaged_permission(self) -> None:
        manifest = _valid_manifest()
        permissions = frozenset(
            set(manifest.permissions) | {"android.permission.INTERNET"}
        )
        self.assertRejected(
            replace(
                _valid_facts(),
                manifest=replace(manifest, permissions=permissions),
            ),
            "packaged Android permission inventory mismatch",
        )

    def test_rejects_file_provider_without_uri_grants(self) -> None:
        manifest = _valid_manifest()
        for value in (False, None):
            with self.subTest(grant_uri_permissions=value):
                provider = replace(
                    manifest.providers[0], grant_uri_permissions=value
                )
                self.assertRejected(
                    replace(
                        _valid_facts(),
                        manifest=replace(
                            manifest,
                            providers=(provider, manifest.providers[1]),
                        ),
                    ),
                    "FileProvider does not grant URI permissions",
                )

    def test_rejects_wrong_file_provider_path_mapping(self) -> None:
        variants = {
            "wrong name": ("files-path", "shared", "argus/diagnostics/"),
            "missing name": ("files-path", "", "argus/diagnostics/"),
            "wrong path": ("files-path", "diagnostics", "argus/other/"),
        }
        for label, mapping in variants.items():
            with self.subTest(label=label):
                self.assertRejected(
                    replace(_valid_facts(), provider_paths=(mapping,)),
                    "FileProvider paths do not expose the diagnostics directory",
                )

    def test_rejects_rust_workspace_version_mismatch(self) -> None:
        facts = _valid_facts()
        self.assertRejected(
            replace(
                facts,
                badging=replace(facts.badging, version_name="9.9.9"),
            ),
            "Rust workspace version does not match qualification versionName",
        )

    def test_rejects_native_library_debug_sections(self) -> None:
        facts = _valid_facts()
        bridge = replace(
            facts.native_libraries[packaging.BRIDGE_LIBRARY],
            debug_sections=(".debug_info", ".debug_line"),
        )
        self.assertRejected(
            replace(
                facts,
                native_libraries={
                    **facts.native_libraries,
                    packaging.BRIDGE_LIBRARY: bridge,
                },
            ),
            "native library contains unexpected ELF debug sections",
        )

    def test_rejects_missing_embedded_source_dirty_state(self) -> None:
        facts = _valid_facts()
        record = json.loads(json.dumps(facts.build_record))
        del record["source"]["dirty"]
        self.assertRejected(
            replace(facts, build_record=record),
            "embedded build record source dirty-state mismatch",
        )

    def test_rejects_missing_abi_and_wrong_elf_architecture(self) -> None:
        facts = _valid_facts()
        missing = dict(facts.native_libraries)
        del missing[packaging.BRIDGE_LIBRARY]
        self.assertRejected(
            replace(facts, native_libraries=missing),
            "missing native library",
        )

        x86 = packaging.NativeLibraryFacts(
            path="lib/x86_64/libargus_bridge.so",
            sha256=BRIDGE_SHA256,
            size_bytes=101,
            elf=_elf(62),
        )
        self.assertRejected(
            replace(
                facts,
                entries=(*facts.entries, x86.path),
                native_libraries={**facts.native_libraries, x86.path: x86},
            ),
            "unexpected native ABI packaging",
        )

        wrong_machine = packaging.NativeLibraryFacts(
            path=packaging.KEYRING_LIBRARY,
            sha256=KEYRING_SHA256,
            size_bytes=202,
            elf=_elf(62),
        )
        self.assertRejected(
            replace(
                facts,
                native_libraries={
                    packaging.BRIDGE_LIBRARY: facts.native_libraries[
                        packaging.BRIDGE_LIBRARY
                    ],
                    packaging.KEYRING_LIBRARY: wrong_machine,
                },
            ),
            "ELF machine is not AArch64",
        )

    def test_rejects_native_profile_features_hash_and_source_provenance(self) -> None:
        source = _valid_source()
        native = _valid_native(source)
        facts = _valid_facts(source)
        scenarios = (
            (replace(native, profile="debug"), "native build profile is not release"),
            (
                replace(native, command=tuple(arg for arg in native.command if arg != "--release")),
                "Cargo command did not request the release profile",
            ),
            (replace(native, features="qualification"), "production-default features"),
            (replace(native, rust_toolchain="unexpected"), "different Rust toolchain"),
            (replace(native, rustc_version="rustc unexpected"), "rustc version"),
            (replace(native, cargo_ndk_version="cargo-ndk 0.0.0"), "cargo-ndk version"),
            (replace(native, cargo_ndk_platform="29"), "Android API 30"),
            (replace(native, cargo_lock_sha256="0" * 64), "lockfile digest mismatch"),
            (replace(native, source_revision=OTHER_REVISION), "source revision mismatch"),
            (replace(native, source_dirty=True), "dirty state mismatch"),
            (replace(native, source_fingerprint="0" * 64), "source fingerprint mismatch"),
            (replace(native, output_directory="/private/build"), "not sanitized"),
            (
                replace(native, command=(*native.command, "/private/tool")),
                "host absolute path",
            ),
        )
        for changed_native, expected in scenarios:
            with self.subTest(expected=expected):
                errors = packaging.validate_artifact(
                    facts,
                    _valid_expected(),
                    changed_native,
                    source,
                    ROOT,
                )
                self.assertIn(expected, "\n".join(errors))

        bad_hashes = dict(native.libraries)
        bad_hashes[packaging.BRIDGE_LIBRARY] = packaging.DeclaredLibrary(
            "0" * 64,
            101,
        )
        errors = packaging.validate_artifact(
            facts,
            _valid_expected(),
            replace(native, libraries=bad_hashes),
            source,
            ROOT,
        )
        self.assertTrue(any("native library hash mismatch" in error for error in errors))

        missing_declaration = dict(native.libraries)
        del missing_declaration[packaging.KEYRING_LIBRARY]
        errors = packaging.validate_artifact(
            facts,
            _valid_expected(),
            replace(native, libraries=missing_declaration),
            source,
            ROOT,
        )
        self.assertTrue(
            any("native build metadata is missing" in error for error in errors)
        )

    def test_rejects_debug_profile_and_build_record_source_mismatch(self) -> None:
        facts = _valid_facts()
        debug_payload = replace(
            facts.flutter_release,
            libapp_present=False,
            kernel_blob_present=True,
            isolate_snapshot_present=True,
        )
        self.assertRejected(
            replace(facts, flutter_release=debug_payload),
            "Flutter Release AOT payload",
        )

        profile_record = dict(facts.build_record)
        profile_record["flutter_build_mode"] = "profile"
        self.assertRejected(
            replace(facts, build_record=profile_record),
            "embedded build record Flutter mode mismatch",
        )

        stale_record = json.loads(json.dumps(facts.build_record))
        stale_record["source"]["revision"] = OTHER_REVISION
        stale_record["source"]["fingerprint"] = "0" * 64
        self.assertRejected(
            replace(facts, build_record=stale_record),
            "embedded build record source",
        )

    def test_rejects_non_release_payload_and_invalid_signature(self) -> None:
        self.assertRejected(
            replace(
                _valid_facts(),
                signatures=replace(
                    _valid_facts().signatures,
                    verified=False,
                    signer_count=2,
                ),
            ),
            "APK signature is not valid",
        )
        self.assertRejected(
            replace(
                _valid_facts(),
                flutter_release=replace(
                    _valid_facts().flutter_release,
                    vm_snapshot_present=True,
                ),
            ),
            "Flutter Release AOT payload",
        )

    def test_rejects_profile_vm_service_snapshot_payload(self) -> None:
        facts = _valid_facts()
        profile = packaging.NativeLibraryFacts(
            path=packaging.FLUTTER_VMSERVICE_LIBRARY,
            sha256="8" * 64,
            size_bytes=404,
            elf=_elf(),
        )
        self.assertRejected(
            replace(
                facts,
                entries=(*facts.entries, packaging.FLUTTER_VMSERVICE_LIBRARY),
                flutter_release=replace(
                    facts.flutter_release,
                    vmservice_snapshot_present=True,
                ),
                native_libraries={**facts.native_libraries, profile.path: profile},
            ),
            "Flutter Release AOT payload",
        )

    def test_rejects_extra_stale_native_library(self) -> None:
        facts = _valid_facts()
        stale_path = "lib/arm64-v8a/libsevenz_rust2-c212e587417b8188.so"
        stale = packaging.NativeLibraryFacts(
            path=stale_path,
            sha256="9" * 64,
            size_bytes=505,
            elf=_elf(),
        )
        self.assertRejected(
            replace(
                facts,
                entries=(*facts.entries, stale_path),
                native_libraries={**facts.native_libraries, stale_path: stale},
            ),
            "packaged native library is not declared",
        )

    def test_rejects_wrong_elf_class_and_endianness(self) -> None:
        facts = _valid_facts()
        for elf, expected in (
            (
                replace(
                    facts.native_libraries[packaging.BRIDGE_LIBRARY].elf,
                    elf_class=1,
                ),
                "is not ELF64",
            ),
            (
                replace(
                    facts.native_libraries[packaging.BRIDGE_LIBRARY].elf,
                    little_endian=False,
                ),
                "is not little-endian",
            ),
        ):
            with self.subTest(expected=expected):
                library = replace(
                    facts.native_libraries[packaging.BRIDGE_LIBRARY],
                    elf=elf,
                )
                self.assertRejected(
                    replace(
                        facts,
                        native_libraries={
                            **facts.native_libraries,
                            packaging.BRIDGE_LIBRARY: library,
                        },
                    ),
                    expected,
                )

    def test_rejects_duplicate_provider_authority(self) -> None:
        manifest = _valid_manifest()
        duplicate = replace(
            manifest.providers[1],
            authorities=(
                packaging.QUALIFICATION_APPLICATION_ID + ".diagnostics",
                packaging.QUALIFICATION_APPLICATION_ID + ".androidx-startup",
            ),
        )
        self.assertRejected(
            replace(
                _valid_facts(),
                manifest=replace(
                    manifest,
                    providers=(manifest.providers[0], duplicate),
                ),
            ),
            "provider authorities are not unique",
        )

    def test_rejects_apk_metadata_and_prebuild_source_mismatch(self) -> None:
        facts = _valid_facts()
        self.assertRejected(
            replace(
                facts,
                apk_metadata={
                    **facts.apk_metadata,
                    "androidGradlePluginVersion": "0.0.0",
                },
            ),
            "APK build metadata Android Gradle Plugin version mismatch",
        )
        errors = packaging.validate_artifact(
            facts,
            _valid_expected(),
            _valid_native(_valid_source()),
            _valid_source(),
            ROOT,
            prebuild_source=replace(_valid_source(), fingerprint="0" * 64),
        )
        self.assertIn("pre-build snapshot", "\n".join(errors))


class ApkInspectionTests(unittest.TestCase):
    def test_qualification_inspection_collects_measurement_dex_and_assets(self) -> None:
        measurement_class = (
            "Lcom/argusromtoolkit/argus/ObserverMeasurementNative;"
        )
        named_asset = "assets/observer-measurement-native-build.json"
        disguised_record = "assets/build-info.json"
        success = subprocess.CompletedProcess([], 0, "", "")
        manifest = _valid_manifest()
        providers = list(manifest.providers)
        file_provider_index = next(
            index
            for index, provider in enumerate(providers)
            if provider.name == packaging.EXPECTED_FILE_PROVIDER
        )
        providers[file_provider_index] = replace(
            providers[file_provider_index],
            meta_data_resources=(
                ("android.support.FILE_PROVIDER_PATHS", "@0x7f010000"),
            ),
        )
        manifest = replace(manifest, providers=tuple(providers))

        with tempfile.TemporaryDirectory() as directory:
            apk = Path(directory) / "qualification.apk"
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr("classes.dex", _dex_with_class(measurement_class))
                archive.writestr(named_asset, b"{}")
                archive.writestr(
                    disguised_record,
                    b'{"observerMeasurement":{"schema_version":1}}',
                )
                archive.writestr(
                    "assets/qualification-build.json", b'{"schema_version":1}'
                )

            with (
                mock.patch.object(packaging, "_run_tool", return_value=success),
                mock.patch.object(
                    packaging, "parse_badging", return_value=_valid_facts().badging
                ),
                mock.patch.object(packaging, "parse_xmltree", return_value=object()),
                mock.patch.object(packaging, "manifest_facts", return_value=manifest),
                mock.patch.object(
                    packaging,
                    "parse_apksigner_output",
                    return_value=_valid_facts().signatures,
                ),
                mock.patch.object(
                    packaging,
                    "_resolve_resource_file",
                    return_value=("xml/argus_file_paths", "file_paths.xml"),
                ),
                mock.patch.object(
                    packaging,
                    "_provider_paths",
                    return_value=(("files-path", "diagnostics", "argus/diagnostics/"),),
                ),
            ):
                facts = packaging.inspect_apk(
                    apk,
                    {
                        "aapt2": Path("aapt2"),
                        "apksigner": Path("apksigner"),
                        "zipalign": Path("zipalign"),
                    },
                )

        self.assertEqual(facts.dex_classes, (measurement_class,))
        self.assertEqual(
            set(facts.measurement_assets), {named_asset, disguised_record}
        )


class ReleaseArtifactValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.source = _valid_source()
        self.facts = _valid_release_facts(self.source)
        self.native = _valid_native(self.source)
        self.expected = _valid_release_expected()
        self.output_metadata = _valid_release_output_metadata()

    def validate(
        self,
        *,
        facts: packaging.ApkFacts | None = None,
        native: packaging.NativeMetadata | None = None,
        expected: packaging.ExpectedArtifact | None = None,
        output_metadata: dict[str, object] | None = None,
        current_source: packaging.SourceState | None = None,
    ) -> list[str]:
        return packaging.validate_release_artifact(
            facts or self.facts,
            expected or self.expected,
            native or self.native,
            ROOT,
            output_metadata or self.output_metadata,
            current_source or self.source,
        )

    def test_accepts_production_release_identity_and_gradle_output(self) -> None:
        self.assertEqual(self.validate(), [])

    def test_rejects_observer_measurement_manifest_component(self) -> None:
        component = _component(
            "activity",
            "com.argusromtoolkit.argus.ObserverMeasurementActivity",
            exported=False,
        )
        facts = replace(
            self.facts,
            manifest=replace(
                self.facts.manifest,
                activities=(*self.facts.manifest.activities, component),
            ),
        )

        errors = self.validate(facts=facts)

        self.assertTrue(
            any("prohibited measurement component" in error for error in errors),
            msg=errors,
        )

    def test_rejects_observer_measurement_dex_class(self) -> None:
        descriptor = (
            "Lcom/argusromtoolkit/observermeasurement/ObserverResourceBenchmark;"
        )
        with tempfile.TemporaryDirectory() as directory:
            apk = Path(directory) / "measurement.apk"
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr("classes.dex", _dex_with_class(descriptor))
            classes = packaging._dex_class_descriptors(apk, ("classes.dex",))

        errors = self.validate(facts=replace(self.facts, dex_classes=classes))

        self.assertTrue(
            any("prohibited measurement class" in error for error in errors),
            msg=errors,
        )

    def test_rejects_measurement_assets_and_embedded_records(self) -> None:
        named_asset = "assets/observer-measurement-native-build.json"
        disguised_record = "assets/build-info.json"
        with tempfile.TemporaryDirectory() as directory:
            apk = Path(directory) / "measurement.apk"
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr(named_asset, b"{}")
                archive.writestr(
                    disguised_record,
                    b'{"observerMeasurement":{"schema_version":1}}',
                )
            measurement_assets = packaging._release_measurement_assets(
                apk,
                (named_asset, disguised_record),
            )

        facts = replace(
            self.facts,
            entries=(*self.facts.entries, named_asset, disguised_record),
            measurement_assets=measurement_assets,
        )
        errors = self.validate(facts=facts)

        self.assertTrue(
            any("prohibited measurement asset or record" in error for error in errors),
            msg=errors,
        )

    def test_rejects_observer_measurement_jni_symbol(self) -> None:
        errors = self.validate(
            facts=_with_observer_measurement_jni_symbol(self.facts)
        )

        self.assertTrue(
            any("ObserverMeasurementNative JNI symbol" in error for error in errors),
            msg=errors,
        )

    def test_rejects_embedded_qualification_build_record(self) -> None:
        facts = replace(
            self.facts,
            entries=(*self.facts.entries, "assets/qualification-build.json"),
            build_record={"schema_version": 1},
        )

        errors = self.validate(facts=facts)

        self.assertTrue(
            any("qualification build record" in error for error in errors),
            msg=errors,
        )

    def test_release_admission_requires_exact_current_source_binding(self) -> None:
        changed_source_states = (
            replace(self.source, revision=OTHER_REVISION),
            replace(self.source, dirty=True),
            replace(self.source, fingerprint="f" * 64),
        )
        expected_errors = (
            "source revision does not match current source",
            "source dirty state does not match current source",
            "source fingerprint does not match current source",
        )
        for current_source, expected_error in zip(
            changed_source_states,
            expected_errors,
            strict=True,
        ):
            with self.subTest(expected_error=expected_error):
                self.assertIn(
                    expected_error,
                    "\n".join(self.validate(current_source=current_source)),
                )

    def test_release_admission_accepts_a_matching_dirty_source_state(self) -> None:
        dirty_source = replace(self.source, dirty=True, fingerprint="d" * 64)
        matching_native = replace(
            self.native,
            source_dirty=True,
            source_fingerprint=dirty_source.fingerprint,
        )
        self.assertEqual(
            self.validate(native=matching_native, current_source=dirty_source),
            [],
        )

    def test_rejects_flutter_profile_payload_for_release_admission(self) -> None:
        profile_payload = replace(
            self.facts,
            flutter_release=replace(
                self.facts.flutter_release,
                vmservice_snapshot_present=True,
            ),
        )

        self.assertFalse(profile_payload.flutter_release.release_payload)
        errors = self.validate(facts=profile_payload)
        self.assertIn(
            "APK does not contain a Flutter Release AOT payload",
            "\n".join(errors),
        )

    def test_rejects_measurement_package_and_variant_metadata(self) -> None:
        measurement = replace(
            self.facts,
            badging=replace(
                self.facts.badging,
                package_id=packaging.ORDINARY_APPLICATION_ID
                + ".observermeasurement",
            ),
        )
        self.assertIn(
            "application ID mismatch",
            "\n".join(self.validate(facts=measurement)),
        )
        wrong_variant = dict(self.output_metadata, variantName="observerMeasurement")
        self.assertIn(
            "Gradle output is not the Release variant",
            "\n".join(self.validate(output_metadata=wrong_variant)),
        )

    def test_rejects_non_release_gradle_application_identity_and_output_name(self) -> None:
        wrong_application = dict(
            self.output_metadata,
            applicationId=packaging.ORDINARY_APPLICATION_ID + ".qualification",
        )
        self.assertIn(
            "Gradle output application ID mismatch",
            "\n".join(self.validate(output_metadata=wrong_application)),
        )
        element = self.output_metadata["elements"][0]
        wrong_name = {
            **self.output_metadata,
            "elements": [{**element, "outputFile": "app-observerMeasurement.apk"}],
        }
        self.assertIn(
            "Gradle output APK name mismatch",
            "\n".join(self.validate(output_metadata=wrong_name)),
        )

    def test_rejects_mismatched_embedded_gradle_metadata(self) -> None:
        bad_facts = replace(
            self.facts,
            apk_metadata={
                **self.facts.apk_metadata,
                "androidGradlePluginVersion": "0.0",
            },
        )
        self.assertIn(
            "APK build metadata Android Gradle Plugin version mismatch",
            "\n".join(self.validate(facts=bad_facts)),
        )

    def test_rejects_filtered_or_non_single_gradle_outputs(self) -> None:
        element = self.output_metadata["elements"][0]
        filtered = {
            **self.output_metadata,
            "elements": [{**element, "filters": [{"filterType": "ABI", "value": "x86"}]}],
        }
        self.assertIn(
            "Gradle Release output has APK filters",
            "\n".join(self.validate(output_metadata=filtered)),
        )
        split = {
            **self.output_metadata,
            "elements": [{**element, "type": "SPLIT"}],
        }
        self.assertIn(
            "Gradle Release output is not a single APK",
            "\n".join(self.validate(output_metadata=split)),
        )

    def test_rejects_measurement_cargo_feature_record_and_command(self) -> None:
        recorded_feature = replace(self.native, features="observer-measurement")
        self.assertIn(
            "production-default Cargo features",
            "\n".join(self.validate(native=recorded_feature)),
        )
        hidden_feature = replace(
            self.native,
            command=(*self.native.command, "--features", "observer-measurement"),
        )
        self.assertIn(
            "Cargo command selected non-default features",
            "\n".join(self.validate(native=hidden_feature)),
        )

    def test_rejects_native_library_hash_mismatch(self) -> None:
        libraries = dict(self.native.libraries)
        libraries[packaging.BRIDGE_LIBRARY] = packaging.DeclaredLibrary(
            "0" * 64,
            libraries[packaging.BRIDGE_LIBRARY].size_bytes,
        )
        self.assertIn(
            "native library hash mismatch",
            "\n".join(self.validate(native=replace(self.native, libraries=libraries))),
        )

    def test_requires_a_matching_independent_signer_reference(self) -> None:
        missing = replace(self.expected, signer_sha256="")
        self.assertIn(
            "independent Release signer SHA-256 reference is invalid",
            "\n".join(self.validate(expected=missing)),
        )
        wrong = replace(self.expected, signer_sha256="0" * 64)
        self.assertIn(
            "APK signer certificate fingerprint mismatch",
            "\n".join(self.validate(expected=wrong)),
        )


class ReleaseBuildRecordTests(unittest.TestCase):
    def test_release_record_binds_apk_and_both_metadata_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            apk = root / "app-release.apk"
            native_metadata = root / "native-build.json"
            gradle_metadata = root / "output-metadata.json"
            payloads = {
                apk: b"validated release APK",
                native_metadata: b"validated native metadata",
                gradle_metadata: b"validated Gradle metadata",
            }
            for path, content in payloads.items():
                path.write_bytes(content)

            record = packaging.release_build_record(
                apk=apk,
                native_metadata=native_metadata,
                gradle_output_metadata=gradle_metadata,
                source=_valid_source(dirty=True),
                root=root,
            )

        artifacts = record["artifacts"]
        for name, path in (
            ("apk", apk),
            ("native_metadata", native_metadata),
            ("gradle_output_metadata", gradle_metadata),
        ):
            with self.subTest(name=name):
                self.assertEqual(
                    artifacts[name]["sha256"],
                    hashlib.sha256(payloads[path]).hexdigest(),
                )
                self.assertEqual(artifacts[name]["size_bytes"], len(payloads[path]))
                self.assertEqual(artifacts[name]["path"], path.name)


class ReleaseVerifierCommandTests(unittest.TestCase):
    def test_release_command_uses_no_keytool_and_allows_no_qualification_record(self) -> None:
        source = _valid_source()
        facts = _valid_release_facts(source)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            native_metadata = root / "native-build.json"
            native_metadata.write_text(
                json.dumps(_valid_native_json(source)),
                encoding="utf-8",
            )
            gradle_metadata = root / "output-metadata.json"
            gradle_metadata.write_text(
                json.dumps(_valid_release_output_metadata()),
                encoding="utf-8",
            )
            arguments = argparse.Namespace(
                root=str(ROOT),
                apk=str(root / "app-release.apk"),
                native_metadata=str(native_metadata),
                gradle_output_metadata=str(gradle_metadata),
                expected_signer_sha256=SIGNER_SHA256,
                aapt2=None,
                apksigner=None,
                zipalign=None,
            )
            tools = {
                "aapt2": Path("/usr/bin/true"),
                "apksigner": Path("/usr/bin/true"),
                "zipalign": Path("/usr/bin/true"),
            }
            with (
                mock.patch.object(
                    packaging,
                    "resolve_tools",
                    side_effect=lambda parsed, *, include_keytool: (
                        self.assertFalse(include_keytool) or tools
                    ),
                ) as resolve,
                mock.patch.object(packaging, "inspect_apk", return_value=facts) as inspect,
                mock.patch.object(
                    packaging,
                    "compute_source_state",
                    return_value=source,
                ) as source_state,
                redirect_stdout(io.StringIO()) as stdout,
            ):
                status = packaging.command_verify_release(arguments)

            self.assertEqual(status, packaging.EXIT_VALIDATED)
            self.assertIn("ARTIFACT_VALIDATED", stdout.getvalue())
            resolve.assert_called_once_with(arguments, include_keytool=False)
            inspect.assert_called_once_with(
                Path(arguments.apk).resolve(),
                tools,
                require_qualification_record=False,
            )
            source_state.assert_called_once_with(ROOT.resolve())

    def test_release_command_writes_hash_record_after_successful_validation(self) -> None:
        source = _valid_source()
        apk_bytes = b"validated release APK"
        facts = replace(
            _valid_release_facts(source),
            sha256=hashlib.sha256(apk_bytes).hexdigest(),
            size_bytes=len(apk_bytes),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            apk = root / "app-release.apk"
            apk.write_bytes(apk_bytes)
            native_metadata = root / "native-build.json"
            native_bytes = json.dumps(_valid_native_json(source)).encode()
            native_metadata.write_bytes(native_bytes)
            gradle_metadata = root / "output-metadata.json"
            gradle_bytes = json.dumps(_valid_release_output_metadata()).encode()
            gradle_metadata.write_bytes(gradle_bytes)
            release_record = root / "release-build.json"
            arguments = argparse.Namespace(
                root=str(ROOT),
                apk=str(apk),
                native_metadata=str(native_metadata),
                gradle_output_metadata=str(gradle_metadata),
                expected_signer_sha256=SIGNER_SHA256,
                release_record=str(release_record),
                aapt2=None,
                apksigner=None,
                zipalign=None,
            )
            tools = {
                "aapt2": Path("/usr/bin/true"),
                "apksigner": Path("/usr/bin/true"),
                "zipalign": Path("/usr/bin/true"),
            }
            with (
                mock.patch.object(packaging, "resolve_tools", return_value=tools),
                mock.patch.object(packaging, "inspect_apk", return_value=facts),
                mock.patch.object(packaging, "compute_source_state", return_value=source),
                redirect_stdout(io.StringIO()),
            ):
                status = packaging.command_verify_release(arguments)

            self.assertEqual(status, packaging.EXIT_VALIDATED)
            record = json.loads(release_record.read_text(encoding="utf-8"))
            self.assertEqual(
                record["artifacts"]["apk"]["sha256"],
                hashlib.sha256(apk_bytes).hexdigest(),
            )
            self.assertEqual(
                record["artifacts"]["native_metadata"]["sha256"],
                hashlib.sha256(native_bytes).hexdigest(),
            )
            self.assertEqual(
                record["artifacts"]["gradle_output_metadata"]["sha256"],
                hashlib.sha256(gradle_bytes).hexdigest(),
            )

    def test_release_command_rejects_sidecar_changed_during_validation(self) -> None:
        source = _valid_source()
        apk_bytes = b"validated release APK"
        facts = replace(
            _valid_release_facts(source),
            sha256=hashlib.sha256(apk_bytes).hexdigest(),
            size_bytes=len(apk_bytes),
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            apk = root / "app-release.apk"
            apk.write_bytes(apk_bytes)
            native_metadata = root / "native-build.json"
            native_metadata.write_text(
                json.dumps(_valid_native_json(source)),
                encoding="utf-8",
            )
            gradle_metadata = root / "output-metadata.json"
            gradle_metadata.write_text(
                json.dumps(_valid_release_output_metadata()),
                encoding="utf-8",
            )
            release_record = root / "release-build.json"
            arguments = argparse.Namespace(
                root=str(ROOT),
                apk=str(apk),
                native_metadata=str(native_metadata),
                gradle_output_metadata=str(gradle_metadata),
                expected_signer_sha256=SIGNER_SHA256,
                release_record=str(release_record),
                aapt2=None,
                apksigner=None,
                zipalign=None,
            )
            tools = {
                "aapt2": Path("/usr/bin/true"),
                "apksigner": Path("/usr/bin/true"),
                "zipalign": Path("/usr/bin/true"),
            }

            def change_sidecar_after_validation(*args: object) -> list[str]:
                gradle_metadata.write_bytes(b"changed after validation")
                return []

            with (
                mock.patch.object(packaging, "resolve_tools", return_value=tools),
                mock.patch.object(packaging, "inspect_apk", return_value=facts),
                mock.patch.object(packaging, "compute_source_state", return_value=source),
                mock.patch.object(
                    packaging,
                    "validate_release_artifact",
                    side_effect=change_sidecar_after_validation,
                ),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()) as stderr,
            ):
                status = packaging.command_verify_release(arguments)

            self.assertEqual(status, packaging.EXIT_INVALID_ARTIFACT)
            self.assertIn("changed during inspection", stderr.getvalue())
            self.assertFalse(release_record.exists())

    def test_release_command_rejects_native_metadata_for_changed_current_source(self) -> None:
        artifact_source = _valid_source()
        current_source = replace(
            artifact_source,
            dirty=True,
            fingerprint="f" * 64,
        )
        facts = _valid_release_facts(artifact_source)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            native_metadata = root / "native-build.json"
            original_native_bytes = json.dumps(
                _valid_native_json(artifact_source),
                sort_keys=True,
            ).encode()
            native_metadata.write_bytes(original_native_bytes)
            gradle_metadata = root / "output-metadata.json"
            gradle_metadata.write_text(
                json.dumps(_valid_release_output_metadata()),
                encoding="utf-8",
            )
            arguments = argparse.Namespace(
                root=str(ROOT),
                apk=str(root / "app-release.apk"),
                native_metadata=str(native_metadata),
                gradle_output_metadata=str(gradle_metadata),
                expected_signer_sha256=SIGNER_SHA256,
                aapt2=None,
                apksigner=None,
                zipalign=None,
            )
            tools = {
                "aapt2": Path("/usr/bin/true"),
                "apksigner": Path("/usr/bin/true"),
                "zipalign": Path("/usr/bin/true"),
            }
            with (
                mock.patch.object(
                    packaging,
                    "resolve_tools",
                    return_value=tools,
                ),
                mock.patch.object(packaging, "inspect_apk", return_value=facts),
                mock.patch.object(
                    packaging,
                    "compute_source_state",
                    return_value=current_source,
                ) as compute_source_state,
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                status = packaging.command_verify_release(arguments)

            self.assertEqual(status, packaging.EXIT_INVALID_ARTIFACT)
            self.assertNotIn("ARTIFACT_VALIDATED", stdout.getvalue())
            self.assertIn("source", stderr.getvalue().lower())
            compute_source_state.assert_called_once_with(ROOT.resolve())
            self.assertEqual(native_metadata.read_bytes(), original_native_bytes)

    def test_release_command_fails_closed_when_source_state_cannot_be_computed(self) -> None:
        source = _valid_source()
        facts = _valid_release_facts(source)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            native_metadata = root / "native-build.json"
            native_metadata.write_text(
                json.dumps(_valid_native_json(source)),
                encoding="utf-8",
            )
            gradle_metadata = root / "output-metadata.json"
            gradle_metadata.write_text(
                json.dumps(_valid_release_output_metadata()),
                encoding="utf-8",
            )
            arguments = argparse.Namespace(
                root=str(ROOT),
                apk=str(root / "app-release.apk"),
                native_metadata=str(native_metadata),
                gradle_output_metadata=str(gradle_metadata),
                expected_signer_sha256=SIGNER_SHA256,
                aapt2=None,
                apksigner=None,
                zipalign=None,
            )
            tools = {
                "aapt2": Path("/usr/bin/true"),
                "apksigner": Path("/usr/bin/true"),
                "zipalign": Path("/usr/bin/true"),
            }
            with (
                mock.patch.object(packaging, "resolve_tools", return_value=tools),
                mock.patch.object(packaging, "inspect_apk", return_value=facts) as inspect,
                mock.patch.object(
                    packaging,
                    "compute_source_state",
                    side_effect=packaging.VerificationError("source state unavailable"),
                ),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                status = packaging.command_verify_release(arguments)

            self.assertEqual(status, packaging.EXIT_INVALID_ARTIFACT)
            self.assertNotIn("ARTIFACT_VALIDATED", stdout.getvalue())
            self.assertIn("source state unavailable", stderr.getvalue())
            inspect.assert_not_called()


class SourceEligibilityTests(unittest.TestCase):
    def test_clean_source_is_eligible_final_artifact(self) -> None:
        facts = _valid_facts()
        errors, provisional = packaging._source_eligibility(
            facts,
            _valid_source(),
            allow_provisional=False,
            expected_revision=REVISION,
        )
        self.assertEqual(errors, [])
        self.assertFalse(provisional)

    def test_dirty_source_requires_provisional_opt_in(self) -> None:
        source = _valid_source(dirty=True)
        facts = _valid_facts(source)
        errors, provisional = packaging._source_eligibility(
            facts,
            source,
            allow_provisional=False,
            expected_revision=REVISION,
        )
        self.assertTrue(provisional)
        self.assertTrue(any("source tree is dirty" in error for error in errors))

        errors, provisional = packaging._source_eligibility(
            facts,
            source,
            allow_provisional=True,
            expected_revision=REVISION,
        )
        self.assertTrue(provisional)
        self.assertEqual(errors, [])

    def test_missing_record_dirty_state_is_provisional(self) -> None:
        facts = _valid_facts()
        record = json.loads(json.dumps(facts.build_record))
        del record["source"]["dirty"]
        errors, provisional = packaging._source_eligibility(
            replace(facts, build_record=record),
            _valid_source(),
            allow_provisional=True,
            expected_revision=REVISION,
        )
        self.assertTrue(provisional)
        self.assertTrue(
            any("no valid source dirty state" in error for error in errors)
        )

    def test_wrong_expected_revision_is_never_eligible(self) -> None:
        errors, _ = packaging._source_eligibility(
            _valid_facts(),
            _valid_source(),
            allow_provisional=True,
            expected_revision=OTHER_REVISION,
        )
        self.assertTrue(any("selected source revision" in error for error in errors))

    def test_source_fingerprint_changes_with_dirty_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _git(root, "init", "--quiet")
            tracked = root / "tracked.txt"
            tracked.write_text("first\n", encoding="utf-8")
            _git(root, "add", "tracked.txt")
            _git(root, "commit", "--quiet", "-m", "initial")

            clean = packaging.compute_source_state(root)
            self.assertFalse(clean.dirty)
            self.assertEqual(clean.changed_path_count, 0)
            self.assertEqual(len(clean.revision), 40)

            tracked.write_text("second\n", encoding="utf-8")
            changed = packaging.compute_source_state(root)
            self.assertTrue(changed.dirty)
            self.assertEqual(changed.revision, clean.revision)
            self.assertNotEqual(changed.fingerprint, clean.fingerprint)
            self.assertEqual(changed.changed_path_count, 1)

            _git(root, "config", "core.abbrev", "7")
            abbreviated_config = packaging.compute_source_state(root)
            self.assertEqual(abbreviated_config.fingerprint, changed.fingerprint)

            # The source identity describes bytes, not index placement. Staging
            # the same content must not invalidate a build captured earlier in
            # the invocation.
            _git(root, "add", "tracked.txt")
            staged = packaging.compute_source_state(root)
            self.assertTrue(staged.dirty)
            self.assertEqual(staged.fingerprint, changed.fingerprint)
            self.assertEqual(staged.changed_path_count, 1)

            untracked = root / "new.txt"
            untracked.write_text("new\n", encoding="utf-8")
            with_untracked = packaging.compute_source_state(root)
            self.assertNotEqual(with_untracked.fingerprint, changed.fingerprint)
            self.assertEqual(with_untracked.changed_path_count, 2)

            untracked.chmod(0o755)
            with_mode_change = packaging.compute_source_state(root)
            self.assertNotEqual(with_mode_change.fingerprint, with_untracked.fingerprint)
            self.assertEqual(with_mode_change.changed_path_count, 2)

    def test_source_fingerprint_excludes_checkpoint_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _git(root, "init", "--quiet")
            tracked = root / "tracked.txt"
            tracked.write_text("first\n", encoding="utf-8")
            _git(root, "add", "tracked.txt")
            _git(root, "commit", "--quiet", "-m", "initial")

            clean = packaging.compute_source_state(root)
            evidence = (
                root
                / "docs/qualification/packaging-regression-evidence"
                / "validation/report.txt"
            )
            evidence.parent.mkdir(parents=True)
            evidence.write_text("review record\n", encoding="utf-8")
            with_evidence = packaging.compute_source_state(root)
            self.assertEqual(with_evidence.fingerprint, clean.fingerprint)
            self.assertEqual(with_evidence.changed_path_count, 0)
            self.assertFalse(with_evidence.dirty)

            tracked.write_text("second\n", encoding="utf-8")
            changed = packaging.compute_source_state(root)
            evidence.write_text("updated review record\n", encoding="utf-8")
            changed_with_evidence = packaging.compute_source_state(root)
            self.assertNotEqual(changed.fingerprint, clean.fingerprint)
            self.assertEqual(changed_with_evidence.fingerprint, changed.fingerprint)
            self.assertEqual(changed_with_evidence.changed_path_count, 1)

            _git(root, "add", evidence.relative_to(root).as_posix())
            with self.assertRaisesRegex(
                packaging.VerificationError,
                "checkpoint evidence must remain outside",
            ):
                packaging.compute_source_state(root)

    def test_qualification_shell_configures_before_source_snapshot(self) -> None:
        script = (ROOT / "scripts/build_android_qualification.sh").read_text(
            encoding="utf-8"
        )
        config_only = script.index(
            "fvm flutter build apk --release --config-only "
            "--target-platform android-arm64"
        )
        source_snapshot = script.index("packaging source-state")
        gradle_package = script.index("./gradlew :app:packageQualification")

        self.assertLess(config_only, source_snapshot)
        self.assertLess(source_snapshot, gradle_package)
        self.assertIn(
            "Flutter Android configuration could not be initialized", script
        )
        self.assertNotIn("build-android-debug", script)

    def test_qualification_shell_captures_apk_baseline_before_config_only(
        self,
    ) -> None:
        script = (ROOT / "scripts/build_android_qualification.sh").read_text(
            encoding="utf-8"
        )
        config_only = script.index(
            "fvm flutter build apk --release --config-only "
            "--target-platform android-arm64"
        )
        release_baseline = script.index(
            'release_before="$(sha256_file "$RELEASE_APK")"'
        )
        release_alias_baseline = script.index(
            'release_alias_before="$(sha256_file "$RELEASE_APK_ALIAS")"'
        )
        debug_baseline = script.index(
            'debug_before="$(sha256_file "$DEBUG_APK")"'
        )
        release_checkpoint = script.index(
            'release_after_config="$(sha256_file "$RELEASE_APK")"'
        )
        release_alias_checkpoint = script.index(
            'release_alias_after_config="$(sha256_file "$RELEASE_APK_ALIAS")"'
        )
        debug_checkpoint = script.index(
            'debug_after_config="$(sha256_file "$DEBUG_APK")"'
        )

        self.assertLess(release_baseline, config_only)
        self.assertLess(release_alias_baseline, config_only)
        self.assertLess(debug_baseline, config_only)
        self.assertLess(config_only, release_checkpoint)
        self.assertLess(config_only, release_alias_checkpoint)
        self.assertLess(config_only, debug_checkpoint)

    def test_qualification_shell_fails_closed_when_config_only_fails(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, environment = _qualification_shell_environment(
                root, "exit 42"
            )
            result = subprocess.run(
                ["bash", str(script)],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(
                "Flutter Android configuration could not be initialized",
                result.stderr,
            )

    def test_qualification_shell_fails_when_config_only_mutates_apk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release_apk = (
                root
                / "flutter"
                / "build"
                / "app"
                / "outputs"
                / "flutter-apk"
                / "app-release.apk"
            )
            release_apk.parent.mkdir(parents=True)
            release_apk.write_bytes(b"preserved release bytes")
            script, environment = _qualification_shell_environment(
                root,
                'printf "mutated" >> "$QUALIFICATION_TEST_APK"',
            )
            environment["QUALIFICATION_TEST_APK"] = str(release_apk)
            result = subprocess.run(
                ["bash", str(script)],
                cwd=root,
                env=environment,
                capture_output=True,
                text=True,
                check=False,
            )

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(
                "Flutter configuration-only changed the existing generic "
                "Release APK alias",
                result.stderr,
            )

    def test_kotlin_session_state_is_ignored_but_source_changes_are_not(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _git(root, "init", "--quiet")
            flutter = root / "flutter"
            android = flutter / "android"
            android.mkdir(parents=True)
            (flutter / ".gitignore").write_bytes(
                (ROOT / "flutter/.gitignore").read_bytes()
            )
            tracked = android / "Tracked.kt"
            tracked.write_text("class Tracked\n", encoding="utf-8")
            _git(root, "add", ".")
            _git(root, "commit", "--quiet", "-m", "initial")

            clean = packaging.compute_source_state(root)
            session = android / ".kotlin/sessions/build-daemon.salive"
            session.parent.mkdir(parents=True)
            session.write_text("session\n", encoding="utf-8")
            ignored = subprocess.run(
                ["git", "check-ignore", "-v", str(session.relative_to(root))],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("/android/.kotlin/", ignored.stdout)
            self.assertEqual(packaging.compute_source_state(root), clean)

            tracked.write_text("class TrackedChanged\n", encoding="utf-8")
            changed = packaging.compute_source_state(root)
            self.assertNotEqual(changed.fingerprint, clean.fingerprint)
            self.assertEqual(changed.changed_path_count, 1)

            untracked = android / "NewSource.kt"
            untracked.write_text("class NewSource\n", encoding="utf-8")
            with_untracked = packaging.compute_source_state(root)
            self.assertNotEqual(with_untracked.fingerprint, changed.fingerprint)
            self.assertEqual(with_untracked.changed_path_count, 2)


class QualificationBuildScriptTests(unittest.TestCase):
    _FAKE_KEYTOOL = (
        "#!/bin/sh\n"
        'printf "%s\\n" "$@" > "$QUALIFICATION_TEST_KEYTOOL_ARGUMENTS"\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  if [ "$1" = "-keystore" ]; then\n'
        "    shift\n"
        '    : > "$1"\n'
        "  fi\n"
        "  shift\n"
        "done\n"
    )
    _FAKE_PYTHON = (
        "#!/bin/sh\n"
        'mode=""\n'
        'output=""\n'
        "output_next=0\n"
        'for argument in "$@"; do\n'
        '  case "$argument" in\n'
        "    source-state) mode=source ;;\n"
        "    verify) mode=verify ;;\n"
        "    --output) output_next=1; continue ;;\n"
        "  esac\n"
        '  if [ "$output_next" = 1 ]; then\n'
        '    output="$argument"\n'
        "    output_next=0\n"
        "  fi\n"
        "done\n"
        'if [ "$mode" = source ]; then\n'
        "  printf '{}\\n' > \"$output\"\n"
        'elif [ "$mode" = verify ]; then\n'
        "  printf '%s\\n' \"$@\" > \"$QUALIFICATION_TEST_VERIFY_ARGUMENTS\"\n"
        "else\n"
        "  exit 2\n"
        "fi\n"
    )
    _FAKE_GRADLEW = (
        "#!/bin/sh\n"
        'output="$PWD/../build/app/outputs/apk/qualification"\n'
        'mkdir -p "$output"\n'
        'cp "$QUALIFICATION_TEST_APK_TEMPLATE" "$output/app-qualification.apk"\n'
        'mkdir -p "$PWD/../build/native-jni/release"\n'
        "printf '{}\\n' > \"$PWD/../build/native-jni/release/native-build.json\"\n"
        'if [ "$QUALIFICATION_TEST_CREATE_RELEASE_ALIAS" = "1" ]; then\n'
        '  mkdir -p "$PWD/../build/app/outputs/flutter-apk"\n'
        '  printf "measurement alias" > "$PWD/../build/app/outputs/flutter-apk/app-release.apk"\n'
        "fi\n"
        'if [ "$QUALIFICATION_TEST_MUTATE_RELEASE_VARIANT" = "1" ]; then\n'
        '  printf "mutated" >> "$PWD/../build/app/outputs/apk/release/app-release.apk"\n'
        "fi\n"
    )

    def _write_executable(self, path: Path, body: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)

    def _minimal_bin(self, root: Path) -> Path:
        directory = root / "minimal-bin"
        directory.mkdir()
        for name in ("dirname", "mkdir", "mktemp", "mv", "rm", "rmdir"):
            source = shutil.which(name)
            self.assertIsNotNone(source, name)
            (directory / name).symlink_to(source)
        return directory

    def _shell_environment(
        self,
        root: Path,
        *,
        fvm_body: str = "exit 42",
        keytool: str = "path",
        restricted_path: bool = False,
    ) -> tuple[Path, dict[str, str], Path]:
        script, environment = _qualification_shell_environment(root, fvm_body)
        for name in (
            "ANDROID_USER_HOME",
            "ANDROID_PREFS_ROOT",
            "ANDROID_SDK_HOME",
        ):
            environment.pop(name, None)
        environment["HOME"] = str(root / "home")
        environment["JAVA_HOME"] = str(root / "missing-java-home")
        arguments_file = root / "keytool-arguments.txt"
        environment["QUALIFICATION_TEST_KEYTOOL_ARGUMENTS"] = str(arguments_file)
        if restricted_path:
            environment["PATH"] = (
                f"{root / 'bin'}{os.pathsep}{self._minimal_bin(root)}"
            )
        if keytool == "path":
            self._write_executable(root / "bin" / "keytool", self._FAKE_KEYTOOL)
        elif keytool == "java_home":
            self._write_executable(
                root / "java-home" / "bin" / "keytool", self._FAKE_KEYTOOL
            )
            environment["JAVA_HOME"] = str(root / "java-home")
        elif keytool != "absent":
            raise AssertionError(f"unknown keytool location: {keytool}")
        return script, environment, arguments_file

    def _run(
        self, script: Path, root: Path, environment: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [shutil.which("bash") or "/bin/bash", str(script)],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_resolves_debug_keystore_with_documented_precedence(self) -> None:
        cases = (
            (
                "ANDROID_USER_HOME",
                {"ANDROID_USER_HOME": "user-home"},
                Path("user-home/debug.keystore"),
            ),
            (
                "ANDROID_PREFS_ROOT",
                {"ANDROID_PREFS_ROOT": "prefs-root"},
                Path("prefs-root/.android/debug.keystore"),
            ),
            (
                "ANDROID_SDK_HOME",
                {"ANDROID_SDK_HOME": "sdk-home"},
                Path("sdk-home/.android/debug.keystore"),
            ),
            ("HOME", {}, Path("home/.android/debug.keystore")),
        )
        for label, overrides, relative_keystore in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                script, environment, arguments_file = self._shell_environment(root)
                for name, value in overrides.items():
                    environment[name] = str(root / value)
                result = self._run(script, root, environment)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(
                    "Flutter Android configuration could not be initialized",
                    result.stderr,
                )
                self.assertTrue((root / relative_keystore).is_file())
                self.assertTrue(arguments_file.is_file())

    def test_existing_debug_keystore_is_reused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, environment, arguments_file = self._shell_environment(root)
            environment["ANDROID_USER_HOME"] = str(root / "user-home")
            keystore = root / "user-home" / "debug.keystore"
            keystore.parent.mkdir(parents=True)
            keystore.write_bytes(b"existing keystore bytes")
            result = self._run(script, root, environment)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertEqual(keystore.read_bytes(), b"existing keystore bytes")
            self.assertFalse(arguments_file.exists())

    def test_java_home_keytool_creates_keystore_when_path_has_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, environment, arguments_file = self._shell_environment(
                root, keytool="java_home", restricted_path=True
            )
            environment["ANDROID_USER_HOME"] = str(root / "user-home")
            result = self._run(script, root, environment)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(
                "Flutter Android configuration could not be initialized",
                result.stderr,
            )
            self.assertTrue((root / "user-home" / "debug.keystore").is_file())
            self.assertTrue(arguments_file.is_file())

    def test_missing_keytool_fails_clearly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, environment, arguments_file = self._shell_environment(
                root, keytool="absent", restricted_path=True
            )
            environment["ANDROID_USER_HOME"] = str(root / "user-home")
            result = self._run(script, root, environment)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(
                "keytool is required for Android qualification signing",
                result.stderr,
            )
            self.assertFalse((root / "user-home" / "debug.keystore").exists())
            self.assertFalse(arguments_file.exists())

    def test_verifier_receives_resolved_debug_keystore_and_keytool(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, environment, keytool_arguments = self._shell_environment(
                root, fvm_body="exit 0", keytool="java_home"
            )
            environment["ANDROID_USER_HOME"] = str(root / "user-home")
            verify_arguments = root / "verifier-arguments.txt"
            environment["QUALIFICATION_TEST_VERIFY_ARGUMENTS"] = str(
                verify_arguments
            )
            template = root / "template.apk"
            with zipfile.ZipFile(template, "w") as archive:
                archive.writestr("assets/qualification-build.json", "{}")
            environment["QUALIFICATION_TEST_APK_TEMPLATE"] = str(template)
            self._write_executable(root / "bin" / "python3", self._FAKE_PYTHON)
            self._write_executable(
                root / "flutter" / "android" / "gradlew", self._FAKE_GRADLEW
            )
            for name in ("aapt2", "apksigner", "zipalign"):
                self._write_executable(root / "bin" / name, "#!/bin/sh\nexit 0\n")

            result = self._run(script, root, environment)

            self.assertEqual(result.returncode, 0, result.stderr)
            arguments = verify_arguments.read_text(encoding="utf-8").splitlines()
            self.assertEqual(
                Path(arguments[arguments.index("--debug-keystore") + 1]),
                (root / "user-home" / "debug.keystore").resolve(),
            )
            self.assertEqual(
                Path(arguments[arguments.index("--keytool") + 1]).resolve(),
                (root / "java-home" / "bin" / "keytool").resolve(),
            )
            self.assertTrue(keytool_arguments.is_file())

    def test_qualification_packaging_cannot_create_the_generic_release_alias(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, environment, _ = self._shell_environment(root, fvm_body="exit 0")
            environment["QUALIFICATION_TEST_CREATE_RELEASE_ALIAS"] = "1"
            template = root / "template.apk"
            with zipfile.ZipFile(template, "w") as archive:
                archive.writestr("assets/qualification-build.json", "{}")
            environment["QUALIFICATION_TEST_APK_TEMPLATE"] = str(template)
            self._write_executable(root / "bin" / "python3", self._FAKE_PYTHON)
            self._write_executable(
                root / "flutter" / "android" / "gradlew", self._FAKE_GRADLEW
            )
            for name in ("aapt2", "apksigner", "zipalign"):
                self._write_executable(root / "bin" / name, "#!/bin/sh\nexit 0\n")

            result = self._run(script, root, environment)

            alias = root / "flutter/build/app/outputs/flutter-apk/app-release.apk"
            self.assertTrue(alias.is_file())
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("qualification packaging created the generic Release APK alias", result.stderr)

    def test_qualification_packaging_preserves_existing_variant_release_apk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            release_apk = (
                root / "flutter/build/app/outputs/apk/release/app-release.apk"
            )
            release_apk.parent.mkdir(parents=True)
            release_apk.write_bytes(b"preserved variant Release bytes")
            script, environment = _qualification_shell_environment(root, "exit 0")
            environment["QUALIFICATION_TEST_MUTATE_RELEASE_VARIANT"] = "1"
            template = root / "template.apk"
            with zipfile.ZipFile(template, "w") as archive:
                archive.writestr("assets/qualification-build.json", "{}")
            environment["QUALIFICATION_TEST_APK_TEMPLATE"] = str(template)
            self._write_executable(root / "bin" / "python3", self._FAKE_PYTHON)
            self._write_executable(
                root / "flutter" / "android" / "gradlew", self._FAKE_GRADLEW
            )
            for name in ("aapt2", "apksigner", "zipalign"):
                self._write_executable(root / "bin" / name, "#!/bin/sh\nexit 0\n")

            result = self._run(script, root, environment)

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn(
                "qualification packaging changed the existing distributable Release APK",
                result.stderr,
            )


class ReleaseBuildScriptTests(unittest.TestCase):
    @staticmethod
    def _write_apk(path: Path, *, measurement: bool = False) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("lib/arm64-v8a/libargus_bridge.so", b"bridge")
            archive.writestr(
                "lib/arm64-v8a/libandroid_native_keyring_store.so",
                b"keyring",
            )
            if measurement:
                archive.writestr(
                    "assets/observer-measurement.json",
                    b'{"kind":"synthetic measurement fixture"}',
                )

    @staticmethod
    def _run(script: Path, root: Path, environment: dict[str, str]):
        return subprocess.run(
            ["bash", str(script)],
            cwd=root,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_release_admission_uses_variant_output_when_alias_contains_measurement_apk(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, environment, verifier_arguments = _release_shell_environment(root)
            build_output = root / "flutter/build/native-jni/release/generated.so"
            environment["ARGUS_TEST_BUILD_OUTPUT"] = str(build_output)
            (root / "bin/fvm").write_text(
                '#!/bin/sh\nmkdir -p "$(dirname "$ARGUS_TEST_BUILD_OUTPUT")"\n'
                'printf generated > "$ARGUS_TEST_BUILD_OUTPUT"\n',
                encoding="utf-8",
            )
            (root / "bin/fvm").chmod(0o755)
            release_output = root / "flutter/build/app/outputs/apk/release"
            variant_apk = release_output / "app-release.apk"
            gradle_metadata = release_output / "output-metadata.json"
            measurement_alias = (
                root / "flutter/build/app/outputs/flutter-apk/app-release.apk"
            )
            self._write_apk(variant_apk)
            self._write_apk(measurement_alias, measurement=True)
            gradle_metadata.parent.mkdir(parents=True, exist_ok=True)
            gradle_metadata.write_text("{}", encoding="utf-8")
            native_source = root / "flutter/build/native-jni/release/native-build.json"
            native_source.parent.mkdir(parents=True, exist_ok=True)
            native_source.write_text("{}", encoding="utf-8")

            result = self._run(script, root, environment)

            self.assertEqual(result.returncode, 0, result.stderr)
            arguments = verifier_arguments.read_text(encoding="utf-8").splitlines()
            self.assertIn("verify-release", arguments)
            self.assertEqual(
                Path(arguments[arguments.index("--apk") + 1]),
                variant_apk,
            )
            self.assertEqual(
                Path(arguments[arguments.index("--gradle-output-metadata") + 1]),
                gradle_metadata,
            )
            self.assertEqual(
                arguments[arguments.index("--expected-signer-sha256") + 1],
                "a" * 64,
            )
            self.assertEqual(
                Path(arguments[arguments.index("--native-metadata") + 1]),
                release_output / "native-build.json",
            )
            self.assertEqual(
                Path(arguments[arguments.index("--release-record") + 1]),
                release_output / "release-build.json",
            )
            self.assertTrue((release_output / "native-build.json").is_file())
            self.assertEqual(
                Path(environment["ARGUS_TEST_SOURCE_STATE_LOG"])
                .read_text(encoding="utf-8")
                .splitlines(),
                ["source-state", "source-state"],
            )

    def test_release_admission_rejects_tracked_source_change_during_build(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, environment, verifier_arguments = _release_shell_environment(root)
            source_file = root / "flutter/pubspec.yaml"
            environment["ARGUS_TEST_SOURCE_FILE"] = str(source_file)
            (root / "bin/fvm").write_text(
                '#!/bin/sh\nprintf "\\n# changed during build\\n" >> '
                '"$ARGUS_TEST_SOURCE_FILE"\n',
                encoding="utf-8",
            )
            (root / "bin/fvm").chmod(0o755)

            result = self._run(script, root, environment)

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("Release build changed source state", result.stderr)
            self.assertFalse(verifier_arguments.exists())

    def test_generic_measurement_alias_cannot_substitute_for_missing_release_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, environment, verifier_arguments = _release_shell_environment(root)
            measurement_alias = (
                root / "flutter/build/app/outputs/flutter-apk/app-release.apk"
            )
            self._write_apk(measurement_alias, measurement=True)

            result = self._run(script, root, environment)

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("Expected release APK was not produced", result.stderr)
            self.assertFalse(verifier_arguments.exists())

    def test_independent_signer_reference_is_required_before_flutter_runs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script, environment, _ = _release_shell_environment(root)
            environment.pop("ARGUS_RELEASE_CERTIFICATE_SHA256")
            marker = root / "flutter-ran"
            fvm = root / "bin/fvm"
            fvm.write_text(
                '#!/bin/sh\nprintf "ran" > "$ARGUS_TEST_FVM_MARKER"\n',
                encoding="utf-8",
            )
            fvm.chmod(0o755)
            environment["ARGUS_TEST_FVM_MARKER"] = str(marker)

            result = self._run(script, root, environment)

            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("ARGUS_RELEASE_CERTIFICATE_SHA256", result.stderr)
            self.assertFalse(marker.exists())


class DefaultDebugKeystoreTests(unittest.TestCase):
    def test_precedence_matches_build_script(self) -> None:
        cases = (
            (
                {
                    "ANDROID_USER_HOME": "/user",
                    "ANDROID_PREFS_ROOT": "/prefs",
                    "ANDROID_SDK_HOME": "/sdk",
                    "HOME": "/home",
                },
                Path("/user/debug.keystore"),
            ),
            (
                {
                    "ANDROID_PREFS_ROOT": "/prefs",
                    "ANDROID_SDK_HOME": "/sdk",
                    "HOME": "/home",
                },
                Path("/prefs/.android/debug.keystore"),
            ),
            (
                {"ANDROID_SDK_HOME": "/sdk", "HOME": "/home"},
                Path("/sdk/.android/debug.keystore"),
            ),
            ({"HOME": "/home"}, Path("/home/.android/debug.keystore")),
        )
        for environment, expected in cases:
            with self.subTest(environment=environment):
                with mock.patch.dict(os.environ, environment, clear=True):
                    self.assertEqual(packaging._default_debug_keystore(), expected)


class ToolResolutionTests(unittest.TestCase):
    def test_keytool_falls_back_to_java_home(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            java_home = Path(directory) / "java-home"
            keytool = java_home / "bin" / "keytool"
            keytool.parent.mkdir(parents=True)
            keytool.write_text("#!/bin/sh\n", encoding="utf-8")
            keytool.chmod(0o755)
            with mock.patch.dict(os.environ, {"JAVA_HOME": str(java_home)}, clear=True):
                with mock.patch("shutil.which", return_value=None):
                    resolved = packaging._resolve_tool("keytool", None, "KEYTOOL")
            self.assertEqual(resolved, keytool)


class ComparisonValidationTests(unittest.TestCase):
    def test_comparison_records_source_parity_without_binary_parity(self) -> None:
        facts = _valid_facts()
        comparison = _valid_comparison(facts)
        self.assertEqual(
            packaging.validate_comparison(facts, comparison, _valid_expected()),
            [],
        )
        self.assertNotEqual(comparison.sha256, facts.sha256)

    def test_rejects_wrong_comparison_identity_version_and_native_bytes(self) -> None:
        facts = _valid_facts()
        comparison = _valid_comparison(facts)
        scenarios = (
            (replace(comparison, package_id="wrong.package"), "package identity mismatch"),
            (replace(comparison, version_code=999), "versionCode mismatch"),
            (replace(comparison, version_name="wrong"), "versionName mismatch"),
            (replace(comparison, sha256=facts.sha256), "comparison APK is the qualification APK"),
            (
                replace(
                    comparison,
                    native_libraries={
                        **comparison.native_libraries,
                        packaging.BRIDGE_LIBRARY: replace(
                            comparison.native_libraries[packaging.BRIDGE_LIBRARY],
                            sha256="0" * 64,
                        ),
                    },
                ),
                "release-profile native library differs",
            ),
        )
        for changed, expected in scenarios:
            with self.subTest(expected=expected):
                errors = packaging.validate_comparison(facts, changed, _valid_expected())
                self.assertTrue(any(expected in error for error in errors))

    def test_rejects_debuggable_profile_and_incomplete_comparison_payloads(self) -> None:
        facts = _valid_facts()
        comparison = _valid_comparison(facts)
        scenarios = (
            (replace(comparison, debuggable=True), "comparison APK is debuggable"),
            (
                replace(
                    comparison,
                    flutter_release=replace(
                        comparison.flutter_release,
                        vmservice_snapshot_present=True,
                    ),
                ),
                "Flutter Release AOT payload",
            ),
            (
                replace(
                    comparison,
                    flutter_release=replace(
                        comparison.flutter_release,
                        libapp_present=False,
                    ),
                ),
                "Flutter Release AOT payload",
            ),
            (
                replace(
                    comparison,
                    native_libraries={
                        name: library
                        for name, library in comparison.native_libraries.items()
                        if name != packaging.KEYRING_LIBRARY
                    },
                ),
                "comparison APK is missing native library",
            ),
            (
                replace(
                    comparison,
                    native_libraries={
                        **comparison.native_libraries,
                        packaging.BRIDGE_LIBRARY: replace(
                            comparison.native_libraries[packaging.BRIDGE_LIBRARY],
                            size_bytes=999,
                        ),
                    },
                ),
                "native library size differs",
            ),
        )
        for changed, expected in scenarios:
            with self.subTest(expected=expected):
                errors = packaging.validate_comparison(facts, changed, _valid_expected())
                self.assertTrue(any(expected in error for error in errors), msg=errors)


class ProvenanceTests(unittest.TestCase):
    def test_separates_apk_facts_from_build_declarations(self) -> None:
        facts = _valid_facts()
        document = packaging.provenance_document(
            facts,
            _valid_native(_valid_source()),
            _valid_source(),
            _valid_expected(),
            _valid_comparison(facts),
            "PROVISIONAL_ARTIFACT",
            ROOT,
        )

        verified_native = document["verified"]["native"]
        self.assertNotIn("cargo_profile", verified_native)
        self.assertNotIn("cargo_command", verified_native)
        declared_native = document["declared"]["native_build_metadata"]
        self.assertEqual(declared_native["build_profile"], "release")
        self.assertIn("--release", declared_native["cargo_command"])
        self.assertEqual(
            declared_native["source_fingerprint"],
            FINGERPRINT,
        )

        flutter = document["verified"]["flutter_release"]
        self.assertFalse(flutter["vmservice_snapshot_present"])
        self.assertTrue(document["verified"]["execution_mode"]["flutter_release_payload"])
        self.assertEqual(
            document["verified"]["apk_build_metadata"]["android_gradle_plugin_version"],
            packaging.read_android_gradle_plugin_version(ROOT),
        )
        components = document["verified"]["manifest"]["components"]
        self.assertTrue(
            any(
                component["kind"] == "receiver"
                and component["name"] == packaging.EXPECTED_PROFILE_RECEIVER
                and component["exported"] is True
                for component in components
            )
        )
        self.assertEqual(
            document["comparison"]["verified"]["native_inventory_identical"],
            True,
        )
        self.assertEqual(
            document["comparison"]["declared"]["source_revision"],
            REVISION,
        )


class InputParsingTests(unittest.TestCase):
    def test_parses_badging_and_detects_debuggable_line(self) -> None:
        text = "\n".join(
            (
                "package: name='com.argusromtoolkit.argus.qualification' "
                "versionCode='7' versionName='0.1.0'",
                "minSdkVersion:'30'",
                "targetSdkVersion:'36'",
                "application-debuggable",
                "native-code: 'arm64-v8a'",
                "launchable-activity: name='com.argusromtoolkit.argus.MainActivity' "
                "label='' icon=''",
            )
        )
        facts = packaging.parse_badging(text)
        self.assertEqual(facts.version_code, 7)
        self.assertTrue(facts.debuggable_line)
        self.assertEqual(facts.native_codes, ("arm64-v8a",))

    def test_manifest_collects_every_permission_element(self) -> None:
        text = "\n".join(
            (
                "E: manifest (line=2)",
                "  E: uses-permission (line=3)",
                '    A: http://schemas.android.com/apk/res/android:name(0x01010003)="android.permission.INTERNET"',
                "  E: uses-permission-sdk-23 (line=4)",
                '    A: http://schemas.android.com/apk/res/android:name(0x01010003)="android.permission.CAMERA"',
                "  E: uses-permission-sdk-m (line=5)",
                '    A: http://schemas.android.com/apk/res/android:name(0x01010003)="android.permission.RECORD_AUDIO"',
                "  E: uses-permission-sdk-28 (line=6)",
                '    A: http://schemas.android.com/apk/res/android:name(0x01010003)="android.permission.READ_CONTACTS"',
                "  E: application (line=6)",
            )
        )
        facts = packaging.manifest_facts(packaging.parse_xmltree(text))
        self.assertEqual(
            facts.permissions,
            frozenset(
                {
                    "android.permission.INTERNET",
                    "android.permission.CAMERA",
                    "android.permission.RECORD_AUDIO",
                    "android.permission.READ_CONTACTS",
                }
            ),
        )

    def test_signature_parser_requires_verified_output(self) -> None:
        verified = "\n".join(
            (
                "Verifies",
                "Verified using v2 scheme (APK Signature Scheme v2): true",
                "Number of signers: 1",
                "Signer #1 certificate SHA-256 digest: " + ":".join(["AB"] * 32),
            )
        )
        facts = packaging.parse_apksigner_output(verified)
        self.assertTrue(facts.verified)
        self.assertEqual(facts.certificate_sha256, "ab" * 32)
        with self.assertRaises(packaging.VerificationError):
            packaging.parse_apksigner_output("DOES NOT VERIFY")

    def test_native_metadata_rejects_malformed_shapes(self) -> None:
        valid = _valid_native_json(_valid_source())
        invalid_values: list[object] = [
            [],
            {"build_profile": "release"},
            {**valid, "cargo_command": "not-an-array"},
            {**valid, "schema_version": 2},
            {**valid, "source_dirty": "false"},
            {**valid, "cargo_lock_sha256": "not-a-digest"},
            {
                **valid,
                "libraries": {
                    "lib/arm64-v8a/example.so": {
                        "sha256": "0" * 64,
                        "size_bytes": "12",
                    }
                },
            },
        ]
        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaises(packaging.VerificationError):
                    packaging.parse_native_metadata(value)

    def test_malformed_and_duplicate_zip_artifacts_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            malformed = Path(directory) / "malformed.apk"
            malformed.write_bytes(b"not an apk")
            with self.assertRaises(packaging.VerificationError):
                packaging._zip_entries(malformed)

            duplicate = Path(directory) / "duplicate.apk"
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                with zipfile.ZipFile(duplicate, "w") as archive:
                    archive.writestr("entry.txt", "first")
                    archive.writestr("entry.txt", "second")
            with self.assertRaisesRegex(packaging.VerificationError, "duplicate"):
                packaging._zip_entries(duplicate)

            oversized_member = Path(directory) / "oversized-member.apk"
            with zipfile.ZipFile(oversized_member, "w") as archive:
                archive.writestr("large.bin", b"x" * 64)
            with mock.patch.object(
                packaging, "APK_MAX_MEMBER_UNCOMPRESSED_BYTES", 32
            ):
                with self.assertRaisesRegex(
                    packaging.VerificationError, "entry exceeds"
                ):
                    packaging._zip_entries(oversized_member)
                with self.assertRaisesRegex(
                    packaging.VerificationError, "entry exceeds"
                ):
                    packaging._read_zip_entry(oversized_member, "large.bin")

            oversized_total = Path(directory) / "oversized-total.apk"
            with zipfile.ZipFile(oversized_total, "w") as archive:
                archive.writestr("first.bin", b"a" * 20)
                archive.writestr("second.bin", b"b" * 20)
            with mock.patch.object(
                packaging, "APK_MAX_TOTAL_UNCOMPRESSED_BYTES", 32
            ):
                with self.assertRaisesRegex(
                    packaging.VerificationError, "total decompressed-size limit"
                ):
                    packaging._zip_entries(oversized_total)

    def test_zip_entry_count_limit_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            apk = Path(directory) / "too-many-entries.apk"
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr("first", b"1")
                archive.writestr("second", b"2")

            with mock.patch.object(packaging, "APK_MAX_ENTRIES", 1):
                with mock.patch.object(
                    packaging.zipfile,
                    "ZipFile",
                    side_effect=AssertionError(
                        "ZipFile materialized before entry-count admission"
                    ),
                ) as open_archive:
                    with self.assertRaisesRegex(
                        packaging.VerificationError, "entry-count limit"
                    ):
                        packaging._zip_entries(apk)
                    open_archive.assert_not_called()

    def test_zip_read_entry_count_limit_fails_before_materialization(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            apk = Path(directory) / "too-many-entries.apk"
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr("first", b"1")
                archive.writestr("second", b"2")

            with mock.patch.object(packaging, "APK_MAX_ENTRIES", 1):
                with mock.patch.object(
                    packaging.zipfile,
                    "ZipFile",
                    side_effect=AssertionError(
                        "ZipFile materialized before entry-count admission"
                    ),
                ) as open_archive:
                    with self.assertRaisesRegex(
                        packaging.VerificationError, "entry-count limit"
                    ):
                        packaging._read_zip_entry(apk, "first")
                    open_archive.assert_not_called()

    def test_zip_entry_count_mismatch_fails_before_materialization(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            apk = Path(directory) / "incorrect-entry-count.apk"
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr("first", b"1")
                archive.writestr("second", b"2")

            contents = bytearray(apk.read_bytes())
            end_record = contents.rfind(b"PK\x05\x06")
            self.assertGreaterEqual(end_record, 0)
            contents[end_record + 8 : end_record + 10] = b"\x01\x00"
            contents[end_record + 10 : end_record + 12] = b"\x01\x00"
            apk.write_bytes(contents)

            with mock.patch.object(
                packaging.zipfile,
                "ZipFile",
                side_effect=AssertionError(
                    "ZipFile materialized inconsistent central directory"
                ),
            ) as open_archive:
                with self.assertRaisesRegex(
                    packaging.VerificationError, "entry count mismatch"
                ):
                    packaging._zip_entries(apk)
                open_archive.assert_not_called()

    def test_unreadable_zip_directory_fails_as_incomplete_inspection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            apk = Path(directory) / "incomplete-directory.apk"
            apk.write_bytes(b"PK\x03\x04incomplete")

            with mock.patch.object(
                packaging.zipfile,
                "ZipFile",
                side_effect=AssertionError(
                    "ZipFile opened without a complete directory record"
                ),
            ) as open_archive:
                with self.assertRaisesRegex(
                    packaging.VerificationError, "central directory inspection incomplete"
                ):
                    packaging._zip_entries(apk)
                open_archive.assert_not_called()

    def test_zip_file_size_limit_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            apk = Path(directory) / "oversized-archive.apk"
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr("entry", b"content")

            with mock.patch.object(
                packaging,
                "APK_MAX_FILE_BYTES",
                apk.stat().st_size - 1,
                create=True,
            ):
                with self.assertRaisesRegex(
                    packaging.VerificationError, "file-size limit"
                ):
                    packaging._zip_entries(apk)

    def test_dex_inspection_rejects_malformed_and_over_limit_tables(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            malformed = Path(directory) / "malformed-dex.apk"
            with zipfile.ZipFile(malformed, "w") as archive:
                archive.writestr("classes.dex", b"not a DEX file")
            with self.assertRaisesRegex(packaging.VerificationError, "DEX"):
                packaging._dex_class_descriptors(malformed, ("classes.dex",))

            valid = Path(directory) / "over-limit-dex.apk"
            with zipfile.ZipFile(valid, "w") as archive:
                archive.writestr(
                    "classes.dex",
                    _dex_with_class("Lcom/example/OrdinaryClass;"),
                )
            with mock.patch.object(packaging, "APK_MAX_DEX_CLASS_DEFINITIONS", 0):
                with self.assertRaisesRegex(
                    packaging.VerificationError, "class-definition limit"
                ):
                    packaging._dex_class_descriptors(valid, ("classes.dex",))

    def test_dex_class_name_limits_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            apk = Path(directory) / "oversized-class-name.apk"
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr(
                    "classes.dex",
                    _dex_with_class("Lcom/example/OrdinaryClass;"),
                )

            for limit_name, limit, message in (
                ("APK_MAX_DEX_CLASS_NAME_BYTES", 1, "class name exceeds inspection limit"),
                (
                    "APK_MAX_DEX_TOTAL_CLASS_NAME_BYTES",
                    1,
                    "total class-name limit exceeded",
                ),
            ):
                with self.subTest(limit_name=limit_name):
                    with mock.patch.object(
                        packaging,
                        limit_name,
                        limit,
                        create=True,
                    ):
                        with self.assertRaisesRegex(
                            packaging.VerificationError, message
                        ):
                            packaging._dex_class_descriptors(apk, ("classes.dex",))

    def test_native_metadata_file_must_be_readable_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "native-build.json"
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(packaging.VerificationError):
                packaging.read_native_metadata(path)

    def test_source_state_round_trip_rejects_malformed_documents(self) -> None:
        source = _valid_source(dirty=True)
        self.assertEqual(
            packaging.parse_source_state(
                packaging.source_state_document(source),
                "test source",
            ),
            source,
        )
        for value in (
            [],
            {
                **packaging.source_state_document(source),
                "revision": "short",
            },
            {
                **packaging.source_state_document(source),
                "fingerprint_algorithm": "md5",
            },
            {
                **packaging.source_state_document(source),
                "fingerprint": "0" * 63,
            },
        ):
            with self.subTest(value=value):
                with self.assertRaises(packaging.VerificationError):
                    packaging.parse_source_state(value, "test source")

    def test_parses_elf64_little_endian_header(self) -> None:
        data = b"\x7fELF" + bytes((2, 1, 1, 0)) + b"\0" * 8
        data += (packaging.ELF_TYPE_SHARED).to_bytes(2, "little")
        data += (packaging.ELF_MACHINE_AARCH64).to_bytes(2, "little")
        parsed = packaging.parse_elf_header(data)
        self.assertEqual(parsed.elf_class, 2)
        self.assertTrue(parsed.little_endian)
        self.assertEqual(parsed.elf_type, packaging.ELF_TYPE_SHARED)
        self.assertEqual(parsed.machine, packaging.ELF_MACHINE_AARCH64)

    def test_detects_unexpected_elf_debug_sections(self) -> None:
        data = _elf_with_sections(
            (
                ".debug_info",
                ".text",
                ".debug_line",
                ".debug_str",
                ".debug_abbrev",
                ".zdebug_info",
            )
        )
        self.assertEqual(
            packaging.parse_elf_debug_sections(data),
            (
                ".debug_info",
                ".debug_line",
                ".debug_str",
                ".debug_abbrev",
                ".zdebug_info",
            ),
        )

    def test_elf_debug_section_parser_rejects_truncated_table(self) -> None:
        data = bytearray(_elf_with_sections((".debug_info",)))
        data[40:48] = (len(data) + 8).to_bytes(8, "little")
        self.assertRaisesRegex(
            packaging.VerificationError,
            "truncated ELF section table",
            packaging.parse_elf_debug_sections,
            bytes(data),
        )

    def test_detects_debug_sections_with_extended_elf_numbering(self) -> None:
        data = bytearray(_elf_with_sections((".debug_info", ".debug_str")))
        section_offset = int.from_bytes(data[40:48], "little")
        section_count = int.from_bytes(data[60:62], "little")
        data[60:62] = (0).to_bytes(2, "little")
        data[62:64] = (0xFFFF).to_bytes(2, "little")
        data[section_offset + 32 : section_offset + 40] = section_count.to_bytes(
            8, "little"
        )
        data[section_offset + 40 : section_offset + 44] = (1).to_bytes(4, "little")
        self.assertEqual(
            packaging.parse_elf_debug_sections(bytes(data)),
            (".debug_info", ".debug_str"),
        )

    def test_elf_debug_parser_rejects_malformed_section_metadata(self) -> None:
        data = bytearray(_elf_with_sections((".debug_info",)))
        section_offset = int.from_bytes(data[40:48], "little")

        without_names = bytearray(data)
        without_names[62:64] = (0).to_bytes(2, "little")
        self.assertRaisesRegex(
            packaging.VerificationError,
            "no ELF section-name table",
            packaging.parse_elf_debug_sections,
            bytes(without_names),
        )

        bad_name = bytearray(data)
        bad_name[section_offset + 128 : section_offset + 132] = (
            0xFFFF
        ).to_bytes(4, "little")
        self.assertRaisesRegex(
            packaging.VerificationError,
            "malformed ELF section name",
            packaging.parse_elf_debug_sections,
            bytes(bad_name),
        )

        zero_count = bytearray(data)
        zero_count[60:62] = (0).to_bytes(2, "little")
        self.assertRaisesRegex(
            packaging.VerificationError,
            "malformed ELF section count",
            packaging.parse_elf_debug_sections,
            bytes(zero_count),
        )

    def test_reads_rust_workspace_version(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "rust").mkdir()
            (root / "rust/Cargo.toml").write_text(
                '[workspace]\nmembers = []\n\n[workspace.package]\nversion = "1.2.3"\n',
                encoding="utf-8",
            )
            self.assertEqual(packaging.read_rust_workspace_version(root), "1.2.3")

    def test_rust_workspace_version_requires_pinned_section(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "rust").mkdir()
            (root / "rust/Cargo.toml").write_text(
                "[workspace]\nmembers = []\n",
                encoding="utf-8",
            )
            self.assertRaises(
                packaging.VerificationError,
                packaging.read_rust_workspace_version,
                root,
            )

    def test_parses_apk_build_metadata_properties(self) -> None:
        self.assertEqual(
            packaging._parse_properties(
                b"appMetadataVersion=1.1\nandroidGradlePluginVersion=9.0.1\n"
            ),
            {
                "appMetadataVersion": "1.1",
                "androidGradlePluginVersion": "9.0.1",
            },
        )

    def test_build_record_requires_matching_prebuild_source(self) -> None:
        source = packaging.compute_source_state(ROOT)
        with self.assertRaisesRegex(
            packaging.VerificationError,
            "source tree changed",
        ):
            packaging.build_record(
                ROOT,
                replace(source, fingerprint="0" * 64),
            )


class CliErrorClassificationTests(unittest.TestCase):
    def _arguments(self, **changes: object) -> argparse.Namespace:
        values: dict[str, object] = {
            "root": str(ROOT),
            "apk": str(ROOT / "missing.apk"),
            "native_metadata": str(ROOT / "missing.json"),
            "provenance_out": None,
            "expected_revision": None,
            "expected_signer_sha256": None,
            "debug_keystore": str(ROOT / "missing.keystore"),
            "comparison_apk": None,
            "comparison_revision": None,
            "prebuild_source_state": None,
            "allow_provisional": False,
            "aapt2": None,
            "apksigner": None,
            "zipalign": None,
            "keytool": None,
        }
        values.update(changes)
        return argparse.Namespace(**values)

    def test_missing_inspection_tool_has_tooling_exit_status(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            status = packaging.command_verify(
                self._arguments(aapt2="/definitely/missing/aapt2")
            )
        self.assertEqual(status, packaging.EXIT_TOOLING)
        self.assertIn("tooling unavailable", stderr.getvalue())

    def test_missing_artifact_is_an_invalid_artifact(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            status = packaging.command_verify(
                self._arguments(
                    aapt2="/usr/bin/true",
                    apksigner="/usr/bin/true",
                    zipalign="/usr/bin/true",
                    keytool="/usr/bin/true",
                )
            )
        self.assertEqual(status, packaging.EXIT_INVALID_ARTIFACT)
        self.assertIn("native build metadata", stderr.getvalue())

    def test_comparison_without_explicit_revision_is_rejected(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            status = packaging.command_verify(
                self._arguments(
                    aapt2="/usr/bin/true",
                    apksigner="/usr/bin/true",
                    zipalign="/usr/bin/true",
                    keytool="/usr/bin/true",
                    comparison_apk=str(ROOT / "release.apk"),
                )
            )
        self.assertEqual(status, packaging.EXIT_INVALID_ARTIFACT)
        self.assertIn("supplied together", stderr.getvalue())

    def test_successful_verification_writes_provenance(self) -> None:
        source = _valid_source()
        facts = _valid_facts(source)
        with tempfile.TemporaryDirectory() as directory:
            provenance = Path(directory) / "provenance.json"
            stdout = io.StringIO()
            with (
                mock.patch.object(packaging, "resolve_tools", return_value={
                    "aapt2": Path("/usr/bin/true"),
                    "apksigner": Path("/usr/bin/true"),
                    "zipalign": Path("/usr/bin/true"),
                    "keytool": Path("/usr/bin/true"),
                }),
                mock.patch.object(
                    packaging,
                    "read_native_metadata",
                    return_value=_valid_native(source),
                ),
                mock.patch.object(
                    packaging,
                    "read_expected_debug_certificate",
                    return_value=SIGNER_SHA256,
                ),
                mock.patch.object(packaging, "compute_source_state", return_value=source),
                mock.patch.object(packaging, "inspect_apk", return_value=facts),
                redirect_stdout(stdout),
            ):
                status = packaging.command_verify(
                    self._arguments(
                        apk=str(ROOT / "qualification.apk"),
                        native_metadata=str(ROOT / "native-build.json"),
                        provenance_out=str(provenance),
                    )
                )
            self.assertEqual(status, packaging.EXIT_VALIDATED)
            self.assertIn("ARTIFACT_VALIDATED", stdout.getvalue())
            document = json.loads(provenance.read_text(encoding="utf-8"))
            self.assertEqual(document["verification_result"], "ARTIFACT_VALIDATED")

    def test_native_output_directory_command_classifies_ownership(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            accepted = argparse.Namespace(
                root=str(root),
                output=str(root / "out"),
                default_output=str(root / "default"),
            )
            with redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(
                    packaging.command_native_output_directory(accepted),
                    packaging.EXIT_VALIDATED,
                )
            self.assertEqual(
                stdout.getvalue().strip(), str((root / "out").resolve())
            )

            (root / "unowned").mkdir()
            (root / "unowned/info.txt").write_text("keep", encoding="utf-8")
            rejected = argparse.Namespace(
                root=str(root),
                output=str(root / "unowned"),
                default_output=str(root / "default"),
            )
            with redirect_stderr(io.StringIO()) as stderr:
                self.assertEqual(
                    packaging.command_native_output_directory(rejected),
                    packaging.EXIT_USAGE,
                )
            self.assertIn("unowned native output directory", stderr.getvalue())


class NativeOutputDirectoryTests(unittest.TestCase):
    def test_default_directory_is_build_owned(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            default = root / "native-jni/release"
            result = packaging.prepare_native_output_directory(default, default)
            self.assertEqual(result, default.resolve())
            self.assertFalse((result / packaging.NATIVE_OUTPUT_MARKER).exists())

    def test_empty_explicit_directory_is_claimed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            requested = root / "custom"
            result = packaging.prepare_native_output_directory(
                requested, root / "native-jni/release"
            )
            self.assertEqual(result, requested.resolve())
            self.assertEqual(
                (result / packaging.NATIVE_OUTPUT_MARKER).read_text(encoding="utf-8"),
                packaging.NATIVE_OUTPUT_MARKER_CONTENT,
            )

    def test_marked_explicit_directory_is_reused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            requested = root / "custom"
            first = packaging.prepare_native_output_directory(
                requested, root / "default"
            )
            (first / "arm64-v8a").mkdir()
            second = packaging.prepare_native_output_directory(
                requested, root / "default"
            )
            self.assertEqual(first, second)

    def test_unowned_nonempty_explicit_directory_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            requested = root / "custom"
            requested.mkdir()
            (requested / "notes.txt").write_text("keep", encoding="utf-8")
            self.assertRaisesRegex(
                packaging.VerificationError,
                "unowned native output directory",
                packaging.prepare_native_output_directory,
                requested,
                root / "default",
            )

    def test_unrecognized_marker_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            requested = root / "custom"
            requested.mkdir()
            (requested / packaging.NATIVE_OUTPUT_MARKER).write_text(
                "another tool\n", encoding="utf-8"
            )
            self.assertRaisesRegex(
                packaging.VerificationError,
                "marker is not recognized",
                packaging.prepare_native_output_directory,
                requested,
                root / "default",
            )

    def test_symlinked_output_directory_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)
            self.assertRaisesRegex(
                packaging.VerificationError,
                "must not contain a symbolic link component",
                packaging.prepare_native_output_directory,
                link,
                root / "default",
            )

    def test_symlinked_output_parent_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)
            self.assertRaisesRegex(
                packaging.VerificationError,
                "must not contain a symbolic link component",
                packaging.prepare_native_output_directory,
                link / "nested",
                root / "default",
            )

    def test_symlinked_abi_directory_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            requested = root / "custom"
            requested.mkdir()
            target = root / "elsewhere"
            target.mkdir()
            (requested / "arm64-v8a").symlink_to(
                target, target_is_directory=True
            )
            self.assertRaisesRegex(
                packaging.VerificationError,
                "native ABI output directory must not be a symbolic link",
                packaging.prepare_native_output_directory,
                requested,
                root / "default",
            )

    def test_filesystem_root_is_rejected(self) -> None:
        self.assertRaisesRegex(
            packaging.VerificationError,
            "filesystem root",
            packaging.prepare_native_output_directory,
            Path("/"),
            Path("/tmp/unused-native-output"),
        )

    def test_commit_replaces_owned_abi_and_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            requested = root / "custom"
            output = packaging.prepare_native_output_directory(
                requested, root / "default"
            )
            final_abi = output / "arm64-v8a"
            final_abi.mkdir()
            (final_abi / "old.txt").write_text("old\n", encoding="utf-8")
            staging = Path(tempfile.mkdtemp(dir=output, prefix=".argus-bridge."))
            staged_abi = staging / "arm64-v8a"
            staged_abi.mkdir()
            (staged_abi / "new.txt").write_text("new\n", encoding="utf-8")
            metadata = output / "native-build.json"
            metadata_temporary = output / "native-build.json.tmp"
            metadata_temporary.write_text('{"build":"ready"}\n', encoding="utf-8")

            packaging.commit_native_output(
                output,
                root / "default",
                staged_abi,
                metadata_temporary,
                metadata,
            )

            self.assertFalse((final_abi / "old.txt").exists())
            self.assertEqual(
                (final_abi / "new.txt").read_text(encoding="utf-8"), "new\n"
            )
            self.assertEqual(
                metadata.read_text(encoding="utf-8"), '{"build":"ready"}\n'
            )
            self.assertFalse(metadata_temporary.exists())
            self.assertEqual(list(output.glob(".argus-bridge-previous-*")), [])

    def test_commit_accepts_default_directory_without_marker(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            default = root / "native-jni/release"
            output = packaging.prepare_native_output_directory(default, default)
            staging = Path(tempfile.mkdtemp(dir=output, prefix=".argus-bridge."))
            staged_abi = staging / "arm64-v8a"
            staged_abi.mkdir()
            (staged_abi / "libargus_bridge.so").write_bytes(b"native")
            metadata_temporary = output / "native-build.json.tmp"
            metadata_temporary.write_text("{}\n", encoding="utf-8")

            packaging.commit_native_output(
                output,
                default,
                staged_abi,
                metadata_temporary,
                output / "native-build.json",
            )

            self.assertEqual(
                (output / "arm64-v8a/libargus_bridge.so").read_bytes(), b"native"
            )
            self.assertFalse((output / packaging.NATIVE_OUTPUT_MARKER).exists())

    def test_commit_revalidates_abi_symlink_after_initial_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            requested = root / "custom"
            output = packaging.prepare_native_output_directory(
                requested, root / "default"
            )
            target = root / "elsewhere"
            target.mkdir()
            (output / "arm64-v8a").symlink_to(target, target_is_directory=True)
            staging = Path(tempfile.mkdtemp(dir=output, prefix=".argus-bridge."))
            staged_abi = staging / "arm64-v8a"
            staged_abi.mkdir()
            metadata_temporary = output / "native-build.json.tmp"
            metadata_temporary.write_text("{}\n", encoding="utf-8")

            with self.assertRaisesRegex(
                packaging.VerificationError,
                "native ABI output directory must not be a symbolic link",
            ):
                packaging.commit_native_output(
                    output,
                    root / "default",
                    staged_abi,
                    metadata_temporary,
                    output / "native-build.json",
                )

    def test_commit_revalidates_parent_after_initial_validation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            requested = root / "custom"
            output = packaging.prepare_native_output_directory(
                requested, root / "default"
            )
            staging = Path(tempfile.mkdtemp(dir=output, prefix=".argus-bridge."))
            staged_abi = staging / "arm64-v8a"
            staged_abi.mkdir()
            metadata_temporary = output / "native-build.json.tmp"
            metadata_temporary.write_text("{}\n", encoding="utf-8")

            moved = root / "moved"
            output.rename(moved)
            target = root / "target"
            target.mkdir()
            output.symlink_to(target, target_is_directory=True)

            with self.assertRaisesRegex(
                packaging.VerificationError,
                "must not contain a symbolic link component",
            ):
                packaging.commit_native_output(
                    output,
                    root / "default",
                    moved / staging.name / "arm64-v8a",
                    moved / "native-build.json.tmp",
                    moved / "native-build.json",
                )


class RealFlutterPayloadTests(unittest.TestCase):
    """Check the Flutter mode discriminator against real packaged APKs.

    Synthetic ZIP entry lists prove the validator logic. These tests also
    prove that the pinned Flutter engine actually packages the distinguishing
    VM-service snapshot in Profile mode. They need host build outputs and are
    skipped on machines that have not produced those Flutter variants.
    """

    FLUTTER_APK_DIRECTORY = (
        ROOT / "flutter" / "build" / "app" / "outputs" / "flutter-apk"
    )

    def _payload(self, name: str) -> packaging.FlutterReleaseFacts:
        apk = self.FLUTTER_APK_DIRECTORY / name
        if not apk.is_file():
            self.skipTest(f"host Flutter build artifact is unavailable: {apk}")
        with zipfile.ZipFile(apk) as archive:
            entries = tuple(archive.namelist())
        return packaging._flutter_release_facts(entries)

    def test_real_profile_apk_is_not_release_payload(self) -> None:
        payload = self._payload("app-profile.apk")

        self.assertTrue(payload.vmservice_snapshot_present)
        self.assertFalse(payload.release_payload)

        errors = packaging.validate_artifact(
            replace(_valid_facts(), flutter_release=payload),
            _valid_expected(),
            _valid_native(_valid_source()),
            _valid_source(),
            ROOT,
        )
        self.assertTrue(
            any("Flutter Release AOT payload" in error for error in errors),
            msg=f"expected the real Profile payload to be rejected: {errors!r}",
        )

    def test_real_release_apk_is_release_payload(self) -> None:
        payload = self._payload("app-release.apk")

        self.assertFalse(payload.vmservice_snapshot_present)
        self.assertTrue(payload.release_payload)


class BoundedPackagingIoTests(unittest.TestCase):
    def _run_bounded_process(
        self,
        code: str,
        *,
        stdout_limit: int = 64,
        stderr_limit: int = 64,
        timeout_seconds: float = 5,
        arguments: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[bytes]:
        return packaging._run_bounded_process(
            [sys.executable, "-c", code, *arguments],
            stdout_limit=stdout_limit,
            stderr_limit=stderr_limit,
            timeout_seconds=timeout_seconds,
        )

    @staticmethod
    def _assert_process_gone(test: unittest.TestCase, pid_file: Path) -> None:
        pid = int(pid_file.read_text(encoding="ascii"))
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        test.fail(f"packaging child process {pid} remained after bounded cleanup")

    def test_bounded_process_accepts_exact_stdout_and_stderr_limits(self) -> None:
        result = self._run_bounded_process(
            "import sys; sys.stdout.buffer.write(b'out!'); "
            "sys.stderr.buffer.write(b'err!')",
            stdout_limit=4,
            stderr_limit=4,
        )

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"out!")
        self.assertEqual(result.stderr, b"err!")

    def test_bounded_process_overflow_kills_and_reaps_child(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "child.pid"
            code = (
                "import os, sys, time; "
                "open(sys.argv[1], 'w', encoding='ascii').write(str(os.getpid())); "
                "sys.stdout.buffer.write(b'12345'); sys.stdout.flush(); "
                "time.sleep(30)"
            )

            with self.assertRaisesRegex(packaging.ToolingError, "output exceeded"):
                self._run_bounded_process(
                    code,
                    stdout_limit=4,
                    arguments=(str(pid_file),),
                )

            self._assert_process_gone(self, pid_file)

    def test_bounded_process_stderr_overflow_kills_and_reaps_child(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "child.pid"
            code = (
                "import os, sys, time; "
                "open(sys.argv[1], 'w', encoding='ascii').write(str(os.getpid())); "
                "sys.stderr.buffer.write(b'12345'); sys.stderr.flush(); "
                "time.sleep(30)"
            )

            with self.assertRaisesRegex(packaging.ToolingError, "output exceeded"):
                self._run_bounded_process(
                    code,
                    stderr_limit=4,
                    arguments=(str(pid_file),),
                )

            self._assert_process_gone(self, pid_file)

    def test_bounded_process_timeout_kills_and_reaps_child(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "child.pid"
            code = (
                "import os, sys, time; "
                "open(sys.argv[1], 'w', encoding='ascii').write(str(os.getpid())); "
                "time.sleep(30)"
            )

            with self.assertRaisesRegex(packaging.ToolingError, "timed out"):
                self._run_bounded_process(
                    code,
                    timeout_seconds=0.1,
                    arguments=(str(pid_file),),
                )

            self._assert_process_gone(self, pid_file)

    @unittest.skipIf(os.name == "nt", "cleanup-failure fixture uses POSIX signals")
    def test_bounded_process_rejects_incomplete_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            pid_file = Path(directory) / "child.pid"
            code = (
                "import os, sys, time; "
                "open(sys.argv[1], 'w', encoding='ascii').write(str(os.getpid())); "
                "time.sleep(30)"
            )
            try:
                with mock.patch.object(
                    packaging,
                    "PROCESS_CLEANUP_TIMEOUT_SECONDS",
                    0.05,
                ), mock.patch.object(
                    packaging, "_terminate_process_tree", return_value=None
                ):
                    with self.assertRaisesRegex(
                        packaging.ToolingError, "cleanup did not complete"
                    ):
                        self._run_bounded_process(
                            code,
                            timeout_seconds=0.05,
                            arguments=(str(pid_file),),
                        )
            finally:
                if pid_file.is_file():
                    pid = int(pid_file.read_text(encoding="ascii"))
                    try:
                        os.kill(pid, 9)
                    except ProcessLookupError:
                        pass
                    try:
                        os.waitpid(pid, 0)
                    except ChildProcessError:
                        pass
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        try:
                            os.kill(pid, 0)
                        except ProcessLookupError:
                            break
                        time.sleep(0.01)
                    else:
                        self.fail("test cleanup did not reap its subprocess")

    def test_structured_json_limit_is_16_mib(self) -> None:
        self.assertEqual(packaging.MAX_STRUCTURED_JSON_BYTES, 16 * 1024 * 1024)

    def test_git_output_limits_match_source_provenance_commands(self) -> None:
        self.assertEqual(
            packaging._git_stdout_limit(("rev-parse", "--verify", "HEAD")),
            64 * 1024,
        )
        self.assertEqual(
            packaging._git_stdout_limit(("status", "--porcelain=v1", "-z")),
            32 * 1024 * 1024,
        )
        self.assertEqual(
            packaging._git_stdout_limit(("ls-files", "-z")),
            64 * 1024 * 1024,
        )
        self.assertEqual(
            packaging._git_stdout_limit(("ls-files", "--others", "-z")),
            32 * 1024 * 1024,
        )
        self.assertEqual(
            packaging._git_stdout_limit(("diff", "--binary", "--full-index")),
            128 * 1024 * 1024,
        )
        self.assertEqual(packaging.GIT_TIMEOUT_SECONDS, 60)
        self.assertEqual(packaging.ANDROID_TOOL_TIMEOUT_SECONDS, 180)

    def test_json_read_accepts_exact_limit(self) -> None:
        with mock.patch.object(
            packaging, "MAX_STRUCTURED_JSON_BYTES", 4, create=True
        ):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "metadata.json"
                path.write_bytes(b"{}  ")

                self.assertEqual(packaging._read_json(path, "metadata"), {})

    def test_json_read_rejects_one_byte_over_limit(self) -> None:
        with mock.patch.object(
            packaging, "MAX_STRUCTURED_JSON_BYTES", 4, create=True
        ):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "metadata.json"
                path.write_bytes(b"{}   ")

                with self.assertRaisesRegex(
                    packaging.VerificationError, "exceeds.*limit"
                ):
                    packaging._read_json(path, "metadata")

    def test_tool_newline_decoding_matches_text_mode(self) -> None:
        with mock.patch.object(
            packaging, "ANDROID_TOOL_STDOUT_MAX_BYTES", 5, create=True
        ):
            result = packaging._run_tool(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.stdout.buffer.write(b'A\\r\\nB\\r')",
                ],
                "test inspection",
            )

        self.assertEqual(result.stdout, "A\nB\n")

    def test_allowed_nonzero_tool_exit_does_not_admit_overflow_output(self) -> None:
        with mock.patch.object(
            packaging, "ANDROID_TOOL_STDOUT_MAX_BYTES", 4, create=True
        ):
            with self.assertRaises(packaging.ToolingError):
                packaging._run_tool(
                    [
                        sys.executable,
                        "-c",
                        "import sys; sys.stdout.write('12345'); sys.exit(1)",
                    ],
                    "test inspection",
                    allow_failure=True,
                )

    def test_allowed_nonzero_tool_exit_does_not_admit_decode_failure(self) -> None:
        with io.TextIOWrapper(io.BytesIO(), newline=None) as decoder:
            encoding = decoder.encoding
        invalid_output = None
        for candidate in (b"\xff", b"\xc0\x80", b"\x80", b"\x00\xff"):
            try:
                candidate.decode(encoding)
            except UnicodeDecodeError:
                invalid_output = candidate
                break
        if invalid_output is None:
            self.skipTest(f"{encoding} accepts all candidate byte sequences")

        completed = subprocess.CompletedProcess(
            ["test-tool"], 1, invalid_output, b"tool failed"
        )
        with mock.patch.object(
            packaging, "_run_bounded_process", return_value=completed
        ):
            with self.assertRaises(packaging.ToolingError) as raised:
                packaging._run_tool(
                    ["test-tool"], "test inspection", allow_failure=True
                )

        self.assertIsInstance(raised.exception.__cause__, UnicodeDecodeError)

    def test_allowed_nonzero_tool_exit_does_not_admit_timeout(self) -> None:
        with mock.patch.object(
            packaging, "ANDROID_TOOL_TIMEOUT_SECONDS", 0.1, create=True
        ):
            with self.assertRaises(packaging.ToolingError) as raised:
                packaging._run_tool(
                    [
                        sys.executable,
                        "-c",
                        "import time; time.sleep(5)",
                    ],
                    "test inspection",
                    allow_failure=True,
                )

        self.assertIsInstance(
            raised.exception.__cause__, packaging._BoundedProcessFailure
        )
        self.assertIn("timed out", str(raised.exception.__cause__))

    def test_allowed_nonzero_tool_exit_does_not_admit_incomplete_cleanup(self) -> None:
        cleanup_error = packaging._BoundedProcessFailure(
            "process cleanup did not complete"
        )
        with mock.patch.object(
            packaging, "_run_bounded_process", side_effect=cleanup_error
        ):
            with self.assertRaises(packaging.ToolingError) as raised:
                packaging._run_tool(
                    ["test-tool"], "test inspection", allow_failure=True
                )

        self.assertIs(raised.exception.__cause__, cleanup_error)

    @unittest.skipIf(os.name == "nt", "temporary git shim uses a POSIX script")
    def test_source_fingerprint_rejects_incomplete_binary_diff(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bin_directory = root / "bin"
            bin_directory.mkdir()
            git_shim = bin_directory / "git"
            git_shim.write_text(
                "#!/bin/sh\n"
                "case \"$1\" in\n"
                "  rev-parse) printf '%040d\\n' 1 ;;\n"
                "  diff) printf '12345' ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            git_shim.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": str(bin_directory)}):
                with mock.patch.object(
                    packaging, "GIT_BINARY_DIFF_STDOUT_MAX_BYTES", 4, create=True
                ):
                    with self.assertRaisesRegex(
                        packaging.ToolingError, "output exceeded"
                    ):
                        packaging.compute_source_state(root)


class NativeLibraryInspectionTests(unittest.TestCase):
    def test_rejects_non_elf64_before_measurement_symbol_inspection(self) -> None:
        library = bytearray(
            _elf_with_dynamic_symbols(
                (("Java_com_argusromtoolkit_argus_ObserverMeasurementNative_nativeRun", 1, 0, 1),)
            )
        )
        library[4] = 1

        with self.assertRaisesRegex(packaging.VerificationError, "not ELF64"):
            packaging.parse_elf_observer_measurement_jni_symbols(bytes(library))

    def test_extracts_only_exported_observer_measurement_jni_symbols(self) -> None:
        prefix = "Java_com_argusromtoolkit_argus_ObserverMeasurementNative_"
        exported_symbol = prefix + "nativeRun"
        library_path = "lib/arm64-v8a/libargus_bridge.so"
        library_bytes = _elf_with_dynamic_symbols(
            (
                (exported_symbol, 1, 0, 1),
                (prefix + "local", 0, 0, 1),
                (prefix + "undefined", 1, 0, 0),
                (prefix + "hidden", 1, 2, 1),
                ("Java_com_argusromtoolkit_argus_Other_nativeRun", 1, 0, 1),
            )
        )

        with tempfile.TemporaryDirectory() as directory:
            apk = Path(directory) / "symbols.apk"
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr(library_path, library_bytes)

            native_libraries = packaging._native_library_facts(apk, (library_path,))

        self.assertEqual(
            getattr(
                native_libraries[library_path],
                "observer_measurement_jni_symbols",
                (),
            ),
            (exported_symbol,),
        )

    def test_rejects_native_library_without_dynamic_symbol_table(self) -> None:
        without_section_table = bytearray(_elf_with_sections(()))
        without_section_table[40:48] = bytes(8)

        for data in (_elf_with_sections(()), bytes(without_section_table)):
            with self.subTest(has_section_table=bool(int.from_bytes(data[40:48], "little"))):
                with self.assertRaisesRegex(
                    packaging.VerificationError,
                    "no ELF dynamic symbol table",
                ):
                    packaging.parse_elf_observer_measurement_jni_symbols(data)


if __name__ == "__main__":
    unittest.main()
