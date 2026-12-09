#!/usr/bin/env sh
set -eu
umask 077

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
require_project
configure_backup_encryption

OUT_DIR=${1:-$PROJECT_DIR/backups}
mkdir -p "$OUT_DIR"
OUT_DIR=$(CDPATH='' cd -P -- "$OUT_DIR" && pwd)
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
PUBLISH=
WORK=
WAS_RUNNING=
OUT="$OUT_DIR/relay-$STAMP-$$.backup"
cleanup() {
  result=$?
  trap - EXIT HUP INT TERM
  if [ -n "$WORK" ]; then rm -rf -- "$WORK"; fi
  if [ -n "$PUBLISH" ]; then rm -rf -- "$PUBLISH"; fi
  if [ -n "$WAS_RUNNING" ]; then
    if ! compose up -d app; then result=1; fi
  fi
  exit "$result"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

PUBLISH=$(mktemp -d "$OUT_DIR/.relay-$STAMP-XXXXXX")
if [ "$BACKUP_ENCRYPTED" -eq 1 ]; then
  # Never stage a plaintext dump, tar or config on the backup destination.
  TMP_ROOT=$(CDPATH='' cd -P -- "${TMPDIR:-/tmp}" && pwd)
  case "$TMP_ROOT/" in
    "$OUT_DIR/"*) printf '明文暂存目录 TMPDIR 不能位于加密备份目的地内。\n' >&2; exit 1 ;;
  esac
  WORK=$(mktemp -d "$TMP_ROOT/relay-backup.XXXXXX")
  # Pin one recipient set for every member if operators rotate keys mid-backup.
  cp -- "$RECIPIENTS" "$WORK/recipients"
  RECIPIENTS=$WORK/recipients
else
  WORK=$PUBLISH
  printf '未配置 age 公钥，正在创建明文完整备份。请按账号凭据的保密级别存放。\n' >&2
fi
WAS_RUNNING=$(compose ps --status running -q app)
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
if [ "$BACKUP_ENCRYPTED" -eq 1 ]; then
  printf 'telegram-relay-age-v1\n' > "$PUBLISH/FORMAT"
  for member in database.dump volumes.tar config.env SHA256SUMS; do
    if ! age -R "$RECIPIENTS" < "$WORK/$member" > "$PUBLISH/$member.age" 2>/dev/null; then
      printf 'age 加密失败；未发布备份，请检查公钥、磁盘空间与文件权限。\n' >&2
      exit 1
    fi
  done
fi
test ! -e "$OUT" || { printf '备份目标已存在；未替换已有备份。\n' >&2; exit 1; }
mv -- "$PUBLISH" "$OUT"
if [ -n "${RELAY_BACKUP_RECEIPT:-}" ]; then
  printf '%s\n' "$OUT" > "$RELAY_BACKUP_RECEIPT"
fi
printf '完整备份完成：%s\n' "$OUT"
printf '包含数据库、媒体快照、账号 Session、Logo 模板和环境配置；请保存在受控位置。\n'

