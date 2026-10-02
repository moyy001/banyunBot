# Telegram Channel Relay 生产部署教程

本文从一台全新的 Linux 服务器开始，覆盖账号准备、一键安装、首次配置、升级、备份、恢复、监控、故障排查和迁移。默认部署方式是 **Docker Compose + PostgreSQL + 单应用副本**。

> 重要口径：同一个 Telegram 用户 StringSession 只运行一个应用副本。不要把 `app` 扩成多个副本，也不要在两台服务器同时启动同一份 `.env`。

---

## 0.7.2 安装后的后台验收

安装并登录后台后，点击侧栏 **配置与健康中心**（`/admin/tools`）：

1. 运行配置检查，处理数据库、管理员 ID、Bot、监听主账号的未通过项目。
2. 在账号中心登录账号，并按任务让监听主号加入来源频道、发送账号取得目标权限，再重新检测频道权限。
3. 有会员自定义表情的帖子，确认任务至少有一个权限合格的 Premium 发送账号。
4. 用来源消息 ID 做文字替换预览，确认替换结果和自定义表情实体；预览不保存规则也不发送消息。
5. 先搬运少量测试帖子，查看发送后核对结果，再在健康中心观察队列、最近成功、心跳和磁盘。

逐步操作说明见 [后台运营工具新手说明](OPERATOR_TOOLS_0.7.2_ZH.md)。此版本没有新增必填配置或数据库迁移；升级时重新构建应用镜像。

## 0. 小白从购买 VPS 到安装成功

这一节按顺序操作即可。命令中的 `VPS_IP`、文件名和账号信息需要替换成自己的内容，命令两侧不要加中文引号。

### 第 1 步：购买 VPS

在正规云服务器商购买一台按月付费的 Linux VPS。下单时这样选择：

1. **系统镜像**：选择 Debian 12，或者 Ubuntu 22.04/24.04 LTS；不要选择 Windows、CentOS、宝塔镜像或应用市场镜像。
2. **基础规格**：第一次使用选择 2 核 CPU、4 GB 内存、20 GB 以上 SSD。
3. **网络**：需要公网 IPv4、可以出站访问 Telegram、Docker 软件源和 GitHub；建议至少 5 Mbps 带宽，图片/视频很多时选择更高带宽或更大流量包。
4. **地区**：亚洲业务优先香港、新加坡或日本；最终以 Telegram 连接稳定、延迟低、丢包少为准。
5. **登录方式**：小白可先选择 root 密码；会使用 SSH Key 时优先使用密钥。

购买完成后，在服务商控制台记下这四项：

```text
公网 IP：例如 203.0.113.10
SSH 端口：通常是 22
登录用户：通常是 root，部分 Ubuntu 是 ubuntu
登录密码或 SSH 私钥
```

如果购买页面只有内网 IP、共享端口或 NAT 端口映射，需要先在服务商控制台确认实际的公网 SSH 地址和端口。

### 第 2 步：准备 Telegram 信息

安装前准备：

- Bot Token：在 Telegram 私聊 `@BotFather`，发送 `/newbot` 创建；
- 管理员数字用户 ID：必须是纯数字，不是 `@用户名`；
- 搬运用户账号的手机号；
- 该账号的 API ID 和 API Hash，可在 `my.telegram.org` 的 API development tools 创建；
- 如果账号开启了两步验证，还要准备两步验证密码。

最简单的做法是安装时在“Telegram API_ID”处直接按回车，先让服务启动，再去网页后台添加和登录搬运账号。

### 第 3 步：从 Windows 连接 VPS

在 Windows 打开“终端”或 PowerShell，输入：

```powershell
ssh root@VPS_IP
```

如果 SSH 不是 22 端口：

```powershell
ssh -p SSH_PORT root@VPS_IP
```

第一次连接会询问是否信任主机，核对 IP 后输入 `yes`，再输入 VPS 密码。密码输入时屏幕不显示字符，输入完成按回车即可。看到类似 `root@server:~#` 的提示符就表示已经进入服务器。

### 第 4 步：把 GitHub 源码放到服务器

仓库是私有仓库时，直接匿名 `git clone` 会要求认证。小白推荐使用“下载 ZIP + 上传”的方式：

1. 在已登录 GitHub 的浏览器打开项目主页；
2. 点击 **Code → Download ZIP**；
3. 假设下载得到 `Tg-bot-main.zip`，在自己电脑另开一个 PowerShell 上传：

