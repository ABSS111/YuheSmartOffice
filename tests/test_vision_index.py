from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from __010__colpali.index import vision_index


@pytest.fixture
def byaldi(monkeypatch):
    from __010__colpali.index import byaldi_index

    monkeypatch.setattr(byaldi_index, "_models", {})
    monkeypatch.setattr(vision_index, "_indexes", {})
    monkeypatch.setattr(byaldi_index, "resolve_indexer_model", lambda model: model)
    encoder = SimpleNamespace(
        model=SimpleNamespace(model=object(), processor=object(), index_name=None),
    )
    loader = Mock(return_value=encoder)
    monkeypatch.setattr(byaldi_index.RAGMultiModalModel, "from_pretrained", loader)
    return byaldi_index, loader


def _write_index(byaldi, directory: Path, doc_id: int):
    byaldi_index, _ = byaldi
    (directory / "embeddings").mkdir(parents=True, exist_ok=True)
    (directory / "collection").mkdir(exist_ok=True)
    byaldi_index.torch.save(
        [byaldi_index.torch.tensor([[float(doc_id)]])], directory / "embeddings" / "embeddings_0.pt",
    )
    files = {
        "index_config": {"model_name": "test-colpali", "full_document_collection": True},
        "embed_id_to_doc_id": {"0": {"doc_id": doc_id, "page_id": 1}},
        "doc_ids_to_file_names": {str(doc_id): f"{doc_id}.pdf"},
        "collection/0": {"0": f"image-{doc_id}"},
    }
    for name, data in files.items():
        byaldi_index.srsly.write_gzip_json(directory / f"{name}.json.gz", data)


def test_vision_indexes_share_encoder_and_keep_index_data_separate(byaldi, tmp_path):
    _write_index(byaldi, tmp_path / "kb-a", 1)
    _write_index(byaldi, tmp_path / "kb-b", 2)
    root = str(tmp_path)
    first = vision_index.get_vision_model("kb-a", root)
    second = vision_index.get_vision_model("kb-b", root)
    _, loader = byaldi
    loader.assert_called_once()
    assert first.model.model is second.model.model
    assert first.model.processor is second.model.processor
    assert first.model.collection == {0: "image-1"}
    assert second.model.collection == {0: "image-2"}
    assert first.model.doc_ids == {1}
    assert second.model.doc_ids == {2}
    assert first.model.indexed_embeddings[0].item() == 1
    assert second.model.indexed_embeddings[0].item() == 2
    assert vision_index.get_vision_model("kb-a", root) is first


def test_vision_index_reloads_after_disk_update_without_reloading_weights(byaldi, tmp_path):
    directory = tmp_path / "kb-a"
    _write_index(byaldi, directory, 1)
    first = vision_index.get_vision_model("kb-a", str(tmp_path))
    _write_index(byaldi, directory, 2)
    second = vision_index.get_vision_model("kb-a", str(tmp_path))
    assert second is not first
    assert second.model.model is first.model.model
    assert first.model.doc_ids == {1}
    assert second.model.doc_ids == {2}
    byaldi[1].assert_called_once()


def test_failed_index_rebuild_leaves_existing_index_readable(byaldi, tmp_path, monkeypatch):
    _write_index(byaldi, tmp_path / "kb-a", 1)
    source = tmp_path / "source.png"
    source.touch()

    def fail_build(directory, *_args, **_kwargs):
        _write_index(byaldi, directory, 2)
        raise ValueError("build failed")

    monkeypatch.setattr(vision_index, "_build_index", fail_build)
    with pytest.raises(ValueError, match="build failed"):
        vision_index.rebuild_from_files(
            "kb-a", [vision_index.VisionDocument(str(source), "doc", "source.png")], str(tmp_path),
        )
    assert vision_index.get_vision_model("kb-a", str(tmp_path)).model.doc_ids == {1}


def test_same_document_and_content_reuse_existing_index(byaldi, tmp_path):
    directory = tmp_path / "kb-a"
    _write_index(byaldi, directory, 1)
    source = tmp_path / "source.png"
    source.write_bytes(b"source image")
    document = vision_index.VisionDocument(str(source), "doc", "source.png")
    byaldi[0].srsly.write_gzip_json(directory / "metadata.json.gz", {"1": document.metadata()})
    stamp = vision_index._index_stamp(directory)

    for _ in range(3):
        assert vision_index.add_vision_document("kb-a", document, str(tmp_path)) is False
    assert vision_index._index_stamp(directory) == stamp
    byaldi[1].assert_not_called()
    assert vision_index.get_vision_model("kb-a", str(tmp_path)).model.doc_ids == {1}


def test_replacing_document_keeps_other_page_mappings_in_sync():
    model = SimpleNamespace(
        indexed_embeddings=["old-a", "keep-b", "old-a-duplicate"],
        embed_id_to_doc_id={0: {"doc_id": 1}, 1: {"doc_id": 2}, 2: {"doc_id": 3}},
        collection={0: "image-a", 1: "image-b", 2: "image-a"},
        doc_ids={1, 2, 3},
        doc_ids_to_file_names={1: "a.pdf", 2: "b.pdf", 3: "a.pdf"},
        doc_id_to_metadata={1: {"document_id": "a"}, 2: {"document_id": "b"}},
    )
    vision_index._remove_document_pages(model, {1, 3})
    assert model.indexed_embeddings == ["keep-b"]
    assert model.embed_id_to_doc_id == {0: {"doc_id": 2}}
    assert model.collection == {0: "image-b"}
    assert model.doc_ids == {2}
    assert model.doc_id_to_metadata == {2: {"document_id": "b"}}


def test_failed_commit_restores_byaldi_snapshot_after_replacing_document(byaldi, tmp_path, monkeypatch):
    index = tmp_path / "kb-a"
    _write_index(byaldi, index, 1)
    byaldi[0].srsly.write_gzip_json(index / "metadata.json.gz", {
        "1": {"document_id": "doc", "version_id": "v1", "content_sha256": "old"},
    })
    source = tmp_path / "v2.pdf"
    source.write_bytes(b"version two")

    def add(self, _path, *, metadata, **_kwargs):
        # Replace the page arrays as the real encoder would, with a tiny fixture embedding.
        assert not self.model.indexed_embeddings
        staged = Path(self.model.index_root) / "kb-a"
        _write_index(byaldi, staged, 2)
        byaldi[0].srsly.write_gzip_json(staged / "metadata.json.gz", {"2": metadata})

    monkeypatch.setattr(byaldi[0].VisionIndex, "add_to_index", add)
    monkeypatch.setattr("__010__colpali.index.converters.convert_file_to_pdf", lambda path: path)
    document = vision_index.VisionDocument(str(source), "doc", "v2.pdf", "v2")

    with pytest.raises(ValueError, match="commit failed"):
        with vision_index.stage_vision_document("kb-a", document, str(tmp_path)) as publish:
            assert byaldi[0].srsly.read_gzip_json(index / "metadata.json.gz")["1"]["version_id"] == "v1"
            publish()
            assert byaldi[0].srsly.read_gzip_json(index / "metadata.json.gz")["2"]["version_id"] == "v2"
            raise ValueError("commit failed")

    active = vision_index.get_vision_model("kb-a", str(tmp_path)).model
    assert active.doc_id_to_metadata[1]["version_id"] == "v1"
    assert active.collection == {0: "image-1"}
