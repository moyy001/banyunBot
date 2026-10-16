# 验证记录

## 图片 API 本地开发版验收（2026-10-14，Asia/Shanghai）

本节验证的是在现有项目基础上新增的阿里云百炼 OCR 与图片文字编辑代码。用户尚未准备 API Key，并已明确先完成本地版本，因此本轮云接口均由测试替身模拟，没有调用实际云供应商，也没有向 Telegram 发送新帖子。真实识别准确率、改图效果、接口可用性、耗时和费用仍需填写本地 API Key 后另行验收；不能从自动测试结果推导为真实改图已经通过。配置方法、网页与 Bot 操作步骤及功能边界见 [图片 OCR 与文字编辑说明](IMAGE_API_ZH.md)。

| 检查 | 最终结果 | 本地证据 |
| --- | --- | --- |
| 完整后端回归 | `1197 passed, 1 skipped, 5 warnings`；跳过需要 Docker/POSIX 环境的备份恢复集成测试，5 条警告为既有 Alembic 配置的弃用提示 | `.local/image-api-local-final-20261014.log` |
| 前端操作与状态测试 | `54` 项通过 | `.local/image-api-frontend-final-20261014.log` |
| Vue／TypeScript 类型检查及生产构建 | 通过 | `.local/image-api-build-final-20261014.log` |
| Ruff 与格式检查 | `src/tests/migrations` 检查通过，132 个文件格式检查通过 | 本地最终检查输出 |
| 严格 mypy | 61 个源文件通过 | 本地最终检查输出 |

新增自动回归覆盖以下实际代码路径：

- 检测提醒、替换图片文字和清除文字水印三类规则；编辑规则默认停用，先预览再启用，修改已保存规则后重新停用，避免未经确认的修改直接用于搬运。
- 图片识别、编辑和编辑后再识别的流程；匹配和未匹配分支、改图验证失败、原图保留、结果缓存及按日 API 调用次数限制。模拟接口用于验证请求、响应处理和调用顺序，不用于证明真实模型的编辑质量。
- 相册保持完整批次、媒体顺序、文字说明及消息属性；编辑在发送前完成，失败时不调用 Telegram 发送，也不把尚未发送的帖子记为发送歧义。
- 图片处理失败和暂停取消时释放客户每日帖子额度的预占；暂停取消正在等待的图片 API 请求，队列继续保持可恢复状态。
- API 密钥不通过配置响应或审计记录回传，控制字符被拒绝；网页会话鉴权、CSRF、草稿预览以及预览不保存规则、不发送频道帖子。
- Bot 使用实际组合 Dispatcher 和测试数据库执行添加、预览及修改流程；照片下载与云接口使用模拟实现，确认预览后有继续操作按钮，编辑规则修改后停用。该项不代表真实 Telegram 客户端或真实云图片已经验收。

首次全量回归曾因旧调度器测试替身没有接收新增的 `stop_event` 参数而挂起，不能记为通过。补齐测试替身参数并增加有界等待后，重新完成上述最终全量回归；最终结果没有掩盖第一次未完成的运行。

完整回归之后补充了暂停时释放客户帖子额度的断言，图片 API、Bot 操作和搬运模式相关专项共 `98` 项通过，日志为 `.local/image-api-final-supplement-20261014.log`。前端新增修改编辑规则后自动停用的回归；最终 54 项通过，类型检查和生产构建通过。

浏览器在独立 SQLite、合成图片及模拟云接口环境完成了配置保存、密钥不回显、原图与修改图预览、两次识别文字展示和长弹窗布局检查。最终确认加载最新构建，弹窗内部纵向滚动，保存／取消按钮保持可见，设置窗口没有横向滚动。截图为 `.local/image-api-settings-final.png` 和 `.local/image-api-preview-final.png`；图片为测试程序合成结果，不代表百炼真实模型效果。验收期间曾遇到浏览器自动审批超时、测试服务停止和旧构建缓存；恢复独立服务并加载新入口后完成了最终界面确认。

生产前端资源已复制到本地 `src/relay/static/app`，其入口文件与 `frontend/dist` 的 SHA-256 一致。本轮没有启动或重启正式服务，资源复制不等于运行中的后端已经加载新增代码。

