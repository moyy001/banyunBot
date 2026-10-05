# Telegram Channel Relay 0.3.0 部署教程

## 1. 服务器要求

- Debian 12 或 Ubuntu 22.04/24.04；
- root/sudo；
- 能访问 Telegram 与 Docker 软件源；
- 为 PostgreSQL、备份和 `/data/relay-snapshots` 预留持久磁盘；
- Telegram API ID/API Hash、Bot Token、用户账号 StringSession、管理员用户 ID。

## 2. 一键安装包

解压发布 ZIP 后执行：

```bash
cd telegram-channel-relay-0.3.0
bash INSTALL.sh
```

脚本会安装 Docker、生成强数据库口令、写入权限为 0600 的 `.env`、构建镜像、执行 `alembic upgrade head`、启动服务并等待健康检查。StringSession 留空时，安装器会进入官方验证码登录流程。

## 3. 关键配置

```dotenv
GAP_SCAN_INTERVAL_SECONDS=30
GLOBAL_SEND_MIN_INTERVAL_SECONDS=0.25
MEDIA_SNAPSHOT_DIR=/data/relay-snapshots
MAX_TASK_CONCURRENCY=8
```

`GLOBAL_SEND_MIN_INTERVAL_SECONDS` 对同一用户账号下所有任务生效；任何任务收到 FloodWait 后，账号级协调器会暂停所有任务发送。`MEDIA_SNAPSHOT_DIR` 必须指向持久卷，避免排队期间来源编辑或删除改变待发送内容。

## 4. 升级 0.2.0

```bash
cd /opt/telegram-channel-relay
sudo bash scripts/backup.sh
sudo bash scripts/update.sh
docker compose exec app alembic current
```

预期 current 为 `0005 (head)`。升级期间旧任务会根据原 status 回填 phase；历史终点优先使用原 high-water/latest-processed。首次启动会把跨重启的 `sending` 标为 `ambiguous`，管理员在 Bot 的“起点与补搬”页面核对并选择重试或跳过。

## 5. 新建任务

1. 私聊管理 Bot 并发送 `/start`；
2. 添加搬运并粘贴来源起点链接；
3. 选择历史/实时模式；
4. 选择历史节奏与后续节奏；
5. 选择目标频道。

任务提交时 Bot 会冻结历史终点；相册中间的起点或终点会扩展到整组。任务页分别显示 phase、冻结终点、discovered high-water、delivery cursor 和阻塞批次。

## 6. 故障处理

- `failed`：最终发送失败，后续批次停止；修复原因后点重试。
- `unsupported`：消息类型未实现；可等待升级后重试，或明确跳过。
- `ambiguous`：发送可能成功但数据库未确认；先到目标频道核对，再决定跳过或重试。
- FloodWait：无需手工操作；所有任务共享账号级等待。

## 7. 回滚

发布物同级提供 `ROLLBACK.sh` 与 `telegram-channel-relay-0.2.0-to-0.3.0.patch`。在 0.3.0 源码副本上执行：

```bash
bash ROLLBACK.sh /path/to/telegram-channel-relay-0.3.0
```

数据库结构回退命令：

```bash
docker compose exec app alembic downgrade 0004
```

源码和数据库回退应在停服、完成备份后按同一维护窗口执行。

