"""SSE 流式 completion 生成器。"""

from __future__ import annotations

# 1. Python 标准库
from concurrent.futures import Future, wait
from dataclasses import replace
import copy
import html
import json
import queue
import threading
import time
from typing import Any

# 2. 第三方库
from django.conf import settings
from django.db import close_old_connections, connections
from loguru import logger

# 3. 本地应用
from __001__rag.intent.service import IntentService
from __001__rag.llm.factory import split_model_name_and_factory
from __001__rag.llm.service import LLMService
from __001__rag.models import Conversation, Knowledgebase
from __001__rag.utils.ids import get_uuid
from __005__conversation.utils.answer_cache import (
    build_result_cache_key,
    get_cached_result,
    set_cached_result,
)
from __005__conversation.utils.service import (
    _build_chat_messages,
    _decorate_answer,
    _do_retrieval,
    _format_chunks_for_prompt,
    _save_conversation,
    _truncate_by_token_budget,
    _truncate_messages_by_memory,
    chunks_format,
)
from __005__conversation.utils.step_tracker import StepDef, StepTracker


# =============================================================================
# SSE 事件构建器
# =============================================================================


def _sse_event(data: Any, code: int = 0, message: str = "") -> str:
    """构建单条 SSE 事件字符串。"""
    payload = {"code": code, "message": message, "data": data}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _sse_error(error: str) -> str:
    """构建 SSE 错误事件字符串。"""
    return _sse_event({"answer": f"**ERROR**: {error}", "reference": []}, code=500)


def _brief_vlm_reason(reason: str) -> str:
    """把 VLM 异常压缩成人话，用于回答里的降级提示（技术细节看日志）。"""
    if "Model not exist" in reason or "model_not_found" in reason:
        return "视觉模型不存在或当前账号未开通该模型"
    if "model_not_supported" in reason or "Unsupported model" in reason:
        return "该视觉模型不支持当前接口协议"
    if "无法连接" in reason:
        return "无法连接视觉模型服务"
    if "认证失败" in reason or "401" in reason:
        return "视觉模型鉴权失败"
    return reason[:120]


def _sse_step(message: str) -> str:
    """构建 SSE 步骤提示事件。"""
    return _sse_event({"answer": message, "reference": [], "is_step_prompt": True})


# =============================================================================
# thinking extra 构建
# =============================================================================


def _build_thinking_extra(model_name: str, enable_thinking: bool) -> dict:
    """根据 LLM 工厂构建 enable_thinking 对应的 extra 参数。"""
    _, factory = split_model_name_and_factory(model_name)
    factory = (factory or "").lower()

    if factory == "ollama":
        return {"think": enable_thinking}
    if factory == "vllm":
        return {"extra_body": {"chat_template_kwargs": {"enable_thinking": enable_thinking}}}
    return {"extra_body": {"enable_thinking": enable_thinking}}


# =============================================================================
# kb_info 构建
# =============================================================================


def _build_kb_info(chunks: list[dict]) -> list[dict]:
    """从检索 chunks 构建 kb_info 列表。"""
    return [
        {
            "content": c.get("content_with_weight", ""),
            "similarity": c.get("similarity", c.get("_score")),
            "vector_similarity": c.get("vector_similarity"),
            "term_similarity": c.get("term_similarity"),
            "document_name": c.get("docnm_kwd", ""),
        }
        for c in chunks
    ]


def _stream_cached_result(
    cached_result: dict,
    *,
    message_id: str,
    conv: Conversation | None,
):
    """Replay a complete cached response with fresh per-request message ids."""
    result = copy.deepcopy(cached_result)
    result.pop("schema_version", None)
    result.pop("meta", None)
    result["id"] = message_id
    result["cache_hit"] = True

    reference = result.get("reference")
    if not isinstance(reference, dict):
        reference = {"chunks": [], "pages": [], "doc_aggs": [], "doc_aggs_es": []}
        result["reference"] = reference
    reference["message_id"] = message_id
    reference["cache_hit"] = True

    answer = result.get("answer", "")
    model_name = (cached_result.get("meta") or {}).get("model_name", "")
    yield _sse_step("<p>完整问答缓存命中，直接返回回答和引用。</p>")
    yield _sse_event({"answer": answer, "id": message_id})
    yield _sse_event(result)

    if conv:
        _save_conversation(conv, answer, reference, model_name, message_id)
    yield _sse_event(True)


