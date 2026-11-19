"""Knowledge-base answer-cache generation helpers."""

from django.db.models import F
from django.utils import timezone

from __001__rag.models import Knowledgebase


def bump_answer_cache_version(kb_id: str) -> int:
    """Invalidate cached Q&A results for one knowledge base."""
    return Knowledgebase.objects.filter(id=kb_id).update(
        answer_cache_version=F("answer_cache_version") + 1,
        update_date=timezone.now(),
    )