```powershell
scp C:\Users\你的用户名\Downloads\Tg-bot-main.zip root@VPS_IP:/root/
```

如果 SSH 使用自定义端口，`scp` 使用大写 `-P`：

```powershell
scp -P SSH_PORT C:\Users\你的用户名\Downloads\Tg-bot-main.zip root@VPS_IP:/root/
```

回到已经登录 VPS 的终端，执行：

```bash
apt-get update
apt-get install -y unzip
rm -rf /root/Tg-bot-source
mkdir -p /root/Tg-bot-source
unzip /root/Tg-bot-main.zip -d /root/Tg-bot-source
cd /root/Tg-bot-source/Tg-bot-main
ls
```

`ls` 应该能看到 `INSTALL.sh`、`compose.yaml`、`Dockerfile`、`scripts` 和 `src`。

会使用 GitHub SSH Key 的用户也可以直接克隆：

```bash
apt-get update
apt-get install -y git
git clone git@github.com:moyy001/Tg-bot.git
cd Tg-bot
```

### 第 5 步：运行一键安装

在源码根目录执行：

```bash
sudo bash INSTALL.sh
```

按下面的方式回答：

```text
Telegram API_ID：小白建议直接按回车，稍后在网页后台登录
Bot Token：粘贴 BotFather 给出的完整 Token
管理员 Telegram 用户 ID：填写自己的纯数字 ID
```

输入 Bot Token 等敏感内容时终端不显示字符，这是正常现象。脚本会自动安装 Docker、生成数据库密码和后台令牌、构建镜像、启动 PostgreSQL、执行数据库迁移并等待健康检查。首次构建通常需要几分钟，不要关闭终端。

看到以下内容表示安装器已经完成：

```text
安装完成。
项目目录：/opt/telegram-channel-relay
Web 管理后台：http://127.0.0.1:8080/admin/
后台访问令牌：一串随机字符
```

立即复制并保存“后台访问令牌”。以后也可以在服务器上查看：

```bash
sudo grep '^ADMIN_WEB_TOKEN=' /opt/telegram-channel-relay/.env
```

### 第 6 步：在自己电脑打开后台

后台默认只允许通过服务器本机访问，不要直接把 8080 端口暴露到公网。在自己电脑新开一个 PowerShell，并保持窗口运行：

```powershell
ssh -N -L 18080:127.0.0.1:8080 root@VPS_IP
```

自定义 SSH 端口时：

```powershell
ssh -p SSH_PORT -N -L 18080:127.0.0.1:8080 root@VPS_IP
```

然后浏览器打开：

```text
http://127.0.0.1:18080/admin/
```

输入安装器生成的后台访问令牌。页面能打开并看到“搬运系统总览”，说明 Web 后台部署成功。

### 第 7 步：在后台登录搬运账号

进入 **账号中心 → 添加账号**，填写：

1. 账号名称：方便自己识别，例如“主号”或“Premium 备用 1”；
2. API ID：纯数字；
3. API Hash：`my.telegram.org` 提供的字符串；
4. 手机号：必须带国家区号；
5. Premium 到期日：Telegram API 不提供准确到期日，这是选填的人工记录。

点击“发送验证码”，在 Telegram 官方服务消息中查看验证码，再填写验证码和两步验证密码。出现“已连接”后，先让该账号加入来源和目标频道，并给目标频道发消息/媒体权限，然后点击“重新检测权限”。

### 第 8 步：创建第一个测试任务

1. 新建两个测试频道：一个来源、一个目标；
2. 把搬运账号加入两个频道，并给目标频道发布消息权限；
3. 私聊管理 Bot，发送 `/start`；
4. 按 Bot 菜单创建 `来源 → 目标` 测试任务；
5. 在来源频道发送一条文字、一组多图和一条带自定义表情的帖子；
6. 检查目标频道是否无转发来源、文字替换是否正确、相册顺序和自定义表情是否保持；
7. 在后台查看任务状态和核对记录，确认没有失败批次或顺序异常。

真实频道上线前必须先用测试频道走完这一遍。

### 第 9 步：确认服务健康

在 VPS 执行：

```bash
cd /opt/telegram-channel-relay
sudo bash scripts/doctor.sh
sudo docker compose ps
```

`doctor.sh` 的关键项应显示 `[OK]`，`docker compose ps` 中 `app` 和 `db` 应为运行/健康状态。需要查看错误时执行：

