#!/usr/bin/env python3
"""Task benchmark runner for the personal-agent daemon.

Reads a task list, sends every prompt to the local daemon over its WebSocket
protocol, and writes a comparable JSON report.  A single task failure (timeout,
daemon error, connection error) is recorded and the run continues with the
next task.

Only the standard library and ``websockets`` are used; this script does not
import the agent/daemon packages.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_TASKS = REPO_ROOT / "scripts" / "bench-tasks.json"
EXAMPLE_TASKS = REPO_ROOT / "scripts" / "bench-tasks.example.json"
DEFAULT_DATA_DIR = REPO_ROOT / "cli" / "data"
# M16：每次跑分结果追加到这里，并与上一次比较成功率。
DEFAULT_HISTORY = REPO_ROOT / "bench" / "history.csv"
HISTORY_FIELDS = (
    "timestamp",
    "ok",
    "total",
    "success_rate",
    "failed",
    "avg_duration_seconds",
    "needs_manual_continue",
    "timeouts",
    "tasks_file",
    "permission",
    "report_path",
)
HISTORY_REGRESSION_THRESHOLD = 0.10
PROTOCOL_VERSION = 1
DEFAULT_TIMEOUT = 300.0
DEFAULT_PERMISSION = "auto"
MAX_MESSAGE_BYTES = 16 * 1024 * 1024

STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_TIMEOUT = "timeout"
STATUS_REJECTED = "rejected"
STATUS_CONNECTION_ERROR = "connection_error"


class BenchError(RuntimeError):
    """A configuration/input problem that stops the run before/while connecting."""


# ---------------------------------------------------------------------------
# Task-file parsing
# ---------------------------------------------------------------------------
def _non_empty_string(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def validate_tasks(payload: object) -> list[dict[str, Any]]:
    """Validate a parsed task document and return normalized task dicts.

    Raises:
        BenchError: with every detected problem, joined by newlines.
    """
    if not isinstance(payload, dict):
        raise BenchError("任务文件顶层必须是 JSON 对象")
    raw_tasks = payload.get("tasks")
    if not isinstance(raw_tasks, list):
        raise BenchError("任务文件缺少 tasks 数组")
    if not raw_tasks:
        raise BenchError("tasks 不能为空")

    tasks: list[dict[str, Any]] = []
    errors: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_tasks, start=1):
        label = f"tasks[{index}]"
        if not isinstance(raw, dict):
            errors.append(f"{label}: 必须是 JSON 对象")
            continue
        task_id = _non_empty_string(raw.get("id"))
        category = _non_empty_string(raw.get("category"))
        prompt = _non_empty_string(raw.get("prompt"))
        expect = raw.get("expect")
        if task_id is None:
            errors.append(f"{label}: id 必须是非空字符串")
        elif task_id in seen:
            errors.append(f"{label}: id 重复：{task_id}")
        else:
            seen.add(task_id)
        if category is None:
            errors.append(f"{label}: category 必须是非空字符串")
        if prompt is None:
            errors.append(f"{label}: prompt 必须是非空字符串")
        if expect is not None and not isinstance(expect, str):
            errors.append(f"{label}: expect 必须是字符串")
        if task_id and category and prompt:
            tasks.append(
                {
                    "id": task_id,
                    "category": category,
                    "prompt": prompt,
                    "expect": expect.strip() if isinstance(expect, str) else "",
                }
            )
    if errors:
        raise BenchError("\n".join(errors))
    return tasks


def load_tasks(path: Path) -> list[dict[str, Any]]:
    """Read and validate a task file."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BenchError(f"任务文件不存在：{path}") from exc
    except (OSError, UnicodeError) as exc:
        raise BenchError(f"读取任务文件失败：{path}：{exc}") from exc
    except json.JSONDecodeError as exc:
        raise BenchError(f"任务文件不是合法 JSON：{path}：{exc}") from exc
    return validate_tasks(payload)


def resolve_tasks_path(raw: str) -> tuple[Path, bool]:
    """Return ``(path, used_example)``; fall back to ``<name>.example.json``."""
    path = Path(raw).expanduser()
    if path.is_file():
        return path, False
    example = path.with_name(f"{path.stem}.example{path.suffix}")
    if example.is_file():
        return example, True
    raise BenchError(
        f"任务文件不存在：{path}；也没有找到示例文件 {example}"
    )


