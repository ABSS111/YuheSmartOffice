"""Knowledge-base document uploads that resume from Redis-confirmed bytes."""

from __future__ import annotations

import hashlib
import tempfile
from functools import lru_cache

from django.conf import settings
from django.db import transaction
from django.http import UnreadablePostError
from django.utils import timezone
from django.utils.crypto import salted_hmac
from loguru import logger
from redis import Redis
from redis.exceptions import RedisError
from rest_framework import serializers
from rest_framework.decorators import api_view
from rest_framework.response import Response

from __001__rag.models import Document, DocumentUpload, Knowledgebase
from __001__rag.ops import require_kb_access, require_role, request_tenant_id, request_user_id
from __001__rag.storage import minio_service
from __001__rag.utils import success_response

from .views import _get_processing_options, _register_uploaded_file, _upload_result

PATCH_BYTES = 2 * 1024 * 1024
READ_BYTES = 64 * 1024
STAGING_TTL_SECONDS = 24 * 60 * 60

# One expiring hash keeps the committed offset and its bytes together. The
# compare-and-append protects against two retries writing at the same offset.
APPEND_PART = """
local offset = tonumber(redis.call('HGET', KEYS[1], 'offset') or '0')
if offset ~= tonumber(ARGV[1]) then
    return {0, offset}
end
local end_offset = offset + string.len(ARGV[2])
redis.call('HSET', KEYS[1], ARGV[1], ARGV[2], 'offset', end_offset)
redis.call('EXPIRE', KEYS[1], ARGV[3])
return {1, end_offset}
"""


class UploadInitSerializer(serializers.Serializer):
    kb_id = serializers.CharField(max_length=64)
    client_id = serializers.RegexField(r"^[a-f0-9]{32}$")
    file_name = serializers.CharField(max_length=255, trim_whitespace=False)
    # Document.size uses a signed MySQL INTEGER for the final record.
    size = serializers.IntegerField(min_value=0, max_value=2**31 - 1)
    content_sha256 = serializers.RegexField(r"^[a-f0-9]{64}$")
    content_type = serializers.CharField(max_length=255, default="application/octet-stream")
    target_document_id = serializers.CharField(max_length=64, allow_blank=True, default="")


@lru_cache(maxsize=1)
def _binary_redis() -> Redis:
    # The shared JSON cache client decodes responses as text.
    return Redis(
        host=settings.REDIS_HOST, port=settings.REDIS_PORT, password=settings.REDIS_PASSWORD or None,
        db=settings.REDIS_DB_CACHE, decode_responses=False, socket_timeout=5, socket_connect_timeout=5,
    )


def _staging_key(upload_id: str) -> str:
    return f"document:upload:v1:{upload_id}"


def _offset(upload: DocumentUpload) -> int:
    if upload.document_id:
        return upload.size
    return int(_binary_redis().hget(_staging_key(upload.id), "offset") or 0)


def _record_offset(upload: DocumentUpload, offset: int) -> None:
    # Redis may have expired or lost newer bytes after a restart. Use a
    # conditional update so a query does not overwrite a concurrent checkpoint.
    if offset != upload.confirmed_offset:
        DocumentUpload.objects.filter(
            id=upload.id, document_id="", confirmed_offset=upload.confirmed_offset,
        ).update(confirmed_offset=offset, update_date=timezone.now())


def _upload_status(upload: DocumentUpload, offset: int) -> dict:
    return {
        "upload_id": upload.id, "offset": offset, "size": upload.size,
        "status": "completed" if upload.document_id else "uploading",
        "document_id": upload.document_id or None, "patch_bytes": PATCH_BYTES,
    }


def _error(message: str, status: int, data=None) -> Response:
    return Response({"code": status, "msg": message, "data": data}, status=status)


