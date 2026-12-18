"""F9 拆分子模块后的门面兼容辅助。

工具模块按职责拆到私有子模块后，原模块保留为门面并回填所有模块级符号，
使既有导入路径（``from tools import xxx_tool``、``from tools.xxx_tool import ...``）
保持不变；同时把门面上的属性赋值（测试里的 ``monkeypatch`` / ``mock.patch.object``）
同步到持有同一对象的子模块，避免拆分改变可打补丁性。
"""
from __future__ import annotations

import sys
import types
from typing import Any

_MISSING = object()


class _SplitModule(types.ModuleType):
    """支持把属性读写转发到子模块并同步 monkeypatch 的模块类型。"""

    def __getattribute__(self, name: str) -> Any:
        namespace = object.__getattribute__(self, "__dict__")
        owners = namespace.get("_SPLIT_OWNERS")
        if owners and name in owners:
            target, attr = owners[name]
            return getattr(target, attr)
        return super().__getattribute__(name)

    def __setattr__(self, name: str, value: Any) -> None:
        namespace = object.__getattribute__(self, "__dict__")
        owners = namespace.get("_SPLIT_OWNERS")
        if owners and name in owners:
            target, attr = owners[name]
            setattr(target, attr, value)
            return
        previous = namespace.get(name, _MISSING)
        super().__setattr__(name, value)
        if previous is _MISSING:
            return
        for module in namespace.get("_SPLIT_MODULES", ()):
            if module.__dict__.get(name, _MISSING) is previous:
                setattr(module, name, value)

    def __delattr__(self, name: str) -> None:
        namespace = object.__getattribute__(self, "__dict__")
        owners = namespace.get("_SPLIT_OWNERS")
        if owners and name in owners:
            target, attr = owners[name]
            delattr(target, attr)
            return
        previous = namespace.get(name, _MISSING)
        super().__delattr__(name)
        if previous is _MISSING:
            return
        for module in namespace.get("_SPLIT_MODULES", ()):
            if module.__dict__.get(name, _MISSING) is previous:
                delattr(module, name)


def split_facade(
    namespace: dict[str, Any],
    *modules: types.ModuleType,
    owners: dict[str, tuple[types.ModuleType, str]] | None = None,
) -> None:
    """把子模块的模块级符号回填到门面命名空间，并安装属性转发。

    参数：namespace 为门面模块的 ``globals()``；modules 为拆出的子模块；
          owners 为需要转发读写的可变状态名到 ``(持有模块, 属性名)`` 的映射。
    """
    module = sys.modules[namespace["__name__"]]
    owner_map = dict(owners or {})
    namespace["_SPLIT_MODULES"] = tuple(modules)
    namespace["_SPLIT_OWNERS"] = owner_map
    for sub in modules:
        for key, value in sub.__dict__.items():
            if key.startswith("__") or key in owner_map:
                continue
            if key not in namespace:
                namespace[key] = value
    module.__class__ = _SplitModule
