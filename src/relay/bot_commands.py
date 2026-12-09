from __future__ import annotations

from dataclasses import dataclass

from aiogram.types import BotCommand


@dataclass(frozen=True, slots=True)
class CommandSpec:
    command: str
    description: str
    usage: str
    detail: str
    task_action: str | None = None


COMMANDS = (
    CommandSpec(
        "start",
        "首页：查看任务、成功批次和待处理异常",
        "/start",
        "返回搬运控制台，取消尚未完成的输入。",
    ),
    CommandSpec(
        "add",
        "创建搬运：按按钮选择来源、模式、节奏和目标",
        "/add",
        "先发送来源帖子链接，再选择搬运模式、历史节奏、实时节奏和目标频道。",
    ),
    CommandSpec(
        "tasks",
        "任务列表：查看来源→目标、模式、状态和任务 ID",
        "/tasks",
        "点击任务查看详情；任务较多时可翻页。",
    ),
    CommandSpec(
        "task",
        "任务详情：/task 12 查看进度、状态和最近核对",
        "/task [任务ID]",
        "查看起点、冻结终点、游标、成功数、阻塞批次和保护状态。",
        "view",
    ),
    CommandSpec(
        "overview",
        "今日总览：任务统计、成功批次与异常数量",
        "/overview",
        "刷新首页统计，不修改搬运设置。",
    ),
    CommandSpec(
        "settings",
        "设置中心：选择功能；/settings 12 直接设置任务",
        "/settings [任务ID]",
        "打开任务设置分类，也可查看全局运行参数和网页入口。",
        "settings",
    ),
    CommandSpec(
        "mode",
        "搬运模式：历史+实时、仅历史、从现在仅实时",
        "/mode [任务ID]",
        "选择模式前会显示每种模式的效果；切换仅实时需要再次确认。",
        "mode",
    ),
    CommandSpec(
        "history",
        "历史节奏：原帖间隔、压缩、固定、随机或立即",
        "/history [任务ID]",
        "常用节奏直接点按钮；也支持自定义等待秒数。",
        "pacing",
    ),
    CommandSpec(
        "live",
        "实时节奏：立即、原帖间隔、固定或随机等待",
        "/live [任务ID]",
        "设置历史追完后和新帖的发送节奏，与历史设置分开保存。",
        "live_pacing",
    ),
    CommandSpec(
        "text",
        "文字替换：添加普通/正则规则、测试或删除",
        "/text [任务ID]",
        "替换正文和媒体说明；规则按顺序执行，自定义表情本体受保护。",
        "text",
    ),
    CommandSpec(
        "image",
        "图片检测：OCR、二维码、Logo；命中只提醒",
        "/image [任务ID]",
        "查看检测器启用状态，添加关键词或上传 Logo 模板。",
        "image",
    ),
    CommandSpec(
        "emoji",
        "表情保护：查看会员、自定义表情校验和异常处理",
        "/emoji [任务ID]",
        "查看固定开启的表情保护和账号会员状态；可继续点击搬运核对。",
        "custom_emoji",
    ),
    CommandSpec(
        "rules",
        "搬运规则：查看顺序、相册、去重与编辑删除边界",
        "/rules [任务ID]",
        "查看项目实际搬运约束；去重固定开启，来源编辑不同步，跟随删除可在网页任务设置中开启。",
        "rules",
    ),
    CommandSpec(
        "notify",
        "通知设置：精简/标准/全部、私聊/群及开关",
        "/notify [任务ID]",
        "设置历史、实时、核对和异常提醒，以及摘要频率和通知目标。",
        "notify",
    ),
    CommandSpec(
        "notify_here",
        "绑定本群通知：在群或话题发送 /notify_here 12",
        "/notify_here 任务ID",
        "在通知群内使用，自动识别群 ID 和话题；Bot 必须能发消息。",
    ),
    CommandSpec(
        "audit",
        "搬运核对：检查漏发、顺序、相册和自定义表情",
        "/audit [任务ID]",
        "重新读取来源及目标，保存核对报告；大任务可能需要较长时间。",
        "audit",
    ),
    CommandSpec(
        "retry",
        "失败与补搬：先看原因，再选择重试或明确跳过",
        "/retry [任务ID]",
        "结果不明时先核对目标；重试和跳过都要通过页面按钮确认。",
        "retry",
    ),
    CommandSpec(
        "logs",
        "任务记录：查看最近处理结果、次数和错误原因",
        "/logs [任务ID]",
        "打开任务最近处理记录，不改变队列或发送进度。",
        "logs",
    ),
    CommandSpec(
        "pause",
        "暂停任务：先查看状态，再确认暂停",
        "/pause [任务ID]",
        "停止继续处理，已在发送中的批次会安全结束。",
        "pause_confirm",
    ),
    CommandSpec(
        "resume",
        "恢复任务：先确认，再从保存的进度继续",
        "/resume [任务ID]",
        "从持久进度继续；阻塞失败需要先核对后重试或跳过。",
        "resume_confirm",
    ),
    CommandSpec(
        "delete",
        "删除任务：需要确认；目标已发布帖子保留",
        "/delete [任务ID]",
        "删除任务及其规则、处理队列和核对记录；确认后不能通过 Bot 恢复。",
        "delete_confirm",
    ),
    CommandSpec(
        "status",
        "运行状态：队列、数据库、会员和检测器状态",
        "/status",
        "查看运行实例、排队和失败数量，以及最近核对。",
    ),
    CommandSpec(
        "check",
        "配置检查：数据库、管理员、Bot、账号和频道权限",
        "/check",
        "执行与网页相同的配置检查，显示通过、待处理和失败原因；不显示密钥。",
    ),
    CommandSpec(
        "health",
        "运行检查：心跳、磁盘、积压和任务等待原因",
        "/health",
        "查看最近心跳、存储空间和前 10 个任务的运行状态；完整列表见网页监控。",
    ),
    CommandSpec(
        "global",
        "全局配置：查看并行数、限速、检测器与保留期",
        "/global",
        "只展示非敏感配置；部署级参数在本地配置文件修改并重启。",
    ),
    CommandSpec(
        "accounts",
        "账号管理：登录、启停、轮询和频道权限",
        "/accounts",
        "管理员在 Bot 私聊中登录和管理搬运账号；验证码使用数字按钮输入。",
    ),
    CommandSpec(
        "web",
        "网页后台：显示管理入口和本地访问方法",
        "/web",
        "在浏览器打开管理地址；本机地址只能在运行项目的电脑访问。",
    ),
    CommandSpec(
        "buttons",
        "同步按钮：更新命令菜单与已记录的管理消息",
        "/buttons",
        "立即同步；后台可改按钮名称、显示与顺序，启动和运行中也会自动同步。",
    ),
    CommandSpec(
        "commands",
        "全部命令：逐项查看用途、参数和操作效果",
        "/commands",
        "列出全部命令的完整用法，任务 ID 可省略并通过按钮选择。",
    ),
    CommandSpec(
        "help",
        "详细帮助：命令用法、设置步骤、例子和常见问题",
        "/help",
        "按任务、节奏、规则、通知、异常和账号分类查阅。",
    ),
    CommandSpec(
        "cancel",
        "取消当前输入：退出创建/编辑流程并返回首页",
        "/cancel",
        "只取消尚未保存的输入，不停止已有搬运任务。",
    ),
)

