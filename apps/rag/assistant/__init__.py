"""apps.rag.assistant — 助理配置读取抽象。"""

from __future__ import annotations

from apps.rag.assistant.base import AssistantConfig
from apps.rag.assistant.factory import (
    AssistantConfigError,
    build_assistant_config,
    resolve_assistant_config,
)
from apps.rag.assistant.service import AssistantService

__all__ = [
    "AssistantConfig",
    "AssistantConfigError",
    "AssistantService",
    "build_assistant_config",
    "resolve_assistant_config",
]
