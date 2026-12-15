"""系统凭据库封装（任务书 S4）。

所有敏感配置（邮箱密码、API Key 等）都可通过 ``secret://<名称>`` 引用，
由本模块统一从系统 keyring 读取，避免明文落在 ``.env`` 或仓库文件里。

约定：
- keyring 的 service 名固定为 ``personal-agent``；
- ref 形如 ``secret://mail/qq``，去掉 ``secret://`` 前缀后作为 keyring 的 username；
- keyring 后端不可用（未安装或调用抛异常）时不崩溃：``get_secret`` 返回 None，
  ``set_secret`` / ``delete_secret`` 返回 False，并且只在首次失败时 warning 一次。
"""

from __future__ import annotations

import json
import logging

try:  # keyring 缺失时仍允许导入本模块（调用方降级为「未配置」）
    import keyring
    from keyring.errors import KeyringError
except Exception:  # noqa: BLE001 - 可选依赖缺失属预期降级
    keyring = None  # type: ignore[assignment]
    KeyringError = Exception  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

SERVICE_NAME = "personal-agent"
SECRET_PREFIX = "secret://"
# 记录已保存名称的索引项（keyring 无通用列举接口），只存名称、不存值。
_INDEX_USERNAME = "__secrets_index__"

# 模块级标记：后端不可用时只警告一次，避免每次读取都刷日志。
_warned_backend = False
# 运行期登记过的已解析密钥值：日志脱敏过滤器据此把明文替换成 ***。
_KNOWN_VALUES: set[str] = set()


def register_secret_value(value: str) -> None:
    """登记一个已解析的密钥值，供日志全局脱敏使用（空值忽略）。"""
    if isinstance(value, str) and value:
        _KNOWN_VALUES.add(value)


def known_secret_values() -> tuple[str, ...]:
    """返回运行期登记过的全部密钥值（副本元组）。"""
    return tuple(_KNOWN_VALUES)


def _warn_backend_once(exc: object) -> None:
    """后端不可用只记录一次 warning。"""
    global _warned_backend
    if _warned_backend:
        return
    _warned_backend = True
    logger.warning("系统凭据库不可用，secret:// 引用暂时无法解析：%s", exc)


def _username(ref: str) -> str:
    """把 ``secret://xxx`` ref 归一化为 keyring username；无前缀时原样返回。"""
    text = (ref or "").strip()
    if text.startswith(SECRET_PREFIX):
        text = text[len(SECRET_PREFIX) :]
    return text


def _load_index() -> list[str]:
    """读取名称索引（失败时返回空列表，绝不影响主流程）。"""
    if keyring is None:
        return []
    try:
        raw = keyring.get_password(SERVICE_NAME, _INDEX_USERNAME)
    except Exception:  # noqa: BLE001 - 索引读取失败不阻塞凭据读取
        return []
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, str) and item]


def _save_index(names: list[str]) -> None:
    """尽力保存名称索引；失败时静默忽略（凭据本身已写入）。"""
    if keyring is None:
        return
    try:
        keyring.set_password(
            SERVICE_NAME, _INDEX_USERNAME, json.dumps(names, ensure_ascii=False)
        )
    except Exception:  # noqa: BLE001 - 索引失败不影响主流程
        return


def get_secret(ref: str) -> str | None:
    """按 ref 读取凭据；后端不可用或不存在时返回 None。"""
    username = _username(ref)
    if not username:
        return None
    if keyring is None:
        _warn_backend_once("未安装 keyring")
        return None
    try:
        value = keyring.get_password(SERVICE_NAME, username)
    except Exception as exc:  # noqa: BLE001 - 后端异常降级为未配置
        _warn_backend_once(exc)
        return None
    if value:
        register_secret_value(value)
    return value


def set_secret(ref: str, value: str) -> bool:
    """保存凭据；成功返回 True，后端不可用/异常返回 False。"""
    username = _username(ref)
    if not username or value is None:
        return False
    if keyring is None:
        _warn_backend_once("未安装 keyring")
        return False
    try:
        keyring.set_password(SERVICE_NAME, username, value)
    except Exception as exc:  # noqa: BLE001 - 后端异常返回 False
        _warn_backend_once(exc)
        return False
    names = _load_index()
    if username not in names:
        names.append(username)
        _save_index(names)
    return True


def delete_secret(ref: str) -> bool:
    """删除凭据；成功返回 True，后端不可用/异常返回 False。"""
    username = _username(ref)
    if not username:
        return False
    if keyring is None:
        _warn_backend_once("未安装 keyring")
        return False
    try:
        keyring.delete_password(SERVICE_NAME, username)
    except Exception as exc:  # noqa: BLE001 - 后端异常返回 False
        _warn_backend_once(exc)
        return False
    names = _load_index()
    if username in names:
        names = [item for item in names if item != username]
        _save_index(names)
    return True


def list_secret_names() -> list[str]:
    """列出已保存的凭据名称（只返回名称，按写入顺序）。"""
    return _load_index()


def resolve_secret(value: str) -> str:
    """解析配置值：以 ``secret://`` 开头时从 keyring 取明文，否则原样返回。

    引用的凭据不存在或后端不可用时返回空字符串（按未配置处理），
    不把 ``secret://`` 引用本身当作密码/密钥使用。
    """
    if not isinstance(value, str) or not value.startswith(SECRET_PREFIX):
        return value
    resolved = get_secret(value)
    if resolved is None:
        logger.warning("凭据引用无法解析：%s", value)
        return ""
    return resolved


__all__ = [
    "SERVICE_NAME",
    "SECRET_PREFIX",
    "get_secret",
    "set_secret",
    "delete_secret",
    "list_secret_names",
    "resolve_secret",
    "register_secret_value",
    "known_secret_values",
]