COMMAND_MAP = {spec.command: spec for spec in COMMANDS}
MENU_COMMAND_NAMES = ("start",)
MENU_COMMANDS = tuple(COMMAND_MAP[name] for name in MENU_COMMAND_NAMES)


def command_menu() -> list[BotCommand]:
    return [
        BotCommand(command=spec.command, description=spec.description) for spec in MENU_COMMANDS
    ]


def command_help(*, include_shortcuts: bool = False) -> str:
    specs = COMMANDS if include_shortcuts else MENU_COMMANDS
    return (
        "⌨️ 常用命令与按钮\n\n"
        + "\n\n".join(f"{spec.usage}\n{spec.detail}" for spec in specs)
        + (
            "\n\n[任务ID] 可省略：系统会显示任务选择按钮。例：/settings 12。"
            if include_shortcuts
            else "\n\n日常操作直接点击菜单按钮；/start 用于找回主菜单。"
        )
        + "\n\n更多功能直接点按钮：\n"
        "设置中心 → 模式、历史/实时节奏、文字替换、图片检测、通知、表情保护。\n"
        "搬运任务 → 选择任务 → 核对、失败补搬、记录、暂停/恢复、删除。\n"
        "系统运维 → 运行状态、配置检查、运行检查、全局参数、按钮同步。\n"
        "首页 → 今日总览、网页后台；设置中心 → 账号与权限。"
    )
