#!/usr/bin/env sh
set -eu
umask 077

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
require_project

if [ "$#" -ne 1 ]; then
  printf '用法：sudo bash scripts/restore.sh backups/relay-TIMESTAMP.backup（或旧 .dump）\n' >&2
  exit 2
fi
BACKUP=$1
FULL=0
if [ -d "$BACKUP" ]; then
  FULL=1
  BACKUP=$(CDPATH='' cd -- "$BACKUP" && pwd)
  test "$(cat "$BACKUP/FORMAT")" = telegram-relay-full-v1
  (cd "$BACKUP" && sha256sum -c SHA256SUMS)
  DUMP="$BACKUP/database.dump"
  compose run --rm -T --no-deps --entrypoint python app \
    -m relay.backup_archive validate < "$BACKUP/volumes.tar"
else
  DUMP=$BACKUP
  test -f "$DUMP" || { printf '备份不存在：%s\n' "$DUMP" >&2; exit 1; }
  if [ -f "$DUMP.sha256" ]; then
    (cd "$(dirname "$DUMP")" && sha256sum -c "$(basename "$DUMP").sha256")
  fi
fi
test -s "$DUMP"

printf '恢复会覆盖数据库；完整备份还会替换账号、媒体快照和 Logo 模板。输入 RESTORE 继续：'
read -r answer
[ "$answer" = RESTORE ] || { printf '已取消。\n'; exit 0; }

compose stop app
# On any failure keep the application stopped, preventing sends from partial state.
printf '先保存当前完整状态作为回滚点...\n'
sh "$SCRIPT_DIR/backup.sh"
compose exec -T db sh -c \
  'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --exit-on-error --single-transaction --clean --if-exists' < "$DUMP"
if [ "$FULL" -eq 1 ]; then
  compose run --rm -T --no-deps --entrypoint python app \
    -m relay.backup_archive restore < "$BACKUP/volumes.tar"
  printf '环境配置已保存在 %s/config.env；本机 .env 未覆盖，迁移时请先核对配置。\n' "$BACKUP"
fi
compose up -d app
wait_for_app 300
printf '恢复完成。\n'

