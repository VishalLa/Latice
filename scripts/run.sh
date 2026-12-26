#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BACKEND_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"
COMPOSE_FILE="$BACKEND_DIR/docker-compose.yml"
MODE="${1:-up}"
if [[ $# -gt 0 ]]; then
    shift
fi

compose() {
    docker compose --project-directory "$BACKEND_DIR" -f "$COMPOSE_FILE" "$@"
}

require_compose() {
    if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
        echo "Docker Compose is required. Install Docker Compose v2 and try again." >&2
        exit 1
    fi
}

print_usage() {
    cat <<'EOF'
Usage: ./scripts/run.sh [MODE] [args...]

Modes:
  up, full       Build and start the complete Docker Compose stack (default)
  dev            Start the complete stack in the background
  api            Start the API and its dependencies
  workers        Start the entry, matcher, service, and legacy workers
  cli            Alias for local-api
  ollama         Start Ollama and ensure the configured model is available
  local-api      Run main.py using Backend/.venv in the current terminal
  status         Show the Compose service status
  logs [service] Follow logs for the stack or selected services
  stop           Stop the Compose stack (same as scripts/stop.sh)
  help           Show this message

Examples:
  ./scripts/run.sh
  ./scripts/run.sh logs api matcher_worker
  ./scripts/run.sh local-api
EOF
}

case "$MODE" in
    help|--help|-h)
        print_usage
        ;;
    up|full|dev)
        require_compose
        compose up --build -d "$@"
        compose ps
        ;;
    api)
        require_compose
        compose up --build -d api "$@"
        compose ps
        ;;
    workers|celery-only)
        require_compose
        compose up --build -d entry_worker matcher_worker service_worker legacy_worker "$@"
        compose ps
        ;;
    ollama|ollama-only)
        require_compose
        compose up -d ollama_model
        ;;
    local-api|cli)
        if [[ ! -x "$BACKEND_DIR/.venv/bin/python" ]]; then
            echo "Backend/.venv/bin/python is missing. Create the virtual environment and install Backend dependencies first." >&2
            exit 1
        fi
        cd "$BACKEND_DIR"
        exec "$BACKEND_DIR/.venv/bin/python" main.py "$@"
        ;;
    status|ps)
        require_compose
        compose ps "$@"
        ;;
    logs|log)
        require_compose
        compose logs --follow "$@"
        ;;
    stop|down)
        exec "$SCRIPT_DIR/stop.sh" "$MODE" "$@"
        ;;
    *)
        echo "Unknown mode: $MODE" >&2
        print_usage >&2
        exit 2
        ;;
esac
