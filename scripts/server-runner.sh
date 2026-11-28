#!/bin/bash
set -euo pipefail
umask 0002

if [[ "$EUID" -ne 0 ]]; then
    echo "This script must be run as root" >&2
    exit 1
fi

SCRIPT_DIR=$(dirname "$(readlink -f "$0")")
PROJECT_ROOT=$(dirname "$SCRIPT_DIR")
cd "$PROJECT_ROOT/src"

if [[ -f "$PROJECT_ROOT/.env" ]]; then
    set -a
    source "$PROJECT_ROOT/.env"
    set +a
fi
export PATH="$PROJECT_ROOT/.venv/bin:/usr/local/bin:$PATH"
source "$SCRIPT_DIR/service-env.sh"
load_service_config
check_service_paths

PIDS=()
cleanup() {
    local status=$?
    trap - EXIT INT TERM
    if (( ${#PIDS[@]} )); then
        kill -TERM "${PIDS[@]}" 2>/dev/null || true
        wait || true
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 0' INT TERM

PYTHON="$PROJECT_ROOT/.venv/bin/python"
for component in worker beat; do
    if [[ "$component" == worker ]]; then
        celery_options=(--pool=solo --concurrency=1)
    else
        celery_options=(--schedule "$CELERY_BEAT_SCHEDULE")
    fi
    as_service_user ytdl-celery "$PYTHON" -m celery -A celery_app "$component" \
        --loglevel=INFO "${celery_options[@]}" &
    PIDS+=("$!")
done

as_service_user ytdl-uvicorn "$PYTHON" -m uvicorn main:app \
    --host 0.0.0.0 --port "$PORT" --workers 1 --log-level info &
PIDS+=("$!")

wait -n "${PIDS[@]}"