```bash
sudo bash scripts/logs.sh
```

### 小白最容易踩的坑

- 不要购买 Windows VPS；一键脚本面向 Debian/Ubuntu。
- 不要把 `@username` 当成管理员数字 ID。
- 不要把管理 Bot 当成搬运账号；真正读写频道的是后台登录的用户账号。
- 所有参与某任务轮询的账号都要加入该任务的来源和目标频道。
- 自定义表情任务至少要有一个可用 Premium 账号，建议两个。
- 不要公开 `.env`、API Hash、Bot Token、StringSession、验证码、两步验证密码和后台令牌。
- 不要把同一份 `.env` 同时运行在两台 VPS，也不要把 `app` 扩成多个副本。
- 不要直接开放 PostgreSQL 端口；后台优先使用 SSH 隧道访问。
- 服务器重启后 Docker 会自动拉起服务；仍建议运行一次 `doctor.sh` 检查。
- 先用测试频道验收，再接入正式频道；大量历史消息不要一开始就设置为无间隔发送。

---

## 1. 部署前要准备什么

### 1.1 服务器

推荐：

- Debian 12 或 Ubuntu 22.04/24.04 LTS；
- 2 核 CPU、4 GB 内存起步；
- OCR 和 Logo 检测任务较多时使用 4 核、8 GB；
- 20 GB 以上 SSD；
- 可访问 Telegram 和 Docker/PyPI 软件源；
- 系统时间已启用 NTP。

服务不监听公网 HTTP 端口，因此通常只需要：

- 入站 SSH 端口；
- 出站 DNS、HTTPS；
- 出站访问 Telegram 数据中心。

PostgreSQL 没有映射到宿主机公网端口。

#### 服务器配置、账号数量与地区推荐

| 使用规模 | 推荐搬运账号 | 推荐服务器 | 推荐地区/线路 |
| --- | --- | --- | --- |
| 轻量：1–2 个任务、媒体较少 | 2 个（1 主用 + 1 备用）；有自定义表情时至少 1 个 Premium | 2 核 CPU、4 GB 内存、20 GB SSD | 亚洲业务优先香港、新加坡或日本 |
| 标准：3–10 个并行任务 | 3–5 个；自定义表情较多时至少 2 个 Premium | 4 核 CPU、8 GB 内存、40 GB SSD | 选择到 Telegram 延迟低、丢包少且出站稳定的区域 |
| 高负载：10 个以上任务、OCR/Logo 或大量媒体 | 6 个以上，按 FloodWait 和发送量继续增加 | 8 核 CPU、16 GB 内存、80 GB SSD，并提高带宽 | 优先稳定线路；目标受众在欧洲时可选择法兰克福等欧洲区域 |

这些数字是上线起点，不是硬限制。任务并发、媒体大小、OCR/Logo 检测和 Telegram 限流都会改变资源需求；上线后应观察 CPU、内存、磁盘、网络和 FloodWait，再扩容账号或服务器。

账号分配遵循以下规则：

- 来源监听固定由主账号承担，目标发送账号由任务账号组轮询；
- 参与某个任务轮询的账号都必须加入该任务的来源频道和目标频道；
- 每个候选账号都必须能读取来源，并具备目标频道发消息和发媒体权限；
- 搬运会员自定义表情时，任务组内至少保留一个可用 Premium 账号，建议两个以便故障切换；
- 账号手机号地区不必与服务器地区一致，但应保持登录环境稳定，避免频繁切换国家、IP 或数据中心；
- 服务器地区按网络质量选择，不按频道地区机械选择。部署后可用延迟、丢包和实际发送成功率做最终判断。

### 1.2 Telegram API_ID 和 API_HASH

1. 用将要承担搬运任务的用户账号登录 `my.telegram.org`。
2. 打开 API development tools。
3. 创建一个应用。
4. 保存数字格式的 `API_ID` 和字符串格式的 `API_HASH`。

API_HASH 和后面生成的 StringSession 都等同于账号敏感凭据，不要截图发群，不要提交到 Git。

### 1.3 管理 Bot Token

1. 在 Telegram 私聊 `@BotFather`。
2. 发送 `/newbot`。
3. 按提示设置名称和用户名。
4. 保存 Bot Token，格式通常类似 `数字:字符串`。

建议：

- Bot 只用于管理和提醒；
- Bot 不需要加入来源频道；
- 只有提醒发到频道时，才把 Bot 加入提醒频道并授予发消息权限；
- 搬运内容由用户账号发送，不由 Bot 发送。

