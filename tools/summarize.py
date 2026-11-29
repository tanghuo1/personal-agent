"""信息汇总工具：不调用模型，按确定性规则生成结构化摘要。

同时满足阶段 1 契约（topic / key_points / follow_ups）与阶段 3 增强（count）。
"""
from . import fail, ok, validate_params

# 主题展示上限，超出部分以省略号标注
_TOPIC_LIMIT = 40
# 触发“待跟进”标记的关键词
_FOLLOW_UP_HINTS = ("？", "?", "待", "需要", "跟进", "确认", "todo", "TODO")
# 没有显式跟进线索时的兜底提示
_DEFAULT_FOLLOW_UP = "请确认以上要点是否需要进一步处理"


def summarize_items(params: dict) -> dict:
    """汇总多条文本条目，输出主题、关键结论、待跟进项与条目数量。

    参数：params = {"items": [str, ...]}，items 为非空字符串列表。
    返回：{"ok": bool, "data": dict, "message": str}；
          成功时 data = {"topic": str, "key_points": [str],
                          "follow_ups": [str], "count": int}。
    """
    checked, error = validate_params(params)
    if error or checked is None:
        return fail(error or "params 必须是 dict 类型")

    items = checked.get("items")
    if not isinstance(items, list):
        return fail("items 必须是字符串列表")
    if not items:
        return fail("items 不能为空")

    key_points: list[str] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, str):
            return fail(f"items 第 {index} 项必须是字符串")
        text = item.strip()
        if not text:
            return fail(f"items 第 {index} 项不能为空字符串")
        key_points.append(text)

    # 主题取首条要点，过长时截断标注
    first = key_points[0]
    topic = first if len(first) <= _TOPIC_LIMIT else first[:_TOPIC_LIMIT] + "…"

    # 含疑问或行动线索的条目生成跟进项，否则给出通用提示
    follow_ups = [
        "跟进：" + point
        for point in key_points
        if any(hint in point for hint in _FOLLOW_UP_HINTS)
    ]
    if not follow_ups:
        follow_ups = [_DEFAULT_FOLLOW_UP]

    data = {
        "topic": topic,
        "key_points": key_points,
        "follow_ups": follow_ups,
        "count": len(items),
    }
    return ok(data, f"已汇总 {len(items)} 条文本")
