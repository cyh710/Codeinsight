"""执行计划归一（请求 0018）。

执行计划由会话模型在理解代码后通过 `propose_execution` 工具提出，
运行时只负责把它规范成固定形状并创建 `planned` 任务；真正执行前仍需
用户批准（ADR 0035 双重审批）。模型输出不完整时给最小可用值，不在这里
把一句普通问答误判成开发任务。
"""

from __future__ import annotations

from typing import Any


def normalize_plan(obj: Any, question: str = "") -> dict[str, Any]:
    """模型输出的计划 → 规范形状；缺字段给可用的最小值，丢弃未知字段。"""
    if not isinstance(obj, dict):
        obj = {}
    raw_files = obj.get("files")
    raw_risks = obj.get("risks")
    files = (
        list(
            dict.fromkeys(
                item.strip() for item in raw_files if isinstance(item, str) and item.strip()
            )
        )[:12]
        if isinstance(raw_files, list)
        else []
    )
    risks = (
        [item.strip() for item in raw_risks if isinstance(item, str) and item.strip()][:6]
        if isinstance(raw_risks, list)
        else []
    )
    approach = obj.get("approach")
    intent = obj.get("intent")
    return {
        "intent": str(intent or question or "").strip()[:300],
        "files": files,
        "approach": (str(approach).strip() if approach else "")[:1200],
        "risks": risks,
    }
