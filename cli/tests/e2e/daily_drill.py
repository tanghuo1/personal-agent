#!/usr/bin/env python3
"""离线日检 e2e：21 条场景，一条命令跑完。

完全离线：monkeypatch ``agent.llm.chat``（或 daemon 的 ``run_agent``）返回固定
message/tool_calls，不联网、不需要 API Key、不消耗额度。每个场景使用独立的
临时 DATA_DIR，失败不影响其他场景。

运行（仓库根 D:/私人agent）：
    PYTHONUTF8=1 .venv/Scripts/python.exe cli/tests/e2e/daily_drill.py
"""

from __future__ import annotations

import os
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any, Callable

E2E_DIR = Path(__file__).resolve().parent
if str(E2E_DIR) not in sys.path:
    sys.path.insert(0, str(E2E_DIR))

from daily_drill_scenarios_a import (  # noqa: E402
    scenario_plain_chat,
    scenario_tool_roundtrip,
    scenario_unknown_tool,
    scenario_bad_tool_json,
    scenario_tool_call_limit,
    scenario_workdir_and_absolute_write,
    scenario_auto_dangerous_confirmation,
    scenario_auto_checkpoint,
    scenario_history_append,
    scenario_skill_once,
    scenario_template_conflict,
    scenario_mcp_hang,
    scenario_event_truncated,
)
from daily_drill_scenarios_b import (  # noqa: E402
    scenario_model_failure_pending,
    scenario_budget_pending_progress,
    scenario_empty_reply,
    scenario_plan_mode_blocks_write,
    scenario_checkpoint_once_per_turn,
    scenario_auto_taint_mail_send,
    scenario_auto_taint_schedule_create,
    scenario_find_mail_save_attachment_reply,
)

SCENARIOS: list[tuple[str, Callable[[Path], str]]] = [
    ("plain_chat_history", scenario_plain_chat),
    ("tool_call_roundtrip", scenario_tool_roundtrip),
    ("unknown_tool_fallback", scenario_unknown_tool),
    ("bad_tool_json_fallback", scenario_bad_tool_json),
    ("tool_call_limit", scenario_tool_call_limit),
    ("workdir_and_absolute_write", scenario_workdir_and_absolute_write),
    ("auto_dangerous_confirmation", scenario_auto_dangerous_confirmation),
    ("auto_checkpoint_before_destructive", scenario_auto_checkpoint),
    ("history_append_only", scenario_history_append),
    ("skill_body_once_per_turn", scenario_skill_once),
    ("prompt_builtin_conflict", scenario_template_conflict),
    ("mcp_hang_degrades_only_that_server", scenario_mcp_hang),
    ("event_subscription_truncated", scenario_event_truncated),
    ("model_failure_pending_resume", scenario_model_failure_pending),
    ("budget_pending_progress", scenario_budget_pending_progress),
    ("empty_reply_status", scenario_empty_reply),
    ("plan_mode_blocks_write", scenario_plan_mode_blocks_write),
    ("auto_checkpoint_once_per_turn", scenario_checkpoint_once_per_turn),
    ("auto_taint_mail_send_confirmation", scenario_auto_taint_mail_send),
    ("auto_taint_schedule_create_confirmation", scenario_auto_taint_schedule_create),
    ("mail_attachment_save_and_reply", scenario_find_mail_save_attachment_reply),
]


def main() -> int:
    os.environ["OPENAI_API_KEY"] = ""
    os.environ.setdefault("AGENT_WORKSPACE", "")
    os.environ.setdefault("MCP_ENABLED", "0")
    if len(SCENARIOS) != 21:
        print(f"场景数量错误：{len(SCENARIOS)} != 21")
        return 1

    failures = 0
    with tempfile.TemporaryDirectory(prefix="agent-daily-drill-") as temp_root:
        root = Path(temp_root)
        for index, (name, scenario) in enumerate(SCENARIOS, start=1):
            scenario_root = root / f"{index:02d}-{name}"
            scenario_root.mkdir(parents=True, exist_ok=True)
            try:
                detail = scenario(scenario_root)
            except Exception as exc:  # noqa: BLE001 - 单场景失败不污染其他场景
                failures += 1
                print(f"[FAIL] {index:02d} {name}: {type(exc).__name__}: {exc}")
                traceback.print_exc(limit=3)
            else:
                print(f"[PASS] {index:02d} {name} — {detail}")
    passed = len(SCENARIOS) - failures
    print(f"通过 {passed}/{len(SCENARIOS)} 失败 {failures}")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
