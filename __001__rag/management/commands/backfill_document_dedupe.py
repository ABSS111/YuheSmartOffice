"""为历史文档计算上传去重指纹，并报告重复文件组。"""

from __future__ import annotations

import csv
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from __001__rag.models import Document, Knowledgebase
from __001__rag.storage import minio_service
from __001__rag.utils.document_dedupe import build_document_dedupe_key, choose_canonical_document
from __001__rag.utils.files import sha256_bytes


class Command(BaseCommand):
    help = "计算历史文档的去重指纹并生成报告。默认仅 dry-run；传 --apply 才写入数据库。"

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--apply",
            action="store_true",
            help="将计算出的 SHA-256 和主记录去重键写入数据库。",
        )
        parser.add_argument(
            "--report",
            default="logs/document_dedupe_backfill.csv",
            help="CSV 报告路径（默认 logs/document_dedupe_backfill.csv）。",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        apply_changes = bool(options["apply"])
        report_path = Path(options["report"])
        if not report_path.is_absolute():
            report_path = Path(settings.BASE_DIR) / report_path
        report_path.parent.mkdir(parents=True, exist_ok=True)

        documents = list(Document.objects.all().order_by("tenant_id", "kb_id", "create_date", "id"))
        knowledgebases = {
            kb.id: kb for kb in Knowledgebase.objects.filter(id__in={doc.kb_id for doc in documents})
        }

        hashed: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        for document in documents:
            try:
                bucket, object_name = minio_service.get_storage_address(document.id)
                data = minio_service.get(bucket, object_name)
                digest = sha256_bytes(data)
                hashed.append(
                    {
                        "document": document,
                        "sha256": digest,
                        "bucket": bucket,
                        "object_name": object_name,
                        "storage_key": f"{bucket}/{object_name}",
                    }
                )
            except Exception as exc:
                failures.append({"document": document, "error": str(exc)})

        groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for row in hashed:
            doc = row["document"]
            groups[(doc.tenant_id or "default", doc.kb_id, row["sha256"])].append(row)

        storage_counts = Counter(row["storage_key"] for row in hashed)
        report_rows: list[dict[str, str]] = []
        canonical_by_group: dict[tuple[str, str, str], Document] = {}
        duplicate_group_count = 0
        for group_key, rows in groups.items():
            tenant_id, kb_id, digest = group_key
            kb = knowledgebases.get(kb_id)
            rag_mode = getattr(kb, "rag_mode", "text") or "text"
            documents_in_group = [row["document"] for row in rows]

            # Re-running the command preserves an already selected canonical row.
            expected_key = build_document_dedupe_key(tenant_id, kb_id, digest)
            canonical = next(
                (doc for doc in documents_in_group if doc.dedupe_key == expected_key),
                None,
            ) or choose_canonical_document(documents_in_group, rag_mode)
            assert canonical is not None
            canonical_by_group[group_key] = canonical
            if len(rows) > 1:
                duplicate_group_count += 1

            for row in rows:
                doc = row["document"]
                is_canonical = doc.id == canonical.id
                report_rows.append(
                    {
                        "tenant_id": tenant_id,
                        "kb_id": kb_id,
                        "sha256": digest,
                        "document_id": doc.id,
                        "document_name": doc.name or "",
                        "classification": "canonical" if is_canonical else "historical_duplicate",
                        "canonical_document_id": canonical.id,
                        "run": str(doc.run or ""),
                        "index_modes": doc.index_modes or "",
                        "rag_mode": rag_mode,
                        "shared_storage_location": str(storage_counts[row["storage_key"]] > 1),
                        "storage_key": row["storage_key"],
                        "error": "",
                    }
                )

        for row in failures:
            doc = row["document"]
            report_rows.append(
                {
                    "tenant_id": doc.tenant_id or "default",
                    "kb_id": doc.kb_id,
                    "sha256": "",
                    "document_id": doc.id,
                    "document_name": doc.name or "",
                    "classification": "unreadable",
                    "canonical_document_id": "",
                    "run": str(doc.run or ""),
                    "index_modes": doc.index_modes or "",
                    "rag_mode": getattr(knowledgebases.get(doc.kb_id), "rag_mode", "text") or "text",
                    "shared_storage_location": "unknown",
                    "storage_key": "",
                    "error": row["error"],
                }
            )

        columns = [
            "tenant_id",
            "kb_id",
            "sha256",
            "document_id",
            "document_name",
            "classification",
            "canonical_document_id",
            "run",
            "index_modes",
            "rag_mode",
            "shared_storage_location",
            "storage_key",
            "error",
        ]
        with report_path.open("w", newline="", encoding="utf-8-sig") as report_file:
            writer = csv.DictWriter(report_file, fieldnames=columns)
            writer.writeheader()
            writer.writerows(report_rows)

        if apply_changes:
            try:
                with transaction.atomic():
                    # Clear old unique claims for readable files before assigning their
                    # recalculated canonical key. Uploads should be paused for --apply.
                    for row in hashed:
                        Document.objects.filter(id=row["document"].id).update(
                            content_sha256=row["sha256"],
                            dedupe_key=None,
                        )
                    for group_key, canonical in canonical_by_group.items():
                        tenant_id, kb_id, digest = group_key
                        key = build_document_dedupe_key(tenant_id, kb_id, digest)
                        Document.objects.filter(id=canonical.id).update(dedupe_key=key)
            except Exception as exc:
                raise CommandError(f"写入去重指纹失败，数据库事务已回滚：{exc}") from exc

        mode = "APPLY" if apply_changes else "DRY-RUN"
        self.stdout.write(
            self.style.SUCCESS(
                f"{mode}: documents={len(documents)}, hashed={len(hashed)}, "
                f"duplicate_groups={duplicate_group_count}, unreadable={len(failures)}, "
                f"shared_storage_locations={sum(1 for count in storage_counts.values() if count > 1)}, "
                f"report={report_path}"
            )
        )
