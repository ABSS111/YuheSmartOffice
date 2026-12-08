from __future__ import annotations

import gzip
import hashlib
import json
import os
import shutil
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from filelock import FileLock

from __010__colpali.paths import get_logger

logger = get_logger(__name__)
_indexes: dict[Path, tuple[tuple[int, ...], object]] = {}


@dataclass(frozen=True)
class VisionDocument:
    path: str
    document_id: str
    name: str
    version_id: str = ""
    previous_path: str = ""

    def metadata(self) -> dict[str, str]:
        with open(self.path, "rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        metadata = {"document_id": self.document_id, "doc_name": self.name, "content_sha256": digest}
        if self.version_id:
            metadata["version_id"] = self.version_id
        return metadata


def _index_directory(kb_id: str, index_root: str) -> Path:
    root = Path(index_root).resolve()
    directory = root / kb_id
    if not kb_id or Path(kb_id).name != kb_id or directory.resolve().parent != root:
        raise ValueError(f"无效的视觉索引目录: {kb_id}")
    return directory


def _index_lock(directory: Path) -> FileLock:
    # The Django retrieval process and the Celery indexing process share the files.
    return FileLock(directory.parent / f".{directory.name}.lock")


def _index_stamp(directory: Path) -> tuple[int, ...]:
    stat = (directory / "index_config.json.gz").stat()
    config_stamp = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
    try:
        metadata = (directory / "metadata.json.gz").stat()
    except FileNotFoundError:
        return config_stamp
    return (*config_stamp, metadata.st_ino, metadata.st_mtime_ns, metadata.st_size)


def _load_index(directory: Path):
    try:
        stamp = _index_stamp(directory)
    except FileNotFoundError:
        _indexes.pop(directory, None)
        return None
    cached = _indexes.get(directory)
    if cached is not None and cached[0] == stamp:
        return cached[1]

    from __010__colpali.index.byaldi_index import VisionIndex

    rag = VisionIndex.load(directory)
    _indexes[directory] = stamp, rag
    logger.info("ColPali 视觉索引已加载 kb_id={}", directory.name)
    return rag


def get_vision_model(kb_id: str, index_root: str):
    directory = _index_directory(kb_id, index_root)
    try:
        with _index_lock(directory):
            return _load_index(directory)
    except Exception as exc:
        logger.error("视觉索引加载失败 kb_id={}: {}", kb_id, exc)
        return None


def prewarm_vision_indexes() -> None:
    """Load active visual indexes in the process that serves retrieval requests."""
    from django.db import close_old_connections

    from __001__rag.models import Knowledgebase
    from __010__colpali.paths import BYALDI_DIR

    started = time.monotonic()
    loaded = failed = 0
    try:
        kb_ids = list(
            Knowledgebase.objects.filter(status="1", rag_mode__in=("vision", "hybrid"))
            .order_by("id").values_list("id", flat=True)
        )
        for kb_id in kb_ids:
            if not (Path(BYALDI_DIR) / kb_id / "index_config.json.gz").is_file():
                continue
            index_started = time.monotonic()
            ready = get_vision_model(kb_id, BYALDI_DIR) is not None
            loaded += int(ready)
            failed += int(not ready)
            logger.info("视觉索引预热 kb_id={} ready={} elapsed={:.3f}s",
                        kb_id, ready, time.monotonic() - index_started)
    except Exception:
        logger.exception("启动视觉索引预热失败")
    finally:
        close_old_connections()
    logger.info("视觉索引预热完成 loaded={} failed={} elapsed={:.3f}s",
                loaded, failed, time.monotonic() - started)


def _build_index(directory: Path, source: str, indexer_model: str | None, *, metadata=None):
    from __010__colpali.index.indexer import index_documents

    return index_documents(
        source, index_name=directory.name, index_path=str(directory), indexer_model=indexer_model,
        metadata=metadata,
    )


def _publish_index(directory: Path, staged: Path, rag) -> None:
    stamp = _index_stamp(staged)
    previous = staged.with_name(staged.name + ".previous")
    had_index = directory.is_dir()
    if had_index:
        directory.rename(previous)
    try:
        staged.rename(directory)
    except OSError:
        if had_index:
            previous.rename(directory)
        raise
    rag.model.index_root = str(directory.parent)
    _indexes[directory] = stamp, rag


def build_vision_index(kb_id: str, folder_path: str, index_root: str, indexer_model: str | None = None):
    directory = _index_directory(kb_id, index_root)
    with _index_lock(directory), TemporaryDirectory(dir=directory.parent) as tmp:
        staged = Path(tmp) / kb_id
        rag = _build_index(staged, folder_path, indexer_model)
        _publish_index(directory, staged, rag)
        return rag


def _matching_doc_ids(doc_ids, metadata_by_id, filenames, document: VisionDocument) -> set[int]:
    path = Path(document.path).resolve()
    sources = {path}
    if document.previous_path:
        sources.add(Path(document.previous_path).resolve())
    name = Path(document.name).name
    if name:
        sources.add(path.with_name(name))
    matching = set()
    for doc_id in doc_ids:
        metadata = metadata_by_id.get(doc_id) or {}
        if metadata.get("document_id") == document.document_id:
            matching.add(doc_id)
        elif not metadata.get("document_id"):
            filename = filenames.get(doc_id)
            if filename and Path(filename).resolve() in sources:
                matching.add(doc_id)
    return matching


def _read_optional_index_map(path: Path) -> dict:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as source:
            return {int(key): value for key, value in json.load(source).items()}
    except FileNotFoundError:
        return {}


def backfill_document_metadata(kb_id, index_root, sources, *, apply=False):
    """Repair the metadata file under the index lock without rewriting embeddings or pages."""
    directory = _index_directory(kb_id, index_root)
    if not (directory / "index_config.json.gz").is_file():
        return 0, 0, 0
    with _index_lock(directory):
        path = directory / "metadata.json.gz"
        metadata = _read_optional_index_map(path)
        filenames = _read_optional_index_map(directory / "doc_ids_to_file_names.json.gz")
        page_map = _read_optional_index_map(directory / "embed_id_to_doc_id.json.gz")
        pages = {}
        for entry in page_map.values():
            pages.setdefault(entry["doc_id"], set()).add(entry["page_id"])

        changed = skipped = page_count = 0
        for internal_id, indexed_pages in pages.items():
            current = metadata.get(internal_id, {})
            source_id = current.get("document_id")
            if source_id:
                candidates = [source_id] if source_id in sources else []
            else:
                leaf = Path(filenames.get(internal_id, "").replace("\\", "/")).name
                candidates = [doc_id for doc_id, (name, _, _) in sources.items()
                              if leaf and (leaf == name or Path(leaf).stem == doc_id)]
            if len(candidates) != 1:
                skipped += 1
                continue
            doc_id = candidates[0]
            name, digest, count = sources[doc_id]
            if indexed_pages != set(range(1, count + 1)) or current.get("content_sha256") not in (None, "", digest):
                skipped += 1
                continue
            page_count += len(indexed_pages)
            updated = {**current, "document_id": doc_id, "doc_name": name, "content_sha256": digest}
            if updated != current:
                metadata[internal_id] = updated
                changed += 1

        if apply and changed:
            # Keep the previous metadata for rollback and publish the replacement atomically.
            if path.is_file():
                backup = directory.parent.parent / "vision-index-backups" / kb_id
                backup.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, backup / f"metadata-{time.time_ns()}.json.gz")
            with TemporaryDirectory(dir=directory) as temp:
                staged = Path(temp) / path.name
                with gzip.open(staged, "wt", encoding="utf-8") as output:
                    json.dump(metadata, output, ensure_ascii=False)
                os.replace(staged, path)
            _indexes.pop(directory, None)
        return changed, skipped, page_count


