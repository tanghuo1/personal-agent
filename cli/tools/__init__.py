"""工具层公共辅助：统一返回结构与轻量参数校验。

各工具文件只依赖本模块提供的小工具，不引入模型层或编排层。

阶段 3 评估说明（3.3.1 第 4 项「网页信息接入」，可选）：本版不实现。
原因：需要额外 HTTP 依赖与 HTML 正文抽取/清洗逻辑，当前阶段没有稳定的网页抓取需求，
提前引入会扩大依赖面并增加失败路径。后续接入点：新增 tools/web_fetch.py，
实现 web_fetch(params) -> {"ok", "data", "message"}（data 含 title / summary / url），
再在 tools/registry.py 的 TOOL_REGISTRY 登记一条 ToolSpec 即可，无需修改内核节点。
"""
from __future__ import annotations

import json
from typing import Any


def ok(data: dict, message: str) -> dict:
    """构造成功结果。

    参数：data 为可 JSON 序列化的字典，message 为可读说明。
    返回：{"ok": True, "data": data, "message": message}。
    """
    return {"ok": True, "data": data, "message": message}


def fail(message: str, data: dict | None = None) -> dict:
    """构造失败结果。

    参数：message 为失败原因说明；data 可选，携带结构化失败证据
          （例如超时/非 0 退出的 exit_code、stdout、stderr）。
    返回：{"ok": False, "data": data 或 {}, "message": message}。
    """
    return {"ok": False, "data": data if data is not None else {}, "message": message}


def is_serializable(value: Any) -> bool:
    """判断待返回的数据能否被 JSON 序列化。

    参数：value 为任意待返回值。
    返回：可序列化返回 True，否则 False。
    """
    try:
        json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return False
    return True


def validate_params(params: Any) -> tuple[dict | None, str | None]:
    """校验顶层参数类型。

    参数：params 为工具收到的原始入参。
    返回：(params 字典, None) 或 (None, 错误说明)。
    """
    if not isinstance(params, dict):
        return None, "params 必须是 dict 类型"
    return params, None