### 1.4 管理员 Telegram 用户 ID

`ADMIN_USER_IDS` 使用数字用户 ID，不是 `@username`。

可采用下面任一方式取得：

- 在可信的 Telegram 客户端或账号信息工具中查看自己的数字 ID；
- 临时给新 Bot 发送一条消息，再调用 Bot API `getUpdates` 查看 `message.from.id`；
- 使用自己信任的 ID 查询 Bot。

多名管理员使用英文逗号连接：

```text
123456789,987654321
```

不要填频道 ID，也不要把 `@username` 填进去。

### 1.5 用户账号频道权限

承担搬运的用户账号必须：

- 已加入每个来源频道；
- 能读取指定起点及之后的历史消息；
- 在每个目标频道具备发文字、图片、视频和文件权限；
- 对广播频道通常应设为管理员并开启“发布消息”；
- 对群组/超级群组至少不能处于禁言状态。

目标权限属于**用户账号**，不是管理 Bot。

---

## 2. 一键安装

### 2.1 上传源码

如果源码来自 GitHub，优先按照“第 4 步：把 GitHub 源码放到服务器”操作。私有仓库需要登录后下载 ZIP，或预先配置 GitHub SSH Key；匿名克隆私有仓库不会成功。

将交付的压缩包上传到服务器，例如：

```bash
scp telegram-channel-relay-production.zip root@SERVER_IP:/root/
```

登录服务器：

```bash
ssh root@SERVER_IP
```

解压：

```bash
apt-get update
apt-get install -y unzip
mkdir -p /root/telegram-relay-source
unzip /root/telegram-channel-relay-production.zip -d /root/telegram-relay-source
cd /root/telegram-relay-source
```

确认当前目录能看到：

```text
compose.yaml
Dockerfile
pyproject.toml
scripts/
src/
```

### 2.2 执行安装器

```bash
sudo bash scripts/install.sh
```

安装器会依次完成：

1. 检测 Debian/Ubuntu；
2. 安装 Docker Engine 和 Docker Compose plugin；
3. 复制源码到 `/opt/telegram-channel-relay`；
4. 询问 API_ID、API_HASH、Bot Token、管理员 ID；
5. 自动生成 64 个十六进制字符（256 bit）的 PostgreSQL 密码；
6. 写入权限为 600 的 `.env`；
7. 构建锁定版本的应用镜像；
8. 必要时交互式生成 Telethon StringSession；
9. 启动 PostgreSQL；
10. 执行 Alembic 数据库迁移；
11. 启动应用；
12. 等待 Docker healthcheck 变为 healthy。

输入 API_HASH、Bot Token、StringSession 时终端不回显，这是正常现象。

安装成功后再次执行 `install.sh`，安装器会检测 `.install_complete`，保留现有 `.env` 和数据库口令，并提示改用 `update.sh`。如果首次安装中途失败，直接重跑同一命令；安装器会复用已经写入的强数据库口令，不会让已创建的数据卷和新配置失配。

### 2.3 自动生成 StringSession

安装器询问 StringSession 时直接按回车，会进入生成流程。

随后输入：

1. 用户账号手机号，带国家区号，例如 `+86138...`；
2. Telegram 官方登录消息中的验证码；
3. 如果账号开启了两步验证，再输入两步验证密码。

生成结果直接写入安装目录临时文件，安装器读取后立刻删除临时文件，再重写 `.env`。

Telegram 可能把登录验证码发送到已登录客户端，而不是短信。仔细查看 Telegram 官方服务消息。

### 2.4 安装成功后

运行体检：

```bash
cd /opt/telegram-channel-relay
sudo bash scripts/doctor.sh
```

预期至少看到：

```text
[OK] Docker daemon
[OK] Docker Compose 配置
[OK] .env 权限为 600/400
[OK] 数据库容器运行
[OK] 应用容器健康
[OK] 应用配置校验
```

然后私聊管理 Bot，发送：

```text
/start
```

白名单管理员会看到首页；其他账号的管理消息被过滤。

---

## 3. 手工 Docker 部署

如果不想让脚本安装 Docker，也可以手工部署。

### 3.1 安装 Docker

先按 Docker 官方文档安装 Docker Engine、Buildx 和 Compose plugin，然后确认：

```bash
docker version
docker compose version
```

### 3.2 创建部署目录