def _remove_document_pages(model, doc_ids: set[int]) -> None:
    # Byaldi keys its page collection by embedding position. Compact all page
    # arrays together so the remaining vectors still resolve to the right image.
    embeddings, pages, images = [], {}, {}
    for old_id, embedding in enumerate(model.indexed_embeddings):
        page = model.embed_id_to_doc_id[old_id]
        if int(page["doc_id"]) in doc_ids:
            continue
        new_id = len(embeddings)
        embeddings.append(embedding)
        pages[new_id] = page
        if old_id in model.collection:
            images[new_id] = model.collection[old_id]
    model.indexed_embeddings = embeddings
    model.embed_id_to_doc_id = pages
    model.collection = images
    model.doc_ids.difference_update(doc_ids)
    for doc_id in doc_ids:
        model.doc_ids_to_file_names.pop(doc_id, None)
        model.doc_id_to_metadata.pop(doc_id, None)


def add_vision_document(
    kb_id: str, document: VisionDocument, index_root: str, indexer_model: str | None = None,
) -> bool:
    """Publish new pages once for each document and content hash."""
    with stage_vision_document(kb_id, document, index_root, indexer_model) as publish:
        return publish()


@contextmanager
def stage_vision_document(kb_id, document, index_root, indexer_model=None, *, remove_only=False):
    """Prepare the replacement and restore the previous snapshot if publication fails."""
    from __010__colpali.index.converters import convert_file_to_pdf

    directory = _index_directory(kb_id, index_root)
    metadata = document.metadata()

    def current_stamp():
        return _index_stamp(directory) if (directory / "index_config.json.gz").is_file() else None

    with TemporaryDirectory(dir=directory.parent) as tmp, ExitStack() as publication:
        staged = Path(tmp) / kb_id
        previous_directory = staged.with_name(staged.name + ".previous")
        # Copy the active index while locked, then let queries continue during encoding.
        with _index_lock(directory):
            stamp = current_stamp()
            metadata_by_id = _read_optional_index_map(directory / "metadata.json.gz")
            filenames = _read_optional_index_map(directory / "doc_ids_to_file_names.json.gz")
            matched = _matching_doc_ids(metadata_by_id.keys() | filenames.keys(), metadata_by_id, filenames, document)
            existing_id = next(iter(matched)) if len(matched) == 1 else None
            previous = metadata_by_id.get(existing_id) or {}
            same_content = previous.get("content_sha256") == metadata["content_sha256"]
            reusable = (remove_only and not matched) or (not remove_only and same_content and previous == metadata)
            rag = None
            if stamp and not reusable:
                from __010__colpali.index.byaldi_index import VisionIndex

                rag = VisionIndex.load(directory)
                rag.model.index_root = tmp

        if reusable:
            yield lambda: False
            return

        remove_index = False
        if rag is None:
            rag = _build_index(staged, convert_file_to_pdf(document.path), indexer_model, metadata=metadata)
        elif remove_only:
            _remove_document_pages(rag.model, matched)
            remove_index = not rag.model.indexed_embeddings
            if not remove_index:
                rag.model._export_index()
        elif same_content:
            rag.model.doc_id_to_metadata[existing_id] = metadata
            rag.model._export_index()
        else:
            _remove_document_pages(rag.model, matched)
            rag.add_to_index(convert_file_to_pdf(document.path), store_collection_with_index=True, metadata=metadata)

        published = False

        def publish():
            nonlocal published
            publication.enter_context(_index_lock(directory))
            if current_stamp() != stamp:
                raise ValueError("知识库页图索引已更新，请重新切换版本。")
            if remove_index:
                directory.rename(previous_directory)
                _indexes.pop(directory, None)
            else:
                _publish_index(directory, staged, rag)
            published = True
            logger.info("视觉索引已写入 kb_id={} doc_id={}", kb_id, document.document_id)
            return True

        try:
            yield publish
        except Exception:
            if published:
                if directory.is_dir():
                    directory.rename(staged)
                if previous_directory.is_dir():
                    previous_directory.rename(directory)
                _indexes.pop(directory, None)
            raise


