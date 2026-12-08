import gzip
import json
from base64 import b64encode
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import fitz
from PIL import Image

from __001__rag.parse.utils.page_locations import PageLocations, mineru_page_sources, pdf_page_sources
from __001__rag.retrieval.utils.page_matching import link_page_references
from __005__conversation.utils.service import chunks_format
from __010__colpali.index import vision_index
from __010__colpali.retrieve import retriever


def _encoded_image():
    buffer = BytesIO()
    with Image.new("RGB", (2, 2), "red") as image:
        image.save(buffer, format="PNG")
    return b64encode(buffer.getvalue())


def test_mineru_locations_preserve_physical_pages_and_reject_ambiguity():
    blocks = [
        {"page_idx": 0, "text": "Repeated footer"},
        {"page_idx": 1, "text": "Close the valve"},
        {"page_idx": 2, "text": "and record the pressure. Repeated footer"},
    ]
    pages = mineru_page_sources({"results": {"manual": {"content_list": json.dumps(blocks)}}})
    locations = PageLocations(pages)
    assert locations.locate("**Close the valve** and record the pressure.") == [2, 3]
    assert locations.locate("Repeated footer") == []
    assert locations.locate("Open the valve") == []


def test_pdf_fallback_uses_physical_page_number_with_blank_cover():
    with fitz.open() as pdf:
        pdf.new_page()
        pdf.new_page().insert_text((40, 40), "Inspect the return valve")
        sources = pdf_page_sources(pdf.tobytes())
    assert PageLocations(sources).locate("Inspect the return valve") == [2]


def test_matching_respects_document_library_page_and_source_version():
    source = {"kb_id": "kb-a", "document_id": "manual", "page_no": 7, "content_sha256": "new"}
    pages = [
        {"document_id": "manual", "page_no": 7, "url": "/legacy.png"},
        {"source": source, "page_no": 7, "url": "/page.png"},
    ]
    chunks = [
        {"id": "hit", "kb_id": ["kb-a"], "doc_id": "manual", "page_nums_int": [8, 7]},
        {"id": "other-doc", "kb_id": "kb-a", "doc_id": "other", "page_nums_int": [7]},
        {"id": "other-kb", "kb_id": "kb-b", "doc_id": "manual", "page_nums_int": [7]},
        {"id": "old-version", "kb_id": "kb-a", "doc_id": "manual", "page_nums_int": [7], "source_sha256_kwd": "old"},
    ]
    link_page_references(chunks, pages)
    refs = chunks_format({"chunks": chunks})
    assert refs[0]["page_numbers"] == [7, 8]
    assert all("page_refs" not in chunk for chunk in refs)
    assert "page_ref" not in pages[0]


def _manual_page(number):
    return {
        "source": {"kb_id": "kb-a", "document_id": "manual", "page_no": number},
        "page_no": number,
        "url": f"/media/pages/kb-a/{number}.png",
    }


def test_recalled_and_supplemental_pages_share_budget_with_cross_page_chunks(monkeypatch):
    chunks = [
        {"kb_id": "kb-a", "doc_id": "manual", "page_nums_int": [7, 8]},
        {"kb_id": "kb-a", "doc_id": "manual", "page_nums_int": [8, 9]},
        {"kb_id": "kb-a", "doc_id": "manual", "page_nums_int": [12]},
    ]
    pages = [_manual_page(3), _manual_page(7), _manual_page(12)]
    exact_lookup = Mock(return_value=[_manual_page(8), _manual_page(9)])
    monkeypatch.setattr(retriever, "retrieve_pages_by_source", exact_lookup)

    link_page_references(chunks, pages, supplement_kb_id="kb-a", limit=3)

    exact_lookup.assert_called_once_with("kb-a", {("manual", 8): "", ("manual", 9): ""})
    assert [page["page_no"] for page in pages] == [7, 8, 9]
    assert chunks[0]["page_refs"] == [pages[0]["page_ref"], pages[1]["page_ref"]]
    assert chunks[1]["page_refs"] == [pages[1]["page_ref"], pages[2]["page_ref"]]
    assert "page_refs" not in chunks[2]


def test_cross_page_chunk_has_no_partial_reference_when_pages_cannot_fit(monkeypatch):
    chunk = {"kb_id": "kb-a", "doc_id": "manual", "page_nums_int": [7, 8]}
    pages = [_manual_page(7), _manual_page(9)]
    exact_lookup = Mock()
    monkeypatch.setattr(retriever, "retrieve_pages_by_source", exact_lookup)

    link_page_references([chunk], pages, supplement_kb_id="kb-a", limit=1)

    exact_lookup.assert_not_called()
    assert [page["page_no"] for page in pages] == [7]
    assert "page_refs" not in chunk
    assert chunks_format({"chunks": [chunk]})[0]["page_numbers"] == [7, 8]


