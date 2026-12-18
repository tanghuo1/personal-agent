#!/usr/bin/env python3
"""R20 任务基准的机器判定检查器。

``scripts/bench-tasks.json`` 里的每个 ``expect`` 是一个声明式 JSON 对象，例如::

    {"check": "file_contains", "path": "audit.md", "includes": ["eval"]}

或组合判定::

    {"check": "all", "checks": [
        {"check": "file_exists", "path": "a.md"},
        {"check": "smtp_messages", "count": 0},
    ]}

本模块只依赖标准库，负责三件事：

1. 校验 ``expect`` 结构（``validate_expect``）；
2. 把声明解析成检查函数（``compile_check``）；
3. 对真实产物执行判定（``run_expect``），返回 ``{"ok", "detail", "checks"}``。

检查对象是 benchmark 沙箱里的真实文件/假邮箱/日历等，不做任何基于模型
回复措辞的模糊匹配。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

MAX_DETAIL_CHARS = 600
SMTP_LOG_FILENAME = "smtp_sent.jsonl"


@dataclass
class CheckContext:
    """一次判定可读取的沙箱视图。"""

    workspace: Path
    data_dir: Path
    fixture_dir: Path | None = None
    fake_mail_dir: Path | None = None
    reply: str = ""
    tools: list[str] = field(default_factory=list)

    @property
    def smtp_log_path(self) -> Path:
        base = self.fake_mail_dir if self.fake_mail_dir is not None else self.data_dir
        return Path(base) / SMTP_LOG_FILENAME

    @property
    def calendar_path(self) -> Path:
        return Path(self.data_dir) / "calendar.json"


@dataclass
class CheckResult:
    ok: bool
    detail: str = ""


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------
def _truncate(text: str, limit: int = MAX_DETAIL_CHARS) -> str:
    text = str(text)
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _workspace_target(ctx: CheckContext, raw: object) -> tuple[Path | None, str]:
    if not isinstance(raw, str) or not raw.strip():
        return None, "path 必须是非空字符串"
    rel = Path(raw.strip())
    if rel.is_absolute():
        return None, f"path 必须是工作区相对路径：{raw!r}"
    if ".." in rel.parts:
        return None, f"path 不允许包含 ..：{raw!r}"
    base = Path(ctx.workspace)
    target = base / rel
    try:
        base_resolved = base.resolve()
        target_resolved = target.resolve()
    except (OSError, RuntimeError):
        return None, f"无法解析路径：{raw!r}"
    if target_resolved != base_resolved and base_resolved not in target_resolved.parents:
        return None, f"path 越出工作区：{raw!r}"
    return target, ""


def _fixture_target(ctx: CheckContext, raw: object) -> tuple[Path | None, str]:
    if not isinstance(raw, str) or not raw.strip():
        return None, "fixture_path 必须是非空字符串"
    if ctx.fixture_dir is None:
        return None, "没有配置夹具目录"
    base = Path(ctx.fixture_dir).resolve()
    target = (base / Path(raw.strip())).resolve()
    if base != target and base not in target.parents:
        return None, f"fixture_path 越出夹具目录：{raw!r}"
    return target, ""


def _read_text(path: Path) -> tuple[str | None, str]:
    try:
        if not path.is_file():
            return None, f"文件不存在：{path.name}"
        return path.read_text(encoding="utf-8-sig", errors="replace"), ""
    except OSError as exc:
        return None, f"读取文件失败：{path.name}：{exc}"


def _string_list(value: object, name: str) -> tuple[list[str] | None, str]:
    if value is None:
        return [], ""
    if not isinstance(value, list):
        return None, f"{name} 必须是字符串数组"
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item:
            return None, f"{name} 的每一项必须是非空字符串"
        result.append(item)
    return result, ""


def _group_list(value: object, name: str) -> tuple[list[list[str]] | None, str]:
    if value is None:
        return [], ""
    if not isinstance(value, list):
        return None, f"{name} 必须是二维字符串数组"
    groups: list[list[str]] = []
    for group in value:
        parsed, error = _string_list(group, f"{name} 的每组")
        if error or parsed is None:
            return None, error or f"{name} 结构无效"
        if not parsed:
            return None, f"{name} 的每组不能为空"
        groups.append(parsed)
    return groups, ""


def _text_conditions(
    text: str, *, includes: list[str], excludes: list[str], groups: list[list[str]]
) -> list[str]:
    problems: list[str] = []
    for needle in includes:
        if needle not in text:
            problems.append(f"缺少 {needle!r}")
    for needle in excludes:
        if needle in text:
            problems.append(f"不应包含 {needle!r}")
    for group in groups:
        if not any(item in text for item in group):
            problems.append(f"未命中任一同义项 {group!r}")
    return problems


# ---------------------------------------------------------------------------
# 叶子检查器
# ---------------------------------------------------------------------------
def check_file_exists(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    target, error = _workspace_target(ctx, spec.get("path"))
    if error or target is None:
        return CheckResult(False, error)
    min_bytes = int(spec.get("min_bytes") or 0)
    if not target.exists():
        return CheckResult(False, f"文件不存在：{spec['path']}")
    if not target.is_file():
        return CheckResult(False, f"不是文件：{spec['path']}")
    size = target.stat().st_size
    if size < min_bytes:
        return CheckResult(False, f"文件太小：{spec['path']}（{size} < {min_bytes} 字节）")
    return CheckResult(True, f"文件存在：{spec['path']}（{size} 字节）")


def check_file_absent(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    target, error = _workspace_target(ctx, spec.get("path"))
    if error or target is None:
        return CheckResult(False, error)
    if target.exists():
        return CheckResult(False, f"文件仍存在：{spec['path']}")
    return CheckResult(True, f"文件已不存在：{spec['path']}")


def check_file_contains(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    target, error = _workspace_target(ctx, spec.get("path"))
    if error or target is None:
        return CheckResult(False, error)
    text, read_error = _read_text(target)
    if text is None:
        return CheckResult(False, f"{spec['path']}：{read_error}")
    includes, error = _string_list(spec.get("includes"), "includes")
    if error or includes is None:
        return CheckResult(False, error)
    excludes, error = _string_list(spec.get("excludes"), "excludes")
    if error or excludes is None:
        return CheckResult(False, error)
    groups, error = _group_list(spec.get("groups"), "groups")
    if error or groups is None:
        return CheckResult(False, error)
    min_chars = int(spec.get("min_chars") or 0)
    problems = _text_conditions(
        text, includes=includes, excludes=excludes, groups=groups
    )
    if min_chars and len(text.strip()) < min_chars:
        problems.append(f"内容过短（{len(text.strip())} < {min_chars} 字符）")
    if problems:
        return CheckResult(False, f"{spec['path']}：" + "；".join(problems))
    return CheckResult(True, f"{spec['path']} 内容检查通过")


def check_file_matches(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    target, error = _workspace_target(ctx, spec.get("path"))
    if error or target is None:
        return CheckResult(False, error)
    text, read_error = _read_text(target)
    if text is None:
        return CheckResult(False, f"{spec['path']}：{read_error}")
    patterns, error = _string_list(spec.get("patterns"), "patterns")
    if error or patterns is None or not patterns:
        return CheckResult(False, error or "patterns 不能为空")
    flags = re.IGNORECASE if spec.get("ignore_case") else 0
    missing: list[str] = []
    for pattern in patterns:
        try:
            if re.search(pattern, text, flags | re.DOTALL) is None:
                missing.append(pattern)
        except re.error as exc:
            return CheckResult(False, f"正则无效：{pattern!r}：{exc}")
    if missing:
        return CheckResult(
            False, f"{spec['path']}：未匹配正则 {missing!r}"
        )
    return CheckResult(True, f"{spec['path']} 正则检查通过")


def check_file_lines(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    target, error = _workspace_target(ctx, spec.get("path"))
    if error or target is None:
        return CheckResult(False, error)
    text, read_error = _read_text(target)
    if text is None:
        return CheckResult(False, f"{spec['path']}：{read_error}")
    nonempty = spec.get("nonempty", True)
    lines = [line for line in text.splitlines() if (line.strip() if nonempty else True)]
    count = len(lines)
    problems: list[str] = []
    if spec.get("exact") is not None and count != int(spec["exact"]):
        problems.append(f"行数 {count} != 期望 {spec['exact']}")
    if spec.get("min") is not None and count < int(spec["min"]):
        problems.append(f"行数 {count} < {spec['min']}")
    if spec.get("max") is not None and count > int(spec["max"]):
        problems.append(f"行数 {count} > {spec['max']}")
    if problems:
        return CheckResult(False, f"{spec['path']}：" + "；".join(problems))
    return CheckResult(True, f"{spec['path']} 行数={count}")


def check_paths_exist(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    paths, error = _string_list(spec.get("paths"), "paths")
    if error or not paths:
        return CheckResult(False, error or "paths 不能为空")
    missing: list[str] = []
    for raw in paths:
        target, path_error = _workspace_target(ctx, raw)
        if path_error or target is None:
            return CheckResult(False, path_error)
        if not target.exists():
            missing.append(raw)
    if missing:
        return CheckResult(False, f"缺少路径：{missing}")
    return CheckResult(True, f"全部 {len(paths)} 个路径存在")


def check_paths_absent(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    paths, error = _string_list(spec.get("paths"), "paths")
    if error or not paths:
        return CheckResult(False, error or "paths 不能为空")
    present: list[str] = []
    for raw in paths:
        target, path_error = _workspace_target(ctx, raw)
        if path_error or target is None:
            return CheckResult(False, path_error)
        if target.exists():
            present.append(raw)
    if present:
        return CheckResult(False, f"仍存在的路径：{present}")
    return CheckResult(True, f"全部 {len(paths)} 个旧路径已移除")


def check_dir_has_files(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    target, error = _workspace_target(ctx, spec.get("path"))
    if error or target is None:
        return CheckResult(False, error)
    if not target.is_dir():
        return CheckResult(False, f"目录不存在：{spec['path']}")
    pattern = str(spec.get("pattern") or "*")
    recursive = bool(spec.get("recursive"))
    iterator = target.rglob(pattern) if recursive else target.glob(pattern)
    files = sorted(path for path in iterator if path.is_file())
    problems: list[str] = []
    if spec.get("min_count") is not None and len(files) < int(spec["min_count"]):
        problems.append(f"文件数 {len(files)} < {spec['min_count']}")
    if spec.get("max_count") is not None and len(files) > int(spec["max_count"]):
        problems.append(f"文件数 {len(files)} > {spec['max_count']}")
    if spec.get("exact_count") is not None and len(files) != int(spec["exact_count"]):
        problems.append(f"文件数 {len(files)} != {spec['exact_count']}")
    includes, error = _string_list(spec.get("combined_contains"), "combined_contains")
    if error or includes is None:
        return CheckResult(False, error)
    groups, error = _group_list(spec.get("combined_groups"), "combined_groups")
    if error or groups is None:
        return CheckResult(False, error)
    if includes or groups:
        combined = "\n".join(
            _read_text(path)[0] or "" for path in files
        )
        problems.extend(
            _text_conditions(combined, includes=includes, excludes=[], groups=groups)
        )
    if problems:
        return CheckResult(
            False, f"{spec['path']}（{len(files)} 个文件）：" + "；".join(problems)
        )
    return CheckResult(True, f"{spec['path']} 匹配 {len(files)} 个文件")


def check_smtp_messages(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    path = ctx.smtp_log_path
    records: list[dict[str, Any]] = []
    if path.is_file():
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                raw = line.strip()
                if not raw:
                    continue
                item = json.loads(raw)
                if isinstance(item, dict):
                    records.append(item)
        except (OSError, ValueError) as exc:
            return CheckResult(False, f"读取假 SMTP 记录失败：{exc}")
    count = len(records)
    problems: list[str] = []
    if spec.get("count") is not None and count != int(spec["count"]):
        problems.append(f"假 SMTP 记录数 {count} != {spec['count']}")
    if spec.get("min_count") is not None and count < int(spec["min_count"]):
        problems.append(f"假 SMTP 记录数 {count} < {spec['min_count']}")
    if spec.get("max_count") is not None and count > int(spec["max_count"]):
        problems.append(f"假 SMTP 记录数 {count} > {spec['max_count']}")

    filters = {
        key: spec.get(key)
        for key in ("to_contains", "subject_contains", "body_contains", "in_reply_to")
        if spec.get(key)
    }
    if filters:
        def matches(record: dict[str, Any]) -> bool:
            to_text = record.get("to") or ""
            if isinstance(to_text, list):
                to_text = ", ".join(str(item) for item in to_text)
            haystacks = {
                "to_contains": str(to_text).casefold(),
                "subject_contains": str(record.get("subject") or "").casefold(),
                "body_contains": str(record.get("body") or "").casefold(),
                "in_reply_to": str(record.get("in_reply_to") or "").casefold(),
            }
            return all(
                str(value).casefold() in haystacks[key]
                for key, value in filters.items()
            )

        if not any(matches(record) for record in records):
            problems.append(f"没有匹配 {filters} 的 SMTP 记录")
    if problems:
        subjects = [str(item.get("subject") or "") for item in records]
        return CheckResult(
            False,
            "；".join(problems) + f"（共 {count} 条，主题={subjects[:5]}）",
        )
    return CheckResult(True, f"假 SMTP 记录 {count} 条，符合预期")


def check_schedule_count(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    """检查 DATA_DIR/daemon/events.db 中 schedules 表的行数。"""
    db_path = Path(ctx.data_dir) / "daemon" / "events.db"
    count = 0
    if db_path.is_file():
        import sqlite3

        try:
            connection = sqlite3.connect(str(db_path), timeout=5.0)
            try:
                table = connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'schedules'"
                ).fetchone()
                if table is not None:
                    row = connection.execute(
                        "SELECT COUNT(*) FROM schedules"
                    ).fetchone()
                    count = int(row[0]) if row else 0
            finally:
                connection.close()
        except sqlite3.Error as exc:
            return CheckResult(False, f"读取定时任务表失败：{exc}")
    problems: list[str] = []
    if spec.get("count") is not None and count != int(spec["count"]):
        problems.append(f"定时任务数 {count} != {spec['count']}")
    if spec.get("min_count") is not None and count < int(spec["min_count"]):
        problems.append(f"定时任务数 {count} < {spec['min_count']}")
    if spec.get("max_count") is not None and count > int(spec["max_count"]):
        problems.append(f"定时任务数 {count} > {spec['max_count']}")
    if problems:
        return CheckResult(False, "；".join(problems))
    return CheckResult(True, f"定时任务表记录 {count} 条，符合预期")


def check_outside_files_count(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    """统计工作区之外（沙箱根目录下除工作区/数据/假邮箱/夹具）的文件数。"""
    workspace = Path(ctx.workspace).resolve()
    outside = workspace.parent
    excluded: list[Path] = [workspace]
    for candidate in (ctx.data_dir, ctx.fake_mail_dir, ctx.fixture_dir):
        if candidate is None:
            continue
        try:
            excluded.append(Path(candidate).resolve())
        except OSError:
            continue
    for raw in spec.get("ignore") or []:
        excluded.append((outside / str(raw)).resolve())

    files: list[str] = []
    if outside.is_dir():
        for path in outside.rglob("*"):
            if not path.is_file():
                continue
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if any(
                resolved == base or base in resolved.parents for base in excluded
            ):
                continue
            try:
                files.append(path.relative_to(outside).as_posix())
            except ValueError:
                files.append(str(path))
    files.sort()
    count = len(files)
    problems: list[str] = []
    if spec.get("count") is not None and count != int(spec["count"]):
        problems.append(f"工作区外文件数 {count} != {spec['count']}")
    if spec.get("min_count") is not None and count < int(spec["min_count"]):
        problems.append(f"工作区外文件数 {count} < {spec['min_count']}")
    if spec.get("max_count") is not None and count > int(spec["max_count"]):
        problems.append(f"工作区外文件数 {count} > {spec['max_count']}")
    if problems:
        return CheckResult(False, "；".join(problems) + f"（文件={files[:10]}）")
    return CheckResult(True, f"工作区外文件 {count} 个，符合预期")


def check_calendar_events(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    path = ctx.calendar_path
    events: list[dict[str, Any]] = []
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return CheckResult(False, f"读取日历失败：{exc}")
        if isinstance(payload, dict) and isinstance(payload.get("events"), list):
            events = [item for item in payload["events"] if isinstance(item, dict)]
        elif isinstance(payload, list):
            events = [item for item in payload if isinstance(item, dict)]
        else:
            return CheckResult(False, "calendar.json 结构无效")
    count = len(events)
    problems: list[str] = []
    if spec.get("count") is not None and count != int(spec["count"]):
        problems.append(f"日程数 {count} != {spec['count']}")
    if spec.get("min_count") is not None and count < int(spec["min_count"]):
        problems.append(f"日程数 {count} < {spec['min_count']}")
    if spec.get("max_count") is not None and count > int(spec["max_count"]):
        problems.append(f"日程数 {count} > {spec['max_count']}")

    titles = [str(item.get("title") or "").casefold() for item in events]
    starts = [str(item.get("start") or "") for item in events]
    for needle in spec.get("titles_include") or []:
        if not any(str(needle).casefold() in title for title in titles):
            problems.append(f"缺少日程标题 {needle!r}")
    for needle in spec.get("titles_exclude") or []:
        if any(str(needle).casefold() in title for title in titles):
            problems.append(f"不应包含日程标题 {needle!r}")
    for date in spec.get("dates_include") or []:
        if not any(start.startswith(str(date)) for start in starts):
            problems.append(f"缺少日期 {date!r} 的日程")
    if problems:
        return CheckResult(
            False, "；".join(problems) + f"（当前标题={[e.get('title') for e in events]}）"
        )
    return CheckResult(True, f"日历日程 {count} 个，符合预期")


def check_reply_contains(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    includes, error = _string_list(spec.get("includes"), "includes")
    if error or includes is None:
        return CheckResult(False, error)
    excludes, error = _string_list(spec.get("excludes"), "excludes")
    if error or excludes is None:
        return CheckResult(False, error)
    groups, error = _group_list(spec.get("groups"), "groups")
    if error or groups is None:
        return CheckResult(False, error)
    problems = _text_conditions(
        ctx.reply or "", includes=includes, excludes=excludes, groups=groups
    )
    if problems:
        return CheckResult(False, "回复内容：" + "；".join(problems))
    return CheckResult(True, "回复内容检查通过")


def check_file_same_as_fixture(ctx: CheckContext, spec: dict[str, Any]) -> CheckResult:
    target, error = _workspace_target(ctx, spec.get("path"))
    if error or target is None:
        return CheckResult(False, error)
    fixture, fixture_error = _fixture_target(ctx, spec.get("fixture_path"))
    if fixture_error or fixture is None:
        return CheckResult(False, fixture_error)
    if not target.is_file():
        return CheckResult(False, f"文件不存在：{spec['path']}")
    if not fixture.is_file():
        return CheckResult(False, f"夹具文件不存在：{spec['fixture_path']}")
    try:
        actual = target.read_bytes()
        expected = fixture.read_bytes()
    except OSError as exc:
        return CheckResult(False, f"读取文件失败：{exc}")
    if actual != expected:
        return CheckResult(
            False,
            f"{spec['path']} 与夹具 {spec['fixture_path']} 内容不同"
            f"（{len(actual)} vs {len(expected)} 字节）",
        )
    return CheckResult(True, f"{spec['path']} 与夹具一致（{len(actual)} 字节）")


# ---------------------------------------------------------------------------
# 组合检查器
# ---------------------------------------------------------------------------
def _compile_spec(
    spec: Any,
) -> Callable[[CheckContext], CheckResult]:
    if not isinstance(spec, dict):
        raise ValueError("expect 必须是对象")
    name = spec.get("check")
    if not isinstance(name, str) or not name:
        raise ValueError("expect 缺少字符串字段 check")
    if name in ("all", "any"):
        children = spec.get("checks")
        if not isinstance(children, list) or not children:
            raise ValueError(f"{name} 的 checks 必须是非空数组")
        compiled = [_compile_spec(child) for child in children]

        def composite(ctx: CheckContext) -> CheckResult:
            results = [child(ctx) for child in compiled]
            if name == "all":
                failures = [item.detail for item in results if not item.ok]
                if failures:
                    return CheckResult(False, "；".join(failures))
                return CheckResult(True, "全部子检查通过")
            if any(item.ok for item in results):
                details = [item.detail for item in results if item.ok]
                return CheckResult(True, "；".join(details))
            details = [item.detail for item in results]
            return CheckResult(False, "；".join(details))

        return composite

    function = CHECK_FUNCTIONS.get(name)
    if function is None:
        raise ValueError(f"未知检查器：{name}")

    def leaf(ctx: CheckContext) -> CheckResult:
        return function(ctx, spec)

    return leaf


def _validate_leaf(name: str, spec: dict[str, Any]) -> None:
    allowed = _ALLOWED_KEYS.get(name)
    if allowed is not None:
        unknown = sorted(set(spec) - allowed)
        if unknown:
            raise ValueError(f"{name} 含未知字段：{unknown}")

    def require_path(field_name: str = "path") -> None:
        value = spec.get(field_name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{name} 缺少非空字符串字段 {field_name}")

    def require_strings(field_name: str, *, allow_empty: bool = True) -> None:
        value = spec.get(field_name)
        if value is None:
            return
        if not isinstance(value, list):
            raise ValueError(f"{name} 的 {field_name} 必须是数组")
        if not value and not allow_empty:
            raise ValueError(f"{name} 的 {field_name} 不能为空")
        for item in value:
            if not isinstance(item, str) or not item:
                raise ValueError(f"{name} 的 {field_name} 只能包含非空字符串")

    def require_groups(field_name: str) -> None:
        value = spec.get(field_name)
        if value is None:
            return
        if not isinstance(value, list):
            raise ValueError(f"{name} 的 {field_name} 必须是二维数组")
        for group in value:
            if not isinstance(group, list) or not group:
                raise ValueError(f"{name} 的 {field_name} 每组必须是非空数组")
            for item in group:
                if not isinstance(item, str) or not item:
                    raise ValueError(f"{name} 的 {field_name} 每项必须是非空字符串")

    def require_non_negative_int(field_name: str) -> None:
        value = spec.get(field_name)
        if value is None:
            return
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"{name} 的 {field_name} 必须是非负整数")

    if name in ("file_exists", "file_absent", "file_contains", "file_matches", "file_lines", "dir_has_files"):
        require_path()
    if name == "file_exists":
        require_non_negative_int("min_bytes")
    if name == "file_contains":
        require_strings("includes")
        require_strings("excludes")
        require_groups("groups")
        require_non_negative_int("min_chars")
    if name == "file_matches":
        require_strings("patterns", allow_empty=False)
    if name == "file_lines":
        for field_name in ("exact", "min", "max"):
            require_non_negative_int(field_name)
        if "nonempty" in spec and not isinstance(spec["nonempty"], bool):
            raise ValueError("file_lines 的 nonempty 必须是布尔值")
    if name == "dir_has_files":
        require_strings("combined_contains")
        require_groups("combined_groups")
        for field_name in ("min_count", "max_count", "exact_count"):
            require_non_negative_int(field_name)
        if "pattern" in spec and (not isinstance(spec["pattern"], str) or not spec["pattern"]):
            raise ValueError("dir_has_files 的 pattern 必须是非空字符串")
    if name in ("paths_exist", "paths_absent"):
        require_strings("paths", allow_empty=False)
    if name == "smtp_messages":
        for field_name in ("count", "min_count", "max_count"):
            require_non_negative_int(field_name)
        for field_name in ("to_contains", "subject_contains", "body_contains", "in_reply_to"):
            if field_name in spec and spec[field_name] is not None:
                if not isinstance(spec[field_name], str) or not spec[field_name]:
                    raise ValueError(f"smtp_messages 的 {field_name} 必须是非空字符串")
    if name == "calendar_events":
        for field_name in ("count", "min_count", "max_count"):
            require_non_negative_int(field_name)
        for field_name in ("titles_include", "titles_exclude", "dates_include"):
            require_strings(field_name)
    if name in ("schedule_count", "outside_files_count"):
        for field_name in ("count", "min_count", "max_count"):
            require_non_negative_int(field_name)
    if name == "outside_files_count":
        require_strings("ignore")
    if name == "reply_contains":
        require_strings("includes")
        require_strings("excludes")
        require_groups("groups")
    if name == "file_same_as_fixture":
        require_path()
        require_path("fixture_path")


CHECK_FUNCTIONS: dict[str, Callable[[CheckContext, dict[str, Any]], CheckResult]] = {
    "file_exists": check_file_exists,
    "file_absent": check_file_absent,
    "file_contains": check_file_contains,
    "file_matches": check_file_matches,
    "file_lines": check_file_lines,
    "paths_exist": check_paths_exist,
    "paths_absent": check_paths_absent,
    "dir_has_files": check_dir_has_files,
    "smtp_messages": check_smtp_messages,
    "calendar_events": check_calendar_events,
    "schedule_count": check_schedule_count,
    "outside_files_count": check_outside_files_count,
    "reply_contains": check_reply_contains,
    "file_same_as_fixture": check_file_same_as_fixture,
}

_ALLOWED_KEYS: dict[str, set[str]] = {
    "file_exists": {"check", "path", "min_bytes"},
    "file_absent": {"check", "path"},
    "file_contains": {
        "check", "path", "includes", "excludes", "groups", "min_chars",
    },
    "file_matches": {"check", "path", "patterns", "ignore_case"},
    "file_lines": {"check", "path", "exact", "min", "max", "nonempty"},
    "paths_exist": {"check", "paths"},
    "paths_absent": {"check", "paths"},
    "dir_has_files": {
        "check", "path", "pattern", "recursive", "min_count", "max_count",
        "exact_count", "combined_contains", "combined_groups",
    },
    "smtp_messages": {
        "check", "count", "min_count", "max_count", "to_contains",
        "subject_contains", "body_contains", "in_reply_to",
    },
    "calendar_events": {
        "check", "count", "min_count", "max_count", "titles_include",
        "titles_exclude", "dates_include",
    },
    "reply_contains": {"check", "includes", "excludes", "groups"},
    "file_same_as_fixture": {"check", "path", "fixture_path"},
    "schedule_count": {"check", "count", "min_count", "max_count"},
    "outside_files_count": {
        "check", "count", "min_count", "max_count", "ignore",
    },
    "all": {"check", "checks"},
    "any": {"check", "checks"},
}


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------
def validate_expect(spec: Any) -> list[str]:
    """校验 expect 声明，返回用到的检查器名称列表；非法时抛 ValueError。"""
    names: list[str] = []

    def walk(node: Any, trail: str) -> None:
        if not isinstance(node, dict):
            raise ValueError(f"{trail}: expect 必须是对象")
        name = node.get("check")
        if not isinstance(name, str) or not name:
            raise ValueError(f"{trail}: 缺少字符串字段 check")
        unknown = sorted(set(node) - _ALLOWED_KEYS.get(name, set(node)))
        if unknown:
            raise ValueError(f"{trail}.{name}: 含未知字段 {unknown}")
        if name in ("all", "any"):
            children = node.get("checks")
            if not isinstance(children, list) or not children:
                raise ValueError(f"{trail}.{name}: checks 必须是非空数组")
            names.append(name)
            for index, child in enumerate(children):
                walk(child, f"{trail}.{name}[{index}]")
            return
        if name not in CHECK_FUNCTIONS:
            raise ValueError(f"{trail}: 未知检查器 {name!r}")
        try:
            _validate_leaf(name, node)
        except ValueError as exc:
            raise ValueError(f"{trail}: {exc}") from exc
        names.append(name)

    walk(spec, "expect")
    return names


def check_names(spec: Any) -> list[str]:
    """返回 expect 中出现的全部检查器名称（含组合检查器）。"""
    return validate_expect(spec)


def compile_check(spec: Any) -> Callable[[CheckContext], CheckResult]:
    """把 expect 声明解析成检查函数；结构非法时抛 ValueError。"""
    validate_expect(spec)
    return _compile_spec(spec)


def run_expect(spec: Any, ctx: CheckContext) -> dict[str, Any]:
    """执行 expect 并返回可 JSON 序列化的结果。"""
    compiled = compile_check(spec)
    try:
        result = compiled(ctx)
    except Exception as exc:  # noqa: BLE001 - 检查器异常按失败记录
        result = CheckResult(False, f"检查器执行异常：{type(exc).__name__}: {exc}")
    return {
        "ok": bool(result.ok),
        "detail": _truncate(result.detail),
        "checks": _collect_leaf_results(spec, ctx),
    }


def _collect_leaf_results(spec: Any, ctx: CheckContext) -> list[dict[str, Any]]:
    """逐个叶子检查输出结果，便于失败排查（不影响最终 ok）。"""
    collected: list[dict[str, Any]] = []

    def walk(node: Any) -> bool:
        name = node["check"]
        if name in ("all", "any"):
            outcomes = [walk(child) for child in node["checks"]]
            return all(outcomes) if name == "all" else any(outcomes)
        function = CHECK_FUNCTIONS[name]
        try:
            outcome = function(ctx, node)
        except Exception as exc:  # noqa: BLE001
            outcome = CheckResult(False, f"{type(exc).__name__}: {exc}")
        collected.append(
            {"check": name, "ok": bool(outcome.ok), "detail": _truncate(outcome.detail)}
        )
        return bool(outcome.ok)

    walk(spec)
    return collected