def _drop_index(directory: Path) -> None:
    _indexes.pop(directory, None)
    if directory.is_dir():
        shutil.rmtree(directory)


def drop_vision_index(kb_id: str, index_root: str | None = None) -> None:
    if index_root is None:
        for directory in list(_indexes):
            if directory.name == kb_id:
                with _index_lock(directory):
                    _indexes.pop(directory, None)
        return
    directory = _index_directory(kb_id, index_root)
    with _index_lock(directory):
        _drop_index(directory)


def rebuild_from_files(
    kb_id: str, documents: list[VisionDocument], index_root: str, indexer_model: str | None = None,
) -> int:
    """Byaldi cannot remove a single document from an existing index."""
    from __010__colpali.index.converters import convert_file_to_pdf

    directory = _index_directory(kb_id, index_root)
    with _index_lock(directory), TemporaryDirectory(dir=directory.parent) as tmp:
        if not documents:
            _drop_index(directory)
            return 0
        staged = Path(tmp) / kb_id
        first, *rest = documents
        rag = _build_index(
            staged, convert_file_to_pdf(first.path), indexer_model, metadata=first.metadata(),
        )
        for document in rest:
            rag.add_to_index(
                convert_file_to_pdf(document.path), store_collection_with_index=True,
                metadata=document.metadata(),
            )
        _publish_index(directory, staged, rag)
    return len(documents)
