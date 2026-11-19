"""Share Byaldi's inference model while keeping one index state per knowledge base."""

from copy import copy
from pathlib import Path
from threading import Lock

import srsly
import torch
from byaldi import RAGMultiModalModel

from __010__colpali.local_paths import resolve_indexer_model
from __010__colpali.paths import get_logger

logger = get_logger(__name__)
_models: dict[str, tuple[RAGMultiModalModel, Lock]] = {}
_model_lock = Lock()


class VisionIndex(RAGMultiModalModel):
    def __init__(self, model_name: str, index_root: Path):
        model_name = resolve_indexer_model(model_name)
        with _model_lock:
            if model_name not in _models:
                encoder = RAGMultiModalModel.from_pretrained(model_name, device=None, verbose=0)
                _models[model_name] = (encoder, Lock())
                logger.info("ColPali 权重已加载 model={}", model_name)
            encoder, self._inference_lock = _models[model_name]

        # Byaldi stores index data and the encoder on the same object. Copy the
        # unindexed object and give every mutable index field its own storage.
        self.model = copy(encoder.model)
        self.model.index_root = str(index_root)
        self.model.collection = {}
        self.model.indexed_embeddings = []
        self.model.embed_id_to_doc_id = {}
        self.model.doc_id_to_metadata = {}
        self.model.doc_ids_to_file_names = {}
        self.model.doc_ids = set()

    def search(self, *args, **kwargs):
        with self._inference_lock:
            return super().search(*args, **kwargs)

    def index(self, *args, **kwargs):
        with self._inference_lock:
            return super().index(*args, **kwargs)

    def add_to_index(self, *args, **kwargs):
        with self._inference_lock:
            return super().add_to_index(*args, **kwargs)

    @classmethod
    def load(cls, index_dir: Path):
        """Load the on-disk Byaldi 0.0.7 index format without reloading weights."""
        config = srsly.read_gzip_json(index_dir / "index_config.json.gz")
        rag = cls(config["model_name"], index_dir.parent)
        model = rag.model
        model.index_name = index_dir.name
        model.full_document_collection = config.get("full_document_collection", False)
        model.resize_stored_images = config.get("resize_stored_images", False)
        model.max_image_width = config.get("max_image_width")
        model.max_image_height = config.get("max_image_height")

        if model.full_document_collection:
            for part in (index_dir / "collection").glob("*.json.gz"):
                model.collection.update(_read_index_mapping(part))
        embedding_parts = (index_dir / "embeddings").glob("embeddings_*.pt")
        for part in sorted(embedding_parts, key=lambda path: int(path.stem.split("_")[1])):
            model.indexed_embeddings.extend(torch.load(part, map_location="cpu", weights_only=True))

        model.embed_id_to_doc_id = _read_index_mapping(index_dir / "embed_id_to_doc_id.json.gz")
        if not model.indexed_embeddings or len(model.indexed_embeddings) != len(model.embed_id_to_doc_id):
            raise ValueError(f"视觉索引向量与页码映射不完整: {index_dir}")
        model.doc_ids = {int(item["doc_id"]) for item in model.embed_id_to_doc_id.values()}
        model.highest_doc_id = max(model.doc_ids)
        for filename, field in (
            ("doc_ids_to_file_names.json.gz", "doc_ids_to_file_names"),
            ("metadata.json.gz", "doc_id_to_metadata"),
        ):
            path = index_dir / filename
            if path.is_file():
                setattr(model, field, _read_index_mapping(path))
        return rag


def _read_index_mapping(path: Path) -> dict:
    return {int(key): value for key, value in srsly.read_gzip_json(path).items()}
