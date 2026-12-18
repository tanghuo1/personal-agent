"""动态解析其他模块属性的小工具（拆分模块后保留 monkeypatch 语义）。

测试会把函数/常量 patch 到原模块（``cli.app`` / ``cli.render``）上；
拆到子模块的实现需要在调用时查找原模块上的属性，才能看到 patch。
"""

from __future__ import annotations

import importlib
import sys
from typing import Any, Callable


def module_attr(module_name: str, name: str) -> Any:
    """按模块名与属性名取值；模块尚未导入时先导入。"""
    module = sys.modules.get(module_name)
    if module is None:
        module = importlib.import_module(module_name)
    return getattr(module, name)


def delegated(module_name: str, name: str) -> Callable[..., Any]:
    """返回一个延迟转发的可调用对象：每次调用都重新取 ``module.name``。"""

    def _call(*args: Any, **kwargs: Any) -> Any:
        return module_attr(module_name, name)(*args, **kwargs)

    _call.__name__ = name
    return _call
