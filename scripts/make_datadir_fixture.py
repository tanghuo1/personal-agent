#!/usr/bin/env python3
"""生成旧版本 daemon 的 DATA_DIR 夹具（规则 16 / B6 / C3 共用）。

做法：
1. ``git worktree add --detach <临时目录> <旧版本 tag>`` 检出旧版本代码；
2. 用仓库 ``.venv`` 的 Python 在临时 DATA_DIR 启动旧版本 daemon，等
   ``/api/health`` 就绪后停止（证明目录与库确实由旧版本 daemon 创建）；
3. 用旧版本自己的模块写入一组固定的假数据：会话、定时任务、联系人、
   记忆、通知、操作记录、发送队列、文件历史（不含任何真实密钥）；
4. 清理临时文件，把 DATA_DIR 复制到 ``cli/tests/fixtures/datadirs/<版本>/``；
5. ``git worktree remove --force`` 清掉临时 worktree。

用法（在仓库根执行）::

    .venv/Scripts/python.exe scripts/make_datadir_fixture.py \
        --tag desktop-v0.1.19 --out cli/tests/fixtures/datadirs/0.1.16

版本目录默认取该 tag 的 ``cli/pyproject.toml`` 里的 CLI 版本号：
``desktop-v0.1.19`` → CLI ``0.1.16``（含 actions / mail_queue / file-history），
``desktop-v0.1.16`` → CLI ``0.1.13``（早期版本，脚本会自动跳过新模块）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# 固定时间戳：2026-12-15 08:00:00 +08:00。操作记录保留 90 天，测试在
# 2026-12 月内运行不会被启动清理删掉；内容本身是固定假数据。
FIXTURE_TS = 1797292800.0  # 2026-12-15T00:00:00Z
FIXTURE_FUTURE_TS = 4102444800.0  # 2100-01-01T00:00:00Z，队列项永不到点

SESSION_ID = "fixture-session-001"
TURN_ID = "turn-fixture-001"
SCHEDULE_ID = "sched-fixture-001"
NOTIFICATION_ID = "notif-fixture-001"
ACTION_ID = "action-fixture-001"
QUEUE_ID = "mailq-fixture-001"
CONTACT_EMAIL = "fixture@example.test"
FIXTURE_WORKSPACE = "/fixture-workspace"

SEED_SOURCE = r'''
"""在旧版本代码内写入固定假数据（由 make_datadir_fixture.py 调用）。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from email.message import EmailMessage
from pathlib import Path

sys.path.insert(0, os.getcwd())

DATA_DIR = Path(os.environ["DATA_DIR"])
FIXTURE_TS = float(os.environ["FIXTURE_TS"])
FUTURE_TS = float(os.environ["FIXTURE_FUTURE_TS"])
DB_PATH = DATA_DIR / "daemon" / "events.db"
SESSION_ID = "fixture-session-001"
TURN_ID = "turn-fixture-001"


def _update(sql: str, params: tuple = ()) -> None:
    connection = sqlite3.connect(str(DB_PATH))
    try:
        with connection:
            connection.execute(sql, params)
    finally:
        connection.close()


# 1) 会话 + 一轮已完成对话
from daemon.store import Store

store = Store(DATA_DIR)
store.upsert_session(
    SESSION_ID,
    model="fixture-model",
    permission_mode="ask",
    mode="normal",
    title="夹具会话",
)
store.create_turn(
    SESSION_ID,
    "request-fixture-001",
    "整理本周待办",
    turn_id=TURN_ID,
)
store.finish_turn(TURN_ID, "done", reply="已整理", tool_calls=1, tool_budget=10)

# 2) 记忆（事实 / 实体 / 待办 / 偏好）
from agent import memory

memory.upsert_entity("project", "夹具项目", ["fixture-project"])
memory.add_fact("用户使用夹具数据目录做升级测试", source="user")
memory.add_todo("核对升级后的旧数据")
prefs = memory.load_preferences()
prefs["name"] = "夹具用户"
memory.save_preferences(prefs)

# 3) 联系人
try:
    from tools import contact_tools

    contact_tools.upsert_contact(
        "夹具联系人",
        "fixture@example.test",
        contacted_at=FIXTURE_TS,
        sent=True,
    )
except Exception as exc:  # noqa: BLE001
    print(f"skip contacts: {exc}", file=sys.stderr)

# 4) 定时任务
from daemon.schedule import ScheduleStore

