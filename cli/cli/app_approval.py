"""CLI 终端审批：ask 模式下的确认提示与读取（从 app 拆出）。"""

from __future__ import annotations

import os
import sys
import threading
from typing import Any

from agent.logging_setup import get_logger, redact_text

logger = get_logger("cli")


# ask 模式下的终端审批：只认用户在当前终端的真实输入。
# 非 TTY、EOF、Ctrl+C、超时或任何读取异常一律按拒绝处理，绝不自动放行。
APPROVAL_ALLOW_WORDS = frozenset({"y", "yes", "是", "同意", "允许", "ok", "allow"})
APPROVAL_TIMEOUT_ENV = "PERSONAL_AGENT_APPROVAL_TIMEOUT"


def _approval_timeout() -> float:
    """读取可选的终端审批超时秒数；未配置或非法时返回 0（一直等待）。"""
    raw = os.environ.get(APPROVAL_TIMEOUT_ENV, "").strip()
    if not raw:
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    return value if value > 0 else 0.0


def _approval_target(params: dict[str, Any]) -> str:
    """从工具参数里提取给用户看的审批目标（路径/命令/任务描述）。"""
    for key in ("path", "command", "task", "query", "url"):
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _terminal_approval_preview(
    name: str, params: dict[str, Any], denial: dict[str, Any]
) -> dict[str, Any] | None:
    """取审批预览：apply_patch 必须现算并登记绑定，其他工具用上层附带的。"""
    if name == "apply_patch" and isinstance(params, dict):
        try:
            from tools import patch_tool

            return patch_tool.approval_preview(params)
        except Exception:  # noqa: BLE001 - 预览失败不能阻断终端审批
            logger.warning("生成 apply_patch 终端预览失败", exc_info=True)
            return None
    if name in ("browser_click", "browser_fill") and isinstance(params, dict):
        try:
            from tools import browser_tool

            return browser_tool.approval_preview(name, params)
        except Exception:  # noqa: BLE001 - 预览失败不能阻断终端审批
            logger.warning("生成浏览器操作终端预览失败", exc_info=True)
            return None
    if isinstance(params, dict):
        try:
            from tools import approval_previews

            preview = approval_previews.build_approval_preview(name, params)
            if isinstance(preview, dict):
                return preview
        except Exception:  # noqa: BLE001 - 预览失败不能阻断终端审批
            logger.warning("生成 %s 终端预览失败", name, exc_info=True)
    if isinstance(denial, dict):
        supplied = denial.get("preview")
        if isinstance(supplied, dict):
            return supplied
    return None


def _print_calendar_conflicts(preview: dict[str, Any]) -> None:
    """C2：打印日程冲突提示（标题已由预览打码）。"""
    conflicts = preview.get("conflicts")
    conflicts = conflicts if isinstance(conflicts, dict) else {}
    events = conflicts.get("events")
    events = events if isinstance(events, list) else []
    count = conflicts.get("count")
    if isinstance(count, bool) or not isinstance(count, int):
        count = len(events)
    if count <= 0:
        if conflicts.get("truncated"):
            note = conflicts.get("note")
            if isinstance(note, str) and note.strip():
                print(f"  {note.strip()}")
        return
    print(f"与 {count} 个日程时间重叠")
    note = conflicts.get("note")
    if isinstance(note, str) and note.strip():
        print(f"  {note.strip()}")
    for item in events:
        if not isinstance(item, dict):
            continue
        start = str(item.get("start") or "")
        if item.get("allDay"):
            start = f"{start}（全天）"
        print(f"  {item.get('title') or ''}（{start} - {item.get('end') or ''}）")


def _print_persist_warning(preview: dict[str, Any]) -> None:
    """命中 persist 时打印醒目说明（与界面文案一致）。"""
    if preview.get("persist"):
        from tools.approval_previews import PERSIST_WARNING

        print(f"注意：{PERSIST_WARNING}")


