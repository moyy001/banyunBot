# Telegram 搬运项目详细部署与使用教程

更新日期：2026-11-05。适用于本仓库 v0.8.3：Python 搬运服务、Vue PureAdmin 后台、Telegram 管理 Bot、PostgreSQL 数据库。

v0.8.1 新增百炼 OCR API 与原图文字编辑，作为默认关闭的试验性可选功能提供，操作见 [图片 API 配置和使用教程](IMAGE_API_ZH.md)。本教程中“图片检测只提醒、原图不擦水印”的说明对应检测提醒规则；新编辑规则可以替换文字、清除文字水印，需配置自己的 API Key。真实供应商识别、改图效果、耗时和费用尚未验收，启用前必须先预览。旧 v0.8.0 ZIP 不包含这项功能。

本文按实际 `Dockerfile`、`compose.yaml`、安装脚本和当前页面编写。默认生产方案为 **一台 Linux VPS + Docker Compose + 一个 app 容器 + 一个 db 容器**。不需要另建一个前端项目，镜像会自动构建现有 Vue 后台。

> 本教程是部署和验收步骤，不代表所有功能已经在你的服务器上测试通过。电脑本地运行正常，也不能代替服务器网络、真实频道权限与媒体发送验收。

## 目录与阅读顺序

| 你的情况 | 从哪里开始 |
| --- | --- |
| 第一次部署到 VPS | 第 1～3 节，安装后按第 5～9 节验证 |
| VPS 已装好 Docker | 第 4 节手工部署 |
| 没有 VPS，先在自己电脑测试 | 第 13 节 |
| 已部署，想升级 | 第 10 节；不要重新生成数据库密码 |
| 要备份、恢复或换服务器 | 第 11 节 |
| 安装或搬运不正常 | 第 12 节 |

下面的命令分为 `powershell`（自己 Windows 电脑）和 `bash`（Linux 服务器）。不要在 Windows PowerShell 直接执行 Linux 的 `apt-get`、`sudo` 命令。`VPS_IP`、`SSH_PORT`、下载文件路径等大写占位符要换成自己的内容。

## 1. 先准备账号、服务器和频道

### 1.1 各种“账号、Token、API”分别做什么

