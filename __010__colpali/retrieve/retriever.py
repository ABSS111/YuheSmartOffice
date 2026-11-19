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

    pages, retrieval_ok = retrieve_documents(rag, question, kb_id, k=top_n, return_status=True)
    for page in pages:
        page["kind"] = "page"
        rel = page.get("image") or ""
        page["url"] = f"/media/pages/{rel}".replace("\\", "/")
        if page.get("doc_name") and not page.get("document_id"):
            page["document_id"] = page["doc_name"]
    return pages, retrieval_ok


def retrieve_documents(RAG, query, session_id, k=3, *, return_status=False):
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
                if image_hash in seen:
                    continue
                seen.add(image_hash)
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
        session_images_folder = os.path.join(PAGE_IMAGE_DIR, session_id)
        os.makedirs(session_images_folder, exist_ok=True)

        for position, result, image_data, image_hash in unique:
            image_filename = f"retrieved_{image_hash}.png"
            image_path = os.path.join(session_images_folder, image_filename)

            if not os.path.exists(image_path):
                # 让其他请求只能读取已写完的页图。
                with tempfile.NamedTemporaryFile(dir=session_images_folder, delete=False) as tmp:
                    tmp_path = tmp.name
                try:
                    with Image.open(BytesIO(image_data)) as image:
                        image.save(tmp_path, format="PNG")
                    try:
                        os.replace(tmp_path, image_path)
                    except PermissionError:
                        if not os.path.exists(image_path):
                            raise
                finally:
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)
                logger.debug(f"Retrieved and saved image: {image_path}")
            else:
                logger.debug(f"Image already exists: {image_path}")

            # Store URL-safe relative path from the static folder
            relative_path = f"{session_id}/{image_filename}"
            metadata = getattr(result, "metadata", None) or {}
            page = {
                "image": relative_path,
                "page_no": getattr(result, "page_num", None) or position,
                "doc_name": metadata.get("doc_name") or str(getattr(result, "doc_id", "")),
            }
            if metadata.get("document_id"):
                page["document_id"] = metadata["document_id"]
            images.append(page)
            logger.info(f"Added image to list: {relative_path}")

        logger.info("页图准备耗时 {:.3f}s kb_id={} pages={}", time.monotonic() - image_started, session_id, len(images))
        return (images, True) if return_status else images
    except Exception as e:
        logger.error(f"Error retrieving documents: {e}")
        return ([], False) if return_status else []
