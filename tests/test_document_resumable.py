"""Resumable upload tests. Use isolated keys and optionally a real MinIO bucket."""

from __future__ import annotations

import hashlib
import os
import socket
from io import BytesIO
from urllib.parse import urlsplit
from unittest.mock import Mock
from uuid import uuid4

import pytest
from redis.exceptions import RedisError

from __001__rag.models import Document, DocumentUpload, DocumentVersion, File, File2Document, Knowledgebase
from __003__document import resumable

pytestmark = pytest.mark.django_db(transaction=True)
ROOT = "/v1/document/uploads"
BINARY = "application/octet-stream"


@pytest.fixture
def infrastructure(monkeypatch):
    redis = resumable._binary_redis()
    try:
        redis.ping()
    except RedisError as error:
        pytest.skip(f"Redis integration service unavailable: {type(error).__name__}")

    saved_uploads = []
    writes = []
    live_minio = os.environ.get("RAG_TEST_RESUME_MINIO") == "1"
    real_upload = resumable.minio_service.upload_file

    def upload_file(bucket, name, file_obj, size, content_type):
        if live_minio:
            real_upload(bucket, name, file_obj, size, content_type)
            content = resumable.minio_service.get(bucket, name)
        else:
            content = file_obj.read()
        writes.append((bucket, name, content))

    minio_put = Mock(side_effect=upload_file)
    monkeypatch.setattr(resumable.minio_service, "upload_file", minio_put)
    if not live_minio:
        monkeypatch.setattr(resumable.minio_service, "open_read", lambda bucket, name: BytesIO(
            next(content for parent, key, content in reversed(writes) if parent == bucket and key == name),
        ))
    yield redis, saved_uploads, writes, minio_put
    for upload_id in saved_uploads:
        redis.delete(resumable._staging_key(upload_id))
    if live_minio and writes:
        bucket = writes[0][0]
        for _, name, _ in writes:
            resumable.minio_service.rm(bucket, name)
        resumable.minio_service.storage.client.remove_bucket(bucket)


@pytest.fixture
def kb():
    return Knowledgebase.objects.create(
        id=uuid4().hex, name="resumable-test", tenant_id="resume-test",
        embd_id="test-embedding", created_by="admin", parser_id="mineru", chunker_id="fixed",
    )


@pytest.fixture
def upload(client, kb, infrastructure):
    client.defaults["HTTP_X_TENANT_ID"] = kb.tenant_id

    def start(content, name="test.pdf", client_id=None, target_document_id=""):
        payload = {
            "kb_id": kb.id, "client_id": client_id or uuid4().hex, "file_name": name,
            "size": len(content), "content_sha256": hashlib.sha256(content).hexdigest(),
            "content_type": "application/pdf",
            "target_document_id": target_document_id,
        }
        response = client.post(ROOT, payload, content_type="application/json")
        assert response.status_code == 200 and response.json()["code"] == 0
        data = response.json()["data"]
        infrastructure[1].append(data["upload_id"])
        return data["upload_id"], payload

    return start


def patch(client, upload_id, offset, data):
    return client.patch(f"{ROOT}/{upload_id}", data, content_type=BINARY, HTTP_UPLOAD_OFFSET=str(offset))


def complete(client, upload_id):
    return client.post(f"{ROOT}/{upload_id}/complete")


def test_broken_request_preserves_small_file_prefix_and_retry_is_idempotent(
    client, upload, infrastructure, kb, live_server,
):
    content = b"%PDF-1.4\n" + bytes(range(256)) * 800
    prefix = content[:120 * 1024]
    upload_id, payload = upload(content)
    path = f"{ROOT}/{upload_id}"
    redis, _, writes, minio_put = infrastructure

    address = urlsplit(live_server.url)
    headers = (
        f"PATCH {path} HTTP/1.1\r\n"
        f"Host: {address.netloc}\r\n"
        f"X-Tenant-Id: {kb.tenant_id}\r\n"
        f"Content-Type: {BINARY}\r\nContent-Length: {len(content)}\r\n"
        "Upload-Offset: 0\r\nConnection: close\r\n\r\n"
    )
    # End the TCP write side before the declared length has reached Django.
    with socket.create_connection((address.hostname, address.port), timeout=10) as connection:
        connection.sendall(headers.encode("ascii") + prefix)
        connection.shutdown(socket.SHUT_WR)
        response = connection.makefile("rb")
        assert b" 409 " in response.readline()
        response.close()
    assert int(redis.hget(resumable._staging_key(upload_id), "offset")) == len(prefix)
    assert DocumentUpload.objects.get(id=upload_id).confirmed_offset == len(prefix)
    assert not Document.objects.filter(kb_id=kb.id).exists()

    # Repeating initialization after a page reload discovers the same saved prefix.
    resumed = client.post(ROOT, payload, content_type="application/json").json()["data"]
    assert (resumed["upload_id"], resumed["offset"]) == (upload_id, len(prefix))
    assert client.get(path, HTTP_X_USER_ID="other-user").status_code == 404
    assert client.get(path, HTTP_X_TENANT_ID="other-tenant").status_code == 404
    stale = patch(client, upload_id, 0, content)
    assert stale.status_code == 409 and stale.json()["data"]["offset"] == len(prefix)
    assert complete(client, upload_id).status_code == 409
    assert patch(client, upload_id, len(prefix), content[len(prefix):]).json()["data"]["offset"] == len(content)

    first = complete(client, upload_id).json()["data"]
    second = complete(client, upload_id).json()["data"]
    assert first["id"] == second["id"] == upload_id
    assert Document.objects.filter(kb_id=kb.id).count() == 1
    assert Document.objects.get(id=upload_id).content_sha256 == payload["content_sha256"]
    assert File2Document.objects.filter(document_id=upload_id).count() == 1
    assert File.objects.filter(location=upload_id).count() == 1
    assert minio_put.call_count == 1 and writes[0][2] == content
    assert not redis.exists(resumable._staging_key(upload_id))


