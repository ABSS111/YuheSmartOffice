"""覆盖测试接口的路由、安全边界及模型请求内容。"""

import json
from contextlib import asynccontextmanager
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlencode
from uuid import uuid4

import httpx
import pytest
from asgiref.sync import async_to_sync
from langchain_core.tools import StructuredTool
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from rest_framework.test import APIClient

from apps.rag.chunk.utils import documents
from apps.rag.models import LLM, LLMFactories
from apps.rag.search.es_service import es_service
from apps.auth.views import make_token
from apps.agents.models import AgentConversation, Tool
from apps.agents.configuration.snapshots import AgentConfigError
from apps.agents.runtime import conversations, factory, knowledge, views as chat_views, workflow
from apps.agents.runtime.checkpoints import AgentSessionBusyError, agent_thread_id, open_agent_checkpointer
from apps.agents.runtime.factory import build_agent_model


@pytest.fixture
def agent_chat_setup(monkeypatch):
    config = {
        "agent_id": "test-agent", "tenant_id": "default", "status": "1",
        "kb_id": "kb-expenses", "kb_status": 1,
        "system_prompt": "你是报销助手。",
        "skills": [{"name": "费用规则", "status": "1", "content": "优先用中文回答。"}],
        "tools": [
            {"identifier": "lookup_policy", "tool_type": Tool.Type.INTERNAL,
             "function_name": "demo_knowledge_search", "status": "1"},
            {"identifier": "count_words", "tool_type": Tool.Type.INTERNAL,
             "function_name": "demo_count_words", "status": "1"},
        ],
    }
    kb = SimpleNamespace(
        id="kb-expenses", name="差旅报销", description="内部报销标准", embd_id="embedding-fixture",
        rag_mode="text", page_top_n=3,
    )
    mock_kb_filter = Mock()
    mock_kb_filter.return_value.first.return_value = kb
    mock_acl = Mock(return_value=True)
    mock_membership = Mock()
    mock_membership.return_value.exists.return_value = True
    mock_config = Mock(return_value=config)
    mock_embedding = Mock(return_value=[0.5, 0.1])
    mock_search = Mock(return_value=SimpleNamespace(chunks=[
        {"id": "chunk-1", "doc_id": "doc-1", "docnm_kwd": "差旅制度",
         "content_with_weight": "上海住宿报销标准：每晚 500 元。", "_score": 0.8},
    ]))
    mock_vision = Mock(return_value=([], True))
    monkeypatch.setattr(chat_views.UserRole.objects, "filter", mock_membership)
    monkeypatch.setattr(knowledge.Knowledgebase.objects, "filter", mock_kb_filter)
    monkeypatch.setattr(knowledge, "can_access_kb", mock_acl)
    monkeypatch.setattr(workflow, "resolve_enabled_agent_config", mock_config)
    monkeypatch.setattr(documents, "build_query_embedding", mock_embedding)
    monkeypatch.setattr(es_service, "retrieve_chunks", mock_search)
    monkeypatch.setattr(workflow, "retrieve_vision_pages", mock_vision)

    requests = []
    decisions = []
    tool_calls = []

    def model_reply(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assistant = {"role": "assistant", "content": "好的。"}
        finish_reason = "stop"
        if "判断本轮问题" in payload["messages"][0]["content"]:
            assistant["content"] = decisions.pop(0)
        elif tool_calls:
            assistant.update(content=None, tool_calls=tool_calls.pop(0))
            finish_reason = "tool_calls"
        return httpx.Response(200, json={
            "id": "test-reply", "object": "chat.completion", "created": 1, "model": "local-fixture",
            "choices": [{
                "index": 0, "message": assistant, "finish_reason": finish_reason,
            }],
        })

    async def build_model(config):
        return ChatOpenAI(
            model="local-fixture", api_key="fixture-key", base_url="http://model.test/v1",
            http_async_client=httpx.AsyncClient(transport=httpx.MockTransport(model_reply)),
            max_retries=0, use_responses_api=False,
        )

    monkeypatch.setattr(workflow, "build_agent_model", build_model)
    saver = InMemorySaver()

    @asynccontextmanager
    async def memory_checkpointer(thread_id):
        yield saver

    monkeypatch.setattr(workflow, "open_agent_checkpointer", memory_checkpointer)
    monkeypatch.setattr(workflow, "get_session_name", AsyncMock(return_value=None))
    monkeypatch.setattr(workflow, "save_session_index", AsyncMock())
    client = APIClient()
    token = make_token("default", "fixture-user", "viewer")

    def post(
        question="你好", *, messages=None, tenant_id="default", authorization=f"Bearer {token}",
        agent_id="test-agent", conversation_id="test-conversation",
    ):
        body = {
            "tenant_id": tenant_id,
            "messages": messages if messages is not None else [{"role": "user", "content": question}],
        }
        if conversation_id is not None:
            body["conversation_id"] = conversation_id
        return client.post(
            f"/v1/internal/agents/{agent_id}/chat",
            body,
            format="json", HTTP_AUTHORIZATION=authorization, HTTP_X_USER_ID="admin",
        )

    return SimpleNamespace(
        client=client, token=token,
        post=post, config=config, requests=requests, decisions=decisions, embedding=mock_embedding,
        search=mock_search, acl=mock_acl, kb_filter=mock_kb_filter, config_loader=mock_config,
        membership=mock_membership, kb=kb, vision=mock_vision, tool_calls=tool_calls,
    )


def test_direct_question_does_not_retrieve_or_register_knowledge_tool(agent_chat_setup):
    setup = agent_chat_setup
    setup.decisions.append('{"route":"direct","query":""}')
    response = setup.post()

    assert response.status_code == 200, response.json()
    assert response.json()["data"] == {
        "route": "direct", "retrieval_status": "skipped", "answer": "好的。", "references": [],
        "conversation_id": "test-conversation", "pages": [], "vision_status": "skipped", "tools_used": [],
    }
    setup.config_loader.assert_called_once_with("default", "test-agent")
    setup.embedding.assert_not_called()
    setup.search.assert_not_called()
    classifier, agent = setup.requests
    assert classifier.get("tools") is None
    assert [tool["function"]["name"] for tool in agent["tools"]] == ["count_words"]
    assert "费用规则" in agent["messages"][0]["content"]
    assert agent["messages"][-1]["content"] == "你好"


def test_agent_chat_reports_only_tools_dispatched_during_this_turn(agent_chat_setup, monkeypatch):
    setup = agent_chat_setup
    setup.config["kb_status"] = 0
    setup.config["tools"][0].update(identifier="bing_cn_search", name="知识库检索")
    setup.config["tools"].append({
        "identifier": "bing.cn.search", "name": "必应中文搜索", "tool_type": Tool.Type.MCP, "status": "1",
        "mcp_server_url": "https://mcp.example.test/mcp", "mcp_tool_name": "bing_search",
    })
    search = Mock()

    def count_words(text: str) -> int:
        """统计测试文本的单词数量。"""
        return len(text.split())

    async def bing_search(query: str) -> str:
        """返回测试搜索结果。"""
        search(query)
        return "测试结果"

    monkeypatch.setitem(factory.INTERNAL_TOOLS, "demo_count_words", count_words)
    remote = StructuredTool.from_function(coroutine=bing_search, name="bing_search")
    monkeypatch.setattr(factory, "MultiServerMCPClient", Mock(
        return_value=SimpleNamespace(get_tools=AsyncMock(return_value=[remote])),
    ))
    calls = [
        ("count_words", {"text": "one two"}),
        ("bing_cn_search", {"query": "第一次"}),
        ("missing_tool", {}),
        ("bing_cn_search", {"query": "第二次"}),
    ]
    setup.tool_calls.append([
        {"id": f"call_{index}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
        for index, (name, args) in enumerate(calls)
    ])

    response = setup.post("请运行工具")

    assert response.status_code == 200, response.json()
    usage = response.json()["data"]["tools_used"]
    assert {tool["identifier"]: tool for tool in usage} == {
        "count_words": {"identifier": "count_words", "name": "count_words", "count": 1},
        "bing.cn.search": {"identifier": "bing.cn.search", "name": "必应中文搜索", "count": 2},
    }
    assert search.call_count == 2
    tool_messages = [message for message in setup.requests[-1]["messages"] if message["role"] == "tool"]
    assert any(message["content"] == "2" for message in tool_messages)

    next_turn = setup.post("继续直接回答")
    assert next_turn.status_code == 200, next_turn.json()
    assert next_turn.json()["data"]["tools_used"] == []


def test_followup_retrieves_only_bound_knowledge_base(agent_chat_setup):
    setup = agent_chat_setup
    setup.decisions.append('```json\n{"route":"knowledge_base","query":"上海住宿报销标准","kb_id":"elsewhere"}\n```')
    response = setup.post(messages=[
        {"role": "user", "content": "按公司规定出差怎么报销住宿？"},
        {"role": "assistant", "content": "请补充出差城市。"},
        {"role": "user", "content": "那上海呢？"},
    ])

    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    assert data["route"] == "knowledge_base"
    assert data["retrieval_status"] == "hit"
    assert data["references"] == [{
        "chunk_id": "chunk-1", "doc_id": "doc-1", "document": "差旅制度",
        "content": "上海住宿报销标准：每晚 500 元。",
        "content_highlight": "<em>上海住宿报销标准</em>：每晚 500 元。",
        "similarity": 0.8,
    }]
    setup.acl.assert_called_with("default", "fixture-user", "kb-expenses")
    setup.kb_filter.assert_called_with(id="kb-expenses", tenant_id="default", status="1")
    setup.embedding.assert_called_once_with("上海住宿报销标准", model_name="embedding-fixture")
    setup.search.assert_called_once()
    assert setup.search.call_args.kwargs["kb_ids"] == ["kb-expenses"]
    classifier, agent = setup.requests
    assert len(json.loads(classifier["messages"][-1]["content"])["recent_messages"]) == 2
    evidence = json.loads(agent["messages"][-1]["content"])["knowledge_base_evidence"]
    assert evidence == [{
        "chunk_id": "chunk-1", "doc_id": "doc-1", "document": "差旅制度",
        "content": "上海住宿报销标准：每晚 500 元。",
    }]
    assert [tool["function"]["name"] for tool in agent["tools"]] == ["count_words"]


def test_hybrid_knowledge_chat_returns_both_evidence_types_and_resets_them_each_turn(agent_chat_setup):
    setup = agent_chat_setup
    setup.kb.rag_mode = "hybrid"
    setup.kb.page_top_n = 2
    page = {"doc_name": "差旅制度", "page_no": 2, "url": "/media/pages/kb-expenses/page.png"}
    setup.vision.return_value = ([page], True)
    setup.decisions.extend(['{"route":"knowledge_base","query":"报销标准"}', '{"route":"direct"}'])

    response = setup.post("内部报销标准是什么？")

    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    assert data["references"][0]["content"]
    assert data["pages"] == [page]
    assert data["vision_status"] == data["retrieval_status"] == "hit"
    setup.vision.assert_called_once_with("kb-expenses", "报销标准", 2)
    setup.search.assert_called_once()

    followup = setup.post("你好").json()["data"]
    assert followup["references"] == followup["pages"] == []
    assert followup["vision_status"] == "skipped"


def test_visual_only_knowledge_chat_returns_pages_without_text_retrieval(agent_chat_setup):
    setup = agent_chat_setup
    setup.kb.rag_mode = "vision"
    page = {"doc_name": "差旅制度", "page_no": 2, "url": "/media/pages/kb-expenses/page.png"}
    setup.vision.return_value = ([page], True)
    setup.decisions.append('{"route":"knowledge_base","query":"报销图表"}')

    response = setup.post("页图上的报销标准是什么？")

    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    assert data["pages"] == [page]
    assert data["references"] == []
    assert data["vision_status"] == data["retrieval_status"] == "hit"
    assert "页图" in data["answer"]
    assert len(setup.requests) == 1
    setup.embedding.assert_not_called()
    setup.search.assert_not_called()


def test_hybrid_preserves_text_evidence_if_visual_index_is_unavailable(agent_chat_setup):
    setup = agent_chat_setup
    setup.kb.rag_mode = "hybrid"
    setup.vision.return_value = ([], False)
    setup.decisions.append('{"route":"knowledge_base","query":"报销标准"}')

    response = setup.post("内部报销标准是什么？")

    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    assert data["references"][0]["content"]
    assert data["retrieval_status"] == "hit"
    assert data["vision_status"] == "unavailable"
    assert data["pages"] == []


def test_mcp_config_error_returns_current_retrieval_evidence_with_http_409(agent_chat_setup, monkeypatch):
    setup = agent_chat_setup
    setup.kb.rag_mode = "hybrid"
    page = {"doc_name": "差旅制度", "page_no": 2, "url": "/media/pages/kb-expenses/page.png"}
    setup.vision.return_value = ([page], True)
    setup.decisions.extend(['{"route":"knowledge_base","query":"报销标准"}', '{"route":"direct"}'])
    error = "MCP 服务未提供已绑定的工具 bing_search。"
    monkeypatch.setattr(workflow, "build_agent_from_config", AsyncMock(side_effect=AgentConfigError(error)))

    response = setup.post("内部报销标准是什么？")

    assert response.status_code == 409
    payload = response.json()
    assert payload["msg"] == error
    assert payload["data"]["references"][0]["content"]
    assert payload["data"]["pages"] == [page]
    assert payload["data"]["retrieval_status"] == "hit"

    direct = setup.post("你好")
    assert direct.status_code == 409
    assert direct.json()["data"] is None


@pytest.mark.parametrize("kb_id,kb_status", [("", 0), ("kb-expenses", 0)])
def test_disabled_or_unbound_knowledge_base_skips_classification(agent_chat_setup, kb_id, kb_status):
    setup = agent_chat_setup
    setup.config.update(kb_id=kb_id, kb_status=kb_status)
    response = setup.post()

    assert response.status_code == 200, response.json()
    assert response.json()["data"]["route"] == "direct"
    setup.kb_filter.assert_not_called()
    setup.embedding.assert_not_called()
    setup.search.assert_not_called()
    assert len(setup.requests) == 1


@pytest.mark.parametrize("decision,can_read,hits,status,search_count", [
    ("clarify", True, True, "skipped", 0),
    ("knowledge_base", False, True, "unavailable", 0),
    ("knowledge_base", True, False, "no_hit", 1),
])
def test_terminal_branches(agent_chat_setup, decision, can_read, hits, status, search_count):
    setup = agent_chat_setup
    setup.decisions.append(json.dumps({"route": decision, "query": "报销标准"}))
    setup.acl.return_value = can_read
    if not hits:
        setup.search.return_value.chunks = []

    response = setup.post("能报吗？")

    assert response.status_code == 200, response.json()
    data = response.json()["data"]
    assert data["route"] == decision
    assert data["retrieval_status"] == status
    assert data["answer"] and data["references"] == []
    assert setup.search.call_count == setup.embedding.call_count == search_count
    assert len(setup.requests) == 1
    if not can_read:
        assert json.loads(setup.requests[0]["messages"][-1]["content"])["knowledge_base"] is None


@pytest.mark.parametrize("decision", ["无法判断", '{"route":"knowledge_base","query":""}'])
def test_invalid_classification_is_reported_without_retrieval(agent_chat_setup, decision):
    setup = agent_chat_setup
    setup.decisions.append(decision)
    response = setup.post()

    assert response.status_code == 502, response.json()
    assert response.json()["code"] == 502
    setup.search.assert_not_called()


def test_failed_turn_is_not_added_to_checkpoint_history(agent_chat_setup):
    setup = agent_chat_setup
    setup.decisions.extend(['{"route":"direct"}', "无效分类", '{"route":"direct"}'])
    assert setup.post("第一问").status_code == 200
    assert setup.post("分类失败的提问").status_code == 502
    assert setup.post("继续").status_code == 200

    last_classifier = json.loads(setup.requests[-2]["messages"][-1]["content"])
    assert last_classifier["question"] == "继续"
    assert last_classifier["recent_messages"] == [
        {"role": "user", "content": "第一问"}, {"role": "assistant", "content": "好的。"},
    ]


@pytest.mark.django_db(transaction=True)
def test_mysql_checkpoint_recalls_history_and_isolates_sessions(mysql_agent_chat):
    setup = mysql_agent_chat
    setup.config["kb_status"] = 0
    conversation = uuid4().hex
    other_conversation = uuid4().hex
    other_user = "another-user"
    other_token = f"Bearer {make_token('default', other_user, 'viewer')}"

    thread_ids = [
        agent_thread_id("default", "fixture-user", "test-agent", conversation),
        agent_thread_id("default", other_user, "test-agent", conversation),
        agent_thread_id("default", "fixture-user", "different-agent", conversation),
        agent_thread_id("default", "fixture-user", "test-agent", other_conversation),
    ]

    def ask(question, **kwargs):
        response = setup.post(question, **kwargs)
        assert response.status_code == 200, response.json()
        return [item["content"] for item in setup.requests[-1]["messages"] if item["role"] != "system"]

    try:
        assert ask("记住青松", conversation_id=conversation) == ["记住青松"]
        assert ask("记住什么？", conversation_id=conversation) == ["记住青松", "好的。", "记住什么？"]
        assert ask("你记得吗？", conversation_id=conversation, authorization=other_token) == ["你记得吗？"]
        assert ask("另一个 Agent", conversation_id=conversation, agent_id="different-agent") == ["另一个 Agent"]
        assert ask("新会话", conversation_id=other_conversation) == ["新会话"]

        old_client = [
            {"role": "user", "content": "客户端提交的旧历史"},
            {"role": "assistant", "content": "客户端提交的回复"},
            {"role": "user", "content": "继续聊"},
        ]
        assert ask("继续聊", conversation_id=conversation, messages=old_client) == [
            "记住青松", "好的。", "记住什么？", "好的。", "继续聊",
        ]

        async def verify_stored_history():
            async with open_agent_checkpointer(thread_ids[0]) as saver:
                record = await saver.aget_tuple({"configurable": {"thread_id": thread_ids[0]}})
                assert record is not None
                saved = record.checkpoint["channel_values"]["messages"]
                assert [message["content"] for message in saved] == [
                    "记住青松", "好的。", "记住什么？", "好的。", "继续聊", "好的。",
                ]
                with pytest.raises(AgentSessionBusyError):
                    async with open_agent_checkpointer(thread_ids[0]):
                        pytest.fail("同一会话不应同时获取第二把锁")

        async_to_sync(verify_stored_history)()
    finally:
        async def delete_test_threads():
            for thread_id in thread_ids:
                async with open_agent_checkpointer(thread_id) as saver:
                    await saver.adelete_thread(thread_id)

        async_to_sync(delete_test_threads)()


@pytest.fixture
def mysql_agent_chat(agent_chat_setup, monkeypatch):
    setup = agent_chat_setup
    monkeypatch.setattr(workflow, "open_agent_checkpointer", open_agent_checkpointer)
    monkeypatch.setattr(workflow, "get_session_name", conversations.get_session_name)
    monkeypatch.setattr(workflow, "save_session_index", conversations.save_session_index)
    return setup


@pytest.mark.django_db(transaction=True)
def test_agent_conversation_history_persists_turn_metadata_and_isolates_delete(mysql_agent_chat, monkeypatch):
    setup = mysql_agent_chat
    setup.kb.rag_mode = "hybrid"
    page = {"doc_name": "差旅制度", "page_no": 2, "url": "/media/pages/kb-expenses/page.png"}
    setup.vision.return_value = ([page], True)
    setup.decisions.append('{"route":"knowledge_base","query":"报销标准"}')
    setup.tool_calls.append([{
        "id": "usage-count", "type": "function",
        "function": {"name": "count_words", "arguments": '{"text":"one two"}'},
    }])
    conversation = uuid4().hex
    created = setup.post("报销标准", conversation_id=conversation)
    assert created.status_code == 200, created.json()
    primary_token = setup.token
    other_user = make_token("default", "fixture-user-elsewhere", "viewer")
    other_tenant = make_token("another-tenant", "fixture-user", "viewer")
    existing_tenant = Mock()
    existing_tenant.exists.return_value = True
    monkeypatch.setattr(chat_views.Tenant.objects, "filter", Mock(return_value=existing_tenant))

    def history(agent_id="test-agent", token=primary_token, *, detail=False, delete=False, **params):
        path = f"/v1/internal/agents/{agent_id}/conversations"
        if detail or delete:
            path += "/detail"
            params["conversation_id"] = conversation
        method = setup.client.delete if delete else setup.client.get
        # 调用方提交的用户字段和头不能改变签名身份。
        path += "?" + urlencode({"user_id": "fixture-user", **params})
        return method(path, HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_X_USER_ID="fixture-user")

    listed = history()
    assert listed.status_code == 200, listed.json()
    assert [(item["conversation_id"], item["name"]) for item in listed.json()["data"]] == [(conversation, "报销标准")]
    assert history(token="").status_code == 401
    assert history(tenant_id="another-tenant").status_code == 403
    for agent_id, token in [
        ("different-agent", primary_token), ("TEST-AGENT", primary_token),
        ("test-agent", other_user), ("test-agent", other_tenant),
    ]:
        assert history(agent_id, token).json()["data"] == []
        assert history(agent_id, token, detail=True).status_code == 404
        assert history(agent_id, token, delete=True).status_code == 404

    setup.config["kb_status"] = 0
    assert setup.post("在另一个智能体", conversation_id=conversation, agent_id="different-agent").status_code == 200
    assert setup.post("继续聊", conversation_id=conversation).status_code == 200
    details = history(detail=True)
    assert details.status_code == 200, details.json()
    messages = details.json()["data"]["messages"]
    assert [(msg["role"], msg["content"]) for msg in messages] == [
        ("user", "报销标准"), ("assistant", "好的。"), ("user", "继续聊"), ("assistant", "好的。"),
    ]
    assert messages[1]["details"]["references"] == created.json()["data"]["references"]
    assert messages[1]["details"]["pages"] == [page]
    assert messages[1]["details"]["tools_used"] == [{"identifier": "count_words", "name": "count_words", "count": 1}]
    assert messages[3]["details"]["tools_used"] == messages[3]["details"]["pages"] == []

    assert history(delete=True).status_code == 200
    assert history().json()["data"] == []
    assert history(detail=True).status_code == 404
    calls_before = len(setup.requests)
    assert setup.post("旧页面尝试继续", conversation_id=conversation).status_code == 404
    assert len(setup.requests) == calls_before
    other = history("different-agent", detail=True).json()["data"]["messages"]
    assert other[0]["content"] == "在另一个智能体"
    thread_id = agent_thread_id("default", "fixture-user", "test-agent", conversation)

    async def assert_checkpoints_deleted():
        async with open_agent_checkpointer(thread_id) as saver:
            assert await saver.aget_tuple({"configurable": {"thread_id": thread_id}}) is None

    async_to_sync(assert_checkpoints_deleted)()


@pytest.mark.django_db(transaction=True)
def test_agent_conversation_index_failure_rolls_back_checkpoint(mysql_agent_chat, monkeypatch):
    setup = mysql_agent_chat
    setup.config["kb_status"] = 0
    conversation = uuid4().hex
    thread_id = agent_thread_id("default", "fixture-user", "test-agent", conversation)

    async def fail_after_insert(checkpointer, key, name):
        await conversations.save_session_index(checkpointer, key, name)
        raise RuntimeError("测试会话索引写入失败")

    monkeypatch.setattr(workflow, "save_session_index", fail_after_insert)
    assert setup.post("事务失败", conversation_id=conversation).status_code == 500
    assert not AgentConversation.objects.filter(thread_id=thread_id).exists()

    async def assert_no_checkpoint():
        async with open_agent_checkpointer(thread_id) as saver:
            assert await saver.aget_tuple({"configurable": {"thread_id": thread_id}}) is None

    async_to_sync(assert_no_checkpoint)()
    monkeypatch.setattr(workflow, "save_session_index", conversations.save_session_index)
    assert setup.post("重试成功", conversation_id=conversation).status_code == 200
    assert AgentConversation.objects.get(thread_id=thread_id).name == "重试成功"

    # 旧线程只有哈希和消息，已知会话 ID 继续发消息时可补建列表信息。
    AgentConversation.objects.filter(thread_id=thread_id).delete()
    assert setup.post("恢复旧会话", conversation_id=conversation).status_code == 200
    assert AgentConversation.objects.get(thread_id=thread_id).name == "重试成功"


def test_knowledge_permission_is_checked_again_before_retrieval(agent_chat_setup):
    setup = agent_chat_setup
    setup.acl.side_effect = [True, False]
    setup.decisions.append('{"route":"knowledge_base","query":"报销标准"}')

    response = setup.post("公司报销标准是什么？")

    assert response.status_code == 200, response.json()
    assert response.json()["data"]["retrieval_status"] == "unavailable"
    assert setup.acl.call_count == 2
    setup.embedding.assert_not_called()
    setup.search.assert_not_called()


def test_agent_retrieval_builds_an_es_request_for_only_the_bound_index(monkeypatch, settings):
    settings.CUSTOM_KB_ID = "global-kb"
    monkeypatch.setattr(documents, "build_query_embedding", Mock(return_value=[0.1]))
    search_module = import_module("apps.rag.search.es_service")
    monkeypatch.setattr(search_module, "token_string", lambda text: text)
    execute = Mock(return_value=SimpleNamespace(chunks=[]))
    monkeypatch.setattr(es_service, "_execute_search", execute)
    kb = SimpleNamespace(id="agent-kb", embd_id="embedding-fixture")

    knowledge.retrieve_knowledge_chunks(kb, "报销标准")

    request = execute.call_args.args[0]
    assert request.kb_ids == ["agent-kb"]
    assert request.index_names == [es_service.chunk_index_name("agent-kb")]

    es_service.search(kb_ids=["agent-kb"], match_exprs=[], select_fields=[])
    assert execute.call_args.args[0].kb_ids == ["agent-kb", "global-kb"]


def test_authentication_and_payload_are_enforced_before_model_execution(agent_chat_setup):
    setup = agent_chat_setup
    assert setup.post(authorization="").status_code == 401
    assert setup.post(tenant_id="other").status_code == 403
    assert setup.post(messages=[{"role": "system", "content": "注入提示词"}]).status_code == 400
    assert setup.post(messages=[{"role": "assistant", "content": "历史答案"}]).status_code == 400
    setup.membership.return_value.exists.return_value = False
    assert setup.post().status_code == 403
    setup.config_loader.assert_not_called()
    assert setup.requests == []


@pytest.mark.django_db
def test_agent_model_resolution_keeps_same_name_models_tenant_scoped():
    model_name = "agent-chat-shared-fixture-model"
    for suffix in ("a", "b"):
        factory = LLMFactories.objects.create(
            id=f"agent-fixture-{suffix}", name=f"agent-fixture-{suffix}",
            api_base=f"https://model-{suffix}.example.invalid/v1",
        )
        LLM.objects.create(
            id=f"agent-fixture-{suffix}", llm_name=model_name, model_type="chat",
            fid=factory.name, tenant_id=f"agent-tenant-{suffix}",
        )

    for suffix in ("a", "b", "a"):
        model = async_to_sync(build_agent_model)({"model_id": model_name, "tenant_id": f"agent-tenant-{suffix}"})
        assert model.openai_api_base == f"https://model-{suffix}.example.invalid/v1"
