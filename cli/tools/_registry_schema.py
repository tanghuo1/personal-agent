"""注册表参数 JSON Schema 校验辅助（registry 拆分）。"""
from __future__ import annotations

from typing import Any, Callable

# 基础 JSON Schema 类型检查器；bool 是 int 的子类，需显式排除。
_TYPE_CHECKS: dict[str, Callable[[Any], bool]] = {
    "string": lambda value: isinstance(value, str),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "boolean": lambda value: isinstance(value, bool),
    "array": lambda value: isinstance(value, list),
    "object": lambda value: isinstance(value, dict),
}
_TYPE_LABELS = {
    "string": "字符串",
    "number": "数字",
    "integer": "整数",
    "boolean": "布尔值",
    "array": "数组",
    "object": "对象",
}


def _validate_value(key: str, value: Any, prop: dict[str, Any]) -> list[str]:
    """按单个属性的 JSON Schema 校验取值，返回结构化错误列表。"""
    errors: list[str] = []
    expected = prop.get("type")
    checker = _TYPE_CHECKS.get(expected) if isinstance(expected, str) else None
    if checker is not None and not checker(value):
        label = (
            _TYPE_LABELS.get(expected, expected)
            if isinstance(expected, str)
            else str(expected)
        )
        return [f"参数 {key} 类型错误：应为{label}"]

    if "enum" in prop and value not in prop["enum"]:
        errors.append(f"参数 {key} 取值不合法：{value!r} 不在允许范围内")

    if isinstance(value, str):
        if "minLength" in prop and len(value) < prop["minLength"]:
            errors.append(f"参数 {key} 长度不足：至少 {prop['minLength']} 个字符")
        if "maxLength" in prop and len(value) > prop["maxLength"]:
            errors.append(f"参数 {key} 长度超限：最多 {prop['maxLength']} 个字符")

    if isinstance(value, list):
        if "minItems" in prop and len(value) < prop["minItems"]:
            errors.append(f"参数 {key} 条目数不足：至少 {prop['minItems']} 项")
        if "maxItems" in prop and len(value) > prop["maxItems"]:
            errors.append(f"参数 {key} 条目数超限：最多 {prop['maxItems']} 项")
        item_schema = prop.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                errors.extend(_validate_value(f"{key}[{index}]", item, item_schema))

    if isinstance(value, dict) and isinstance(prop.get("properties"), dict):
        for sub_key, sub_value in value.items():
            sub_schema = prop["properties"].get(sub_key)
            if isinstance(sub_schema, dict):
                errors.extend(_validate_value(f"{key}.{sub_key}", sub_value, sub_schema))

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in prop and value < prop["minimum"]:
            errors.append(f"参数 {key} 小于最小值 {prop['minimum']}")
        if "maximum" in prop and value > prop["maximum"]:
            errors.append(f"参数 {key} 大于最大值 {prop['maximum']}")
    return errors
