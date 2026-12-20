#!/usr/bin/env bash
set -euo pipefail

image="${HA_DOCKER_IMAGE:-ghcr.io/home-assistant/home-assistant:stable}"

docker run --rm --pull always \
  -e PYTHONPATH=/config \
  -v "$PWD/custom_components:/config/custom_components:ro" \
  "$image" \
  sh -euc '
    python -m venv --without-pip --system-site-packages /tmp/hombee-venv
    python -m pip --python /tmp/hombee-venv install --no-cache-dir "pymodbus>=3.11" >/tmp/hombee-pip-install.log
    export PATH="/tmp/hombee-venv/bin:$PATH"
    python - <<'"'"'PY'"'"'
import importlib
import homeassistant

modules = [
    "custom_components.hombee",
    "custom_components.hombee.autopilot",
    "custom_components.hombee.binary_sensor",
    "custom_components.hombee.climate",
    "custom_components.hombee.config_flow",
    "custom_components.hombee.coordinator",
    "custom_components.hombee.light",
    "custom_components.hombee.managed_lighting",
    "custom_components.hombee.modbus_client",
    "custom_components.hombee.number",
    "custom_components.hombee.select",
    "custom_components.hombee.sensor",
    "custom_components.hombee.switch",
]

for module in modules:
    importlib.import_module(module)

from custom_components.hombee.const import DOMAIN

assert DOMAIN == "hombee"
print("Home Assistant Docker import smoke passed")
PY
  '

contract_dir="$(mktemp -d "${PWD}/.ha-docker.XXXXXX")"
cleanup() {
  docker run --rm \
    -v "$contract_dir:/config" \
    "$image" \
    chown -R "$(id -u):$(id -g)" /config >/dev/null 2>&1 || true
  rm -rf "$contract_dir"
}
trap cleanup EXIT
run_contract() {
  local name="$1"
  local fixture="$2"
  local configuration="$3"
  local result_file="$4"
  local work="$contract_dir/$name"

  mkdir -p "$work/custom_components"
  cp -R custom_components/hombee "$work/custom_components/"
  cp -R "tests/ha_docker/custom_components/$fixture" "$work/custom_components/"
  cp "tests/ha_docker/$configuration" "$work/configuration.yaml"

  if ! docker run --rm \
    -v "$work:/config" \
    "$image" \
    sh -euc '
      python -m venv --without-pip --system-site-packages /tmp/hombee-venv
      python -m pip --python /tmp/hombee-venv install --no-cache-dir "pymodbus>=3.11" >/tmp/hombee-pip-install.log
      export PATH="/tmp/hombee-venv/bin:$PATH"
      python -m homeassistant --config /config
    ' >"$work/home-assistant.log" 2>&1; then
    tail -n 200 "$work/home-assistant.log"
    return 1
  fi

  if ! python3 - "$work/$result_file" <<'PYCODE'
import json
import sys
from pathlib import Path

result = json.loads(Path(sys.argv[1]).read_text())
if result.get("status") != "passed":
    raise SystemExit(json.dumps(result, indent=2))
PYCODE
  then
    tail -n 200 "$work/home-assistant.log"
    return 1
  fi
  echo "Home Assistant Docker $name contract passed"
}

run_contract managed-light hombee_managed_light_test configuration.yaml managed-light-result.json
run_contract autopilot hombee_autopilot_test autopilot.yaml autopilot-result.json
