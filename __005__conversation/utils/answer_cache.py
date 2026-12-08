"""Complete Q&A result caching, including the answer and its citations."""

from __future__ import annotations

import copy
import hashlib
import json
import time
from typing import Any

from django.conf import settings
from django.core.cache import cache
from loguru import logger

from __001__rag.llm.factory import resolve_model_config


_CACHE_KEY_PREFIX = "chat:result:v2"
_CACHE_SCHEMA_VERSION = 7


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _model_identity(model_name: str, model_type: str) -> dict[str, str]:
    config = resolve_model_config(model_name, model_type)
    return {
        "name": config.model_name,
        "factory": config.factory or "",
        "api_base": config.api_base or "",
    }


def _message_fingerprints(messages: list[dict]) -> list[dict[str, str]]:
    """Hash message bodies while excluding transport-only ids/timestamps."""
    result = []
    for message in messages or []:
        if not isinstance(message, dict):
            raise TypeError("messages must contain dictionaries")
        body = {
            key: value
            for key, value in message.items()
            if key not in {"id", "message_id", "created_at", "timestamp"}
        }
        result.append(
            {
                "role": str(message.get("role") or ""),
                "content_digest": hashlib.sha256(
                    _canonical_json(body).encode("utf-8")
                ).hexdigest(),
            }
        )
    return result


def build_result_cache_key(
    *,
    messages: list[dict],
    question: str,
    assistant_cfg,
    model_name: str,
    temperature: float,
    top_p: float,
    extra: dict | None,
    think_prefix: bool,
    tenant_id: str,
    user_id: str,
    kb_ids: list[str],
    include_kb_info: bool = False,
) -> str | None:
    """Build a pre-retrieval key from input, model/prompt, access and KB versions."""
    if int(getattr(settings, "CHAT_ANSWER_CACHE_TTL", 900)) <= 0:
        return None
    # A user scope is required; anonymous requests must not share cached answers.
    if not tenant_id or not user_id:
        return None

    try:
        from __001__rag.intent.service import _get_intent_config
        from __001__rag.models import (
            IntentionType,
            Knowledgebase,
            PromptConfig,
            RetrievalMethod,
        )

        normalized_kb_ids = list(dict.fromkeys(str(kb_id) for kb_id in (kb_ids or []) if kb_id))
        intent_config = _get_intent_config()
        intent_rules = list(
            IntentionType.objects.filter(status="1")
            .order_by("id")
            .values(
                "id",
                "parent_id",
                "path",
                "depth",
                "intent_type",
                "intention",
                "status",
                "is_default",
                "kb_ids",
                "sys_prompt",
                "intention_description",
                "inherit_slots",
                "child_match_policy",
                "is_fallback",
            )
        )
        routed_kb_ids = [
            str(routed_id)
            for rule in intent_rules
            for routed_id in (rule.get("kb_ids") or [])
            if routed_id
        ]
        all_kb_ids = list(dict.fromkeys([*normalized_kb_ids, *routed_kb_ids]))
        kb_rows = list(
            Knowledgebase.objects.filter(
                id__in=all_kb_ids,
                tenant_id=tenant_id,
                status="1",
            )
            .order_by("id")
            .values(
                "id",
                "answer_cache_version",
                "rag_mode",
                "embd_id",
                "vlm_id",
                "page_top_n",
                "status",
            )
        )
        if len(kb_rows) != len(all_kb_ids):
            return None

        kb_models = []
        for kb in kb_rows:
            models = {"kb_id": kb["id"]}
            if kb.get("embd_id"):
                models["embedding"] = _model_identity(kb["embd_id"], "embedding")
            if kb.get("vlm_id"):
                models["vlm"] = {
                    "name": kb["vlm_id"],
                    "api_base": getattr(settings, "DASHSCOPE_BASE_URL", ""),
                }
            kb_models.append(models)

        rerank_identity = None
        if getattr(assistant_cfg, "rerank_id", None):
            rerank_identity = _model_identity(assistant_cfg.rerank_id, "rerank")

        retrieval_row = None
        retrieval_method = getattr(assistant_cfg, "retrieval_method", None) or "hybrid"
        configured_method = RetrievalMethod.objects.filter(
            method=retrieval_method, status="1"
        ).first()
        if configured_method:
            retrieval_row = {
                "method": configured_method.method,
                "method_class": configured_method.method_class,
                "update_date": configured_method.update_date,
            }

        citation_prompt = PromptConfig.objects.filter(
            config_key="citation", status="1"
        ).values("system_prompt", "update_date").first()

        assistant = {
            "assistant_key": getattr(assistant_cfg, "assistant_key", ""),
            "system_prompt": getattr(assistant_cfg, "system_prompt", "") or "",
            "user_prompt_template": getattr(assistant_cfg, "user_prompt_template", "") or "",
            "memory_rounds": getattr(assistant_cfg, "memory_rounds", 0),
            "max_tokens": getattr(assistant_cfg, "max_tokens", 0),
            "top_n": getattr(assistant_cfg, "top_n", 0),
            "top_k": getattr(assistant_cfg, "top_k", 0),
            "similarity_threshold": getattr(assistant_cfg, "similarity_threshold", 0),
            "vector_similarity_weight": getattr(assistant_cfg, "vector_similarity_weight", 0),
            "retrieval_method": retrieval_method,
            "retrieval_method_config": retrieval_row,
            "rerank_id": getattr(assistant_cfg, "rerank_id", None),
            "rerank_model": rerank_identity,
            "kb_ids": normalized_kb_ids,
        }
        payload: dict[str, Any] = {
            "schema_version": _CACHE_SCHEMA_VERSION,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "question_digest": hashlib.sha256((question or "").encode("utf-8")).hexdigest(),
            "messages": _message_fingerprints(messages),
            "assistant": assistant,
            "generation": {
                "model": _model_identity(model_name, "chat"),
                "temperature": temperature,
                "top_p": top_p,
                "extra": extra or {},
                "think_prefix": think_prefix,
                "include_kb_info": include_kb_info,
                "page_dedup_model": settings.SSCD_MODEL_PATH,
                "page_dedup_threshold": settings.SSCD_SIMILARITY_THRESHOLD,
            },
            "knowledge_bases": kb_rows,
            "knowledge_base_models": kb_models,
            "intent_config": intent_config,
            "intent_rules": intent_rules,
            "citation_prompt": citation_prompt,
        }
        input_digest = hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
        tenant_hash = hashlib.sha256(tenant_id.encode("utf-8")).hexdigest()[:16]
        permission_hash = hashlib.sha256(
            f"{tenant_id}:{user_id}".encode("utf-8")
        ).hexdigest()[:16]
        return f"{_CACHE_KEY_PREFIX}:{tenant_hash}:{permission_hash}:{input_digest}"
    except Exception:
        logger.exception("生成完整问答结果缓存键失败，跳过缓存")
        return None