# =============================================================================
# 统一流式生成器
# =============================================================================


_speculative_slots = threading.BoundedSemaphore(2)


def _start_retrieval(assistant_cfg, question, kb_ids, *, highlight_question=None, speculative=False):
    result = Future()

    def retrieve():
        try:
            if result.set_running_or_notify_cancel():
                close_old_connections()
                result.set_result(_do_retrieval(
                    assistant_cfg, question, kb_ids_override=kb_ids, highlight_question=highlight_question,
                ))
        except Exception as exc:
            result.set_exception(exc)
        finally:
            try:
                connections.close_all()
            finally:
                if speculative:
                    _speculative_slots.release()

    try:
        threading.Thread(target=retrieve, daemon=True, name="rag-retrieval").start()
    except RuntimeError as exc:
        if speculative:
            _speculative_slots.release()
        result.set_exception(exc)
    return result


def _stream_vlm_answer(
    *,
    question: str,
    pages: list[dict],
    chunks: list[dict],
    kb_ids: list[str],
    message_id: str,
    conv,
    include_kb_info: bool,
    doc_aggs: list,
    doc_aggs_es: list | None = None,
    tracker: StepTracker,
    result_cache_key: str | None = None,
):
    """有页图时走 VLM；hybrid 把文本块作为补充上下文。"""
    from __010__colpali.generate.responder import VLMServiceError, stream_generate_response
    from __010__colpali.retrieve.page_dedup import group_page_images

    kb = Knowledgebase.objects.filter(id=kb_ids[0]).first() if kb_ids else None
    extra = "\n\n".join(
        f"[{i+1}] {c.get('docnm_kwd') or ''}: {c.get('content_with_weight') or ''}"
        for i, c in enumerate(chunks)
    )
    query = question
    if extra.strip():
        query = f"{question}\n\n补充文本依据：\n{extra}"
    first_timeout = settings.SSE_VLM_FIRST_TOKEN_TIMEOUT
    idle_timeout = settings.SSE_VLM_IDLE_TIMEOUT
    poll_interval = settings.SSE_LLM_POLL_INTERVAL
    updates = queue.Queue(maxsize=32)
    stopped = threading.Event()
    stream_lock = threading.Lock()
    active_stream = None

    def publish(update):
        while not stopped.is_set():
            try:
                updates.put(update, timeout=poll_interval)
                return
            except queue.Full:
                continue

    def read_vlm():
        nonlocal active_stream
        try:
            close_old_connections()
            representatives = group_page_images(pages)
            images = list(dict.fromkeys(representatives.values()))
            if stopped.is_set():
                return
            with stream_generate_response(
                images, query, vlm_id=kb.vlm_id if kb else None,
                first_timeout=first_timeout, idle_timeout=idle_timeout,
            ) as (stream, used_images, model_name):
                with stream_lock:
                    if stopped.is_set():
                        return
                    active_stream = stream
                finish_reason = None
                for chunk in stream:
                    if stopped.is_set():
                        return
                    if chunk.choices:
                        choice = chunk.choices[0]
                        if choice.delta.content:
                            publish(choice.delta.content)
                        finish_reason = choice.finish_reason or finish_reason
                if finish_reason not in {"stop", "length"}:
                    raise VLMServiceError("视觉模型流未正常结束。")
            publish((used_images, model_name, representatives))
        except Exception as exc:
            if not stopped.is_set():
                logger.warning("读取视觉模型流失败 message_id={} error_type={} status={}",
                               message_id, type(exc).__name__, getattr(exc, "status_code", None))
                publish(exc)
        finally:
            with stream_lock:
                active_stream = None
            connections.close_all()

    started = time.monotonic()
    deadline = started + first_timeout
    text = ""
    has_body = False
    threading.Thread(target=read_vlm, daemon=True, name="vlm-stream").start()
    try:
        while True:
            remaining = deadline - time.monotonic()
            try:
                update = updates.get(timeout=max(0, min(poll_interval, remaining)))
            except queue.Empty:
                if time.monotonic() >= deadline:
                    reason = "视觉模型响应中断，回答未完成。" if has_body else "视觉模型首段响应超时。"
                    raise VLMServiceError(reason)
                yield ": keep-alive\n\n" if text else _sse_step(tracker.render_html())
                continue
            if isinstance(update, Exception):
                raise VLMServiceError(_brief_vlm_reason(str(update))) from update
            if not isinstance(update, str):
                used, vlm_model_name, representatives = update
                if not has_body:
                    raise VLMServiceError("视觉模型没有返回正文。")
                break
            text += update
            if not has_body and not text.strip():
                continue
            deadline = time.monotonic() + idle_timeout
            if not has_body:
                has_body = True
                first_elapsed = time.monotonic() - started
                logger.info("VLM 首段正文耗时 {:.3f}s message_id={}", first_elapsed, message_id)
                tracker.mark_done(first_elapsed)
                yield _sse_step(tracker.render_html())
            yield _sse_event({"answer": text, "id": message_id})
    except VLMServiceError as exc:
        if not has_body:
            raise
        logger.warning("视觉回答未完成 message_id={} error={}", message_id, exc)
        incomplete = True
    else:
        incomplete = False
    finally:
        stopped.set()
        with stream_lock:
            stream = active_stream
        if stream is not None:
            try:
                stream.close()
            except Exception:
                logger.opt(exception=True).debug("关闭视觉模型响应流失败")

    if incomplete:
        yield _sse_event(
            {"answer": text, "id": message_id, "incomplete": True},
            code=500, message="视觉模型响应中断，回答未完成。",
        )
        return

    logger.info("VLM 完整回答耗时 {:.3f}s message_id={}", time.monotonic() - started, message_id)
    image_urls = [
        "/media/pages/" + path.replace("\\", "/").lstrip("/").removeprefix("media/pages/")
        for path in used
    ]
    # 保留每个来源页的原图地址，前端对同组图片只渲染一次缩略图。
    used_paths = set(used)
    displayed = set()
    reference_pages = []
    for page in pages:
        representative = representatives.get(page.get("image"))
        if representative in displayed:
            page = {**page, "duplicate_preview": True}
        elif representative in used_paths:
            displayed.add(representative)
        reference_pages.append(page)
    event_data: dict[str, Any] = {
        "answer": text,
        "id": message_id,
        "images": image_urls,
        "cache_hit": False,
        "reference": {
            "chunks": chunks_format({"chunks": chunks}) if chunks else [],
            "pages": reference_pages,
            "doc_aggs": doc_aggs,
            "doc_aggs_es": doc_aggs_es or [],
            "message_id": message_id,
            "cache_hit": False,
        },
    }
    if include_kb_info:
        event_data["kb_info"] = _build_kb_info(chunks)
    if conv:
        _save_conversation(conv, text, event_data["reference"], vlm_model_name, message_id)
    set_cached_result(result_cache_key, event_data, vlm_model_name)
    yield _sse_event(event_data)
    yield _sse_event(True)


