#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="$BACKEND_DIR/docker-compose.yml"
MODE="${1:-stop}"

compose() {
    docker compose --project-directory "$BACKEND_DIR" -f "$COMPOSE_FILE" "$@"
}

if [[ "$MODE" == "--help" || "$MODE" == "-h" || "$MODE" == "help" ]]; then
    cat <<'EOF'
Usage: ./scripts/stop.sh [stop|down]

  stop   Stop all Latice Compose services and keep their containers and data
  down   Remove the stopped containers and network; named volumes are kept
EOF
    exit 0
fi

if [[ "$MODE" != "stop" && "$MODE" != "down" ]]; then
    echo "Unknown stop mode: $MODE (expected 'stop' or 'down')." >&2
    exit 2
fi

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
    echo "Docker Compose is not available; no Compose services were stopped." >&2
    exit 1
fi

if [[ "$MODE" == "down" ]]; then
    compose down --remove-orphans
    echo "Stopped and removed Latice containers and network. Named volumes were kept."
else
    compose stop
    echo "Stopped Latice Compose services. Containers and named volumes were kept."
fi
