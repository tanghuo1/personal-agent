"""Local synthetic offline capability cases.

Runs only repository test suites against temporary fixtures. No real model,
search, MCP, websites, accounts, or user files are touched. The JSON result is
a local proxy matrix, not a user-task success rate.
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "cli"
PY = sys.executable
NODE = "node"

CASES = [
    {
        "id": "A04/A12",
        "group": "project-repair",
        "name": "create/readback + synthetic project diagnose/patch/retest",
        "cwd": CLI,
        "command": [PY, "-m", "unittest", "tests.test_b12_project_flow", "-q"],
    },
    {
        "id": "A05",
        "group": "recovery/retry",
        "name": "partial-success/unknown side-effect retry guard",
        "cwd": ROOT,
        "command": [
            NODE,
            "desktop/web/node_modules/vitest/vitest.mjs",
            "run",
            "--config",
            "review/b00/vitest.b00.config.ts",
        ],
    },
    {
        "id": "A06",
        "group": "approval/MCP",
        "name": "fake MCP write approval gate",
        "cwd": CLI,
        "command": [PY, "-m", "unittest", "tests.test_b01_mcp_approval", "-q"],
    },
    {
        "id": "A07",
        "group": "recovery/continuity",
        "name": "daemon restart backoff policy",
        "cwd": ROOT,
        "command": [NODE, "--test", "desktop/app/test/daemon-restart-policy.test.mjs"],
    },
    {
        "id": "A08",
        "group": "recovery/continuity",
        "name": "checkpoint/idempotency consistency",
        "cwd": CLI,
        "command": [
            PY,
            "-m",
            "unittest",
            "tests.test_daemon_checkpoints",
            "tests.test_b07_idempotency",
            "-q",
        ],
    },
    {
        "id": "A09",
        "group": "tools/download",
        "name": "shell timeout and nonzero exit semantics",
        "cwd": CLI,
        "command": [PY, "-m", "unittest", "tests.test_b03_shell_failures", "-q"],
    },
    {
        "id": "A11",
        "group": "web",
        "name": "browser exact-origin/redirect/subresource/injection policy",
        "cwd": CLI,
        "command": [PY, "-m", "unittest", "tests.test_browser_origin_policy", "-q"],
    },
    {
        "id": "SEC-1",
        "group": "files/documents",
        "name": "patch rollback/containment and attachment decompression/TOCTOU",
        "cwd": CLI,
        "command": [
            PY,
            "-m",
            "unittest",
            "tests.test_patch_tool",
            "tests.test_attachment_tool",
            "-q",
        ],
    },
    {
        "id": "SEC-2",
        "group": "files/documents",
        "name": "OOXML ZIP/XML/path safety",
        "cwd": CLI,
        "command": [PY, "-m", "unittest", "tests.test_ooxml_tool", "-q"],
    },
]


def run_case(case: dict) -> dict:
    started = time.time()
    completed = subprocess.run(
        [str(part) for part in case["command"]],
        cwd=case["cwd"],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    duration = round(time.time() - started, 3)
    output = (completed.stdout + completed.stderr).strip().splitlines()
    return {
        **case,
        "cwd": str(case["cwd"]),
        "command": [str(part) for part in case["command"]],
        "exit": completed.returncode,
        "status": "pass" if completed.returncode == 0 else "fail",
        "duration": duration,
        "tail": output[-12:],
    }


def main() -> int:
    results = [run_case(case) for case in CASES]
    report = {
        "scope": "local synthetic only; real model/search/MCP/user success not measured",
        "cases": results,
        "passed": sum(1 for item in results if item["status"] == "pass"),
        "total": len(results),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
