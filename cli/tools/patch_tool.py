"""B12：合成项目补丁诊断与原子应用工具。

本模块只处理「已存在、UTF-8 文本、位于工作区内」的文件：

- :func:`propose_patch` 只读：解析有大小/文件数/hunk 数上限的 unified diff，
  校验所有路径都在 ``config.workspace_root()`` 内且不是符号链接/目录联接点，
  返回文件清单、增删行数、规范化预览与前后 sha256，不写任何文件；
- :func:`apply_patch` 会改文件（``mutating=True`` / ``confirm_required=True``）：
  重新解析并校验，全部 hunk 先计算成功后才写同目录临时文件，再原子替换；
  任一 hunk 上下文不匹配、写入或改名失败都会回滚已替换文件，不留半截结果。

路径安全边界与 ``file_tools`` 一致：拒绝 ``..`` 穿越、根外绝对路径、
符号链接与 Windows 目录联接点、二进制/NUL 与非法 UTF-8；绝对路径只有在
解析后仍位于工作区内时才接受。宿主 shell 不是沙箱，因此边界在工具层执行。
"""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from agent import config as _config
from agent import file_history as _file_history

from . import fail, ok, validate_params
from .path_safety import workspace_base_path

from . import _patch_approval, _patch_parse
from ._reexport import split_facade


def _bounded_text(text: str, limit: int) -> tuple[str, bool]:
    """把文本截断到 ``limit`` 字符以内；截断时追加显式标记。"""
    if len(text) <= limit:
        return text, False
    marker = f"\n… [预览已截断：仅显示前 {limit} 字符，共 {len(text)} 字符]\n"
    return text[:limit].rstrip("\n") + marker, True


def approval_preview(params: dict) -> dict[str, Any] | None:
    """为 ``apply_patch`` 审批生成只读、规范化的有界预览并登记一次性绑定。

    复用 :func:`_prepare` 的解析与 hunk 校验，绝不写盘；解析失败或参数
    不合法时返回 ``None``，让调用方回退到原始参数展示。成功时把本次
    预览的目标集合、前后 sha256 与过期时间保存为服务端绑定，并把随机
    一次性令牌放进返回值的 ``approvalToken`` 字段，供审批方随 allow
    决定交回；``apply_patch`` 只在真实审批上下文里消费该令牌。
    同一补丁预览两次会得到两个独立令牌/绑定，互不覆盖。
    """
    if not isinstance(params, dict):
        return None
    patch = params.get("patch")
    if not isinstance(patch, str) or not patch:
        return None
    root = _workspace_root()
    try:
        parsed, prepared = _prepare(patch, root)
    except Exception:  # noqa: BLE001 - 预览失败不得影响审批流程
        return None

    approval_token = _remember_approval_binding(prepared)

    diff, truncated = _bounded_text(
        _render_preview(parsed.files), APPROVAL_PREVIEW_MAX_DIFF
    )
    return {
        "kind": ACTION_APPLY_PATCH,
        "approvalToken": approval_token,
        "fileCount": len(prepared),
        "additions": parsed.additions,
        "deletions": parsed.deletions,
        "hunks": parsed.hunks,
        "files": [
            {
                "path": item.path,
                "hunks": item.hunks,
                "additions": item.additions,
                "deletions": item.deletions,
                "beforeSha256": item.before_sha256,
                "afterSha256": item.after_sha256,
            }
            for item in prepared
        ],
        "diff": diff,
        "diffTruncated": truncated,
    }


def _fallback_paths(patch: str, root: Path) -> list[str]:
    """尽力解析补丁涉及的路径：优先完整解析，失败时只扫描 ``+++`` 头。"""
    try:
        parsed = _parse_patch(patch, root)
    except Exception:  # noqa: BLE001 - 回退信息不得再抛错
        parsed = None
    if parsed is not None:
        return [item.path for item in parsed.files][:APPROVAL_FALLBACK_MAX_PATHS]

    paths: list[str] = []
    seen: set[str] = set()
    for line in patch.splitlines():
        if not line.startswith("+++ "):
            continue
        value = line[4:].strip()
        if "\t" in value:
            value = value.split("\t", 1)[0].strip()
        value = value.replace("\\", "/")
        if value.startswith(("a/", "b/")):
            value = value[2:]
        if (
            not value
            or value == "/dev/null"
            or len(value) > APPROVAL_FALLBACK_MAX_PATH_CHARS
            or any(ord(char) < 32 for char in value)
        ):
            continue
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        paths.append(value)
        if len(paths) >= APPROVAL_FALLBACK_MAX_PATHS:
            break
    return paths


