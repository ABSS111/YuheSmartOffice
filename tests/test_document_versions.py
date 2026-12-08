from contextlib import contextmanager
from unittest.mock import Mock
from uuid import uuid4

import pytest

from __001__rag.models import Document, DocumentVersion, File, File2Document, Knowledgebase
from __001__rag.utils.files import sha256_bytes
from __003__document import versions


@pytest.fixture
def versioned_document(db):
    kb = Knowledgebase.objects.create(
        id=uuid4().hex, tenant_id="version-test", name="versions", rag_mode="hybrid",
        created_by="admin", embd_id="test-embedding", parser_id="naive", chunker_id="fixed",
        chunk_num=2, page_num=1,
    )
    doc = Document.objects.create(
        id=uuid4().hex, kb_id=kb.id, tenant_id=kb.tenant_id, name="manual.pdf", type="pdf",
        location="manual-v1", size=4, status="1", run="1", chunk_num=2, page_num=1,
        content_sha256=sha256_bytes(b"one"),
    )
    file = File.objects.create(id=uuid4().hex, name=doc.name, location=doc.location, parent_id=kb.id, source_type="knowledgebase")
    File2Document.objects.create(id=uuid4().hex, file_id=file.id, document_id=doc.id)
    first = DocumentVersion.objects.create(
        id=uuid4().hex, tenant_id=kb.tenant_id, kb_id=kb.id, document_id=doc.id,
        version=1, file_name=doc.name, location=doc.location, content_sha256=doc.content_sha256,
    )
    second = DocumentVersion.objects.create(
        id=uuid4().hex, tenant_id=kb.tenant_id, kb_id=kb.id, document_id=doc.id,
        version=2, file_name="current.pdf", location="manual-v2", is_current="0",
        content_sha256=sha256_bytes(b"two"),
    )
    return kb, doc, file, first, second


def test_switch_and_rollback_select_only_the_target_version(monkeypatch, versioned_document):
    kb, doc, file, first, second = versioned_document
    reads = Mock(side_effect=lambda bucket, key: {first.location: b"one", second.location: b"two"}[key])
    updates = Mock()
    published = []

    @contextmanager
    def staged(current, target, version, source, mode):
        assert current.id == target.id == doc.id
        yield lambda: published.append((version.id, source))

    monkeypatch.setattr(versions.minio_service, "get", reads)
    monkeypatch.setattr(versions.es_service, "switch_document_version", updates)
    monkeypatch.setattr(versions.es_service, "count_document_version", lambda *_: 2)
    monkeypatch.setattr(versions, "_prepare_text", lambda *args: (3, 20))
    monkeypatch.setattr(versions, "_prepare_vision", lambda *args: (staged(*args), 2))

    versions._activate(doc.id, second)
    doc.refresh_from_db()
    file.refresh_from_db()
    assert doc.location == file.location == second.location
    assert DocumentVersion.objects.get(document_id=doc.id, is_current="1").id == second.id
    assert updates.call_args.args == (kb.id, doc.id, second.id, first.id, 1)

    versions._activate(doc.id, first)
    doc.refresh_from_db()
    file.refresh_from_db()
    assert doc.location == file.location == first.location
    assert doc.content_sha256 == first.content_sha256
    assert DocumentVersion.objects.get(document_id=doc.id, is_current="1").id == first.id
    assert updates.call_args.args == (kb.id, doc.id, first.id, first.id, 1)
    assert published == [(second.id, b"two"), (first.id, b"one")]
    assert [call.args[1] for call in reads.call_args_list] == [second.location, first.location]


def test_failed_vision_publication_restores_previous_es_visibility(monkeypatch, versioned_document):
    kb, doc, file, first, second = versioned_document
    updates = Mock()

    @contextmanager
    def failed(*args):
        yield Mock(side_effect=OSError("cannot publish"))

    monkeypatch.setattr(versions.minio_service, "get", lambda *_: b"two")
    monkeypatch.setattr(versions.es_service, "switch_document_version", updates)
    monkeypatch.setattr(versions.es_service, "count_document_version", lambda *_: 2)
    monkeypatch.setattr(versions, "_prepare_text", lambda *args: (3, 20))
    monkeypatch.setattr(versions, "_prepare_vision", lambda *args: (failed(*args), 2))

    with pytest.raises(OSError, match="cannot publish"):
        versions._activate(doc.id, second)

    doc.refresh_from_db()
    file.refresh_from_db()
    assert doc.location == file.location == first.location
    assert DocumentVersion.objects.get(document_id=doc.id, is_current="1").id == first.id
    assert [call.args[2] for call in updates.call_args_list] == [second.id, first.id]


def test_activation_api_queues_the_chosen_version(client, monkeypatch, versioned_document):
    kb, doc, _, first, second = versioned_document
    client.defaults["HTTP_X_TENANT_ID"] = kb.tenant_id
    enqueue = Mock()
    monkeypatch.setattr(versions.activate_document_version, "apply_async", enqueue)

    payload = {"doc_id": doc.id, "version_id": second.id}
    response = client.post("/v1/document/version/activate", payload, content_type="application/json")
    assert response.json()["data"]["status"] == "queued"
    response = client.post("/v1/document/version/activate", payload, content_type="application/json")
    assert response.json()["data"]["status"] == "queued"
    second.refresh_from_db()
    enqueue.assert_called_once_with(args=(doc.id, second.id, second.activation_id), queue="vision")
    assert DocumentVersion.objects.get(document_id=doc.id, is_current="1").id == first.id
