"""信息汇总工具：不调用模型，按确定性规则生成结构化摘要。

同时满足阶段 1 契约（topic / key_points / follow_ups）、阶段 3 增强（count）
与阶段 D 扩展（links / actions）；新增字段保持返回结构向后兼容。
"""
import re

from . import fail, ok, validate_params

# 主题展示上限，超出部分以省略号标注
_TOPIC_LIMIT = 40
# 触发“待跟进”标记的关键词
_FOLLOW_UP_HINTS = ("？", "?", "待", "需要", "跟进", "确认", "todo", "TODO")
# 没有显式跟进线索时的兜底提示
_DEFAULT_FOLLOW_UP = "请确认以上要点是否需要进一步处理"
# 链接识别与后续动作关键词（阶段 D 6.3）
_URL_PATTERN = re.compile(r"https?://[^\s，。；、）)]+", re.IGNORECASE)
_ACTION_HINTS = ("安排", "完成", "提交", "发送", "联系", "预约", "购买", "跟进", "确认", "检查", "整理")


def summarize_items(params: dict) -> dict:
    """汇总多条文本条目，输出主题、关键结论、待跟进项与条目数量。

    参数：params = {"items": [str, ...]}，items 为非空字符串列表。
    返回：{"ok": bool, "data": dict, "message": str}；
          成功时 data = {"topic": str, "key_points": [str],
                          "follow_ups": [str], "count": int,
                          "links": [str], "actions": [str]}。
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

    # 阶段 D：从条目中提取链接与后续动作，保持原有字段不变
    links: list[str] = []
    actions: list[str] = []
    for point in key_points:
        for url in _URL_PATTERN.findall(point):
            if url not in links:
                links.append(url)
        if any(hint in point for hint in _ACTION_HINTS):
            actions.append("执行：" + point)

    data = {
        "topic": topic,
        "key_points": key_points,
        "follow_ups": follow_ups,
        "count": len(items),
        "links": links,
        "actions": actions,
    }
    return ok(data, f"已汇总 {len(items)} 条文本")