| 项目 | 从哪里取得 | 在哪里填写 | 用途 |
| --- | --- | --- | --- |
| 管理 Bot Token | Telegram 的 [@BotFather](https://t.me/BotFather) 创建机器人 | 安装时或服务器 `.env` | 让程序连接管理 Bot |
| 管理员数字用户 ID | 自己 Telegram 用户的数字 ID | `ADMIN_USER_IDS` | 决定哪些人可以管理程序 |
| API ID、API Hash | [my.telegram.org](https://my.telegram.org) → API development tools | Bot 管理员私聊登录或网页账号管理 | 登录负责读取、搬运的 Telegram 用户账号 |
| 手机号、验证码、两步验证密码 | 搬运账号自己的登录资料 | 登录流程 | 完成用户账号登录 |
| 后台访问令牌 | 安装器随机生成，或手工生成 | 网页登录页 | 进入网页后台，与 Bot Token 不同 |
| PostgreSQL 密码 | 安装器生成，或手工生成 | `.env` | 应用连接数据库，与 Telegram 密码不同 |

API ID 是数字，API Hash 是字符串，不能把 Bot Token 填进去。手机号必须带国家区号。管理员 ID 不是 `@用户名`、手机号或机器人 ID；多个管理员用英文逗号分隔，不写空格，例如 `123456789,987654321`，这些数字仅为格式示例。

先只准备 Bot Token 和管理员 ID，也能安装并打开后台。API ID、API Hash、手机号可以在服务启动后，通过账号登录流程补齐。没有搬运用户账号时，不能真正读取来源频道和发送搬运内容。

已有账号登录成功后不要反复登录。先查看“已连接/已登录”的状态；账号掉线、被注销、权限失效等情况应根据实际提示处理。

### 1.2 创建管理 Bot

1. 在 Telegram 打开官方 `@BotFather`。
2. 用 `/newbot` 创建自己的机器人，按提示填写名称、用户名。
3. 把 Bot Token 保存在自己可访问的位置，安装时使用。
4. 用你准备写入 `ADMIN_USER_IDS` 的那个 Telegram 用户打开该 Bot，先发送一次 `/start`。

管理 Bot 负责按钮、任务配置、查询和提醒。实际频道内容由搬运用户账号发送；创建 Bot 本身不等于拥有搬运账号。

参考：[Telegram 创建 API 应用说明](https://core.telegram.org/api/obtaining_api_id)、[BotFather 官方说明](https://core.telegram.org/bots/features#botfather)。

### 1.3 VPS 如何选择

新部署可用 Debian 12 或 Ubuntu 24.04 LTS 的干净系统；一键脚本支持 Debian/Ubuntu，并使用 Docker 官方软件源。Docker 当前支持的系统版本见 [Debian 安装文档](https://docs.docker.com/engine/install/debian/) 和 [Ubuntu 安装文档](https://docs.docker.com/engine/install/ubuntu/)。不要把不支持 Docker 的 NAT 主机、受限容器当作普通 VPS。

小规模测试可从 2 核、4 GB 内存、40 GB SSD 开始。前端构建、数据库、镜像和媒体快照都会占资源；大量视频或长历史范围需要更多磁盘和带宽。这个配置是起点，不是最大任务数承诺。

必须具备：

- 公网 SSH 地址和可用 SSH 端口；
- 能访问 GitHub、Docker 软件源、PyPI/前端包源及 Telegram；
- 可使用 root 或 sudo 安装 Docker；
- 足够的流量与磁盘，系统时间正常。

项目无需域名就能使用。默认只把后台绑定到服务器 `127.0.0.1:8080`，通过 SSH 隧道在自己电脑访问；PostgreSQL 不开放宿主机端口。

### 1.4 准备两个测试频道

建议先用自己的测试来源 A 和测试接收 B。

1. 在 Telegram 用搬运用户账号加入 A，确认能阅读帖子和下载媒体。
2. 让同一账号加入 B，并把它设为有发帖权限的管理员；还要允许发送媒体。
3. 在 A 发布少量测试内容，保留每条帖子的链接。
4. 准备一个纯文字帖、单图带说明、两三张图的相册、小视频、普通文件。

需要的是 **搬运用户账号** 的权限。只把管理 Bot 设为 B 的管理员，不能替代搬运账号的发帖权限。通知频道则需要管理 Bot 具备发消息权限，两种权限分别检查。

来源可读不代表所有受平台限制的媒体都一定能下载；最终以真实读取、发送和回读结果为准。

## 2. 把源码上传到服务器

### 2.1 连接 VPS

在自己电脑打开 PowerShell：

```powershell
ssh root@VPS_IP
```

自定义端口：

```powershell
ssh -p SSH_PORT root@VPS_IP
```

如果云平台给的是 `ubuntu` 等用户名，把 `root` 换成该用户名。首次连接核对服务商给出的服务器指纹；输入密码时终端不显示字符，属于正常现象。连接后看到服务器提示符，才是在 Linux 服务器上执行命令。

普通用户先进入管理员终端：

```bash
sudo -i
```

以下 VPS 示例均在 root 终端执行。

### 2.2 私有仓库：下载 ZIP 并上传

推荐从 [Releases](https://github.com/moyy001/banyunBot/releases/latest) 下载正式版本 `telegram-channel-relay-v0.8.3.zip`；旁边的 `SHA256SUMS` 可用于核对文件完整性。下面保留 `main` 分支 ZIP 的示例，适合测试最新源码。两者均包含 Docker 安装所需的前端源码。

使用正式包时，上传和进入目录示例如下，后续安装步骤相同：

```powershell
scp "C:\Users\你的用户名\Downloads\telegram-channel-relay-v0.8.3.zip" root@VPS_IP:/root/
```

```bash
apt-get update
apt-get install -y unzip
mkdir -p /root/Tg-bot-source-v0.8.3
unzip -n /root/telegram-channel-relay-v0.8.3.zip -d /root/Tg-bot-source-v0.8.3
cd /root/Tg-bot-source-v0.8.3/telegram-channel-relay-v0.8.3
ls -a
```

若有自定义 SSH 端口，电脑上传时使用 `scp -P SSH_PORT`，具体写法见下面示例。

**下载 main 源码的步骤：**

1. 在自己电脑登录 GitHub，打开 [moyy001/banyunBot](https://github.com/moyy001/banyunBot)。
2. 选择需要部署的分支，点击 **Code → Download ZIP**。默认分支为 `main`。
3. ZIP 应来自 GitHub 源码，不要压缩你电脑整个运行目录；整个目录可能包含 `.env`、数据库和账号会话。
4. 在电脑另开一个 PowerShell，把 ZIP 上传：

```powershell
scp "C:\Users\你的用户名\Downloads\banyunBot-main.zip" root@VPS_IP:/root/
```

自定义端口用大写 `-P`：

```powershell
scp -P SSH_PORT "C:\Users\你的用户名\Downloads\banyunBot-main.zip" root@VPS_IP:/root/
```

回到 VPS 的 root 终端：

```bash
apt-get update
apt-get install -y unzip
mkdir -p /root/Tg-bot-source-20261006
unzip -n /root/banyunBot-main.zip -d /root/Tg-bot-source-20261006
cd /root/Tg-bot-source-20261006/banyunBot-main
ls -a
```

目录日期仅作示例。后续上传新版本时使用新目录，避免旧文件混入。分支不同，ZIP 内目录名也可能不同；先 `ls` 查看，不要盲目复制示例目录。

**成功判断：**当前目录可见 `INSTALL.sh`、`compose.yaml`、`Dockerfile`、`frontend`、`src`、`migrations`、`scripts`、`.env.example`。只看到一个 `banyunBot-main` 文件夹时，说明还没进入源码根目录。

### 2.3 已配置 GitHub SSH 的用户：直接克隆

服务器 SSH 公钥已经加入 GitHub 且有私有仓库读取权限时，可使用：

```bash
apt-get update
apt-get install -y git
git clone git@github.com:moyy001/banyunBot.git /root/Tg-bot-source
cd /root/Tg-bot-source
```

出现 `Permission denied (publickey)` 或 `Repository not found` 时，先解决 GitHub 认证或改用上一节 ZIP。不要把访问令牌拼进克隆 URL，以免留在命令历史和仓库配置里。

## 3. 一键安装：推荐首次部署使用

### 3.1 执行安装

在源码根目录执行：

```bash
bash INSTALL.sh
```

安装器默认部署到 `/opt/telegram-channel-relay`。原来下载/解压的源码目录与实际运行目录不是一回事，后续运维在 `/opt/telegram-channel-relay` 进行。

安装器会安装 Docker、复制源码、生成配置、构建 Vue/Python 镜像、启动数据库与应用、执行迁移并等待健康检查。无需自己单独启动 Vue 开发服务器。

### 3.2 安装器各个问题怎么填

| 提示 | 第一次部署建议 | 说明 |
| --- | --- | --- |
| Telegram API_ID | 直接按回车 | 先启动服务，再在 Bot 私聊或网页登录搬运账号 |
| Bot Token | 填写完整 Token | 输入不回显，不代表没有输入 |
| 管理员 Telegram 用户 ID | 填写自己的数字 ID | 多个使用英文逗号分隔 |

若填写了 API ID，安装器还会询问 API Hash 和 StringSession；StringSession 留空会进入登录生成流程。初次使用推荐不走这条高级路径，直接按上表操作。

安装时不要关终端。如果下载或构建失败，记录失败阶段，按第 12 节排查，不要删除数据库卷后“重新试试”。

### 3.3 安装完成后记录什么

正常结束会出现：

```text
应用健康检查通过。
安装完成。
项目目录：/opt/telegram-channel-relay
Web 管理后台：http://127.0.0.1:8080/admin/
后台访问令牌：安装器生成的随机字符串
```

保存后台访问令牌。不要把整份 `.env` 或 Token 截图发给别人。忘记后台令牌时，可在自己受控的服务器终端查看这一项：

```bash
grep '^ADMIN_WEB_TOKEN=' /opt/telegram-channel-relay/.env
```

这条命令会显示真实令牌，只在自己终端查看。

### 3.4 查看容器状态

```bash
cd /opt/telegram-channel-relay
docker compose ps
bash scripts/doctor.sh
```

`db`、`app` 应运行，健康检查最终为 `healthy`。`doctor.sh` 会检查 Docker、配置、数据库运行、应用心跳和最近日志。

**注意：**`healthy` 只表示进程健康。第一次没有搬运账号时，后台可以已启动，搬运服务仍等待首个账号；不能据此认定频道转发已经成功。

### 3.5 从自己电脑打开网页后台

服务器后台默认绑定在服务器本机。你电脑的 `127.0.0.1` 和服务器的 `127.0.0.1` 是两个不同位置。

在自己电脑 PowerShell 新开窗口，建立隧道并保持窗口运行：

```powershell
ssh -N -o ExitOnForwardFailure=yes -L 18080:127.0.0.1:8080 root@VPS_IP
```

自定义 SSH 端口：

```powershell
ssh -p SSH_PORT -N -o ExitOnForwardFailure=yes -L 18080:127.0.0.1:8080 root@VPS_IP
```

浏览器打开：

```text
http://127.0.0.1:18080/admin/
```

输入后台访问令牌，进入运行总览。隧道终端没有新的输出通常是正常的；关闭它会断开访问。若本机 18080 被占用，可换成 `28080:127.0.0.1:8080`，浏览器相应使用 28080。

无需在云防火墙开放 8080 或 5432。需要多人或域名访问时，单独配置 HTTPS 反向代理、保持后台令牌认证，并把 `ADMIN_WEB_PUBLIC_URL` 改为实际地址；不要把本教程的 SSH 隧道地址发给别人当作公网链接。

## 4. 手工 Docker 部署

本节适用于已有 Docker Engine 与 Compose 插件的服务器。没有 Docker 时，优先使用第 3 节安装器，或按 Docker 官方系统文档先安装。

### 4.1 检查 Docker

```bash
docker version
docker compose version
```

必须是 `docker compose` 能工作；只安装旧的 `docker-compose` 命令不够。

### 4.2 放好源码和配置

在第 2 节源码根目录执行，新的部署目录不要与已有运行实例共用数据：

```bash
mkdir -p /opt/telegram-channel-relay
cp -a . /opt/telegram-channel-relay/
cd /opt/telegram-channel-relay
umask 077
cp .env.example .env
chmod 600 .env
```

上面的 `cp .env.example .env` **只用于全新部署**，升级时不能覆盖已有 `.env`。

生成两份随机值，在自己终端保存：

```bash
openssl rand -hex 32
openssl rand -hex 24
```

第一份用于数据库密码，第二份用于后台令牌。然后编辑：

```bash
nano .env
```

至少修改以下配置。示例中的中文占位文字要换成真实值，不能原样运行：

```dotenv
TELEGRAM_API_ID=0
TELEGRAM_API_HASH=
TELEGRAM_USER_SESSION=
TELEGRAM_BOT_TOKEN=你的BotToken
ADMIN_USER_IDS=你的管理员数字ID
POSTGRES_DB=relay
POSTGRES_USER=relay
POSTGRES_PASSWORD=第一份随机值
DATABASE_URL=postgresql+asyncpg://relay:第一份随机值@db:5432/relay
ADMIN_WEB_ENABLED=true
ADMIN_WEB_HOST=0.0.0.0
ADMIN_WEB_PORT=8080
ADMIN_WEB_TOKEN=第二份随机值
ADMIN_WEB_COOKIE_SECURE=false
ADMIN_WEB_PUBLIC_URL=http://127.0.0.1:8080/admin/
OCR_ENABLED=false
QR_ENABLED=true
LOGO_ENABLED=true
TESSERACT_LANG=eng+chi_sim
```

`POSTGRES_PASSWORD` 和 `DATABASE_URL` 中的密码必须完全一致。容器访问数据库的主机名是 `db`，不是 `127.0.0.1`。第一次登录后，账号会话保存在账号数据卷中，无需手工回填 StringSession。

### 4.3 构建与启动

```bash
docker compose config --quiet
docker compose build app
docker compose up -d
docker compose ps
docker compose logs --tail=100 app
```

`config --quiet` 无输出且正常结束表示 Compose 结构检查通过，不代表 Telegram 认证已通过。应用启动自动执行 `alembic upgrade head`，不要自己改数据库表结构来绕过迁移错误。

安装后台的方式仍是第 3.5 节 SSH 隧道。无需额外的 Node 运行服务，前端已在镜像构建阶段完成。

## 5. 第一次登录账号、添加频道和绑定

### 5.1 网页账号登录

后台侧栏 **账号管理 → 搬运账号 → 添加账号**：

1. 填账号名称，便于区分主号和备用号。
2. 填数字 API ID、对应 API Hash、带国家区号的手机号。
3. 点击发送验证码，到 Telegram 官方登录消息中查看验证码。
4. 按页面继续填写验证码；有两步验证时再填密码。
5. 等待显示已连接，确认收取、发送状态。

Premium 到期日是选填人工记录，Telegram API 不提供准确到期日；填日期本身不会让账号成为 Premium。

### 5.2 Bot 内也能完成登录

用配置管理员账号私聊自己的管理 Bot：

1. 首次发送 `/start` 打开主菜单；日常操作使用按钮。
2. 点击 **登录账号**，按提示填写账号资料。
3. 根据提示填写验证码、两步验证密码；验证码流程提供数字按钮。
4. 误点别的菜单时，默认保留当前登录步骤；点击“继续当前操作”继续，明确点击“取消登录”才退出。

登录凭据只在管理员私聊填写。群组中的登录入口会打开该 Bot 私聊，不应在群内发送这些信息。Bot 登录不需要跳转本地网页。

### 5.3 添加来源、接收频道

网页入口为 **任务管理 → 来源频道 / 接收频道**；Bot 主菜单也有对应按钮。

先完成账号登录，再添加频道。可使用频道用户名、链接或页面支持的数字 ID；私有频道账号必须已经加入。

添加后的下一步：

```text
来源频道：添加 → 检查权限 → 选择接收频道/继续绑定
接收频道：添加 → 检查权限 → 绑定来源 → 检查绑定权限 → 配置 → 开始转发
```

权限未通过时，先在 Telegram 给搬运账号补权限，再点重新检查。不要仅反复删除和添加同一个频道。

### 5.4 独立绑定：A → B、C → D

一条绑定选择一个来源和一个接收频道，生成独立任务。A→B 与 C→D 分别保存规则、进度、节奏、通知和运行状态；修改 A→B 不会修改 C→D。

需要 A→B 和 A→E 时，也分别创建两条独立绑定；不存在一个操作自动把频道全混在一起的默认逻辑。

简化绑定适合实时或历史＋实时。需要精确历史起点、终点等配置时，使用 **搬运任务 → 创建任务** 的完整流程。

网页创建完成后默认暂停；Bot 新绑定默认停止。先检查设置和权限，最后手动点击开始。旧兼容接口或旧创建路径可能有不同默认行为，验收时以创建结果显示的状态为准。

### 5.5 起点、终点帖子链接

公开频道帖子示例：

```text
https://t.me/channel_username/123
```

私有频道帖子示例：

```text
https://t.me/c/1234567890/123
```

复制的是帖子链接，不是邀请链接。历史终点留空时，创建时冻结为来源当前最新帖子；起点或终点落在相册中间时，程序会扩展到完整相册。

网页完整创建流程仍要求来源起点帖子链接。仅实时模式不会把该链接当作旧帖补搬起点，隐藏的历史终点也不参与实时创建。

## 6. 搬运模式与发送间隔

### 6.1 三种模式分别适合什么

| 模式 | 会发送哪些帖子 | 完成后 |
| --- | --- | --- |
| 历史＋实时 | 先按确定范围补历史，再处理之后的新帖 | 持续监听 |
| 仅历史 | 确定范围内的历史帖子 | 完成后停止 |
| 仅实时 | 开始时建立基线，之后出现的新帖 | 持续监听，不补旧帖 |

切换为仅实时会跳过尚未处理的旧内容，所以页面要求确认。保存设置不会自动启动暂停中的任务；到任务列表手动开始。

### 6.2 历史、实时为什么分开设置

后台 **任务管理 → 搬运策略与节奏** 先选择准确任务，再分别设置：

- **历史旧帖发送节奏**：处理旧帖子期间使用；
- **实时新帖发送节奏**：实时阶段处理新帖子使用。

历史＋实时时显示两块配置。仅历史隐藏实时设置；仅实时隐藏历史设置。两者不是重复选项。Bot 的绑定详情中也可进入搬运模式、历史频率和实时频率按钮。

### 6.3 四种发送节奏

| 节奏 | 设置 | 实际含义 |
| --- | --- | --- |
| 立即发送 | 无额外等待参数 | 队列依次处理，网络/上传/限流仍会耗时 |
| 固定间隔 | 秒数，如 6 | 每批使用固定等待间隔 |
| 随机间隔 | 最小、最大秒数，如 5～10 | 每批产生并保存一个范围内的等待值 |
| 按原帖间隔 | 历史可填倍率与上下限 | 使用相邻来源帖子的时间差；实时不使用历史压缩倍率 |

间隔按 **批次** 计算：单条文字/单个媒体通常一批，整个相册一批。第一批不额外安排等待。

后续等待以上一批实际成功发送时间为锚点，已经过去的时间不会重新完整计算。实际发送还受媒体下载/上传、账号限制、全局频率和 Telegram 限速影响，不等于机械地“每收到一条就再等 N 秒”。

### 6.4 原帖间隔计算例子

历史相邻两帖相隔一小时：

- 倍率 1：等待约 3600 秒；
- 倍率 60：等待约 60 秒；
- 倍率 60，最大 30 秒：计算后限制为 30 秒；
- 倍率 60，最小 90 秒：计算后至少等待 90 秒。

历史原帖模式 **最大间隔 0 表示不设上限**。随机模式 **最大间隔 0 表示 0 秒**，不表示无限；随机最小 10、最大 0 会报范围错误。最小和最大相同相当于固定间隔。

切换节奏时，暂时隐藏的输入可在当前草稿中保留；保存只提交当前策略适用的参数，不能依赖隐藏旧值作为已保存设置。

### 6.5 看起来“卡住”时先查什么

1. 查看任务是否暂停、权限失效或授权额度耗尽。
2. 查看是否处于计划等待、媒体处理或 Telegram FloodWait。
3. 检查队首是否有失败、歧义、不支持的批次。
4. 检查是否还在收齐/回查相册。
5. 到 **系统运维 → 运行监控** 查看队列、最近成功时间和心跳。

来源事件没有及时到达时，程序通过缺口扫描补回，默认扫描间隔为 30 秒；这个参数不是保证实时延迟的上限。不要承诺所有图片、视频与相册都能瞬间同步。

## 7. 内容规则、图片检测、通知和授权

### 7.1 先确认当前选的是哪条任务

内容与通知页面顶部有当前任务选择器。修改前确认来源和接收频道，避免把 A→B 的规则误设在 C→D。

未保存修改时，离开页面、切换任务或刷新会被保护。完成后点击保存；要回到服务器已保存值，明确点击放弃修改。

### 7.2 文字替换

入口：**内容处理 → 文字替换规则**，或 Bot 接收频道绑定的换词按钮。

例如把 `欢迎爆料` 替换成 `欢迎联系`：添加普通替换规则，填原文字和新文字，保存后预览，再用测试帖验证。规则作用于帖子正文和媒体说明文字，不会改变图片内部文字。

正则规则用于需要匹配模式的情况；普通替换足够时不用正则。非法、零宽或执行超时的正则会被拒绝。匹配碰到自定义表情本体时跳过相应替换，以保护表情实体。

**文字替换预览** 只展示处理结果，不保存规则、不向目标频道发帖。真实发送仍要通过测试任务核对。

### 7.3 屏蔽词、触发词和屏蔽链接

- 屏蔽词：来源文字命中时，该消息按规则不搬运。
- 触发词：来源文字满足触发规则时才搬运；屏蔽/触发选择按页面允许的模式设置。
- 屏蔽链接：按程序识别的网页链接判断，不能把所有带 `@用户名` 的文本都当作网页链接。

词语过滤依据来源原文，替换结果和自己的后缀不会反过来改变原文过滤判断；这些功能不等于读取图片 OCR 文字后屏蔽。

### 7.4 删行、提及和后缀

在对应页面配置删行替换、删除 `@用户` 或后缀。后缀支持页面提供的格式、链接和 HTML 功能；错误 HTML 标签应根据提示修正，不要绕过校验直接改数据库。

相册后缀按程序的整组逻辑处理，不应为每张图片重复添加广告。用两三张图的测试相册核对效果。

### 7.5 OCR、二维码、Logo：本地识别，不是图片替换

| 检测器 | 实现 | 设置规则 |
| --- | --- | --- |
| OCR | Tesseract 本地文字识别 | 要匹配的文字、用户名或域名 |
| 二维码 | pyzbar/zbar 本地解码 | 匹配内容；`*` 表示任意可解码二维码 |
| Logo | OpenCV ORB 特征模板匹配 | 上传清晰 PNG/JPEG 参考图片并填写名称 |

不需要外部识别 API。命中固定为：**记录检测事件 → 按通知设置提醒 → 原图照常搬运**。它不会擦水印、换二维码、改 Logo 或替换图片内部文字。

后台“已启用”标签表示全局开关，并不表示已经添加规则、依赖全部可用或复杂图片一定识别成功。启用某个检测器后，要用实际图片验证命中和未命中。

Docker 镜像已经安装 Tesseract、简体中文语言包、zbar 及 Python 检测依赖。默认 OCR 关闭，需要时编辑服务器 `.env`：

```dotenv
OCR_ENABLED=true
TESSERACT_LANG=eng+chi_sim
```

选定维护窗口、先处理正在发送的任务，然后重新创建应用容器以载入环境变量：

```bash
cd /opt/telegram-channel-relay
docker compose up -d --force-recreate app
docker compose exec -T app tesseract --list-langs
docker compose exec -T app python -c "import pytesseract; from pyzbar.pyzbar import decode; import cv2; print('识别依赖可导入')"
```

语言列表应有 `eng`、`chi_sim`。只执行 `docker compose restart app` 不会把已改的 `.env` 注入旧容器。Docker 的识别环境与 Windows 裸机 Python 环境是两回事，不能因为容器带引擎就认定本机也装好了。

添加 OCR 规则后，用包含该词的清晰图片和一张不含该词的图片各测试一次，查看检测事件、通知和目标原图。识别结果受分辨率、字体、旋转、压缩和背景影响。

### 7.6 通知：避免每条消息都刷屏

入口：**通知管理 → 任务通知设置**。先选择任务，再选择精简、标准或自定义提醒项，点击保存。

不需要逐条成功通知时，关闭“来源发现新帖”“实时发布成功”“历史进度摘要”等频繁提醒，保留自己需要的失败、核对异常、完成摘要等提醒。任务进度可在任务列表或 Bot 查询，关闭通知不会暂停搬运。

历史进度频率按成功批次汇总，第一批也会提示，不是等待多少秒。仅实时任务或关闭历史进度后不显示该频率设置。

群/频道通知要填写完整数字 ID，论坛话题填对应话题 ID；管理 Bot 需能向该目标发消息。测试按钮会发送一条真实测试通知，只有保存后的目标才参与测试。

### 7.7 商用授权

管理员在 **授权管理 → 商用授权** 设置用户数字 ID、有效期、任务数量上限和每日成功帖子额度，任务归属要对应正确用户。

每日额度按项目的北京时间自然日统计；实际计数以程序显示的成功用量为准。管理员有配额豁免逻辑，不能只用管理员账号验证客户额度是否生效。

到期或用量超限后，先检查授权状态，再按需要续期、调整额度并恢复任务；不要把授权拒绝当作网络卡顿。

### 7.8 Bot 按钮自动同步

网页 **Bot 管理 → 按钮与自动同步** 可调整按钮名称、启用状态、行和顺序，也可恢复默认配置。

Bot 与网页共用同一份菜单配置。保存后自动同步；同步失败时查看 Bot 连接状态并重试。按钮改名不改变它对应的业务功能。

菜单默认主要使用按钮，`/start` 用于首次打开和找回主菜单；旧命令兼容仍保留，不必把所有功能都展开成命令列表。完整操作见 [Bot 按钮说明](BOT_COMMANDS_ZH.md)。

## 8. 上线前实际测试：不要只检查按钮

### 8.1 小范围历史测试

1. 在 A 中选择 3～5 条自己发布的无敏感内容测试帖。
2. 用明确起点和终点创建 A→B 的仅历史任务。
3. 设置固定 6 秒间隔，确认任务为暂停状态。
4. 添加一个明显的文字替换，例如 `TEST_OLD` → `TEST_NEW`，先预览。
5. 点击开始，核对 B 中帖子的文字、媒体、相册数量、顺序及时间。
6. 相册算一批，不能按每张图片之间 6 秒验收；首批也不额外等 6 秒。
7. 查看任务完成状态及核对记录。

不要一开始选择整个频道多年历史，也不要拿未知大文件做第一个测试。

### 8.2 实时测试

1. 创建一条专用仅实时绑定，配置立即发送，开始并确认监听就绪。
2. **开始后** 再在 A 发一条带唯一标记的文字帖，例如当天日期加 `LIVE_TEST`。
3. 在 B 查看是否出现、是否只有一条、是否保留文字格式。
4. 分别发送小图和相册，验证媒体实际发送；统计相册整体，不按逐张帖计数。
5. 再测试固定或随机实时间隔，结合上一批成功时间判断等待。
6. 暂停测试任务，确认停止；恢复后验证实际补漏行为。

来源频道旧帖不会因为仅实时任务刚创建而自动重新发出，这属于预期行为。

### 8.3 历史＋实时衔接

1. 用少量历史范围启动历史＋实时任务。
2. 历史还在处理时，在 A 发一条新测试帖。
3. 检查新帖在历史批次之后按顺序处理，没有插到历史前面。
4. 历史结束后再发一条，确认继续监听。
5. 查看持久队列和核对记录，确认没有因重启或阶段转换重复发送。

### 8.4 内容与账号验收范围

- 每条替换、过滤、后缀规则分别验证命中、不命中和关闭规则。
- 二维码/Logo/OCR 分别使用清晰测试图；检测成功不等于能替换图片。
- 多账号轮询与故障切换需要至少两个已登录、有对应频道权限的账号。
- 自定义表情需要符合 Telegram 权限的发送账号，Premium 必须实际有效；普通 Unicode 表情与会员自定义表情不同。
- 群内按钮、群通知、权限与隐私模式需要另做真实群验收，不能由私聊测试推导。

本地已有测试记录见 [真实验收记录](REAL_ACCEPTANCE_2026-10-03.md) 和 [验证范围](VERIFICATION.md)，其中区分已验收、缺少测试账号和待定项目。私人运行证据保存在本机，不随源码上传。

## 9. 运行监控、失败与核对

### 9.1 任务状态如何看

| 状态/阶段 | 意义 | 下一步 |
| --- | --- | --- |
| 历史处理中 | 在搬确定范围的旧帖子 | 查看计划等待和批次进度 |
| 追赶/排空 | 补齐衔接阶段的帖子 | 等待依次完成，不另外启动相同任务 |
| 运行/监听中 | 实时监听和处理 | 用开始之后的新帖验收 |
| 已完成 | 仅历史范围结束 | 需要监听时调整模式并按结果继续 |
| 已暂停 | 管理员或异常保护停止 | 检查原因后恢复 |
| 错误/阻塞 | 权限、批次或编排异常 | 看失败、核对、日志 |

### 9.2 失败不会默认绕过

同一任务要求顺序。失败、发送结果不明或不支持的队首批次可能阻塞后续内容；不同任务可继续独立运行。

入口：**任务管理 → 失败与补搬**。确定失败且目标没有收到时才重试；确认不需要该批次时可明确跳过。目标可能已收到但回执不明的“歧义”批次，先去目标频道核对，不能反复点击重试造成重复。

跳过不是发送成功。后续核对出现“存在跳过批次”时，需要结合自己的跳过决定解释，不能为了让报告全绿就删除记录。

### 9.3 核对报告如何处理

核对范围、已检查批次、来源消息数、问题清单要一起看。缺失来源消息、跳过批次、实际间隔过长分别是不同问题。

间隔过长可能包含暂停、重启、限流、上传或失败阻塞。先结合任务时间线定位，不要把所有问题统一归为“频率不生效”。完成核对也不代表后续所有帖子永远不会失败。

### 9.4 运维命令速查

下面命令均在实际部署目录运行：

```bash
cd /opt/telegram-channel-relay
docker compose ps
bash scripts/doctor.sh
docker compose logs --tail=100 app
docker compose logs --tail=100 db
```

持续看应用日志：

```bash
docker compose logs -f --tail=100 app
```

按 `Ctrl+C` 只退出日志查看，不停止服务。

选择维护窗口再停止或启动：

```bash
docker compose stop app
docker compose up -d app
```

普通停止保留数据卷。不要用 `docker compose down -v` 当作日常停止命令。

## 10. 升级代码与后台

### 10.1 升级前

1. 查看当前版本、任务状态和正在发送的批次，选择允许短暂停机的窗口。
2. 保留 `.env`，不要重新运行密码生成步骤。
3. 保存一份旧版本源码或记录 Git 提交号，便于回滚。
4. 确认数据库、媒体快照、账号和模板有完整备份。

更新器**不会替你拉取 GitHub 源码**；它备份、构建、更新容器和检查健康。因此要先把新代码放入实际部署目录。

### 10.2 用 Git 安装的目录

如果 `/opt/telegram-channel-relay` 确实是有正确远程地址的 Git 克隆：

```bash
cd /opt/telegram-channel-relay
git status --short
git pull --ff-only origin main
bash scripts/update.sh
```

有自己未提交的改动时先处理，不使用强制覆盖命令。无 Git 元数据的 ZIP 安装不能直接执行 `git pull`。

### 10.3 用 ZIP 安装的目录

1. 从 GitHub 下载新版 ZIP，上传并解压到新的暂存目录。
2. 暂存目录不能携带运行中的 `.env`、数据库、账号会话或私人 `.local`。
3. 复制新源码时保留实际部署目录 `.env`、`backups/` 和 `.install_complete`。

可使用 rsync；以下目录名仅作示例，执行前核对真实路径：

```bash
apt-get install -y rsync
rsync -a --exclude='.env' --exclude='.local/' --exclude='backups/' --exclude='.install_complete' --exclude='.git/' /root/Tg-bot-source-new/banyunBot-main/ /opt/telegram-channel-relay/
cd /opt/telegram-channel-relay
bash scripts/update.sh
```

没有使用 `--delete`，不会借升级删除配置和数据；若新版明确移除旧代码文件，需按该版本说明单独核对处理。

更新脚本会调用完整备份、重新构建镜像、更新容器并等待健康。Vue 后台随 Docker 镜像重建，无需上传电脑的 `node_modules` 或 `dist`。

### 10.4 升级后检查

```bash
docker compose ps
bash scripts/doctor.sh
docker compose exec -T app alembic current
```

当前代码包含到 `0014` 的数据库迁移；最终以当前仓库的 Alembic head 为准。刷新后台看新页面，若有未保存草稿先保存或明确放弃，不强制刷新丢失输入。

最后做一条真实测试帖，核对账号连接、原任务状态、内容规则和发送结果。构建通过及容器健康不能代替这一步。

### 10.5 升级失败与回滚

先看构建日志、`docker compose logs --tail=200 app` 和数据库日志，区分包下载、内存、迁移、权限、Telegram 连接问题。

新代码涉及迁移时，不能只换旧代码就保证兼容。准备旧源码和升级前完整备份，在维护窗口按第 11 节恢复；这会覆盖升级后的数据。恢复前先保存当前状态并检查目标频道是否已经收到新消息，避免恢复旧游标后重复搬运。

## 11. 完整备份、恢复和迁移

### 11.1 备份命令与包含内容

```bash
cd /opt/telegram-channel-relay
bash scripts/backup.sh
```

默认写入 `backups/relay-时间戳-进程号.backup/`，这是一个目录，不是单个 `.backup` 文件。**未配置加密时为明文**，里面有：

| 文件 | 内容 |
| --- | --- |
| `database.dump` | PostgreSQL 任务、规则、队列、核对等数据 |
| `volumes.tar` | 默认账号 Session、媒体快照、Logo 模板 |
| `config.env` | 环境配置副本 |
| `FORMAT`、`SHA256SUMS` | 备份格式与文件校验 |

需要复制整个目录。只复制数据库 dump 会漏掉登录账号、已缓存媒体和 Logo 模板。完整备份包含登录凭据，要保存在受控位置。

备份会短暂停止原来运行的 app，结束后恢复它；原来停止的 app 不会因为备份被启动。数据库保持运行。自定义的外部账号、媒体或模板路径不在默认三个卷中时，应另行备份。

#### 用 age 公钥加密备份（推荐）

在独立保管密钥的机器和备份宿主机安装发行版提供的 `age`（Debian/Ubuntu 的包名为 `age`）。在保管密钥的机器上生成密钥对：

```bash
umask 077
age-keygen -o relay-backup-identity.txt
age-keygen -y relay-backup-identity.txt > relay-backup-recipients.txt
```

另存一份私钥到受控的离线位置并试验恢复。**只把公钥文件** `relay-backup-recipients.txt` 复制到备份宿主机，再从项目根执行：

```bash
install -d -m 700 .local
install -m 600 /path/to/relay-backup-recipients.txt .local/backup-recipients
RELAY_BACKUP_ENCRYPTION=age sh scripts/backup.sh
```

此后普通备份、升级及恢复前的回滚点都会自动使用 `.local/backup-recipients`；也可用宿主机环境变量 `RELAY_BACKUP_RECIPIENTS_FILE=/绝对路径/公钥文件` 指定其他位置。这些设置不从应用的 `.env` 读取。对不可接受明文的定时任务、手动备份或升级命令，**始终设置 `RELAY_BACKUP_ENCRYPTION=age`**，这样即使公钥文件误删也会在备份时失败，不会降级成明文。

加密目录内只有格式标记 `FORMAT` 以及四个以 `.age` 结尾的文件（数据库、卷、配置、校验清单），要一起复制。公钥可备份但要防止被替换；私钥不能放在项目、`.env`、数据卷或备份目录，也不要粘贴到命令行或日志。加密仅保护新备份：以前的明文备份、生产卷和配置不会自动转换。脚本在宿主机 `TMPDIR`（默认 `/tmp`）下权限为 0700 的临时目录处理明文，请将其放在有足够空间的可信本地加密磁盘上；不要设到备份目的地或共享盘。正常退出会清理；宿主机崩溃后须检查可能残留的 `relay-backup.*` / `relay-restore.*`，仅在确认作业已停止后清理。

### 11.2 下载备份到自己的电脑

在 Windows PowerShell 中，先替换为实际生成的目录名：

```powershell
scp -r root@VPS_IP:/opt/telegram-channel-relay/backups/relay-实际时间戳-实际进程号.backup "D:\TelegramBackups\"
```

自定义 SSH 端口增加 `-P SSH_PORT`。不要把备份传入 GitHub 仓库；保存在同一块 VPS 磁盘上也不能防止整机丢失。

### 11.3 验证备份

下面的校验命令适用于明文目录。对加密备份，在隔离测试宿主机按 11.4 设置公钥、私钥和匹配的应用镜像，运行恢复脚本；脚本先解密、校验文件归属同一快照并验证卷，再提示输入 `RESTORE`。只做校验时输入 `NO` 取消，不会停服务或写入数据库。只恢复来源可信的备份：公钥加密不证明是谁创建了备份。

```bash
cd /opt/telegram-channel-relay/backups/relay-实际时间戳-实际进程号.backup
sha256sum -c SHA256SUMS
```

各项应为 `OK`。校验通过说明文件未损坏，不代表你已经演练过成功恢复。恢复演练必须使用隔离测试实例，禁止两个实例同时连接同一账号发送。

### 11.4 恢复完整备份

恢复会覆盖数据库及账号、媒体、模板卷。先确认目标备份、停机窗口、当前状态和目标频道中的已发帖子。

加密备份还需要提前在恢复宿主机配置回滚备份用的公钥（见 11.1），并临时提供与原备份匹配的私钥文件。在运行下列恢复命令的同一个 shell 设置 `export RELAY_BACKUP_IDENTITY_FILE=/受控路径/relay-backup-identity.txt`，如果要使用 sudo 则在实际执行的环境设置这些变量。脚本不会覆盖现有 `.env`。迁移时如需人工核对配置，在受保护目录中运行 `(umask 077; age -d -i "$RELAY_BACKUP_IDENTITY_FILE" -o config.recovered.env /备份路径/config.env.age)`，不要在终端直接打印配置。恢复后移除临时提供的私钥与明文副本。

```bash
cd /opt/telegram-channel-relay
docker compose build app
docker compose up -d db
bash scripts/restore.sh backups/relay-实际时间戳-实际进程号.backup
```

脚本校验后要求输入 `RESTORE`，输入才会执行覆盖；否则取消。确认后会停 app、保存当前完整回滚点、恢复数据库和卷。启动 app 前，脚本会暂停快照中原本会自动启动的任务；若暂停失败，app 保持停止。健康检查通过后，先核对目标频道中备份时间之后已发送的帖子，再手动继续任务。完整备份和旧 `.dump` 都适用。

恢复脚本 **不会自动覆盖本机 `.env`**。备份的 `config.env` 用来人工核对；数据库密码必须匹配正在运行的 PostgreSQL。失败时 app 保持停止，应先修正或恢复回滚点，不从半恢复状态直接发帖。

旧 `.dump` 文件仍可通过同一脚本恢复数据库，但不含媒体、账号、模板；新部署优先使用完整 `.backup` 目录。

### 11.5 换服务器的顺序

1. 暂停需要控制的任务，并停止旧服务器 app。
2. 在旧服务器执行完整备份；因为 app 原本停止，备份不会重新启动它。
3. 安全复制源码、整个备份目录和必要配置到新服务器。
4. 在新服务器准备 Docker、同版本代码和匹配的 `.env`。
5. 构建镜像，只先启动 db，再执行恢复脚本；恢复完成会启动 app。
6. 确认旧服务器 app 一直停止，避免同一 Session 两处运行。
7. 检查账号、频道权限、任务状态、快照和模板，再小范围验收。

首次迁移建议先在数据库中保持任务暂停，确认所有数据恢复完整后手动开始。不要让两台服务器同时启动同一份账号会话；同库实例锁不能防止“不同数据库、同一个 Telegram Session”的重复发送。

### 11.6 卸载与保留数据

```bash
cd /opt/telegram-channel-relay
bash scripts/uninstall.sh
```

默认只停服务并移除容器，保留数据卷。脚本的 `--purge` 会删除数据卷并要求输入 `PURGE`；仅在确定不再需要且已备份时使用，不是修复报错的方法。

### 11.7 定时备份

先手工完成备份并确认空间充足，再在服务器 `crontab -e` 添加计划。例如每天服务器本地时间凌晨 3 点执行：

```cron
0 3 * * * cd /opt/telegram-channel-relay && bash scripts/backup.sh >> /var/log/telegram-relay-backup.log 2>&1
```

用 `timedatectl` 查看服务器时区。应用的北京时间额度统计不自动改变宿主机 cron 时区；上面的“3 点”按服务器时区解释。计划备份会短暂停止并恢复 app，选择允许中断的时间，监控备份日志及剩余空间，并定期复制完整备份到另一台机器。

## 12. 常见问题：现象、原因和处理顺序

### 12.1 网页打不开

先分清访问地址：本地运行用本机 8080；VPS 默认需要 SSH 隧道，用本机 18080。检查隧道窗口是否仍打开，服务器 `docker compose ps` 是否运行，8080/18080 是否被其他程序占用。

不要直接把 `ADMIN_WEB_HOST=0.0.0.0` 理解为已经开放公网：容器监听地址与 Compose 宿主机绑定是两层配置，默认宿主机仍是 127.0.0.1。

### 12.2 登录页问“后台令牌”，不知道填哪个

填写 `.env` 的 `ADMIN_WEB_TOKEN`，不是 Bot Token、API Hash 或 Telegram 验证码。后台登录过期时重新输入该令牌；关闭 SSH 隧道会导致连不上，不等于令牌失效。

### 12.3 API ID 为空或显示整数转换错误

账号登录的 API ID 必须是正整数。填写数字 API ID 和对应 API Hash；点击发送验证码前先核对。安装阶段 `TELEGRAM_API_ID=0` 是“暂未配置环境主号”的方式，不代表添加用户账号时可以填 0。

### 12.4 验证码没有收到、过期或两步验证错误

检查手机号区号、账号官方登录消息和当前步骤。按 Bot/网页提示继续或手动取消，避免连点重复请求造成验证码失效或限流。两步验证密码不是短信验证码。

### 12.5 Bot 没有按钮或没有回应

确认发消息的是 `ADMIN_USER_IDS` 中的用户，Bot Token 对应正确机器人，应用日志有轮询/连接而不是认证失败。首次私聊用 `/start` 打开菜单；网页“Bot 管理”可检查配置并同步。

后台可以先于首个搬运账号就绪；账号未登录、服务网络不通、授权无效等原因要分别处理，不应只反复改按钮名称。

### 12.6 频道添加了，搬运却提示权限不足

“添加到目录”不等于已经有权限或已开始监听。确认搬运用户账号加入来源、具备接收频道发帖和媒体权限，重新检查频道/绑定权限，再检查任务是否启动。

### 12.7 仅实时模式为什么不搬旧帖

仅实时以开始时基线监听新帖。要补旧内容请选择仅历史或历史＋实时，填正确历史范围；切换可能跳过旧内容，先看确认说明。

### 12.8 最大等待 0 是不是无限

历史原帖间隔：0 表示不限制最大间隔。随机间隔：0 就是 0 秒，最大不能小于最小。实时原帖间隔不使用历史倍率，切换页面后只看当前策略实际显示的字段。

### 12.9 经常 FloodWait 或媒体很慢

查看 Telegram 要求的等待、实际媒体大小和服务器网络。降低发送强度并留出等待，不通过不停重启来绕过限流。多账号需要权限合格并单独验收，不能保证消除所有 Telegram 限制。

### 12.10 OCR 已启用却没识别到

检查容器语言列表、OCR 全局开关、任务规则启用状态、图片是否清晰，以及通知是否开启。图片内部文字不会因为正文替换规则而自动改变。Docker 中有引擎，也不代表非 Docker 的 Windows 环境有引擎。

### 12.11 Logo 未命中或二维码解不出

Logo 是参考模板特征匹配；模板太小、纯色、被遮挡、变形、压缩或背景复杂会影响效果。二维码按实际解码内容匹配；被裁掉、模糊或非可解码二维码不会因填了 `*` 就成功。

用自己的清晰合成图先验证流程，再用实际素材验证识别效果，不能把依赖安装成功当作识别通过。

### 12.12 app 一直重启或 unhealthy

```bash
cd /opt/telegram-channel-relay
docker compose ps
docker compose logs --tail=200 app
docker compose logs --tail=100 db
df -h
free -h
```

按日志排查配置格式、数据库连接、迁移、账号登录、网络、目录权限、磁盘和内存。不要把日志中的 Token、Session、手机号和完整 `.env` 发到公开位置。

### 12.13 改了数据库密码后连接不上

已有 PostgreSQL 数据卷不会因改变 `.env` 的 `POSTGRES_PASSWORD` 自动改数据库里的密码。第一次安装生成之后就保持它；需要轮换时要按 PostgreSQL 密码修改流程同时处理实际数据库和应用配置，不能只改 `.env`，更不能删除数据卷恢复连接。

### 12.14 更新后还是旧后台

确认新代码在实际部署目录，并已重新构建、创建 app 容器。只 `git pull` 或只重启旧镜像不会产生新 Vue 文件。先处理未保存草稿，再刷新页面；网页标签页旧缓存也可能仍引用先前资源。

### 12.15 Docker 构建报内存不足或下载超时

确认 VPS 可访问镜像源、Python 和前端包源；查看 `free -h`、`df -h`。Vue 构建也消耗内存，资源不足时增加资源或合理设置交换空间。不要使用不明依赖包或把本机私人运行目录上传代替正确构建。

## 13. 没有 VPS：在自己电脑测试

### 13.1 当前已搭好的 Windows 本机

本机原有运行环境可以继续测试；管理后台为 `http://127.0.0.1:8080/admin/`。本机专用入口、PostgreSQL 数据、代理配置和账号会话属于这台机器，不会同步到 GitHub。

不要认为另一台电脑下载源码后也自动拥有原来的数据库和已登录账号。本机专用启动脚本依赖私人 `.local` 目录，不能作为通用安装器；新电脑使用下面的可复现 Docker 方法。

### 13.2 新电脑用 Docker 测试

安装并启动适合该电脑系统的 Docker，确认 `docker version` 与 `docker compose version` 正常。Windows Docker Desktop 使用 Linux 容器；具体系统条件按 [Docker Desktop 官方安装说明](https://docs.docker.com/desktop/setup/install/windows-install/) 检查。

下载 GitHub 源码，解压并在 PowerShell 进入项目根目录：

```powershell
Set-Location "D:\你的目录\banyunBot-main"
Copy-Item .env.example .env
```

生成随机值可使用 Windows PowerShell：

```powershell
$relayRandom = [System.Security.Cryptography.RandomNumberGenerator]::Create()
$relayBytes = New-Object byte[] 32
$relayRandom.GetBytes($relayBytes)
[System.BitConverter]::ToString($relayBytes).Replace('-', '').ToLowerInvariant()
$relayRandom.Dispose()
```

执行两次，分别作为数据库密码和后台令牌，按第 4.2 节编辑 `.env`。不要覆盖已经配置的 `.env`。

```powershell
docker compose config --quiet
docker compose build app
docker compose up -d
docker compose ps
```

浏览器直接访问本机：

```text
http://127.0.0.1:8080/admin/
```

本机不用 SSH 隧道。Docker 必须实际能访问 Telegram；宿主机能上网不等于容器也能连通。项目当前 Compose 不自动继承本机的私人代理端口，网络有代理要求时需另行配置可用网络方案。

### 13.3 本地测试注意事项

- 电脑、Docker 和网络要保持运行，休眠或关机会中断监听。
- 不要同时启动本机原实例和容器实例，复用同一搬运账号来发送。
- 新容器数据与原本机数据库是两套数据，不会自动同步。
- 8080 被原后台占用时，先选择只运行一套实例，或明确调整新实例端口；仅改端口不能解决同账号重复发送。
- Windows 上的裸机 PostgreSQL 不能直接套用 Linux Docker 卷备份脚本；当前教程的完整备份命令针对 Compose 数据卷。

## 14. 配置参数速查

| 参数 | 默认/示例 | 什么时候改 |
| --- | --- | --- |
| `MAX_TASK_CONCURRENCY` | 8 | 任务多时结合资源评估，不是每秒消息数 |
| `GAP_SCAN_INTERVAL_SECONDS` | 30 | 实时缺口回查频率，不是固定发送间隔 |
| `GLOBAL_SEND_MIN_INTERVAL_SECONDS` | 0.25 | 全局发送节奏下限，不能替代任务频率 |
| `ALBUM_SETTLE_MS` / `ALBUM_RECHECK_MS` | 900 / 800 | 相册收齐与回查，调整后需相册验收 |
| `ACCOUNT_ASSIGNMENT_TTL_SECONDS` | 300 | 账号任务权限缓存；也可页面重新检测 |
| `MAX_MEDIA_BYTES` | 2 GiB | 单文件资源上限，不代表 Telegram 一定允许发送 |
| `MAX_TASK_SNAPSHOT_BYTES` | 20 GiB | 单任务快照容量上限，按实际磁盘调整 |
| `SNAPSHOT_RETENTION_DAYS` | 7 | 快照保留时间，需结合补搬和恢复需求 |
| `RECONCILIATION_MAX_MESSAGES` | 50000 | 单次核对消息上限，超出需按程序提示处理 |
| `ADMIN_WEB_BIND_ADDRESS` | 127.0.0.1 | Compose 宿主机绑定，默认不开放公网 |
| `ADMIN_WEB_HOST` | 0.0.0.0 | 容器内监听地址，与宿主机绑定不同 |
| `ADMIN_WEB_COOKIE_SECURE` | false | HTTP SSH 隧道为 false；真实 HTTPS 部署再启用 |
| `OCR_ENABLED` / `QR_ENABLED` / `LOGO_ENABLED` | false / true / true | 检测器全局开关，任务规则另行配置 |
| `TESSERACT_LANG` | eng+chi_sim | OCR 英语＋简体中文语言 |

应用环境变量变化后重新创建 app 容器；任务频率、规则和通知通过 Bot/网页保存，不需要为每次任务设置修改 `.env` 或重启。

## 15. 最后验收清单

- [ ] 容器健康，数据库迁移到当前 head，后台可以登录。
- [ ] 配置的管理员能打开自己的 Bot 菜单，未授权用户不能管理。
- [ ] 搬运账号实际已登录并连接，不只是填了 Bot Token。
- [ ] 来源能读取，接收能发文字与媒体，权限重检通过。
- [ ] A→B 与 C→D 任务配置独立，没有循环绑定。
- [ ] 小范围历史、仅实时、历史＋实时分别验证真实发送。
- [ ] 固定/随机/原帖/立即发送按批次核对，清楚历史与实时区别。
- [ ] 文字、图片、视频、文件、相册的内容、数量和顺序符合预期。
- [ ] 目标没有 Telegram 转发来源头；原图自带水印不会被自动擦除。
- [ ] 过滤、替换、删行、后缀分别验证命中、不命中和关闭规则。
- [ ] OCR/二维码/Logo 记录和提醒符合规则，原图继续正常搬运。
- [ ] 通知精简后不刷屏，保存目标的测试通知可送达。
- [ ] 失败和发送歧义按真实目标结果处理，没有盲目重复发送。
- [ ] 授权客户的有效期、任务数、每日额度另用客户身份验收。
- [ ] 升级前完整备份，账号、快照、模板及配置都能恢复。
- [ ] 任何时候同一账号会话只运行一个发送实例。

完成相应真实验收再扩大规模。没有第二账号、Premium 或真实群测试环境时，明确保留这些项目为待验收，不写成“所有功能全部通过”。
