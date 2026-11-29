"""工具层公共辅助：统一返回结构与轻量参数校验。

各工具文件只依赖本模块提供的小工具，不引入模型层或编排层。
"""
from __future__ import annotations

import json
from typing import Any


def ok(data: dict, message: str) -> dict:
    """构造成功结果，固定为 {"ok": True, "data": data, "message": message}。"""
    return {"ok": True, "data": data, "message": message}


def fail(message: str) -> dict:
    """构造失败结果，data 固定为空字典，message 说明原因。"""
    return {"ok": False, "data": {}, "message": message}


def is_serializable(value: Any) -> bool:
    """判断待返回的数据能否被 JSON 序列化。"""
    try:
        json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return False
    return True


def validate_params(params: Any) -> tuple[dict | None, str | None]:
    """校验顶层参数类型，返回 (参数字典, 错误信息) 二元组。"""
    if not isinstance(params, dict):
        return None, "params 必须是 dict 类型"
    return params, None
