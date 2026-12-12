"""多会话管理（W4 阶段 V / MASTER-PLAN P2 #16）。

一个 ``SessionManager`` 管三样东西，全部落在 ``DATA_DIR`` 下：

- **索引** ``DATA_DIR/sessions/index.json``：非默认会话的 ``id`` / 名称 /
  创建与更新时间 / 会话模型；
- **当前会话指针** ``DATA_DIR/current_session.json``：下次启动恢复哪个会话；
- **每个会话独立的历史**：默认会话用 ``DATA_DIR/history.json``（与旧版完全一致，
  不切换时行为不变）；非默认会话用 ``DATA_DIR/sessions/<id>/history.json``。

隔离与共享的边界（规格原文）：

- 隔离：``Transcript``（界面消息模型）与 ``active_model``（会话模型）、历史文件；
- 共享：todos / facts / preferences——它们仍然只有一份（``DATA_DIR/todos.json`` 等）。

历史隔离不靠改 ``DATA_DIR``（那样会把 todos/facts 也拆开），而是给
``agent.config`` 加了一个 ``HISTORY_FILE`` 覆盖：内核读写历史时看到的是当前
会话的 ``history.json``，其余路径不变。

``active_model`` 的落地方式：``agent.provider`` 只有一个进程级会话模型，
因此切换会话时把“旧会话当前模型”写回索引，再把新会话的模型写进 provider；
provider 没有“清空”API，切到无模型会话时直接清模块级变量。
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from agent import config
from agent.memory.history import count_history

logger = logging.getLogger(__name__)

#: 默认会话：不加后缀，历史仍是 ``DATA_DIR/history.json``（兼容旧行为）。
DEFAULT_SESSION_ID = "default"
DEFAULT_SESSION_NAME = "默认会话"
#: 会话名长度上限（``/session new`` 与索引文件共同约束）。
MAX_SESSION_NAME_CHARS = 40
#: 会话 id 允许的字符（拼进目录名，必须安全）。
_SESSION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def _now_iso() -> str:
    """当前本地时间的 ISO8601 字符串（秒级）。"""
    return datetime.now().isoformat(timespec="seconds")


def sanitize_name(name: object) -> str:
    """清洗会话名：压成单行、去首尾空白、限制长度；空则由调用方兜底命名。"""
    flat = " ".join(str(name or "").split())
    return flat[:MAX_SESSION_NAME_CHARS]


@dataclass
class ChatSession:
    """一个会话的元数据与路径。

    参数：
        id 为会话标识（``default`` 或字母数字短 id，同时充作目录名）；
        name 为展示名（``/session list`` 与 Footer 用）；
        created_at / updated_at 为 ISO 时间串；
        active_model 为该会话独立的会话模型（空串 = 未设置）；
        root 为数据目录根（``DATA_DIR``）。
    """

    id: str = DEFAULT_SESSION_ID
    name: str = DEFAULT_SESSION_NAME
    created_at: str = ""
    updated_at: str = ""
    active_model: str = ""
    root: Path = field(default_factory=lambda: Path("."))

    @property
    def is_default(self) -> bool:
        """是否默认会话（不切换时用的那个）。"""
        return self.id == DEFAULT_SESSION_ID

    @property
    def data_dir(self) -> Path:
        """会话数据目录：默认会话就是 ``DATA_DIR``，其余是 ``DATA_DIR/sessions/<id>``。"""
        if self.is_default:
            return self.root
        return self.root / config.SESSIONS_DIRNAME / self.id

    @property
    def history_file(self) -> Path:
        """该会话的对话历史文件。"""
        if self.is_default:
            return self.root / "history.json"
        return self.data_dir / "history.json"

    @property
    def label(self) -> str:
        """展示用名称（缺名字时回退 id）。"""
        return self.name or self.id

    def to_dict(self) -> dict[str, Any]:
        """索引文件里的一条例目（不含 root）。"""
        return {
            "id": self.id,
            "name": self.name,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "active_model": self.active_model,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], root: Path) -> "ChatSession":
        """从索引条目还原（字段缺失或类型不对时用安全默认值）。"""
        session_id = str(data.get("id") or "").strip()
        if session_id == DEFAULT_SESSION_ID or not _SESSION_ID_RE.match(session_id):
            session_id = ""
        return cls(
            id=session_id or DEFAULT_SESSION_ID,
            name=sanitize_name(data.get("name")) or DEFAULT_SESSION_NAME,
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            active_model=str(data.get("active_model") or ""),
            root=root,
        )


class SessionManager:
    """会话索引 / 切换 / 运行时应用（进程内单例，见 :func:`get_manager`）。

    参数：root 为数据目录根；缺省每次读取 ``config.get_settings().data_dir``
    （测试里改 ``DATA_DIR`` 会立刻生效）。
    """

    def __init__(self, root: Path | None = None) -> None:
        self._root_override = Path(root) if root is not None else None
        self._transcripts: dict[tuple[str, str], Any] = {}
        # 默认会话的 active_model 不落盘（旧行为：重启后回到默认模型），
        # 但在本次进程内切走再切回来要保留，所以按 (数据目录, 会话 id) 缓存。
        self._models: dict[tuple[str, str], str] = {}

    # -- 路径 -------------------------------------------------------------
    @property
    def root(self) -> Path:
        """数据目录根（``DATA_DIR``）。"""
        if self._root_override is not None:
            return self._root_override
        return config.get_settings().data_dir

    @property
    def index_file(self) -> Path:
        """会话索引文件（``DATA_DIR/sessions/index.json``）。"""
        return self.root / config.SESSIONS_DIRNAME / "index.json"

    @property
    def current_file(self) -> Path:
        """当前会话指针（``DATA_DIR/current_session.json``）。"""
        return self.root / config.CURRENT_SESSION_FILENAME

    # -- 索引读写 ---------------------------------------------------------
    def _read_json(self, path: Path, default: Any) -> Any:
        """读 JSON（缺失/损坏时返回默认值）；复用记忆层的容错实现。"""
        try:
            from agent.memory.paths import read_json

            return read_json(path, default)
        except Exception as exc:  # noqa: BLE001 - 记忆层不可用时退化为原生读取
            logger.debug("读取 %s 失败，尝试原生读取：%s", path, exc)
        try:
            import json

            with path.open("r", encoding="utf-8") as handle:
                return json.load(handle)
        except Exception:  # noqa: BLE001 - 任何读取失败都按默认值处理
            return default

    def _write_json(self, path: Path, data: Any) -> bool:
        """写 JSON（原子写）；失败只记日志并返回 False。"""
        try:
            from agent.memory.paths import write_json_atomic

            write_json_atomic(path, data)
            return True
        except Exception as exc:  # noqa: BLE001 - 写入失败不影响进程内切换
            logger.warning("写入 %s 失败：%s", path, exc)
            return False

    def _load_index(self) -> list[ChatSession]:
        """读取会话索引（只看合法条目，默认会话不在索引里）。"""
        raw = self._read_json(self.index_file, [])
        items = raw if isinstance(raw, list) else []
        root = self.root
        sessions: list[ChatSession] = []
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            chat = ChatSession.from_dict(item, root)
            if chat.is_default or chat.id in seen:
                continue
            seen.add(chat.id)
            sessions.append(chat)
        return sessions

    def _save_index(self, sessions: list[ChatSession]) -> bool:
        """把非默认会话写回索引。"""
        return self._write_json(
            self.index_file,
            [chat.to_dict() for chat in sessions if not chat.is_default],
        )

    # -- 会话列表与查询 ---------------------------------------------------
    def sessions(self) -> list[ChatSession]:
        """全部会话（默认会话排最前）。"""
        root = self.root
        default = ChatSession(
            root=root,
            created_at="",
            updated_at="",
            active_model=self._models.get((str(root), DEFAULT_SESSION_ID), ""),
        )
        return [default, *self._load_index()]

    def get(self, session_id: str) -> ChatSession | None:
        """按 id 查会话；不存在返回 ``None``。"""
        key = str(session_id or "").strip()
        if not key:
            return None
        for chat in self.sessions():
            if chat.id == key:
                return chat
        return None

    def find(self, key: str) -> ChatSession | None:
        """按 id 或名称（大小写不敏感）查会话；名称重复时取先出现的。"""
        target = str(key or "").strip()
        if not target:
            return None
        exact = self.get(target)
        if exact is not None:
            return exact
        lowered = target.lower()
        for chat in self.sessions():
            if chat.label.lower() == lowered:
                return chat
        return None

    def current_id(self) -> str:
        """当前会话 id（读指针文件；缺失或非法时返回默认会话）。"""
        raw = self._read_json(self.current_file, {})
        session_id = ""
        if isinstance(raw, dict):
            session_id = str(raw.get("id") or "").strip()
        if session_id == DEFAULT_SESSION_ID:
            return DEFAULT_SESSION_ID
        if session_id and self.get(session_id) is not None:
            return session_id
        return DEFAULT_SESSION_ID

    def current(self) -> ChatSession:
        """当前会话对象（默认会话或索引里的一个）。"""
        chat = self.get(self.current_id())
        if chat is not None:
            return chat
        return ChatSession(root=self.root)

    def history_count(self, chat: ChatSession) -> int:
        """该会话历史条数（JSONL 兼容旧数组；读不到时返回 0）。"""
        try:
            return count_history(chat.history_file)
        except Exception:  # noqa: BLE001 - 统计失败不影响会话列表
            logger.debug("读取会话历史条数失败：%s", chat.history_file, exc_info=True)
            return 0

    # -- 新建 / 切换 ------------------------------------------------------
    def create(self, name: str | None = None) -> ChatSession:
        """新建一个会话（不自动切换，调用方用 :meth:`activate` 落地）。

        参数：name 为会话名（可为空，自动命名「会话 N」）。
        返回：新建的 :class:`ChatSession`。
        """
        sessions = self._load_index()
        display = sanitize_name(name) or f"会话 {len(sessions) + 1}"
        existing = {chat.id for chat in sessions} | {DEFAULT_SESSION_ID}
        base = re.sub(r"[^a-z0-9_-]+", "-", display.lower()).strip("-")[:24]
        if not base:
            base = f"s{len(sessions) + 1}"
        if not _SESSION_ID_RE.match(base):
            base = f"s{len(sessions) + 1}"
        session_id = base
        suffix = 2
        while session_id in existing:
            session_id = f"{base[:28]}-{suffix}"
            suffix += 1
        now = _now_iso()
        chat = ChatSession(
            id=session_id,
            name=display,
            created_at=now,
            updated_at=now,
            root=self.root,
        )
        sessions.append(chat)
        self._save_index(sessions)
        logger.info("已新建会话 %s（%s）", chat.id, chat.name)
        return chat

    def switch(self, key: str) -> ChatSession:
        """按 id 或名称切换到目标会话（写指针并应用运行时隔离）。

        参数：key 为会话 id 或名称。
        返回：切换后的 :class:`ChatSession`。
        异常：找不到时抛 ``ValueError``（可读中文提示）。
        """
        chat = self.find(key)
        if chat is None:
            available = "、".join(f"{item.id}({item.label})" for item in self.sessions())
            raise ValueError(
                f"未找到会话「{key}」。可用会话：{available}"
            )
        return self.activate(chat)

    def activate(self, chat: ChatSession) -> ChatSession:
        """把 ``chat`` 设为当前会话：写指针 + 换历史文件 + 换会话模型。

        切换前会把旧会话当前的 ``active_model``（``/model`` 改过的那个）
        写回索引，保证切回来时模型还在。
        """
        previous = self.current()
        if previous.id != chat.id:
            self._stash_active_model(previous)
        chat = replace(chat, root=self.root)
        chat.updated_at = _now_iso()
        if not chat.is_default:
            sessions = [item for item in self._load_index() if item.id != chat.id]
            sessions.append(chat)
            self._save_index(sessions)
        self._write_json(self.current_file, {"id": chat.id, "name": chat.label})
        _apply_runtime(chat)
        _set_active(chat)
        logger.info("已切换到会话 %s（%s）", chat.id, chat.label)
        return chat

    def _stash_active_model(self, chat: ChatSession) -> None:
        """把 provider 里的会话模型写回会话记录（仅非默认会话持久化）。"""
        model = _provider_active_model()
        if model == chat.active_model:
            return
        if chat.is_default:
            chat.active_model = model
            self._models[(str(self.root), DEFAULT_SESSION_ID)] = model
            return
        self._save_index(
            [
                replace(item, active_model=model)
                if item.id == chat.id
                else item
                for item in self._load_index()
            ]
        )
        chat.active_model = model

    def save_active_model(self, model: str) -> None:
        """``/model`` 切换后同步到当前会话记录（非默认会话会落盘）。"""
        chat = self.current()
        chat.active_model = str(model or "").strip()
        if chat.is_default:
            self._models[(str(self.root), DEFAULT_SESSION_ID)] = chat.active_model
            return
        self._save_index(
            [
                replace(item, active_model=chat.active_model)
                for item in self._load_index()
                if item.id == chat.id
            ]
        )

    def restore(self) -> ChatSession:
        """按 ``current_session.json`` 恢复上次的会话（含历史文件与会话模型）。"""
        chat = self.current()
        _apply_runtime(chat)
        _set_active(chat)
        return chat

    # -- 界面消息模型（Transcript）---------------------------------------
    def _transcript_key(self, chat: ChatSession) -> tuple[str, str]:
        """Transcript 缓存键（数据目录 + 会话 id，测试换 DATA_DIR 不串场）。"""
        return (str(self.root), chat.id)

    def transcript_for(self, chat: ChatSession) -> Any:
        """取该会话的 :class:`cli.messages.Transcript`（缺失时新建欢迎消息）。"""
        key = self._transcript_key(chat)
        existing = self._transcripts.get(key)
        if existing is not None:
            return existing
        from .messages import Transcript, welcome_messages

        transcript = Transcript(welcome_messages())
        self._transcripts[key] = transcript
        return transcript

    def register_transcript(self, chat: ChatSession, transcript: Any) -> None:
        """登记一个已存在的 Transcript（界面启动时自建的那个）。"""
        self._transcripts[self._transcript_key(chat)] = transcript

    def forget_transcript(self, chat: ChatSession) -> None:
        """丢弃会话的 Transcript 缓存（``/clear`` 后重画用）。"""
        self._transcripts.pop(self._transcript_key(chat), None)


# ---------------------------------------------------------------------------
# 运行时应用：历史文件覆盖 + 会话模型
# ---------------------------------------------------------------------------
def _apply_runtime(chat: ChatSession) -> None:
    """把当前会话映射到运行时：``HISTORY_FILE`` 环境变量 + provider 会话模型。"""
    try:
        if chat.is_default:
            os.environ.pop(config.HISTORY_FILE_ENV, None)
        else:
            chat.history_file.parent.mkdir(parents=True, exist_ok=True)
            os.environ[config.HISTORY_FILE_ENV] = str(chat.history_file)
    except OSError as exc:  # noqa: BLE001 - 目录建不出来时仍允许进程内切换
        logger.warning("准备会话历史目录失败：%s", exc)
    _apply_active_model(chat.active_model)


def _provider_active_model() -> str:
    """读 ``agent.provider`` 的会话模型（不可用时返回空串）。"""
    try:
        from agent import provider

        return str(provider.get_active_model() or "")
    except Exception as exc:  # noqa: BLE001 - provider 不可用按未设置处理
        logger.debug("读取会话模型失败：%s", exc)
        return ""


def _apply_active_model(model: str) -> None:
    """把会话模型写进 ``agent.provider``；空串表示清空（无会话模型）。"""
    try:
        from agent import provider
    except Exception as exc:  # noqa: BLE001 - provider 缺失时跳过
        logger.debug("provider 不可用，跳过会话模型切换：%s", exc)
        return
    try:
        if model:
            provider.set_active_model(model)
        else:
            # provider 只提供 set_active_model（空串会被拒），这里清模块级变量。
            setattr(provider, "_active_model", None)
    except Exception as exc:  # noqa: BLE001 - 模型切换失败不影响会话切换
        logger.warning("切换会话模型失败：%s", exc)


# ---------------------------------------------------------------------------
# 进程内单例 + Footer 用的轻量标签
# ---------------------------------------------------------------------------
_MANAGER: SessionManager | None = None
_ACTIVE: ChatSession | None = None


def get_manager() -> SessionManager:
    """返回进程内共享的 :class:`SessionManager`。"""
    global _MANAGER
    if _MANAGER is None:
        _MANAGER = SessionManager()
    return _MANAGER


def reset_manager() -> None:
    """丢弃单例与当前会话缓存（测试用；不删除任何文件）。"""
    global _MANAGER, _ACTIVE
    _MANAGER = None
    _ACTIVE = None


def _set_active(chat: ChatSession) -> None:
    """记录当前会话（Footer 读它，避免每帧读 JSON）。"""
    global _ACTIVE
    _ACTIVE = chat


def active_session() -> ChatSession | None:
    """进程内缓存的当前会话（未初始化时返回 ``None``）。"""
    return _ACTIVE


def current_label() -> str:
    """Footer 展示用的会话名：默认会话返回空串（不额外标注）。"""
    chat = _ACTIVE
    if chat is None:
        try:
            chat = get_manager().current()
        except Exception as exc:  # noqa: BLE001 - 读取失败时不标注
            logger.debug("读取当前会话失败：%s", exc)
            return ""
    return "" if chat.is_default else chat.label


def format_session_line(
    chat: ChatSession,
    *,
    current: bool = False,
    history_count: int | None = None,
) -> str:
    """``/session list`` 的单行文本（当前标记 / id / 名称 / 历史条数 / 模型）。"""
    marker = "*" if current else " "
    model = f" · 模型 {chat.active_model}" if chat.active_model else ""
    history = f" · 历史 {history_count} 条" if history_count is not None else ""
    return f"{marker} {chat.id:<12} {chat.label}{history}{model}"


__all__ = [
    "ChatSession",
    "DEFAULT_SESSION_ID",
    "DEFAULT_SESSION_NAME",
    "MAX_SESSION_NAME_CHARS",
    "SessionManager",
    "active_session",
    "current_label",
    "format_session_line",
    "get_manager",
    "reset_manager",
    "sanitize_name",
]
