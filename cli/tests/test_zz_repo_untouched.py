"""S7：测试和脚本不准写仓库目录。

放在字母序最后（``test_zz_`` 前缀），这样它跑的时候其它测试都已经写过文件了。
断言 ``cli/data/`` 下没有「本次测试进程启动之后被修改」的文件——
如果有，说明某个测试没把 DATA_DIR 指到临时目录。

``DATA_DIR`` 由 ``scripts/test_summary.py`` 或 CI 在进入测试前设置；
直接 ``unittest discover`` 时本模块的 ``setUpModule`` 也会兜底设一次。
"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_DATA = REPO_ROOT / "cli" / "data"

# 进程启动时间：所有测试文件里最早被 import 的时刻近似为此
_PROCESS_START = time.time()
# 在 setUpModule 兜底之前记录：CI 里必须由工作流自己设好 DATA_DIR
_DATA_DIR_AT_IMPORT = os.environ.get("DATA_DIR")


def setUpModule() -> None:
    # 兜底：没设 DATA_DIR 时指到临时目录，避免本模块自己也写仓库
    if not os.environ.get("DATA_DIR"):
        os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="pa-zz-data-")


class RepoUntouchedTests(unittest.TestCase):
    def test_cli_data_has_no_files_modified_since_start(self) -> None:
        if not CLI_DATA.exists():
            self.skipTest("cli/data 不存在，无需检查")
        offenders = []
        for path in CLI_DATA.rglob("*"):
            if not path.is_file():
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime >= _PROCESS_START:
                offenders.append(f"{path.relative_to(REPO_ROOT)} (mtime={mtime:.0f})")
        self.assertEqual(
            offenders,
            [],
            "以下文件在本次测试期间被写入 cli/data/，"
            "说明对应测试没有隔离 DATA_DIR：\n  " + "\n  ".join(offenders),
        )

    def test_ci_sets_data_dir_outside_repo(self) -> None:
        if os.environ.get("CI", "").lower() != "true":
            self.skipTest("仅 CI 环境检查（本地不跑）")
        raw = _DATA_DIR_AT_IMPORT
        self.assertTrue(raw, "CI 中 DATA_DIR 未在进入测试前设置")
        data_dir = Path(raw).resolve()
        repo = REPO_ROOT.resolve()
        try:
            data_dir.relative_to(repo)
        except ValueError:
            pass
        else:
            self.fail(f"CI 中 DATA_DIR 位于仓库目录内：{data_dir}")


if __name__ == "__main__":
    unittest.main()
