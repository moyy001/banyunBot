#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
require_project

if [ "$#" -ne 1 ]; then
  printf '用法：sudo bash scripts/restore.sh backups/relay-TIMESTAMP.dump\n' >&2
  exit 2
fi
DUMP=$1
test -f "$DUMP" || { printf '备份不存在：%s\n' "$DUMP" >&2; exit 1; }
if [ -f "$DUMP.sha256" ]; then
  (cd "$(dirname "$DUMP")" && sha256sum -c "$(basename "$DUMP").sha256")
fi

printf '恢复会覆盖当前数据库。输入 RESTORE 继续：'
read -r answer
[ "$answer" = RESTORE ] || { printf '已取消。\n'; exit 0; }

printf '先保存当前数据库作为回滚点...\n'
"$SCRIPT_DIR/backup.sh"
compose stop app
trap 'compose up -d app >/dev/null 2>&1 || true' EXIT
compose exec -T db sh -c \
  'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < "$DUMP"
compose up -d app
wait_for_app 300
trap - EXIT
printf '恢复完成。\n'