def _print_approval_preview(preview: dict[str, Any]) -> None:
    """在终端打印规范化审批预览：C1 工具字段、补丁或浏览器操作字段。"""
    kind = preview.get("kind")
    if kind == "write_file":
        print("写入文件预览（未写入）：")
        print(f"路径：{preview.get('path') or ''}")
        action = (
            "覆盖已有文件"
            if preview.get("exists") or preview.get("action") == "overwrite"
            else "新建文件"
        )
        print(f"操作：{action}")
        print(f"大小：{preview.get('bytes', 0)} 字节")
        lines = preview.get("lines")
        if isinstance(lines, list):
            suffix = "，已截断" if preview.get("truncated") else ""
            print(f"内容（前 40 行{suffix}）：")
            for line in lines:
                print(f"  {line}")
        _print_persist_warning(preview)
        return
    if kind == "edit_file":
        print("编辑文件预览（未写入）：")
        print(
            f"文件：{preview.get('path') or ''}  "
            f"+{preview.get('additions', 0)} -{preview.get('deletions', 0)}"
        )
        rows = preview.get("diffRows")
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                row_kind = row.get("kind")
                sign = "+" if row_kind == "add" else "-" if row_kind == "remove" else " "
                print(f"{sign}{row.get('text') or ''}")
        _print_persist_warning(preview)
        return
    if kind == "mail_send":
        print("发送邮件预览（未发送）：")
        if preview.get("account") is not None:
            print(f"账户：{preview.get('account') or ''}")
        reply_uid = preview.get("replyToUid")
        if isinstance(reply_uid, int) and not isinstance(reply_uid, bool):
            account_text = str(preview.get("account") or "")
            print(f"回复：{account_text}/uid {reply_uid}")
        if preview.get("replyFrom"):
            print(f"原信发件人：{preview.get('replyFrom')}")
        if preview.get("replySubject"):
            print(f"原信主题：{preview.get('replySubject')}")
        recipients = preview.get("recipients")
        if isinstance(recipients, list):
            parts: list[str] = []
            for item in recipients:
                if not isinstance(item, dict):
                    continue
                address = str(item.get("address") or "")
                if not address:
                    continue
                resolved_from = str(item.get("resolvedFrom") or "")
                label = f"{resolved_from} → {address}" if resolved_from else address
                if item.get("firstTime"):
                    label += "（首次发送）"
                parts.append(label)
            print("收件人：" + ("、".join(parts) if parts else "无"))
        print(f"主题：{preview.get('subject') or ''}")
        if "body" in preview:
            print("纯文本正文（全文）：")
            print(str(preview.get("body") or ""))
        else:
            suffix = "，已截断" if preview.get("bodyTruncated") else ""
            print(f"纯文本正文（前 300 字{suffix}）：")
            print(str(preview.get("bodyPreview") or ""))
        if "htmlText" in preview:
            html_suffix = "，已截断" if preview.get("htmlTruncated") else ""
            print(f"HTML 正文（转为文字{html_suffix}）：")
            print(str(preview.get("htmlText") or ""))
            links = preview.get("htmlLinks")
            if isinstance(links, list) and links:
                print("HTML 链接：" + "、".join(str(item) for item in links))
            else:
                print("HTML 链接：无")
            hidden = preview.get("htmlHidden")
            if isinstance(hidden, str):
                hidden_suffix = "（已截断）" if preview.get("htmlHiddenTruncated") else ""
                print("HTML 隐藏文字" + hidden_suffix + "：" + (hidden if hidden else "无"))
            resources = preview.get("htmlResources")
            if isinstance(resources, list):
                resource_parts: list[str] = []
                for item in resources:
                    if not isinstance(item, dict):
                        continue
                    url = str(item.get("url") or "")
                    if not url:
                        continue
                    kind = str(item.get("kind") or "其他")
                    resource_parts.append(f"{kind}：{url}")
                print(
                    "链接与资源地址："
                    + ("、".join(resource_parts) if resource_parts else "无")
                )
            if preview.get("htmlOnly") is True:
                print("只有 HTML 正文")
            if isinstance(preview.get("htmlMatchesBody"), bool):
                print(
                    "HTML 与纯文本："
                    + ("一致" if preview.get("htmlMatchesBody") else "不一致")
                )
            if preview.get("htmlAnalysisIncomplete") is True:
                reason = str(preview.get("htmlIncompleteReason") or "")
                print("HTML 分析未完成" + (f"：{reason}" if reason else ""))
            elif preview.get("htmlMatchesBody") is False and preview.get("htmlMismatchReason"):
                print(f"不一致原因：{preview['htmlMismatchReason']}")
        attachments = preview.get("attachments")
        if isinstance(attachments, list) and attachments:
            print("附件：" + "、".join(str(item) for item in attachments))
        else:
            print("附件：无")
        _print_persist_warning(preview)
        return
    if kind == "run_shell":
        print("命令预览：")
        print(str(preview.get("command") or ""))
        print(f"工作目录：{preview.get('cwd') or ''}")
        _print_persist_warning(preview)
        return
    if kind == "schedule_create":
        print("定时任务预览（未创建）：")
        description = preview.get("cronDescription") or preview.get("cron") or ""
        print(f"执行时间：{description}")
        if preview.get("name"):
            print(f"名称：{preview.get('name')}")
        print("要执行的提示词：")
        print(str(preview.get("prompt") or ""))
        _print_persist_warning(preview)
        return
    if kind == "mail_save_attachment":
        print("附件保存预览（未保存）：")
        print(f"目标路径：{preview.get('path') or ''}")
        if preview.get("renamed"):
            print(
                f"是否改名：是（{preview.get('filename') or ''} → "
                f"{preview.get('savedName') or ''}）"
            )
        else:
            print(f"是否改名：否（{preview.get('filename') or ''}）")
        _print_persist_warning(preview)
        return
    if kind == "calendar_add":
        print("添加日程预览（未创建）：")
        print(f"标题：{preview.get('title') or ''}")
        if preview.get("allDay"):
            print(f"开始：{preview.get('start') or ''}（全天）")
        else:
            print(f"开始：{preview.get('start') or ''}")
        print(f"结束：{preview.get('end') or ''}")
        if preview.get("location"):
            print(f"地点：{preview.get('location')}")
        if preview.get("note"):
            print(f"备注：{preview.get('note')}")
        if preview.get("rrule"):
            print(f"重复规则：{preview.get('rrule')}")
        _print_calendar_conflicts(preview)
        _print_persist_warning(preview)
        return
    if kind == "calendar_accept_invite":
        print("接受日历邀请预览（未写入日历）：")
        if preview.get("error"):
            print(str(preview.get("error")))
            return
        source = preview.get("source")
        source = source if isinstance(source, dict) else {}
        print(
            "来源邮件："
            f"账户 {source.get('account') or ''}，"
            f"uid {source.get('uid') if source.get('uid') is not None else ''}，"
            f"发件人 {source.get('from') or ''}，"
            f"主题 {source.get('subject') or ''}"
        )
        events = preview.get("events")
        events = events if isinstance(events, list) else []
        print(f"日程（{len(events)} 个）：")
        for index, item in enumerate(events, 1):
            if not isinstance(item, dict):
                continue
            print(f"  [{index}] 标题：{item.get('title') or ''}")
            start = str(item.get("start") or "")
            if item.get("allDay"):
                start = f"{start}（全天）"
            print(f"      开始：{start}")
            print(f"      结束：{item.get('end') or ''}")
            if item.get("location"):
                print(f"      地点：{item.get('location')}")
            if item.get("organizer"):
                print(f"      组织者：{item.get('organizer')}")
            if item.get("rrule"):
                print(f"      重复规则：{item.get('rrule')}")
            if item.get("note"):
                print(f"      备注：{item.get('note')}")
        _print_calendar_conflicts(preview)
        _print_persist_warning(preview)
        return
    if kind == "browser_act":
        print("浏览器操作审批预览：")
        print(f"页面 URL：{preview.get('url') or '（未知）'}")
        if preview.get("selector"):
            print(f"目标选择器：{preview.get('selector')}")
        if preview.get("elementText"):
            print(f"目标元素文本：{preview.get('elementText')}")
        if "value" in preview:
            print(f"要填的值：{preview.get('value')}")
        return
    files = preview.get("files")
    if isinstance(files, list) and files:
        print("补丁审批预览（未写入）：")
        for item in files:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            additions = item.get("additions", 0)
            deletions = item.get("deletions", 0)
            print(f"文件：{path}  +{additions} -{deletions}")
            before = item.get("beforeSha256")
            after = item.get("afterSha256")
            if isinstance(before, str):
                print(f"  before sha256: {before}")
            if isinstance(after, str):
                print(f"  after  sha256: {after}")
    diff = preview.get("diff")
    if isinstance(diff, str) and diff:
        print("diff:")
        print(diff.rstrip("\n"))
    if preview.get("diffTruncated"):
        print("（diff 已截断，仅显示前部分）")


