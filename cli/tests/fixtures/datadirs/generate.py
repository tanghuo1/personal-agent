#!/usr/bin/env python3
"""重新生成版本升级链的 DATA_DIR 夹具（C3）。

只是 ``scripts/make_datadir_fixture.py`` 的薄包装：脚本本体与 B6 共用，
这里依次为升级链涉及的旧版本生成夹具：

- ``desktop-v0.1.16``（CLI 0.1.13）→ ``0.1.13/``
- ``desktop-v0.1.19``（CLI 0.1.16）→ ``0.1.16/``
- ``desktop-v0.1.25``（CLI 0.1.22）→ ``0.1.22/``
- ``desktop-v0.1.28``（CLI 0.1.25）→ ``0.1.25/``（含一条旧版 pending mail_send 行）
- ``desktop-v0.1.31``（CLI 0.1.28）→ ``0.1.28/``（含一条 pending calendar_add 行）
- ``desktop-v0.1.35``（CLI 0.1.31）→ ``0.1.35/``（含一条 version 3 的 pending mail_send 行）

用法（任意目录）::

    .venv/Scripts/python.exe cli/tests/fixtures/datadirs/generate.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

FIXTURE_ROOT = Path(__file__).resolve().parent
REPO_ROOT = FIXTURE_ROOT.parents[3]
SCRIPT = REPO_ROOT / "scripts" / "make_datadir_fixture.py"

TARGETS = (
    ("desktop-v0.1.16", "0.1.13"),
    ("desktop-v0.1.19", "0.1.16"),
    ("desktop-v0.1.25", "0.1.22"),
    ("desktop-v0.1.28", "0.1.25"),
    ("desktop-v0.1.31", "0.1.28"),
)


def main() -> int:
    targets = list(TARGETS) + [
        ("desktop-v0.1.35", "0.1.35", True),
    ]
    for entry in targets:
        tag, version = entry[0], entry[1]
        extra = ["--parked-mail"] if len(entry) > 2 and entry[2] else []
        subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--tag",
                tag,
                "--version",
                version,
                "--out",
                str(FIXTURE_ROOT / version),
                *extra,
            ],
            cwd=str(REPO_ROOT),
            check=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
