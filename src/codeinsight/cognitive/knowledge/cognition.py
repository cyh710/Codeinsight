"""轻量用户认知记录：可查看、修改、删除；不把阅读等同于掌握。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Sequence
from typing import Any

import numpy as np

CATEGORIES = (
    "explored_project",
    "explored_tech",
    "obstacle",
    "interest",
    "preference",
    "saved_topic",
    "learning_history",
    "custom",
)
CATEGORY_LABELS = {
    "explored_project": "探索过的项目",
    "explored_tech": "探索过的技术",
    "obstacle": "理解障碍",
    "interest": "关注方向",
    "preference": "解释偏好",
    "saved_topic": "保存的知识专题",
    "learning_history": "学习历史",
    "custom": "个人记录",
}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _normalize_key(value: str) -> str:
    return " ".join(value.strip().lower().split())[:120] or _hash(value)


def _loads(raw: Any, fallback: Any) -> Any:
    try:
        value = json.loads(raw or "null")
        return fallback if value is None else value
    except (TypeError, ValueError):
        return fallback


def _public(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    item = dict(row)
    item["evidence"] = _loads(item.pop("evidence_json", "[]"), [])
    item["metadata"] = _loads(item.pop("metadata_json", "{}"), {})
    item["category_label"] = CATEGORY_LABELS.get(str(item.get("category")), str(item.get("category")))
    return item


def _embedding(conn: sqlite3.Connection, cognition_id: int, text: str, embedder: Any) -> None:
    if embedder is None or not getattr(embedder, "enabled", False):
        return
    try:
        vectors = embedder.encode([text])
        if not vectors:
            return
        vec = np.asarray(vectors[0], dtype=np.float32)
        norm = np.linalg.norm(vec)
        if norm > 0:
            vec = vec / norm
        conn.execute(
            "INSERT INTO user_cognition_embedding(cognition_id, model_id, vec, text_sha256) VALUES (?,?,?,?) "
            "ON CONFLICT(cognition_id) DO UPDATE SET model_id=excluded.model_id, vec=excluded.vec, text_sha256=excluded.text_sha256",
            (cognition_id, embedder.model_id, vec.astype("<f4").tobytes(), _hash(text)),
        )
    except Exception:  # noqa: BLE001 —— 画像向量失败不影响记录保存
        pass


def upsert_record(
    conn: sqlite3.Connection,
    *,
    category: str,
    summary: str,
    detail: str = "",
    key: str | None = None,
    project_id: int | None = None,
    evidence: Sequence[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
    weight: float = 1.0,
    record_id: int | None = None,
    embedder: Any = None,
) -> dict[str, Any]:
    summary = summary.strip()
    if not summary:
        raise ValueError("认知记录摘要不能为空")
    if category not in CATEGORIES:
        raise ValueError(f"category 只能是：{', '.join(CATEGORIES)}")
    norm_key = _normalize_key(key or summary)
    project_key = int(project_id) if project_id is not None else 0
    if record_id is not None:
        existing = conn.execute("SELECT * FROM user_cognition WHERE id = ?", (record_id,)).fetchone()
        if existing is None:
            raise ValueError("认知记录不存在")
        merged_evidence = list(_loads(existing["evidence_json"], []))
        for item in evidence or []:
            if item not in merged_evidence:
                merged_evidence.append(item)
        merged_meta = {**_loads(existing["metadata_json"], {}), **(metadata or {})}
        conn.execute(
            "UPDATE user_cognition SET category=?, key=?, summary=?, detail=?, project_id=?, project_key=?, "
            "evidence_json=?, metadata_json=?, weight=?, updated_at=datetime('now') WHERE id = ?",
            (
                category,
                norm_key,
                summary,
                detail,
                project_id,
                project_key,
                json.dumps(merged_evidence, ensure_ascii=False),
                json.dumps(merged_meta, ensure_ascii=False),
                float(weight),
                record_id,
            ),
        )
        saved_id = int(record_id)
    else:
        existing = conn.execute(
            "SELECT * FROM user_cognition WHERE project_key = ? AND category = ? AND key = ?",
            (project_key, category, norm_key),
        ).fetchone()
        if existing is not None:
            merged_evidence = list(_loads(existing["evidence_json"], []))
            for item in evidence or []:
                if item not in merged_evidence:
                    merged_evidence.append(item)
            merged_meta = {**_loads(existing["metadata_json"], {}), **(metadata or {})}
            conn.execute(
                "UPDATE user_cognition SET summary=?, detail=CASE WHEN ?<>'' THEN ? ELSE detail END, "
                "evidence_json=?, metadata_json=?, weight=weight+?, updated_at=datetime('now') WHERE id = ?",
                (
                    summary,
                    detail,
                    detail,
                    json.dumps(merged_evidence, ensure_ascii=False),
                    json.dumps(merged_meta, ensure_ascii=False),
                    max(0.0, float(weight) - 1.0),
                    int(existing["id"]),
                ),
            )
            saved_id = int(existing["id"])
        else:
            cursor = conn.execute(
                "INSERT INTO user_cognition(project_id, project_key, category, key, summary, detail, "
                "evidence_json, metadata_json, weight) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    project_id,
                    project_key,
                    category,
                    norm_key,
                    summary,
                    detail,
                    json.dumps(list(evidence or []), ensure_ascii=False),
                    json.dumps(metadata or {}, ensure_ascii=False),
                    float(weight),
                ),
            )
            saved_id = int(cursor.lastrowid)
    _embedding(conn, saved_id, f"{CATEGORY_LABELS.get(category, category)}\n{summary}\n{detail}", embedder)
    conn.commit()
    row = conn.execute("SELECT * FROM user_cognition WHERE id = ?", (saved_id,)).fetchone()
    assert row is not None
    return _public(row)


def list_records(
    conn: sqlite3.Connection, *, project_id: int | None = None, category: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    where = ["(project_id IS NULL OR ? IS NULL OR project_id = ?)"]
    params: list[Any] = [project_id, project_id]
    if category:
        where.append("category = ?")
        params.append(category)
    params.append(limit)
    rows = conn.execute(
        f"SELECT * FROM user_cognition WHERE {' AND '.join(where)} ORDER BY updated_at DESC, id DESC LIMIT ?",
        params,
    ).fetchall()
    return [_public(row) for row in rows]


def delete_record(conn: sqlite3.Connection, record_id: int) -> bool:
    cursor = conn.execute("DELETE FROM user_cognition WHERE id = ?", (record_id,))
    conn.commit()
    return cursor.rowcount > 0


def search_records(
    conn: sqlite3.Connection,
    query: str,
    *,
    project_id: int | None = None,
    embedder: Any = None,
    limit: int = 4,
) -> list[dict[str, Any]]:
    """语义 + 关键词召回；没有向量时回退到词面匹配和近期记录。"""
    rows = conn.execute(
        "SELECT * FROM user_cognition WHERE (project_id IS NULL OR ? IS NULL OR project_id = ?) "
        "ORDER BY updated_at DESC LIMIT 200",
        (project_id, project_id),
    ).fetchall()
    if not rows:
        return []
    records = {int(row["id"]): row for row in rows}
    scores: dict[int, float] = {}
    words = [w for w in query.lower().split() if len(w) >= 2]
    if query.strip():
        for word in words:
            for row in rows:
                haystack = f"{row['summary']} {row['detail']} {row['category']}".lower()
                if word and word in haystack:
                    scores[int(row["id"])] = scores.get(int(row["id"]), 0.0) + 0.5
    if query.strip() and embedder is not None and getattr(embedder, "enabled", False):
        try:
            vectors = embedder.encode([query])
            if vectors:
                q = np.asarray(vectors[0], dtype=np.float32)
                qn = np.linalg.norm(q)
                if qn > 0:
                    q = q / qn
                for row in conn.execute(
                    "SELECT cognition_id, vec FROM user_cognition_embedding WHERE model_id = ?",
                    (embedder.model_id,),
                ).fetchall():
                    cid = int(row["cognition_id"])
                    if cid not in records:
                        continue
                    vec = np.frombuffer(row["vec"], dtype="<f4")
                    if vec.shape == q.shape:
                        scores[cid] = scores.get(cid, 0.0) + max(0.0, float(vec @ q)) * 2.0
        except Exception:  # noqa: BLE001 —— 降级到词面召回
            pass
    if not query.strip():
        ordered = [int(row["id"]) for row in rows[:limit]]
    else:
        if not scores:
            return []
        ordered = sorted(scores, key=lambda cid: -scores[cid])[:limit]
    result = []
    for cid in ordered:
        item = _public(records[cid])
        item["score"] = round(scores.get(cid, 0.0), 4)
        result.append(item)
    return result


def _embed_rows(conn: sqlite3.Connection, record_ids: Sequence[int], embedder: Any) -> None:
    """一次批量编码多条认知记录；失败静默，不影响记录保存。"""
    ids = list(dict.fromkeys(int(i) for i in record_ids))
    if not ids or embedder is None or not getattr(embedder, "enabled", False):
        return
    try:
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT * FROM user_cognition WHERE id IN ({marks}) ORDER BY id", ids
        ).fetchall()
        texts = [
            "\n".join(
                (
                    str(CATEGORY_LABELS.get(str(row["category"]), str(row["category"]))),
                    str(row["summary"]),
                    str(row["detail"] or ""),
                )
            )
            for row in rows
        ]
        vectors = embedder.encode(texts)
        if not vectors or len(vectors) != len(rows):
            return
        for row, raw in zip(rows, vectors, strict=True):
            vec = np.asarray(raw, dtype=np.float32)
            norm = np.linalg.norm(vec)
            if norm > 0:
                vec = vec / norm
            conn.execute(
                "INSERT INTO user_cognition_embedding(cognition_id, model_id, vec, text_sha256) VALUES (?,?,?,?) "
                "ON CONFLICT(cognition_id) DO UPDATE SET model_id=excluded.model_id, vec=excluded.vec, text_sha256=excluded.text_sha256",
                (
                    int(row["id"]),
                    embedder.model_id,
                    vec.astype("<f4").tobytes(),
                    _hash(str(row["summary"]) + str(row["detail"])),
                ),
            )
    except Exception:  # noqa: BLE001 —— 向量失败只降级到关键词召回
        return


def record_turn(
    conn: sqlite3.Connection,
    *,
    project_id: int,
    project_name: str,
    question: str,
    answer: Any,
    embedder: Any = None,
) -> None:
    """在一次成功回答后更新轻量记录；失败静默，不影响主流程。"""
    saved_ids: list[int] = []
    try:
        def remember(**kwargs: Any) -> None:
            saved_ids.append(int(upsert_record(conn, **kwargs)["id"]))

        remember(
            category="explored_project",
            key=f"project-{project_id}",
            summary=f"探索过项目「{project_name}」",
            detail=str(question)[:240],
            project_id=project_id,
            metadata={"project_name": project_name},
            weight=1.0,
        )
        response_kind = str(getattr(answer, "response_kind", "answer"))
        if response_kind == "rephrase":
            remember(
                category="obstacle",
                key=f"obstacle-{_hash(str(question)[:120])}",
                summary=f"在追问中需要重新解释：{str(question)[:120]}",
                detail="用户明确表示上一段解释仍难以理解，希望换一种表示方式。",
                project_id=project_id,
                metadata={"question": str(question)[:300]},
                weight=1.2,
            )
        preference_rules = [
            (("画图", "图示", "示意图", "画个图"), "偏好图示解释", "用户明确要求过用图说明"),
            (("用表", "表格"), "偏好表格对比", "用户明确要求过用表格说明"),
            (("例子", "举例"), "偏好具体例子", "用户希望用具体例子理解概念"),
            (("简单", "通俗", "听不懂", "看不懂", "小白"), "偏好更简单的解释", "用户希望降低术语密度或换更直白的说法"),
        ]
        for needles, summary, detail in preference_rules:
            if any(needle in str(question) for needle in needles):
                remember(
                    category="preference",
                    key=summary,
                    summary=summary,
                    detail=detail,
                    project_id=project_id,
                    metadata={"question": str(question)[:200]},
                    weight=1.3,
                )
        targets: list[dict[str, Any]] = []
        for field in ("learning_targets", "learning_entries", "knowledge_sources", "knowledge_links"):
            for item in getattr(answer, field, []) or []:
                target = item.get("target") if isinstance(item, dict) else None
                if isinstance(target, dict):
                    targets.append(target)
                elif isinstance(item, dict) and item.get("topic_id"):
                    targets.append(item)
        seen: set[str] = set()
        for target in targets:
            topic_id = str(target.get("topic_id") or "")
            title = str(target.get("title") or "").strip()
            if not topic_id or topic_id in seen or not title:
                continue
            seen.add(topic_id)
            remember(
                category="explored_tech",
                key=topic_id,
                summary=title,
                detail="在对话中查看或引用的知识资料",
                project_id=project_id,
                metadata={"topic_id": topic_id, "href": target.get("href", f"/learn/{topic_id}")},
                weight=1.0,
            )
            if len(seen) >= 4:
                break
        if saved_ids and embedder is not None:
            _embed_rows(conn, saved_ids, embedder)
            conn.commit()
    except (sqlite3.Error, ValueError, TypeError):
        return


def preference_summary(records: Sequence[dict[str, Any]]) -> str:
    """把偏好/障碍压缩成给模型的一句背景提示，避免把原始记录变成指令。"""
    lines = []
    for record in records:
        label = record.get("category_label") or record.get("category")
        lines.append(f"- {label}：{record.get('summary', '')} {record.get('detail', '')}".strip())
    return "\n".join(lines)