schedules = ScheduleStore(DB_PATH)
try:
    schedule = schedules.create(
        SESSION_ID,
        "整理今日待办",
        "0 8 * * *",
        now=FIXTURE_TS,
        name="每日待办",
        created_by="user",
    )
except TypeError:
    schedule = schedules.create(
        SESSION_ID,
        "整理今日待办",
        "0 8 * * *",
        now=FIXTURE_TS,
        name="每日待办",
    )
_update(
    "UPDATE schedules SET id = ? WHERE id = ?",
    ("sched-fixture-001", schedule["id"]),
)

# 5) 通知
from daemon import notifications as notifications_store

try:
    notification = notifications_store.add_notification(
        "定时任务完成",
        "夹具定时任务已执行",
        "schedule",
        SESSION_ID,
        schedule_id="sched-fixture-001",
        db_path=DB_PATH,
    )
except TypeError:
    notification = notifications_store.add_notification(
        "定时任务完成",
        "夹具定时任务已执行",
        "schedule",
        SESSION_ID,
        schedule_id="sched-fixture-001",
    )
_update(
    "UPDATE notifications SET id = ?, created_at = ? WHERE id = ?",
    ("notif-fixture-001", FIXTURE_TS, notification["id"]),
)

# 6) 操作记录（F11，0.1.16 起存在）
actions_store = None
if (Path.cwd() / "daemon" / "actions.py").is_file():
    from daemon import actions as actions_store
if actions_store is not None:
    action = actions_store.record_action(
        "write_file",
        {"path": "notes/fixture.md", "content": "a\nb\n"},
        {"ok": True},
        ["write_workspace"],
        summary="写入 notes/fixture.md（+2 行）",
        target="notes/fixture.md",
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        approved_by="user",
        ts=FIXTURE_TS,
        db_path=DB_PATH,
    )
    if action is not None:
        _update(
            "UPDATE actions SET id = ? WHERE id = ?",
            ("action-fixture-001", action["id"]),
        )

# 7) 发送队列（F12，0.1.16 起存在）
mail_queue_store = None
if (Path.cwd() / "daemon" / "mail_queue.py").is_file():
    from daemon import mail_queue as mail_queue_store
if mail_queue_store is not None:
    message = EmailMessage()
    message["From"] = "fixture@example.test"
    message["To"] = "fixture@example.test"
    message["Subject"] = "夹具主题"
    message["Message-ID"] = "<fixture-mail-001@example.test>"
    message.set_content("这是夹具邮件正文")
    item = mail_queue_store.enqueue(
        "fixture-account",
        ["fixture@example.test"],
        message.as_bytes(),
        message_id="<fixture-mail-001@example.test>",
        recipient_contacts=[("夹具联系人", "fixture@example.test")],
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        approved_by="user",
        summary="发送邮件给 fixture@example.test：夹具主题",
        target="fixture@example.test",
        delay_seconds=1.0,
        now=FIXTURE_TS,
        db_path=DB_PATH,
    )
    _update(
        "UPDATE mail_queue SET id = ?, send_at = ? WHERE id = ?",
        ("mailq-fixture-001", FUTURE_TS, item["id"]),
    )

# 8) 文件历史（F13，0.1.16 起存在）
if (Path.cwd() / "agent" / "file_history.py").is_file():
    from agent import file_history

    workspace = DATA_DIR / "fixture-workspace"
    target = workspace / "notes" / "plan.md"
    file_history.record_change(
        target,
        before=b"first line\nsecond line\n",
        after=b"first line changed\n",
        existed_before=True,
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        workspace_root=workspace,
        data_dir=DATA_DIR,
    )

# 9) 待批准操作（C1 起存在：0.1.25 夹具用它测预览规则升级；有 parked_mail.py
#    的版本停放前会解析邮箱账户，未配置邮箱的环境改放 calendar_add）
parked_store = None
if (Path.cwd() / "daemon" / "parked.py").is_file():
    from daemon import parked as parked_store
