"""apps.rag.search — Elasticsearch 检索服务。"""

from __future__ import annotations

# 3. 本地应用
from apps.rag.search.base import (
    FusionExpr,
    MatchDenseExpr,
    MatchSparseExpr,
    MatchTextExpr,
    OrderByExpr,
    SearchRequest,
    SearchResult,
    SparseVector,
)
from apps.rag.search.es_service import ESService, es_service

__all__ = [
    "ESService",
    "FusionExpr",
    "MatchDenseExpr",
    "MatchSparseExpr",
    "MatchTextExpr",
    "OrderByExpr",
    "SearchRequest",
    "SearchResult",
    "SparseVector",
    "es_service",
]
