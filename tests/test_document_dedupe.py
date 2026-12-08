"""文档上传按原始内容去重的回归测试。"""

from __future__ import annotations

import csv
import hashlib
import sys
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.utils import timezone

from __001__rag.models import Document, DocumentVersion, File, File2Document, Knowledgebase
from __001__rag.utils.document_dedupe import (
    build_document_dedupe_key,
    choose_canonical_document,
    has_complete_indexing,
    required_index_modes,
)


def _make_kb(kb_id: str, *, tenant_id: str = "tenant-test", rag_mode: str = "text") -> Knowledgebase:
    return Knowledgebase.objects.create(
        id=kb_id,
        name=f"dedupe-{kb_id}",
        tenant_id=tenant_id,
        embd_id="test-embedding",
        permission="me",
        created_by="admin",
        parser_id="mineru",
        chunker_id="pdf_llm",
        chunker_config={},
        rag_mode=rag_mode,
    )


def _make_doc(
    kb: Knowledgebase,
    doc_id: str,
    *,
    name: str = "sample.txt",
    run: str = "0",
    index_modes: str = "",
    content_sha256: str | None = None,
    dedupe_key: str | None = None,
    create_date=None,
) -> Document:
    doc = Document.objects.create(
        id=doc_id,
        kb_id=kb.id,
        tenant_id=kb.tenant_id,
        parser_id="mineru",
        chunker_id="pdf_llm",
        chunker_config={},
        type=name.rsplit(".", 1)[-1],
        created_by="admin",
        name=name,
        size=5,
        run=run,
        index_modes=index_modes,
        content_sha256=content_sha256,
        dedupe_key=dedupe_key,
    )
    if create_date is not None:
        Document.objects.filter(id=doc_id).update(create_date=create_date)
        doc.refresh_from_db()
    return doc


def _upload(file_name: str, body: bytes, kb: Knowledgebase) -> dict:
    from __003__document.views import _upload_single_file

    return _upload_single_file(
        SimpleUploadedFile(file_name, body, content_type="text/plain"),
        kb,
        embd_id="test-embedding",
        parser_id="mineru",
        chunker_id="pdf_llm",
        chunker_config={},
    )


def test_dedupe_key_is_stable_and_scoped_to_tenant_and_kb():
    digest = hashlib.sha256(b"same bytes").hexdigest()

    assert build_document_dedupe_key("tenant-a", "kb-a", digest) == build_document_dedupe_key(
        "tenant-a", "kb-a", digest
    )
    assert build_document_dedupe_key("tenant-a", "kb-a", digest) != build_document_dedupe_key(
        "tenant-a", "kb-b", digest
    )
    assert build_document_dedupe_key("tenant-a", "kb-a", digest) != build_document_dedupe_key(
        "tenant-b", "kb-a", digest
    )


@pytest.mark.parametrize(
    ("rag_mode", "filename", "expected"),
    [
        ("text", "scan.png", {"text"}),
        ("vision", "scan.pdf", {"vision"}),
        ("hybrid", "scan.png", {"vision"}),
        ("hybrid", "scan.pdf", {"text", "vision"}),
        ("hybrid", "manual.docx", {"text"}),
    ],
)
def test_required_index_modes(rag_mode, filename, expected):
    assert required_index_modes(rag_mode, filename) == expected


def test_canonical_document_prefers_complete_current_mode_then_oldest():
    now = timezone.now()
    failed_old = SimpleNamespace(
        id="a-old", name="manual.txt", run="-1", index_modes="", create_date=now - timedelta(days=2)
    )
    complete_new = SimpleNamespace(
        id="b-new", name="manual.txt", run="1", index_modes="text", create_date=now
    )
    complete_oldest = SimpleNamespace(
        id="c-oldest", name="manual.txt", run="1", index_modes="text", create_date=now - timedelta(days=1)
    )

    assert has_complete_indexing(complete_new, "text")
    assert choose_canonical_document([failed_old, complete_new, complete_oldest], "text") is complete_oldest


