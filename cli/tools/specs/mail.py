"""邮箱与联系人类工具定义。"""
from __future__ import annotations

from ..contact_tools import contact_lookup
from ..mail_draft import mail_draft
from ..mail_tools import (
    mail_accounts,
    mail_archive,
    mail_list,
    mail_list_folders,
    mail_mark,
    mail_move,
    mail_read,
    mail_save_attachment,
    mail_search,
    mail_send,
    mail_triage,
)
from .base import (
    ToolSpec,
    _object_schema,
    sensitive_write_capabilities_for_path,
)


def _save_attachment_capabilities(params: dict) -> frozenset[str]:
    """A3：按附件保存目标判定能力；命中敏感路径时追加 ``persist``。

    复用 A2 的 :func:`sensitive_write_capabilities_for_path`。目标路径的
    解析与 ``mail_save_attachment`` 一致：``dest`` 经
    :func:`tools.file_tools._resolve_in_root` 解析，再拼清洗后的附件名。
    无法解析时按普通的 ``write_workspace`` 返回（真正落盘前 handler 仍会
    拒绝越界/非法目标）。
    """
    if not isinstance(params, dict):
        return frozenset({"write_workspace"})
    dest = params.get("dest")
    filename = params.get("filename")
    if (
        isinstance(dest, str)
        and dest.strip()
        and isinstance(filename, str)
        and filename.strip()
    ):
        try:
            from .._mail_attach import _sanitize_attachment_filename
            from ..file_tools import _resolve_in_root

            base, error = _resolve_in_root(dest.strip())
            if base is not None and not error:
                saved_name = _sanitize_attachment_filename(filename)
                sensitive = sensitive_write_capabilities_for_path(
                    str(base / saved_name)
                )
                if sensitive:
                    return sensitive
        except Exception:  # noqa: BLE001 - 判定异常回退普通工作区写
            pass
    return frozenset({"write_workspace"})