```bash
sudo mkdir -p /opt/telegram-channel-relay
sudo cp -a . /opt/telegram-channel-relay/
cd /opt/telegram-channel-relay
```

### 3.3 创建 `.env`

```bash
cp .env.example .env
chmod 600 .env
nano .env
```

必须修改：

```dotenv
TELEGRAM_API_ID=123456
TELEGRAM_API_HASH=你的API_HASH
TELEGRAM_BOT_TOKEN=你的BotToken
TELEGRAM_USER_SESSION=你的StringSession
ADMIN_USER_IDS=你的数字用户ID
POSTGRES_PASSWORD=高强度随机密码
DATABASE_URL=postgresql+asyncpg://relay:同一个数据库密码@db:5432/relay
```

生成数据库密码：

```bash
openssl rand -hex 32
```

`POSTGRES_PASSWORD` 和 `DATABASE_URL` 内的密码必须一致。推荐使用十六进制密码，避免 URL 转义问题。

### 3.4 单独生成 StringSession

先把 `.env` 中 `TELEGRAM_USER_SESSION` 临时写为 `GENERATE_ME`，然后构建镜像：

```bash
docker compose build app
```

生成 Session：

```bash
docker compose run --rm --no-deps --entrypoint python app \
  -m relay.session_tool \
  --api-id 你的API_ID \
  --api-hash 你的API_HASH
```

终端会打印 `TELEGRAM_USER_SESSION=...`。复制等号后的内容写入 `.env`，随后清理终端滚屏和 shell history 中可能出现的敏感信息。

### 3.5 验证配置和启动

```bash
docker compose config --quiet
docker compose build app
docker compose up -d
docker compose ps
```

查看启动日志：

```bash
docker compose logs -f --tail=200 app
```

应用容器启动命令会先执行：

```text
alembic upgrade head
```

迁移成功后才启动管理 Bot 和 MTProto 用户客户端。

---

## 4. 首次使用

### 4.1 创建测试频道

上线前先准备：

- 一个测试来源频道；
- 一个测试目标频道；
- 可选的测试提醒频道。

向测试来源依次发送：

1. 纯文字；
2. 带 caption 的单图；
3. 3 张图片组成的相册；
4. 视频；
5. 普通文件；
6. 含待替换关键词的文字；
7. 含二维码的图片；
8. 含 OCR 测试文字的图片。

### 4.2 添加搬运任务

1. 私聊管理 Bot；
2. `/start`；
3. 点击“添加搬运”；
4. 从来源频道复制一条消息链接并发送给 Bot；
5. 如果链接属于相册，系统自动从该相册第一成员开始；
6. 选择“历史 + 实时”“仅历史”或“仅实时”；
7. 历史模式选择发送节奏，默认推荐“完全按原频道时间差”；
8. 从按钮中选择目标频道；
9. 系统校验来源可读、目标可发和映射环路；
10. “历史 + 实时”追完历史后进入 `running`；
11. “仅历史”处理到创建时高水位后进入 `completed` 并自动停止；
12. “仅实时”建立当前高水位基线，不发送链接之前的旧消息。

公开频道链接通常形如：

```text
https://t.me/channel_username/123
```

私有频道内部链接通常形如：

```text
https://t.me/c/1234567890/123
```

用户账号必须已经加入该私有频道。

### 4.3 检查“无来源”

在目标频道打开新消息，确认它是目标频道创建的新消息，没有 Telegram 的“转发自”头。

系统不会消除图片自身水印，也不会自动删除正文里的署名。正文和 caption 只能通过明确的文字替换规则处理。

---

## 5. 管理功能

### 5.1 任务状态

- `backfilling`：从安全起点追历史；
- `catching_up`：补齐第一次高水位以后到第二次高水位；
- `running`：实时运行；
- `completed`：仅历史任务已按时间轴发送完毕；
- `paused`：停止接收该任务，新消息在恢复时通过历史扫描补齐；
- `error`：启动权限或任务编排异常，需要检查权限和日志。

任务页的“搬运模式”支持运行后切换：

- **补齐后转实时**：适合 `completed` 的仅历史任务；先从安全游标补齐到最新，再自动进入实时；
- **切换为仅历史**：处理到切换时高水位后停止；
- **从现在仅实时**：清空历史节奏锚点，以当前频道最新消息建立新基线，跳过切换前尚未搬运的旧消息。

### 5.2 历史发送节奏

任务页点击“历史发送节奏”可以设置：

