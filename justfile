set shell := ["bash", "-uc"]

bootstrap:
    bash scripts/bootstrap.sh

clean-preview:
    @python3 "{{justfile_directory()}}/scripts/just_cleanup.py" preview

clean-deep-preview:
    @python3 "{{justfile_directory()}}/scripts/just_cleanup.py" preview-deep

clean-preview-deep: clean-deep-preview

clean:
    @python3 "{{justfile_directory()}}/scripts/just_cleanup.py" apply

clean-deep:
    @python3 "{{justfile_directory()}}/scripts/just_cleanup.py" apply-deep

test-cleanup:
    @PYTHONDONTWRITEBYTECODE=1 python3 -m unittest scripts.test_just_cleanup

registered_generated_files := "flutter/lib/app/bootstrap/application_lifecycle_coordinator.g.dart flutter/lib/app/bootstrap/application_presentation.g.dart flutter/lib/app/bootstrap/appearance_event_coordinator.g.dart flutter/lib/app/bootstrap/client_bootstrap.g.dart flutter/lib/app/bootstrap/foreground_execution_coordinator.g.dart flutter/lib/app/bootstrap/jobs_event_coordinator.g.dart flutter/lib/app/bootstrap/sources_event_coordinator.g.dart flutter/lib/app/platform/application/foreground_execution_host_composition.g.dart flutter/lib/app/platform/application/platform_readiness_controller.g.dart flutter/lib/app/routing/app_routes.g.dart flutter/lib/app/routing/app_router.g.dart flutter/lib/core/bridge/generated/frb_generated.dart flutter/lib/core/bridge/generated/frb_generated.io.dart flutter/lib/core/bridge/generated/lib.dart flutter/lib/core/bridge/generated/lib.freezed.dart flutter/lib/core/client/src/models.freezed.dart flutter/lib/features/jobs/application/active_job_summary_controller.g.dart flutter/lib/features/jobs/application/job_detail_controller.freezed.dart flutter/lib/features/jobs/application/job_detail_controller.g.dart flutter/lib/features/jobs/application/jobs_list_controller.freezed.dart flutter/lib/features/jobs/application/jobs_list_controller.g.dart flutter/lib/features/jobs/application/jobs_state.freezed.dart flutter/lib/features/jobs/jobs_composition.g.dart flutter/lib/features/library/application/library_state.freezed.dart flutter/lib/features/library/application/library_onboarding_routing.g.dart flutter/lib/features/library/library_composition.g.dart flutter/lib/features/settings/application/appearance_settings_controller.g.dart flutter/lib/features/settings/application/appearance_settings_dependencies.g.dart flutter/lib/features/settings/application/appearance_settings_state.freezed.dart flutter/lib/features/settings/settings_composition.g.dart flutter/lib/features/sources/application/add_library_folder_controller.freezed.dart flutter/lib/features/sources/application/add_library_folder_controller.g.dart flutter/lib/features/sources/application/local_filesystem_browser_controller.freezed.dart flutter/lib/features/sources/application/local_filesystem_browser_controller.g.dart flutter/lib/features/sources/application/root_detail_controller.freezed.dart flutter/lib/features/sources/application/root_detail_controller.g.dart flutter/lib/features/sources/application/root_list_controller.freezed.dart flutter/lib/features/sources/application/root_list_controller.g.dart flutter/lib/features/sources/application/sources_session_presentation.g.dart flutter/lib/features/sources/application/sources_state.freezed.dart flutter/lib/features/sources/application/source_entry_detail_controller.g.dart flutter/lib/features/sources/application/source_hierarchy_controller.g.dart flutter/lib/features/sources/application/source_hierarchy_state.freezed.dart flutter/lib/features/sources/presentation/library_folder_picker.g.dart flutter/lib/features/sources/sources_composition.g.dart flutter/lib/features/startup/application/app_readiness.g.dart flutter/lib/features/startup/application/startup_controller.g.dart flutter/lib/features/startup/application/startup_state.freezed.dart flutter/lib/features/startup/presentation/presentation_seams.g.dart"

generate:
    scripts/generate_frb.sh
    cd flutter && fvm dart run build_runner build --delete-conflicting-outputs
    find flutter/lib -type f \( -name '*.g.dart' -o -name '*.freezed.dart' \) -print0 | xargs -0 perl -pi -e 's/[ \t]+$//'

