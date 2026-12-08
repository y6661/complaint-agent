#!/usr/bin/env bash
# Uses its own Compose project and removes only the volumes made by this check.
set -euo pipefail
cd "$(dirname "$0")/.."
if ! command -v docker >/dev/null || ! docker compose version >/dev/null; then
  echo 'A running Docker installation with Compose is required.' >&2
  exit 77
fi
namespace="complaint-check-$(date +%s)-$$"
compose=(docker compose -p "$namespace" --profile demo)
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then "${compose[@]}" logs --no-color demo || true; fi
  "${compose[@]}" down --volumes --remove-orphans || true
  return "$status"
}
trap cleanup EXIT

"${compose[@]}" config --quiet
"${compose[@]}" up --build --detach --wait --wait-timeout 150 demo
"${compose[@]}" exec -T demo python -c '
import importlib.util, json, os, pathlib, urllib.request
with urllib.request.urlopen("http://127.0.0.1:8790/health", timeout=5) as response:
    health = json.load(response)
assert health["ok"] and health["demo"] and not health["llm"], health
assert os.geteuid() != 0
assert importlib.util.find_spec("research.plan_b.cognition")
pathlib.Path("/data/acceptance-marker").write_text("retained", encoding="utf-8")
try:
    pathlib.Path("/app/acceptance-marker").write_text("unexpected", encoding="utf-8")
except OSError:
    pass
else:
    raise AssertionError("program directory accepts writes")
'
"${compose[@]}" up --force-recreate --detach --wait --wait-timeout 150 demo
"${compose[@]}" exec -T demo python -c '
from pathlib import Path
assert Path("/data/acceptance-marker").read_text(encoding="utf-8") == "retained"
'
