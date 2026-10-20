#!/usr/bin/env sh
set -eu
umask 077
SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
require_project
compose config --quiet
mkdir -p "$PROJECT_DIR/.local"
LOCK="$PROJECT_DIR/.local/update.lock"
mkdir "$LOCK" 2>/dev/null || { printf '另一个升级正在运行，或上次升级尚待人工检查。\n' >&2; exit 1; }
STATE="$PROJECT_DIR/.local/upgrades/$(date -u +%Y%m%dT%H%M%SZ)-$$"
mkdir -p "$STATE"
PHASE=preparing
STOPPED=0
cleanup() {
  result=$?
  trap - EXIT HUP INT TERM
  if [ "$result" -ne 0 ]; then
    printf 'failed:%s\n' "$PHASE" > "$STATE/state"
    if [ "$STOPPED" -eq 1 ]; then
      compose stop app || true
      printf '升级失败，app 保持停止。状态目录：%s\n' "$STATE" >&2
      if [ -s "$STATE/backup-path" ] && [ -d "$(cat "$STATE/backup-path")" ]; then
        printf '最终备份已记录，核对后回滚：sh scripts/rollback-update.sh "%s"\n' "$STATE" >&2
      else
        printf '最终备份尚未完成，候选镜像尚未切换；不能使用完整备份回滚命令。\n' >&2
        printf '旧镜像引用仍保留。请先检查暂停结果与备份错误，确认无其他实例后再手动启动旧 app；不要直接重跑恢复。\n' >&2
      fi
    else
      printf '构建或准备失败，旧服务未停止。状态：%s\n' "$STATE" >&2
    fi
  fi
  rmdir "$LOCK" || true
  exit "$result"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
CID=$(compose ps -aq app)
test -n "$CID" || { printf '找不到已安装的 app 容器，请先完成安装。\n' >&2; exit 1; }
OLD_IMAGE=$(docker inspect --format '{{.Image}}' "$CID")
OLD_REF=$(docker inspect --format '{{.Config.Image}}' "$CID")
printf '%s\n' "$OLD_IMAGE" > "$STATE/old-image-id"
printf '%s\n' "$OLD_REF" > "$STATE/old-image-ref"
ROLLBACK_TAG="telegram-relay-rollback:$(basename "$STATE")"
docker tag "$OLD_IMAGE" "$ROLLBACK_TAG"
printf '%s\n' "$ROLLBACK_TAG" > "$STATE/old-image-retained-tag"
TAG="telegram-relay-candidate:$(date -u +%Y%m%d%H%M%S)-$$"
printf 'services:\n  app:\n    image: %s\n' "$TAG" > "$STATE/candidate.yaml"
candidate() {
  docker compose --project-directory "$PROJECT_DIR" -f "$PROJECT_DIR/compose.yaml" -f "$STATE/candidate.yaml" "$@"
}
PHASE=building
printf '先构建候选镜像；此时旧服务继续运行。\n'
candidate build --pull app
docker image inspect "$TAG" --format '{{.Id}}' > "$STATE/candidate-image-id"
PHASE=pausing
STOPPED=1
compose stop app
candidate run --rm -T --no-deps --entrypoint python app -m relay.cli pause-for-upgrade > "$STATE/paused-tasks.json"
PHASE=backup
RELAY_BACKUP_RECEIPT="$STATE/backup-path" sh "$SCRIPT_DIR/backup.sh"
test -s "$STATE/backup-path"
PHASE=switching
docker tag "$TAG" "$OLD_REF"
compose up -d --remove-orphans
PHASE=checking
wait_for_app 300
elapsed=0
while ! compose exec -T app python -m relay.cli deploy-ready; do
  [ "$elapsed" -lt 300 ] || exit 1
  sleep 5
  elapsed=$((elapsed + 5))
done
PHASE=completed
printf 'completed\n' > "$STATE/state"
printf '升级完成。任务已安全暂停，请核对后通过 Bot 或网页手动恢复。\n'
printf '最终备份、旧镜像及回滚信息：%s\n' "$STATE"
