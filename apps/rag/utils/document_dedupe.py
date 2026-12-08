"""文档上传去重使用的稳定哈希和主记录选择规则。"""

from __future__ import annotations

import hashlib
import pathlib
from typing import Iterable


VISION_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff"})


def build_document_dedupe_key(tenant_id: str, kb_id: str, content_sha256: str) -> str:
    """生成知识库范围内的唯一去重键。"""
    identity = "\0".join((tenant_id or "default", kb_id or "", content_sha256 or ""))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def required_index_modes(rag_mode: str, filename: str) -> set[str]:
    """返回该文件在当前知识库模式下完成入库所需的索引模式。"""
    mode = (rag_mode or "text").lower()
    extension = pathlib.Path(filename or "").suffix.lower()
    if mode == "vision":
        return {"vision"}
    if mode == "hybrid":
        if extension in VISION_EXTENSIONS:
            return {"vision"}
        if extension == ".pdf":
            return {"text", "vision"}
        return {"text"}
    return {"text"}


def has_complete_indexing(document: object, rag_mode: str) -> bool:
    """判断文档是否完成了当前检索模式要求的索引。"""
    if str(getattr(document, "run", "")) != "1":
        return False
    indexed_modes = {
        part for part in str(getattr(document, "index_modes", "") or "").split(",") if part
    }
    return required_index_modes(rag_mode, str(getattr(document, "name", "") or "")) <= indexed_modes


def choose_canonical_document(documents: Iterable[object], rag_mode: str) -> object | None:
    """优先选当前模式索引完整的文档，并列时选最早创建的记录。"""
    candidates = list(documents)
    if not candidates:
        return None

    def sort_key(document: object) -> tuple[int, str, str]:
        complete_rank = 0 if has_complete_indexing(document, rag_mode) else 1
        created = getattr(document, "create_date", None)
        created_key = created.isoformat() if hasattr(created, "isoformat") else str(created or "9999")
        return complete_rank, created_key, str(getattr(document, "id", ""))

    return min(candidates, key=sort_key)
