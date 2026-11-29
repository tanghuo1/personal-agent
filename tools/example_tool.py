"""示例工具：仅回显传入参数，用于证明新增工具只需登记注册表即可被内核调用。

不访问记忆层、模型或文件系统，保持极简实现。
"""
from . import fail, is_serializable, ok, validate_params


def echo_params(params: dict) -> dict:
    """原样回显参数字典，演示工具层最简实现。

    参数：params = dict，可为空字典；可含任意可 JSON 序列化的键值。
    返回：{"ok": bool, "data": dict, "message": str}；成功时 data 为回显的参数。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")
    if not is_serializable(checked):
        return fail("params 不可 JSON 序列化")
    return ok(dict(checked), "参数回显成功")
