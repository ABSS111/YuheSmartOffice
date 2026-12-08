"""Store immutable document revisions and publish one revision at a time."""

from contextlib import nullcontext
from copy import copy
from io import BytesIO
from pathlib import Path

from celery import shared_task
from django.db import transaction
from django.db.models import F
from django.db.models.functions import Greatest
from django.utils import timezone
from filelock import FileLock, Timeout
from loguru import logger

from __001__rag.cache.result_version import bump_answer_cache_version
from __001__rag.models import Document, DocumentVersion, File, File2Document, Knowledgebase, RUN_DONE, RUN_RUNNING
from __001__rag.search import es_service
from __001__rag.storage import minio_service
from __001__rag.task import chunk_to_dict, version_chunk_data
from __001__rag.task.process_chunk import process_chunk_and_index
from __001__rag.tasks import _materialize_upload, prepare_text_chunks
from __001__rag.utils import sha256_bytes
from __010__colpali.paths import DATA_DIR

from .file_identity import available_dedupe_key, find_identical_document, object_has_same_bytes


BUSY_STATES = ("queued", "building")
IMAGE_TYPES = {"png", "jpg", "jpeg", "bmp", "webp", "tif", "tiff"}


class VersionConflict(ValueError):
    pass


def store_document_version(upload, kb, file_obj):
    """Reserve a version number under the document lock and store its source once."""
    doc = Document.objects.select_for_update().get(
        id=upload.target_document_id, kb_id=kb.id, tenant_id=upload.tenant_id,
    )
    versions = DocumentVersion.objects.filter(document_id=doc.id)
    current = versions.filter(is_current="1").first()
    if current is None:
        _, original_location = minio_service.get_storage_address(doc.id)
        current = versions.create(
            id=doc.id, document_id=doc.id, tenant_id=doc.tenant_id, kb_id=doc.kb_id, version=1,
            file_name=doc.name, file_size=doc.size or 0, location=original_location,
            content_sha256=doc.content_sha256 or "", created_by=doc.created_by, is_current="1",
        )
    if (current.content_sha256 or doc.content_sha256) == upload.content_sha256:
        bucket, location = minio_service.get_storage_address(doc.id)
        if object_has_same_bytes(bucket, location, file_obj):
            return doc, current, True
    latest = versions.order_by("-version").first()
    location = f"versions/{doc.id}/{upload.id}"
    minio_service.upload_file(
        minio_service.normalize_bucket(kb.id), location, file_obj, upload.size, upload.content_type,
    )
    version = versions.create(
        id=upload.id, document_id=doc.id, tenant_id=doc.tenant_id, kb_id=doc.kb_id, version=latest.version + 1,
        file_name=upload.file_name, file_size=upload.size, location=location,
        content_sha256=upload.content_sha256, created_by=upload.user_id, is_current="0",
    )
    return doc, version, False


def queue_document_version(doc, version):
    from __001__rag.utils.ids import get_uuid

    versions = DocumentVersion.objects.filter(document_id=doc.id)
    with transaction.atomic():
        doc = Document.objects.select_for_update().get(id=doc.id)
        version = versions.get(id=version.id)
        busy = versions.filter(activation_status__in=BUSY_STATES).first()
        if busy and busy.id != version.id:
            raise VersionConflict("该文档已有版本正在切换。")
        if busy or version.is_current == "1":
            return version
        if doc.run == RUN_RUNNING:
            raise VersionConflict("文档正在解析，请在解析结束后切换版本。")
        if not version.location:
            raise VersionConflict("目标版本缺少原文件地址。")
        version.activation_id = get_uuid()
        version.activation_status = "queued"
        version.activation_error = ""
        version.save(update_fields=["activation_id", "activation_status", "activation_error"])
    mode = Knowledgebase.objects.filter(id=doc.kb_id).values_list("rag_mode", flat=True).first()
    try:
        activate_document_version.apply_async(
            args=(doc.id, version.id, version.activation_id),
            queue="vision" if mode in {"vision", "hybrid"} else "default",
        )
    except Exception:
        versions.filter(id=version.id, activation_id=version.activation_id, activation_status="queued").update(
            activation_status="failed", activation_error="版本切换任务未能入队，请重试。",
        )
        raise
    return version


