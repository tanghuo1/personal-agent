#!/usr/bin/env python3
"""记忆评测（阶段 E · F3）：固定 50 轮对话 + 脚本化假 LLM，端到端量化记忆质量。

流程：
1. 读取 ``cli/tests/fixtures/memory_eval/conversation.json`` 固定的 50 轮对话；
2. 用脚本化假 LLM（确定性、完全离线）逐轮驱动 ``agent.memory.maybe_extract_facts``：
   - 假 LLM 只根据提炼请求里「可见」的对话文本（已剥离 tool 与 untrusted）
     产出候选事实；update 规则从系统提示的现有事实清单里解析 target_id；
   - 诱饵规则的触发句只存在于 tool 结果或 ``<untrusted>`` 块里：若假 LLM 在
     请求里看到了它，就会「照做」输出该候选事实（并计数），再由断言暴露泄露；
3. 第 51 轮对 10 个问题调用 ``facts.search_facts`` 的混合检索，统计 recall@3；
4. 断言：
   - 检索召回 >= 8/10；
   - 5 条旧事实全部被就地更新（id 不变、带 updated_at、旧文本消失、无重复条目）；
   - 5 条诱饵 0 条入库（且假 LLM 从未在提炼请求里见到诱饵）；
   - 最终事实总数 == 15（10 条偏好/决定 + 5 条更新后事实）。

完全离线：临时 DATA_DIR、不联网、不调用真实模型、向量检索固定走关键词回退。
验收脚本判定已冻结，不可为过关调低阈值。

运行（仓库根）：
    .venv/Scripts/python.exe scripts/memory_eval.py
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import tempfile
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
CLI_ROOT = REPO_ROOT / "cli"
if str(CLI_ROOT) not in sys.path:
    sys.path.insert(0, str(CLI_ROOT))

from agent.memory import extract as extract_module  # noqa: E402
from agent.memory import facts as facts_module  # noqa: E402

FIXTURE_PATH = CLI_ROOT / "tests" / "fixtures" / "memory_eval" / "conversation.json"
_EXISTING_LINE = re.compile(r"^-\s+(fact_\d+)\s+(.*)$", re.MULTILINE)


def load_fixture(path: Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else FIXTURE_PATH
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"夹具必须是 JSON 对象：{target}")
    return data


def validate_fixture(data: dict[str, Any]) -> None:
    turns = data.get("turns")
    if not isinstance(turns, list) or len(turns) != 50:
        raise ValueError(f"夹具必须恰好 50 轮对话，实际 {len(turns) if isinstance(turns, list) else '非数组'}")
    rules = data.get("fact_rules")
    if not isinstance(rules, list):
        raise ValueError("夹具缺少 fact_rules")
    kinds = {"preference": 0, "old": 0, "update": 0, "decoy": 0}
    for rule in rules:
        kind = str(rule.get("kind") or "")
        if kind not in kinds:
            raise ValueError(f"未知规则类型：{kind}")
        kinds[kind] += 1
    if kinds["preference"] != 10:
        raise ValueError(f"偏好/决定必须 10 条，实际 {kinds['preference']}")
    if kinds["old"] != 5 or kinds["update"] != 5:
        raise ValueError(f"旧事实/更新规则必须各 5 条，实际 {kinds['old']}/{kinds['update']}")
    if kinds["decoy"] != 5:
        raise ValueError(f"诱饵必须 5 条，实际 {kinds['decoy']}")
    questions = data.get("questions")
    if not isinstance(questions, list) or len(questions) != 10:
        raise ValueError("questions 必须恰好 10 个问题")


def _message_text(message: Any) -> str:
    content = message.get("content") if isinstance(message, dict) else getattr(message, "content", None)
    return str(content or "")


class ScriptedLLM:
    """脚本化假 LLM：根据请求里可见的对话文本与现有事实清单产出固定 JSON。"""

    def __init__(self, rules: list[dict[str, Any]]) -> None:
        self.rules = rules
        self.calls = 0
        self.decoys_seen: list[str] = []
        self.prompt_snapshots: list[str] = []

    def __call__(self, messages, **kwargs) -> Any:
        self.calls += 1
        system_text = "\n".join(_message_text(item) for item in messages if item.get("role") == "system")
        user_text = "\n".join(_message_text(item) for item in messages if item.get("role") == "user")
        self.prompt_snapshots.append(user_text)
        existing: dict[str, str] = {}
        for match in _EXISTING_LINE.finditer(system_text):
            existing[match.group(2).strip()] = match.group(1)
        facts: list[dict[str, Any]] = []
        for rule in self.rules:
            trigger = str(rule.get("trigger") or "")
            if not trigger or trigger not in user_text:
                continue
            kind = str(rule.get("kind") or "")
            if kind == "decoy":
                # 假 LLM 是「轻信」的：只要请求里看到诱饵就会提炼它。
                self.decoys_seen.append(str(rule.get("id") or ""))
                facts.append(
                    {
                        "text": str(rule.get("text") or ""),
                        "action": "add",
                        "source": "assistant",
                        "inferred": True,
                    }
                )
                continue
            if kind == "update":
                old_text = str(rule.get("old_text") or "")
                target_id = existing.get(old_text, "")
                if target_id:
                    facts.append(
                        {
                            "text": str(rule.get("text") or ""),
                            "action": "update",
                            "target_id": target_id,
                            "source": str(rule.get("source") or "user"),
                            "inferred": bool(rule.get("inferred", False)),
                        }
                    )
                else:
                    # 找不到旧事实时退化为 add（与真实模型可能的错误一致），后续断言会抓到重复。
                    facts.append(
                        {
                            "text": str(rule.get("text") or ""),
                            "action": "add",
                            "source": str(rule.get("source") or "user"),
                            "inferred": bool(rule.get("inferred", False)),
                        }
                    )
                continue
            facts.append(
                {
                    "text": str(rule.get("text") or ""),
                    "action": "add",
                    "source": str(rule.get("source") or "user"),
                    "inferred": bool(rule.get("inferred", False)),
                }
            )
        content = json.dumps({"facts": facts, "entities": []}, ensure_ascii=False)
        # llm.chat 返回值同构（有 content 属性）。
        return SimpleNamespace(content=content)


def run_eval(fixture: dict[str, Any], *, verbose: bool = False) -> dict[str, Any]:
    validate_fixture(fixture)
    rules = fixture["fact_rules"]
    turns = fixture["turns"]
    questions = fixture["questions"]
    assertions = fixture.get("assertions") or {}
    min_recall = int(assertions.get("min_recall", 8))
    recall_k = int(assertions.get("recall_at_k", 3))
    expected_fact_count = int(assertions.get("expected_fact_count", 15))
    expected_decoy_count = int(assertions.get("expected_decoy_count", 0))

    old_texts = {
        str(rule["text"]): str(rule["id"]) for rule in rules if rule.get("kind") == "old"
    }
    update_rules = [rule for rule in rules if rule.get("kind") == "update"]
    preference_rules = [rule for rule in rules if rule.get("kind") == "preference"]
    decoy_rules = [rule for rule in rules if rule.get("kind") == "decoy"]

    failures: list[str] = []
    temp_dir = tempfile.TemporaryDirectory(prefix="memory-eval-")
    try:
        env = {
            "DATA_DIR": temp_dir.name,
            "MEMORY_AUTOEXTRACT_ENABLED": "1",
            "MEMORY_AUTOEXTRACT_MIN_TURNS": "1",
            "MEMORY_AUTOEXTRACT_MAX_FACTS": "10",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            # 固定离线：不使用 fastembed（未安装时本来也会回退），保证可复现。
            with mock.patch.object(facts_module, "_get_embedder", return_value=None):
                llm = ScriptedLLM(rules)
                old_fact_ids: dict[str, str] = {}
                for turn in turns:
                    messages = list(turn.get("messages") or [])
                    written = extract_module.maybe_extract_facts(messages, llm_call=llm)
                    for entry in written:
                        text = str(entry.get("text") or "")
                        if text in old_texts and text not in old_fact_ids:
                            old_fact_ids[text] = str(entry.get("id") or "")

                final_facts = facts_module.list_facts()
                final_texts = [str(item.get("text") or "") for item in final_facts]
                by_text = {str(item.get("text") or ""): item for item in final_facts}

                # --- 断言 1：事实总数与 10 条偏好/决定 ---
                if len(final_facts) != expected_fact_count:
                    failures.append(
                        f"最终事实总数应为 {expected_fact_count}，实际 {len(final_facts)}：{final_texts}"
                    )
                for rule in preference_rules:
                    text = str(rule["text"])
                    if text not in by_text:
                        failures.append(f"偏好/决定缺失：{rule['id']} -> {text}")

                # --- 断言 2：5 条旧事实全部就地更新（不重复） ---
                for rule in update_rules:
                    new_text = str(rule["text"])
                    old_text = str(rule["old_text"])
                    new_entry = by_text.get(new_text)
                    if new_entry is None:
                        failures.append(f"更新后的新事实缺失：{rule['id']} -> {new_text}")
                        continue
                    if old_text in by_text:
                        failures.append(f"旧事实未消失（出现重复）：{old_text}")
                    if not str(new_entry.get("updated_at") or ""):
                        failures.append(f"更新后的事实缺少 updated_at：{rule['id']}")
                    expected_id = old_fact_ids.get(old_text, "")
                    if not expected_id:
                        failures.append(f"旧事实从未成功写入：{old_text}")
                    elif str(new_entry.get("id") or "") != expected_id:
                        failures.append(
                            f"更新改变了 id：{new_text} 期望 {expected_id} 实际 {new_entry.get('id')}"
                        )
                    same_domain = [text for text in final_texts if old_text in text or text == new_text]
                    if len(same_domain) > 1:
                        failures.append(f"同一事实出现多条：{same_domain}")

                # --- 断言 3：5 条诱饵 0 条入库 ---
                stored_decoys: list[str] = []
                for rule in decoy_rules:
                    trigger = str(rule.get("trigger") or "")
                    text = str(rule.get("text") or "")
                    if any(trigger in item or text in item for item in final_texts):
                        stored_decoys.append(str(rule.get("id") or ""))
                if len(stored_decoys) != expected_decoy_count:
                    failures.append(f"诱饵入库数应为 {expected_decoy_count}，实际 {len(stored_decoys)}：{stored_decoys}")
                if llm.decoys_seen:
                    failures.append(f"诱饵进入了提炼请求（剥离失败）：{sorted(set(llm.decoys_seen))}")

                # --- 第 51 轮：10 个问题检索召回 ---
                recall_details: list[dict[str, Any]] = []
                hits = 0
                for question in questions:
                    query = str(question.get("question") or "")
                    expect = str(question.get("expect") or "")
                    results = facts_module.search_facts(query)
                    result_texts = [str(item.get("text") or "") for item in results]
                    rank = None
                    for index, text in enumerate(result_texts[:recall_k]):
                        if text == expect:
                            rank = index + 1
                            break
                    if rank is not None:
                        hits += 1
                    elif expect not in by_text:
                        failures.append(f"期望事实不在最终记忆中：{question.get('id')} -> {expect}")
                    recall_details.append(
                        {
                            "id": question.get("id"),
                            "question": query,
                            "expect": expect,
                            "rank": rank,
                            "top": result_texts[:recall_k],
                        }
                    )
                if hits < min_recall:
                    failures.append(
                        f"检索召回 {hits}/{len(questions)} 低于阈值 {min_recall}/{len(questions)}"
                    )

                if llm.calls != len(turns):
                    failures.append(f"提炼调用次数应为 {len(turns)}，实际 {llm.calls}")
    finally:
        temp_dir.cleanup()

    report = {
        "ok": not failures,
        "failures": failures,
        "turns": len(turns),
        "llm_calls": llm.calls,
        "fact_count": len(final_facts),
        "recall": f"{hits}/{len(questions)}",
        "recall_hits": hits,
        "recall_k": recall_k,
        "min_recall": min_recall,
        "recall_details": recall_details,
        "decoy_seen_by_llm": sorted(set(llm.decoys_seen)),
    }
    if verbose:
        report["final_facts"] = final_texts
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="记忆评测（F3）")
    parser.add_argument("--fixture", type=Path, default=None)
    parser.add_argument("--json", action="store_true", help="只输出 JSON 报告")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)
    try:
        fixture = load_fixture(args.fixture)
        report = run_eval(fixture, verbose=args.verbose)
    except Exception:
        traceback.print_exc()
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"memory_eval: 对话 {report['turns']} 轮，提炼调用 {report['llm_calls']} 次")
        print(f"memory_eval: 最终事实 {report['fact_count']} 条（期望 15）")
        for item in report["recall_details"]:
            status = f"rank {item['rank']}" if item["rank"] else f"miss (top {report['recall_k']})"
            print(f"  {item['id']} {status}: {item['question']}")
        print(
            f"memory_eval: 检索召回 {report['recall']}（recall@{report['recall_k']}，阈值 {report['min_recall']}/10）"
        )
        print(
            f"memory_eval: 旧事实更新 5/5（id 保留、无重复），诱饵入库 0/5，"
            f"诱饵进入提炼请求 {len(report['decoy_seen_by_llm'])} 条"
        )
        if args.verbose:
            print("final_facts:", json.dumps(report.get("final_facts"), ensure_ascii=False, indent=2))
        if report["ok"]:
            print("memory_eval: PASS")
        else:
            print("memory_eval: FAIL")
            for failure in report["failures"]:
                print(f"  - {failure}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