@pytest.mark.django_db
def test_upload_skips_same_bytes_even_when_filename_differs(monkeypatch):
    from __003__document import views as document_views

    kb = _make_kb("kb-same")
    put = Mock()
    read = Mock(side_effect=lambda *_: BytesIO(b"identical document"))
    monkeypatch.setattr(document_views.minio_service, "put", put)
    monkeypatch.setattr(document_views.minio_service, "open_read", read)

    first = _upload("first.txt", b"identical document", kb)
    second = _upload("renamed.txt", b"identical document", kb)

    assert first["duplicate"] is False
    assert second["duplicate"] is True
    assert second["id"] == first["id"]
    assert second["uploaded_name"] == "renamed.txt"
    assert second["name"] == "first.txt"
    assert put.call_count == 1
    read.assert_called_once()
    assert Document.objects.filter(kb_id=kb.id).count() == 1
    assert File.objects.filter(parent_id=put.call_args.args[0]).count() == 1
    assert DocumentVersion.objects.filter(document_id=first["id"]).count() == 1


@pytest.mark.django_db
def test_equal_upload_digests_with_different_bytes_stay_separate(monkeypatch):
    from __003__document import views as document_views

    kb = _make_kb("kb-collision")
    objects = {}
    monkeypatch.setattr(document_views, "sha256_bytes", lambda _: "a" * 64)
    monkeypatch.setattr(document_views.minio_service, "put", lambda bucket, key, data, _: objects.update({(bucket, key): data}))
    monkeypatch.setattr(document_views.minio_service, "open_read", lambda bucket, key: BytesIO(objects[bucket, key]))

    first = _upload("manual.txt", b"first file", kb)
    second = _upload("manual.txt", b"other file", kb)
    repeated = _upload("copy.txt", b"other file", kb)

    assert not first["duplicate"] and not second["duplicate"]
    assert first["id"] != second["id"]
    assert repeated["duplicate"] and repeated["id"] == second["id"]
    assert len(objects) == 2
    assert Document.objects.filter(kb_id=kb.id, content_sha256="a" * 64).count() == 2
    assert Document.objects.filter(kb_id=kb.id).values("dedupe_key").distinct().count() == 2


@pytest.mark.django_db
def test_same_content_is_allowed_in_another_kb(monkeypatch):
    from __003__document import views as document_views

    kb_a = _make_kb("kb-a")
    kb_b = _make_kb("kb-b")
    put = Mock()
    monkeypatch.setattr(document_views.minio_service, "put", put)

    first = _upload("same.txt", b"shared bytes", kb_a)
    second = _upload("same.txt", b"shared bytes", kb_b)

    assert first["duplicate"] is False
    assert second["duplicate"] is False
    assert first["id"] != second["id"]
    assert Document.objects.count() == 2
    assert put.call_count == 2


@pytest.mark.django_db
def test_legacy_mode_new_same_name_files_use_different_object_keys(monkeypatch, settings):
    from __003__document import views as document_views

    settings.CHUNK_LEGACY_COMPAT = True
    kb = _make_kb("kb-legacy")
    put = Mock()
    monkeypatch.setattr(document_views.minio_service, "put", put)

    first = _upload("manual.txt", b"old content", kb)
    second = _upload("manual.txt", b"new content", kb)

    assert first["duplicate"] is False
    assert second["duplicate"] is False
    assert first["id"] != second["id"]
    assert Document.objects.filter(kb_id=kb.id).count() == 2
    assert put.call_count == 2
    assert put.call_args_list[0].args[1] != put.call_args_list[1].args[1]