def approval_fallback(params: dict) -> dict[str, Any]:
    """预览不可用时构造有界回退信息（工具名、补丁摘要/长度、可解析路径）。

    CLI 用它在不向用户提问的情况下说明拒绝原因；返回内容不含原始 diff，
    路径条数与单条长度都有上限。绝不写盘。
    """
    info: dict[str, Any] = {
        "tool": ACTION_APPLY_PATCH,
        "patchSha256": None,
        "patchBytes": None,
        "paths": [],
    }
    if not isinstance(params, dict):
        return info
    patch = params.get("patch")
    if not isinstance(patch, str):
        return info
    try:
        raw = patch.encode("utf-8")
    except UnicodeEncodeError:
        # 非法 UTF-8 不可能通过预览；这里只为回显稳定的长度/摘要。
        raw = patch.encode("utf-8", "surrogatepass")
    info["patchSha256"] = hashlib.sha256(raw).hexdigest()
    info["patchBytes"] = len(raw)
    info["paths"] = _fallback_paths(patch, _workspace_root())
    return info


def _files_payload(prepared: tuple[_PreparedFile, ...]) -> list[dict[str, Any]]:
    """构造返回给上层的文件级摘要（含前后 sha256）。"""
    return [
        {
            "path": item.path,
            "hunks": item.hunks,
            "additions": item.additions,
            "deletions": item.deletions,
            "bytes_before": len(item.before),
            "bytes_after": len(item.after),
            "before_sha256": item.before_sha256,
            "after_sha256": item.after_sha256,
        }
        for item in prepared
    ]


def _call_approved(action: str) -> bool:
    """判断当前调用是否已获真实用户/UI 批准（注册表不可用时保守拒绝）。"""
    try:
        from .registry import is_tool_call_approved
    except Exception:  # noqa: BLE001 - 注册表不可用时按未批准处理
        return False
    try:
        return bool(is_tool_call_approved(action))
    except Exception:  # noqa: BLE001 - 判定异常按未批准处理
        return False


def _approval_token(action: str) -> str | None:
    """读取真实审批上下文随 allow 决定交回的一次性令牌。

    令牌只由 :func:`tools.registry.approval_token_for` 从 contextvar 提供；
    模型参数里的同名字段永远读不到，也没有按补丁摘要回退的路径。
    """
    try:
        from .registry import approval_token_for
    except Exception:  # noqa: BLE001 - 注册表不可用时按无令牌处理
        return None
    try:
        token = approval_token_for(action)
    except Exception:  # noqa: BLE001 - 读取异常按无令牌处理
        return None
    return token if isinstance(token, str) and token else None


def _permission_mode() -> str:
    """读取当前生效权限模式；配置读取失败按最保守的 ask 处理。"""
    try:
        return _config.get_permission_mode()
    except Exception:  # noqa: BLE001 - 配置读取失败按最保守的 ask 处理
        return _config.PERMISSION_MODE_ASK


def _permission_gate(action: str, paths: str) -> dict | None:
    """按权限模式判断 apply_patch 是否放行（第二层检查，防直接调用绕过）。"""
    mode = _permission_mode()
    if mode == _config.PERMISSION_MODE_READONLY:
        return fail(
            f"当前为只读模式（PERMISSION_MODE=readonly），拒绝 {action}：{paths}；"
            "如需修改文件请把权限模式切换为 ask 或 auto",
            {
                "permission_blocked": "readonly",
                "permission_mode": "readonly",
                "tool": action,
                "path": paths,
                "side_effect_state": "none",
                "partial_changes": False,
            },
        )
    if mode == _config.PERMISSION_MODE_ASK and not _call_approved(action):
        return {
            "ok": False,
            "data": {
                "needs_confirmation": True,
                "action": action,
                "tool": action,
                "path": paths,
                "permission_mode": "ask",
                "side_effect_state": "none",
                "partial_changes": False,
            },
            "message": (
                f"需要用户确认后才能执行：{action} {paths}；"
                "请先把将要做什么告知用户，并等待用户在终端/界面作出决定；"
                "不要自行补 confirm 或反复重试"
            ),
        }
    return None


