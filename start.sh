#!/usr/bin/env bash
# Local-only, portable studio launcher without any personal account or database.
set -euo pipefail
cd "$(dirname "$0")"
ROOT="$(pwd -P)"
if [[ -n "${PYTHON:-}" ]]; then
  PY="$PYTHON"
elif [[ -x "$ROOT/.venv/bin/python" ]]; then
  PY="$ROOT/.venv/bin/python"
else
  PY=python3
fi
export DATA_ROOT="${DATA_ROOT:-$ROOT/data}"
export JOB_DATABASE="${JOB_DATABASE:-$DATA_ROOT/jobs.sqlite3}"
export WRITER_EXECUTION_ENABLED="${WRITER_EXECUTION_ENABLED:-0}"
export WRITER_FRONTIER_ENABLED="${WRITER_FRONTIER_ENABLED:-0}"
export BUILDER_EXECUTION_ENABLED="${BUILDER_EXECUTION_ENABLED:-0}"
mkdir -p "$DATA_ROOT/craft" "$DATA_ROOT/screenplays" "$(dirname "$JOB_DATABASE")"

worker_pid=''
cleanup() {
  if [[ -n "$worker_pid" ]]; then
    kill "$worker_pid" 2>/dev/null || true
    wait "$worker_pid" 2>/dev/null || true
  fi
}
trap cleanup EXIT
if [[ "$WRITER_EXECUTION_ENABLED" == 1 ]]; then
  [[ "$WRITER_FRONTIER_ENABLED" == 1 ]] || { echo "Enable the configured model provider explicitly before starting the writer worker." >&2; exit 1; }
  [[ -n "${CRAFT_DSN:-}" && -n "${SCREENPLAY_DSN:-}" ]] || { echo "Configure both knowledge databases before starting the writer worker." >&2; exit 1; }
  "$PY" -u -m src.writer.worker &
  worker_pid=$!
fi
echo "Studio: http://127.0.0.1:${PORT:-8000}/builder#writer"
echo "The application is local-only. Model execution defaults to disabled."
"$PY" -m uvicorn main:app --host 127.0.0.1 --port "${PORT:-8000}"
