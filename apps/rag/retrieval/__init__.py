"""检索方法模块。

提供可插拔的检索策略：
- HybridRetriever：混合检索（关键词 + 向量融合）
- KeywordRetriever：纯关键词检索
- VectorRetriever：纯向量检索
"""

from __future__ import annotations

from apps.rag.retrieval.base import BaseRetriever
from apps.rag.retrieval.hybrid import HybridRetriever
from apps.rag.retrieval.keyword import KeywordRetriever
from apps.rag.retrieval.vector import VectorRetriever

__all__ = [
    "BaseRetriever",
    "HybridRetriever",
    "KeywordRetriever",
    "VectorRetriever",
]
