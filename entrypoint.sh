#!/bin/sh
dir="$HOME/.nanobot"

# Never fall through to the agent as root if the privilege drop fails.
if [ "$(id -u)" = "0" ]; then
    chown -R nanobot:nanobot "$dir" 2>/dev/null || echo "[entrypoint] warning: chown $dir failed"
    if setpriv --reuid=nanobot --regid=nanobot --init-groups true 2>/dev/null; then
        echo "[entrypoint] dropping privileges to nanobot via setpriv"
        exec setpriv --reuid=nanobot --regid=nanobot --init-groups "$0" "$@"
    fi
    echo "[entrypoint] error: started as root but setpriv privilege drop failed — refusing to run as root" >&2
    exit 1
fi

if [ -d "$dir" ] && [ ! -w "$dir" ]; then
    owner_uid=$(stat -c %u "$dir" 2>/dev/null || stat -f %u "$dir" 2>/dev/null)
    cat >&2 <<EOF
Error: $dir is not writable (owned by UID $owner_uid, running as UID $(id -u)).

Fix (pick one):
  Host:   sudo chown -R 1000:1000 ~/.nanobot
  Docker: docker run --user \$(id -u):\$(id -g) ...
  Podman: podman run --userns=keep-id ...
EOF
    exit 1
fi

# Render keeps environment references in its deployment template. Local
# Compose generates and validates its initial config through Python instead.
STATE_SYNC=/app/scripts/render_state_sync.py
if [ "$RENDER" = "true" ]; then
    config="$dir/config.json"
    mkdir -p "$dir" || exit 1
    # Free-tier Render has no persistent disk: restore ~/.nanobot from the
    # private state repo in GitHub before considering a fresh template config.
    # A restore failure must not block the gateway from starting.
    if [ -n "$NANOBOT_STATE_REPO_URL" ]; then
        if python "$STATE_SYNC" restore; then
            echo "[entrypoint] state restored from GitHub state repo"
        else
            echo "[entrypoint] warning: state restore failed — starting fresh if no config exists" >&2
        fi
    fi
    if [ ! -f "$config" ]; then
        echo "[entrypoint] initializing $config from render-config.json"
        cp /app/render-config.json "$config" || exit 1
    else
        echo "[entrypoint] existing $config found — leaving it in place"
    fi
    set -- "$@" --config "$config"
elif [ "$NANOBOT_DOCKER_BOOTSTRAP" = "1" ] && [ "$1" = "gateway" ]; then
    # Explicit config selectors belong to the CLI; bootstrap only the default instance.
    initialize_default=1
    for argument in "$@"; do
        case "$argument" in
            --config|--config=*|-c*) initialize_default=0; break ;;
        esac
    done
    if [ "$initialize_default" = "1" ]; then
        config="$dir/config.json"
        python -m nanobot.cli.docker_bootstrap "$config" || exit 1
        set -- "$@" --config "$config"
    fi
fi

# On Render with a state repo, supervise instead of exec: a background watcher
# pushes state periodically, and the trap below pushes once more when Render
# stops the container. Local/Docker runs keep the plain exec path unchanged.
if [ "$RENDER" = "true" ] && [ -n "$NANOBOT_STATE_REPO_URL" ] && [ -f "$STATE_SYNC" ]; then
    python "$STATE_SYNC" watch &
    watcher_pid=$!
    child_pid=""
    cleanup() {
        trap - TERM INT
        echo "[entrypoint] shutdown signal — stopping gateway and pushing state"
        [ -n "$child_pid" ] && kill "$child_pid" 2>/dev/null
        [ -n "$child_pid" ] && wait "$child_pid" 2>/dev/null
        kill "$watcher_pid" 2>/dev/null
        wait "$watcher_pid" 2>/dev/null
        python "$STATE_SYNC" push || true
        exit 0
    }
    trap cleanup TERM INT
    nanobot "$@" &
    child_pid=$!
    wait "$child_pid"
    status=$?
    trap - TERM INT
    kill "$watcher_pid" 2>/dev/null
    wait "$watcher_pid" 2>/dev/null
    python "$STATE_SYNC" push || true
    exit "$status"
fi

exec nanobot "$@"
