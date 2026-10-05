#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(CDPATH='' cd -- "$SCRIPT_DIR/.." && pwd)

compose() {
  docker compose --project-directory "$PROJECT_DIR" -f "$PROJECT_DIR/compose.yaml" "$@"
}

require_project() {
  test -f "$PROJECT_DIR/compose.yaml" || {
    printf '找不到 compose.yaml：%s\n' "$PROJECT_DIR" >&2
    exit 1
  }
  test -f "$PROJECT_DIR/.env" || {
    printf '找不到 .env，请先执行：sudo bash scripts/install.sh\n' >&2
    exit 1
  }
}

wait_for_app() {
  timeout_seconds=${1:-300}
  elapsed=0
  while [ "$elapsed" -lt "$timeout_seconds" ]; do
    cid=$(compose ps -q app 2>/dev/null || true)
    if [ -n "$cid" ]; then
      state=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid" 2>/dev/null || true)
      case "$state" in
        healthy)
          printf '应用健康检查通过。\n'
          return 0
          ;;
        unhealthy|exited|dead)
          printf '应用状态异常：%s\n' "$state" >&2
          compose logs --tail=150 app >&2 || true
          return 1
          ;;
      esac
    fi
    sleep 5
    elapsed=$((elapsed + 5))
  done
  printf '等待应用健康超时（%ss）。\n' "$timeout_seconds" >&2
  compose logs --tail=150 app >&2 || true
  return 1
}

