#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

SOURCE_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
INSTALL_DIR=${INSTALL_DIR:-/opt/telegram-channel-relay}

die() {
  printf '安装失败：%s\n' "$*" >&2
  exit 1
}

on_error() {
  printf '\n安装在第 %s 行失败。修正问题后可重新执行同一命令。\n' "$1" >&2
}
trap 'on_error "$LINENO"' ERR

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  die '请使用 sudo bash scripts/install.sh 执行。'
fi

install_docker() {
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    return
  fi
  [[ -r /etc/os-release ]] || die '仅支持带 /etc/os-release 的 Debian/Ubuntu Linux。'
  # shellcheck disable=SC1091
  . /etc/os-release
  case "$ID" in
    debian|ubuntu) ;;
    *) die "一键安装当前支持 Debian/Ubuntu，检测到：$ID" ;;
  esac
  apt-get update
  apt-get install -y ca-certificates curl gnupg openssl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL "https://download.docker.com/linux/$ID/gpg" \
    -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  arch=$(dpkg --print-architecture)
  codename=${VERSION_CODENAME:-}
  [[ -n "$codename" ]] || die '读取 VERSION_CODENAME 失败。'
  printf 'deb [arch=%s signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/%s %s stable\n' \
    "$arch" "$ID" "$codename" > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io \
    docker-buildx-plugin docker-compose-plugin
  systemctl enable --now docker
}

prompt_required() {
  local name=$1 prompt=$2 value=''
  while [[ -z "$value" ]]; do
    read -r -p "$prompt" value </dev/tty
  done
  printf -v "$name" '%s' "$value"
}

prompt_secret() {
  local name=$1 prompt=$2 value=''
  read -r -s -p "$prompt" value </dev/tty
  printf '\n' >/dev/tty
  printf -v "$name" '%s' "$value"
}

validate_single_line() {
  local name=$1 value=$2
  [[ "$value" != *$'\n'* && "$value" != *$'\r'* ]] || die "$name 含换行符。"
}

write_env() {
  local session=$1
  cat > "$INSTALL_DIR/.env" <<EOF
APP_ENV=production
LOG_LEVEL=INFO
TELEGRAM_API_ID=$API_ID
TELEGRAM_API_HASH=$API_HASH
TELEGRAM_BOT_TOKEN=$BOT_TOKEN
TELEGRAM_USER_SESSION=$session
ADMIN_USER_IDS=$ADMIN_IDS
POSTGRES_DB=relay
POSTGRES_USER=relay
POSTGRES_PASSWORD=$DB_PASSWORD
DATABASE_URL=postgresql+asyncpg://relay:$DB_PASSWORD@db:5432/relay
TIMEZONE=Asia/Shanghai
TEMP_DIR=/tmp/telegram-relay
BACKUP_DIR=/data/backups
LOGO_TEMPLATE_DIR=/data/logo-templates
HEALTH_FILE=/tmp/telegram-relay/healthy
MAX_TASK_CONCURRENCY=8
ALBUM_SETTLE_MS=900
ALBUM_RECHECK_MS=800
MAX_RETRY_ATTEMPTS=5
RETRY_BASE_SECONDS=2
RETRY_MAX_SECONDS=120
LOG_RETENTION_DAYS=30
STALE_PROCESSING_MINUTES=15
MAINTENANCE_INTERVAL_SECONDS=60
GAP_SCAN_INTERVAL_SECONDS=30
GLOBAL_SEND_MIN_INTERVAL_SECONDS=0.25
MEDIA_SNAPSHOT_DIR=/data/relay-snapshots
DEFAULT_NOTIFICATION_MODE=private
DEFAULT_NOTIFICATION_CHANNEL_ID=
ADMIN_WEB_ENABLED=true
ADMIN_WEB_HOST=0.0.0.0
ADMIN_WEB_PORT=8080
ADMIN_WEB_TOKEN=$WEB_TOKEN
ADMIN_WEB_COOKIE_SECURE=false
ADMIN_WEB_PUBLIC_URL=http://127.0.0.1:8080/admin/
OCR_ENABLED=false
QR_ENABLED=true
LOGO_ENABLED=true
TESSERACT_LANG=eng+chi_sim
EOF
  chmod 600 "$INSTALL_DIR/.env"
}

printf '\nTelegram Channel Relay 一键安装\n'
printf '安装目录：%s\n\n' "$INSTALL_DIR"

install_docker
mkdir -p "$INSTALL_DIR"
if [[ "$SOURCE_DIR" != "$INSTALL_DIR" ]]; then
  cp -a "$SOURCE_DIR/." "$INSTALL_DIR/"
fi
chmod 700 "$INSTALL_DIR"

