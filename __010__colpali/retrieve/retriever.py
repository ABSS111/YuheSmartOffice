# models/retriever.py

import base64
import os
from PIL import Image
from io import BytesIO
from __010__colpali.paths import PAGE_IMAGE_DIR, get_logger
import time
import hashlib
import tempfile

logger = get_logger(__name__)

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