def _stream_completion(
    messages: list[dict],
    assistant_cfg,
    *,
    model_name: str,
    temperature: float,
    top_p: float,
    extra: dict | None = None,
    top_k: int | None = None,
    similarity_threshold: float | None = None,
    vector_similarity_weight: float | None = None,
    system_prompt: str | None = None,
    think_prefix: bool = False,
    conv: Conversation | None = None,
    include_kb_info: bool = False,
    kb_ids: list[str] | None = None,
    cache_tenant_id: str | None = None,
    cache_user_id: str | None = None,
):
    """统一的 SSE 流式 completion 生成器。"""
    message_id = (messages[-1].get("id") if messages else None) or get_uuid()

    if kb_ids is not None:
        assistant_cfg = replace(assistant_cfg, kb_ids=list(kb_ids))

    question = ""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            question = msg.get("content", "")
            break

    logger.info("用户问题 question={}", question)

    # 覆盖检索参数
    if top_k is not None:
        assistant_cfg.top_k = top_k
    if similarity_threshold is not None:
        assistant_cfg.similarity_threshold = similarity_threshold
    if vector_similarity_weight is not None:
        assistant_cfg.vector_similarity_weight = vector_similarity_weight

    # 覆盖 system_prompt
    if system_prompt:
        assistant_cfg.system_prompt = system_prompt

    cache_tenant = cache_tenant_id or getattr(conv, "tenant_id", "default") or "default"
    cache_user = cache_user_id or getattr(conv, "user_id", "") or ""
    cache_messages = _truncate_messages_by_memory(
        messages, getattr(assistant_cfg, "memory_rounds", 0),
    )
    result_cache_key = build_result_cache_key(
        messages=cache_messages,
        question=question,
        assistant_cfg=assistant_cfg,
        model_name=model_name,
        temperature=temperature,
        top_p=top_p,
        extra=extra,
        think_prefix=think_prefix,
        tenant_id=cache_tenant,
        user_id=cache_user,
        kb_ids=assistant_cfg.kb_ids or [],
        include_kb_info=include_kb_info,
    )
    cached_result = get_cached_result(result_cache_key)
    if cached_result is not None:
        logger.info("完整问答结果缓存命中 digest={}", result_cache_key[-12:])
        yield from _stream_cached_result(
            cached_result,
            message_id=message_id,
            conv=conv,
        )
        return
    if result_cache_key:
        logger.info("完整问答结果缓存未命中 digest={}", result_cache_key[-12:])

    # ------ 步骤追踪 ------
    tracker = StepTracker([
        StepDef("正在初始化对话上下文...", min_duration=0.0),
        StepDef("正在识别用户意图...", min_duration=0.0, is_blocked=True),
        StepDef("正在检查对话类型...", min_duration=0.4),
        StepDef("正在检索...", min_duration=0.0, is_blocked=True),
        StepDef("开始生成回复...", min_duration=0.0, is_blocked=True),
    ])
    tracker.start()

    # ------ 意图识别 ------
    _intent_result: dict = {}
    _intent_error: Exception | None = None
    _intent_done = threading.Event()
    _intent_start = time.monotonic()

    def _intent_worker():
        nonlocal _intent_error
        try:
            _intent_result["data"] = IntentService.recognize(question)
        except Exception as e:
            _intent_error = e
        finally:
            _intent_done.set()

    intent_thread = threading.Thread(target=_intent_worker, daemon=True)
    intent_thread.start()

    retrieval = None
    retrieval_start = 0.0

    actual_question: str = question
    effective_kb_ids: list[str] | None = None

    # ------ 投机检索 ------
    _speculative_enabled = (
        not question.startswith("@")
        and bool(assistant_cfg.kb_ids)
        and getattr(settings, "ENABLE_SPECULATIVE_RETRIEVAL", True)
    )

    if _speculative_enabled and _speculative_slots.acquire(blocking=False):
        retrieval_start = time.monotonic()
        retrieval = _start_retrieval(assistant_cfg, question, assistant_cfg.kb_ids, speculative=True)
        logger.info("投机检索已启动 kb_ids={}", assistant_cfg.kb_ids)

    yield _sse_step(tracker.render_html())

    while not tracker.is_finished:
        tracker.tick()
        yield _sse_step(tracker.render_html())

        if (
            not tracker.is_finished
            and tracker.current_step_def is not None
            and tracker.current_step_def.is_blocked
        ):
            current_idx = tracker.step_index

            if current_idx == 1 and _intent_done.is_set():
                _intent_done.wait()
                intent_thread.join()
                intent_elapsed = time.monotonic() - _intent_start
                tracker.mark_done(intent_elapsed)
                yield _sse_step(tracker.render_html())

                if _intent_error:
                    logger.info("意图识别失败，使用 fallback error={}", _intent_error)

                intent_result = _intent_result.get("data")
                intent_kb_ids = intent_result.kb_ids if (intent_result and intent_result.kb_ids) else None
                actual_question = (intent_result.actual_question if intent_result else None) or question
                effective_kb_ids = list(intent_kb_ids or assistant_cfg.kb_ids or [])

                if retrieval is not None:
                    if effective_kb_ids == list(assistant_cfg.kb_ids) and actual_question == question:
                        logger.info("投机检索命中，跳过重新检索")
                        continue
                    retrieval.cancel()
                    logger.info("投机检索未命中，立即检索目标知识库 kb_ids={}", effective_kb_ids)
                retrieval_start = time.monotonic()
                retrieval = _start_retrieval(
                    assistant_cfg, actual_question, effective_kb_ids, highlight_question=question,
                )
                continue

            if current_idx == 3:
                _retrieval_timeout = float(getattr(settings, "SSE_RETRIEVAL_TIMEOUT", 60.0))
                _retrieval_poll = float(getattr(settings, "SSE_POLL_INTERVAL", 0.5))
                while True:
                    if wait([retrieval], timeout=_retrieval_poll).done:
                        retrieval_elapsed = time.monotonic() - retrieval_start
                        tracker.mark_done(retrieval_elapsed)
                        yield _sse_step(tracker.render_html())
                        break
                    if time.monotonic() - retrieval_start > _retrieval_timeout:
                        retrieval.cancel()
                        tracker.mark_done(time.monotonic() - retrieval_start)
                        yield _sse_step(tracker.render_html())
                        yield _sse_error("检索超时，请重试")
                        return
                    yield _sse_step(tracker.render_html())
                if not tracker.is_finished:
                    break

        time.sleep(tracker.recommended_wait)

    try:
        chunks, reference, doc_aggs = retrieval.result()
    except Exception as exc:
        logger.exception("检索失败")
        yield _sse_error(str(exc))
        return
    vision_retrieval_ok = True
    rag_mode = "text"
    if isinstance(reference, dict):
        vision_retrieval_ok = reference.pop("_vision_retrieval_ok", True)
        rag_mode = reference.pop("_rag_mode", "text")
    pages = (reference or {}).get("pages") or [] if isinstance(reference, dict) else []
    vlm_degraded_reason = ""

    doc_aggs_es = reference.get("doc_aggs_es", []) if isinstance(reference, dict) else []

    if any(page.get("image") for page in pages):
        from __010__colpali.generate.responder import VLMServiceError

        try:
            yield from _stream_vlm_answer(
                question=actual_question,
                pages=pages,
                chunks=chunks,
                kb_ids=effective_kb_ids,
                message_id=message_id,
                conv=conv,
                include_kb_info=include_kb_info,
                doc_aggs=doc_aggs,
                doc_aggs_es=doc_aggs_es,
                tracker=tracker,
                result_cache_key=result_cache_key,
            )
            return
        except VLMServiceError as exc:
            # 视觉模型不可用（模型未开通/鉴权失败/网络不通）→ 降级为纯文本 RAG 回答，
            # 不把错误抛给用户，页图引用仍然保留在 reference 里。
            logger.warning("[chat] VLM 不可用，降级为文本 RAG 回答：{}", exc)
            vlm_degraded_reason = str(exc)
            yield _sse_step("<p>视觉模型不可用，已降级为文本依据回答。</p>")

    # ------ 构建 chat_messages ------
    _, knowledges = _format_chunks_for_prompt(chunks)
    truncated_messages = _truncate_messages_by_memory(messages, assistant_cfg.memory_rounds)
    chat_messages = _build_chat_messages(
        assistant_cfg.system_prompt,
        truncated_messages,
        chunks,
        user_prompt_template=assistant_cfg.user_prompt_template,
    )
    # 基于 token 预算自适应截断（清除 think 标签后）
    chat_messages = _truncate_by_token_budget(chat_messages, assistant_cfg.max_tokens, knowledges)

    cache_hit = False

    # ------ 流式输出 LLM ------
    full_answer = ""
    chat_queue: queue.Queue = queue.Queue()

    def _chat_worker():
        try:
            accumulated = ""
            think_prefix_added = False
            prefix_decided = False
            for delta in LLMService.stream_chat(
                messages=chat_messages,
                model_name=model_name,
                temperature=temperature,
                top_p=top_p,
                extra=extra or {},
            ):
                if not prefix_decided:
                    prefix_decided = True
                    if think_prefix and not delta.lstrip().startswith("<think>"):
                        accumulated = "<think>\n"
                        think_prefix_added = True
                accumulated += delta
                chat_queue.put(accumulated)
            # 如果强制加了 <think> 前缀但模型内容里没有 </think>，补上关闭标签
            if think_prefix_added and "</think>" not in accumulated:
                accumulated += "\n</think>"
                chat_queue.put(accumulated)
            logger.info("LLM 完整输出 model={} content={}", model_name, accumulated)
            chat_queue.put(None)
        except Exception as e:
            logger.exception("LLM 流式调用失败")
            chat_queue.put(e)

    _llm_start = time.monotonic()
    t = threading.Thread(target=_chat_worker, daemon=True)
    t.start()

    # 等待 LLM 首 token（步骤 4 保持进行中状态，周期性渲染耗时）
    _llm_timeout = float(getattr(settings, "SSE_LLM_FIRST_TOKEN_TIMEOUT", 60.0))
    _llm_poll_interval = float(getattr(settings, "SSE_LLM_POLL_INTERVAL", 0.5))
    first_item = None
    while time.monotonic() - _llm_start < _llm_timeout:
        try:
            first_item = chat_queue.get(timeout=_llm_poll_interval)
            break
        except queue.Empty:
            yield _sse_step(tracker.render_html())

    if first_item is None and chat_queue.empty():
        tracker.mark_done(_llm_timeout)
        yield _sse_step(tracker.render_html())
        yield _sse_error("LLM 响应超时，请重试")
        return

    if isinstance(first_item, Exception):
        tracker.mark_done(0.0)
        yield _sse_step(tracker.render_html())
        yield _sse_error(str(first_item))
        return

    if first_item is None:
        tracker.mark_done(0.0)
        yield _sse_step(tracker.render_html())
        yield _sse_event(True)
        return

    # 首 token 到达，标记步骤 4 完成
    llm_elapsed = time.monotonic() - _llm_start
    tracker.mark_done(llm_elapsed)
    yield _sse_step(tracker.render_html())

    full_answer = first_item
    yield _sse_event({"answer": full_answer, "id": message_id})

    # 继续消费后续 token
    try:
        while True:
            item = chat_queue.get()
            if item is None:
                break
            if isinstance(item, Exception):
                yield _sse_error(str(item))
                return
            full_answer = item
            yield _sse_event({"answer": full_answer, "id": message_id})
    except Exception as e:
        logger.exception("LLM 流式读取异常")
        yield _sse_error(str(e))
        return

    if not full_answer:
        yield _sse_event(True)
        return

    # ------ 装饰答案 ------
    try:
        kbinfos = {
            "chunks": chunks,
            "doc_aggs": doc_aggs,
            "doc_aggs_es": (reference.get("doc_aggs_es", []) if isinstance(reference, dict) else []),
            # 降级为文本回答时，页图召回结果同样要保留在引用里
            "pages": pages,
        }
        knowledges_list = [c.get("content_with_weight", "") for c in chunks]
        decorated = _decorate_answer(full_answer, kbinfos, knowledges_list)
        final_content = decorated["answer"]
        decorated_ref = decorated["reference"]
        if not isinstance(decorated_ref, dict):
            decorated_ref = {"chunks": [], "doc_aggs": []}
        decorated_ref.setdefault("chunks", [])
        decorated_ref.setdefault("doc_aggs", doc_aggs or [])
        decorated_ref["pages"] = pages
        decorated_ref["doc_aggs_es"] = doc_aggs_es
        decorated_ref["message_id"] = message_id
        decorated_ref["chunks"] = chunks_format(decorated_ref)
        decorated_ref["cache_hit"] = cache_hit

        if vlm_degraded_reason:
            decorated["answer"] += (
                "<p style='color:#a16207'>⚠ "
                f"{html.escape(_brief_vlm_reason(vlm_degraded_reason))}"
                "，本次回答仅基于文本切片生成，页图未参与理解。</p>"
            )
        event_data: dict[str, Any] = {
            "answer": decorated["answer"],
            "reference": decorated_ref,
            "cache_hit": cache_hit,
        }
        if include_kb_info:
            event_data["kb_info"] = _build_kb_info(chunks)

        cacheable_result = (
            result_cache_key is not None
            and vision_retrieval_ok
            and not vlm_degraded_reason
        )
        if cacheable_result:
            set_cached_result(result_cache_key, event_data, model_name)

        yield _sse_event(event_data)

        if conv:
            _save_conversation(conv, final_content, decorated_ref, model_name, message_id)
    except Exception as e:
        logger.exception("装饰答案/保存会话失败")

    yield _sse_event(True)


