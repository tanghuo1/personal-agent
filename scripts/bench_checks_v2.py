"""bench v2 专用检查器：定时任务表行数、工作区外文件数。

从 bench_checks.py 拆出，保持 F9 的 800 行文件上限。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from bench_checks import CheckContext, CheckResult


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
