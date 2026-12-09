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
ENCRYPTED_INPUT=0
FORMAT=
SCRATCH=
cleanup() {
  if [ -n "$SCRATCH" ]; then rm -rf -- "$SCRATCH"; fi
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
if [ -d "$BACKUP" ]; then
  if [ ! -f "$BACKUP/FORMAT" ] || [ -L "$BACKUP/FORMAT" ] ||
     [ "$(wc -c < "$BACKUP/FORMAT")" -gt 64 ]; then
    printf '缺少有效的备份格式标记。\n' >&2; exit 1
  fi
  FORMAT=$(cat "$BACKUP/FORMAT")
fi
if [ "${FORMAT:-}" = telegram-relay-age-v1 ]; then
  ENCRYPTED_INPUT=1
  # The pre-restore rollback snapshot must not leak the current state either.
  RELAY_BACKUP_ENCRYPTION=${RELAY_BACKUP_ENCRYPTION-age}
  export RELAY_BACKUP_ENCRYPTION
fi
configure_backup_encryption
if [ -d "$BACKUP" ]; then
  FULL=1
  BACKUP=$(CDPATH='' cd -- "$BACKUP" && pwd)
  if [ "$ENCRYPTED_INPUT" -eq 1 ]; then
    IDENTITY=${RELAY_BACKUP_IDENTITY_FILE:-}
    if [ ! -f "$IDENTITY" ] || [ ! -r "$IDENTITY" ]; then
      printf '请设置 RELAY_BACKUP_IDENTITY_FILE 指向可读取的 age 私钥文件。\n' >&2
      exit 1
    fi
    SCRATCH=$(mktemp -d "${TMPDIR:-/tmp}/relay-restore.XXXXXX")
    for member in database.dump volumes.tar config.env SHA256SUMS; do
      if [ ! -f "$BACKUP/$member.age" ] || [ -L "$BACKUP/$member.age" ] ||
         ! age -d -i "$IDENTITY" < "$BACKUP/$member.age" > "$SCRATCH/$member" 2>/dev/null; then
        printf '备份解密失败；请检查私钥、文件完整性与可用空间。\n' >&2
        exit 1
      fi
    done
    printf 'telegram-relay-full-v1\n' > "$SCRATCH/FORMAT"
    # Bind the decrypted members to one snapshot; never follow paths from a manifest.
    (cd "$SCRATCH" && sha256sum database.dump volumes.tar config.env FORMAT > calculated &&
      cmp -s calculated SHA256SUMS) || { printf '备份内容校验不匹配。\n' >&2; exit 1; }
    BACKUP=$SCRATCH
  else
    test "$FORMAT" = telegram-relay-full-v1 || { printf '未知备份格式。\n' >&2; exit 1; }
    # Verify only the known members, never filesystem paths supplied by a manifest.
    # Old v1 receipts may omit config.env; its digest is mandatory if it exists.
    (
      cd "$BACKUP"
      set -- database.dump volumes.tar FORMAT
      if [ -e config.env ] || [ -L config.env ]; then set -- "$@" config.env; fi
      for member in "$@" SHA256SUMS; do
        [ -f "$member" ] && [ ! -L "$member" ] || exit 1
      done
      [ "$(wc -c < SHA256SUMS)" -le 1024 ] || exit 1
      computed=$(sha256sum "$@") || exit 1
      expected=$(printf '%s\n' "$computed" | LC_ALL=C sort) || exit 1
      # Accept both binary/text sha256sum marks, CRLF and reordered records.
      rows=$(LC_ALL=C awk '{sub(/\r$/, ""); if (NF != 2 || length($1) != 64 ||
        $1 !~ /^[[:xdigit:]]+$/) exit 1; sub(/^\*/, "", $2); sub(/^\.\//, "", $2);
        print tolower($1) "  " $2}' SHA256SUMS) || exit 1
      recorded=$(printf '%s\n' "$rows" | LC_ALL=C sort) || exit 1
      [ "$expected" = "$recorded" ]
    ) || { printf '备份内容或校验清单不匹配。\n' >&2; exit 1; }
  fi
  DUMP="$BACKUP/database.dump"
  compose run --rm -T --no-deps --entrypoint python app \
    -m relay.backup_archive validate < "$BACKUP/volumes.tar"
else
  DUMP=$BACKUP
  test -f "$DUMP" || { printf '备份不存在：%s\n' "$DUMP" >&2; exit 1; }
  if [ -e "$DUMP.sha256" ] || [ -L "$DUMP.sha256" ]; then
    # Older sidecars may name an absolute path on the original host; only use
    # the single recorded digest, and hash the file explicitly selected above.
    (
      [ -f "$DUMP.sha256" ] && [ ! -L "$DUMP.sha256" ] || exit 1
      [ "$(wc -c < "$DUMP.sha256")" -le 8192 ] || exit 1
      recorded=$(awk 'NR != 1 || length($1) != 64 || $1 !~ /^[[:xdigit:]]+$/ {exit 1}
                      {print tolower($1)} END {if (NR != 1) exit 1}' < "$DUMP.sha256") || exit 1
      computed=$(sha256sum < "$DUMP") || exit 1
      [ "${computed%% *}" = "$recorded" ]
    ) || { printf '旧数据库备份的 SHA256 校验失败。\n' >&2; exit 1; }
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
  if [ "$ENCRYPTED_INPUT" -eq 1 ]; then
    printf '本机 .env 未覆盖；环境配置仍加密保存在原备份的 config.env.age，迁移时请单独解密核对。\n'
  else
    printf '环境配置已保存在 %s/config.env；本机 .env 未覆盖，迁移时请先核对配置。\n' "$BACKUP"
  fi
fi
# A restored snapshot may predate posts already delivered to Telegram.
# Fence all tasks eligible to start before launching the app; fail closed.
if ! compose run --rm -T --no-deps --entrypoint python app -m relay.cli pause-for-upgrade; then
  printf '无法暂停恢复后的任务，app 保持停止。请检查数据库或镜像版本后再启动。\n' >&2
  exit 1
fi
if ! compose up -d app || ! wait_for_app 300; then
  printf '恢复后启动或健康检查失败，正在停止 app。\n' >&2
  compose stop app || printf '无法确认 app 已停止，请立即检查容器状态。\n' >&2
  exit 1
fi
printf '恢复完成。原本会自动启动的任务已暂停；请核对目标频道后手动继续。\n'