# =============================================================================
# 公共生成器（薄包装）
# =============================================================================


def completion_stream_generator(
    conv: Conversation,
    messages: list[dict],
    assistant_cfg,
    *,
    kb_ids: list[str] | None = None,
    model_name: str | None = None,
    cache_tenant_id: str | None = None,
    cache_user_id: str | None = None,
):
    """SSE 流式 completion 生成器。"""
    effective_model = model_name or assistant_cfg.model_name or ""
    logger.info("会话模型 conv_id={} model_name={}", conv.id, effective_model)
    yield from _stream_completion(
        messages,
        assistant_cfg,
        model_name=effective_model,
        temperature=assistant_cfg.temperature,
        top_p=assistant_cfg.top_p,
        extra=assistant_cfg.extra_params,
        think_prefix=("deepseek:671b" in effective_model),
        conv=conv,
        kb_ids=kb_ids,
        cache_tenant_id=cache_tenant_id,
        cache_user_id=cache_user_id,
    )


def completion_with_model_stream_generator(
    messages: list[dict],
    assistant_cfg,
    *,
    model_name: str,
    temperature: float = 0.15,
    top_p: float = 0.35,
    enable_thinking: bool = False,
    cache_tenant_id: str | None = None,
    cache_user_id: str | None = None,
):
    """SSE 流式 completion 生成器（模型对比接口，不保存会话）。"""
    yield from _stream_completion(
        messages,
        assistant_cfg,
        model_name=model_name,
        temperature=temperature,
        top_p=top_p,
        extra=_build_thinking_extra(model_name, enable_thinking),
        cache_tenant_id=cache_tenant_id,
        cache_user_id=cache_user_id,
    )


def completion_with_all_stream_generator(
    messages: list[dict],
    assistant_cfg,
    *,
    system_prompt: str | None = None,
    model_name: str,
    temperature: float = 0.5,
    top_p: float = 0.9,
    enable_thinking: bool = False,
    top_k: int = 1024,
    similarity_threshold: float = 0.2,
    vector_similarity_weight: float = 0.3,
    cache_tenant_id: str | None = None,
    cache_user_id: str | None = None,
):
    """SSE 流式 completion 生成器（多参数对话接口，不保存会话）。"""
    yield from _stream_completion(
        messages,
        assistant_cfg,
        model_name=model_name,
        temperature=temperature,
        top_p=top_p,
        extra=_build_thinking_extra(model_name, enable_thinking),
        top_k=top_k,
        similarity_threshold=similarity_threshold,
        vector_similarity_weight=vector_similarity_weight,
        system_prompt=system_prompt,
        include_kb_info=True,
        cache_tenant_id=cache_tenant_id,
        cache_user_id=cache_user_id,
    )
