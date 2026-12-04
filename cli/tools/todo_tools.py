"""待办管理工具：新增、列出、完成待办，数据均经记忆层持久化。

注意：本文件的 add_todo 是工具函数，记忆层的同名函数以 _memory_add_todo 别名导入。
"""
from agent.memory import add_todo as _memory_add_todo
from agent.memory import load_todos as _memory_load_todos
from agent.memory import save_todos as _memory_save_todos

from . import fail, is_serializable, ok, validate_params

# 支持的待办状态
_VALID_STATUS = ("pending", "done")


def _load_todo_list() -> tuple[list[dict], str | None]:
    """读取记忆层待办列表，返回 (待办列表, 错误信息) 二元组。

    失败时返回空列表与错误说明，调用方只需检查错误信息。
    """
    try:
        todos = _memory_load_todos()
    except Exception as exc:
        return [], f"读取待办失败：{exc}"
    if not isinstance(todos, list):
        return [], "记忆层返回的待办列表格式无效"
    # 只保留字典条目，保证后续返回的 data 中不会出现不可预期类型
    return [item for item in todos if isinstance(item, dict)], None


def add_todo(params: dict) -> dict:
    """新增一条待办。

    参数：params = {"text": str}。
    返回：成功时 data 为新增的待办条目，失败时 data 为空字典。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    text = checked.get("text")
    if not isinstance(text, str) or not text.strip():
        return fail("text 必须是非空字符串")

    try:
        todo = _memory_add_todo(text.strip())
    except Exception as exc:
        return fail(f"新增待办失败：{exc}")

    if not isinstance(todo, dict) or not is_serializable(todo):
        return fail("记忆层返回的待办条目无效或不可序列化")
    return ok(todo, "待办已新增")


def list_todos(params: dict) -> dict:
    """列出待办，可按状态过滤。

    参数：params = {"status": str | None}；status 为 pending / done 或 None（不过滤）。
    返回：成功时 data = {"todos": [dict, ...], "count": int}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    status = checked.get("status")
    if status is None or status == "":
        status = None
    elif not isinstance(status, str) or status not in _VALID_STATUS:
        return fail("status 只能是 pending、done 或 None")

    todos, error = _load_todo_list()
    if error:
        return fail(error)

    if status is not None:
        todos = [item for item in todos if item.get("status") == status]
    if not is_serializable(todos):
        return fail("待办数据不可序列化")

    return ok({"todos": todos, "count": len(todos)}, "已列出待办")


def complete_todo(params: dict) -> dict:
    """将指定 id 的待办标记为完成；id 不存在时返回 ok: false。

    参数：params = {"id": str}。
    返回：成功时 data 为更新后的待办条目。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    todo_id = checked.get("id")
    if not isinstance(todo_id, str) or not todo_id.strip():
        return fail("id 必须是非空字符串")
    todo_id = todo_id.strip()

    todos, error = _load_todo_list()
    if error:
        return fail(error)

    target = None
    for item in todos:
        if item.get("id") == todo_id:
            target = item
            break
    if target is None:
        return fail(f"未找到 id 为 {todo_id} 的待办")

    target["status"] = "done"
    try:
        _memory_save_todos(todos)
    except Exception as exc:
        return fail(f"保存待办失败：{exc}")

    if not is_serializable(target):
        return fail("待办数据不可序列化")
    return ok(target, "待办已标记完成")