def build_specs() -> dict[str, ToolSpec]:
    return {
    "mail_list": ToolSpec(
        name="mail_list",
        capabilities=frozenset({"read_external"}),
        description=(
            "列出邮箱 INBOX 的最近若干封邮件（只读，不会把邮件标记为已读）："
            "返回每封的 uid、发件人、主题、日期与是否已读，按 UID 倒序（最新在前）。"
            "可选按账号、数量、仅未读、起始日期过滤。"
            "当用户要求查看收件箱、最近邮件、未读邮件时使用。"
        ),
        parameters=_object_schema(
            {
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
                "folder": {
                    "type": "string",
                    "description": "可选：文件夹名（Unicode 显示名，默认 INBOX；可先用 mail_list_folders 查看）",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "可选：最多返回多少封，默认 20，最大 200",
                },
                "unread_only": {
                    "type": "boolean",
                    "description": "可选：只返回未读邮件，默认 false",
                },
                "since": {
                    "type": "string",
                    "description": "可选：只返回该日期之后的邮件，格式 YYYY-MM-DD",
                },
            },
            [],
        ),
        handler=mail_list,
        mutating=False,
        confirm_required=False,
        returns_untrusted=True,
    ),
    "mail_read": ToolSpec(
        name="mail_read",
        capabilities=frozenset({"read_external"}),
        description=(
            "读取指定 uid 的整封邮件（只读，不会把邮件标记为已读）："
            "返回主题、发件人、收件人、日期与正文。正文优先 text/plain，"
            "只有 HTML 时自动去标签转为纯文本，最多 5000 字。"
            "当用户要求查看某封邮件的内容时使用。"
        ),
        parameters=_object_schema(
            {
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
                "uid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "要读取的邮件 uid（由 mail_list 或 mail_search 返回）",
                },
                "folder": {
                    "type": "string",
                    "description": "可选：文件夹名（Unicode 显示名，默认 INBOX）",
                },
            },
            ["uid"],
        ),
        handler=mail_read,
        mutating=False,
        confirm_required=False,
        returns_untrusted=True,
    ),
    "mail_save_attachment": ToolSpec(
        name="mail_save_attachment",
        capabilities=frozenset({"write_workspace"}),
        description=(
            "把指定 uid 邮件中的某个附件保存到工作区内目录（只写工作区，"
            "mutating 但不打断对话：auto 直接执行，ask 下等用户审批；"
            "同名文件已存在时不覆盖，自动改名为 name (1).ext 等）"
            "filename 为 mail_read 返回的附件名，dest 为工作区内的目标目录；"
            "文件名会自动清洗路径分隔符、.. 与 Windows 保留名，dest 超出"
            "工作区一律拒绝。保存到项目规则文件、.env、.git/、.github/workflows/"
            " 等敏感路径时任何权限模式都需要用户确认。"
            "当用户要求下载/保存邮件附件到本地时使用。"
        ),
        parameters=_object_schema(
            {
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
                "uid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "邮件 uid（由 mail_list 或 mail_search 返回）",
                },
                "filename": {
                    "type": "string",
                    "minLength": 1,
                    "description": "附件文件名（mail_read 返回的 attachments[].filename）",
                },
                "dest": {
                    "type": "string",
                    "minLength": 1,
                    "description": "工作区内的保存目录（相对路径或工作区内绝对路径）",
                },
                "folder": {
                    "type": "string",
                    "description": "可选：邮件所在文件夹，默认 INBOX",
                },
            },
            ["uid", "filename", "dest"],
        ),
        handler=mail_save_attachment,
        mutating=True,
        confirm_required=False,
        capabilities_for=_save_attachment_capabilities,
    ),
    "mail_send": ToolSpec(
        name="mail_send",
        capabilities=frozenset({"send_external"}),
        description=(
            "通过 SMTP 发送一封纯文本邮件（UTF-8 编码，支持逗号分隔多个收件人）。"
            "属于 mutating 操作：readonly 一律拒绝；ask（默认）必须由真实用户/UI "
            "审批后执行，工具结果带 needs_confirmation 时等待用户决定，"
            "不要自行补 confirm；auto 无需确认。发送前校验 to 非空且包含 @。"
            "当用户明确要求发送、回复或转发邮件时使用。"
        ),
        parameters=_object_schema(
            {
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
                "to": {
                    "type": "string",
                    "minLength": 1,
                    "description": "收件人地址，多个地址用英文逗号分隔",
                },
                "subject": {
                    "type": "string",
                    "description": "邮件主题（可为空字符串）",
                },
                "body": {
                    "type": "string",
                    "description": "纯文本正文（可为空字符串）",
                },
                "reply_to_uid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "可选：要回复的原邮件 uid；自动带 In-Reply-To / References 并补 Re: 主题",
                },
                "attachments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：工作区内附件路径列表（单个 ≤20MB，总计 ≤25MB）",
                },
                "html_body": {
                    "type": "string",
                    "description": "可选：HTML 正文（同时生成纯文本替代版本）",
                },
            },
            ["to"],
        ),
        handler=mail_send,
        mutating=True,
        confirm_required=True,
    ),
    "mail_draft": ToolSpec(
        name="mail_draft",
        capabilities=frozenset({"write_workspace"}),
        description=(
            "把一封邮件草稿存为桌面端「待批准」草稿，从不直接发信"
            "（用户批准后才发出）。参数与 mail_send 相同：account、to、subject、"
            "body、reply_to_uid、attachments、html_body。"
            "桌面端会话里用户要你准备一封回复、且没有要求写进文件时优先用它；"
            "无停放回调（CLI/裸内核）时返回不可用，请改用聊天给出草稿文字。"
        ),
        parameters=_object_schema(
            {
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
                "to": {
                    "type": "string",
                    "minLength": 1,
                    "description": "收件人地址，多个地址用英文逗号分隔",
                },
                "subject": {
                    "type": "string",
                    "description": "邮件主题（可为空字符串）",
                },
                "body": {
                    "type": "string",
                    "description": "纯文本正文（可为空字符串）",
                },
                "reply_to_uid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "可选：要回复的原邮件 uid；自动带 In-Reply-To / References 并补 Re: 主题",
                },
                "attachments": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选：工作区内附件路径列表（单个 ≤20MB，总计 ≤25MB）",
                },
                "html_body": {
                    "type": "string",
                    "description": "可选：HTML 正文（同时生成纯文本替代版本）",
                },
            },
            ["to"],
        ),
        handler=mail_draft,
        mutating=True,
        confirm_required=False,
    ),
    "mail_mark": ToolSpec(
        name="mail_mark",
        capabilities=frozenset({"delete"}),
        description=(
            "标记邮件（mutating，需用户确认）：支持 read（已读）、unread（未读）、"
            "flagged（加星标）、unflagged（取消星标），通过 IMAP STORE 增删对应标志。"
            "当用户要求把邮件标为已读/未读或加/取消星标时使用。"
        ),
        parameters=_object_schema(
            {
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
                "folder": {
                    "type": "string",
                    "description": "可选：邮件所在文件夹，默认 INBOX",
                },
                "uid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "要标记的邮件 uid",
                },
                "flag": {
                    "type": "string",
                    "enum": ["read", "unread", "flagged", "unflagged"],
                    "description": "目标状态：read / unread / flagged / unflagged",
                },
            },
            ["uid", "flag"],
        ),
        handler=mail_mark,
        mutating=True,
        confirm_required=True,
    ),
    "mail_move": ToolSpec(
        name="mail_move",
        capabilities=frozenset({"delete"}),
        description=(
            "移动邮件（mutating，需用户确认）：把 INBOX 中指定 uid 的邮件 COPY 到目标"
            "文件夹，再在原处标记 \\Deleted 并 EXPUNGE。当用户要求把邮件移到某个"
            "文件夹时使用。"
        ),
        parameters=_object_schema(
            {
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
                "uid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "要移动的邮件 uid",
                },
                "folder": {
                    "type": "string",
                    "minLength": 1,
                    "description": "目标文件夹名（Unicode 显示名，如 Archive、已发送）",
                },
            },
            ["uid", "folder"],
        ),
        handler=mail_move,
        mutating=True,
        confirm_required=True,
    ),
    "mail_archive": ToolSpec(
        name="mail_archive",
        capabilities=frozenset({"delete"}),
        description=(
            "归档邮件（mutating，需用户确认）：把 INBOX 中指定 uid 的邮件移动到 "
            "Archive 文件夹；目标文件夹不存在时先 IMAP CREATE，再 COPY + 标记删除 + EXPUNGE。"
            "当用户要求归档邮件时使用。"
        ),
        parameters=_object_schema(
            {
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
                "uid": {
                    "type": "integer",
                    "minimum": 1,
                    "description": "要归档的邮件 uid",
                },
            },
            ["uid"],
        ),
        handler=mail_archive,
        mutating=True,
        confirm_required=True,
    ),
    "mail_accounts": ToolSpec(
        name="mail_accounts",
        capabilities=frozenset({"read_local"}),
        description=(
            "列出已配置的邮箱账号（只读），只返回 name / user / imap_host，"
            "不包含任何密码或授权码。当用户询问当前配置了哪些邮箱、"
            "或需要确认 mail_list / mail_send 该用哪个 account 时使用。"
        ),
        parameters=_object_schema({}, []),
        handler=mail_accounts,
        mutating=False,
        confirm_required=False,
    ),
    "mail_list_folders": ToolSpec(
        name="mail_list_folders",
        capabilities=frozenset({"read_external"}),
        description=(
            "列出邮箱全部文件夹（只读）：调用 IMAP LIST \"\" \"*\"，"
            "按 IMAP modified UTF-7 解码文件夹名（如网易「已发送」等中文文件夹），"
            "返回 name / raw / delimiter / flags。当用户要找某个文件夹、"
            "或 mail_list / mail_search 需要指定 folder 时使用。"
        ),
        parameters=_object_schema(
            {
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
            },
            [],
        ),
        handler=mail_list_folders,
        mutating=False,
        confirm_required=False,
    ),
    "mail_search": ToolSpec(
        name="mail_search",
        capabilities=frozenset({"read_external"}),
        description=(
            "搜索邮件（只读）：先尝试 IMAP SEARCH CHARSET UTF-8（FROM/SUBJECT/SINCE/TEXT），"
            "服务器报错时自动退回本地 SQLite FTS5（trigram）索引，拉最近 500 封邮件建立索引后本地搜索。"
            "支持关键词 query、发件人 from_addr、主题 subject、起始日期 since（YYYY-MM-DD）"
            "与 folder（默认 INBOX），limit 默认 50、最大 200。返回 source=imap 或 local 及 messages。"
            "当用户要求按关键词/发件人/主题/日期查找邮件时使用。"
        ),
        parameters=_object_schema(
            {
                "query": {
                    "type": "string",
                    "description": "搜索关键词（匹配正文/主题/发件人）；可省略但需至少给出其他条件之一",
                },
                "from_addr": {
                    "type": "string",
                    "description": "可选：发件人过滤（IMAP FROM）",
                },
                "subject": {
                    "type": "string",
                    "description": "可选：主题过滤（IMAP SUBJECT）",
                },
                "since": {
                    "type": "string",
                    "description": "可选：起始日期，YYYY-MM-DD（IMAP SINCE）",
                },
                "folder": {
                    "type": "string",
                    "description": "可选：文件夹名（默认 INBOX）",
                },
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "可选：最多返回多少封，默认 50，最大 200",
                },
            },
            [],
        ),
        handler=mail_search,
        mutating=False,
        confirm_required=False,
        returns_untrusted=True,
    ),
    "mail_triage": ToolSpec(
        name="mail_triage",
        capabilities=frozenset({"read_external"}),
        description=(
            "邮件分拣（只读邮件 + 模型分类）：取未读邮件，把每封正文用 <untrusted> 包裹后交给模型，"
            "分为 reply（要回）/ read（要看）/ ignore（可忽略）三组返回。"
            "模型不可用或超时全部归 read。结果缓存到 events.db（同 uid 24 小时内不重判），"
            "早报会按缓存只列前两类。当用户要求整理收件箱、判断哪些邮件要回时使用。"
        ),
        parameters=_object_schema(
            {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 200,
                    "description": "可选：最多分拣多少封未读邮件，默认 20",
                },
                "account": {
                    "type": "string",
                    "description": "可选：MAIL_ACCOUNTS 中的账号 name；省略时用第一个账号",
                },
            },
            [],
        ),
        handler=mail_triage,
        mutating=False,
        confirm_required=False,
        returns_untrusted=True,
    ),
    "contact_lookup": ToolSpec(
        name="contact_lookup",
        capabilities=frozenset({"read_local"}),
        description=(
            "按名字模糊查询联系人（只读）：从 events.db 的 contacts 表返回候选列表"
            "（name / email / last_contacted / count / sent_count）。"
            "当需要确认联系人邮箱或重名候选人时使用。"
        ),
        parameters=_object_schema(
            {
                "name": {
                    "type": "string",
                    "minLength": 1,
                    "description": "联系人名字（支持模糊匹配）",
                },
            },
            ["name"],
        ),
        handler=contact_lookup,
        mutating=False,
        confirm_required=False,
    ),
    }
