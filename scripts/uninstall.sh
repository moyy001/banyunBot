#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
require_project

case "${1:-}" in
  --purge)
    printf '这会删除数据库卷、备份卷和 Logo 模板卷。输入 PURGE 继续：'
    read -r answer
    [ "$answer" = PURGE ] || { printf '已取消。\n'; exit 0; }
    compose down -v --remove-orphans
    rm -f "$PROJECT_DIR/.install_complete"
    printf '容器和数据卷已删除；源码目录保留：%s\n' "$PROJECT_DIR"
    ;;
  *)
    compose down --remove-orphans
    printf '容器已停止，数据库卷和备份仍保留。需要清空时执行：%s --purge\n' "$0"
    ;;
esac

