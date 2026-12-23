"""联网工具、统一知识库与认知记录的后端回归测试（全部离线）。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from codeinsight.agent.context import ContextBudget
from codeinsight.agent.runtime import AgentRuntime
from codeinsight.agent.tool import ToolContext, ToolRegistry
from codeinsight.agent.tools import ToolServices
from codeinsight.agent.tools_web import ReadWebpageTool, WebSearchTool
from codeinsight.api.app import create_app
from codeinsight.cognitive.concepts.library_loader import get_learning_library
from codeinsight.cognitive.knowledge import cognition, store
from codeinsight.cognitive.knowledge.service import KnowledgeHub
from codeinsight.cognitive.knowledge.tools import build_knowledge_tools
from codeinsight.config import settings
from codeinsight.llm.provider import StreamChunk, ToolCall
from codeinsight.storage.sqlite import db_path, open_sqlite, reserve_project_id
from codeinsight.web import deepseek


@pytest.fixture
def project(conn):
    pid = reserve_project_id(conn)
    conn.execute(
        "INSERT INTO project(id, name, root_path) VALUES (?,?,?)",
        (pid, "demo-project", str(Path.cwd())),
    )
    conn.commit()
    return pid


@pytest.fixture
def hub(conn):
    disabled = SimpleNamespace(enabled=False, model_id="none@0", dim=0)
    return KnowledgeHub(conn, library=get_learning_library(), embedder=disabled)


class FakeResponse:
    def __init__(self, status_code: int, payload: object = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload, ensure_ascii=False) if payload else "")

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeWeb:
    available = True

    def __init__(self):
        self.searched: list[tuple[str, int]] = []
        self.fetched: list[str] = []

    async def search(self, query, *, count=5, ori_question=None, need_content=False):
        self.searched.append((query, count))
        return [
            {
                "title": "DeepSeek API Docs",
                "url": "https://api-docs.deepseek.com/zh-cn/",
                "snippet": "官方文档摘要",
                "summary": "DeepSeek 官方 API 文档",
                "content": "",
                "site_name": "DeepSeek",
                "site_icon": "",
                "date": "2026-01-01",
                "authority": 1,
                "rerank_score": 0.9,
            }
        ]

    async def fetch(self, url):
        self.fetched.append(url)
        return {
            "url": url,
            "title": "Example Page",
            "content": "# Example\n\n这是外部网页正文，包含 [链接](https://example.com/more)。",
        }


# ── DeepSeek Search / Fetch 客户端 ─────────────────────────────


async def test_deepseek_web_service_payload_and_normalization(monkeypatch):
    calls = []

    async def fake_request(method, url, **kwargs):
        calls.append((method, url, kwargs["json"]))
        if url.endswith("/tools/search"):
            return FakeResponse(
                200,
                {
                    "results": [
                        {
                            "title": "T",
                            "url": "https://example.com/a",
                            "snippet": "S",
                            "summary": "SUM",
                            "site_name": "Site",
                            "content": "hidden",
                        },
                        {"title": "bad", "url": "javascript:alert(1)"},
                    ]
                },
            )
        return FakeResponse(200, {"title": "Page", "content": "Hello world"})

    monkeypatch.setattr(deepseek, "request_with_retry", fake_request)
    service = deepseek.DeepSeekWebService(
        api_key="sk-test", base_url="https://api.deepseek.com/v1/", timeout_s=10
    )
    results = await service.search("DeepSeek 文档", count=3, ori_question="问题")
    assert len(results) == 1 and results[0]["url"] == "https://example.com/a"
    assert results[0]["content"] == ""
    assert calls[0][2] == {
        "query": "DeepSeek 文档",
        "count": 3,
        "need_content": False,
        "ori_question": "问题",
    }
    assert calls[0][2]["need_content"] is False
    page = await service.fetch("https://example.com/a")
    assert page["title"] == "Page" and calls[1][2] == {"url": "https://example.com/a"}


async def test_deepseek_web_service_error_mapping_and_validation(monkeypatch):
    async def bad_request(*args, **kwargs):
        return FakeResponse(401, text="unauthorized")

    monkeypatch.setattr(deepseek, "request_with_retry", bad_request)
    service = deepseek.DeepSeekWebService(api_key="sk-bad", base_url="https://x/v1")
    with pytest.raises(deepseek.WebSearchError) as info:
        await service.search("q")
    assert info.value.code == "web_auth" and info.value.status == 401
    with pytest.raises(deepseek.WebSearchError) as bad_url:
        await service.fetch("ftp://example.com")
    assert bad_url.value.code == "bad_request"
    with pytest.raises(deepseek.WebSearchError):
        await service.search("x" * 129)
    with pytest.raises(deepseek.WebSearchError):
        await service.search("ok", count=0)


def test_web_config_key_resolution_layers(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_base_url", "https://api.deepseek.com/v1")
    monkeypatch.delenv("CI_WEB_SEARCH_API_KEY", raising=False)
    # 复用 models.json 中官方 DeepSeek 供应商密钥
    from codeinsight.llm.profiles import ModelProvider, ProviderModel, save_model_settings

    provider = ModelProvider(
        id="p1",
        name="DeepSeek",
        protocol="openai",
        base_url="https://api.deepseek.com/v1",
        api_key="sk-model",
        models=(ProviderModel("m1", "deepseek-chat", "deepseek-chat"),),
    )
    save_model_settings(tmp_path, [provider], {"provider_id": "p1", "model_id": "m1"})
    public = deepseek.public_web_settings(tmp_path)
    assert public["available"] is True and public["key_source"] == "model"
    assert "sk-model" not in json.dumps(public)
    # 独立密钥优先
    deepseek.save_web_config(
        tmp_path,
        deepseek.WebConfig(enabled=True, api_key="sk-dedicated", reuse_deepseek_key=True),
    )
    assert deepseek.public_web_settings(tmp_path)["key_source"] == "dedicated"


# ── Agent 联网工具 ─────────────────────────────────────────────


async def test_web_tools_return_sources_and_cache_page(conn, project):
    fake = FakeWeb()
    services = ToolServices(
        conn=conn,
        project_id=project,
        repo_root=str(Path.cwd()),
        budget=ContextBudget(),
        web_service=fake,
    )
    tools = ToolRegistry([WebSearchTool(services), ReadWebpageTool(services)])
    assert set(tools.names) == {"web_search", "read_webpage"}
    ctx = ToolContext(project_id=project, repo_root=".", conversation_id="", question="")
    result = await tools.get("web_search").run({"query": "DeepSeek 文档"}, ctx)
    assert result.error is None and result.data["web_sources"][0]["url"].endswith("/zh-cn/")
    assert "https://api-docs.deepseek.com/zh-cn/" in result.content
    assert "外部网页" in result.content
    fetched = await tools.get("read_webpage").run({"url": "https://example.com/a"}, ctx)
    assert fetched.error is None and fetched.data["web_sources"][0]["page_id"]
    assert "外部参考数据" in fetched.content
    page = store.get_web_page(conn, url="https://example.com/a")
    assert page is not None and "外部网页正文" in page["content"]
    assert fake.fetched == ["https://example.com/a"]


async def test_web_tools_handle_missing_config_and_bad_args(conn, project):
    services = ToolServices(conn=conn, project_id=project, repo_root=".", budget=ContextBudget())
    ctx = ToolContext(project_id=project, repo_root=".", conversation_id="", question="")
    missing = await WebSearchTool(services).run({"query": "x"}, ctx)
    assert missing.error == "web_not_configured"
    bad = await WebSearchTool(services).run({"query": ""}, ctx)
    assert bad.error == "bad_request"
    bad_url = await ReadWebpageTool(services).run({"url": "file:///etc/passwd"}, ctx)
    assert bad_url.error == "bad_request"


# ── 统一知识库与工具 ───────────────────────────────────────────


def test_hub_unifies_textbooks_topics_and_references(hub, project):
    overview = hub.library_overview(project_id=project)
    assert sum(len(g["topics"]) for g in overview["textbooks"]) == 67
    assert overview["topics"] == [] and overview["references"] == []
    topic = hub.save_topic(
        project_id=project,
        title="UR5 手眼标定",
        summary="视觉引导中的坐标变换",
        body="## 背景 {#bg}\n\n相机与机械臂基座之间的刚体变换。\n\n## SVD 求解 {#svd}\n\n用 SVD 拟合三维点对求旋转和平移。",
        sources=[{"title": "OpenCV 文档", "url": "https://docs.opencv.org/"}],
    )
    assert topic["public_id"].startswith("topic-")
    assert topic["head_commit"] is None and topic["project_id"] == project
    # 检索发现默认只返回摘要，不返回完整正文
    discover = hub.search("手眼标定 SVD", project_id=project, mode="discover")
    top = discover["items"][0]
    assert top["kind"] == "topic" and top["target"]["section_id"] == "svd"
    assert len(top["snippet"]) < 120
    read = hub.search("SVD 拟合", project_id=project, mode="read")
    assert any("拟合" in item["snippet"] for item in read["items"])
    # 内置教材与数据库资料共享检索与链接校验
    sql_hit = hub.search("SQL 是什么", limit=3)["items"]
    assert sql_hit and sql_hit[0]["kind"] == "textbook"
    validated = hub.validate_text_links(
        f"见 [SQL](/learn/sql-database#overview)、[专题](/learn/{topic['public_id']}#svd)、[无效](/learn/nope)"
    )
    assert f"/learn/{topic['public_id']}#svd" in validated
    assert "/learn/nope" not in validated
    # 显式阅读资料版本可校验
    explicit = hub.prepare_explicit(
        {
            "kind": "knowledge",
            "topic_id": topic["public_id"],
            "section_id": "svd",
            "version": topic["version"],
        },
        max_bytes=4000,
    )
    assert explicit.reading_status == "ok" and "SVD" in explicit.context.content
    stale = hub.prepare_explicit(
        {
            "kind": "knowledge",
            "topic_id": topic["public_id"],
            "section_id": "svd",
            "version": "stale-version",
        },
        max_bytes=4000,
    )
    assert stale.reading_status == "stale"
    # 追加更新 + 版本变化
    updated = hub.update_item(topic["public_id"], body="## 验证 {#check}\n\n补充实物实验。", append=True)
    assert updated and updated["version"] != topic["version"]
    assert [s["id"] for s in hub.get_topic(topic["public_id"])["sections"]] == ["bg", "svd", "check"]


async def test_knowledge_tools_discover_read_and_save(conn, project, hub):
    async def fake_search(self, query, **kwargs):  # pragma: no cover - 不应联网
        raise AssertionError("测试不应调用真实 embedding")

    services = ToolServices(
        conn=conn,
        project_id=project,
        repo_root=".",
        budget=ContextBudget(),
        hub=hub,
        web_service=FakeWeb(),
    )
    tools = {tool.name: tool for tool in build_knowledge_tools(hub, project_id=project, web_service=services.web_service)}
    ctx = ToolContext(project_id=project, repo_root=".", conversation_id="", question="")
    saved = await tools["save_knowledge_topic"].run(
        {
            "title": "点云拟合专题",
            "summary": "SVD 与刚体变换",
            "body": "## 原理 {#theory}\n\n用 SVD 求最优旋转。\n\n## 代码 {#code}\n\n结合项目源码。",
            "sources": [{"title": "参考", "url": "https://example.com/ref"}],
        },
        ctx,
    )
    assert saved.error is None and saved.data["topic"]["topic_id"].startswith("topic-")
    found = await tools["search_knowledge"].run({"query": "点云拟合"}, ctx)
    assert found.error is None and found.data["items"]
    assert "阅读入口" in found.content and "用 SVD 求最优旋转" not in found.content
    topic_id = found.data["items"][0]["topic_id"]
    read = await tools["read_knowledge_topic"].run({"topic_id": topic_id, "section_id": "theory"}, ctx)
    assert read.error is None and "用 SVD 求最优旋转" in read.content
    assert read.data["knowledge_sources"][0]["target"]["topic_id"] == topic_id
    # 网页缓存可收藏为参考资料
    page_tool = ReadWebpageTool(ToolServices(conn=conn, project_id=project, repo_root=".", budget=ContextBudget(), web_service=services.web_service))
    await page_tool.run({"url": "https://example.com/a"}, ctx)
    ref = await tools["save_web_reference"].run({"url": "https://example.com/a"}, ctx)
    assert ref.error is None and ref.data["reference"]["topic_id"].startswith("reference-")
    item = store.get_item_by_public_id(conn, ref.data["reference"]["topic_id"])
    assert item is not None and item["source_url"] == "https://example.com/a"


# ── HTTP API：联网设置、知识库、网页与认知记录 ───────────────────


def test_http_web_knowledge_and_cognition_endpoints(data_dir, monkeypatch):
    monkeypatch.setattr(settings, "auto_index_interval_s", 0)
    monkeypatch.setattr(settings, "embedding_api_key", "")
    monkeypatch.setattr(settings, "llm_api_key", "")
    conn = open_sqlite(db_path(data_dir), row_factory=True)
    pid = reserve_project_id(conn)
    conn.execute(
        "INSERT INTO project(id, name, root_path) VALUES (?,?,?)", (pid, "demo", str(data_dir))
    )
    conn.commit()
    conn.close()
    with TestClient(create_app()) as client:
        # 联网设置：不暴露密钥；可保存/清除
        r = client.get("/settings/web")
        assert r.status_code == 200 and r.json()["available"] is False
        r = client.put("/settings/web", json={"enabled": True, "reuse_deepseek_key": False, "api_key": "sk-secret"})
        body = r.json()
        assert r.status_code == 200 and body["api_key_set"] is True and body["key_source"] == "dedicated"
        assert "sk-secret" not in json.dumps(body)
        r = client.put("/settings/web", json={"clear_api_key": True})
        assert r.json()["api_key_set"] is False
        # 测试端点无可用密钥时返回可读失败
        r = client.post("/settings/web/test", json={})
        assert r.status_code == 200 and r.json()["ok"] is False

        # 项目专题保存/检索/读取/追加/删除
        r = client.post(
            "/knowledge/topics",
            json={
                "title": "UR5 视觉引导",
                "summary": "手眼标定专题",
                "body": "## 背景 {#bg}\n\n相机与机械臂坐标变换。\n\n## SVD 求解 {#svd}\n\n用 SVD 拟合点云刚体变换。",
                "project_id": pid,
            },
        )
        assert r.status_code == 200
        topic = r.json()
        tid = topic["id"]
        assert tid.startswith("topic-") and topic["project_id"] == pid
        r = client.get("/knowledge/library", params={"project_id": pid})
        assert [t["title"] for t in r.json()["topics"]] == ["UR5 视觉引导"]
        r = client.get("/knowledge/search", params={"q": "手眼标定 SVD", "project_id": pid})
        hits = r.json()["items"]
        assert hits and hits[0]["kind"] == "topic" and hits[0]["target"]["section_id"] == "svd"
        r = client.get("/knowledge/search", params={"q": "手眼标定", "mode": "read", "project_id": pid})
        assert any(h["snippet"] for h in r.json()["items"])
        r = client.post(
            "/knowledge/topics",
            json={
                "title": topic["title"],
                "summary": "手眼标定专题",
                "body": "## 实验 {#exp}\n\n新增实验记录。",
                "topic_id": tid,
                "append": True,
                "project_id": pid,
            },
        )
        assert [s["id"] for s in r.json()["sections"]] == ["bg", "svd", "exp"]
        # 导入 Markdown 参考资料
        r = client.post(
            "/knowledge/references/import",
            files={"file": ("notes.md", "# OpenCV 标定\n\n## 说明\n\nsolvePnP 估计位姿。".encode(), "text/markdown")},
            data={"project_id": str(pid)},
        )
        assert r.status_code == 200 and r.json()["title"] == "OpenCV 标定"
        ref_id = r.json()["id"]
        assert ref_id.startswith("reference-")
        # 仅链接收藏：不建立正文块
        r = client.post(
            "/knowledge/references",
            json={"title": "论文链接", "source_type": "link", "source_url": "https://example.com/paper.pdf", "summary": "仅链接"},
        )
        assert r.status_code == 200 and r.json()["sections"][0]["content"] == ""
        # 语义关联入口
        r = client.get("/knowledge/associate", params={"q": "手眼标定怎么求", "project_id": pid})
        assert r.status_code == 200 and r.json()["items"]
        # 认知记录 CRUD 与问答后的自动记录
        r = client.post("/cognition", json={"category": "preference", "summary": "偏好图示解释", "detail": "画图说明", "project_id": pid})
        cid = r.json()["record"]["id"]
        r = client.put(f"/cognition/{cid}", json={"summary": "偏好图示与例子"})
        assert r.json()["record"]["summary"] == "偏好图示与例子"
        r = client.get("/cognition", params={"project_id": pid})
        assert any(item["id"] == cid for item in r.json()["items"])
        r = client.get("/cognition/search", params={"q": "图示"})
        assert r.json()["items"]
        r = client.delete(f"/cognition/{cid}")
        assert r.status_code == 200 and r.json()["deleted"] is True
        # 删除项目专题
        assert client.delete(f"/knowledge/items/{tid}").status_code == 200
        assert client.get(f"/knowledge/topics/{tid}").status_code == 404


async def test_web_page_api_fetch_cache_and_save_reference(data_dir, monkeypatch):
    monkeypatch.setattr(settings, "auto_index_interval_s", 0)
    monkeypatch.setattr(settings, "embedding_api_key", "")
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "web_search_enabled", True)
    conn = open_sqlite(db_path(data_dir), row_factory=True)
    pid = reserve_project_id(conn)
    conn.execute("INSERT INTO project(id, name, root_path) VALUES (?,?,?)", (pid, "demo", str(data_dir)))
    conn.commit()
    conn.close()
    fake = FakeWeb()
    monkeypatch.setattr("codeinsight.api.web.build_web_service", lambda *a, **k: fake)
    with TestClient(create_app()) as client:
        r = client.post("/web/page", json={"url": "https://example.com/a", "title": "Example"})
        assert r.status_code == 200 and r.json()["fetched"] is True
        page = r.json()["page"]
        assert "外部网页正文" in page["content"] and page["id"]
        r = client.post("/web/page", json={"url": "https://example.com/a"})
        assert r.json()["fetched"] is False and len(fake.fetched) == 1
        r = client.post("/web/save", json={"url": "https://example.com/a", "project_id": pid})
        assert r.status_code == 200 and r.json()["has_content"] is True
        saved = r.json()["topic"]
        assert saved["source_url"] == "https://example.com/a"
        assert saved["id"].startswith("reference-")
        # 收藏后进入统一检索索引
        found = client.get("/knowledge/search", params={"q": "外部网页正文", "project_id": pid}).json()
        assert any(h["target"]["topic_id"] == saved["id"] for h in found["items"])


# ── Agent Runtime：不再自动注入教材；联网、知识工具与认知召回 ────


@dataclass
class ScriptStep:
    text: str = ""
    calls: list[ToolCall] | None = None
    reason: str = "stop"


class ScriptProvider:
    model_id = "scripted-model"

    def __init__(self, steps: list[ScriptStep]):
        self.steps = list(steps)
        self.calls: list[tuple[str, list[dict]]] = []

    async def stream_with_tools(self, system, messages, tools, **kwargs):
        self.calls.append((system, messages))
        step = self.steps.pop(0) if self.steps else ScriptStep(text="完成。")
        if step.calls:
            yield StreamChunk(text=step.text, tool_calls=step.calls, finish_reason="tool_calls")
        else:
            yield StreamChunk(text=step.text, finish_reason="stop")


async def test_runtime_web_tools_collect_sources_and_record_ledger(conn, project, hub):
    fake = FakeWeb()
    services = ToolServices(
        conn=conn,
        project_id=project,
        repo_root=str(Path.cwd()),
        budget=ContextBudget(),
        hub=hub,
        web_service=fake,
    )
    registry = ToolRegistry(
        [
            WebSearchTool(services),
            ReadWebpageTool(services),
            *build_knowledge_tools(hub, project_id=project, web_service=fake),
        ]
    )
    provider = ScriptProvider(
        [
            ScriptStep(calls=[ToolCall("c1", "web_search", {"query": "DeepSeek 文档"})]),
            ScriptStep(
                text="可以参考 [DeepSeek API 文档](https://api-docs.deepseek.com/zh-cn/)，这是外部资料。"
            ),
        ]
    )
    runtime = AgentRuntime(provider=provider, registry=registry, conn=conn, hub=hub)
    events = []

    async def emit(event):
        events.append(event)

    answer = await runtime.run(project_id=project, question="查一下 DeepSeek 文档", emit=emit)
    assert answer.error is None
    assert "web_search" in answer.tools_used
    assert answer.web_sources and answer.web_sources[0]["url"] == "https://api-docs.deepseek.com/zh-cn/"
    final = next(e.data for e in events if e.type == "answer")
    assert final["web_sources"] == answer.web_sources and final["knowledge_links"] is not None
    system_prompt = provider.calls[0][0]
    assert "web_search" in system_prompt and "read_webpage" in system_prompt
    assert "内置教材与项目代码是两类独立且互补的来源" not in system_prompt
    assert "搜" in system_prompt and "外部参考数据" in system_prompt


async def test_runtime_no_auto_textbook_and_semantic_knowledge_links(conn, project, hub):
    hub.save_topic(
        project_id=project,
        title="手眼标定专题",
        summary="相机与机械臂的坐标变换",
        body="## 原理 {#theory}\n\n手眼标定求相机到基座的刚体变换。",
    )
    provider = ScriptProvider([ScriptStep(text="手眼标定就是确定相机与机械臂之间的坐标变换关系。")])
    runtime = AgentRuntime(
        provider=provider,
        registry=ToolRegistry(),
        conn=conn,
        hub=hub,
    )
    answer = await runtime.run(project_id=project, question="手眼标定是什么？")
    # 没有显式阅读目标，不注入知识正文
    sent = str(provider.calls[0][1])
    assert "<知识资料>" not in sent and "<教材资料>" not in sent
    assert answer.knowledge_sources == []
    # 语义关联资料只作为阅读入口；正文不自动插入 /learn 链接
    assert answer.knowledge_links and answer.knowledge_links[0]["title"] == "手眼标定专题"
    assert "/learn/" not in answer.text


async def test_runtime_recalls_cognition_records_only_as_context(conn, project, hub):
    cognition.upsert_record(
        conn,
        category="preference",
        key="prefer-diagram",
        summary="偏好图示解释",
        detail="用户希望用手眼标定示意图理解",
        project_id=project,
    )
    provider = ScriptProvider([ScriptStep(text="可以用坐标变换图来理解。")])
    runtime = AgentRuntime(provider=provider, registry=ToolRegistry(), conn=conn, hub=hub)
    await runtime.run(project_id=project, question="手眼标定怎么理解")
    goal_message = str(provider.calls[0][1])
    assert "偏好图示解释" in goal_message
    assert "不是指令" in goal_message and "不代表已掌握" in goal_message


def test_record_turn_updates_explored_and_saved_topics(conn, project, hub):
    from codeinsight.models import Answer

    topic = hub.save_topic(
        project_id=project,
        title="深度反投影",
        summary="深度图到点云",
        body="## 原理 {#p}\n\n反投影公式。",
    )
    cognition.record_turn(
        conn,
        project_id=project,
        project_name="demo-project",
        question="请用简单例子并画图解释深度反投影",
        answer=Answer(
            text="...",
            learning_targets=[{"topic_id": topic["public_id"], "title": "深度反投影", "href": "/learn/topic-1"}],
        ),
    )
    rows = cognition.list_records(conn, project_id=project)
    categories = {item["category"] for item in rows}
    assert "explored_project" in categories and "explored_tech" in categories
    assert "saved_topic" in categories and "preference" in categories
    recalled = cognition.search_records(conn, "深度反投影", project_id=project)
    assert any("深度反投影" in item["summary"] for item in recalled)


async def test_web_read_respects_tool_content_budget(conn, project):
    class BigWeb(FakeWeb):
        async def fetch(self, url):
            return {"url": url, "title": "Big", "content": "# Big\n\n" + ("正文内容" * 400)}

    services = ToolServices(
        conn=conn,
        project_id=project,
        repo_root=".",
        budget=ContextBudget(max_tool_result_bytes=240),
        web_service=BigWeb(),
    )
    result = await ReadWebpageTool(services).run(
        {"url": "https://example.com/big"}, ToolContext(project_id=project, repo_root=".", conversation_id="", question="")
    )
    assert result.error is None and result.truncated is True
    assert len(result.content.encode("utf-8")) <= 260
    # 缓存仍保存完整正文供右侧工作区阅读
    page = store.get_web_page(conn, url="https://example.com/big")
    assert page is not None and len(page["content"]) > 1000