def _prepare_text(doc, version, source, mode):
    if mode == "vision" or (mode == "hybrid" and doc.type in IMAGE_TYPES):
        return 0, 0
    count = es_service.count_document_version(doc.kb_id, doc.id, version.id)
    if count and count == version.text_chunk_count:
        return count, version.text_token_count

    # Restart an incomplete staging run without touching any published version.
    if count:
        es_service.delete_document_version(doc.kb_id, doc.id, version.id)
    chunks, markdown_chars, _ = prepare_text_chunks(doc, source, version.file_name, mode, lambda *_: None)
    if not chunks and mode == "text":
        raise ValueError("目标版本没有可索引的文本。")
    config = doc.chunker_config or {}
    for index, chunk in enumerate(chunks):
        data = chunk_to_dict(chunk, idx=index)
        version_chunk_data(data, version)
        process_chunk_and_index.run(
            data, auto_keywords=int(config.get("auto_keywords", 20)),
            auto_questions=int(config.get("auto_questions", 5)), doc_id=doc.id,
            kb_id=doc.kb_id, doc_name=doc.name, staged=True,
        )
    tokens = sum(int(chunk.metadata.get("token_num") or 0) for chunk in chunks) or markdown_chars // 4
    if chunks:
        es_service.client.indices.refresh(index=es_service.chunk_index_name(doc.kb_id))
        if es_service.count_document_version(doc.kb_id, doc.id, version.id) != len(chunks):
            raise RuntimeError("目标版本的 ES 切片写入不完整。")
    DocumentVersion.objects.filter(id=version.id).update(text_chunk_count=len(chunks), text_token_count=tokens)
    return len(chunks), tokens


def _prepare_vision(doc, target, version, source, mode):
    from __010__colpali.paths import BYALDI_DIR, local_upload_path

    previous_path = local_upload_path(doc) or ""
    path = _materialize_upload(target, source)
    if mode not in {"vision", "hybrid"}:
        return nullcontext(lambda: False), 0
    from __010__colpali.index.vision_index import VisionDocument, stage_vision_document
    from __010__colpali.local_paths import get_default_indexer_model

    visual = target.type in IMAGE_TYPES | {"pdf", "doc", "docx"}
    if not visual and mode == "vision":
        raise ValueError("目标版本文件类型无法建立页图索引。")
    enabled = visual and doc.status == "1"
    pages = 0
    if enabled:
        from __010__colpali.index.converters import convert_file_to_pdf, count_pages

        pages = count_pages(convert_file_to_pdf(path))
        if not pages:
            raise ValueError("目标版本没有可索引的页图。")
    stage = stage_vision_document(
        doc.kb_id, VisionDocument(path, doc.id, version.file_name, version.id, previous_path),
        BYALDI_DIR, get_default_indexer_model(), remove_only=not enabled,
    )
    return stage, pages


