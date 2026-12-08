# models/retriever.py

import base64
import os
from PIL import Image
from io import BytesIO
from __010__colpali.paths import PAGE_IMAGE_DIR, get_logger
import time
import hashlib
import tempfile
from concurrent.futures import ThreadPoolExecutor

logger = get_logger(__name__)

vision_retrieval_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vision-retrieval")


def retrieve_vision_pages(kb_id: str, question: str, top_n: int) -> tuple[list[dict], bool]:
    """检索指定知识库的页图，并返回问答界面使用的页码和图片地址。"""
    from __010__colpali.index.vision_index import get_vision_model
    from __010__colpali.paths import BYALDI_DIR

    started = time.monotonic()
    rag = get_vision_model(kb_id, BYALDI_DIR)
    logger.info("视觉索引准备耗时 {:.3f}s kb_id={}", time.monotonic() - started, kb_id)
    if rag is None:
        return [], False

    pages, retrieval_ok = retrieve_documents(
        rag, question, kb_id, k=top_n, return_status=True, preserve_page_identity=True,
    )
    for page in pages:
        page["kind"] = "page"
        rel = page.get("image") or ""
        page["url"] = f"/media/pages/{rel}".replace("\\", "/")
        if page.get("doc_name") and not page.get("document_id"):
            page["document_id"] = page["doc_name"]
    return pages, retrieval_ok


def retrieve_documents(RAG, query, session_id, k=3, *, return_status=False, preserve_page_identity=False):
    """
    Retrieves relevant documents based on the user query using Byaldi.

    Args:
        RAG (RAGMultiModalModel): The RAG model with the indexed documents.
        query (str): The user's query.
        session_id (str): The session ID to store images in per-session folder.
        k (int): The number of documents to retrieve.

    Returns:
        list: A list of image filenames corresponding to the retrieved documents.
    """
    if k <= 0:
        return ([], True) if return_status else []
    try:
        logger.info(f"Retrieving documents for query: {query}")
        started = time.monotonic()
        candidate_count = k * 3
        while True:
            results = RAG.search(query, k=candidate_count)
            seen = set()
            unique = []
            for position, result in enumerate(results, start=1):
                if not result.base64:
                    continue
                image_data = base64.b64decode(result.base64)
                image_hash = hashlib.md5(image_data).hexdigest()
                metadata = getattr(result, "metadata", None) or {}
                page_no = getattr(result, "page_num", None)
                document_id = metadata.get("document_id")
                if preserve_page_identity:
                    # 旧索引也可用 Byaldi 自己的文档编号保留每个来源页。
                    byaldi_doc_id = getattr(result, "doc_id", None)
                    if _known_page(document_id, page_no):
                        key = ("document", document_id, page_no)
                    elif byaldi_doc_id is not None and type(page_no) is int and page_no > 0:
                        key = ("byaldi", byaldi_doc_id, page_no)
                    else:
                        key = ("hit", position)
                else:
                    key = image_hash
                if key in seen:
                    continue
                seen.add(key)
                unique.append((position, result, image_data, image_hash))
                if len(unique) >= k:
                    break
            if len(unique) >= k or len(results) < candidate_count:
                break
            candidate_count *= 2
        logger.info(
            "Byaldi 搜索耗时 {:.3f}s kb_id={} top_k={} candidates={} unique={}",
            time.monotonic() - started, session_id, k, len(results), len(unique),
        )
        image_started = time.monotonic()
        images = []
        for position, result, image_data, image_hash in unique:
            metadata = getattr(result, "metadata", None) or {}
            images.append(_page_result(
                session_id, image_data, image_hash, metadata, getattr(result, "page_num", None),
                position, str(getattr(result, "doc_id", "")),
            ))

        logger.info("页图准备耗时 {:.3f}s kb_id={} pages={}", time.monotonic() - image_started, session_id, len(images))
        return (images, True) if return_status else images
    except Exception as e:
        logger.error(f"Error retrieving documents: {e}")
        return ([], False) if return_status else []


def _known_page(document_id, page_no):
    return isinstance(document_id, str) and bool(document_id) and type(page_no) is int and page_no > 0


def _page_result(kb_id, image_data, image_hash, metadata, page_no, fallback_rank=0, fallback_name=""):
    """Share file storage while keeping each source document and page addressable."""
    image = _cache_page_image(kb_id, image_data, image_hash)
    document_id = metadata.get("document_id")
    page = {"image": image, "page_no": page_no or fallback_rank, "doc_name": metadata.get("doc_name") or fallback_name}
    if document_id:
        page["document_id"] = document_id
    if _known_page(document_id, page_no):
        page["source"] = {
            "kb_id": kb_id, "document_id": document_id, "page_no": page_no,
            "content_sha256": metadata.get("content_sha256"),
        }
        if metadata.get("version_id"):
            page["source"]["version_id"] = metadata["version_id"]
    return page


def _cache_page_image(kb_id, image_data, image_hash):
    filename = f"retrieved_{image_hash}.png"
    folder = os.path.join(PAGE_IMAGE_DIR, kb_id)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, filename)
    if not os.path.isfile(path):
        # Publish only fully written PNGs to concurrent readers.
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
            temp_path = tmp.name
        try:
            with Image.open(BytesIO(image_data)) as image:
                image.save(temp_path, format="PNG")
            try:
                os.replace(temp_path, path)
            except PermissionError:
                if not os.path.isfile(path):
                    raise
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)
    return f"{kb_id}/{filename}"


def retrieve_pages_by_source(kb_id: str, requested: dict[tuple[str, int], str]) -> list[dict]:
    """Read exact pages from one published Byaldi snapshot without running a search."""
    from __010__colpali.index.vision_index import get_vision_model
    from __010__colpali.paths import BYALDI_DIR

    rag = get_vision_model(kb_id, BYALDI_DIR)
    if rag is None:
        return []
    model = rag.model
    pages = {}
    for image_id, entry in model.embed_id_to_doc_id.items():
        metadata = model.doc_id_to_metadata.get(entry["doc_id"], {})
        key = (metadata.get("document_id"), entry["page_id"])
        if key not in requested or key in pages:
            continue
        digest = metadata.get("content_sha256")
        if requested[key] and digest and requested[key] != digest:
            continue
        encoded = model.collection.get(image_id)
        if not encoded:
            continue
        try:
            image_data = base64.b64decode(encoded)
            page = _page_result(kb_id, image_data, hashlib.md5(image_data).hexdigest(), metadata, key[1])
        except (OSError, ValueError) as exc:
            logger.warning("读取补充页图失败 kb_id={} page={}: {}", kb_id, key[1], exc)
            continue
        page.update(kind="page", url=f"/media/pages/{page['image']}", supplemental=True)
        pages[key] = page
        if len(pages) == len(requested):
            break
    return [pages[key] for key in requested if key in pages]