def test_missing_page_leaves_budget_for_ranked_visual_fallback(monkeypatch):
    chunk = {"kb_id": "kb-a", "doc_id": "manual", "page_nums_int": [7, 8]}
    pages = [_manual_page(3), _manual_page(7)]
    exact_lookup = Mock(return_value=[])
    monkeypatch.setattr(retriever, "retrieve_pages_by_source", exact_lookup)

    link_page_references([chunk], pages, supplement_kb_id="kb-a", limit=2)

    exact_lookup.assert_called_once_with("kb-a", {("manual", 8): ""})
    assert [page["page_no"] for page in pages] == [3, 7]
    assert "page_refs" not in chunk


def test_same_pixels_share_file_but_preserve_page_identity(tmp_path, monkeypatch):
    monkeypatch.setattr(retriever, "PAGE_IMAGE_DIR", str(tmp_path))
    encoded = _encoded_image()
    hits = [
        SimpleNamespace(base64=encoded, page_num=page, metadata={"document_id": "manual"})
        for page in (7, 8)
    ]
    rag = Mock()
    rag.search.return_value = hits
    pages = retriever.retrieve_documents(rag, "valve", "kb-a", k=2, preserve_page_identity=True)
    assert [p["source"]["page_no"] for p in pages] == [7, 8]
    assert pages[0]["image"] == pages[1]["image"]
    assert len(list(tmp_path.rglob("*.png"))) == 1


def test_exact_page_lookup_fills_a_missed_hit_without_search(tmp_path, monkeypatch):
    monkeypatch.setattr(retriever, "PAGE_IMAGE_DIR", str(tmp_path))
    model = SimpleNamespace(
        embed_id_to_doc_id={14: {"doc_id": 3, "page_id": 7}},
        doc_id_to_metadata={3: {"document_id": "manual", "content_sha256": "current"}},
        collection={14: _encoded_image()},
    )
    rag = Mock(model=model)
    monkeypatch.setattr(vision_index, "get_vision_model", lambda *args: rag)
    chunks = [{"id": "hit", "kb_id": "kb-a", "doc_id": "manual", "page_nums_int": [7], "source_sha256_kwd": "current"}]
    pages = []
    link_page_references(chunks, pages, supplement_kb_id="kb-a", limit=1)
    assert pages[0]["supplemental"] is True
    assert chunks[0]["page_refs"] == [pages[0]["page_ref"]]
    assert (tmp_path / pages[0]["image"]).is_file()
    assert retriever.retrieve_pages_by_source("kb-a", {("manual", 7): "old"}) == []
    rag.search.assert_not_called()


def test_backfill_byaldi_only_updates_metadata_and_invalidates_snapshot(tmp_path):
    directory = tmp_path / "kb-a"
    directory.mkdir()
    originals = {
        "index_config.json.gz": {},
        "doc_ids_to_file_names.json.gz": {"3": "/legacy/manual.pdf", "4": "/legacy/unknown.pdf"},
        "embed_id_to_doc_id.json.gz": {"0": {"doc_id": 3, "page_id": 1}, "1": {"doc_id": 4, "page_id": 1}},
    }
    for name, value in originals.items():
        (directory / name).write_bytes(gzip.compress(json.dumps(value).encode()))
    snapshot = vision_index._index_stamp(directory)
    byte_before = {name: (directory / name).read_bytes() for name in originals}
    sources = {"manual-id": ("manual.pdf", "digest", 1)}

    assert vision_index.backfill_document_metadata("kb-a", str(tmp_path), sources) == (1, 1, 1)
    assert not (directory / "metadata.json.gz").exists()
    assert vision_index.backfill_document_metadata("kb-a", str(tmp_path), sources, apply=True) == (1, 1, 1)
    assert vision_index._index_stamp(directory) != snapshot
    assert {name: (directory / name).read_bytes() for name in originals} == byte_before
    assert vision_index._read_optional_index_map(directory / "metadata.json.gz") == {
        3: {"document_id": "manual-id", "doc_name": "manual.pdf", "content_sha256": "digest"},
    }
    assert vision_index.backfill_document_metadata("kb-a", str(tmp_path), sources, apply=True) == (0, 1, 1)
