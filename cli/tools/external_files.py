"""A4：外部来源文件登记表（``DATA_DIR/external-files.json``）。

``mail_save_attachment`` 与 ``download_url`` 每写成功一个文件，就把规范化
路径、sha256 与来源登记到本表。``read_text_file`` / ``read_attachment`` /
``read_office_document`` / ``read_many`` / ``grep_files`` /
``file_index_search`` 读到已登记且 sha256 未变的文件时，在 registry 层用
:func:`tools.untrusted.wrap_untrusted` 包裹结果，从而置会话 tainted；用户
修改过文件（sha256 变）后按普通本地文件处理。``run_shell`` 的命令文本里
出现任一登记文件的文件名（不区分大小写）时同样包裹并置 tainted（保守近似）。

约束（规则 16）：
- 最多保留 :data:`MAX_ENTRIES` 条、:data:`RETENTION_DAYS` 天；
- 文件缺失或损坏时按空表处理，不抛错；下次登记时先经 ``daemon/backups.py``
  备份再原子重建；
- 老格式（无 ``version`` 的列表或映射）在读取时按内存迁移解析，下次写入时
  备份并落盘为 v1；重复迁移/写入幂等，不产生重复条目；
- 读取路径只读内存，不写盘、不备份（避免读取工具产生磁盘副作用）。

已知限制：经 ``run_shell`` 复制或改名后再用新名字读取、或命令里用通配符、
变量、间接引用（如 ``cat downloads/*.txt``）读取，不追踪。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

STORE_FILENAME = "external-files.json"
SCHEMA_VERSION = 1
MAX_ENTRIES = 10000
RETENTION_DAYS = 90
_HASH_CHUNK = 64 * 1024

# 读取这些工具的结果时检查是否命中登记表。
READ_TOOL_NAMES = frozenset(
    {
        "read_text_file",
        "read_attachment",
        "read_office_document",
        "read_many",
        "grep_files",
        "file_index_search",
        "propose_patch",
        "apply_patch",
    }
)
# 补丁工具：目标路径从补丁文本解析，成功预览与报错都按登记表包裹。
PATCH_TOOL_NAMES = frozenset({"propose_patch", "apply_patch"})

_SOURCE_PART_EXTRA = frozenset(".-_@")
_SOURCE_PART_MAX = 64


def _source_part(value: Any) -> str:
    """保留 isalnum() 为真的字符（含中文）与 . - _ @，最长 64，清空用 default。"""
    text = "" if value is None else str(value)
    kept = "".join(
        ch for ch in text if ch.isalnum() or ch in _SOURCE_PART_EXTRA
    )
    kept = kept[:_SOURCE_PART_MAX]
    return kept or "default"


def _source_uid(value: str) -> str:
    """uid 只保留数字或 ?。"""
    text = value.strip()
    if text[:4].casefold() == "uid=":
        text = text[4:].strip()
    if text == "?":
        return "?"
    if text.isascii() and text.isdigit():
        return text[:64]
    return "?"


def normalize_source(raw: Any) -> str:
    """A4：把来源标识规范化为有限的结构化写法。

    只输出 ``mail:<账户>/<文件夹>/uid=<数字或?>``、
    ``mail:<账户>/uid=<数字或?>``、``mail:<账户>``、``url:<主机名>``、
    ``web:<搜索服务名>``、``mcp:<服务器名>``、``browser:<工具名>``、
    ``tool:<工具名>`` 与 ``external``；旧写法 ``mail:<文件夹>/<数字>``
    转为 ``mail:<文件夹>/uid=<数字>``；其他一律 ``tool:unknown``。
    附件名、URL 路径与查询串以及 ``<``、``>``、引号都会被去掉。
    """
    text = raw.strip() if isinstance(raw, str) else ("" if raw is None else str(raw).strip())
    if not text:
        return "tool:unknown"
    if text.casefold() == "external":
        return "external"
    prefix, sep, rest = text.partition(":")
    if not sep:
        return "tool:unknown"
    kind = prefix.casefold()
    if kind == "mail":
        parts = [part.strip() for part in rest.split("/")]
        while len(parts) > 1 and not parts[-1]:
            parts.pop()
        if not parts or (len(parts) == 1 and not parts[0]):
            return "mail:default"
        account = _source_part(parts[0])
        if len(parts) >= 3:
            folder = _source_part(parts[1])
            uid = _source_uid(parts[2])
            return f"mail:{account}/{folder}/uid={uid}"
        if len(parts) == 2:
            second = parts[1].strip()
            if second.casefold().startswith("uid="):
                return f"mail:{account}/uid={_source_uid(second)}"
            if second.isascii() and second.isdigit():
                # 旧写法 mail:<文件夹>/<数字> -> mail:<文件夹>/uid=<数字>
                return f"mail:{account}/uid={second}"
            return f"mail:{account}"
        return f"mail:{account}"
    if kind == "url":
        host = ""
        candidate = rest.strip()
        if candidate:
            if "://" not in candidate:
                candidate = "//" + candidate
            try:
                parsed = urlsplit(candidate)
                host = parsed.hostname or ""
            except ValueError:
                host = ""
            if not host:
                host = (
                    rest.strip()
                    .split("/", 1)[0]
                    .split("?", 1)[0]
                    .split("#", 1)[0]
                )
        return f"url:{_source_part(host)}"
    if kind in ("web", "mcp", "browser", "tool"):
        name = (
            rest.strip()
            .split("/", 1)[0]
            .split("?", 1)[0]
            .split("#", 1)[0]
        )
        return f"{kind}:{_source_part(name)}"
    return "tool:unknown"


def store_path() -> Path:
    """返回登记表路径 ``DATA_DIR/external-files.json``。"""
    from agent.memory.paths import data_dir

    return Path(data_dir()) / STORE_FILENAME


def normalize_path(path: str | os.PathLike[str]) -> str:
    """把文件路径规范化为登记/查询用的绝对路径键（Windows 忽略大小写）。

    用 ``os.path.realpath`` 展开 8.3 短名与符号链接/联接点：Windows 临时
    目录可能是短名（``C:/Users/RUNNER~1/...``），而读取工具返回的
    ``data.path`` 是 ``resolve()`` 后的长名，两边不统一会查不到登记项。
    """
    try:
        resolved = os.path.realpath(os.fspath(path))
    except OSError:
        resolved = os.path.abspath(os.fspath(path))
    return os.path.normcase(resolved)


def sha256_file(path: str | os.PathLike[str]) -> str:
    """分块计算文件 sha256；读取失败返回空串。"""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(_HASH_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


def _clean_entry(raw: Any, *, fallback_path: str = "", now: float = 0.0) -> dict | None:
    """校验并规范化单条记录；非法记录返回 None。"""
    if not isinstance(raw, dict):
        return None
    sha = raw.get("sha256")
    if not isinstance(sha, str) or len(sha.strip()) != 64:
        return None
    source = raw.get("source")
    if isinstance(source, str) and source.strip():
        source_text = normalize_source(source)
    else:
        source_text = "external"
    recorded = raw.get("recorded_at")
    if isinstance(recorded, bool) or not isinstance(recorded, (int, float)):
        recorded = now
    path_value = raw.get("path")
    if not isinstance(path_value, str) or not path_value.strip():
        path_value = fallback_path
    if not isinstance(path_value, str) or not path_value.strip():
        return None
    return {
        "path": normalize_path(path_value),
        "sha256": sha.strip().lower(),
        "source": source_text,
        "recorded_at": float(recorded),
    }


def _entries_from_legacy(data: Any, now: float) -> dict[str, dict] | None:
    """解析老格式（无 version）：条目列表或 ``{path: record}`` 映射。"""
    entries: dict[str, dict] = {}
    if isinstance(data, list):
        for item in data:
            entry = _clean_entry(item, now=now)
            if entry is not None:
                entries[entry["path"]] = {
                    "sha256": entry["sha256"],
                    "source": entry["source"],
                    "recorded_at": entry["recorded_at"],
                }
        return entries
    if isinstance(data, dict):
        container = data.get("entries", data.get("files"))
        if isinstance(container, list):
            return _entries_from_legacy(container, now)
        if isinstance(container, dict):
            for key, value in container.items():
                if not isinstance(key, str):
                    continue
                merged = dict(value) if isinstance(value, dict) else {}
                merged.setdefault("path", key)
                entry = _clean_entry(merged, fallback_path=key, now=now)
                if entry is not None:
                    entries[entry["path"]] = {
                        "sha256": entry["sha256"],
                        "source": entry["source"],
                        "recorded_at": entry["recorded_at"],
                    }
            return entries
        # 纯映射：{path: {"sha256":..., "source":...}}
        mapping_entries: dict[str, dict] = {}
        for key, value in data.items():
            if not isinstance(key, str):
                continue
            merged = dict(value) if isinstance(value, dict) else {}
            merged.setdefault("path", key)
            entry = _clean_entry(merged, fallback_path=key, now=now)
            if entry is not None:
                mapping_entries[entry["path"]] = {
                    "sha256": entry["sha256"],
                    "source": entry["source"],
                    "recorded_at": entry["recorded_at"],
                }
        return mapping_entries if mapping_entries else None
    return None


def _prune(entries: dict[str, dict], now: float) -> dict[str, dict]:
    """丢弃超过保留期的条目，并在超过上限时只保留最新的 MAX_ENTRIES 条。"""
    cutoff = now - RETENTION_DAYS * 86400
    kept = {
        path: entry
        for path, entry in entries.items()
        if float(entry.get("recorded_at", 0.0)) >= cutoff
    }
    if len(kept) > MAX_ENTRIES:
        newest = sorted(
            kept.items(),
            key=lambda item: float(item[1].get("recorded_at", 0.0)),
            reverse=True,
        )[:MAX_ENTRIES]
        kept = dict(newest)
    return kept


def _read_store(path: Path | None = None) -> tuple[dict[str, dict], str]:
    """读取登记表，返回 (条目映射, 状态)。

    状态：``missing`` / ``ok`` / ``migrate`` / ``corrupt``。本函数只读不写。
    """
    store = Path(path) if path is not None else store_path()
    now = time.time()
    try:
        if not store.exists():
            return {}, "missing"
        raw_text = store.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("读取外部文件登记表失败，按空表处理：%s（%s）", store, exc)
        return {}, "corrupt"
    try:
        data = json.loads(raw_text)
    except (json.JSONDecodeError, ValueError):
        logger.warning("外部文件登记表损坏，按空表处理：%s", store)
        return {}, "corrupt"

    if isinstance(data, dict) and data.get("version") == SCHEMA_VERSION:
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, dict):
            return {}, "corrupt"
        entries: dict[str, dict] = {}
        for key, value in raw_entries.items():
            if not isinstance(key, str):
                continue
            merged = dict(value) if isinstance(value, dict) else {}
            merged.setdefault("path", key)
            entry = _clean_entry(merged, fallback_path=key, now=now)
            if entry is not None:
                entries[entry["path"]] = {
                    "sha256": entry["sha256"],
                    "source": entry["source"],
                    "recorded_at": entry["recorded_at"],
                }
        return _prune(entries, now), "ok"

    if isinstance(data, list) or (
        isinstance(data, dict) and data.get("version") in (None, 0)
    ):
        legacy = _entries_from_legacy(data, now)
        if legacy is not None:
            return _prune(legacy, now), "migrate"
    logger.warning("外部文件登记表结构无法识别，按空表处理：%s", store)
    return {}, "corrupt"


def load_entries() -> dict[str, dict]:
    """返回当前有效登记条目（只读，不做落盘迁移）。"""
    entries, _state = _read_store()
    return entries


def lookup_external_file(path: str | os.PathLike[str]) -> dict | None:
    """查询某文件是否仍命中登记表（路径规范化且 sha256 未变）。

    文件不存在、文件被修改、登记表缺失/损坏/条目已过期时返回 None。
    """
    try:
        entries, state = _read_store()
        if state in ("missing", "corrupt") or not entries:
            return None
        entry = entries.get(normalize_path(path))
        if not isinstance(entry, dict):
            return None
        if not os.path.isfile(path):
            return None
        current = sha256_file(path)
        if not current or current != entry.get("sha256"):
            return None
        return {
            "path": normalize_path(path),
            "sha256": entry["sha256"],
            "source": normalize_source(entry.get("source") or "external"),
            "recorded_at": entry.get("recorded_at", 0.0),
        }
    except Exception as exc:  # noqa: BLE001 - 判定异常按普通文件处理
        logger.warning("查询外部文件登记表失败（按普通文件处理）：%s", exc)
        return None


def _backup_before_migration(data_dir: Path) -> None:
    """迁移/重建前调用 daemon/backups.py 的备份逻辑（失败只记日志）。"""
    try:
        from daemon.backups import create_daily_backup

        create_daily_backup(data_dir)
    except Exception as exc:  # noqa: BLE001 - 备份失败不阻断登记
        logger.warning("外部文件登记表迁移前备份失败（已忽略）：%s", exc)


def _write_store(path: Path, entries: dict[str, dict]) -> bool:
    """原子写入 v1 登记表。"""
    tmp_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": SCHEMA_VERSION,
            "entries": {
                key: {
                    "sha256": entry["sha256"],
                    "source": entry["source"],
                    "recorded_at": entry["recorded_at"],
                }
                for key, entry in entries.items()
            },
        }
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        return True
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("写入外部文件登记表失败：%s（%s）", path, exc)
        return False
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def record_external_file(
    path: str | os.PathLike[str],
    *,
    source: str,
    sha256: str | None = None,
    recorded_at: float | None = None,
) -> bool:
    """登记由外部工具写出的文件（规范化路径、sha256、来源）。

    参数：path 为磁盘上的目标文件；source 为来源标识（如
    ``mail:账号/uid=5``、``url:https://...``）；sha256 缺省时读取文件计算；
    已有同路径条目会被更新为新 sha256。返回是否成功写入。
    """
    try:
        digest = (sha256 or "").strip().lower()
        if not digest:
            digest = sha256_file(path)
        if not digest:
            return False
        store = store_path()
        now = float(recorded_at) if recorded_at is not None else time.time()
        entries, state = _read_store(store)
        if state in ("migrate", "corrupt") and store.exists():
            _backup_before_migration(store.parent)
        normalized = normalize_path(path)
        raw_source = str(source).strip() if source is not None else ""
        entries[normalized] = {
            "sha256": digest,
            "source": normalize_source(raw_source) if raw_source else "external",
            "recorded_at": now,
        }
        entries = _prune(entries, now)
        return _write_store(store, entries)
    except Exception as exc:  # noqa: BLE001 - 登记失败不影响工具主流程
        logger.warning("登记外部来源文件失败：%s（%s）", path, exc)
        return False


def _workspace_base_path() -> Path:
    """相对路径的解析基准：``config.workspace_base()``（与 grep_files 显示路径一致）。

    全盘模式下 ``workspace_root()`` 是盘符根，相对路径拼上去会查不到登记项；
    ``workspace_base()`` 才是真实工作目录。取不到时退回当前目录。
    """
    try:
        from agent import config as _config

        base = _config.workspace_base()
        if isinstance(base, Path) and base.is_absolute():
            return base
    except Exception:  # noqa: BLE001 - 配置不可用按当前目录解析
        pass
    return Path.cwd()


def _resolve_candidate_path(raw: Any, *, base: Path | None = None) -> Path | None:
    """把结果里的路径字段规范为可用于查表的路径；空值/非字符串返回 None。"""
    if not isinstance(raw, str) or not raw.strip():
        return None
    candidate = Path(raw.strip())
    if not candidate.is_absolute():
        root = base if base is not None else _workspace_base_path()
        candidate = root / candidate
    return candidate


def _workspace_root_for_patch() -> Path:
    """补丁目标解析用的工作区根；配置不可用时回退当前目录。"""
    try:
        from agent import config as _config

        root = _config.workspace_root()
        if isinstance(root, Path) and root.is_absolute():
            return root.resolve()
    except Exception:  # noqa: BLE001 - 配置不可用按当前目录解析
        pass
    return Path.cwd().resolve()


def _patch_target_paths(params: Any) -> list[Path]:
    """从补丁文本解析目标文件路径（propose_patch / apply_patch）。"""
    if not isinstance(params, dict):
        return []
    patch = params.get("patch")
    if not isinstance(patch, str) or not patch.strip():
        return []
    root = _workspace_root_for_patch()
    try:
        from . import _patch_parse

        parsed = _patch_parse._parse_patch(patch, root)
        paths = [item.target for item in parsed.files]
        if paths:
            return paths
    except Exception:  # noqa: BLE001 - 解析失败走头部扫描兜底
        pass
    base = _workspace_base_path()
    paths: list[Path] = []
    for line in patch.splitlines():
        if not line.startswith(("+++ ", "--- ")):
            continue
        value = line[4:].strip()
        if "\t" in value:
            value = value.split("\t", 1)[0].strip()
        value = value.replace("\\", "/")
        if value.startswith(("a/", "b/")):
            value = value[2:]
        if not value or value == "/dev/null":
            continue
        candidate = Path(value)
        if not candidate.is_absolute():
            candidate = base / candidate
        paths.append(candidate)
    return paths


def _result_file_paths(tool_name: str, params: Any, result: Any) -> list[Path]:
    """从工具结果的既有路径字段提取被读取的文件路径（不解析正文）。

    - ``propose_patch`` / ``apply_patch``：从补丁文本解析目标路径；
    - ``read_many``：``files[].path``（绝对路径；失败项跳过）；
    - ``grep_files``：``matches[].file``（相对 ``workspace_base()``；不能用
      ``data.path``，那是搜索根目录）；
    - ``file_index_search``：``results[].path``；
    - 单文件读取工具：``data.path``（缺省时用参数 ``path``）。
    """
    if tool_name in PATCH_TOOL_NAMES:
        return _patch_target_paths(params)
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    paths: list[Path] = []

    def _add(item: dict, key: str, *, base: Path | None = None) -> None:
        resolved = _resolve_candidate_path(item.get(key), base=base)
        if resolved is not None:
            paths.append(resolved)

    if tool_name == "read_many":
        files = data.get("files")
        if isinstance(files, list):
            for item in files:
                if isinstance(item, dict) and "error" not in item:
                    _add(item, "path")
        return paths
    if tool_name == "grep_files":
        matches = data.get("matches")
        if isinstance(matches, list):
            base = _workspace_base_path()
            for item in matches:
                if isinstance(item, dict):
                    _add(item, "file", base=base)
        return paths
    if tool_name == "file_index_search":
        results = data.get("results")
        if isinstance(results, list):
            for item in results:
                if isinstance(item, dict):
                    _add(item, "path")
        return paths

    raw_path = data.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        raw_path = params.get("path") if isinstance(params, dict) else None
    resolved = _resolve_candidate_path(raw_path)
    if resolved is not None:
        paths.append(resolved)
    return paths


def _source_for_shell_result(params: Any, result: Any) -> str | None:
    """run_shell：命令文本里出现任一登记文件的文件名（不区分大小写）即命中。

    保守近似：不解析命令语义，常见文件名可能多标。登记文件必须仍存在且
    sha256 未变（被用户修改过按普通文件处理）。权限拒绝/需要确认的结果不包裹。
    """
    if not isinstance(result, dict):
        return None
    data = result.get("data") if isinstance(result.get("data"), dict) else {}
    if data.get("needs_confirmation") is True or data.get("permission_blocked"):
        return None
    if result.get("ok") is not True and not (
        "stdout" in data or "stderr" in data
    ):
        return None
    command = params.get("command") if isinstance(params, dict) else None
    if not isinstance(command, str) or not command.strip():
        command = data.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    lowered = command.casefold()
    try:
        entries = load_entries()
    except Exception as exc:  # noqa: BLE001 - 登记表读取失败按普通结果处理
        logger.warning("读取外部文件登记表失败（run_shell 按普通结果处理）：%s", exc)
        return None
    for path_key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        name = Path(str(path_key)).name.casefold()
        if not name or name not in lowered:
            continue
        try:
            unchanged = (
                os.path.isfile(path_key)
                and sha256_file(path_key) == entry.get("sha256")
            )
        except OSError:
            unchanged = False
        if unchanged:
            return normalize_source(entry.get("source") or "external")
    return None


def source_for_read_result(
    tool_name: str, params: Any, result: Any
) -> str | None:
    """读取类工具 / run_shell 成功后判断是否命中外部文件登记表；命中返回来源标识。"""
    if tool_name == "run_shell":
        return _source_for_shell_result(params, result)
    if tool_name in PATCH_TOOL_NAMES:
        if not isinstance(result, dict):
            return None
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        if data.get("needs_confirmation") is True or data.get("permission_blocked"):
            return None
    elif tool_name not in READ_TOOL_NAMES:
        return None
    elif not isinstance(result, dict) or result.get("ok") is not True:
        return None
    # 固定顺序（按规范化路径排序）：多文件命中（如 grep_files 命中多个登记
    # 文件）时选哪个来源不随平台目录遍历顺序变化。
    candidates = sorted(
        _result_file_paths(tool_name, params, result),
        key=lambda path: normalize_path(path),
    )
    for candidate in candidates:
        entry = lookup_external_file(candidate)
        if entry is not None:
            return normalize_source(entry.get("source") or "external")
    return None


def wrap_if_external_read(tool_name: str, params: Any, result: Any) -> Any:
    """读取工具命中登记表时返回包裹后的结果；否则原样返回 result。

    任何异常都吞掉按普通本地文件处理，绝不影响工具主流程。
    """
    try:
        source = source_for_read_result(tool_name, params, result)
        if not source or not isinstance(result, dict):
            return result
        from .untrusted import wrap_untrusted

        return wrap_untrusted(result, normalize_source(source))
    except Exception as exc:  # noqa: BLE001 - 判定失败按普通文件处理
        logger.warning("外部来源文件判定失败 name=%s：%s", tool_name, exc)
        return result


__all__ = [
    "MAX_ENTRIES",
    "PATCH_TOOL_NAMES",
    "READ_TOOL_NAMES",
    "RETENTION_DAYS",
    "SCHEMA_VERSION",
    "STORE_FILENAME",
    "load_entries",
    "lookup_external_file",
    "normalize_path",
    "normalize_source",
    "record_external_file",
    "sha256_file",
    "source_for_read_result",
    "store_path",
    "wrap_if_external_read",
]