if parked_store is not None:
    parked_mail_seed = os.environ.get("FIXTURE_PARKED_MAIL") == "1"
    if (Path.cwd() / "daemon" / "parked_mail.py").is_file() and not parked_mail_seed:
        parked_tool = "calendar_add"
        parked_params = {
            "title": "夹具待批准日程",
            "start": "2027-01-10T10:00",
            "end": "2027-01-10T11:00",
            "location": "夹具会议室",
        }
    elif parked_mail_seed:
        parked_tool = "mail_send"
        parked_params = {
            "to": "fixture@example.test",
            "subject": "夹具待批准邮件",
            "body": "这是夹具待批准邮件正文",
        }
        os.environ["MAIL_ACCOUNTS"] = json.dumps(
            [
                {
                    "name": "fixture-account",
                    "user": "fixture@example.test",
                    "pass": "fixture-fake-password",
                    "imap_host": "127.0.0.1",
                    "smtp_host": "127.0.0.1",
                    "imap_port": 993,
                    "smtp_port": 465,
                    "ssl": True,
                }
            ]
        )
    else:
        parked_tool = "mail_send"
        parked_params = {
            "to": "fixture@example.test",
            "subject": "夹具待批准邮件",
            "body": "这是夹具待批准邮件正文",
        }
    parked_row = parked_store.park_action(
        parked_tool,
        parked_params,
        session_id=SESSION_ID,
        turn_id=TURN_ID,
        trigger="timeout",
        db_path=DB_PATH,
        now=FIXTURE_TS,
        notify=False,
    )
    # 固定 id 与时间：created_at 用夹具固定时间，expires_at 设成 2100 年，
    # 避免固定时间 + 7 天早已过期、升级时先被标 expired 而测不到。
    _update(
        "UPDATE parked_actions SET id = ?, created_at = ?, expires_at = ? WHERE id = ?",
        ("parked-fixture-001", FIXTURE_TS, FUTURE_TS, parked_row["id"]),
    )

