"""SQLite persistence for daemon sessions, turns, events, and approvals."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from agent.config import get_settings  # noqa: F401
from agent.memory.history import read_history  # noqa: F401

from . import protocol  # noqa: F401
from .store_base import (  # noqa: F401
    RECOVERY_ERROR_MESSAGE,
    SCHEMA_VERSION,
    STATUS_OUTCOME_UNKNOWN,
    STATUS_PAUSED_BUDGET,
    UNCERTAIN_STEP_NOTE,
    HistoryRestoreError,
    SchemaMigrationError,
    SessionNotFoundError,
    _MIGRATION_STEPS,
    _RECOVERY_REAPPROVAL_CAPABILITIES,
    _UNKNOWN_RECOVERY_STEP,
    _add_column_if_missing,
    _approval_dict,
    _checkpoint_dict,
    _restore_history_file,
    _session_dict,
    _session_summary,
    _turn_dict,
    _write_bytes_atomic,
    _write_history_atomic,
)
from .store_schema import StoreSchemaMixin
from .store_sessions import StoreSessionsMixin
from .store_turns import StoreTurnsMixin
from .store_approvals import StoreApprovalsMixin

logger = logging.getLogger("daemon.store")


class Store(
    StoreSchemaMixin,
    StoreSessionsMixin,
    StoreTurnsMixin,
    StoreApprovalsMixin,
):
    """Small thread-safe SQLite store; each operation uses a fresh connection."""


# Functional entry points keep persistence convenient for embedding and tests.
def create_schema(data_dir: str | Path | None = None) -> Store:
    return Store(data_dir)


def append_event(store: Store, session_id: str, event: dict[str, Any]) -> None:
    store.append_event(session_id, event)


def list_events(
    store: Store,
    session_id: str,
    after_seq: int = 0,
    *,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    return store.list_events(session_id, after_seq, limit=limit)


def upsert_session(store: Store, session_id: str, **kwargs: Any) -> dict[str, Any]:
    return store.upsert_session(session_id, **kwargs)


def list_sessions(store: Store, include_archived: bool = False) -> list[dict[str, Any]]:
    return store.list_sessions(include_archived)


def delete_session(store: Store, session_id: str) -> bool:
    return store.delete_session(session_id)


def create_turn(store: Store, session_id: str, request_id: str, text: str = "", **kwargs: Any) -> dict[str, Any]:
    return store.create_turn(session_id, request_id, text, **kwargs)


def finish_turn(store: Store, turn_id: str, status: str = "done", **kwargs: Any) -> None:
    store.finish_turn(turn_id, status, **kwargs)


def create_approval(store: Store, session_id: str, tool: str, **kwargs: Any) -> dict[str, Any]:
    return store.create_approval(session_id, tool, **kwargs)


def resolve_approval(store: Store, approval_id: str, decision: str) -> dict[str, Any] | None:
    return store.resolve_approval(approval_id, decision)


def recover_running_turns(store: Store) -> int:
    return store.recover_running_turns()
