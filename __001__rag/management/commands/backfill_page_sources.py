"""Backfill page provenance without replacing existing chunks or image embeddings."""

import re
from collections import Counter
from pathlib import Path

from django.core.management.base import BaseCommand
from elasticsearch.helpers import scan

from __001__rag.cache.result_version import bump_answer_cache_version
from __001__rag.models import Document, Knowledgebase
from __001__rag.parse.utils.page_locations import PageLocations, pdf_page_sources
from __001__rag.search import es_service
from __001__rag.storage import minio_service
from __001__rag.utils import sha256_bytes
from __010__colpali.index.vision_index import backfill_document_metadata
from __010__colpali.paths import BYALDI_DIR, UPLOAD_DIR


def _pdf_source(kb_id, doc_id, document):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", doc_id):
        return None
    name = document.name if document else f"{doc_id}.pdf"
    if not name or not name.lower().endswith(".pdf"):
        return None
    directory = Path(UPLOAD_DIR) / kb_id
    expected = document.content_sha256 if document else ""
    data = None
    for candidate in (directory / f"{doc_id}.pdf", directory / Path(name).name):
        if candidate.is_file():
            candidate_data = candidate.read_bytes()
            if not expected or sha256_bytes(candidate_data) == expected:
                data = candidate_data
                break
    if data is None and document:
        bucket, key = minio_service.get_storage_address(doc_id)
        data = minio_service.get(bucket, key)
    if not data:
        return None
    digest = sha256_bytes(data)
    if expected and expected != digest:
        return None
    pages = pdf_page_sources(data)
    return name, digest, len(pages), PageLocations(pages)


class Command(BaseCommand):
    help = "核对并补写已有 ES 切片页码和 Byaldi 文档元数据。默认只核对，传 --apply 才补写。"

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--kb-id", action="append", help="限制在指定知识库内，可重复传入。")

    def handle(self, *args, **options):
        apply = options["apply"]
        kb_ids = Knowledgebase.objects.order_by("id").values_list("id", flat=True)
        if options["kb_id"]:
            kb_ids = kb_ids.filter(id__in=options["kb_id"])
        es = es_service.client.options(request_timeout=15, max_retries=1)
        for kb_id in kb_ids:
            documents = {doc.pk: doc for doc in Document.objects.filter(kb_id=kb_id)}
            sources = {}
            failures = 0
            for doc_id, document in documents.items():
                try:
                    sources[doc_id] = _pdf_source(kb_id, doc_id, document)
                except Exception as exc:
                    failures += 1
                    self.stderr.write(f"{kb_id}/{doc_id}: 源文件读取失败 ({type(exc).__name__})")

            counts = self._backfill_es(es, kb_id, documents, sources, apply)
            vision_sources = {
                doc_id: value[:3] for doc_id, value in sources.items() if value and doc_id in documents
            }
            vision_changed, vision_skipped, visual_pages = backfill_document_metadata(
                kb_id, BYALDI_DIR, vision_sources, apply=apply,
            )
            if apply and (counts["updated"] or vision_changed):
                bump_answer_cache_version(kb_id)
            self.stdout.write(
                f"{kb_id} {'写入' if apply else '预览'} ES 切片={counts['scanned']} 补写={counts['updated']} "
                f"已就绪={counts['ready']} 跳过={counts['skipped']} 写入失败={counts['failed']} "
                f"Byaldi 文档补写={vision_changed} 跳过={vision_skipped} 可关联页图={visual_pages} 源文件错误={failures}"
            )

    def _backfill_es(self, es, kb_id, documents, sources, apply):
        counts = Counter()
        index = es_service.chunk_index_name(kb_id)
        if not es.indices.exists(index=index):
            return counts
        query = {
            "query": {"term": {"kb_id": kb_id}},
            "seq_no_primary_term": True,
            "_source": ["doc_id", "content_with_weight", "page_nums_int", "source_sha256_kwd"],
        }
        for hit in scan(es, index=index, query=query):
            counts["scanned"] += 1
            row = hit["_source"]
            doc_id = row.get("doc_id")
            if not isinstance(doc_id, str):
                counts["skipped"] += 1
                continue
            if doc_id not in sources and doc_id not in documents:
                # An old ES-only document can still have its original PDF saved under its exact ID.
                try:
                    sources[doc_id] = _pdf_source(kb_id, doc_id, None)
                except (OSError, ValueError, RuntimeError):
                    sources[doc_id] = None
            source = sources.get(doc_id)
            if not source:
                counts["skipped"] += 1
                continue
            _, digest, _, locator = source
            if row.get("source_sha256_kwd") not in (None, "", digest):
                counts["skipped"] += 1
                continue
            if row.get("page_nums_int") and row.get("source_sha256_kwd") == digest:
                counts["ready"] += 1
                continue
            pages = locator.locate(row.get("content_with_weight") or "")
            if not pages:
                counts["skipped"] += 1
                continue
            if apply:
                try:
                    es.update(index=hit["_index"], id=hit["_id"], if_seq_no=hit["_seq_no"],
                              if_primary_term=hit["_primary_term"],
                              doc={"page_nums_int": pages, "source_sha256_kwd": digest})
                except Exception as exc:
                    counts["failed"] += 1
                    self.stderr.write(f"{kb_id}/{hit['_id']}: ES 写入失败 ({type(exc).__name__})")
                    continue
            counts["updated"] += 1
        if apply and counts["updated"]:
            es.indices.refresh(index=index)
        return counts
