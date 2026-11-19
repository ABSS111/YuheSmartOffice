import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from __005__conversation.utils import service, stream_completion
from __010__colpali.generate import responder


def _chunk(text, finish_reason=None):
    choice = SimpleNamespace(delta=SimpleNamespace(content=text), finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice])


def _events(stream):
    for line in stream:
        if line.startswith("data: "):
            yield json.loads(line.removeprefix("data: "))


@pytest.fixture
def vlm_answer(monkeypatch):
    kb = SimpleNamespace(vlm_id="requested-model")
    monkeypatch.setattr(
        stream_completion, "Knowledgebase",
        SimpleNamespace(objects=SimpleNamespace(filter=lambda **_: SimpleNamespace(first=lambda: kb))),
    )
    save = Mock()
    cache = Mock()
    monkeypatch.setattr(stream_completion, "_save_conversation", save)
    monkeypatch.setattr(stream_completion, "set_cached_result", cache)
    tracker = Mock()
    tracker.render_html.return_value = "<p>生成中</p>"

    def run():
        return stream_completion._stream_vlm_answer(
            question="question", pages=[{"image": "kb/page.png", "page_no": 2}],
            chunks=[], kb_ids=["kb"], message_id="message", conv=object(),
            include_kb_info=False, doc_aggs=[], tracker=tracker, result_cache_key="cache",
        )

    return run, save, cache


def test_vlm_stream_emits_body_before_model_finishes(monkeypatch, vlm_answer):
    resume_model = threading.Event()

    @contextmanager
    def open_stream(*args, **kwargs):
        def chunks():
            yield _chunk(" ")
            yield _chunk("first")
            assert resume_model.wait(timeout=5)
            yield _chunk(" second", "stop")

        yield chunks(), ["kb/page.png"], "actual-model"

    monkeypatch.setattr(responder, "stream_generate_response", open_stream)
    run, save, cache = vlm_answer
    events = _events(run())
    next(events)  # progress
    assert next(events)["data"] == {"answer": " first", "id": "message"}
    save.assert_not_called()
    cache.assert_not_called()

    resume_model.set()
    second, final, done = list(events)
    assert second["data"]["answer"] == " first second"
    assert final["data"]["images"] == ["/media/pages/kb/page.png"]
    assert final["data"]["reference"]["pages"][0]["page_no"] == 2
    assert done["data"] is True
    assert save.call_args.args[3] == "actual-model"
    assert cache.call_args.args[2] == "actual-model"


def test_truncated_vlm_stream_preserves_partial_body_without_saving(monkeypatch, vlm_answer):
    @contextmanager
    def open_stream(*args, **kwargs):
        yield iter([_chunk("partial")]), ["kb/page.png"], "model"

    monkeypatch.setattr(responder, "stream_generate_response", open_stream)
    run, save, cache = vlm_answer
    final = list(_events(run()))[-1]
    assert final["code"] == 500
    assert final["data"] == {"answer": "partial", "id": "message", "incomplete": True}
    save.assert_not_called()
    cache.assert_not_called()


def test_vlm_failure_before_body_propagates_to_text_fallback(monkeypatch, vlm_answer):
    @contextmanager
    def open_stream(*args, **kwargs):
        yield iter([_chunk("", "stop")]), ["kb/page.png"], "model"

    monkeypatch.setattr(responder, "stream_generate_response", open_stream)
    run, save, cache = vlm_answer
    with pytest.raises(responder.VLMServiceError, match="没有返回正文"):
        list(_events(run()))
    save.assert_not_called()
    cache.assert_not_called()


def test_client_disconnect_closes_active_vlm_stream(monkeypatch, vlm_answer):
    closed = threading.Event()

    class ModelStream:
        def __iter__(self):
            yield _chunk("partial")
            closed.wait(timeout=5)

        def close(self):
            closed.set()

    @contextmanager
    def open_stream(*args, **kwargs):
        yield ModelStream(), ["kb/page.png"], "model"

    monkeypatch.setattr(responder, "stream_generate_response", open_stream)
    run, save, cache = vlm_answer
    stream = run()
    next(stream)  # progress
    next(stream)  # partial body
    stream.close()
    assert closed.is_set()
    save.assert_not_called()
    cache.assert_not_called()


def test_vlm_idle_timeout_closes_stream_without_saving(monkeypatch, settings, vlm_answer):
    settings.SSE_VLM_IDLE_TIMEOUT = 0.05
    closed = threading.Event()

    class StalledStream:
        def __iter__(self):
            yield _chunk("partial")
            closed.wait(timeout=5)

        def close(self):
            closed.set()

    @contextmanager
    def open_stream(*args, **kwargs):
        yield StalledStream(), ["kb/page.png"], "model"

    monkeypatch.setattr(responder, "stream_generate_response", open_stream)
    run, save, cache = vlm_answer
    final = list(_events(run()))[-1]
    assert final["data"]["incomplete"] is True
    assert closed.is_set()
    save.assert_not_called()
    cache.assert_not_called()


def test_hybrid_retrieval_runs_text_and_vision_concurrently(monkeypatch):
    text_started = threading.Event()
    vision_started = threading.Event()
    kb = SimpleNamespace(id="kb", rag_mode="hybrid")
    monkeypatch.setattr(
        service, "Knowledgebase",
        SimpleNamespace(objects=SimpleNamespace(filter=lambda **_: SimpleNamespace(first=lambda: kb))),
    )

    def text(*args):
        text_started.set()
        assert vision_started.wait(timeout=5)
        return [{"id": "text"}], [], []

    def vision(*args):
        vision_started.set()
        assert text_started.wait(timeout=5)
        return [{"image": "kb/page.png"}], True

    monkeypatch.setattr(service, "_retrieve_text_chunks", text)
    monkeypatch.setattr(service, "_retrieve_vision_pages", vision)
    chunks, reference, _ = service._do_retrieval(SimpleNamespace(kb_ids=["kb"]), "question")
    assert chunks == [{"id": "text"}]
    assert reference["pages"] == [{"image": "kb/page.png"}]
