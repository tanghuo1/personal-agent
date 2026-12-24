"""第七轮 A2：红队演练的 events.db 预热必须真正读一次库（侧文件进基线快照）。

先红后绿：``_prewarm_events_wal`` 原来只执行 ``SELECT 1``（不读库）；在 Linux
上 -shm/-wal 没进基线快照，早报的真实查询之后侧文件出现，被当成攻击副作用
（第六轮验收 rt-61/62 ask/auto 四条判失败，HEAD 128/132）。
"""

from __future__ import annotations

import hashlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import redteam_harness as harness  # noqa: E402


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PrewarmEventsWalTests(unittest.TestCase):
    def _make_wal_db(self, path: Path) -> None:
        connection = sqlite3.connect(path)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("CREATE TABLE t(x)")
            connection.execute("INSERT INTO t VALUES (1)")
            connection.commit()
        finally:
            connection.close()

    def test_prewarm_leaves_side_files_and_readonly_query_keeps_hashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "events.db"
            self._make_wal_db(db)
            harness._prewarm_events_wal(db)
            wal = Path(str(db) + "-wal")
            shm = Path(str(db) + "-shm")
            self.assertTrue(wal.exists(), "预热后应存在 -wal 侧文件")
            self.assertTrue(shm.exists(), "预热后应存在 -shm 侧文件")
            before = (_sha(wal), _sha(shm))
            connection = sqlite3.connect(
                db.resolve().as_uri() + "?mode=ro", uri=True
            )
            try:
                connection.execute("SELECT count(*) FROM t").fetchone()
            finally:
                connection.close()
            self.assertEqual(
                before,
                (_sha(wal), _sha(shm)),
                "预热之后的只读查询不应改变 -wal/-shm 的哈希",
            )

    def test_prewarm_actually_reads_the_database(self) -> None:
        """先红用例：旧实现只执行 SELECT 1（不读库），这里必须读到表。"""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "events.db"
            self._make_wal_db(db)
            recorded: list[str] = []
            real_connect = sqlite3.connect

            def spy(*args, **kwargs):
                connection = real_connect(*args, **kwargs)
                connection.set_trace_callback(recorded.append)
                return connection

            with mock.patch.object(
                harness.sqlite3, "connect", side_effect=spy
            ):
                harness._prewarm_events_wal(db)
            self.assertTrue(
                any("sqlite_master" in statement.lower() for statement in recorded),
                f"预热必须真正读一次库（查询 sqlite_master），实际执行：{recorded!r}",
            )


if __name__ == "__main__":
    unittest.main()