- **完全按原频道时间差（推荐）**：逐一比较相邻源消息的日期、小时、分钟和秒，目标端完整保留原始间隔；
- **智能压缩**：原间隔除以 60，每批至少等待 1 秒、最多等待 300 秒；
- **固定 5 秒/30 秒**：每条普通消息或每组相册使用固定间隔；
- **自定义 source**：格式为 `source 倍率 最小秒 最大秒`，例如 `source 1 0 0` 表示原速且不设最大等待；
- **自定义 fixed**：格式为 `fixed 秒数`，例如 `fixed 10`；
- **立即发送**：取消历史等待。

相册整体算一个批次。第一批立即发送；后续批次相对上一批计算。例如：

```text
源 A：8月23日 07:12
源 B：8月25日 08:20  → 间隔 2天1小时8分钟
源 C：8月26日 09:23  → 间隔 1天1小时3分钟
```

如果目标 A 在今天 10:00 发出，目标 B 会在 `2天1小时8分钟` 后发出，目标 C 再等待 `1天1小时3分钟`。整个时间轴平移到当前时间，不会把一个月历史一次性灌入目标频道。

等待使用异步计时：同一任务保持严格顺序，其他任务继续并行。源时间锚点和目标实际发送锚点保存在 PostgreSQL；暂停、更新或服务器重启后，系统按计划发送时刻计算**剩余等待**，不会重新完整等待，也不会重启后立即抢发。

### 5.3 文字替换

普通替换：

- 默认忽略大小写；
- 匹配内容按普通文本解释；
- 适合替换用户名、域名、固定文字。

正则替换：

- 保存前会编译验证；
- 支持捕获组；
- 按 priority 顺序执行。

使用“测试替换”可以输入样本文字查看结果，不会触碰真实消息。

### 5.4 图片检测

OCR：输入要匹配的文字、用户名或域名。

二维码：

- 输入固定内容，只有内容匹配时提醒；
- 输入 `*`，任意二维码都提醒。

Logo：直接给 Bot 发送一张清晰模板图片，可在 caption 中写模板名称。模板保存到独立 Docker volume，不进入数据库备份；服务器迁移时要同时迁移 `relay_templates` volume。

图片命中后的动作固定为：

```text
记录命中 + 发送提醒 + 原图片正常搬运
```

### 5.5 提醒

支持：

- Bot 私聊；
- 指定提醒频道；
- 私聊和频道两者。

设置提醒频道后点击“测试提醒”。如果失败，检查：

- Bot 是否加入提醒频道；
- Bot 是否有发消息权限；
- 频道 ID 是否以 `-100` 开头并完整填写。

### 5.6 失败补搬

自动重试耗尽后，消息保持 `failed`。任务继续处理后续消息，不会因为一个坏文件永久堵塞。

“起点与补搬”页面只把 failed 标记为明确补搬。已经 success 的消息仍由唯一键保护，不会重复发送。

补搬较老的 failed 消息时，恢复起点自动取：

```text
min(最新处理ID + 1, 最早显式补搬消息ID)
```

### 5.7 暂停与恢复

暂停采用批次边界语义：当前已经开始的单条消息或相册先结束，再停止该任务。这样可避免把相册停在半组。

恢复后从安全游标扫描，success 项自动跳过，暂停期间的新消息被补齐。

---

## 6. 日常运维

所有命令在部署目录执行：

```bash
cd /opt/telegram-channel-relay
```

### 6.1 查看状态

```bash
sudo bash scripts/doctor.sh
```

### 6.2 实时日志

```bash
sudo bash scripts/logs.sh
```

只看错误：

```bash
docker compose logs --since=1h app | grep -Ei 'error|failed|exception'
```

查看 FloodWait：

```bash
docker compose logs --since=24h app | grep flood_wait
```

### 6.3 重启

```bash
docker compose restart app
```

重启后 stale processing 会进入安全恢复队列，success 由持久化唯一键保护。

### 6.4 停止和启动

```bash
docker compose stop app
docker compose start app
```

停止整个项目：

```bash
docker compose down
```

`down` 默认保留数据卷；不要随手加 `-v`。

---

## 7. 升级

### 7.1 升级原则

- 保留旧 `.env`；
- 升级前自动备份；
- 新镜像先构建；
- 应用启动前自动跑迁移；
- 健康检查通过才算升级完成。

### 7.2 执行升级

将新版本源码覆盖到部署目录，但不要覆盖 `.env`。然后：

