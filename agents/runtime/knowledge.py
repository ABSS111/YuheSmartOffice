"""知识库权限校验、文本检索和智能体知识库工具。"""

from dataclasses import dataclass

from langchain.tools import ToolRuntime, tool
from langchain_core.tools import BaseTool

from __001__rag.models import Knowledgebase
from __001__rag.ops import can_access_kb


@dataclass(frozen=True)
class AgentContext:
    """调用方传入已认证用户，知识库工具用它检查当前读取权限。"""

    user_id: str


def get_readable_knowledgebase(tenant_id: str, user_id: str, kb_id: str) -> Knowledgebase | None:
    """在暴露知识库描述或检索内容前，校验同租户、启用状态和读取权限。"""
    if not user_id:
        return None
    kb = Knowledgebase.objects.filter(id=kb_id, tenant_id=tenant_id, status="1").first()
    if kb is not None and can_access_kb(tenant_id, user_id, kb_id):
        return kb
    return None


def retrieve_knowledge_chunks(kb: Knowledgebase, query: str) -> list[dict]:
    """复用 Agent 的混合文本检索参数，只查询已通过权限检查的绑定库。"""
    from __001__rag.chunk.utils.documents import build_query_embedding
    from __001__rag.search.es_service import es_service

    result = es_service.retrieve_chunks(
        kb_ids=[kb.id], question=query, embedding=build_query_embedding(query, model_name=kb.embd_id),
        page=1, size=6, top_k=1024, similarity_threshold=0.2, vector_similarity_weight=0.3,
        include_custom_kb=False,
    )
    return result.chunks


def build_knowledge_search(tenant_id: str, kb_id: str) -> BaseTool:
    """将检索范围固定在 Agent 绑定的知识库，并对每次调用检查权限。"""

    @tool
    def kb_search(query: str, runtime: ToolRuntime[AgentContext]) -> list[dict] | str:
        """按查询文本检索当前智能体知识库中的文档片段。"""
        user_id = runtime.context.user_id if runtime.context else ""
        kb = get_readable_knowledgebase(tenant_id, user_id, kb_id)
        if kb is None:
            return "当前用户无权读取该知识库，或知识库已停用。"
        return [
            {"document": chunk.get("docnm_kwd"), "content": chunk.get("content_with_weight", "")}
            for chunk in retrieve_knowledge_chunks(kb, query)
        ]

    return kb_search