本节记录本地验收结果；首次源码同步提交 `e623bf090704a4ef9335150aa952c1a4aebc964d` 的 [GitHub CI](https://github.com/moyy001/banyunBot/actions/runs/38849919552) 已通过前端、后端、迁移往返及独立 Docker 备份恢复检查。当次源码同步没有创建或更新 Release，旧 `v0.8.0` 发布包不包含图片 API 功能。后续 `v0.8.1` 将该代码作为默认关闭的试验性可选功能打包，发布仍须由对应提交完整 CI 通过后执行。打包发布不扩大真实 API 验收范围；历史单账号真实搬运记录保留在下节。

## GitHub 同步前回归与部署说明（2026-10-06，Asia/Shanghai）

完整后端回归：`1153 passed, 1 skipped`；跳过项为需要 Docker/POSIX 环境的备份恢复集成测试。前端状态、操作流程与设置测试共 `48` 项通过。Ruff 检查、128 个文件的格式检查及严格 mypy 的 59 个源文件检查通过。本次日志保存于本地忽略目录：`.local/github-sync-pytest-20261006.log`、`.local/github-sync-frontend-tests-20261006.log`。

[详细部署教程](DEPLOYMENT_GUIDE_ZH.md) 已按当前源码重写，涵盖安装、登录、频道权限、独立绑定、三种搬运模式、四种间隔、内容规则、图片检测、通知、授权、验证、备份迁移及故障排查。源码同步不包含本机凭据、账号 Session、数据库、运行日志和生成的前端资源；部署时通过 Docker 重新构建前端。

本轮回归没有向 Telegram 频道发送新帖子，也没有重启正在搬运的本地服务。自动回归不能替代服务器部署验收、多账号／Premium、群组或长期压力测试；真实单账号搬运的证据和限制见下节。最新后台间隔校验源码是否已被运行进程加载，仍需在任务安全暂停后重启确认。

GitHub 首轮 Linux 检查的前端构建、1153 项后端测试和静态检查通过，但新版依赖在 SQLite 迁移检查中发现四个任务外键字段的类型不一致。已将模型明确声明为历史迁移使用的 `BigInteger`，不改动既有迁移或生产数据库；新增完整升级、模型差异检查、降级和再次升级的回归。修复后的本地迁移、授权、历史核对和通知相关测试共 55 项通过，Ruff、格式及 mypy 检查通过。Linux 最终结果以对应提交的 GitHub Actions 为准。

第二轮 Linux 的完整回归和迁移往返检查通过；Docker 备份集成测试的临时项目目录漏掉新增前端源码，导致镜像构建失败。已补齐该测试的前端目录及 `.dockerignore`，同时排除依赖、生成资源和缓存，以实际镜像构建继续验证完整备份恢复流程。

## 单账号真实搬运、间隔、授权与通知（2026-10-04，Asia/Shanghai）

本节更新当前验收结果。下方 2026-10-03 的零账号、模拟网关记录保留为当时的历史证据；它们不代表本节的实际账号测试范围。完整真实验收说明见 [REAL_ACCEPTANCE_2026-10-03.md](REAL_ACCEPTANCE_2026-10-03.md)。

本轮最终后端完整回归：`1145 passed, 1 skipped`，条件跳过项为 Docker/POSIX 备份恢复集成。Ruff 检查全部 `src/tests/migrations`、128 个文件的格式检查及严格 mypy 的 59 个源文件检查均通过；Alembic 升级到 `0014` 后模型漂移检查无新增操作。前端 17 项测试、TypeScript／Vue 类型检查和生产构建通过，资源已部署到本地应用。最终日志为 `.local/final-all-functional-regression.log`、`.local/frontend-audit-tests.log`、`.local/frontend-audit-build.log`；较早的 `1110 passed, 1 skipped` 保留于 `.local/complete-functional-regression.log`。后续源码变更需补录之后版本的验证结果。

| 检查 | 范围与结果 | 证据 |
| --- | --- | --- |
| 内容和媒体搬运 | 真实来源发帖，经应用发送后接收端回读；文字、图片、视频、文件及二／三图相册通过；文件下载 SHA-256 一致 | `.local/real-relay-replacement-acceptance.json`、`.local/document-integrity.json`、`.local/real-remaining-content-completion.json` |
| 特殊媒体 | 圆形视频、有效动态贴纸、Opus 语音及 MP3 音频均保留原生媒体类型、属性和下载内容；音频标题／表演者一致 | `.local/real-special-media-acceptance.json`、`.local/real-audio-acceptance.json` |
| 内容规则 | 普通／正则／组合替换、禁用规则、整行替换／删除、屏蔽／触发词、大小写、用户名清理、可见／隐藏外链、链接替换和后缀通过 | `.local/real-feature-acceptance.json`、`.local/real-remaining-content-acceptance.json`、`.local/real-remaining-content-completion.json` |
| 三种模式 | 仅历史完成后停止；历史＋实时补搬并接收新帖；仅实时排除切换前旧帖并发送新帖；接收端测试标记不重复 | `.local/real-modes-acceptance.json` |
| 固定／随机间隔 | 历史与实时四组均通过，实际发送不提前；暂停恢复保留计划和成功目标回执 | `.local/real-pacing-acceptance.json` |
| 原帖间隔、倍率和边界 | 历史原帖间隔、倍率 2 压缩、4～5 秒上下限以及实时原帖间隔四组通过；接收端回读且标记不重复 | `.local/real-source-interval-acceptance.json` |
| 商用授权任务数 | 实际 PostgreSQL 及非管理员服务入口拒绝超额创建；未作为真实客户在 Bot 发起创建 | `.local/real-authorization-acceptance.json` |
| 商用授权发送 | 真实队列及发送器验证到期／停用／每日额度拒绝，过滤帖不计额度，相册计一帖，续期／加额后需手动恢复，待处理帖只发送一次 | `.local/real-authorization-acceptance.json` |
| 失败队首和重试 | 图片说明超长时发送尝试为零并阻塞后续；修正配置后实际重试和后续发送通过 | `.local/real-failure-restart-acceptance.json` |
| 安全暂停重启 | 已暂停且无发送中批次时实际重启，队列、计划、暂停状态及进度消息 ID 保留，手动恢复发送不重复 | `.local/real-failure-restart-acceptance.json` |
| Bot 进度 | 真实 Bot 对话回读只有一条对应任务的搬运进度消息，重启后复用；消息编辑代替普通逐帖通知 | `.local/real-failure-restart-acceptance.json` |
| 二维码／Logo | 两种检测器各真实发布命中、未命中、禁用规则图片，共六帖；原图继续搬运，仅命中发提醒，实读两条 Bot 通知且持久化标记正确，临时规则／模板清理通过 | `.local/real-image-detection-acceptance.json` |
| 最终手动总核对 | 全部媒体测试结束后实际读取核对 106 批／120 条来源消息，结果“通过”，0 个问题，任务保持暂停 | `.local/current-audit-result.json` |
| 持久化历史核对实际服务检查 | 部署服务对已有历史完成的混合绑定启动／暂停后，实际登记待办并完成历史回读；原发送回执、模式及边界不变，结束保持暂停 | `.local/deployed-history-finalization-evidence.json` |

各真实轮次均在用户授权的现有两个频道运行。结束后恢复原模式、频率、内容和任务归属，任务暂停；临时规则及授权数据已清理，成功发送与核对记录保留。证据文件位于本地忽略目录，不在文档写出凭据、账号信息或私人频道标识。

初次仅实时测试曾发现切换前迟到事件重新入队，修复后复测通过；原失败保留在 `.local/real-modes-first-failure.json`。内容验收脚本曾把尾部空白、网页预览当作不匹配／附件，后续调整断言并实际回读通过，原中间报告保留。授权脚本第一次因错误提示词断言失败，实际拒绝已生效；遗留测试帖手动恢复并核对后重新完成整轮，记录为 `.local/real-authorization-first-attempt.json` 和 `.local/authorization-recovery-evidence.json`。这些失败运行没有被覆盖成整体通过。

特殊媒体首次自制 WebP 在来源已经是普通文件，属于无效贴纸验收素材；第二次有效贴纸被应用搬成普通文件，属于真实产品问题。修复 MIME、图片尺寸属性和文件发送参数后，新的有效贴纸真实复测通过，内容 SHA-256 一致。前两次失败保留在 `.local/real-special-media-first-attempt.json`、`.local/real-special-media-second-attempt.json`。最初音频轮次的 Opus 语音通过，而 Vorbis 在来源没有原生音频属性，整轮不标通过；保留 `.local/real-audio-first-attempt.json`，最终换用 MP3 完成语音和音频整轮验收。

Bot 与网页核对状态和问题详情已中文化，原始问题代码、状态和数值保留。仅实时明确排除、正常按模式跳过与人工暂停分别记录，未声明缺失、真正队列延迟和提前发送仍可检出。旧测试中可核实的边界和暂停证据补录后，原批次数据与发送时间保持不变，证据为 `.local/audit-boundary-evidence.json`、`.local/audit-pause-evidence.json`；原失败／警告报告继续保留。全部媒体测试结束后的手动总核对实际通过 106 批／120 条来源消息，0 个问题，任务暂停，证据为 `.local/current-audit-result.json`。

普通进度合并约 15 秒一次，历史扫描完成后才计算百分比，相册按批次处理，实时显示实际计数。明确失败、需处理的阻塞、图片命中和主动核对仍有独立提示。正常通知遵守已有开关及 Telegram 限流，持久保存消息 ID 和延后重试时间。历史总核对已移出发送循环，避免阻塞后续实时发送；仅实时启动不会执行历史完成核对。

自动回归补充覆盖通知关闭撤销排队更新、切换接收人／话题、部分目的地发送失败日志，以及暂停后迟到完成不能覆盖暂停状态。历史核对待办新增持久化恢复，12 项相关单测验证状态与待办事务、重启恢复、后台重试、完成通知不重复、范围代际及切换／删除清理。上述竞争与崩溃恢复分支属于自动回归，未做真实核对途中强制崩溃或发送途中制造 Telegram 歧义的验收。

部署后另用已有完成历史的混合绑定执行实际服务启动／暂停，验证核对待办真实登记并在一次尝试中完成实际历史回读，原发送回执、模式与边界不变，结束任务暂停。证据为 `.local/deployed-history-finalization-evidence.json`；没有新增帖子或人为制造进程崩溃，不能替代上述崩溃恢复分支的真实验收。

间隔测试验证计划等待及实际顺序，不承诺精确接收时间。快速文字样本约 2.2～10 秒，也有约 32 秒样本；相册样本约 35～36 秒。补漏扫描、网络、媒体收集／上传、共享账号节奏、暂停和 Telegram 限流可增加等待；随机三帖样本也不代表概率分布或高负载吞吐已验收。

二维码／Logo 真实验收基于合成图片，命中只记录／提醒并继续搬运原图，不擦除水印；复杂实景、压缩及旋转仍需用正式素材校准。OCR 本地未启用且缺少可用 Tesseract，未真实验收。第二账号／Premium 未准备，多账号轮询、故障切换和自定义表情仍待验收；群组真实测试按用户要求待定。发送途中强制中断及 `ambiguous`、真实 FloodWait、Docker 完整备份恢复、大媒体压力和长期运行不能从本节的安全暂停重启、小样本发送或自动回归推导为真实验收通过。

## 操作结果与按钮分类（2026-10-03，Asia/Shanghai）

本地完整回归：`966 passed, 1 skipped`；跳过项为条件启用的 Docker 集成测试。Ruff 检查及 101 个文件的格式检查通过，严格 mypy 检查 57 个源文件通过。完整测试结果保存于 `.local/bot-result-regression.log`。

- 频道添加结果与下一步按钮在同一条消息发送；接收频道直接检查文字和媒体权限，通过后继续绑定来源。缺少来源时可先添加，再返回原接收频道继续，不丢失操作对象。
- 按钮跟随账号、频道及独立绑定分类。登录完成页保留账号和添加频道入口；来源或接收频道的每条绑定直接提供权限、搬运模式、历史频率、实时频率、换词与开停。绑定详情显示设置当前值，频率保存刷新新值并能返回当前绑定；暂停、恢复后留在原绑定。
- 新增 5 项真实组合 Dispatcher 与 SQL 回归，验证上述按钮能打开实际功能，历史和实时频率保存只影响 A→B，C→D 保持不变。账号详情及原生登录页面没有混入任务模式或频率。
- 换词、屏蔽词、触发词、删行与后缀保存后直接展示当前配置和继续修改入口；授权、登录取消/过期、通知与异常处理结果均提供对应下一步。高级规则删除刷新列表，移除已删除行。
- 输入校验错误保留原草稿和恢复/取消按钮；群内频道添加通过实际 ForceReply 回复完成，再可点击权限检查。通知设置在输入期间被删除时明确显示未保存，不再误报成功。
- 本地数据库、设置入口及 Bot 后台已恢复启动，Bot 身份认证成功。账号、总览和运维接口返回 200，未登录账号接口返回 401。

验证时搬运账号数量为 0；Telegram 登录与频道发送使用模拟网关回归，未向真实频道发送帖子。本次没有改变网页资源，真实账号登录与实际频道搬运仍需用户登录后现场验收。

## 操作进度保留与账号防重复（2026-10-03，Asia/Shanghai）

本地完整回归：`935 passed, 1 skipped`；跳过项为条件启用的 Docker 集成测试。Ruff 检查及 100 个文件的格式检查通过，严格 mypy 检查 57 个源文件通过。前端 TypeScript / Vue 类型检查、4 项状态测试和生产构建通过，新资源已复制到本地服务并重启。

- Bot 登录误触导航或重复点击登录时恢复同一阶段、验证码输入和登录会话，不重新发送验证码；明确取消和超时仍会清理凭据。
- 账号共享服务覆盖已保存、已停用、正在运行及环境主账号的重复判断；验证完成按 Telegram 用户 ID 再次检查，保留已有 Session。并发完成不能重复添加。同尾号的不同手机号可正常分别添加。
- 添加频道、选择来源/模式、创建任务、规则、后缀、通知及菜单编辑的误触保留原草稿；继续恢复原按钮，旧取消按钮不能清空新操作。群内恢复文字输入继续使用 selective ForceReply。
- 真实组合 Dispatcher 与 SQL 测试验证同聊天用户的有效输入和快速连续选择串行执行，各群、用户和话题独立。原词与替换词不会串步，重复来源选择不能覆盖已进入下一步的选择。
- 实际 PostgreSQL 在独立临时 schema 验证完整 FSM 范围、旧私聊草稿兼容、跨实例并发数据合并、恢复、定向取消及过期隔离；完成后删除临时 schema，不改变实际任务和账号。
- 网页取消登录 API 的鉴权、CSRF、参数校验、已结束会话幂等及重复登录错误返回通过。浏览器使用未提交的测试名称验证 Escape、弹窗外部误点击后输入保留，手动取消后再次打开为空；未填写真实凭据或发送验证码。截图位于 `.local/login-progress-check.png`。
- 更新后的本地账号、总览、运维接口返回 200，未登录接口返回 401，Bot 身份认证成功。

验证时搬运账号数量为 0；Telegram 登录与发送行为使用模拟网关回归，未发送真实频道帖子。实际账号验证码、两步验证和真实频道搬运仍需用户登录后现场验收。

## Bot 登录、独立频道目录与群组按钮（2026-10-03，Asia/Shanghai）

本地 Windows / Python 3.12 验证：`802 passed, 1 skipped`；跳过项为条件启用的 Docker 集成测试。`ruff check src tests`、严格 mypy（56 个源文件）及本次群组相关文件的格式检查通过。前端类型检查、4 项状态测试与生产构建通过，本地后台已加载新资源并重启。

- 使用真实组合 Dispatcher 与测试数据库验证：群内按钮导航、来源/接收目录、独立绑定后权限检查、内容设置、任务设置、群通知确认及话题识别。
- 群内文字输入使用 selective ForceReply；验证多人输入状态与任务权限隔离。取消后再回复旧提示不会保存规则、通知或节奏。
- 群菜单复用后台按钮名称、显示及排列配置；旧消息同步保留固定功能回调，主菜单返回按钮不可隐藏。已有 Telegram 限流等待会继续保留。
- Bot 私聊登录与网页复用账号服务；覆盖验证码、两步验证、过期、重试与取消。群登录按钮打开 Telegram 私聊入口，不跳转本地网页。
- 真实 PostgreSQL 使用独立临时 schema 验证 Bot/网页共享目录、A→B/C→D 独立实时/历史绑定、空频道、暂停、权限拒绝、重复拒绝及鉴权/CSRF；完成后删除临时 schema，不改变实际频道和任务。
- 本地账号、总览、运维接口返回 200，未登录接口返回 401；后台可显示账号优先引导。

自动测试使用模拟 Telegram 网关，没有向真实频道发送帖子。验证时搬运账号数量为 0，真实账号登录、频道权限、媒体搬运和群组客户端显示仍需登录账号后现场验收；Bot 身份认证成功与本地服务正常不代表真实搬运已验收。

## 0.7.2 稳定性修复（2026-10-02，Asia/Shanghai）

本地 Windows / Python 3.12.14 验证：137 个测试通过，1 个 Docker 集成测试按条件跳过；Ruff 检查、格式检查与严格 mypy 均通过。Alembic `base → 0007 → base → 0007` 往返通过；显式保持 Float 字段映射后无模型漂移（同时兼容 SQLAlchemy 2.0 与 2.1）。

新增回归覆盖：

- 网络错误或超时后只执行一次发送，持久队列进入 `ambiguous`，后续批次保持排队；
- 图片检测读取本地媒体快照，不再调用 Telegram 下载；缺文件明确抛出异常；
- 完整卷恢复删除过期文件，保留其他目录；越界路径、符号链接、硬链接和缺失卷归档被拒绝；
- CI 中额外启动独立 Docker Compose 项目、PostgreSQL 与真实数据卷，检查生产数据库迁移、完整备份恢复、媒体/账号/模板内容一致性及损坏备份拒绝。使用休眠测试应用，不连接 Telegram。

本地复核命令：

```bash
python -m ruff check .
python -m ruff format --check .
python -m mypy src/relay
python -m pytest -q
```

具备 Docker 和 POSIX shell 的 Linux 环境可执行：

```bash
RELAY_DOCKER_TEST=1 python -m pytest -q tests/test_backup_integration.py
```

Docker/PostgreSQL 集成结果以对应提交的 GitHub Actions 记录为准。本地没有执行 Docker，也没有连接真实账号；频道权限、真实 FloodWait、Premium 表情显示与重启缺口补齐仍需使用专用来源/目标频道现场验收。

## 0.3.0 发布验证记录（历史）

验证日期：2026-08-30（Asia/Shanghai）

验证对象：`telegram-channel-relay 0.3.0`

## 自动门禁

| 门禁 | 结果 |
|---|---|
| 0.2.0 baseline | `35 passed`；Ruff、mypy 通过 |
| 0.3.0 pytest | `45 passed` |
| Ruff lint | `All checks passed!` |
| Ruff format | `53 files already formatted` |
| mypy strict | `Success: no issues found in 29 source files` |
| compileall/import | 通过；包版本 `0.3.0` |
| Alembic 空库往返 | `base → 0005 → base → 0005` 通过 |
| Alembic drift | `No new upgrade operations detected.` |
| Alembic 0.2 数据回放 | 旧 running 行升级为 `('live', 88, 88, 88, 77)`，降级保留旧行 |
| shell 语法 | `INSTALL.sh` 与 `scripts/*.sh` 的 `sh -n` 通过 |

机器可复核的完整命令、字面输出、退出状态、发布 ZIP 解压回放及回滚副本测试记录位于发布物同级 `VERIFICATION.txt`。

## 新增回归覆盖

- 创建任务冻结历史终点，并把起点/终点扩展到完整相册边界；
- live 批次先被发现时，统一队列仍让更小 message_id 的 backfill 批次先发送；
- `discovered_highwater` 与 `delivery_cursor` 独立推进；
- failed 队首阻塞后续，管理员 retry/skip 后恢复；
- unsupported 批次可见并阻塞；
- sending 跨重启恢复为 ambiguous；
- 随机计划只生成一次并持久保存；
- astral Unicode 字符前后的 Telegram UTF-16 entity 偏移重映射；
- 同账号固定间隔与 FloodWait 由同一协调器控制；
- 目标相册成员数不一致时整批失败，不拆组记成功。

## 部署后现场验收

使用实际账号时按 `DEPLOYMENT_0.3_ZH.md` 完成：来源/目标权限、文字/图片/视频/文件/相册、无 forward 来源头、backfill 期间注入 live 消息、真实 FloodWait、进程中断产生 ambiguous 后人工核对、备份恢复和媒体快照卷容量监控。
