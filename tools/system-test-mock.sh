#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

IMAGE="${LIVINGPROOF_RUNTIME_IMAGE:?LIVINGPROOF_RUNTIME_IMAGE is required}"
DIST_DIR="${DIST_DIR:-dist}"
FIXTURES_DIR="${FIXTURES_DIR:-fixtures/system-mock}"
CHECKS_DIR="${CHECKS_DIR:-tools/system_test}"
OUT_DIR="${OUT_DIR:-artifacts/mock-run}"
VERIFIER_ARGS=(--robot mock)

if [ ! -f "$DIST_DIR/SHA256SUMS" ]; then
  echo "Missing $DIST_DIR/SHA256SUMS. Run 'task package' first." >&2
  exit 1
fi

(cd "$DIST_DIR" && sha256sum --strict -c SHA256SUMS)

wheels=("$DIST_DIR"/*.whl)
if [ "${#wheels[@]}" -ne 1 ] || [ ! -f "${wheels[0]}" ]; then
  echo "Expected exactly one wheel in $DIST_DIR, found ${#wheels[@]}." >&2
  exit 1
fi

wheel_path="${wheels[0]}"
wheel_name="$(basename "$wheel_path")"
wheel_sha256="$(awk -v name="$wheel_name" '$2 == name { print $1 }' "$DIST_DIR/SHA256SUMS")"
if [ -z "$wheel_sha256" ]; then
  echo "Could not find SHA256 for $wheel_name in $DIST_DIR/SHA256SUMS." >&2
  exit 1
fi

expected_version="${wheel_name#livingproof_verifier-}"
expected_version="${expected_version%%-*}"

rm -rf "$OUT_DIR"
mkdir -p "$OUT_DIR"

abs_dist="$(cd "$DIST_DIR" && pwd)"
abs_fixtures="$(cd "$FIXTURES_DIR" && pwd)"
abs_checks="$(cd "$CHECKS_DIR" && pwd)"
abs_out="$(cd "$OUT_DIR" && pwd)"

host_uid="$(id -u)"
host_gid="$(id -g)"
artifact_name="${MOCK_RUN_ARTIFACT_NAME:-mock-run}"
outcome="fail"

write_summary() {
  {
    echo "### Mock system test (${outcome})"
    echo "- Artifact: \`${artifact_name}\`"
    echo "- Runtime image: \`${IMAGE}\`"
    echo "- Verifier version: \`${expected_version}\`"
    echo "- Wheel: \`${wheel_name}\`"
    echo "- Wheel SHA256: \`${wheel_sha256}\`"
    echo "- Output: \`${OUT_DIR}\`"
  } | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
}
trap write_summary EXIT

docker run --rm --network none \
  -v "${abs_dist}:/mnt/dist:ro" \
  -v "${abs_fixtures}:/mnt/fixtures:ro" \
  -v "${abs_checks}:/mnt/checks:ro" \
  -v "${abs_out}:/mnt/out" \
  -e "HOST_UID=${host_uid}" \
  -e "HOST_GID=${host_gid}" \
  --entrypoint /bin/sh \
  "$IMAGE" \
  -c '
    set -eu
    trap "if [ -n \"\${HOST_UID:-}\" ] && [ -n \"\${HOST_GID:-}\" ]; then chown -R \"\${HOST_UID}:\${HOST_GID}\" /mnt/out || true; fi" EXIT
    expected_ver="$1"
    shift
    /opt/livingproof/bin/python /mnt/checks/checks.py \
      --expected-version "$expected_ver" \
      -- "$@"
  ' _ "$expected_version" "${VERIFIER_ARGS[@]}"

outcome="pass"