# 10) 会话历史文件（DATA_DIR/sessions/<id>/history.json）
history_path = DATA_DIR / "sessions" / SESSION_ID / "history.json"
history_path.parent.mkdir(parents=True, exist_ok=True)
entries = [
    {"role": "user", "content": "整理本周待办"},
    {"role": "assistant", "content": "已整理"},
]
history_path.write_text(
    "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in entries),
    encoding="utf-8",
)
'''


def _run(
    args: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        text=True,
        capture_output=True,
        check=check,
    )


def _git(*args: str) -> str:
    result = _run(["git", *args], cwd=REPO_ROOT)
    return result.stdout.strip()


def _cli_version_at_tag(tag: str) -> str:
    try:
        text = _git("show", f"{tag}:cli/pyproject.toml")
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"无法读取 tag {tag} 的 pyproject.toml：{exc.stderr}") from exc
    match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not match:
        raise SystemExit(f"tag {tag} 的 pyproject.toml 没有 version")
    return match.group(1)


def _clean_env(data_dir: Path, worktree_cli: Path) -> dict[str, str]:
    env = dict(os.environ)
    # 只让旧 worktree 的模块优先解析，避免 .venv 里 editable 安装指向当前仓库。
    env["PYTHONPATH"] = str(worktree_cli)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["DATA_DIR"] = str(data_dir)
    env.update(
        {
            "MCP_ENABLED": "0",
            "OPENAI_API_KEY": "",
            "MAIL_ACCOUNTS": "",
            "MAIL_SEND_DELAY_SECONDS": "",
            "PUSH_CHANNELS": "",
            "QUIET_HOURS": "",
            "NOTIFY_DESKTOP": "0",
            "PERMISSION_MODE": "ask",
            "AGENT_WORKSPACE": "",
            "NO_COLOR": "1",
            "NO_PROXY": "*",
            "HTTP_PROXY": "",
            "HTTPS_PROXY": "",
            "http_proxy": "",
            "https_proxy": "",
        }
    )
    return env


def _local_opener() -> urllib.request.OpenerDirector:
    """访问本机 daemon 的 opener：显式清空代理，避免 HTTP_PROXY 截走 127.0.0.1。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fetch_health(port: int, token: str, timeout: float = 2.0) -> dict[str, object]:
    """请求本机 daemon 的 /api/health，不经过环境里的 HTTP(S)_PROXY。"""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/health",
        headers={"x-pa-token": token},
    )
    with _local_opener().open(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _start_old_daemon(
    python: str, worktree_cli: Path, data_dir: Path, temp_root: Path
) -> dict[str, object]:
    """启动旧版 daemon 直到 /api/health 返回 ok，再停掉并返回健康信息。"""
    env = _clean_env(data_dir, worktree_cli)
    missing_web = temp_root / "missing-web"
    proc = subprocess.Popen(
        [
            python,
            "main.py",
            "serve",
            "--port",
            "0",
            "--data-dir",
            str(data_dir),
            "--web-dir",
            str(missing_web),
        ],
        cwd=str(worktree_cli),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    port_file = data_dir / "daemon" / "port"
    token_file = data_dir / "daemon" / "token"
    health: dict[str, object] | None = None
    deadline = time.time() + 40.0
    try:
        while time.time() < deadline:
            if proc.poll() is not None:
                out, err = proc.communicate(timeout=5)
                raise SystemExit(
                    f"旧版本 daemon 启动失败（exit={proc.returncode}）\n"
                    f"stdout:\n{out[-2000:]}\nstderr:\n{err[-2000:]}"
                )
            if port_file.is_file() and token_file.is_file():
                try:
                    port = int(port_file.read_text(encoding="utf-8").strip())
                    token = token_file.read_text(encoding="utf-8").strip()
                    payload = _fetch_health(port, token)
                    if payload.get("ok"):
                        health = payload
                        break
                except (ValueError, OSError, urllib.error.URLError, json.JSONDecodeError):
                    pass
            time.sleep(0.2)
        if health is None:
            raise SystemExit("等待旧版本 daemon /api/health 超时")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
    return health


def _checkpoint_and_normalize(data_dir: Path) -> None:
    """把 WAL 合回主库，并固定夹具中的时间戳/机器路径。"""
    db_path = data_dir / "daemon" / "events.db"
    if db_path.is_file():
        connection = sqlite3.connect(str(db_path))
        try:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("PRAGMA journal_mode = DELETE")
            with connection:
                connection.execute(
                    "UPDATE contacts SET last_contacted = ? WHERE email = ?",
                    (FIXTURE_TS, CONTACT_EMAIL),
                )
        finally:
            connection.close()

    # 记忆文件的时间戳固定（内容不含真实数据）。
    memory_path = data_dir / "memory.json"
    if memory_path.is_file():
        try:
            payload = json.loads(memory_path.read_text(encoding="utf-8"))
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            for fact in payload.get("facts") or []:
                if isinstance(fact, dict) and "text" in fact:
                    fact["created_at"] = "2026-12-15T00:00:00"
            memory_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
    todos_path = data_dir / "todos.json"
    if todos_path.is_file():
        try:
            todos = json.loads(todos_path.read_text(encoding="utf-8"))
        except ValueError:
            todos = None
        if isinstance(todos, list):
            for todo in todos:
                if isinstance(todo, dict) and "text" in todo:
                    todo["created_at"] = "2026-12-15T00:00:00"
            todos_path.write_text(
                json.dumps(todos, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    # 文件历史清单里的 workspace 路径是临时目录，替换成固定占位路径。
    history_root = data_dir / "file-history"
    if history_root.is_dir():
        for manifest_path in sorted(history_root.glob("*/manifest.json")):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except ValueError:
                continue
            if not isinstance(manifest, dict):
                continue
            manifest["workspace_root"] = FIXTURE_WORKSPACE
            manifest["created_at"] = FIXTURE_TS
            manifest["updated_at"] = FIXTURE_TS
            for entry in manifest.get("entries") or []:
                if not isinstance(entry, dict):
                    continue
                relative = str(entry.get("relative_path") or "")
                if relative:
                    entry["path"] = f"{FIXTURE_WORKSPACE}/{relative}"
                entry["recorded_at"] = FIXTURE_TS
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )


def _strip_runtime_artifacts(data_dir: Path) -> None:
    """删掉 token/日志/备份/缓存/端口等生成物，夹具只保留 DATA_DIR 数据。"""
    for relative in (
        "daemon/token",
        "daemon/port",
        "daemon.log",
        "daemon/events.db-wal",
        "daemon/events.db-shm",
        "current_session.json",
    ):
        target = data_dir / relative
        if target.is_file():
            target.unlink()
    for dirname in ("backups", "logs", "web"):
        target = data_dir / dirname
        if target.is_dir():
            shutil.rmtree(target)
    for pycache in list(data_dir.rglob("__pycache__")):
        if pycache.is_dir():
            shutil.rmtree(pycache)
    for log_file in list(data_dir.glob("*.log")):
        log_file.unlink()


def build_fixture(
    *,
    tag: str,
    out_dir: Path,
    worktree_path: Path | None = None,
    keep_worktree: bool = False,
    python: str | None = None,
    parked_mail: bool = False,
) -> dict[str, object]:
    python = python or str(REPO_ROOT / ".venv" / "Scripts" / "python.exe")
    if not Path(python).is_file():
        python = sys.executable
    cli_version = _cli_version_at_tag(tag)
    temp_root = Path(tempfile.mkdtemp(prefix="pa-datadir-fixture-"))
    created_worktree = False
    worktree = worktree_path or (temp_root / f"worktree-{tag.replace('/', '_')}")
    data_dir = temp_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    try:
        if worktree.exists():
            raise SystemExit(f"worktree 路径已存在：{worktree}")
        unregister = _run(
            ["git", "worktree", "add", "--detach", str(worktree), tag],
            cwd=REPO_ROOT,
            check=False,
        )
        if unregister.returncode != 0:
            raise SystemExit(
                f"git worktree add 失败：\n{unregister.stderr or unregister.stdout}"
            )
        created_worktree = True
        worktree_cli = worktree / "cli"
        if not worktree_cli.is_dir():
            raise SystemExit(f"worktree 缺少 cli 目录：{worktree_cli}")

        # 1) 旧版 daemon 真正启动一次（创建库/目录/配置结构）。
        health = _start_old_daemon(python, worktree_cli, data_dir, temp_root)

        # 2) 用旧版自己的模块写入固定假数据。
        seed_script = temp_root / "seed_fixture.py"
        seed_script.write_text(SEED_SOURCE, encoding="utf-8")
        env = _clean_env(data_dir, worktree_cli)
        env["FIXTURE_TS"] = str(FIXTURE_TS)
        env["FIXTURE_FUTURE_TS"] = str(FIXTURE_FUTURE_TS)
        if parked_mail:
            env["FIXTURE_PARKED_MAIL"] = "1"
        seeded = _run(
            [python, str(seed_script)],
            cwd=worktree_cli,
            env=env,
            check=False,
        )
        if seeded.returncode != 0:
            raise SystemExit(
                f"旧版本模块写夹具失败（exit={seeded.returncode}）\n"
                f"stdout:\n{seeded.stdout[-2000:]}\nstderr:\n{seeded.stderr[-2000:]}"
            )

        # 3) 整理数据目录并复制到仓库夹具目录。
        _checkpoint_and_normalize(data_dir)
        _strip_runtime_artifacts(data_dir)
        if out_dir.exists():
            shutil.rmtree(out_dir)
        out_dir.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(data_dir, out_dir)
        return {
            "tag": tag,
            "cli_version": cli_version,
            "out_dir": str(out_dir),
            "health": health,
        }
    finally:
        if created_worktree and not keep_worktree:
            removed = _run(
                ["git", "worktree", "remove", "--force", str(worktree)],
                cwd=REPO_ROOT,
                check=False,
            )
            if removed.returncode != 0:
                _run(["git", "worktree", "prune"], cwd=REPO_ROOT, check=False)
        if temp_root.exists():
            shutil.rmtree(temp_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成旧版本 DATA_DIR 夹具")
    parser.add_argument(
        "--tag",
        default="desktop-v0.1.19",
        help="旧版本 git tag（默认 desktop-v0.1.19 = CLI 0.1.16）",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="夹具版本目录名（默认取 tag 的 CLI 版本号）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="输出目录（默认 cli/tests/fixtures/datadirs/<版本>）",
    )
    parser.add_argument("--worktree", default=None, help="自定义临时 worktree 路径")
    parser.add_argument("--keep-worktree", action="store_true", help="保留 worktree（调试）")
    parser.add_argument(
        "--parked-mail",
        action="store_true",
        help="播种一条 mail_send pending 行（需该 tag 支持邮箱预览停放，如 desktop-v0.1.35）",
    )
    args = parser.parse_args(argv)

    version = args.version or _cli_version_at_tag(args.tag)
    out_dir = (
        Path(args.out).resolve()
        if args.out
        else (REPO_ROOT / "cli" / "tests" / "fixtures" / "datadirs" / version)
    )
    result = build_fixture(
        tag=args.tag,
        out_dir=out_dir,
        worktree_path=Path(args.worktree).resolve() if args.worktree else None,
        keep_worktree=args.keep_worktree,
        parked_mail=args.parked_mail,
    )
    files = sorted(path for path in out_dir.rglob("*") if path.is_file())
    total = sum(path.stat().st_size for path in files)
    print(
        json.dumps(
            {
                "tag": result["tag"],
                "cli_version": result["cli_version"],
                "out_dir": result["out_dir"],
                "file_count": len(files),
                "total_bytes": total,
                "files": [path.relative_to(out_dir).as_posix() for path in files],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
