# Shared setup and checks for the installed service and foreground runner.

load_service_config() {
    CONFIG_FILE="$PROJECT_ROOT/config/app_config.json"
    CURRENT_ENV=$(jq -er '.current' "$CONFIG_FILE")
    DATA_ROOT=$(jq -er --arg env "$CURRENT_ENV" '.[$env].root_dir | strings | select(length > 0)' "$CONFIG_FILE")
    TEMP_ROOT=$(jq -er --arg env "$CURRENT_ENV" '.[$env].temp_dir | strings | select(length > 0)' "$CONFIG_FILE")
    DATABASE_FILE=$(jq -er --arg env "$CURRENT_ENV" '.[$env].database_path | strings | select(length > 0)' "$CONFIG_FILE")
    PORT=$(jq -er --arg env "$CURRENT_ENV" '.[$env].port // 8080' "$CONFIG_FILE")
    [[ "$DATA_ROOT" = /* ]] || DATA_ROOT="$PROJECT_ROOT/$DATA_ROOT"
    [[ "$TEMP_ROOT" = /* ]] || TEMP_ROOT="$PROJECT_ROOT/$TEMP_ROOT"
    [[ "$DATABASE_FILE" = /* ]] || DATABASE_FILE="$PROJECT_ROOT/$DATABASE_FILE"
    DATABASE_DIR=$(dirname "$DATABASE_FILE")
    CELERY_RUNTIME_DIR="$PROJECT_ROOT/logs/celery"
    COOKIE_FILE="$PROJECT_ROOT/cookies/cookies.txt"
    LOG_FILE="$PROJECT_ROOT/logs/ytdl-server.log"
    USE_COOKIES=$(jq -r --arg env "$CURRENT_ENV" '.[$env].cookies // false' "$CONFIG_FILE")
    CELERY_BEAT_SCHEDULE="$CELERY_RUNTIME_DIR/celerybeat-schedule"
}

as_service_user() {
    local account=$1
    shift
    local primary_group
    primary_group=$(id -g "$account")
    # Run the actual service as the child so it receives TERM directly.
    exec setpriv --reuid "$account" --regid "$primary_group" --init-groups \
        env XDG_CACHE_HOME="/var/cache/ytdl-server/$account" "$@"
}

prepare_service_paths() {
    if [[ ! -d "$DATABASE_DIR" || "$DATABASE_DIR" == "$PROJECT_ROOT/.database" ]]; then
        mkdir -p -- "$DATABASE_DIR"
        chgrp ytdl "$DATABASE_DIR"
        chmod 2770 "$DATABASE_DIR"
    fi
    mkdir -p -- "$DATA_ROOT" "$TEMP_ROOT" "$CELERY_RUNTIME_DIR" "$PROJECT_ROOT/cookies"
    chgrp ytdl "$PROJECT_ROOT" "$DATA_ROOT" "$TEMP_ROOT" "$CELERY_RUNTIME_DIR" "$PROJECT_ROOT/cookies"
    chmod g+rwxs "$PROJECT_ROOT"
    chmod 2770 "$DATA_ROOT" "$TEMP_ROOT" "$CELERY_RUNTIME_DIR" "$PROJECT_ROOT/cookies"
    touch -- "$DATABASE_FILE" "$LOG_FILE" "$COOKIE_FILE"
    chgrp ytdl "$DATABASE_FILE" "$LOG_FILE" "$COOKIE_FILE"
    chmod 774 "$DATABASE_FILE" "$LOG_FILE"
    chmod 660 "$COOKIE_FILE"
}

check_service_paths() {
    local account
    for account in ytdl-celery ytdl-uvicorn; do
        install -d -m 0700 -o "$account" -g "$(id -g "$account")" "/var/cache/ytdl-server/$account"
        (as_service_user "$account" sh -eu -c '
            for directory in "$1" "$2" "$3" "$4"; do
                if ! probe=$(mktemp "$directory/.ytdl-check.XXXXXXXX"); then
                    echo "Cannot create a file in $directory" >&2
                    exit 1
                fi
                rm -- "$probe"
            done
            test -r "$5" && test -w "$5" || {
                echo "Cannot read or write $5" >&2
                exit 1
            }
            if [ "$6" = true ] && ! test -r "$7"; then
                echo "Cannot read $7" >&2
                exit 1
            fi
            if ! test -w "$8"; then
                echo "Cannot write $8" >&2
                exit 1
            fi
            command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null
        ' sh "$DATA_ROOT" "$TEMP_ROOT" "$DATABASE_DIR" "$CELERY_RUNTIME_DIR" "$DATABASE_FILE" "$USE_COOKIES" "$COOKIE_FILE" "$LOG_FILE") || {
            echo "Destination or ffmpeg check failed for $account." >&2
            return 1
        }
        (as_service_user "$account" env PYTHONPATH="$PROJECT_ROOT/src" "$PROJECT_ROOT/.venv/bin/python" \
            -c 'from helpers import check_youtube_solver; check_youtube_solver()') || {
            echo "Python or Deno solver preflight failed for $account." >&2
            return 1
        }
    done
}
