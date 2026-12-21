"""斜杠命令注册表（与界面无关的单一来源）。

只保存命令名、说明、用法与处理函数名；具体 ``cmd_*`` 实现仍在
``cli.commands``，由它按 ``handler_name`` 生成本地处理表。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CommandDef:
    """一条内置斜杠命令的元信息。"""

    name: str
    description: str
    usage: str
    handler_name: str
    surfaces: tuple[str, ...] = ("cli", "desktop")


COMMANDS: list[CommandDef] = [
    CommandDef("help", "显示本帮助与全部命令列表", "/help", "cmd_help"),
    CommandDef("models", "拉取并列出网关当前可用的模型 id", "/models", "cmd_models"),
    CommandDef(
        "model",
        "不带参数显示当前模型；带参数切换当前会话模型",
        "/model [模型id]",
        "cmd_model",
    ),
    CommandDef(
        "usage",
        "查看 token 用量汇总；/usage requests [n] 查看最近请求",
        "/usage [requests [n]]",
        "cmd_usage",
    ),
    CommandDef("todos", "列出待办条目（id、内容、状态）", "/todos", "cmd_todos"),
    CommandDef(
        "briefing",
        "生成早报：待办、今日日程、未来 30 分钟提醒与未读邮件（可选日期）",
        "/briefing [YYYY-MM-DD]",
        "cmd_briefing",
    ),
    CommandDef(
        "approvals",
        "查看/处理待审批操作",
        "/approvals | /approvals allow <id|序号> | /approvals deny <id|序号> | /approvals clear",
        "cmd_approvals",
    ),
    CommandDef(
        "memory",
        "查看偏好与记忆计数；/memory add|list|forget|export 管理事实记忆",
        "/memory | /memory add <内容> | /memory list | /memory forget <id> | /memory export [文件路径]",
        "cmd_memory",
    ),
    CommandDef(
        "rule",
        "待确认规则：/rule 列出；/rule save <id> 保存；/rule dismiss <id> 忽略",
        "/rule | /rule save <id> | /rule dismiss <id>",
        "cmd_rule",
    ),
    CommandDef(
        "chat",
        "会话快照：/chat save <标签> 保存当前会话，/chat list 列出",
        "/chat save <标签> | /chat list",
        "cmd_chat",
    ),
    CommandDef(
        "resume",
        "恢复会话快照：/resume <标签> 写回历史、待办与模型",
        "/resume <标签>",
        "cmd_resume",
    ),
    CommandDef(
        "config",
        "展示网关、模型、日志级别、数据目录等运行配置",
        "/config",
        "cmd_config",
    ),
    CommandDef(
        "doctor",
        "安全体检：只读列出会放大风险的设置，并给出状态、原因与修改建议",
        "/doctor",
        "cmd_doctor",
    ),
    CommandDef(
        "skills",
        "列出可用技能；/skill:<名称> 载入该技能指令（一次性）",
        "/skills",
        "cmd_skills",
    ),
    CommandDef(
        "skill",
        "技能管理：/skill install <本地文件夹|GitHub链接> 或 /skill remove <名称>",
        "/skill install <本地文件夹|GitHub链接> | /skill install --confirm <token> | /skill remove <名称>",
        "cmd_skill",
    ),
    CommandDef(
        "prompts",
        "列出提示词模板（prompts/*.md 映射为 /模板名）",
        "/prompts",
        "cmd_prompts",
    ),
    CommandDef(
        "mcp",
        "MCP 面板：/mcp 看 server 状态，/mcp tools、/mcp prompts 细分，/mcp reload [server] 重连",
        "/mcp | /mcp tools | /mcp prompts | /mcp reload [server]",
        "cmd_mcp",
    ),
    CommandDef(
        "tasks",
        "后台任务：/tasks 列任务，/tasks show <id> 看输出尾部",
        "/tasks | /tasks show <id>",
        "cmd_tasks",
    ),
    CommandDef(
        "session",
        "多会话：/session new [名称] | /session list | /session switch <id|名称>",
        "/session | /session new [名称] | /session list | /session switch <id|名称>",
        "cmd_session",
    ),
    CommandDef(
        "secret",
        "系统凭据库：/secret set <名称> | /secret list | /secret delete <名称>",
        "/secret set <名称> | /secret list | /secret delete <名称>",
        "cmd_secret",
    ),
    CommandDef(
        "plan",
        "进入计划模式：只读规划，写文件与执行命令被禁用（/apply 退出）",
        "/plan",
        "cmd_plan",
    ),
    CommandDef(
        "apply",
        "退出计划模式，恢复写文件与执行命令",
        "/apply",
        "cmd_apply",
    ),
    CommandDef(
        "undo",
        "撤销最近一轮文件改动：/undo 列出清单，/undo confirm 确认恢复",
        "/undo | /undo confirm",
        "cmd_undo",
    ),
    CommandDef(
        "clear",
        "清空当前会话上下文（保留 data/history.json）",
        "/clear",
        "cmd_clear",
    ),
    CommandDef("exit", "退出 CLI", "/exit", "cmd_exit", ("cli",)),
]
