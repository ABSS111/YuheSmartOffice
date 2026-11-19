from types import SimpleNamespace

import pytest

from __001__rag.retrieval.utils.highlight import highlight_excerpt, question_highlight_pattern
from __005__conversation.utils import service


@pytest.mark.parametrize(
    ("question", "content", "expected"),
    [
        ("心肺复苏是什么", "心肺复苏有助于恢复心跳。", "<em>心肺复苏</em>有助于恢复心跳。"),
        ("心肺复苏是什么", "心理疏导需要重复沟通。", None),
        ("心肺复苏是什么", "原文仅写 CPR。", None),
        ("心肺复苏和人工呼吸有什么区别", "人工呼吸与心肺复苏", "<em>人工呼吸</em>与<em>心肺复苏</em>"),
        ("请问如何正确进行心肺复苏？", "心肺复苏", "<em>心肺复苏</em>"),
        ("怎么做？", "操作怎么做", None),
        ("心", "心跳", None),
        ("CPR 和 AED", "XCPR、cpr、AED2、AED", "XCPR、<em>cpr</em>、AED2、<em>AED</em>"),
        ("cardiac arrest", "Cardiac arrest and cardiac care", "<em>Cardiac arrest</em> and <em>cardiac</em> care"),
        ("心肺复苏是什么", "<em>心理</em>和心肺复苏", " 心理 和<em>心肺复苏</em>"),
        ("cardiac arrest", "cardiac<br>arrest", "<em>cardiac</em> <em>arrest</em>"),
    ],
)
def test_only_literal_question_terms_are_highlighted(question, content, expected):
    assert highlight_excerpt(content, question_highlight_pattern(question)) == expected


def test_retrieval_highlight_uses_original_question_after_rewriting(monkeypatch):
    kb = SimpleNamespace(id="kb", rag_mode="text")
    monkeypatch.setattr(
        service, "Knowledgebase",
        SimpleNamespace(objects=SimpleNamespace(filter=lambda **_: SimpleNamespace(first=lambda: kb))),
    )
    content = "心理疏导和心肺复苏。"
    chunk = {"id": "1", "content_with_weight": content, "content_highlight": "<em>心</em>"}

    def retrieve(_config, question, _kb_ids, _kb):
        assert question == "心理疏导"
        return [chunk], [], []

    monkeypatch.setattr(service, "_retrieve_text_chunks", retrieve)
    chunks, reference, _ = service._do_retrieval(
        SimpleNamespace(kb_ids=["kb"]), "心理疏导", highlight_question="@急救 心肺复苏是什么",
    )
    assert chunks[0]["content_with_weight"] == content
    assert reference["chunks"][0]["content_highlight"] == "心理疏导和<em>心肺复苏</em>。"
