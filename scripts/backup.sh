#!/usr/bin/env sh
set -eu
umask 077

SCRIPT_DIR=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
# shellcheck source=lib.sh
. "$SCRIPT_DIR/lib.sh"
require_project

OUT_DIR=${1:-$PROJECT_DIR/backups}
mkdir -p "$OUT_DIR"
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
OUT="$OUT_DIR/relay-$STAMP.dump"

compose exec -T db sh -c \
  'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$OUT"
test -s "$OUT" || { rm -f "$OUT"; printf '备份文件为空。\n' >&2; exit 1; }
sha256sum "$OUT" > "$OUT.sha256"
chmod 600 "$OUT" "$OUT.sha256"
printf '备份完成：%s\n' "$OUT"
printf '校验文件：%s.sha256\n' "$OUT"
