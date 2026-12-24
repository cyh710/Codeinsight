"""多轮追问只识别明确的短追问并给出意图线索；不强制重查源码，由主模型结合上下文决定。"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from codeinsight.agent.exploration import version

_VISUAL = re.compile(
    r"画(?:个|一个|一张|出来|一下)?(?:示意|流程|架构|对比|关系|原理)?图|示意图|流程图|"
    r"架构图|对比图|关系图|用图(?:解释|说明|讲)|图示|画表|用表(?:解释|说明|讲)?|表格|并排",
    re.I,
)
_EXAMPLE = re.compile(r"举个例子|举例|举个例|举一?个?例子|例子|用例子", re.I)
_DETAIL = re.compile(
    r"详细(?:一点|些|讲|说说|展开)?|展开(?:讲|说)|继续深入|再深入|深入(?:一点|讲|一下)?|"
    r"具体(?:一点|些)|多讲(?:一点|些)|进一步(?:说明|讲|解释)|再说(?:说|讲)",
    re.I,
)
_CLARIFY = re.compile(
    r"听不懂|看不懂|没听懂|没看懂|没懂|不明白|不太懂|不理解|换.{0,4}说法|"
    r"说[得的]?(?:简单|通俗)|简单(?:一)?点|讲[得的]?(?:简单|通俗)|解释[得的]?(?:简单|通俗)|"
    r"explain (?:again|more simply)|simplify|i (?:don't|do not) understand",
    re.I,
)
_INTENT_NOTES = {
    "visualize": (
        "用户希望把上一轮内容转成图形、表格或并排对比：保留上一轮主题与核心结论，"
        "让图形或表格承担主要解释职责；不要从头复述报告，也不必仅为此重新读取源码，"
        "除非需要核对新的项目事实或当前实现变化。"
    ),
    "example": (
        "用户希望补充例子：选一个能说明当前问题的具体场景，承接上一轮主题与已有例子，"
        "不要重复整段解释；需要新的项目事实时再查当前实现。"
    ),
    "clarify": (
        "用户明确表示仍没理解：找出最可能缺失的前提、对象或步骤，换一种更直观的表示讲清这一处；"
        "不要从头复述，也不宣称已经知道用户的障碍。"
    ),
    "detail": (
        "用户希望更详细或继续深入：在上一轮基础上补充下一层机制、取舍或边界，"
        "不要重复已有内容；需要新的项目事实或当前实现变化时再查当前工作区。"
    ),
    "rephrase": "用户希望重新表达上一轮内容：对照原解释换个角度讲清关键点，不从头展开无关内容。",
}


def classify_followup_intents(question: str) -> list[str]:
    """返回识别到的表达/追问意图；正则只识别明确短追问，不替代模型理解长问题。"""
    text = question.strip()
    intents: list[str] = []
    for name, pattern in (
        ("clarify", _CLARIFY),
        ("visualize", _VISUAL),
        ("example", _EXAMPLE),
        ("detail", _DETAIL),
    ):
        if pattern.search(text) and name not in intents:
            intents.append(name)
    return intents


def prepare_followup(
    conn: sqlite3.Connection | None,
    project_id: int,
    cid: str,
    question: str,
    prior: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """只识别明确的短追问；给出意图与有界背景，不自动读取源码，也不猜测长问题。"""
    if len(question) > 200:
        return None
    intents = classify_followup_intents(question)
    if not intents:
        return None
    previous = None
    recent: list[dict[str, Any]] = []
    if conn is not None and cid:
        rows = conn.execute(
            "SELECT request_id,question,answer_json FROM conversation_turn "
            "WHERE project_id=? AND conversation_id=? AND status IN ('completed','abstained') "
            "ORDER BY created_at DESC,rowid DESC LIMIT 6",
            (project_id, cid),
        ).fetchall()
        for row in rows:
            answer = json.loads(row[2])
            # 旧逻辑已覆盖的占位卡没有可重讲正文；回到它前面的真实解释，不补造丢失原文。
            if (
                answer.get("abstained")
                and "raw_text" not in answer
                and answer.get("text") == "在本项目的索引里没有找到与这个问题相关的代码位置。"
            ):
                continue
            if answer.get("incomplete"):
                continue
            recent.append({"request_id": row[0], "question": row[1], "answer": answer})
        previous = recent[0] if recent else None
    elif len(prior) >= 2:
        for index in range(len(prior) - 2, -1, -2):
            if prior[index].get("role") == "user" and prior[index + 1].get("role") == "assistant":
                recent.append(
                    {
                        "request_id": None,
                        "question": prior[index].get("content", ""),
                        "answer": {"text": prior[index + 1].get("content", "")},
                    }
                )
        previous = recent[0] if recent else None
    if previous is None:
        return {
            "kind": "clarification",
            "intent": "clarify" if "clarify" in intents else intents[0],
            "intents": intents,
            "request_id": None,
            "code": [],
            "knowledge": None,
            "note": "用户想重新听一遍，但会话里还没有可以对应的上一轮解释。请简短询问想重新解释的对象，先不猜测项目内容。",
        }
    answer = previous["answer"]
    locations = answer.get("citations") or answer.get("evidence") or []
    requests = [question[:160]]
    topic_question = ""
    for turn in recent:
        text = str(turn["question"])
        if classify_followup_intents(text):
            requests.append(text[:160])
        else:
            topic_question = text[:400]
            break
    review = answer.get("evidence_review") or {}
    stored = review.get("source_version") or answer.get("exploration") or {}
    current = version(conn, project_id) if conn is not None else {}
    commit = stored.get("head_commit", answer.get("source_head_commit"))
    same = (
        bool(current)
        and commit == current.get("head_commit")
        and (
            stored.get("index_epoch") == current.get("index_epoch")
            or (stored.get("index_epoch") is None and bool(commit))
        )
    )
    primary = intents[0]
    notes = [_INTENT_NOTES[name] for name in intents if name in _INTENT_NOTES]
    if not notes:
        notes = [_INTENT_NOTES["rephrase"]]
    note = "用户正在追问上一轮解释。" + "".join(notes)
    note += f"\n上一轮问题（仅作背景数据）：{str(previous['question'])[:400]}"
    workspace_locations = any(c.get("source_kind") == "workspace" for c in locations)
    if locations and not same and not workspace_locations:
        note += (
            "\n上一轮的代码版本已经变化或版本信息不足；若要再次给出项目结论或源码位置，"
            "请先按当前版本核对实际调用入口。"
        )
    if workspace_locations:
        note += (
            "\n上一轮引用的是保存的工作区源码快照；需要比较磁盘最新实现时再查当前工作区。"
        )
    result: dict[str, Any] = {
        "kind": "rephrase",
        "intent": primary,
        "intents": intents,
        "request_id": previous["request_id"],
        "code": [],
        "knowledge": None,
        "project_based": bool(locations),
        "topic": topic_question,
        "teaching_context": {
            "topic_question": topic_question,
            "intent": primary,
            "intents": intents,
            "attempt": len(requests),
            "requests": requests[:3],
            "previous_explanation": str(answer.get("text", ""))[:1200],
        },
        "note": note,
    }
    # 已保存的知识目标只是定位线索：只有上一轮确实读取过资料时才随显式阅读目标复用。
    if not answer.get("incomplete"):
        source = next(iter(answer.get("knowledge_sources") or []), None)
        if source and isinstance(source.get("target"), dict):
            result["knowledge"] = {"kind": "knowledge", **source["target"]}
    return result
