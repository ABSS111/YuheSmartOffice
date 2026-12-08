"""Generate a Chinese RAGAS test set grounded in the current 大模型 knowledge base."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import unicodedata
from pathlib import Path

import django
import fitz
from openai import AsyncOpenAI
from pydantic import BaseModel, Field
from ragas.dataset_schema import SingleTurnSample
from ragas.llms import llm_factory
from ragas.testset.synthesizers.testset_schema import Testset, TestsetSample


class Evidence(BaseModel):
    page: int
    quote: str


class Question(BaseModel):
    question: str
    answer_text: str = Field(description="The complete standalone answer to the question in Chinese.")
    evidence: list[Evidence] = Field(min_length=1)


class QuestionBatch(BaseModel):
    items: list[Question]


class ReferenceAnswer(BaseModel):
    question_id: str
    answer_text: str = Field(description="直接回答问题的完整中文答案，不能只给出处、标题或页码。")
    supporting_pages: list[int] = Field(min_length=1, description="直接支撑答案所需的最少页码。")


class ReferenceBatch(BaseModel):
    items: list[ReferenceAnswer]


# Allocate 80 single-source and 20 cross-page prompts across the nine-page document.
GROUPS = [((1, 2), 10, 1), ((3,), 8, 1), ((4,), 12, 1), ((5,), 10, 1),
          ((6,), 9, 1), ((7,), 12, 1), ((8,), 12, 1), ((9,), 7, 1),
          ((3, 4), 5, 2), ((5, 6), 5, 2), ((7, 8), 5, 2), ((8, 9), 5, 2)]

# Give short groups verbatim anchors for the remaining comparisons while retaining
# the same minimum-evidence and duplicate checks used for the other batches.
COMPARISON_ANCHORS = {
    (5, 6): {5: "GPT-3：1750亿参数", 6: "01：专注于中文场景优化，参数量达100B。"},
    (7, 8): {7: "专门处理数学和编码等任务的组件", 8: "AlphaCode：专注于编程竞赛问题求解。"},
}


def normalized(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def save_json(path, data):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def database_source():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "__000__django.settings")
    django.setup()
    from django.conf import settings
    from __001__rag.models import Document, Knowledgebase
    from __001__rag.storage import minio_service

    kb = Knowledgebase.objects.get(name="大模型", tenant_id="default", status="1")
    documents = list(Document.objects.filter(kb_id=kb.id, status="1").order_by("id"))
    if len(documents) != 1 or not documents[0].name.lower().endswith(".pdf"):
        raise ValueError("本次的九页分层抽样方案需要一个启用的 PDF 文档。")
    doc = documents[0]
    raw = minio_service.get(*minio_service.get_storage_address(doc.id))
    sha256 = hashlib.sha256(raw).hexdigest()
    if doc.content_sha256 and sha256 != doc.content_sha256:
        raise ValueError("下载的 PDF 与当前文档摘要不一致。")
    with fitz.open(stream=raw, filetype="pdf") as pdf:
        pages = {page.number + 1: " ".join(page.get_text(sort=True).split()) for page in pdf}
    if len(pages) != 9 or not all(pages.values()):
        raise ValueError("源 PDF 页数或可提取文字已变化，请更新抽样方案。")
    source = {
        "kb_id": kb.id, "kb_name": kb.name, "tenant_id": kb.tenant_id,
        "rag_mode": kb.rag_mode, "vlm_model": kb.vlm_id, "page_top_n": kb.page_top_n,
        "doc_id": doc.id, "filename": doc.name, "sha256": sha256,
        "pages": pages, "indexed_text_chunks": doc.chunk_num, "indexed_pages": doc.page_num,
    }
    return settings, source


async def write_reference_answers(llm, limit, rows, pages):
    """Generate answer text separately from citation extraction so citations cannot replace the gold answer."""
    by_id = {row["id"]: row for row in rows}
    accepted = {}

    async def batch(items):
        questions = [{"question_id": row["id"], "question": row["user_input"],
                      "provided_evidence": row["evidence"]} for row in items]
        relevant_pages = sorted({page for row in items for page in row["reference_pages"]})
        context = "\n".join(f"[第{page}页] {pages[page]}" for page in relevant_pages)
        prompt = (
            "你在制作《大模型入门》的中文问答评分标准。逐条读问题，给出直接回答问题的答案。"
            "answer_text 必须是可以直接发给提问者的答案，不能用标题、引用位置、页码或题目替代答案。"
            "通常用一到两句，保留所有被问到的日期、数字、单位、实体与限定条件。"
            "只根据文档回答，不用外部知识修正文档。若资料只给到部分信息，明确说未说明的部分。"
            "页码 supporting_pages 只能选该题已有证据的页，选足以直接回答的最小页集合。"
            "如果两段证据有一段只是主题相关，答案不依赖那一页，就不要标为支撑页。"
            f"\n原文：\n{context}\n逐题输出：\n{json.dumps(questions, ensure_ascii=False)}"
        )
        async with limit:
            return (await llm.agenerate(prompt, ReferenceBatch)).items

    for _ in range(3):
        remaining = [row for row in rows if row["id"] not in accepted]
        if not remaining:
            break
        results = await asyncio.gather(*(batch(remaining[i:i + 7]) for i in range(0, len(remaining), 7)),
                                       return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                print(f"reference batch {type(result).__name__}", flush=True)
                continue
            for item in result:
                row = by_id.get(item.question_id)
                answer = item.answer_text.strip()
                support = set(item.supporting_pages)
                if row and answer and support and support <= set(row["reference_pages"]) and not re.fullmatch(
                    r"(?:见|参见)?\s*第?\s*\d+\s*页[。.]?", answer,
                ):
                    accepted[item.question_id] = item
        print(f"grounded reference answers {len(accepted)}/{len(rows)}", flush=True)
    if len(accepted) != len(rows):
        raise RuntimeError(f"有 {len(rows) - len(accepted)} 道题缺少可用的参考答案。")

    for row in rows:
        result = accepted[row["id"]]
        support = sorted(set(result.supporting_pages))
        row.update(reference=result.answer_text.strip(), reference_pages=support,
                   question_type="cross_page" if len(support) > 1 else "single_source",
                   evidence=[e for e in row["evidence"] if e["page"] in support],
                   reference_contexts=[pages[p] for p in support])


async def generate(out):
    settings, source = await asyncio.to_thread(database_source)
    checkpoint = out / "generation-progress.json"
    saved_source = out / "source.json"
    if checkpoint.is_file() and json.loads(saved_source.read_text(encoding="utf-8"))["sha256"] != source["sha256"]:
        raise ValueError("评测源文件已变化，请使用新的评测目录。")
    save_json(out / "source.json", source)
    pages = source["pages"]
    key = settings.DASHSCOPE_API_KEY
    async with AsyncOpenAI(api_key=key, base_url=settings.DASHSCOPE_BASE_URL, timeout=90, max_retries=2) as client:
        llm = llm_factory("qwen-plus", client=client, temperature=0.35, max_tokens=3600)
        limit = asyncio.Semaphore(5)
        rows = json.loads(checkpoint.read_text(encoding="utf-8")) if checkpoint.is_file() else []
        seen = {normalized(row["user_input"]) for row in rows}

        async def batch(group, quota, min_pages, exclusions):
            passage = "\n".join(f"[第{page}页] {pages[page]}" for page in group)
            anchors = COMPARISON_ANCHORS.get(group, {})
            comparison = ""
            if anchors and quota <= 2:
                comparison = ("选用下面两段给定摘录各一条作为 evidence，evidence 不改动它们。"
                              "问题必须分别询问两段中的事实，允许用并列问法。"
                              f"给定摘录：{json.dumps(anchors, ensure_ascii=False)}。")
            prompt = (
                f"根据给定的《大模型入门》资料，生成 {quota + 2} 道不同的中文知识库问答。"
                "每道题独立、自然、可直接提问，不写‘本页’、‘上文’，不根据常识补充资料中没有的事实。"
                "同一组内覆盖不同概念、数字、时间或对比关系，避免只改写同一个问题。"
                "answer_text 是直接回答问题的完整文字。evidence 的 quote 必须逐字摘自给定页，不写省略符。"
                f"每道题的答案至少需要 {min_pages} 个不同页的实质证据。"
                f"{comparison}"
                f"避开这些已有问题：{exclusions or '无'}。\n资料：\n{passage}"
            )
            async with limit:
                return (await llm.agenerate(prompt, QuestionBatch)).items

        for attempt in range(10):
            missing = []
            for index, (group, quota, min_pages) in enumerate(GROUPS):
                existing = [row["user_input"] for row in rows if row["group"] == index]
                if len(existing) < quota:
                    missing.append((index, group, quota - len(existing), min_pages, "；".join(existing)))
            if not missing:
                break
            results = await asyncio.gather(*(
                batch(group, quota, min_pages, prev) for _, group, quota, min_pages, prev in missing
            ), return_exceptions=True)
            for (index, group, quota, min_pages, _), result in zip(missing, results):
                if isinstance(result, BaseException):
                    print(f"generation batch {index} {type(result).__name__}", flush=True)
                    continue
                for item in result:
                    question_key = normalized(item.question)
                    evidence = [e for e in item.evidence if e.page in group and len(normalized(e.quote)) >= 5
                                and normalized(e.quote) in normalized(pages[e.page])]
                    evidence_pages = sorted({e.page for e in evidence})
                    if len(evidence_pages) < min_pages or question_key in seen or not question_key or not item.answer_text.strip():
                        continue
                    rows.append({
                        "id": f"q{len(rows) + 1:03}", "group": index, "question_type": "cross_page" if min_pages > 1 else "single_source",
                        "user_input": item.question.strip(), "reference": item.answer_text.strip(),
                        "reference_pages": evidence_pages, "evidence": [e.model_dump() for e in evidence],
                        "reference_contexts": [pages[p] for p in evidence_pages],
                    })
                    seen.add(question_key)
                    quota -= 1
                    if quota == 0:
                        break
            save_json(out / "generation-progress.json", rows)
            print(f"testset: {len(rows)}/100 source-validated questions after round {attempt + 1}", flush=True)
        if len(rows) != 100:
            raise RuntimeError(f"RAGAS 生成并通过原文引用校验的问题只有 {len(rows)} 条。")
        await write_reference_answers(llm, limit, rows, pages)

    testset = Testset(samples=[TestsetSample(
        eval_sample=SingleTurnSample(**{k: row[k] for k in ("user_input", "reference", "reference_contexts")}),
        synthesizer_name=f'grounded_batch_{row["question_type"]}',
    ) for row in rows])
    save_json(out / "testset.ragas.json", testset.to_list())
    save_json(out / "testset.with_sources.json", rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    asyncio.run(generate(args.out))
