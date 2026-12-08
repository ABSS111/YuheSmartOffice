"""Verify file equality against the original bytes after a digest match."""

from typing import BinaryIO

from minio.error import S3Error

from __001__rag.models import Document, Knowledgebase
from __001__rag.storage import minio_service
from __001__rag.utils.document_dedupe import build_document_dedupe_key, choose_canonical_document


def object_has_same_bytes(bucket: str, name: str, source: BinaryIO) -> bool:
    """Compare a seekable upload with MinIO without retaining a second file in memory."""
    position = source.tell()
    source.seek(0)
    try:
        with minio_service.open_read(bucket, name) as existing:
            while part := existing.read(1024 * 1024):
                if source.read(len(part)) != part:
                    return False
            return not source.read(1)
    except S3Error as exc:
        if exc.code in {"NoSuchKey", "NoSuchBucket"}:
            return False
        raise
    finally:
        # The same stream is used for subsequent comparisons and the final upload.
        source.seek(position)


def find_identical_document(
    kb: Knowledgebase, digest: str, source: BinaryIO, *, exclude_id: str | None = None,
) -> Document | None:
    tenant_id = kb.tenant_id or "default"
    key = build_document_dedupe_key(tenant_id, kb.id, digest)
    candidates = Document.objects.filter(tenant_id=tenant_id, kb_id=kb.id, content_sha256=digest)
    if exclude_id is not None:
        candidates = candidates.exclude(id=exclude_id)
    matches = []
    for candidate in candidates:
        try:
            bucket, name = minio_service.get_storage_address(candidate.id)
        except LookupError:
            if not candidate.location:
                continue
            bucket, name = minio_service.normalize_bucket(kb.id), candidate.location
        if object_has_same_bytes(bucket, name, source):
            # A version switch can move the current object while a candidate is being read.
            if not candidates.filter(id=candidate.id, location=candidate.location).exists():
                continue
            if candidate.dedupe_key == key:
                return candidate
            matches.append(candidate)
    return choose_canonical_document(matches, kb.rag_mode or "text")


def available_dedupe_key(kb: Knowledgebase, digest: str, doc_id: str) -> str:
    """Keep the normal key for its first owner and reserve distinct keys for collisions."""
    key = build_document_dedupe_key(kb.tenant_id or "default", kb.id, digest)
    if Document.objects.filter(dedupe_key=key).exclude(id=doc_id).exists():
        return f"collision:{doc_id}"
    return key
