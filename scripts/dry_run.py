"""在临时目录中验证本地工具和记忆，不访问网络或真实 API Key。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


def main() -> int:
    """运行不需要模型的工具干跑，并输出 JSON 结果。"""
    with tempfile.TemporaryDirectory(prefix="personal-agent-dry-run-") as temp_dir:
        project_root = str(Path(__file__).resolve().parents[1])
        if project_root not in sys.path:
            sys.path.insert(0, project_root)

        if not (Path(project_root) / "tools" / "todo_tools.py").is_file():
            print(json.dumps(
                {
                    "ok": False,
                    "message": "本地工具实现尚未合并，当前无法运行干跑。",
                },
                ensure_ascii=False,
                indent=2,
            ))
            return 1

        with patch.dict(
            os.environ,
            {"DATA_DIR": temp_dir, "OPENAI_API_KEY": ""},
        ):
            from tools.summarize import summarize_items
            from tools.todo_tools import add_todo

            results = {
                "data_dir": str(Path(temp_dir)),
                "summary": summarize_items(
                    {"items": ["按时完成接口验收", "补充自动化回归测试"]}
                ),
                "saved_todo": add_todo(
                    {"text": "检查私人助理 Agent 的本地干跑结果"}
                )
            }
            print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
