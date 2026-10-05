#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
require_project

printf '升级前创建完整备份...\n'
sh "$SCRIPT_DIR/backup.sh"
printf '重新构建镜像并滚动更新...\n'
compose config --quiet
compose build --pull app
compose up -d --remove-orphans
wait_for_app 300
compose ps