def _activate(doc_id, version):
    doc = Document.objects.get(id=doc_id, kb_id=version.kb_id, tenant_id=version.tenant_id)
    versions = DocumentVersion.objects.filter(document_id=doc.id)
    current = versions.get(is_current="1")
    initial_id = versions.filter(version=1).values_list("id", flat=True).first()
    kb = Knowledgebase.objects.get(id=doc.kb_id)
    mode = kb.rag_mode or "text"
    bucket = minio_service.normalize_bucket(kb.id)
    source = minio_service.get(bucket, version.location)
    digest = sha256_bytes(source)
    if version.content_sha256 and digest != version.content_sha256:
        raise ValueError("MinIO 中的文件内容与版本摘要不一致。")
    original = BytesIO(source)
    if find_identical_document(kb, digest, original, exclude_id=doc.id):
        raise VersionConflict("目标文件内容已作为本知识库的另一份文档存在。")
    target = copy(doc)
    target.name = version.file_name
    target.type = Path(version.file_name).suffix.lstrip(".").lower()
    target.location = version.location

    chunks, tokens = _prepare_text(target, version, source, mode)
    stage, pages = _prepare_vision(doc, target, version, source, mode)
    with stage as publish_vision:
        switched_es = False
        try:
            with transaction.atomic():
                Knowledgebase.objects.select_for_update().only("id").get(id=kb.id)
                live = Document.objects.select_for_update().get(id=doc.id)
                if (
                    not versions.filter(id=current.id, is_current="1").exists()
                    or not versions.filter(id=version.id, activation_id=version.activation_id).exists()
                    or live.run == RUN_RUNNING
                    or live.status != doc.status
                    or (live.parser_id, live.chunker_id, live.chunker_config)
                    != (doc.parser_id, doc.chunker_id, doc.chunker_config)
                ):
                    raise VersionConflict("文档当前状态已变更，请重新发起版本切换。")
                if find_identical_document(kb, digest, original, exclude_id=doc.id):
                    raise VersionConflict("目标文件内容已作为本知识库的另一份文档存在。")
                dedupe_key = available_dedupe_key(kb, digest, doc.id)
                switched_es = True
                es_service.switch_document_version(doc.kb_id, doc.id, version.id, initial_id, int(live.status))
                if current.text_chunk_count is None and live.chunk_num:
                    # Existing v1 slices were tagged by the switch, so they can now be reused on rollback.
                    old_count = es_service.count_document_version(doc.kb_id, doc.id, current.id)
                    if old_count:
                        versions.filter(id=current.id).update(text_chunk_count=old_count, text_token_count=live.token_num)
                publish_vision()

                # Existing downloads still resolve the active file through File2Document.
                link = File2Document.objects.filter(document_id=doc.id).first()
                updated = link and File.objects.filter(id=link.file_id).update(
                    name=version.file_name, location=version.location, size=version.file_size, type=target.type,
                )
                if not updated:
                    raise ValueError("文档缺少原文件关联。")
                versions.filter(is_current="1").update(is_current="0")
                versions.filter(id=version.id).update(
                    is_current="1", content_sha256=digest, activation_status="ready", activation_error="",
                )
                Document.objects.filter(id=doc.id).update(
                    name=version.file_name, type=target.type, size=version.file_size,
                    location=version.location, content_sha256=digest, dedupe_key=dedupe_key,
                    chunk_num=chunks, page_num=pages, token_num=tokens,
                    index_modes=",".join(name for name, count in (("text", chunks), ("vision", pages)) if count),
                    run=RUN_DONE, progress=1.0, progress_msg=f"已切换到 v{version.version}",
                    update_date=timezone.now(),
                )
                Knowledgebase.objects.filter(id=kb.id).update(
                    chunk_num=Greatest(F("chunk_num") + chunks - live.chunk_num, 0),
                    page_num=Greatest(F("page_num") + pages - live.page_num, 0),
                )
                bump_answer_cache_version(kb.id)
        except Exception:
            if switched_es:
                es_service.switch_document_version(doc.kb_id, doc.id, current.id, initial_id, int(live.status))
            raise


@shared_task(acks_late=True, reject_on_worker_lost=True)
def activate_document_version(doc_id, version_id, activation_id):
    """Activate a revision from its own stored bytes, including on rollback."""
    versions = DocumentVersion.objects.filter(document_id=doc_id, id=version_id, activation_id=activation_id)
    try:
        with FileLock(Path(DATA_DIR) / f".document-version-{doc_id}.lock", timeout=0):
            version = versions.filter(activation_status__in=BUSY_STATES).first()
            if version is None:
                return
            versions.update(activation_status="building")
            try:
                _activate(doc_id, version)
            except Exception as exc:
                logger.exception("文档版本切换失败 doc_id={} version_id={}", doc_id, version_id)
                message = str(exc) if isinstance(exc, ValueError) else "建索或发布失败，请重试。"
                versions.update(activation_status="failed", activation_error=message[:1000])
    except Timeout:
        logger.info("版本任务正在执行 doc_id={} version_id={}", doc_id, version_id)
