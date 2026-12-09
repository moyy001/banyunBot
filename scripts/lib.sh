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

# BACKUP_ENCRYPTED is read by callers after sourcing lib.sh.
# shellcheck disable=SC2034
# Host-side only: these settings are never sourced from the application's .env.
configure_backup_encryption() {
  BACKUP_ENCRYPTED=0
  RECIPIENTS=${RELAY_BACKUP_RECIPIENTS_FILE-"$PROJECT_DIR/.local/backup-recipients"}
  if [ "${RELAY_BACKUP_ENCRYPTION+x}" = x ] && [ "${RELAY_BACKUP_ENCRYPTION:-}" != age ]; then
    printf '不支持 RELAY_BACKUP_ENCRYPTION 的设置；若启用加密请设为 age。\n' >&2
    return 1
  fi
  if [ "${RELAY_BACKUP_ENCRYPTION+x}" = x ] || [ "${RELAY_BACKUP_RECIPIENTS_FILE+x}" = x ] ||
     [ "${RELAY_BACKUP_IDENTITY_FILE+x}" = x ] || [ -e "$RECIPIENTS" ] || [ -L "$RECIPIENTS" ]; then
    BACKUP_ENCRYPTED=1
    command -v age >/dev/null 2>&1 || { printf '加密备份需要宿主机安装 age。\n' >&2; return 1; }
    if [ ! -f "$RECIPIENTS" ] || [ ! -r "$RECIPIENTS" ] || [ ! -s "$RECIPIENTS" ] ||
       ! age -R "$RECIPIENTS" </dev/null >/dev/null 2>&1; then
      printf '请检查备份接收者公钥文件，必须提供 age 可读取的有效公钥；未改用明文。\n' >&2
      return 1
    fi
  fi
}