@pytest.mark.django_db(transaction=True)
def test_concurrent_same_content_uploads_create_one_document(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    from django.db import close_old_connections
    from __003__document import views as document_views

    kb = _make_kb("kb-concurrent")
    upload_barrier = Barrier(2)
    stored_objects: dict[str, bytes] = {}
    removed_objects: list[str] = []
    storage_lock = Lock()

    def put(bucket: str, name: str, data: bytes, content_type: str) -> None:
        upload_barrier.wait(timeout=15)
        with storage_lock:
            stored_objects[name] = data

    def rm(bucket: str, name: str) -> None:
        with storage_lock:
            removed_objects.append(name)
            stored_objects.pop(name, None)

    monkeypatch.setattr(document_views.minio_service, "put", put)
    monkeypatch.setattr(document_views.minio_service, "rm", rm)
    monkeypatch.setattr(document_views.minio_service, "open_read", lambda _, name: BytesIO(stored_objects[name]))

    def upload(name: str) -> dict:
        close_old_connections()
        try:
            return _upload(name, b"same concurrent bytes", kb)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(upload, "concurrent-a.txt")
        second = executor.submit(upload, "concurrent-b.txt")
        results = [first.result(timeout=30), second.result(timeout=30)]

    assert sorted(result["duplicate"] for result in results) == [False, True]
    assert results[0]["id"] == results[1]["id"]
    assert Document.objects.filter(kb_id=kb.id).count() == 1
    assert File2Document.objects.filter(document_id=results[0]["id"]).count() == 1
    assert len(removed_objects) == 1
    assert len(stored_objects) == 1


@pytest.mark.parametrize(
    ("saved_location", "expected_object_name"),
    [("stored/custom/path", "stored/custom/path"), (None, "legacy-name.txt")],
)
@pytest.mark.django_db
def test_storage_address_prefers_location_then_legacy_name(
    monkeypatch, settings, saved_location, expected_object_name
):
    from __001__rag.storage import minio_service

    settings.CHUNK_LEGACY_COMPAT = False
    kb = _make_kb("kb-storage-address")
    doc = _make_doc(kb, "doc-storage-address", name="legacy-name.txt")
    file_obj = File.objects.create(
        id="file-storage-address",
        name="legacy-name.txt",
        parent_id=kb.id,
        created_by="admin",
        location=saved_location,
        size=12,
        type="txt",
        source_type="knowledgebase",
    )
    File2Document.objects.create(
        id="f2d-storage-address",
        file_id=file_obj.id,
        document_id=doc.id,
    )
    monkeypatch.setattr(minio_service, "normalize_bucket", lambda value: f"bucket-{value}")

    assert minio_service.get_storage_address(doc.id) == (
        f"bucket-{kb.id}", expected_object_name
    )


@pytest.mark.django_db
def test_backfill_dry_run_reports_duplicates_and_apply_assigns_one_key(
    monkeypatch, tmp_path
):
    from __001__rag.storage import minio_service

    kb = _make_kb("kb-backfill", rag_mode="text")
    old = _make_doc(
        kb,
        "doc-old",
        run="1",
        index_modes="text",
        create_date=timezone.now() - timedelta(days=2),
    )
    recent_failed = _make_doc(kb, "doc-failed", run="-1", create_date=timezone.now())
    contents = {old.id: b"same old bytes", recent_failed.id: b"same old bytes"}
    addresses = {doc_id: ("bucket-test", f"object-{doc_id}") for doc_id in contents}
    monkeypatch.setattr(minio_service, "get_storage_address", lambda doc_id: addresses[doc_id])
    monkeypatch.setattr(minio_service, "get", lambda bucket, name: contents[name.removeprefix("object-")])
    report = tmp_path / "dedupe.csv"

    call_command("backfill_document_dedupe", report=str(report))

    old.refresh_from_db()
    recent_failed.refresh_from_db()
    assert old.content_sha256 is None
    assert recent_failed.content_sha256 is None
    with report.open(encoding="utf-8-sig", newline="") as report_file:
        rows = list(csv.DictReader(report_file))
    assert {row["classification"] for row in rows} == {"canonical", "historical_duplicate"}
    assert {row["canonical_document_id"] for row in rows} == {old.id}

    call_command("backfill_document_dedupe", report=str(report), apply=True)

    old.refresh_from_db()
    recent_failed.refresh_from_db()
    assert old.content_sha256 == hashlib.sha256(b"same old bytes").hexdigest()
    assert old.dedupe_key
    assert recent_failed.content_sha256 == old.content_sha256
    assert recent_failed.dedupe_key is None


@pytest.mark.django_db
def test_deleting_canonical_promotes_historical_duplicate(monkeypatch):
    from __003__document import views as document_views
    from __001__rag.storage import minio_service

    kb = _make_kb("kb-promote")
    digest = hashlib.sha256(b"kept bytes").hexdigest()
    key = build_document_dedupe_key(kb.tenant_id, kb.id, digest)
    canonical = _make_doc(
        kb, "doc-canonical", content_sha256=digest, dedupe_key=key, run="1", index_modes="text"
    )
    remaining = _make_doc(
        kb, "doc-remaining", content_sha256=digest, run="1", index_modes="text",
        create_date=timezone.now() - timedelta(days=1),
    )
    monkeypatch.setattr(minio_service, "get_storage_address", Mock(side_effect=LookupError("no file row")))
    monkeypatch.setattr(document_views, "_decrement_kb_stats", lambda *args, **kwargs: None)
    monkeypatch.setattr(document_views, "_cleanup_doc_es_by_id", lambda *args, **kwargs: None)
    monkeypatch.setitem(
        sys.modules,
        "__010__colpali.tasks",
        SimpleNamespace(rebuild_kb_vision_index=lambda kb_id: 0),
    )

    assert document_views._delete_single_doc(canonical.id) is None
    remaining.refresh_from_db()
    assert remaining.dedupe_key == key
