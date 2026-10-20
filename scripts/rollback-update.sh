#!/usr/bin/env sh
set -eu
SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
require_project
[ "$#" -eq 1 ] || { printf '用法：sh scripts/rollback-update.sh 升级状态目录\n' >&2; exit 2; }
STATE=$(CDPATH='' cd -- "$1" && pwd)
test -s "$STATE/old-image-id"
test -s "$STATE/old-image-ref"
test -s "$STATE/backup-path"
OLD_IMAGE=$(cat "$STATE/old-image-id")
OLD_REF=$(cat "$STATE/old-image-ref")
BACKUP=$(cat "$STATE/backup-path")
docker image inspect "$OLD_IMAGE" >/dev/null
test -d "$BACKUP"
printf '将停止 app、恢复升级前镜像和最终备份。请输入 ROLLBACK：'
read -r answer || answer=''
[ "$answer" = ROLLBACK ] || { printf '已取消。\n'; exit 0; }
printf '数据库及卷将被最终备份覆盖。请输入 RESTORE 确认后才会停止服务：'
read -r answer || answer=''
[ "$answer" = RESTORE ] || { printf '已取消，服务与镜像未修改。\n'; exit 0; }
compose stop app
docker tag "$OLD_IMAGE" "$OLD_REF"
printf 'RESTORE\n' | sh "$SCRIPT_DIR/restore.sh" "$BACKUP"
printf '回滚完成。任务保持暂停，请核对后通过 Bot 或网页手动恢复。\n'