if [[ -f "$INSTALL_DIR/.install_complete" && -f "$INSTALL_DIR/.env" ]]; then
  printf '检测到已经完成的安装，为避免重置数据库口令，本次不覆盖配置。\n'
  printf '升级源码：cd %s && sudo bash scripts/update.sh\n' "$INSTALL_DIR"
  printf '检查服务：cd %s && sudo bash scripts/doctor.sh\n' "$INSTALL_DIR"
  exit 0
fi

read -r -p 'Telegram API_ID（直接回车可安装后在网页后台登录）：' API_ID </dev/tty
LOGIN_IN_ADMIN=0
API_HASH=''
USER_SESSION=''
if [[ -z "$API_ID" ]]; then
  API_ID=0
  LOGIN_IN_ADMIN=1
else
  [[ "$API_ID" =~ ^[0-9]+$ && "$API_ID" -gt 0 ]] || die 'API_ID 必须是正整数。'
  prompt_secret API_HASH 'Telegram API_HASH（输入不回显）：'
  read -r -s -p 'Telethon StringSession（直接回车将进入生成流程）：' USER_SESSION </dev/tty
  printf '\n' >/dev/tty
fi
prompt_secret BOT_TOKEN 'Bot Token（输入不回显）：'
prompt_required ADMIN_IDS '管理员 Telegram 用户 ID，多个用逗号分隔：'

validate_single_line API_HASH "$API_HASH"
validate_single_line BOT_TOKEN "$BOT_TOKEN"
validate_single_line ADMIN_USER_IDS "$ADMIN_IDS"
validate_single_line TELEGRAM_USER_SESSION "$USER_SESSION"
[[ "$ADMIN_IDS" =~ ^[0-9]+(,[0-9]+)*$ ]] || die '管理员 ID 格式错误。'
[[ "$BOT_TOKEN" == *:* ]] || die 'Bot Token 格式看起来不正确。'

DB_PASSWORD=''
WEB_TOKEN=''
if [[ -f "$INSTALL_DIR/.env" ]]; then
  DB_PASSWORD=$(sed -n 's/^POSTGRES_PASSWORD=//p' "$INSTALL_DIR/.env" | head -n 1)
  WEB_TOKEN=$(sed -n 's/^ADMIN_WEB_TOKEN=//p' "$INSTALL_DIR/.env" | head -n 1)
fi
[[ "$DB_PASSWORD" =~ ^[a-f0-9]{64}$ ]] || DB_PASSWORD=$(openssl rand -hex 32)
[[ "$WEB_TOKEN" =~ ^[a-f0-9]{48}$ ]] || WEB_TOKEN=$(openssl rand -hex 24)
write_env "$USER_SESSION"

cd "$INSTALL_DIR"
docker compose config --quiet
docker compose build app

if [[ "$LOGIN_IN_ADMIN" -eq 0 && -z "$USER_SESSION" ]]; then
  printf '\n开始生成用户账号 StringSession。验证码来自 Telegram 官方登录消息。\n'
  rm -f "$INSTALL_DIR/.generated_session"
  docker compose run --rm --no-deps --user 0:0 \
    -v "$INSTALL_DIR:/installer" --entrypoint python app \
    -m relay.session_tool --api-id "$API_ID" --api-hash "$API_HASH" \
    --output /installer/.generated_session
  [[ -s "$INSTALL_DIR/.generated_session" ]] || die 'StringSession 生成文件为空。'
  USER_SESSION=$(tr -d '\r\n' < "$INSTALL_DIR/.generated_session")
  rm -f "$INSTALL_DIR/.generated_session"
  write_env "$USER_SESSION"
fi

docker compose config --quiet
docker compose up -d --remove-orphans

# shellcheck source=lib.sh
. "$INSTALL_DIR/scripts/lib.sh"
wait_for_app 300
touch "$INSTALL_DIR/.install_complete"
chmod 600 "$INSTALL_DIR/.install_complete"

printf '\n安装完成。\n'
printf '项目目录：%s\n' "$INSTALL_DIR"
printf '查看状态：cd %s && sudo bash scripts/doctor.sh\n' "$INSTALL_DIR"
printf '查看日志：cd %s && sudo bash scripts/logs.sh\n' "$INSTALL_DIR"
printf '备份数据库：cd %s && sudo bash scripts/backup.sh\n' "$INSTALL_DIR"
printf 'Web 管理后台：http://127.0.0.1:8080/admin/\n'
printf '后台访问令牌：%s\n' "$WEB_TOKEN"
if [[ "$LOGIN_IN_ADMIN" -eq 1 ]]; then
  printf '\n请先打开后台“账号中心”，填写 API ID、API Hash 和手机号，完成第一个账号登录。\n'
else
  printf '\n现在私聊管理 Bot，发送 /start。\n'
fi