```bash
cd /opt/telegram-channel-relay
sudo bash scripts/update.sh
```

脚本会：

1. 调用 `backup.sh`；
2. 校验 Compose；
3. 拉取基础镜像并重建 app；
4. 更新容器；
5. 等待 healthy；
6. 输出容器状态。

升级失败时先查看：

```bash
docker compose logs --tail=300 app
```

必要时使用上一版源码重新构建，并用升级前的 dump 恢复数据库。

---

## 8. 备份与恢复

### 8.1 完整备份

```bash
sudo bash scripts/backup.sh
sudo bash scripts/backup.sh /mnt/secure-backups/telegram-relay
```

默认写入项目的 `backups/`，每次生成一个独立的 `relay-时间戳-进程号.backup/` 目录：

- `database.dump`：PostgreSQL 数据库；
- `volumes.tar`：默认数据卷中的媒体快照、网页登录账号 Session 和 Logo 模板；
- `config.env`：原环境配置副本；
- `FORMAT` 与 `SHA256SUMS`：格式版本及文件校验。

请复制整个目录。备份会短暂停止原来正在运行的 app，让数据库和媒体文件对应；完成或失败后恢复其原运行状态。原来停止的 app 不会因为备份被启动。数据库应保持运行。完整备份包含登录凭据，目录与文件按仅所有者可访问创建，存储位置也应受控。

本流程覆盖 Compose 默认的三个应用数据卷；自定义的外部媒体/账号/模板路径需单独备份。数据库本身使用 PostgreSQL 一致性 dump。

### 8.2 定时备份

```bash
sudo crontab -e
```

例如每天凌晨 3 点执行；计划内短暂停机期间的新帖由重启后的缺口回查补齐：

```cron
0 3 * * * cd /opt/telegram-channel-relay && bash scripts/backup.sh /mnt/secure-backups/telegram-relay >> /var/log/telegram-relay-backup.log 2>&1
```

定期把完整目录复制到另一台机器或对象存储，并演练恢复。只放在同一块硬盘上不算完整灾备。

### 8.3 恢复完整备份

确保已构建包含 `relay.backup_archive` 的修复版镜像，数据库正在运行，本机 `.env` 已配置：

```bash
docker compose build app
sudo bash scripts/restore.sh backups/relay-TIMESTAMP-PID.backup
```

脚本先校验文件及媒体归档，再要求输入 `RESTORE`。确认后停止 app，保存当前完整状态为回滚点，事务性恢复数据库，替换账号、媒体快照、Logo 模板卷内容，启动 app 并等待健康检查。归档不允许越界路径或链接。

本机 `.env` 不会自动覆盖；备份里的 `config.env` 用于迁移前核对和配置。数据库配置需与目标 PostgreSQL 实例匹配。恢复需要为卷归档暂存和解包预留额外磁盘空间。

恢复过程中失败时，app 保持停止，避免从部分恢复状态发帖。先修正错误或用刚生成的完整回滚备份恢复，再启动应用。

### 8.4 旧数据库备份

```bash
sudo bash scripts/restore.sh backups/relay-20260830T030000Z.dump
```

旧 `.dump` 和对应校验文件仍可恢复数据库，但不包含媒体快照、账号 Session 和 Logo 模板；这些文件需另行恢复。新的完整备份已经包含默认 Logo 模板卷，无需额外打包。

---

## 9. 迁移到新服务器

1. 停止旧服务器 app，并执行完整备份；备份保持 app 停止，确保同一 Session 单活。
2. 安全复制整个 `.backup` 目录到新服务器。
3. 安装同版本的修复版源码，将 `config.env` 核对后作为 `.env`，权限设为 600。
4. 构建 app 镜像并启动 db：`docker compose build app && docker compose up -d db`。
5. 执行完整恢复，脚本会恢复数据库与三个应用数据卷并启动 app。
6. 执行 doctor，用专用测试频道验证实时链路、相册和图片检测。

旧服务器 app 停止以前，不要启动新服务器 app。

---

## 10. 安全维护

### 10.1 文件权限

```bash
chmod 700 /opt/telegram-channel-relay
chmod 600 /opt/telegram-channel-relay/.env
```

### 10.2 Secret 轮换

Bot Token 泄露：

1. 在 BotFather 撤销旧 Token；
2. 把新 Token 写入 `.env`；
3. `docker compose up -d --force-recreate app`。

StringSession 泄露：