def _upload_lookup(request, upload_id: str, *, lock: bool = False):
    rows = DocumentUpload.objects
    if lock:
        rows = rows.select_for_update()
    upload = rows.filter(
        id=upload_id, tenant_id=request_tenant_id(request), user_id=request_user_id(request),
    ).first()
    if upload is None:
        return None, None, _error("上传会话不存在。", 404)
    kb = Knowledgebase.objects.filter(id=upload.kb_id, tenant_id=upload.tenant_id).first()
    if kb is None:
        return None, None, _error("知识库不存在。", 404)
    return upload, kb, require_kb_access(request, kb.id, "write")


@api_view(["POST"])
def upload_create(request) -> Response:
    denied = require_role(request, "editor")
    if denied is not None:
        return denied
    serializer = UploadInitSerializer(data=request.data)
    if not serializer.is_valid():
        return _error(str(serializer.errors), 400)
    fields = dict(serializer.validated_data)
    client_id = fields.pop("client_id")
    fields["tenant_id"] = request_tenant_id(request)
    fields["user_id"] = request_user_id(request)
    kb = Knowledgebase.objects.filter(id=fields["kb_id"], tenant_id=fields["tenant_id"]).first()
    if kb is None:
        return _error("知识库不存在。", 404)
    denied = require_kb_access(request, kb.id, "write")
    if denied is not None:
        return denied

    if fields["target_document_id"] and not Document.objects.filter(
        id=fields["target_document_id"], kb_id=kb.id, tenant_id=fields["tenant_id"],
    ).exists():
        return _error("目标文档不存在。", 404)

    # A stable, scoped request ID makes creation retryable if its response is lost.
    identity = "\0".join((fields["tenant_id"], fields["user_id"], kb.id, client_id))
    upload_id = salted_hmac("document-upload", identity, algorithm="sha256").hexdigest()[:32]
    upload, created = DocumentUpload.objects.get_or_create(id=upload_id, defaults=fields)
    if not created and any(getattr(upload, field) != value for field, value in fields.items()):
        return _error("上传会话的文件信息与本次请求不一致。", 409)
    try:
        offset = _offset(upload)
    except RedisError:
        return _error("暂存服务暂时不可用，请重试。", 503)
    _record_offset(upload, offset)
    return success_response(_upload_status(upload, offset))


@api_view(["GET", "PATCH"])
def upload_transfer(request, upload_id: str) -> Response:
    upload, _, denied = _upload_lookup(request, upload_id)
    if denied is not None:
        return denied
    try:
        offset = _offset(upload)
        if request.method == "GET":
            _record_offset(upload, offset)
            response = success_response(_upload_status(upload, offset))
            response["Cache-Control"] = "no-store"
            return response
        if upload.document_id:
            return _error("此上传已经完成。", 409, _upload_status(upload, offset))
        return _receive_patch(request, upload, offset)
    except RedisError:
        return _error("暂存服务暂时不可用，请查询进度后重试。", 503)


