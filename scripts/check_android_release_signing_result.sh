#!/usr/bin/env bash
# Check the full Gradle result before producing a bounded safe diagnostic.

set -u

if [[ $# -ne 2 ]]; then
  exit 2
fi

gradle_status=$1
log_file=$2
if [[ ! $gradle_status =~ ^[0-9]{1,3}$ ]]; then
  exit 2
fi
status_value=$((10#$gradle_status))
if ((status_value > 255)); then
  exit 2
fi

assertion_outcome=''
missing_field=''
if ((status_value == 0)); then
  assertion_outcome='unexpected_success'
  printf 'ordinary packageRelease unexpectedly succeeded without signing values\n' >&2
else
  for field in \
    ARGUS_RELEASE_KEYSTORE \
    ARGUS_RELEASE_STORE_PASSWORD \
    ARGUS_RELEASE_KEY_ALIAS \
    ARGUS_RELEASE_KEY_PASSWORD; do
    if ! grep -Fq -- "$field" "$log_file" 2>/dev/null; then
      assertion_outcome='missing_required_field'
      missing_field=$field
      printf 'release failure did not identify %s\n' "$field" >&2
      break
    fi
  done
fi

if [[ -z $assertion_outcome ]]; then
  exit 0
fi

script_directory=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd 2>/dev/null) 2>/dev/null || script_directory=''
diagnostic=''
if [[ -n $script_directory ]]; then
  diagnostic=$(python3 "$script_directory/android_qualification/release_signing_diagnostics.py" \
    report "$status_value" "$assertion_outcome" "$missing_field" "$log_file" 2>/dev/null) || diagnostic=''
fi

if [[ -z $diagnostic || ${#diagnostic} -gt 1024 || $diagnostic == *$'\n'* ]]; then
  missing_json='null'
  if [[ -n $missing_field ]]; then
    missing_json="\"$missing_field\""
  fi
  diagnostic=$(printf '{"assertion_outcome":"%s","diagnostic_status":"fallback","evidence_classification":"unavailable","evidence_subtypes":[],"fallback_reason":"supervisor_failed","gradle_exit_status":%s,"missing_field":%s}' \
    "$assertion_outcome" "$status_value" "$missing_json")
fi

printf '%s\n' "$diagnostic"
exit 1
