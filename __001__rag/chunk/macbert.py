"""Independent MacBERT parent-child chunking adapter.

This module uses a lazy HuggingFace tokenizer when available,
and tests can inject a lightweight tokenizer object.
"""

from __future__ import annotations

# 1. Python 标准库
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# 2. 第三方库
from django.conf import settings

# 3. 本地应用
from __001__rag.chunk.utils.sectioning import DEFAULT_CHUNK_OVERLAP, split_text_by_token_budget
from __001__rag.nlp.utils import estimate_token_count
from __001__rag.utils import get_uuid

@dataclass(slots=True)
class MacBERTChunk:
    """One child chunk produced by the MacBERT parent-child adapter."""

    content: str
    parent_group_id: str
    child_index: int
    token_num: int
    metadata: dict[str, Any]


class MacBERTChunker:
    """Parent-child chunker with optional MacBERT tokenizer based token counts."""

    def __init__(
        self,
        *,
        model_name: str | None = None,
        chunk_token_num: int | None = None,
        parent_group_size: int | None = None,
        chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
        tokenizer: Any | None = None,
        tokenizer_loader: Callable[[str], Any] | None = None,
    ) -> None:
        self.model_name = model_name or getattr(settings, "MACBERT_MODEL_NAME", "")
        self.chunk_token_num = int(chunk_token_num or getattr(settings, "MACBERT_CHUNK_TOKEN_NUM", 256) or 256)
        self.parent_group_size = int(parent_group_size or getattr(settings, "MACBERT_PARENT_GROUP_SIZE", 4) or 4)
        self.chunk_overlap = chunk_overlap
        self._tokenizer = tokenizer
        self._tokenizer_loader = tokenizer_loader

    def chunk_text(self, text: str) -> list[MacBERTChunk]:
        """Chunk text into child chunks and group adjacent children by parent id."""
        child_texts = split_text_by_token_budget(
            text,
            self.chunk_token_num,
            overlap=self.chunk_overlap,
            count_tokens=self._count_tokens,
        )

        chunks: list[MacBERTChunk] = []
        parent_group_id = ""
        for idx, content in enumerate(child_texts):
            if idx % max(self.parent_group_size, 1) == 0:
                parent_group_id = get_uuid()
            token_num = self._count_tokens(content)
            chunks.append(
                MacBERTChunk(
                    content=content,
                    parent_group_id=parent_group_id,
                    child_index=idx,
                    token_num=token_num,
                    metadata={
                        "chunk_method": "macbert_parent_child",
                        "parent_group_id": parent_group_id,
                        "chunk_tokens": token_num,
                        "child_index": idx,
                    },
                )
            )
        return chunks

    def _count_tokens(self, text: str) -> int:
        tokenizer = self._get_tokenizer()
        if tokenizer is None:
            return estimate_token_count(text)
        try:
            encoded = tokenizer(text, add_special_tokens=False)
            input_ids = encoded.get("input_ids") if isinstance(encoded, dict) else encoded
            return len(input_ids or [])
        except Exception:
            return estimate_token_count(text)

    def _get_tokenizer(self) -> Any | None:
        if self._tokenizer is not None:
            return self._tokenizer
        if not self.model_name:
            return None
        try:
            loader = self._tokenizer_loader or _load_hf_tokenizer
            self._tokenizer = loader(self.model_name)
            return self._tokenizer
        except Exception:
            return None


def _load_hf_tokenizer(model_name: str) -> Any:
    # 延迟加载重型 ML 依赖，避免 import 时拉取 transformers
    from transformers import AutoTokenizer

    return AutoTokenizer.from_pretrained(model_name)
