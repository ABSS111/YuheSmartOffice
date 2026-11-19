"""覆盖测试接口的路由、安全边界及模型请求内容。"""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from asgiref.sync import async_to_sync
from langchain_openai import ChatOpenAI
from rest_framework.test import APIClient

from __001__rag.chunk.utils import documents
from __001__rag.models import LLM, LLMFactories
from __001__rag.search.es_service import es_service
from __015__auth.views import make_token
from agents.models import Tool
from agents.runtime import knowledge, views as chat_views, workflow
from agents.runtime.factory import build_agent_model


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
    kb = SimpleNamespace(id="kb-expenses", name="差旅报销", description="内部报销标准", embd_id="embedding-fixture")
    mock_kb_filter = Mock()
    mock_kb_filter.return_value.first.return_value = kb
    mock_acl = Mock(return_value=True)
    mock_membership = Mock()
    mock_membership.return_value.exists.return_value = True
    mock_config = Mock(return_value=config)
    mock_embedding = Mock(return_value=[0.5, 0.1])
    mock_search = Mock(return_value=SimpleNamespace(chunks=[
        {"id": "chunk-1", "doc_id": "doc-1", "docnm_kwd": "差旅制度", "content_with_weight": "上海每晚 500 元。"},
    ]))
    monkeypatch.setattr(chat_views.UserRole.objects, "filter", mock_membership)
    monkeypatch.setattr(knowledge.Knowledgebase.objects, "filter", mock_kb_filter)
    monkeypatch.setattr(knowledge, "can_access_kb", mock_acl)
    monkeypatch.setattr(workflow, "resolve_enabled_agent_config", mock_config)
    monkeypatch.setattr(documents, "build_query_embedding", mock_embedding)
    monkeypatch.setattr(es_service, "retrieve_chunks", mock_search)

    requests = []
    decisions = []

    def model_reply(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if "判断本轮问题" in payload["messages"][0]["content"]:
            content = decisions.pop(0)
        else:
            content = "好的。"
        return httpx.Response(200, json={
            "id": "test-reply", "object": "chat.completion", "created": 1, "model": "local-fixture",
            "choices": [{
                "index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop",
            }],
        })

    async def build_model(config):
        return ChatOpenAI(
            model="local-fixture", api_key="fixture-key", base_url="http://model.test/v1",
            http_async_client=httpx.AsyncClient(transport=httpx.MockTransport(model_reply)),
            max_retries=0, use_responses_api=False,
        )

    monkeypatch.setattr(workflow, "build_agent_model", build_model)
    client = APIClient()
    token = make_token("default", "fixture-user", "viewer")

    def post(question="你好", *, messages=None, tenant_id="default", authorization=f"Bearer {token}", agent_id="test-agent"):
        return client.post(
            f"/v1/internal/agents/{agent_id}/chat",
            {"tenant_id": tenant_id, "conversation_id": "test-conversation",
             "messages": messages if messages is not None else [{"role": "user", "content": question}]},
            format="json", HTTP_AUTHORIZATION=authorization, HTTP_X_USER_ID="admin",
        )

    return SimpleNamespace(
        post=post, config=config, requests=requests, decisions=decisions, embedding=mock_embedding,
        search=mock_search, acl=mock_acl, kb_filter=mock_kb_filter, config_loader=mock_config,
        membership=mock_membership,
    )


def test_direct_question_does_not_retrieve_or_register_knowledge_tool(agent_chat_setup):
    setup = agent_chat_setup
    setup.decisions.append('{"route":"direct","query":""}')
    response = setup.post()

    assert response.status_code == 200, response.json()
    assert response.json()["data"] == {
        "route": "direct", "retrieval_status": "skipped", "answer": "好的。", "references": [],
    }
    setup.config_loader.assert_called_once_with("default", "test-agent")
    setup.embedding.assert_not_called()
    setup.search.assert_not_called()
    classifier, agent = setup.requests
    assert classifier.get("tools") is None
    assert [tool["function"]["name"] for tool in agent["tools"]] == ["count_words"]
    assert "费用规则" in agent["messages"][0]["content"]
    assert agent["messages"][-1]["content"] == "你好"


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
    assert data["references"] == [{"chunk_id": "chunk-1", "doc_id": "doc-1", "document": "差旅制度"}]
    setup.acl.assert_called_with("default", "fixture-user", "kb-expenses")
    setup.kb_filter.assert_called_with(id="kb-expenses", tenant_id="default", status="1")
    setup.embedding.assert_called_once_with("上海住宿报销标准", model_name="embedding-fixture")
    setup.search.assert_called_once()
    assert setup.search.call_args.kwargs["kb_ids"] == ["kb-expenses"]
    classifier, agent = setup.requests
    assert len(json.loads(classifier["messages"][-1]["content"])["recent_messages"]) == 2
    evidence = json.loads(agent["messages"][-1]["content"])["knowledge_base_evidence"]
    assert evidence[0]["content"] == "上海每晚 500 元。"
    assert [tool["function"]["name"] for tool in agent["tools"]] == ["count_words"]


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
