#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

IMAGE="${LIVINGPROOF_RUNTIME_IMAGE:?LIVINGPROOF_RUNTIME_IMAGE is required}"
DIST_DIR="${DIST_DIR:-dist}"
OUT_DIR="${OUT_DIR:-artifacts/mock-run}"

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
abs_out="$(cd "$OUT_DIR" && pwd)"

docker run --rm --network none \
  -v "${abs_dist}:/mnt/dist:ro" \
  -v "${abs_out}:/mnt/out" \
  -e "EXPECTED_VERSION=${expected_version}" \
  -e "HOST_UID=$(id -u)" \
  -e "HOST_GID=$(id -g)" \
  --entrypoint /bin/sh \
  "$IMAGE" \
  -c '
    set -eu
    /opt/livingproof/bin/python -m pip install --no-deps --no-index --force-reinstall /mnt/dist/*.whl

    installed_version="$(/opt/livingproof/bin/python -c "from importlib.metadata import version; print(version(\"livingproof-verifier\"))")"
    if [ "$installed_version" != "$EXPECTED_VERSION" ]; then
      echo "Installed version $installed_version does not match built wheel version $EXPECTED_VERSION" >&2
      exit 1
    fi

    cli_version="$(/opt/livingproof/bin/livingproof-verifier --version)"
    case "$cli_version" in
      *"$EXPECTED_VERSION"*) ;;
      *)
        echo "CLI --version output ($cli_version) does not contain $EXPECTED_VERSION" >&2
        exit 1
        ;;
    esac

    mock_descriptor="$(/opt/livingproof/bin/python -c "import livingproof_evaluator_mock as m; print(m.DESCRIPTORS_ROOT / \"mock-evaluator-pass.json\")")"
    test -f "$mock_descriptor"

    mkdir -p /tmp/mock-cfg
    cat > /tmp/mock-cfg/manifest.json <<JSON
{
  "format": "livingproof-mock-evidence/1.0.0",
  "trial": "mock-system-test"
}
JSON
    /opt/livingproof/bin/python -c "
import json, pathlib
cfg = {
    \"format\": \"livingproof-verifier-config/1.0.0\",
    \"trial\": {\"name\": \"mock-system-test\", \"evidence_manifest\": \"manifest.json\"},
    \"evaluators\": [{\"descriptor\": \"$mock_descriptor\"}],
}
pathlib.Path(\"/tmp/mock-cfg/config.json\").write_text(json.dumps(cfg, indent=2) + \"\n\", encoding=\"utf-8\")
"

    livingproof verifier run \
      --config /tmp/mock-cfg/config.json \
      --output /mnt/out \
      --robot mock \
      --result-file /tmp/result.env

    cat /tmp/result.env
    run_json="$(sed -n "s/^run_json=//p" /tmp/result.env)"
    test -n "$run_json"
    test -f "$run_json"
    run_dir="$(dirname "$run_json")"
    find "$run_dir" -name "*.mcap" | grep -q .

    /opt/livingproof/bin/livingproof-results verify "$run_dir"

    if [ -n "${HOST_UID:-}" ] && [ -n "${HOST_GID:-}" ]; then
      chown -R "${HOST_UID}:${HOST_GID}" /mnt/out
    fi
  '

run_jsons=("$OUT_DIR"/runs/*/run.json)
if [ "${#run_jsons[@]}" -ne 1 ] || [ ! -f "${run_jsons[0]}" ]; then
  echo "Expected one run.json under $OUT_DIR/runs/*/, found ${#run_jsons[@]}." >&2
  exit 1
fi
if [ -z "$(find "$OUT_DIR/runs" -name '*.mcap' -print -quit)" ]; then
  echo "Expected MCAP observation file under $OUT_DIR/runs/." >&2
  exit 1
fi

echo "Mock system test passed:"
echo "  Image: $IMAGE"
echo "  Verifier version: $expected_version"
echo "  Wheel: $wheel_name"
echo "  Wheel SHA256: $wheel_sha256"
echo "  Output: $OUT_DIR"