def _assert_target_unchanged(item: _PreparedFile, root: Path) -> None:
    """写盘前重新校验路径不是链接且内容仍是本补丁计算时的版本。"""
    # 用解析时记录的同一个基准重建路径：base 内是 workspace_base，
    # base 外 path_base 为 None，item.path 本身就是绝对路径。
    if item.path_base is None:
        rebuild = Path(item.path)
        if rebuild.anchor:
            current = Path(rebuild.anchor)
            for part in rebuild.parts[1:]:
                current = current / part
                if _is_link(current):
                    raise _PatchError(
                        f"目标路径在应用前变成符号链接或目录联接点：{current}",
                        code="unsafe_path",
                    )
        elif _is_link(rebuild):
            raise _PatchError(
                f"目标路径在应用前变成符号链接或目录联接点：{rebuild}",
                code="unsafe_path",
            )
    else:
        join_base = item.path_base
        current = join_base
        for part in PurePosixPath(item.path).parts:
            current = current / part
            if _is_link(current):
                raise _PatchError(
                    f"目标路径在应用前变成符号链接或目录联接点：{current}",
                    code="unsafe_path",
                )
        rebuild = join_base / item.path
    try:
        resolved = rebuild.resolve()
    except (OSError, RuntimeError) as exc:
        raise _PatchError(f"目标路径在应用前无法解析：{item.path}", code="changed") from exc
    if resolved != item.target:
        raise _PatchError(
            f"目标路径在应用前发生变化，拒绝覆盖：{item.path}", code="changed"
        )
    link_error = _link_error(item.target, root)
    if link_error:
        raise _PatchError(link_error, code="unsafe_path")
    if not item.target.exists() or not item.target.is_file():
        raise _PatchError(
            f"目标文件在应用前消失或不再是普通文件：{item.path}", code="changed"
        )
    try:
        current = item.target.read_bytes()
    except OSError as exc:
        raise _PatchError(
            f"目标文件在应用前无法读取：{item.path}（{exc}）", code="changed"
        ) from exc
    if hashlib.sha256(current).hexdigest() != item.before_sha256:
        raise _PatchError(
            f"目标文件在应用前发生变化，拒绝覆盖：{item.path}", code="changed"
        )


def _atomic_replace(source: Path, target: Path) -> None:
    """原子改名挂点；测试可替换它以模拟写入中途失败。"""
    os.replace(source, target)


def _temp_path(target: Path) -> Path:
    """在目标文件同目录生成唯一临时文件名（保证同文件系统内原子改名）。"""
    name = f".{target.name}.b12-{secrets.token_hex(8)}.tmp"
    return target.parent / name


