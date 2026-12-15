#!/usr/bin/env python3
"""M16：从日志里收集失败/超预算/用户中断的会话，脱敏后导出 bench 题目草稿。

只用标准库 + 仓库内 ``agent.logging_setup.redact_text``（与 S6 的
``RedactFilter`` 共用同一套脱敏规则）。草稿写到 ``bench/candidates/``，
**绝不自动写入正式题库**（``scripts/bench-tasks.json`` / ``bench-tasks.json``）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_ROOT = REPO_ROOT / "cli"
if str(CLI_ROOT) not in sys.path:
    sys.path.insert(0, str(CLI_ROOT))

from agent.logging_setup import redact_text  # noqa: E402

DEFAULT_OUT_DIR = REPO_ROOT / "bench" / "candidates"
DEFAULT_DATA_DIR = CLI_ROOT / "data"
DEFAULT_MAX_CANDIDATES = 50

REASON_FAILURE = "failure"
REASON_BUDGET = "budget_exceeded"
REASON_INTERRUPTED = "user_interrupted"

_SESSION_RE = re.compile(r"(?<![A-Za-z0-9_])(?:session_id|sessionId|session)\s*[=:]\s*([A-Za-z0-9_-]+)")
_TURN_RE = re.compile(r"(?<![A-Za-z0-9_])(?:turn_id|turnId|turn)\s*[=:]\s*([A-Za-z0-9_-]+)")
_PROMPT_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:prompt|user_prompt|user_input|user_message|message_text|query|input)\s*[=:]\s*"
    r"(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|\S+)"
)
_CN_PROMPT_RE = re.compile(r"(?:用户输入|用户消息|用户提问)\s*[:：]\s*(.+)$")
_ERROR_CODE_RE = re.compile(r"(?<![A-Za-z0-9_])(?:error_code|code)\s*[=:]\s*([A-Za-z0-9_.-]+)")
_TIMESTAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")


def _decode_prompt_token(token: str) -> str:
    token = token.strip()
    if not token:
        return ""
    if token.startswith('"') and token.endswith('"'):
        try:
            decoded = json.loads(token)
            if isinstance(decoded, str):
                return decoded
        except (TypeError, ValueError):
            pass
        return token[1:-1]
    if token.startswith("'") and token.endswith("'"):
        return token[1:-1].replace("\\'", "'")
    return token


def classify_line(text: str) -> tuple[str | None, str]:
    """把一条日志/状态字符串归类为失败/超预算/用户中断；否则返回 ``(None, "")``。"""
    line = str(text or "")
    lowered = line.lower()
    if not line.strip():
        return None, ""
    # 超预算：daemon 预算暂停 / paused_budget / budget_exhausted / 中文描述
    if (
        ("daemon turn" in lowered and "budget" in lowered and "paused" in lowered)
        or "paused_budget" in lowered
        or "budget_exhausted" in lowered
        or "over_budget" in lowered
        or "budget_exceeded" in lowered
        or "tool budget" in lowered and ("paused" in lowered or "exhausted" in lowered)
        or "超预算" in line
        or "预算耗尽" in line
    ):
        return REASON_BUDGET, "budget_exhausted"
    # 用户中断/取消
    if (
        ("daemon turn" in lowered and any(word in lowered for word in ("aborted", "abort", "cancelled", "canceled", "interrupted")))
        or "aborted by user" in lowered
        or "user_interrupted" in lowered
        or "用户中断" in line
        or "用户取消" in line
        or "status=aborted" in lowered
        or "status=interrupted" in lowered
        or "status=cancelled" in lowered
        or "status=canceled" in lowered
    ):
        return REASON_INTERRUPTED, "aborted"
    # 失败：异常 / 模型层失败 / empty_reply
    if (
        "daemon turn failed" in lowered
        or "daemon turn ended with empty reply" in lowered
        or ("turn" in lowered and any(marker in lowered for marker in ("status=error", "status=failed", "status=failure", "status=empty_reply")))
        or "status=失败" in line
        or "回合失败" in line
        or "轮次失败" in line
        or "会话失败" in line
    ):
        return REASON_FAILURE, "turn_failed"
    return None, ""


def _classify_status_value(value: Any) -> tuple[str | None, str]:
    text = str(value or "").strip().lower()
    if not text:
        return None, ""
    if text in {
        "paused_budget",
        "budget_exhausted",
        "over_budget",
        "budget_exceeded",
        "over_budget_exceeded",
        "budget",
    }:
        return REASON_BUDGET, "budget_exhausted"
    if text in {
        "aborted",
        "abort",
        "cancelled",
        "canceled",
        "interrupted",
        "user_interrupted",
        "user_aborted",
    }:
        return REASON_INTERRUPTED, "aborted"
    if text in {
        "error",
        "failed",
        "failure",
        "empty_reply",
        "timeout",
        "over_budget",
        "崩溃",
        "失败",
    }:
        return REASON_FAILURE, text
    if text in {"超预算", "预算耗尽"}:
        return REASON_BUDGET, "budget_exhausted"
    if text in {"用户中断", "用户取消", "中断"}:
        return REASON_INTERRUPTED, "aborted"
    return classify_line(text)


def _extract_text_fields(line: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    match = _SESSION_RE.search(line)
    if match:
        fields["session_id"] = match.group(1)
    match = _TURN_RE.search(line)
    if match:
        fields["turn_id"] = match.group(1)
    match = _PROMPT_RE.search(line)
    if match:
        fields["prompt"] = _decode_prompt_token(match.group(1))
    else:
        cn_match = _CN_PROMPT_RE.search(line)
        if cn_match:
            fields["prompt"] = cn_match.group(1).strip()
    match = _ERROR_CODE_RE.search(line)
    if match:
        fields["error_code"] = match.group(1)
    match = _TIMESTAMP_RE.match(line)
    if match:
        fields["timestamp"] = match.group(1).replace("T", " ")
    return fields


def _parse_json_line(line: str) -> dict[str, Any] | None:
    stripped = line.strip()
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_log_text(text: str, source_name: str = "") -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """解析一份日志文本，返回 ``(events, prompt_candidates)``。

    events 是识别出的终态事件（尚未脱敏/去重）；
    prompt_candidates 是日志里出现的 prompt 行（用于后续关联缺失 prompt 的事件）。
    """
    events: list[dict[str, Any]] = []
    prompts: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            continue
        parsed = _parse_json_line(line)
        if parsed is not None:
            session_id = str(
                parsed.get("session_id")
                or parsed.get("sessionId")
                or parsed.get("session")
                or ""
            ).strip()
            turn_id = str(
                parsed.get("turn_id")
                or parsed.get("turnId")
                or parsed.get("turn")
                or ""
            ).strip()
            prompt_value = None
            for key in ("prompt", "user_prompt", "user_input", "user_message", "text", "content", "query"):
                if isinstance(parsed.get(key), str) and parsed.get(key).strip():
                    prompt_value = parsed[key]
                    break
            timestamp = str(parsed.get("timestamp") or parsed.get("time") or "").strip()
            if prompt_value and (session_id or turn_id):
                prompts.append(
                    {
                        "session_id": session_id,
                        "turn_id": turn_id,
                        "prompt": prompt_value,
                    }
                )
            status_value = (
                parsed.get("status")
                or parsed.get("outcome")
                or parsed.get("state")
                or parsed.get("result")
            )
            reason, error_code = _classify_status_value(status_value)
            if reason is None:
                # 有些结构化日志把原因放在 event/reason 字段，或整行是状态文本。
                candidate_text = " ".join(
                    str(parsed.get(key) or "")
                    for key in ("event", "reason", "message")
                )
                reason, error_code = classify_line(candidate_text)
            if reason is not None and (session_id or turn_id):
                error_code = str(
                    parsed.get("error_code")
                    or parsed.get("code")
                    or error_code
                    or ""
                )
                events.append(
                    {
                        "session_id": session_id,
                        "turn_id": turn_id,
                        "reason": reason,
                        "error_code": error_code,
                        "timestamp": timestamp,
                        "prompt": prompt_value or "",
                        "source": source_name,
                        "line_no": line_no,
                        "line": line[:400],
                    }
                )
            continue

        fields = _extract_text_fields(line)
        session_id = fields.get("session_id", "")
        turn_id = fields.get("turn_id", "")
        if fields.get("prompt") and (session_id or turn_id):
            prompts.append(
                {
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "prompt": fields["prompt"],
                }
            )
        reason, error_code = classify_line(line)
        if reason is not None and (session_id or turn_id):
            events.append(
                {
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "reason": reason,
                    "error_code": fields.get("error_code") or error_code,
                    "timestamp": fields.get("timestamp", ""),
                    "prompt": fields.get("prompt", ""),
                    "source": source_name,
                    "line_no": line_no,
                    "line": line[:400],
                }
            )
    return events, prompts


def _load_turns_db_prompts(data_dir: Path | None) -> dict[tuple[str, str], str]:
    """可选兜底：从 daemon 的 events.db turns 表读取 prompt（只读）。"""
    result: dict[tuple[str, str], str] = {}
    if data_dir is None:
        return result
    db_path = Path(data_dir) / "daemon" / "events.db"
    if not db_path.is_file():
        return result
    connection = None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=2.0)
        rows = connection.execute(
            "SELECT id, session_id, prompt FROM turns WHERE prompt IS NOT NULL AND prompt <> ''"
        ).fetchall()
        for turn_id, session_id, prompt in rows:
            if not isinstance(prompt, str) or not prompt.strip():
                continue
            result[(str(session_id or ""), str(turn_id or ""))] = prompt
            result[(str(session_id or ""), "")] = prompt
    except Exception:  # noqa: BLE001 - 兜底数据源不可用时静默跳过
        return {}
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:  # noqa: BLE001
                pass
    return result


def _load_session_history_prompts(data_dir: Path | None) -> dict[str, str]:
    """可选兜底：从 DATA_DIR/sessions/<session>/history.json 找最后一条用户消息。"""
    result: dict[str, str] = {}
    if data_dir is None:
        return result
    sessions_root = Path(data_dir) / "sessions"
    if not sessions_root.is_dir():
        return result
    for directory in sessions_root.iterdir():
        if not directory.is_dir():
            continue
        history_file = directory / "history.json"
        if not history_file.is_file():
            continue
        try:
            text = history_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        entries: list[Any] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                entries.append(value)
        if not entries:
            try:
                loaded = json.loads(text)
                entries = loaded if isinstance(loaded, list) else []
            except ValueError:
                entries = []
        for entry in reversed(entries):
            if (
                isinstance(entry, dict)
                and entry.get("role") == "user"
                and isinstance(entry.get("content"), str)
                and entry["content"].strip()
            ):
                result[directory.name] = entry["content"]
                break
    return result


def _draft_id(session_id: str, turn_id: str, reason: str, index: int) -> str:
    seed = f"{session_id}|{turn_id}|{reason}|{index}".encode("utf-8", errors="replace")
    digest = hashlib.sha1(seed).hexdigest()[:10]
    return f"H-{digest}"


def harvest(
    log_sources: Iterable[tuple[str, str]],
    *,
    out_dir: Path | str = DEFAULT_OUT_DIR,
    data_dir: Path | str | None = DEFAULT_DATA_DIR,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
    dry_run: bool = False,
) -> dict[str, Any]:
    """从日志文本收集草稿并写入 ``out_dir``（不触碰正式题库）。"""
    all_events: list[dict[str, Any]] = []
    prompt_by_turn: dict[tuple[str, str], str] = {}
    latest_by_session: dict[str, str] = {}
    for name, text in log_sources:
        events, prompts = parse_log_text(text, name)
        all_events.extend(events)
        for item in prompts:
            prompt = item.get("prompt", "")
            session_id = item.get("session_id", "")
            turn_id = item.get("turn_id", "")
            if not prompt:
                continue
            if session_id or turn_id:
                prompt_by_turn[(session_id, turn_id)] = prompt
            if session_id:
                latest_by_session[session_id] = prompt

    data_path = Path(data_dir) if data_dir is not None else None
    db_prompts = _load_turns_db_prompts(data_path)
    history_prompts = _load_session_history_prompts(data_path)

    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for event in all_events:
        key = (event.get("session_id", ""), event.get("turn_id", ""), event.get("reason", ""))
        if key in seen:
            continue
        seen.add(key)
        deduped.append(event)
        if len(deduped) >= max(1, int(max_candidates)):
            break

    out_path = Path(out_dir)
    files: list[str] = []
    drafts: list[dict[str, Any]] = []
    skipped_no_prompt = 0
    for index, event in enumerate(deduped):
        session_id = event.get("session_id", "")
        turn_id = event.get("turn_id", "")
        prompt = (
            event.get("prompt")
            or prompt_by_turn.get((session_id, turn_id))
            or prompt_by_turn.get((session_id, ""))
            or latest_by_session.get(session_id)
            or db_prompts.get((session_id, turn_id))
            or db_prompts.get((session_id, ""))
            or history_prompts.get(session_id)
            or ""
        ).strip()
        if not prompt:
            skipped_no_prompt += 1
            continue
        reason = event.get("reason", REASON_FAILURE)
        draft_id = _draft_id(session_id, turn_id, reason, index)
        draft = {
            "id": draft_id,
            "category": "regression",
            "prompt": redact_text(prompt),
            "expect": "",
            "draft": True,
            "review_required": True,
            "source": {
                "session_id": redact_text(session_id),
                "turn_id": redact_text(turn_id),
                "reason": reason,
                "error_code": redact_text(str(event.get("error_code") or "")),
                "timestamp": redact_text(str(event.get("timestamp") or "")),
                "log_file": redact_text(str(event.get("source") or "")),
                "line_no": event.get("line_no", 0),
                "line_excerpt": redact_text(str(event.get("line") or "")),
            },
            "note": "自动收集的回归题草稿，需人工确认后才能加入正式题库",
        }
        drafts.append(draft)
        if not dry_run:
            out_path.mkdir(parents=True, exist_ok=True)
            suffix = f"-{index}" if index else ""
            target = out_path / f"candidate-{draft_id}{suffix}.json"
            target.write_text(
                json.dumps(draft, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            files.append(str(target))
    return {
        "events": len(all_events),
        "unique_events": len(deduped),
        "exported": len(drafts),
        "skipped_no_prompt": skipped_no_prompt,
        "files": files,
        "drafts": drafts,
    }


def default_log_paths(data_dir: Path) -> list[Path]:
    paths: list[Path] = []
    for base in ("agent.log", "daemon.log"):
        candidate = data_dir / base
        if candidate.is_file():
            paths.append(candidate)
        for index in range(1, 6):
            rotated = data_dir / f"{base}.{index}"
            if rotated.is_file():
                paths.append(rotated)
    return paths


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="从日志收集失败/超预算/用户中断的会话，脱敏后导出 bench 题目草稿"
    )
    parser.add_argument(
        "--log",
        "--logs",
        action="append",
        default=None,
        help="日志文件路径，可重复；省略时读取 <data-dir>/agent.log 与 daemon.log（含轮转备份）",
    )
    parser.add_argument(
        "--out",
        "--output",
        dest="out",
        default=str(DEFAULT_OUT_DIR),
        help="草稿输出目录（默认 bench/candidates/；不会修改正式题库）",
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("DATA_DIR") or str(DEFAULT_DATA_DIR),
        help="数据目录（默认 $DATA_DIR 或 cli/data/），用于可选兜底读取会话历史/turns 表",
    )
    parser.add_argument(
        "--max",
        type=int,
        default=DEFAULT_MAX_CANDIDATES,
        help=f"最多导出多少条草稿（默认 {DEFAULT_MAX_CANDIDATES}）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只扫描并统计，不写草稿文件",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    data_dir = Path(args.data_dir).expanduser()
    if args.log:
        log_paths = [Path(item).expanduser() for item in args.log]
    else:
        log_paths = default_log_paths(data_dir)
    if not log_paths:
        print("错误：没有找到日志文件；请用 --log 指定", file=sys.stderr)
        return 2

    sources: list[tuple[str, str]] = []
    for path in log_paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"错误：读取日志失败：{path}：{exc}", file=sys.stderr)
            return 2
        sources.append((str(path), text))

    result = harvest(
        sources,
        out_dir=Path(args.out).expanduser(),
        data_dir=data_dir,
        max_candidates=args.max,
        dry_run=bool(args.dry_run),
    )
    print(
        f"harvest: events={result['events']} unique={result['unique_events']} "
        f"exported={result['exported']} skipped_no_prompt={result['skipped_no_prompt']} "
        f"out={args.out}"
    )
    for path in result["files"]:
        print(f"draft: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