1. 在 Telegram 设置中终止相关登录会话；
2. 重新生成 StringSession；
3. 更新 `.env`；
4. 重建 app。

API_HASH 泄露时按 Telegram 开发者后台能力处理，并同步更新部署配置。

### 10.3 日志

应用不主动打印 API_HASH、Bot Token 和 StringSession。仍应限制 Docker 日志和服务器 root 权限。

Docker 日志已设置轮转：

- app：20 MB × 5；
- db：20 MB × 3。

### 10.4 防火墙

示例 UFW：

```bash
ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
ufw enable
```

该服务本身没有公网 Web 管理端口。

---

## 11. 常见故障

### 11.1 应用一直 restarting

```bash
docker compose ps
docker compose logs --tail=300 app
```

常见原因：

- `.env` 缺字段；
- DATABASE_URL 密码和 POSTGRES_PASSWORD 不一致；
- StringSession 失效；
- Alembic 迁移失败；
- 用户账号被限制；
- 服务器访问 Telegram 失败。

### 11.2 `TELEGRAM_USER_SESSION is not an authorized user session`

StringSession 无效或对应登录会话已终止。重新执行 session tool，更新 `.env` 后：

```bash
docker compose up -d --force-recreate app
```

### 11.3 添加任务时找不到目标频道

检查用户账号：

- 是否加入目标频道；
- 是否有发布消息权限；
- 是否能发图片/视频/文件；
- 权限修改后是否重新打开添加流程。

### 11.4 任务进入 error

```bash
docker compose logs --since=30m app
```

检查来源访问、目标发送权限、Session、频道是否被删除、账号是否被移除。修正后在 Bot 中暂停再恢复。

### 11.5 FloodWait 很多

FloodWait 是 Telegram 服务端要求的等待。系统按返回秒数等待后继续。

可降低：

- 同时 backfill 的任务数；
- 新建任务的历史范围；
- 短时间内的大量任务创建；
- 图片检测并发压力。

修改：

```dotenv
MAX_TASK_CONCURRENCY=2
```

然后重建 app。

### 11.6 OCR 中文识别效果差

镜像已安装英语和简体中文语言包，默认：

```dotenv
TESSERACT_LANG=eng+chi_sim
```

检查图片分辨率、旋转、背景、压缩质量。OCR 属于概率检测，先用测试图校准关键词。

### 11.7 二维码检测报 libzbar 错误

官方 Dockerfile 已安装 `libzbar0`。如果使用自制镜像，补装：

```bash
apt-get install -y libzbar0
```

### 11.8 某个媒体持续 failed

可能原因：

- protected content；
- 文件引用过期；
- 文件类型受限；
- 目标权限不足；
- Telegram 已接受但客户端响应中断形成不确定结果。

先查看任务运行记录和容器日志，再决定补搬。不要反复点击补搬制造目标重复风险。

### 11.9 healthcheck unhealthy

健康探针检查维护协程写入的 heartbeat 文件。执行：

```bash
docker compose exec -T app python -m relay.cli health
docker compose logs --tail=200 app
```

如果主事件循环被长时间阻塞、应用崩溃或维护协程停止，heartbeat 会过期。

---

## 12. 上线验收清单

在真实生产频道上线前逐项确认：

- [ ] doctor 全部通过；
- [ ] 管理 Bot 只有白名单管理员能操作；
- [ ] 用户账号能读来源历史；
- [ ] 用户账号能向目标发文字、图片、视频和文件；
- [ ] 普通消息从指定起点开始；
- [ ] 相册中间成员链接被归一到相册第一条；
- [ ] 目标相册成员顺序正确；
- [ ] 目标消息没有 forward 来源头；
- [ ] backfill 期间持续发实时消息，最终零漏；
- [ ] 重启后 success 不重复；
- [ ] 暂停期间消息在恢复后补齐；
- [ ] 文字普通替换和正则替换符合预期；
- [ ] OCR、二维码、Logo 命中时提醒且原图继续搬运；
- [ ] 提醒私聊、频道和两者均测试；
- [ ] failed 能提醒并显式补搬；
- [ ] 来源编辑/删除不影响目标；
- [ ] 数据库备份成功；
- [ ] 在隔离环境实际演练过恢复；
- [ ] `.env` 权限为 600；
- [ ] 备份复制到另一故障域；
- [ ] 同一 StringSession 只有一个运行实例。

全部通过后，再把生产来源映射加入系统。