def _write_bytes_atomic(target: Path, data: bytes) -> None:
    """把一个临时文件写满并原子替换到目标路径（失败时清理临时文件）。"""
    temp = _temp_path(target)
    try:
        with open(temp, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(temp, stat.S_IMODE(target.stat().st_mode))
        except OSError:
            pass
        _atomic_replace(temp, target)
    finally:
        try:
            if temp.exists():
                temp.unlink()
        except OSError:
            pass


def _write_prepared(
    prepared: tuple[_PreparedFile, ...], root: Path
) -> None:
    """先写全部临时文件，再逐个原子替换；失败回滚已替换文件。"""
    temps: dict[Path, Path] = {}
    replaced: list[_PreparedFile] = []
    failure: _PatchError | None = None
    try:
        for item in prepared:
            _assert_target_unchanged(item, root)
            temp = _temp_path(item.target)
            with open(temp, "wb") as handle:
                handle.write(item.after)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(temp, stat.S_IMODE(item.target.stat().st_mode))
            except OSError:
                pass
            temps[item.target] = temp

        for item in prepared:
            _assert_target_unchanged(item, root)
            temp = temps[item.target]
            _atomic_replace(temp, item.target)
            replaced.append(item)
            del temps[item.target]
    except Exception as exc:  # noqa: BLE001 - 任何失败都必须回滚并转成工具错误
        rollback_errors: list[dict[str, str]] = []
        for item in reversed(replaced):
            try:
                _write_bytes_atomic(item.target, item.before)
            except Exception as rollback_exc:  # noqa: BLE001 - 回滚失败如实上报
                rollback_errors.append(
                    {"path": item.path, "error": str(rollback_exc)}
                )
        residual_paths = tuple(entry["path"] for entry in rollback_errors)
        rollback_ok = not residual_paths
        if isinstance(exc, _PatchError):
            failure = _PatchError(
                str(exc),
                code=exc.code,
                rolled_back=rollback_ok,
                residual_paths=residual_paths,
                rollback_errors=tuple(rollback_errors),
            )
        else:
            failure = _PatchError(
                f"应用补丁失败：{exc}",
                code="apply_failed",
                rolled_back=rollback_ok,
                residual_paths=residual_paths,
                rollback_errors=tuple(rollback_errors),
            )
    finally:
        for temp in temps.values():
            try:
                if temp.exists():
                    temp.unlink()
            except OSError:
                pass

    if failure is not None:
        raise failure


def _failure(
    message: str,
    *,
    code: str,
    rolled_back: bool = False,
    side_effect_state: str = "none",
    partial_changes: bool = False,
    retryable: bool | None = None,
    writes: int = 0,
    extra: dict[str, Any] | None = None,
) -> dict:
    """构造补丁失败的固定结构（明确声明副作用状态）。

    默认是「没有写入 / 已完整回滚」；回滚失败时必须由调用方显式传入
    ``side_effect_state="unknown"``、``partial_changes=True`` 与非零 writes，
    不能继续声称零副作用。
    """
    data: dict[str, Any] = {
        "error_code": code,
        "side_effect_state": side_effect_state,
        "partial_changes": partial_changes,
        "rolled_back": rolled_back,
        "writes": writes,
    }
    if retryable is not None:
        data["retryable"] = retryable
    if extra:
        data.update(extra)
    return fail(message, data)


def propose_patch(params: dict) -> dict:
    """只读解析并校验 unified diff，返回文件清单/增删行数/规范化预览。

    参数：params = {"patch": str}，patch 为 unified diff 文本。
    返回：成功时 data = {"applied": False, "writes": 0, "file_count", "files",
          "additions", "deletions", "hunks", "patch_bytes", "preview"}；
          files 每项含 path/hunks/additions/deletions/bytes_*/before_sha256/
          after_sha256。任何解析、边界或 hunk 校验失败返回 ok: false，且
          绝不写文件（``writes`` 为 0、``side_effect_state`` 为 none）。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")
    patch = checked.get("patch")
    if not isinstance(patch, str):
        return _failure(
            "patch 必须是字符串", code="invalid_params", extra={"writes": 0}
        )

    root = _workspace_root()
    try:
        parsed, prepared = _prepare(patch, root)
    except _PatchError as exc:
        return _failure(str(exc), code=exc.code, extra={"writes": 0})
    except Exception as exc:  # noqa: BLE001 - 工具不得向上抛异常
        return _failure(
            f"校验补丁失败：{exc}", code="internal_error", extra={"writes": 0}
        )

    data = {
        "applied": False,
        "writes": 0,
        "side_effect_state": "none",
        "partial_changes": False,
        "file_count": len(prepared),
        "files": _files_payload(prepared),
        "additions": parsed.additions,
        "deletions": parsed.deletions,
        "hunks": parsed.hunks,
        "patch_bytes": parsed.patch_bytes,
        "preview": _render_preview(parsed.files),
    }
    return ok(
        data,
        f"补丁可应用（预览，未写入）：{len(prepared)} 个文件，"
        f"+{parsed.additions} -{parsed.deletions}，{parsed.hunks} 个 hunk",
    )


def apply_patch(params: dict) -> dict:
    """原子应用工作区内的 unified diff；需真实审批（ask 模式）。

    参数：params = {"patch": str}；``confirm`` 参数不构成授权，任何哈希/
    路径/审批令牌字段都不被信任。ask 模式只消费真实审批上下文
    （``registry.approval_token_for``）提供的一次性令牌所对应的未过期
    预览绑定；同一补丁被预览两次也各用各的令牌，互不覆盖。令牌缺失、
    过期或目标集合/应用前哈希不匹配时返回 ``approval_binding_missing`` /
    ``approval_snapshot_changed``，不写任何文件并要求重新预览审批。
    返回：成功时 data = {"applied": True, "file_count", "files",
          "additions", "deletions", "hunks", "side_effect_state": "applied"}；
          files 每项含 before_sha256/after_sha256 与字节数。
          解析/hunk 校验/写入失败返回 ok: false、side_effect_state=none、
          partial_changes=false；写入中途失败会回滚已替换文件并在
          rolled_back 中如实报告结果。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")
    patch = checked.get("patch")
    if not isinstance(patch, str):
        return _failure("patch 必须是字符串", code="invalid_params")

    root = _workspace_root()
    join_base = workspace_base_path(root)
    mode = _permission_mode()
    approval_token = (
        _approval_token(ACTION_APPLY_PATCH)
        if mode == _config.PERMISSION_MODE_ASK
        else None
    )
    parsed: _ParsedPatch | None = None
    try:
        parsed = _parse_patch(patch, root, join_base)
        prepared = _prepare_from_parsed(parsed)
    except _PatchError as exc:
        if parsed is not None and mode == _config.PERMISSION_MODE_ASK:
            # 审批后快照已无法按原补丁计算：一并消费绑定，失败不得留下可复用授权。
            _discard_approval_binding(approval_token)
        return _failure(str(exc), code=exc.code, rolled_back=exc.rolled_back)
    except Exception as exc:  # noqa: BLE001 - 工具不得向上抛异常
        if parsed is not None and mode == _config.PERMISSION_MODE_ASK:
            _discard_approval_binding(approval_token)
        return _failure(f"校验补丁失败：{exc}", code="internal_error")

    paths = ", ".join(item.path for item in prepared)
    blocked = _permission_gate(ACTION_APPLY_PATCH, paths)
    if blocked is not None:
        return blocked

    # ask 模式：只认审批上下文里的令牌所对应的服务端预览快照。
    # 令牌一次性消费；缺失/过期/目标集合或哈希不一致都拒绝且不写盘。
    # 绝不按补丁摘要回退查找，模型参数里的令牌/哈希/路径都不被信任。
    if mode == _config.PERMISSION_MODE_ASK:
        binding, binding_error = _take_approval_binding(approval_token, prepared)
        if binding is None:
            if binding_error == "approval_snapshot_changed":
                message = (
                    "审批后的补丁快照已变化（目标路径、文件集合或应用前内容与"
                    "审批预览不一致），本次拒绝写入；请重新生成预览并再次审批"
                )
            else:
                message = (
                    "缺少与本次补丁完全匹配的审批令牌（未生成预览、已过期或已"
                    "使用），本次拒绝写入；请重新生成预览并再次审批"
                )
            return _failure(
                message,
                code=binding_error or "approval_binding_missing",
                retryable=True,
                extra={"requires_reapproval": True, "writes": 0},
            )

    try:
        _write_prepared(prepared, root)
    except _PatchError as exc:
        if exc.residual_paths:
            residual = "、".join(exc.residual_paths)
            return _failure(
                f"{exc}；回滚失败，以下文件可能保留新内容：{residual}",
                code=exc.code,
                rolled_back=False,
                side_effect_state="unknown",
                partial_changes=True,
                retryable=False,
                writes=len(exc.residual_paths),
                extra={
                    "residual_paths": list(exc.residual_paths),
                    "rollback_errors": [dict(entry) for entry in exc.rollback_errors],
                },
            )
        return _failure(
            str(exc),
            code=exc.code,
            rolled_back=exc.rolled_back,
            extra={"writes": 0},
        )
    except Exception as exc:  # noqa: BLE001 - 工具不得向上抛异常
        # 未经过 _write_prepared 的意外异常无法证明没有写入：按未知处理。
        return _failure(
            f"应用补丁失败：{exc}",
            code="apply_failed",
            rolled_back=False,
            side_effect_state="unknown",
            partial_changes=True,
            retryable=False,
            writes=len(prepared),
        )

    data = {
        "applied": True,
        "writes": len(prepared),
        "file_count": len(prepared),
        "files": _files_payload(prepared),
        "additions": parsed.additions,
        "deletions": parsed.deletions,
        "hunks": parsed.hunks,
        "patch_bytes": parsed.patch_bytes,
        "side_effect_state": "applied",
        "partial_changes": False,
        "rolled_back": False,
    }
    result = ok(
        data,
        f"已原子应用补丁：{len(prepared)} 个文件，"
        f"+{parsed.additions} -{parsed.deletions}，{parsed.hunks} 个 hunk",
    )
    records: list[dict[str, Any] | None] = []
    try:
        for item in prepared:
            records.append(
                _file_history.record_change(
                    item.target,
                    before=item.before,
                    after=item.after,
                    existed_before=True,
                    workspace_root=workspace_base_path(root),
                )
            )
        if any(isinstance(record, dict) for record in records):
            _file_history.attach_history_notices(result, records)
    except Exception:  # noqa: BLE001 - 历史记录失败不影响补丁结果
        pass
    return result


def build_tool_specs() -> tuple[Any, Any]:
    """构造 ``propose_patch`` / ``apply_patch`` 的 ToolSpec。

    注册表集成方（或测试）可循环调用 ``registry.register_tool(spec)``；
    本模块不修改 ``TOOL_REGISTRY``，避免与注册表模块产生导入环。
    """
    from .specs.base import ToolSpec, patch_capabilities_for_params

    patch_property = {
        "type": "string",
        "minLength": 1,
        "maxLength": MAX_PATCH_BYTES,
        "description": (
            "unified diff 文本（---/+++ 与 @@ hunk）；只允许修改已存在的 "
            "UTF-8 文本文件，路径必须位于工作区内"
        ),
    }
    propose = ToolSpec(
        name="propose_patch",
        capabilities=frozenset({"read_local"}),
        description=(
            "只读解析并校验工作区（workspace）内的受限 unified diff：仅允许修改"
            "已存在的 UTF-8 文本文件，路径必须在工作区内且不是符号链接/目录联接点；"
            f"补丁最多 {MAX_PATCH_BYTES} 字节、{MAX_FILES} 个文件、{MAX_HUNKS} 个 hunk、"
            f"单 hunk {MAX_HUNK_LINES} 行。返回文件清单、增删行数、前后 sha256 与"
            "规范化预览，不写入任何文件。用于诊断后先预览补丁。"
        ),
        parameters={
            "type": "object",
            "properties": {"patch": patch_property},
            "required": ["patch"],
            "additionalProperties": False,
        },
        handler=propose_patch,
        # 只读：只解析与读取目标文件，不修改工作区。
        mutating=False,
    )
    apply = ToolSpec(
        name="apply_patch",
        capabilities=frozenset({"write_workspace"}),
        capabilities_for=patch_capabilities_for_params,
        description=(
            "在工作区（workspace）内原子应用受限 unified diff：只允许修改已存在的"
            "UTF-8 文本文件，路径必须在工作区内且不是符号链接/目录联接点；"
            f"补丁最多 {MAX_PATCH_BYTES} 字节、{MAX_FILES} 个文件、{MAX_HUNKS} 个 hunk、"
            f"单 hunk {MAX_HUNK_LINES} 行。任一 hunk 上下文/校验/写入失败都会回滚全部"
            "文件，不留半截改动，并返回前后 sha256。属于 mutating 操作：readonly 拒绝，"
            "ask（默认）必须由真实用户审批，模型自行补 confirm 无效。"
        ),
        parameters={
            "type": "object",
            "properties": {"patch": patch_property},
            "required": ["patch"],
            "additionalProperties": False,
        },
        handler=apply_patch,
        mutating=True,
        confirm_required=True,
    )
    return propose, apply


__all__ = [
    "MAX_PATCH_BYTES",
    "MAX_FILES",
    "MAX_HUNKS",
    "MAX_HUNK_LINES",
    "MAX_FILE_BYTES",
    "APPROVAL_PREVIEW_MAX_DIFF",
    "APPROVAL_BINDING_TTL_SECONDS",
    "MAX_APPROVAL_BINDINGS",
    "APPROVAL_FALLBACK_MAX_PATHS",
    "APPROVAL_FALLBACK_MAX_PATH_CHARS",
    "ACTION_APPLY_PATCH",
    "propose_patch",
    "apply_patch",
    "approval_preview",
    "approval_fallback",
    "discard_approval_binding",
    "build_tool_specs",
]


split_facade(globals(), _patch_parse, _patch_approval)
