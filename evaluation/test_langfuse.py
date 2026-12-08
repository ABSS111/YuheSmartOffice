"""通过 pytest 或 python -m evaluation.test_langfuse 运行 RAG 评测。"""

import json
from pathlib import Path

from langfuse import Evaluation
from langfuse.openai import OpenAI

from apps.core.config import Config

from .langfuse_client import get_langfuse_client


# 生成模型使用前 N 段检索结果，检索评分检查其中的第一段。
TOP_N = 3


def _bigrams(text: str) -> set[str]:
    """取相邻的两个字符，供最小检索样例计算中文查询和片段的重合度。"""
    return {text[index : index + 2] for index in range(len(text) - 1)}


def _retrieval_hit_at_1(*, output, expected_output, **_) -> Evaluation:
    """检查排在首位的检索片段是否命中参考片段。"""
    contexts = output["contexts"]
    hit = bool(contexts) and contexts[0] in expected_output["contexts"]
    return Evaluation(name="首条检索命中", value=int(hit))


def _answer_exact_match(*, output, expected_output, **_) -> Evaluation:
    """去掉首尾空白并统一大小写后，比较生成答案和参考答案。"""
    exact_match = output["answer"].strip().casefold() == expected_output["answer"].strip().casefold()
    return Evaluation(name="答案精确匹配", value=int(exact_match))


def test_rag_evaluation() -> None:
    """在一次 Langfuse 实验中评估所有样例，并逐条检查检索和答案。"""
    dataset_path = Path(__file__).with_name("rag_smoke_cases.json")
    rows = json.loads(dataset_path.read_text(encoding="utf-8-sig"))
    assert rows, "RAG 测试数据为空。"

    # 参考片段和干扰片段参与检索，核对答案用的额外证据只保留在样本中。
    corpus = [
        context
        for row in rows
        for context in row["context"] + row.get("distractors", [])
    ]
    items = [
        {
            "input": row["question"],
            "expected_output": {"answer": row["ground_truth"], "contexts": row["context"]},
            "metadata": {"expected_scores": row["expected_scores"]},
        }
        for row in rows
    ]

    langfuse = get_langfuse_client()
    config = Config()
    model = OpenAI(api_key=config.DASHSCOPE_API_KEY, base_url=config.DASHSCOPE_BASE_URL, timeout=20)

    def rag_task(*, item, **_) -> dict[str, str | list[str]]:
        question = item["input"]
        query_terms = _bigrams(question)
        with langfuse.start_as_current_observation(
            name="rag-retrieval", as_type="retriever", input={"question": question, "top_n": TOP_N}
        ) as retriever:
            ranked_contexts = sorted(
                corpus, key=lambda text: len(query_terms & _bigrams(text)), reverse=True
            )
            contexts = ranked_contexts[:TOP_N]
            retriever.update(output=contexts)

        # 按排名传入所有检索片段，保留段落边界以便模型区分资料。
        context_text = "\n\n".join(contexts)
        response = model.chat.completions.create(
            model=config.LLM_MODEL,
            temperature=0,
            messages=[
                {
                    "role": "system",
                    "content": "只依据资料回答。只输出简短答案，保留原有单位，不加句末标点。资料不足时输出未知。",
                },
                {"role": "user", "content": f"资料：\n{context_text}\n\n问题：{question}"},
            ],
        )
        answer = (response.choices[0].message.content or "").strip()
        if not answer:
            raise RuntimeError("模型未返回答案，无法评测该样本。")
        return {"answer": answer, "contexts": contexts}

    try:
        result = langfuse.run_experiment(
            name="rag-smoke-eval",
            data=items,
            task=rag_task,
            evaluators=[_retrieval_hit_at_1, _answer_exact_match],
            max_concurrency=1,
        )
    finally:
        # 实验脚本退出前提交异步缓冲的追踪和分数。
        langfuse.flush()

    print(result.format(include_item_results=True))
    assert len(result.item_results) == len(items), "Langfuse 返回的评测结果数与样本数不符。"
    for row in result.item_results:
        scores = {score.name: score.value for score in row.evaluations}
        expected_scores = row.item["metadata"]["expected_scores"]
        # 未达标样本应返回预期的零分，以验证评分能区分两类结果。
        assert scores == expected_scores, (
            f"RAG 样本 {row.item['input']!r} 预期分数 {expected_scores}，"
            f"实际分数 {scores}，实际输出 {row.output!r}。"
        )
        assert len(row.output["contexts"]) == min(TOP_N, len(corpus)), "返回的检索片段数量不符。"


if __name__ == "__main__":
    test_rag_evaluation()
