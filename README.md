# banyunBot · Telegram 频道搬运与发布管理

把你有权转载的 Telegram 频道内容，按独立规则发布到目标频道。适合**迁移频道历史、维护多个发布频道、持续分发内容**。自带中文 Web 后台和 Telegram 管理 Bot，可用 Docker Compose 自托管。

[下载正式版](https://github.com/moyy001/banyunBot/releases/latest) · [快速开始](#快速开始) · [完整部署教程](docs/DEPLOYMENT_GUIDE_ZH.md) · [Bot 操作手册](docs/BOT_COMMANDS_ZH.md)

**当前正式版：[v0.8.3](https://github.com/moyy001/banyunBot/releases/tag/v0.8.3)** · Python 3.12+ · Vue 3 · PostgreSQL 16

## 核心功能

| 能力 | 可以做什么 |
| --- | --- |
| 历史补搬与实时发布 | 可选「历史 + 实时」「仅历史」「仅实时」。按任务设置立即发送、保留原帖间隔、固定间隔或随机范围。 |
| 多频道独立任务 | 每条任务绑定一个来源和一个目标，例如 A → B、C → D。任务内按顺序发布，不同任务可并行。 |
| 文字与媒体 | 支持文字、图片、视频、文件和相册；相册按整组入队。自定义表情会做发前检查和发后核对，能否发布仍取决于账号和表情权限。 |
| 内容处理 | 按任务设置关键词、外链过滤、普通或正则替换、删除特定行、添加带格式的后缀。可先预览文字替换，不会发帖。 |
| 双管理入口 | Web 后台适合批量查看任务、队列和日志；Telegram Bot 适合日常操作和接收提醒。两边共用一套任务配置。 |
| 账号与授权 | 主账号负责读取；可用的发送账号按任务权限分配。支持用户授权、任务数和每日成功帖额度。 |
| 核对与排障 | 发送后读回核对。发送结果不明时暂停当前任务，不盲目重发；核对目标频道后再重试或跳过。 |

> 帖子由用户账号重新发布，不使用 Telegram 的「转发」卡片。请只搬运你拥有或获准转载的内容，并保留授权要求的署名。正式版不会同步原帖的后续编辑或删除，也不承诺秒到：相册收齐、媒体处理、同一任务前面的批次和 Telegram 限流都可能增加等待。

## 工作流程

```mermaid
flowchart LR
    S["来源频道"] --> R["Telegram 用户账号读取"]
    R --> Q["任务规则 + PostgreSQL 持久队列"]
    Q --> P["Telegram 用户账号按序发布"]
    P --> T["目标频道"]
    T --> V["回读核对与异常记录"]
    W["Vue Web 后台"] --> Q
    B["Telegram 管理 Bot"] --> Q
    V --> W
    V --> B
```

**管理 Bot 负责任务配置和通知，实际读取与发帖由 Telegram 用户账号完成。** 同一任务的历史积压先按顺序处理，再进入实时发布；「仅历史」任务完成后，也可选择补齐再转实时。

## 快速开始

### 1. 准备

- 一台运行 Docker Compose 的 Linux 服务器，能访问 Telegram，并有足够的媒体存储空间。
- 通过 Telegram 的 [@BotFather](https://t.me/BotFather) 创建管理 Bot，准备它的 Token 和管理员的 Telegram **数字 ID**。
- 一个搬运用户账号，以及两个有权限的测试频道。用户账号必须能读取来源，并能在目标发送消息及媒体；只给管理 Bot 管理权限不够。

### 2. 安装并打开后台

从 [GitHub Releases](https://github.com/moyy001/banyunBot/releases/latest) 下载版本包，用同页的 `SHA256SUMS` 核验。解压后在项目目录执行：

```bash
bash INSTALL.sh
```

一键安装面向 Debian/Ubuntu。已有 Docker Compose 时，可参考 [手工部署](docs/DEPLOYMENT_GUIDE_ZH.md#4-手工-docker-部署)：复制 `.env.example` 为 `.env`，填写 Bot Token、管理员 ID、数据库密码与对应的 `DATABASE_URL`，以及随机生成的后台令牌，再执行：

```bash
docker compose up --build -d
docker compose ps
docker compose logs -f app
```

镜像会构建 Vue 后台并运行数据库迁移，不需要另起前端服务。默认后台绑定服务器的 `127.0.0.1:8080`；远程访问请按教程先建立 SSH 隧道，再打开 `http://127.0.0.1:8080/admin/`，使用 `ADMIN_WEB_TOKEN` 登录。

### 3. 跑通第一条任务

1. 在 Web 后台或管理员与 Bot 的私聊里登录搬运用户账号。
2. 添加来源和接收频道，检查权限，创建一条 **A → B** 测试任务。
3. 启动测试任务，在来源频道发一条文字和一组相册，核对目标内容、顺序和媒体是否完整，再启用正式任务。

## 日常运维

- **延迟或阻塞：**在「系统运维 → 运行监控」看队列与心跳。先区分计划内等待和真实异常，再检查账号权限、媒体或目标频道回执。
- **备份与升级：**按教程备份数据库、媒体快照、账号会话、模板和环境配置。备份含登录凭据，应加密并限制访问。v0.8.3 包含 `0015_snapshot_cleanup` 迁移；升级和恢复后先验证，再人工继续任务。
- **部署边界：**默认只运行 **一个应用副本**。服务健康或自动测试通过，不代表真实 Telegram 权限、媒体和长期负载已验收。
- **可选图片能力：**检测规则与云端图片编辑是两回事。云端 OCR/编辑默认关闭，启用前在测试频道预览，并确认供应商的效果和费用。

## 文档与版本

| 我想了解 | 文档 |
| --- | --- |
| 安装、更新、备份、恢复和迁移 | [中文部署与运维教程](docs/DEPLOYMENT_GUIDE_ZH.md) |
| Bot 菜单、任务规则与权限额度 | [Bot 操作手册](docs/BOT_COMMANDS_ZH.md) · [规则与授权](docs/REFERENCE_FEATURES_ZH.md) |
| Web 后台、通知和发送核对 | [后台说明](docs/frontend.md) · [通知设置](docs/NOTIFICATIONS_0.4_ZH.md) · [搬运核对](docs/RECONCILIATION_0.5_ZH.md) |
| 图片、队列和资源管理 | [图片 API](docs/IMAGE_API_ZH.md) · [资源与性能](docs/RESOURCE_PERFORMANCE_ZH.md) |
| 发行记录和验证状态 | [v0.8.3 发布说明](docs/releases/v0.8.3.md) · [历史版本](https://github.com/moyy001/banyunBot/releases) · [真实验收记录](docs/REAL_ACCEPTANCE_2026-10-03.md) |

删除同步开关、延迟诊断和主动运维告警目前在 [独立开发分支](https://github.com/moyy001/banyunBot/tree/dot/banyunbot-stability-and-sync)，不包含在 v0.8.3 正式包内。

## 开发与反馈

后端在 `src/relay/`，Vue 后台在 `frontend/`，数据库迁移在 `migrations/`，部署脚本在 `scripts/`。后端使用 Python 3.12+，前端构建与测试见[前端说明](docs/frontend.md#构建与运行)。

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

提交 [Issue](https://github.com/moyy001/banyunBot/issues) 时，请附上版本、任务模式、复现步骤和脱敏日志。不要上传 `.env`、Bot Token、账号会话、验证码或私密频道内容。