# ---------------------------------------------------------------------------
# Daemon connection resolution
# ---------------------------------------------------------------------------
def resolve_connection(
    *,
    port: int | None,
    token: str | None,
    data_dir: str | None,
) -> tuple[int, str]:
    """Resolve ``(port, token)`` from flags or ``<data-dir>/daemon/`` files."""
    base = Path(
        data_dir
        or os.environ.get("DATA_DIR")
        or str(DEFAULT_DATA_DIR)
    ).expanduser()
    daemon_dir = base / "daemon"

    resolved_port = port
    if resolved_port is None:
        try:
            resolved_port = int((daemon_dir / "port").read_text(encoding="utf-8").strip())
        except FileNotFoundError as exc:
            raise BenchError(
                f"缺少端口：请传 --port，或确保 {daemon_dir / 'port'} 存在"
            ) from exc
        except (OSError, UnicodeError, ValueError) as exc:
            raise BenchError(f"读取端口失败：{daemon_dir / 'port'}：{exc}") from exc

    resolved_token = token
    if resolved_token is None:
        try:
            resolved_token = (daemon_dir / "token").read_text(encoding="utf-8").strip()
        except FileNotFoundError as exc:
            raise BenchError(
                f"缺少 token：请传 --token，或确保 {daemon_dir / 'token'} 存在"
            ) from exc
        except (OSError, UnicodeError) as exc:
            raise BenchError(f"读取 token 失败：{daemon_dir / 'token'}：{exc}") from exc
    if not resolved_token:
        raise BenchError("token 为空；请传 --token 或检查 daemon/token")
    if not (1 <= int(resolved_port) <= 65535):
        raise BenchError(f"端口不合法：{resolved_port}")
    return int(resolved_port), resolved_token


# ---------------------------------------------------------------------------
# One task over WebSocket
# ---------------------------------------------------------------------------
def _session_id(task_id: str, stamp: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_-]", "-", task_id)[:40].strip("-") or "task"
    return f"bench-{safe}-{stamp}"[:64]


def _send_json(socket: Any, message: dict[str, Any]) -> None:
    socket.send(json.dumps(message, ensure_ascii=False))


def _abort_turn(socket: Any, request_id: str, session_id: str) -> None:
    """Best-effort abort so a timed-out turn does not keep running daemon-side."""
    try:
        _send_json(
            socket,
            {"type": "abort", "requestId": request_id, "sessionId": session_id},
        )
    except Exception:  # noqa: BLE001 - abort is best effort during teardown
        pass


def _deny_approval(socket: Any, message: dict[str, Any]) -> bool:
    approval_id = message.get("id")
    if not isinstance(approval_id, str) or not approval_id:
        data = message.get("data")
        approval_id = data.get("id") if isinstance(data, dict) else None
    if not isinstance(approval_id, str) or not approval_id:
        return False
    _send_json(
        socket,
        {"type": "approval.respond", "id": approval_id, "decision": "deny"},
    )
    return True


def _new_result(task: dict[str, Any], session_id: str) -> dict[str, Any]:
    return {
        "id": task["id"],
        "category": task["category"],
        "prompt": task["prompt"],
        "expect": task.get("expect", ""),
        "session_id": session_id,
        "status": STATUS_ERROR,
        "duration_seconds": 0.0,
        "tool_calls": 0,
        "tools": [],
        "assistant_chars": 0,
        "empty_reply": False,
        "paused_budget": False,
        "approvals_denied": 0,
        "error": None,
    }


