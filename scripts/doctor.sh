#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
require_project

failed=0
check() {
  name=$1
  shift
  if "$@" >/dev/null 2>&1; then
    printf '[OK] %s\n' "$name"
  else
    printf '[FAIL] %s\n' "$name"
    failed=1
  fi
}

check 'Docker daemon' docker info
check 'Docker Compose 配置' compose config --quiet
check '.env 权限为 600/400' sh -c '[ "$(stat -c %a "$1")" = 600 ] || [ "$(stat -c %a "$1")" = 400 ]' sh "$PROJECT_DIR/.env"
check '数据库容器运行' sh -c '[ "$(docker inspect -f "{{.State.Status}}" "$1")" = running ]' sh "$(compose ps -q db)"
check '应用容器健康' sh -c '[ "$(docker inspect -f "{{.State.Health.Status}}" "$1")" = healthy ]' sh "$(compose ps -q app)"
check '应用配置校验' compose exec -T app python -m relay.cli config-check

printf '\n容器状态：\n'
compose ps
printf '\n磁盘占用：\n'
df -h "$PROJECT_DIR" || true
printf '\n应用最近 30 行日志：\n'
compose logs --tail=30 app || true
exit "$failed"