def get_cached_result(key: str | None) -> dict | None:
    """Read a complete answer-and-reference result; invalid values are misses."""
    if not key:
        return None
    try:
        raw = cache.get(key)
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        value = json.loads(raw) if isinstance(raw, str) else raw
        if (
            not isinstance(value, dict)
            or value.get("schema_version") != _CACHE_SCHEMA_VERSION
            or not isinstance(value.get("answer"), str)
            or not isinstance(value.get("reference"), dict)
        ):
            cache.delete(key)
            return None
        return value
    except Exception:
        logger.exception("完整问答结果缓存读取失败，按未命中处理")
        return None


def set_cached_result(
    key: str | None,
    result: dict,
    model_name: str,
) -> None:
    """Store the final UI response, including text/page citations, with the TTL."""
    ttl = int(getattr(settings, "CHAT_ANSWER_CACHE_TTL", 900))
    if not key or ttl <= 0 or not isinstance(result, dict) or not result.get("answer"):
        return
    try:
        value = copy.deepcopy(result)
        value.pop("cache_hit", None)
        value.pop("id", None)
        reference = value.get("reference")
        if isinstance(reference, dict):
            reference.pop("cache_hit", None)
            reference.pop("message_id", None)
        value["schema_version"] = _CACHE_SCHEMA_VERSION
        value["meta"] = {
            "model_name": model_name,
            "created_at": int(time.time()),
        }
        cache.set(
            key,
            json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str),
            timeout=ttl,
        )
    except Exception:
        logger.exception("完整问答结果缓存写入失败，继续返回模型回答")
