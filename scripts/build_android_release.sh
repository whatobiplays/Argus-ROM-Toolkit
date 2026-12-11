#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SIGNING_FIELDS=(
  ARGUS_RELEASE_KEYSTORE
  ARGUS_RELEASE_STORE_PASSWORD
  ARGUS_RELEASE_KEY_ALIAS
  ARGUS_RELEASE_KEY_PASSWORD
)

# shellcheck disable=SC1091
source "${ROOT_DIR}/scripts/android_sdk_common.sh"

missing_fields=0
for name in "${SIGNING_FIELDS[@]}"; do
if [[ -z "${!name:-}" ]]; then
    printf 'Release signing configuration is missing: %s\n' "${name}" >&2
    missing_fields=1
  fi
done
if (( missing_fields != 0 )); then
  printf 'Set the required release signing environment variables before building.\n' >&2
  exit 1
fi
case "${ARGUS_RELEASE_KEYSTORE}" in
  /*|[A-Za-z]:[\\/]*) ;;
  *)
    printf 'Release signing configuration is invalid: ARGUS_RELEASE_KEYSTORE must be an absolute path\n' >&2
    exit 1
    ;;
esac
if [[ ! -f "${ARGUS_RELEASE_KEYSTORE}" || ! -r "${ARGUS_RELEASE_KEYSTORE}" ]]; then
  printf 'Release signing configuration is invalid: %s is missing or unreadable\n' \
    'ARGUS_RELEASE_KEYSTORE' >&2
  exit 1
fi
signer_reference="${ARGUS_RELEASE_CERTIFICATE_SHA256:-}"
normalized_signer_reference="${signer_reference//:/}"
if [[ ! "${normalized_signer_reference}" =~ ^[[:xdigit:]]{64}$ ]]; then
  printf 'Release admission requires ARGUS_RELEASE_CERTIFICATE_SHA256 as a 64-digit SHA-256 reference\n' >&2
  exit 1
fi

# Keep both source snapshots outside the repository.
source_state_dir="$(mktemp -d "${TMPDIR:-/tmp}/argus-release-source-state.XXXXXX")"
trap 'rm -rf "${source_state_dir}"' EXIT
capture_source_state() {
  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="${ROOT_DIR}" python3 \
    -m scripts.android_qualification.packaging source-state \
    --root "${ROOT_DIR}" \
    --output "$1"
}
source_state_before="${source_state_dir}/before.json"
source_state_after="${source_state_dir}/after.json"
capture_source_state "${source_state_before}"

(
  cd "${ROOT_DIR}/flutter"
  fvm flutter build apk --release --target-platform android-arm64
)
capture_source_state "${source_state_after}"
if ! cmp -s "${source_state_before}" "${source_state_after}"; then
  printf 'Release build changed source state; rejecting package\n' >&2
  exit 1
fi

release_output="${ROOT_DIR}/flutter/build/app/outputs/apk/release"
apk_path="${release_output}/app-release.apk"
gradle_metadata="${release_output}/output-metadata.json"
native_metadata_source="${ROOT_DIR}/flutter/build/native-jni/release/native-build.json"
native_metadata="${release_output}/native-build.json"
release_record="${release_output}/release-build.json"
if [[ ! -f "${apk_path}" ]]; then
  printf 'Expected release APK was not produced: %s\n' "${apk_path}" >&2
  exit 1
fi
if [[ ! -f "${gradle_metadata}" ]]; then
  printf 'Release Gradle output metadata is missing: %s\n' "${gradle_metadata}" >&2
  exit 1
fi
if [[ ! -f "${native_metadata_source}" ]]; then
  printf 'Release native Cargo build metadata is missing: %s\n' \
    "${native_metadata_source}" >&2
  exit 1
fi
cp "${native_metadata_source}" "${native_metadata}"

PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="${ROOT_DIR}" python3 \
  -m scripts.android_qualification.packaging verify-release \
  --root "${ROOT_DIR}" \
  --apk "${apk_path}" \
  --native-metadata "${native_metadata}" \
  --gradle-output-metadata "${gradle_metadata}" \
  --expected-signer-sha256 "${normalized_signer_reference}" \
  --release-record "${release_record}"
