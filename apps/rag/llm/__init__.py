"""apps.rag.llm - LLM call abstractions."""

from __future__ import annotations

# 3. 本地应用
from apps.rag.llm.base import (
    BaseChatModel,
    BaseEmbeddingModel,
    BaseRerankModel,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ModelConfig,
)
from apps.rag.llm.exceptions import LLMConfigError
from apps.rag.llm.factory import (
    build_chat_model,
    build_embedding_model,
    build_rerank_model,
    resolve_model_config,
    split_model_name_and_factory,
)
from apps.rag.llm.openai_compat import (
    OpenAICompatibleChatModel,
    OpenAICompatibleEmbeddingModel,
    OpenAICompatibleRerankModel,
)
from apps.rag.llm.service import LLMService

__all__ = [
    "BaseChatModel",
    "BaseEmbeddingModel",
    "BaseRerankModel",
    "ChatMessage",
    "ChatRequest",
    "ChatResponse",
    "ModelConfig",
    "OpenAICompatibleChatModel",
    "OpenAICompatibleEmbeddingModel",
    "OpenAICompatibleRerankModel",
    "LLMConfigError",
    "build_chat_model",
    "build_embedding_model",
    "build_rerank_model",
    "resolve_model_config",
    "split_model_name_and_factory",
    "LLMService",
]
