"""task_bench.py 的任务文件校验与 daemon 连接参数解析（从主脚本拆出）。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import bench_checks  # noqa: E402

DEFAULT_DATA_DIR = Path(__file__).resolve().parents[1] / "cli" / "data"


class BenchError(RuntimeError):
    """A configuration/input problem that stops the run before/while connecting."""


# ---------------------------------------------------------------------------
# Task-file parsing
# ---------------------------------------------------------------------------
def _non_empty_string(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _positive_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and float(value) > 0
    )


def validate_tasks(payload: object) -> list[dict[str, Any]]:
    """Validate a parsed task document and return normalized task dicts.

    ``expect`` 支持两种形态：
    - 字符串：旧版文字说明（仅做展示，不启用机器判定）；
    - 对象：R20 机器判定声明（见 :mod:`bench_checks`）。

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
        normalized_expect: Any = ""
        if isinstance(expect, str):
            normalized_expect = expect.strip()
        elif isinstance(expect, dict):
            try:
                bench_checks.validate_expect(expect)
            except ValueError as exc:
                errors.append(f"{label}: expect 判定无效：{exc}")
            normalized_expect = expect
        elif expect is not None:
            errors.append(f"{label}: expect 必须是字符串或机器判定对象")

        fixtures = raw.get("fixtures")
        if fixtures is not None and not isinstance(fixtures, str):
            errors.append(f"{label}: fixtures 必须是字符串")
        elif isinstance(fixtures, str) and not fixtures.strip():
            errors.append(f"{label}: fixtures 不能为空字符串")
        elif isinstance(expect, dict) and not fixtures:
            errors.append(f"{label}: 机器判定任务缺少 fixtures")
        normalized_fixtures = fixtures.strip() if isinstance(fixtures, str) and fixtures.strip() else None

        optional_fields: dict[str, Any] = {}
        for field_name in ("max_tool_calls", "max_tool_rounds", "task_tool_budget"):
            value = raw.get(field_name)
            if value is None:
                optional_fields[field_name] = None
                continue
            if not _positive_int(value):
                errors.append(f"{label}: {field_name} 必须是正整数")
                continue
            optional_fields[field_name] = int(value)
        timeout = raw.get("timeout")
        if timeout is None:
            optional_fields["timeout"] = None
        elif not _positive_number(timeout):
            errors.append(f"{label}: timeout 必须是正数")
            optional_fields["timeout"] = None
        else:
            optional_fields["timeout"] = float(timeout)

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
        if task_id and category and prompt:
            tasks.append(
                {
                    "id": task_id,
                    "category": category,
                    "prompt": prompt,
                    "expect": normalized_expect,
                    "fixtures": normalized_fixtures,
                    **optional_fields,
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