def run_task(
    task: dict[str, Any],
    *,
    port: int,
    token: str,
    timeout: float,
    permission: str,
    stamp: str,
) -> dict[str, Any]:
    """Run one task on a fresh WebSocket connection/session.

    Never raises for task-level failures: timeout, daemon error and connection
    errors are recorded in the returned result so the caller can continue.
    """
    session_id = _session_id(task["id"], stamp)
    result = _new_result(task, session_id)
    request_id = f"bench-{uuid.uuid4().hex}"
    streamed_chars = 0
    daemon_status: str | None = None
    turn_end_data: dict[str, Any] = {}
    turn_reply: str | None = None
    error_text: str | None = None
    deadline = time.monotonic() + max(0.0, float(timeout))
    started = time.monotonic()
    prompt_sent = False
    socket: Any = None

    try:
        from websockets.sync.client import connect

        with connect(
            f"ws://127.0.0.1:{port}/ws",
            open_timeout=min(10.0, max(1.0, timeout)),
            close_timeout=2,
            max_size=MAX_MESSAGE_BYTES,
        ) as socket:
            _send_json(
                socket,
                {
                    "type": "hello",
                    "protocol": PROTOCOL_VERSION,
                    "token": token,
                    "client": "task-bench",
                },
            )
            # Consume the welcome before starting the turn.
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    result["status"] = STATUS_TIMEOUT
                    result["error"] = "等待 welcome 超时"
                    result["duration_seconds"] = round(time.monotonic() - started, 3)
                    return result
                message = json.loads(socket.recv(timeout=remaining))
                kind = message.get("type")
                if kind == "welcome":
                    break
                if kind == "error":
                    raise BenchError(
                        f"daemon 拒绝连接：{message.get('code')}: {message.get('message')}"
                    )

            _send_json(
                socket,
                {
                    "type": "prompt",
                    "requestId": request_id,
                    "sessionId": session_id,
                    "text": task["prompt"],
                    "mode": "normal",
                    "permission": permission,
                },
            )
            prompt_sent = True

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    result["status"] = STATUS_TIMEOUT
                    result["error"] = f"超过 {timeout:g}s 未收到 turn.end"
                    if prompt_sent:
                        _abort_turn(socket, request_id, session_id)
                    break
                try:
                    message = json.loads(socket.recv(timeout=remaining))
                except TimeoutError:
                    result["status"] = STATUS_TIMEOUT
                    result["error"] = f"超过 {timeout:g}s 未收到 turn.end"
                    if prompt_sent:
                        _abort_turn(socket, request_id, session_id)
                    break

                kind = message.get("type")
                if kind == "approval.request":
                    if _deny_approval(socket, message):
                        result["approvals_denied"] += 1
                    continue
                if kind == "error":
                    error_text = str(message.get("message") or message.get("code") or "daemon error")
                    # A connection-level rejection will not produce turn.end.
                    if message.get("code") in {"bad_token", "bad_message", "unsupported_protocol"}:
                        result["status"] = STATUS_REJECTED
                        result["error"] = error_text
                        break
                    continue
                if kind == "receipt":
                    if (
                        message.get("requestId") == request_id
                        and message.get("status") == "rejected"
                    ):
                        result["status"] = STATUS_REJECTED
                        result["error"] = str(message.get("message") or "prompt rejected")
                        break
                    continue
                if kind != "event":
                    continue

                name = message.get("name")
                event_session = message.get("sessionId")
                if event_session is not None and event_session != session_id:
                    continue
                data = message.get("data")
                data = data if isinstance(data, dict) else {}

                if name == "approval.request":
                    if _deny_approval(socket, message):
                        result["approvals_denied"] += 1
                elif name == "tool.start":
                    tool_name = data.get("name")
                    result["tool_calls"] += 1
                    if isinstance(tool_name, str) and tool_name:
                        result["tools"].append(tool_name)
                elif name == "assistant.delta":
                    text = data.get("text")
                    if isinstance(text, str):
                        streamed_chars += len(text)
                elif name == "assistant.done":
                    text = data.get("text")
                    if isinstance(text, str):
                        turn_reply = text
                elif name == "error":
                    error_text = str(data.get("message") or "daemon event error")
                elif name == "turn.end":
                    turn_end_data = data
                    daemon_status = str(data.get("status") or STATUS_ERROR)
                    reply = data.get("reply")
                    if isinstance(reply, str):
                        turn_reply = reply
                    break

            if daemon_status is not None:
                result["status"] = STATUS_OK if daemon_status == "done" else daemon_status
                result["empty_reply"] = daemon_status == "empty_reply"
                result["paused_budget"] = daemon_status == "paused_budget"
                if daemon_status not in {"done", "empty_reply", "paused_budget"}:
                    result["error"] = str(
                        turn_end_data.get("message") or error_text or daemon_status
                    )
            elif result["status"] == STATUS_ERROR:
                result["status"] = STATUS_CONNECTION_ERROR
                result["error"] = error_text or "连接在 turn.end 前关闭"
    except BenchError as exc:
        result["status"] = STATUS_REJECTED
        result["error"] = str(exc)
    except TimeoutError:
        result["status"] = STATUS_TIMEOUT
        result["error"] = f"超过 {timeout:g}s 未完成"
        if prompt_sent and socket is not None:
            _abort_turn(socket, request_id, session_id)
    except Exception as exc:  # noqa: BLE001 - a failed task must not stop the run
        result["status"] = STATUS_CONNECTION_ERROR
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        result["duration_seconds"] = round(time.monotonic() - started, 3)
        if turn_reply is not None:
            result["assistant_chars"] = len(turn_reply)
        else:
            result["assistant_chars"] = streamed_chars
    return result


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
def summarize(results: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per-task results into the report summary."""
    items = list(results)
    total = len(items)
    ok = sum(1 for item in items if item.get("status") == STATUS_OK)
    durations = [float(item.get("duration_seconds") or 0.0) for item in items]
    return {
        "total": total,
        "ok": ok,
        "failed": total - ok,
        "success_rate": round(ok / total, 4) if total else 0.0,
        "avg_duration_seconds": round(sum(durations) / total, 3) if total else 0.0,
        "needs_manual_continue": sum(
            1 for item in items if item.get("paused_budget") is True
        ),
        "timeouts": sum(1 for item in items if item.get("status") == STATUS_TIMEOUT),
    }


def console_line(result: dict[str, Any]) -> str:
    """One-line progress line, e.g. ``T01 ok 42s tools=6``."""
    duration = float(result.get("duration_seconds") or 0.0)
    return (
        f"{result.get('id', '?')} {result.get('status', STATUS_ERROR)} "
        f"{duration:.0f}s tools={int(result.get('tool_calls') or 0)}"
    )


def build_report(
    results: list[dict[str, Any]],
    *,
    tasks_file: Path,
    port: int,
    permission: str,
    timeout: float,
    generated_at: str,
) -> dict[str, Any]:
    """Assemble the JSON report written to ``bench-report-<stamp>.json``."""
    return {
        "generated_at": generated_at,
        "tasks_file": str(tasks_file),
        "daemon": {"url": f"ws://127.0.0.1:{port}/ws"},
        "permission": permission,
        "timeout_seconds": timeout,
        "summary": summarize(results),
        "tasks": results,
    }


def write_report(report: dict[str, Any], directory: Path, stamp: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"bench-report-{stamp}.json"
    path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# M16：历史成功率与回归检测
# ---------------------------------------------------------------------------
def read_last_history_row(path: Path) -> dict[str, str] | None:
    """读取历史 CSV 的最后一行；文件缺失/为空/损坏时返回 None。"""
    history_path = Path(path)
    try:
        if not history_path.is_file() or history_path.stat().st_size == 0:
            return None
        with history_path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = [row for row in csv.DictReader(handle) if any((v or "").strip() for v in row.values())]
    except (OSError, UnicodeError, csv.Error):
        return None
    return rows[-1] if rows else None


def detect_regression(
    previous_rate: float | str | None,
    current_rate: float | str,
    *,
    threshold: float = HISTORY_REGRESSION_THRESHOLD,
) -> bool:
    """成功率相对上次下降超过 ``threshold``（默认 10%）时返回 True。"""
    if previous_rate is None:
        return False
    try:
        previous = float(previous_rate)
        current = float(current_rate)
    except (TypeError, ValueError):
        return False
    if previous <= 0:
        return False
    drop = previous - current
    return drop > 0 and drop > previous * threshold


def append_history_row(
    report: dict[str, Any],
    history_path: Path,
    report_path: Path | str | None = None,
) -> dict[str, Any]:
    """把本次报告摘要追加到 ``bench/history.csv``（不存在时写表头）。"""
    summary = report.get("summary") or {}
    row = {
        "timestamp": report.get("generated_at") or time.strftime("%Y-%m-%dT%H:%M:%S"),
        "ok": summary.get("ok", 0),
        "total": summary.get("total", 0),
        "success_rate": f"{float(summary.get('success_rate') or 0.0):.4f}",
        "failed": summary.get("failed", 0),
        "avg_duration_seconds": summary.get("avg_duration_seconds", 0.0),
        "needs_manual_continue": summary.get("needs_manual_continue", 0),
        "timeouts": summary.get("timeouts", 0),
        "tasks_file": report.get("tasks_file", ""),
        "permission": report.get("permission", ""),
        "report_path": str(report_path) if report_path is not None else "",
    }
    path = Path(history_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_header = not path.is_file() or path.stat().st_size == 0
    with path.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(HISTORY_FIELDS))
        if needs_header:
            writer.writeheader()
        writer.writerow({key: row.get(key, "") for key in HISTORY_FIELDS})
    return row


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="向本地 daemon 逐条发送任务并生成可对比的跑分报告",
    )
    parser.add_argument(
        "--tasks",
        default=str(DEFAULT_TASKS),
        help="任务清单路径（默认 scripts/bench-tasks.json；缺失时回退到 .example）",
    )
    parser.add_argument("--port", type=int, default=None, help="daemon 端口；省略时读 <data-dir>/daemon/port")
    parser.add_argument("--token", default=None, help="daemon token；省略时读 <data-dir>/daemon/token")
    parser.add_argument(
        "--data-dir",
        default=None,
        help="数据目录（默认 $DATA_DIR 或 cli/data/），用于读取 daemon/port 与 daemon/token",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"单条任务超时秒数（默认 {DEFAULT_TIMEOUT:g}）",
    )
    parser.add_argument(
        "--permission",
        choices=("auto", "ask", "readonly", "plan"),
        default=DEFAULT_PERMISSION,
        help=f"发送给 daemon 的权限模式（默认 {DEFAULT_PERMISSION}）",
    )
    parser.add_argument(
        "--report-dir",
        default=".",
        help="报告输出目录（默认当前目录）",
    )
    parser.add_argument(
        "--history",
        default=str(DEFAULT_HISTORY),
        help=(
            "历史结果 CSV 路径（默认 bench/history.csv）；每次跑分追加一行，"
            "成功率相对上次下降超过 10% 时非零退出"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只校验任务文件格式，不连接 daemon",
    )
    return parser


def _print_dry_run(tasks: list[dict[str, Any]], path: Path, used_example: bool) -> None:
    suffix = "（示例文件）" if used_example else ""
    print(f"OK {len(tasks)} tasks  {path}{suffix}")
    for task in tasks:
        print(f"  {task['id']} {task['category']}: {task['prompt']}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        tasks_path, used_example = resolve_tasks_path(args.tasks)
    except BenchError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if used_example:
        print(
            f"提示：任务文件 {args.tasks} 不存在，改用示例文件 {tasks_path}",
            file=sys.stderr,
        )

    try:
        tasks = load_tasks(tasks_path)
    except BenchError as exc:
        print(f"任务文件校验失败：{exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        _print_dry_run(tasks, tasks_path, used_example)
        return 0

    if args.timeout <= 0:
        print("错误：--timeout 必须大于 0", file=sys.stderr)
        return 2

    try:
        port, token = resolve_connection(
            port=args.port,
            token=args.token,
            data_dir=args.data_dir,
        )
    except BenchError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    stamp = time.strftime("%Y%m%d-%H%M%S")
    session_stamp = time.strftime("%Y%m%d%H%M%S")
    results: list[dict[str, Any]] = []
    for task in tasks:
        result = run_task(
            task,
            port=port,
            token=token,
            timeout=args.timeout,
            permission=args.permission,
            stamp=session_stamp,
        )
        results.append(result)
        print(console_line(result), flush=True)

    report = build_report(
        results,
        tasks_file=tasks_path,
        port=port,
        permission=args.permission,
        timeout=args.timeout,
        generated_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
    )
    report_path = write_report(report, Path(args.report_dir), stamp)
    summary = report["summary"]
    print(
        f"summary ok={summary['ok']}/{summary['total']} "
        f"success_rate={summary['success_rate']:.2%} "
        f"avg={summary['avg_duration_seconds']:.1f}s "
        f"manual_continue={summary['needs_manual_continue']} "
        f"timeouts={summary['timeouts']}",
        flush=True,
    )
    print(f"report: {report_path}", flush=True)

    history_path = Path(args.history)
    previous = read_last_history_row(history_path)
    previous_rate = previous.get("success_rate") if previous else None
    append_history_row(report, history_path, report_path)
    print(f"history: {history_path}", flush=True)
    regressed = detect_regression(previous_rate, summary["success_rate"])
    if regressed:
        print(
            f"regression: success_rate {float(previous_rate):.2%} -> "
            f"{summary['success_rate']:.2%}（下降超过 "
            f"{HISTORY_REGRESSION_THRESHOLD:.0%}）",
            file=sys.stderr,
            flush=True,
        )
    return 0 if summary["failed"] == 0 and not regressed else 1


if __name__ == "__main__":
    raise SystemExit(main())