def _receive_patch(request, upload: DocumentUpload, offset: int) -> Response:
    if request.content_type != "application/octet-stream":
        return _error("上传字节需要 application/octet-stream。", 415)
    try:
        start = int(request.headers.get("Upload-Offset", ""))
        length = int(request.headers.get("Content-Length", ""))
    except ValueError:
        return _error("需要有效的 Upload-Offset 和 Content-Length。", 400)
    if start != offset:
        _record_offset(upload, offset)
        return _error("偏移已变化，请查询后继续。", 409, _upload_status(upload, offset))
    if not 0 < length <= min(PATCH_BYTES, upload.size - offset):
        return _error("本次上传的字节数超出剩余文件大小或请求上限。", 400)

    expected_end = offset + length
    # Smaller reads let even an interrupted small file have a saved prefix.
    read_size = max(1, min(READ_BYTES, length // 8))
    client = _binary_redis()
    key = _staging_key(upload.id)
    try:
        while offset < expected_end:
            data = request.read(min(read_size, expected_end - offset))
            if not data:
                break
            saved, offset = client.eval(APPEND_PART, 1, key, offset, data, STAGING_TTL_SECONDS)
            if not saved:
                return _error("偏移已变化，请查询后继续。", 409, _upload_status(upload, offset))
    except (UnreadablePostError, OSError):
        # A disconnected client cannot receive this result, but the previously
        # saved bytes and offset are available when it queries the session.
        pass
    finally:
        _record_offset(upload, offset)
    if offset != expected_end:
        return _error("文件传输中断，请按当前偏移重试。", 409, _upload_status(upload, offset))
    return success_response(_upload_status(upload, offset))


def _clear_staging(upload_id: str) -> None:
    try:
        _binary_redis().delete(_staging_key(upload_id))
    except RedisError:
        logger.warning("上传暂存清理失败，等待过期 upload_id={}", upload_id)


@api_view(["POST"])
def upload_complete(request, upload_id: str) -> Response:
    try:
        with transaction.atomic():
            upload, kb, denied = _upload_lookup(request, upload_id, lock=True)
            if denied is not None:
                return denied
            if upload.document_id:
                doc = Document.objects.filter(
                    id=upload.document_id, kb_id=upload.kb_id, tenant_id=upload.tenant_id,
                ).first()
                if doc is None:
                    return _error("此会话登记的文档已删除，请重新选择文件上传。", 410)
                return success_response(_completed_result(upload, doc))
            return _complete_file(upload, kb)
    except Exception:
        logger.exception("上传完成失败 upload_id={}", upload_id)
        return _error("文件登记暂时失败，请重试完成上传。", 503)


def _complete_file(upload: DocumentUpload, kb: Knowledgebase) -> Response:
    offset = _offset(upload)
    _record_offset(upload, offset)
    if offset != upload.size:
        return _error("文件字节尚未收齐。", 409, _upload_status(upload, offset))

    client = _binary_redis()
    key = _staging_key(upload.id)
    digest = hashlib.sha256()
    # Materialize the verified document on disk only during finalization. This
    # keeps memory bounded and gives the MinIO retry logic a seekable stream.
    with tempfile.TemporaryFile() as file_obj:
        position = 0
        while position < upload.size:
            part = client.hget(key, str(position))
            if not part or position + len(part) > upload.size:
                _clear_staging(upload.id)
                DocumentUpload.objects.filter(id=upload.id).update(confirmed_offset=0)
                return _error("上传暂存已失效，请从头继续上传。", 409, _upload_status(upload, 0))
            file_obj.write(part)
            digest.update(part)
            position += len(part)
        if digest.hexdigest() != upload.content_sha256:
            _clear_staging(upload.id)
            DocumentUpload.objects.filter(id=upload.id).update(confirmed_offset=0)
            return _error("文件 SHA-256 校验失败，请重新上传同一文件。", 422, _upload_status(upload, 0))

        file_obj.seek(0)
        if upload.target_document_id:
            from .versions import store_document_version

            try:
                doc, version, upload.duplicate = store_document_version(upload, kb, file_obj)
            except Document.DoesNotExist:
                return _error("目标文档已删除。", 410)
            upload.document_version_id = version.id
            result = _completed_result(upload, doc)
        else:
            embd_id, parser_id, chunker_id, chunker_config = _get_processing_options(kb)
            result = _register_uploaded_file(
                kb, file_name=upload.file_name, file_size=upload.size, content_sha256=upload.content_sha256,
                embd_id=embd_id, parser_id=parser_id, chunker_id=chunker_id, chunker_config=chunker_config,
                source=file_obj,
                # A retry after a lost MinIO response uses the same reserved key.
                doc_id=upload.id, write_object=lambda bucket, name: minio_service.upload_file(
                    bucket, name, file_obj, upload.size, upload.content_type,
                ),
            )
        upload.document_id = result["id"]
        upload.duplicate = result["duplicate"]
        upload.confirmed_offset = upload.size
        upload.save(update_fields=["document_id", "document_version_id", "duplicate", "confirmed_offset", "update_date"])
        transaction.on_commit(lambda: _clear_staging(upload.id))
        return success_response(result)


def _completed_result(upload, doc):
    result = _upload_result(doc, duplicate=upload.duplicate, uploaded_name=upload.file_name)
    if upload.document_version_id:
        result["version_id"] = upload.document_version_id
    return result