check-generated:
    @set -euo pipefail; \
      snapshot_dir="$(mktemp -d)"; \
      trap 'rm -rf "${snapshot_dir}"' EXIT; \
      registered_files=( {{registered_generated_files}} ); \
      before_generated="${snapshot_dir}/before-generated"; \
      mkdir -p "${before_generated}"; \
      for path in "${registered_files[@]}"; do \
        key="$(printf '%s' "${path}" | tr '/' '_')"; \
        if [[ -f "${path}" ]]; then \
          printf 'present\n' > "${before_generated}/${key}.state"; \
          cp "${path}" "${before_generated}/${key}.bytes"; \
        else \
          printf 'absent\n' > "${before_generated}/${key}.state"; \
        fi; \
      done; \
      find flutter/lib -type f \( -name '*.g.dart' -o -name '*.freezed.dart' \) -print | sort > "${snapshot_dir}/before.paths"; \
      just generate; \
      status=0; \
      for path in "${registered_files[@]}"; do \
        key="$(printf '%s' "${path}" | tr '/' '_')"; \
        before_state="$(<"${before_generated}/${key}.state")"; \
        if [[ "${before_state}" == present ]]; then \
          if [[ ! -f "${path}" ]] || ! cmp -s "${before_generated}/${key}.bytes" "${path}"; then \
            echo "Generated output changed: ${path}" >&2; status=1; \
          fi; \
        elif [[ -f "${path}" ]]; then \
          echo "Registered generated output was created: ${path}" >&2; status=1; \
        else \
          echo "Registered generated output is missing: ${path}" >&2; status=1; \
        fi; \
      done; \
      find flutter/lib -type f \( -name '*.g.dart' -o -name '*.freezed.dart' \) -print | sort > "${snapshot_dir}/after.paths"; \
      while IFS= read -r path; do \
        if [[ -z "${path}" ]]; then continue; fi; \
        known=false; \
        for registered in "${registered_files[@]}"; do \
          if [[ "${path}" == "${registered}" ]]; then known=true; break; fi; \
        done; \
        if [[ "${known}" != true ]]; then \
          echo "Unexpected generated output: ${path}" >&2; status=1; \
        fi; \
      done < <(cat "${snapshot_dir}/before.paths" "${snapshot_dir}/after.paths" | sort -u); \
      if rg -q '/Users/|/home/|/private/|C:\\\\' flutter/lib/core/bridge/generated/frb_generated.dart; then \
        echo "Generated FRB output contains a machine-local absolute path" >&2; status=1; \
      fi; \
      exit "${status}"

check-qualification-record:
    bash scripts/check_qualification_record.sh

format:
    @bash scripts/run_rust.sh cargo fmt --manifest-path rust/Cargo.toml --all
    cd flutter && fvm dart format .

_format-check:
    @bash scripts/run_rust.sh cargo fmt --manifest-path rust/Cargo.toml --all -- --check
    cd flutter && fvm dart format --output=none --set-exit-if-changed .