def _print_approval_fallback(name: str, params: dict[str, Any]) -> None:
    """预览不可用时打印有界回退信息，并明确说明已拒绝、不写文件。"""
    info: dict[str, Any] = {}
    try:
        from tools import patch_tool

        info = patch_tool.approval_fallback(params)
    except Exception:  # noqa: BLE001 - 回退信息失败也必须保持拒绝
        logger.warning("生成审批回退信息失败", exc_info=True)
    print("")
    print(f"需要确认：{name}")
    print("预览不可用，已拒绝")
    digest = info.get("patchSha256")
    if isinstance(digest, str) and digest:
        print(f"补丁 sha256：{digest}")
    size = info.get("patchBytes")
    if isinstance(size, int):
        print(f"补丁长度：{size} 字节")
    paths = info.get("paths")
    if isinstance(paths, list) and paths:
        safe_paths = [str(item) for item in paths[:8]]
        print("涉及路径：" + "、".join(safe_paths))
    print("未生成可核对预览，无法安全审批；未执行任何写入。")


def _terminal_approval_handler(
    name: str, params: dict[str, Any], denial: dict[str, Any]
) -> str | dict[str, Any]:
    """在终端向用户展示工具调用并读取 y/n 决定。

    参数：name 为工具名，params 为模型给的参数，denial 为权限闸门的拒绝结果。
    返回：``deny``；允许时返回 ``allow_once``，若预览带一次性审批令牌则返回
    ``{"decision": "allow_once", "approvalToken": ...}`` 交给内核写入受信审批
    上下文（令牌不打印、不进入模型参数）。没有可交互终端时返回 ``deny``。
    """
    stream = getattr(sys, "stdin", None)
    try:
        interactive = bool(stream is not None and stream.isatty())
    except Exception:  # noqa: BLE001 - 判定失败按非交互处理
        interactive = False
    if not interactive:
        logger.warning("无交互终端，工具审批按拒绝处理：%s", name)
        return "deny"

    target = _approval_target(params if isinstance(params, dict) else {})
    preview = _terminal_approval_preview(
        name,
        params if isinstance(params, dict) else {},
        denial if isinstance(denial, dict) else {},
    )
    if name == "apply_patch" and preview is None:
        _print_approval_fallback(
            name, params if isinstance(params, dict) else {}
        )
        return "deny"
    approval_token = (
        preview.get("approvalToken") if isinstance(preview, dict) else None
    )
    token_handed_back = False
    try:
        print("")
        print(f"需要确认：{name}")
        if preview is not None:
            _print_approval_preview(preview)
        elif target:
            print(f"目标：{redact_text(target)}")
        print("允许本次操作？[y/N] ", end="", flush=True)

        timeout = _approval_timeout()
        answer: str | None = None
        if timeout <= 0:
            try:
                answer = input()
            except (EOFError, KeyboardInterrupt):
                answer = None
            except Exception as exc:  # noqa: BLE001 - 读取失败按拒绝处理
                logger.warning("读取工具审批输入失败：%s", exc)
                answer = None
        else:
            box: dict[str, str | None] = {"value": None}

            def _read() -> None:
                try:
                    box["value"] = input()
                except Exception:  # noqa: BLE001 - 后台读取失败按拒绝处理
                    box["value"] = None

            reader = threading.Thread(target=_read, daemon=True)
            reader.start()
            reader.join(timeout)
            if reader.is_alive():
                logger.warning("工具审批超时，按拒绝处理：%s", name)
                print("")
                return "deny"
            answer = box.get("value")

        if answer is not None and answer.strip().lower() in APPROVAL_ALLOW_WORDS:
            if isinstance(approval_token, str) and approval_token:
                # 令牌只回传给内核的受信审批上下文；不打印、不进模型参数。
                token_handed_back = True
                return {
                    "decision": "allow_once",
                    "approvalToken": approval_token,
                }
            return "allow_once"
        return "deny"
    finally:
        # A8：拒绝/超时/异常时令牌不交回内核，立即丢弃一次性绑定。
        if (
            isinstance(approval_token, str)
            and approval_token
            and not token_handed_back
        ):
            try:
                from tools import registry

                registry.release_approval_token(name, approval_token)
            except Exception:  # noqa: BLE001 - 清理失败不影响主流程
                logger.warning(
                    "释放审批令牌绑定失败 name=%s", name, exc_info=True
                )