def test_lost_redis_bytes_override_mysql_and_bad_digest_resets_offset(client, upload, infrastructure, kb):
    content = b"\x00\xff\x81\x00"
    upload_id, _ = upload(content)
    path = f"{ROOT}/{upload_id}"
    redis = infrastructure[0]
    assert patch(client, upload_id, 0, content[:2]).status_code == 200
    redis.delete(resumable._staging_key(upload_id))
    assert client.get(path).json()["data"]["offset"] == 0
    assert DocumentUpload.objects.get(id=upload_id).confirmed_offset == 0
    assert patch(client, upload_id, 0, b"xxxx").status_code == 200
    assert complete(client, upload_id).status_code == 422
    assert client.get(path).json()["data"]["offset"] == 0
    assert not Document.objects.filter(kb_id=kb.id).exists()
    assert patch(client, upload_id, 0, content).status_code == 200
    assert complete(client, upload_id).json()["data"]["id"] == upload_id


def test_minio_failure_retains_staging_and_same_content_reuses_document(client, upload, infrastructure, kb):
    content = bytes(range(256)) * (resumable.PATCH_BYTES // 256) + b"final chunk"
    upload_id, _ = upload(content)
    duplicate_id, _ = upload(content, name="renamed.pdf")
    redis, _, writes, minio_put = infrastructure
    for session_id in (upload_id, duplicate_id):
        for start in range(0, len(content), resumable.PATCH_BYTES):
            response = patch(client, session_id, start, content[start:start + resumable.PATCH_BYTES])
            assert response.status_code == 200
    original = minio_put.side_effect
    minio_put.side_effect = OSError("simulated MinIO write failure")
    assert complete(client, upload_id).status_code == 503
    assert client.get(f"{ROOT}/{upload_id}").json()["data"]["offset"] == len(content)
    assert redis.exists(resumable._staging_key(upload_id))
    assert not Document.objects.filter(kb_id=kb.id).exists()

    minio_put.side_effect = original
    assert complete(client, upload_id).json()["data"]["id"] == upload_id
    duplicate = complete(client, duplicate_id).json()["data"]
    assert duplicate["duplicate"] and duplicate["id"] == upload_id
    assert Document.objects.filter(kb_id=kb.id).count() == 1
    assert len(writes) == 1 and writes[0][2] == content


def test_resume_upload_can_register_a_new_version_of_the_same_document(client, upload, infrastructure, kb):
    base_id, _ = upload(b"first version")
    patch(client, base_id, 0, b"first version")
    original = complete(client, base_id).json()["data"]
    version_id, _ = upload(b"second version", target_document_id=original["id"])
    patch(client, version_id, 0, b"second version")

    first = complete(client, version_id).json()["data"]
    second = complete(client, version_id).json()["data"]

    assert first["id"] == second["id"] == original["id"]
    assert first["version_id"] == second["version_id"] == version_id
    assert Document.objects.filter(kb_id=kb.id).count() == 1
    entries = list(DocumentVersion.objects.filter(document_id=original["id"]).order_by("version"))
    assert [(row.version, row.is_current) for row in entries] == [(1, "1"), (2, "0")]
    assert entries[0].location != entries[1].location
    assert [write[2] for write in infrastructure[2]] == [b"first version", b"second version"]


def test_version_upload_verifies_bytes_after_matching_digest(client, upload, infrastructure):
    first_bytes, changed_bytes = b"original", b"modified"
    base_id, _ = upload(first_bytes)
    patch(client, base_id, 0, first_bytes)
    original = complete(client, base_id).json()["data"]

    same_id, _ = upload(first_bytes, target_document_id=original["id"])
    patch(client, same_id, 0, first_bytes)
    assert complete(client, same_id).json()["data"]["duplicate"]

    # Simulate a digest collision while leaving the original MinIO bytes intact.
    DocumentVersion.objects.filter(document_id=original["id"], is_current="1").update(
        content_sha256=hashlib.sha256(changed_bytes).hexdigest(),
    )
    changed_id, _ = upload(changed_bytes, target_document_id=original["id"])
    patch(client, changed_id, 0, changed_bytes)
    result = complete(client, changed_id).json()["data"]

    assert not result["duplicate"] and result["id"] == original["id"]
    assert DocumentVersion.objects.get(id=result["version_id"]).version == 2
    assert [write[2] for write in infrastructure[2]] == [first_bytes, changed_bytes]