lint:
    @bash scripts/run_rust.sh cargo clippy --manifest-path rust/Cargo.toml --workspace --all-targets --all-features --locked -- -D warnings
    cd flutter && fvm flutter analyze --no-pub
    shellcheck scripts/*.sh

test-macos-rust-build-contract:
    bash scripts/test_macos_rust_build_environment.sh

test-macos-frb-exports:
    bash scripts/test_macos_frb_exports.sh

build-macos-release:
    bash scripts/run_rust.sh cargo build --manifest-path rust/Cargo.toml --package argus-bridge --release --locked
    cd flutter && fvm flutter build macos --release --no-pub

test-macos-release-linkage: build-macos-release
    bash scripts/check_macos_frb_exports.sh flutter/build/macos/Build/Products/Release/argus.app/Contents/MacOS/argus

build-macos-debug: test-macos-release-linkage
    cd flutter && fvm flutter build macos --debug --no-pub

_architecture:
    bash scripts/check_rust_dependencies.sh

# Validate selected Dart files, then run only the selected Flutter tests.
# Paths are comma-separated and relative to flutter/; tests are formatted too.
flutter-focused tests formats="":
    @bash scripts/run_flutter_focused.sh {{ quote(tests) }} {{ quote(formats) }}

# Repo-owned MCP smoke profile, intentionally narrower than 'just check'.
smoke:
    @PYTHONDONTWRITEBYTECODE=1 python3 -m unittest scripts.test_flutter_focused
    @just flutter-focused "test/features/jobs/jobs_feature_test.dart,test/features/sources/sources_feature_test.dart,test/core/bridge/frb_mapper_test.dart" "lib/features/jobs/presentation/job_detail_page.dart,lib/features/jobs/presentation/jobs_messages.dart,lib/features/jobs/presentation/jobs_page.dart,lib/features/sources/presentation/root_detail_page.dart"

test:
    just test-android-qualification
    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest scripts.test_deterministic_qualification
    cd flutter && fvm flutter build apk --release --config-only --target-platform android-arm64
    cd flutter/android && ./gradlew :app:testObserverMeasurementUnitTest --no-daemon
    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest scripts.test_observer_measurement_report
    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest scripts.test_flutter_focused
    just test-cleanup
    bash scripts/test_macos_frb_exports.sh
    bash scripts/test_macos_rust_build_environment.sh
    @bash scripts/run_rust.sh cargo test --manifest-path rust/Cargo.toml --workspace --all-features --locked
    cd flutter && fvm flutter test --no-pub

test-android-qualification:
    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s scripts/android_qualification -p 'test_*.py' -t .

check-qualification-archive:
    PYTHONDONTWRITEBYTECODE=1 python3 -m scripts.android_qualification.repository_checks archive

check-qualification-naming:
    PYTHONDONTWRITEBYTECODE=1 python3 -m scripts.android_qualification.repository_checks naming

qualify-android-fresh manifest host_flag="":
    @bash {{ quote(justfile_directory() + "/scripts/qualify_android_fresh.sh") }} --manifest {{ quote(manifest) }} {{ if host_flag == "" { "" } else { quote(host_flag) } }}

qualify-android-no-reset manifest host_flag="":
    @bash {{ quote(justfile_directory() + "/scripts/qualify_android_no_reset.sh") }} --manifest {{ quote(manifest) }} {{ if host_flag == "" { "" } else { quote(host_flag) } }}

test-phase-000-native:
    bash scripts/run_phase_000_native_tests.sh

test-phase-001-native:
    bash scripts/run_phase_001_native_tests.sh

test-local-filesystem-native:
    bash scripts/run_rust.sh cargo test --manifest-path rust/Cargo.toml --package argus-infrastructure --all-features --locked

test-library-desktop-qualification:
    bash scripts/run_library_desktop_qualification.sh

test-live-provider-qualification:
    bash scripts/run_live_provider_qualification.sh

test-deterministic-qualification:
    bash scripts/run_deterministic_qualification.sh

build-android-bridge:
    bash scripts/build_android_bridge.sh --debug

build-android-qualification:
    bash scripts/build_android_qualification.sh

verify-android-qualification apk="flutter/build/qualification/argus-qualification.apk" native_metadata="flutter/build/qualification/native-build.json":
    bash scripts/check_android_qualification_artifact.sh \
        --apk {{ quote(apk) }} \
        --native-metadata {{ quote(native_metadata) }}

build-android-debug:
    cd flutter && fvm flutter build apk --debug --target-platform android-arm64

build-android-release:
    bash scripts/build_android_release.sh

check-android-contract:
    bash scripts/check_android_package.sh --source-contract-only

check-android-package:
    bash scripts/check_android_package.sh flutter/build/app/outputs/flutter-apk/app-debug.apk

test-phase-002-android-bootstrap:
    bash scripts/run_phase_002_android_bootstrap_tests.sh

test-phase-002-android-local-filesystem:
    bash scripts/run_phase_002_android_local_filesystem_tests.sh

test-phase-002-android-scan:
    bash scripts/run_phase_002_android_scan_tests.sh

test-phase-002-android-foreground:
    bash scripts/run_phase_002_android_foreground_execution_tests.sh

test-phase-002-android-applicable-features:
    bash scripts/run_phase_002_android_applicable_features_tests.sh

test-phase-002-android-multi-root:
    bash scripts/run_phase_002_android_multi_root_tests.sh

test-phase-002-android-permission-reconciliation:
    bash scripts/run_phase_002_android_permission_reconciliation_tests.sh

test-phase-002-android-removable-volume:
    bash scripts/run_phase_002_android_removable_volume_tests.sh

test-phase-002-android-diagnostics:
    bash scripts/run_phase_002_android_diagnostics_tests.sh

test-phase-002-android-final:
    bash scripts/run_phase_002_android_final_tests.sh

test-library-android-qualification:
    bash scripts/run_library_android_qualification.sh

check: check-generated _format-check lint _architecture test check-qualification-archive check-qualification-naming check-qualification-record
