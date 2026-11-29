"""笔记保存工具：将用户笔记以待办条目形式写入记忆层。"""
from agent.memory import add_todo as _memory_add_todo

from . import fail, is_serializable, ok, validate_params


def save_note(params: dict) -> dict:
    """保存一条笔记，内部调用记忆层的 add_todo 完成持久化。

    参数：params = {"text": str}。
    返回：{"ok": bool, "data": dict, "message": str}；
          成功时 data 为保存后的待办条目（id / text / created_at / status）。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    text = checked.get("text")
    if not isinstance(text, str) or not text.strip():
        return fail("text 必须是非空字符串")

    try:
        todo = _memory_add_todo(text.strip())
    except Exception as exc:  # 记忆层异常转换为工具错误，不向上抛出
        return fail(f"保存笔记失败：{exc}")

    if not isinstance(todo, dict) or not is_serializable(todo):
        return fail("记忆层返回的待办条目无效或不可序列化")
    return ok(todo, "笔记已保存为待办")
