"""Use SSCD to identify copies among the page images selected for an answer."""

from functools import lru_cache
from pathlib import Path
from threading import Lock
from time import monotonic

from django.conf import settings
from loguru import logger
from PIL import Image, ImageChops

from __010__colpali.paths import local_upload_path, page_abs_path


_inference_lock = Lock()


@lru_cache(maxsize=1)
def _load_model(path):
    import torch

    return torch.jit.load(path, map_location="cpu").eval()


def _descriptors(paths, model_path):
    import numpy as np
    import torch

    descriptors = {}
    # 单页推理并串行执行，限制并发问答造成的 CPU 内存峰值。
    with _inference_lock, torch.inference_mode():
        model = _load_model(model_path)
        mean = torch.tensor((0.485, 0.456, 0.406)).view(3, 1, 1)
        std = torch.tensor((0.229, 0.224, 0.225)).view(3, 1, 1)
        for path in paths:
            try:
                with Image.open(page_abs_path(path)) as image:
                    rgb = image.convert("RGB").resize((320, 320), Image.Resampling.BILINEAR)
                    pixels = np.array(rgb)
            except (OSError, ValueError):
                continue
            tensor = torch.from_numpy(pixels).permute(2, 0, 1).float().div_(255)
            # 官方权重输出已做 L2 归一化，点积即余弦相似度。
            descriptors[path] = model(((tensor - mean) / std).unsqueeze(0))[0].numpy()
    return descriptors


def _source_text(page):
    import fitz

    from __001__rag.models import Document

    source = page.get("source") or {}
    digest = source.get("content_sha256")
    number = source.get("page_no")
    if not digest or type(number) is not int or number < 1:
        return ""
    document = Document.objects.filter(
        id=source["document_id"], kb_id=source["kb_id"], content_sha256=digest,
    ).only("id", "kb_id", "location", "name").first()
    path = local_upload_path(document) if document else None
    if not path or Path(path).suffix.lower() != ".pdf":
        return ""
    try:
        with fitz.open(path) as pdf:
            return " ".join(pdf[number - 1].get_text(sort=True).split()) if number <= len(pdf) else ""
    except (OSError, RuntimeError, ValueError):
        return ""


def _same_pixels(first, second):
    # 扫描件缺少可校验的文字，视觉相似时只确认像素一致的副本。
    try:
        with Image.open(page_abs_path(first)) as left, Image.open(page_abs_path(second)) as right:
            return left.size == right.size and ImageChops.difference(
                left.convert("RGB"), right.convert("RGB"),
            ).getbbox() is None
    except (OSError, ValueError):
        return False


def group_page_images(pages):
    """Map original image paths to the first matching image, keeping page provenance separate."""
    pages_by_image = {}
    for page in pages:
        if page.get("image"):
            pages_by_image.setdefault(page["image"], page)
    paths = list(pages_by_image)
    representatives = {path: path for path in paths}
    model_path = settings.SSCD_MODEL_PATH
    if len(paths) < 2 or not model_path or not Path(model_path).is_file():
        return representatives

    started = monotonic()
    try:
        descriptors = _descriptors(paths, model_path)
        if len(descriptors) < 2:
            return representatives
        # 排版一样的两页可能只差一个数字。先用模型筛选，再核对原始页文字。
        @lru_cache(maxsize=None)
        def page_text(path):
            return _source_text(pages_by_image[path])

        kept = []
        for path, descriptor in descriptors.items():
            for representative in kept:
                if not float(descriptor @ descriptors[representative]) >= settings.SSCD_SIMILARITY_THRESHOLD:
                    continue
                current_text, previous_text = page_text(path), page_text(representative)
                if current_text and previous_text:
                    same_page = current_text == previous_text
                else:
                    same_page = _same_pixels(path, representative)
                if same_page:
                    representatives[path] = representative
                    break
            else:
                kept.append(path)
    except Exception as exc:
        logger.warning("SSCD 页图去重失败，保留页图 error_type={}", type(exc).__name__)
        return {path: path for path in paths}

    logger.info("SSCD 页图去重耗时 {:.3f}s 输入={} 保留={}",
                monotonic() - started, len(paths), len(set(representatives.values())))
    return representatives
