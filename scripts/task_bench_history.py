"""task_bench.py 的历史成功率记录与回归检测（从主脚本拆出）。"""

from __future__ import annotations

import csv
import os
import time
from pathlib import Path
from typing import Any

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
    "model",
)
HISTORY_REGRESSION_THRESHOLD = 0.10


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
        "model": report.get("model")
        or os.environ.get("AGENT_MODEL")
        or os.environ.get("DEFAULT_MODEL")
        or "",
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

