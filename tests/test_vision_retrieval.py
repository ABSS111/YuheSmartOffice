from base64 import b64encode
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image

from __010__colpali.retrieve import retriever


def _result(color, page_no, doc_id="doc-a"):
    buffer = BytesIO()
    with Image.new("RGB", (1, 1), color) as image:
        image.save(buffer, format="PNG")
    return SimpleNamespace(
        base64=b64encode(buffer.getvalue()), page_num=page_no,
        metadata={"document_id": doc_id, "doc_name": f"{doc_id}.pdf"},
    )


def test_retrieval_fills_top_k_with_distinct_images_and_preserves_best_source(tmp_path, monkeypatch):
    monkeypatch.setattr(retriever, "PAGE_IMAGE_DIR", str(tmp_path))
    best = _result("red", 1)
    rows = [best, *[_result("red", 5, "doc-b")] * 9, _result("blue", 2), _result("green", 3)]
    rag = Mock()
    rag.search.side_effect = lambda query, k: rows[:k]

    pages, ok = retriever.retrieve_documents(rag, "query", "kb", k=3, return_status=True)

    assert ok
    assert [page["page_no"] for page in pages] == [1, 2, 3]
    assert pages[0]["document_id"] == "doc-a"
    assert pages[0]["doc_name"] == "doc-a.pdf"
    assert len({page["image"] for page in pages}) == 3
    assert [call.kwargs["k"] for call in rag.search.call_args_list] == [9, 18]


def test_retrieval_returns_fewer_pages_when_there_are_not_enough_distinct_images(tmp_path, monkeypatch):
    monkeypatch.setattr(retriever, "PAGE_IMAGE_DIR", str(tmp_path))
    rag = Mock()
    rag.search.return_value = [_result("red", 1), _result("red", 2)]

    pages = retriever.retrieve_documents(rag, "query", "kb", k=3)

    assert len(pages) == 1
    assert pages[0]["page_no"] == 1
