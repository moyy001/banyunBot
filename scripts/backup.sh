#!/usr/bin/env sh
set -eu
umask 077

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
require_project

OUT_DIR=${1:-$PROJECT_DIR/backups}
mkdir -p "$OUT_DIR"
OUT_DIR=$(CDPATH='' cd -- "$OUT_DIR" && pwd)
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
WORK=$(mktemp -d "$OUT_DIR/.relay-$STAMP-XXXXXX")
OUT="$OUT_DIR/relay-$STAMP-$$.backup"
WAS_RUNNING=$(compose ps --status running -q app)
cleanup() {
  result=$?
  trap - EXIT HUP INT TERM
  rm -rf -- "$WORK"
  if [ -n "$WAS_RUNNING" ]; then
    if ! compose up -d app; then result=1; fi
  fi
  exit "$result"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

if [ -n "$WAS_RUNNING" ]; then compose stop app; fi
compose exec -T db sh -c \
  'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$WORK/database.dump"
test -s "$WORK/database.dump"
compose run --rm -T --no-deps --user 0 --entrypoint sh app -c \
  'mkdir -p /data/accounts /data/relay-snapshots /data/logo-templates; exec tar -cf - -C /data accounts relay-snapshots logo-templates' \
  > "$WORK/volumes.tar"
tar -tf "$WORK/volumes.tar" > /dev/null
cp "$PROJECT_DIR/.env" "$WORK/config.env"
printf 'telegram-relay-full-v1\n' > "$WORK/FORMAT"
(cd "$WORK" && sha256sum database.dump volumes.tar config.env FORMAT > SHA256SUMS)
mv -- "$WORK" "$OUT"
if [ -n "${RELAY_BACKUP_RECEIPT:-}" ]; then
  printf '%s\n' "$OUT" > "$RELAY_BACKUP_RECEIPT"
fi
printf '完整备份完成：%s\n' "$OUT"
printf '包含数据库、媒体快照、账号 Session、Logo 模板和环境配置；请保存在受控位置。\n'

