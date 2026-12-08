"""Ask the deployed knowledge base and score its actual responses with RAGAS."""

import argparse
import asyncio
import base64
import csv
import hashlib
import io
import json
import math
import os
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import requests
from filelock import FileLock
from openai import AsyncOpenAI
from PIL import Image
from ragas.embeddings import embedding_factory
from ragas.llms import llm_factory
from ragas.metrics.collections import (
    AnswerRelevancy, ContextPrecisionWithReference, ContextRecall,
    FactualCorrectness, Faithfulness, MultiModalFaithfulness,
)

ROOT = Path(__file__).resolve().parents[1]
METRICS = {
    "context_precision": "文本上下文精确率",
    "context_recall": "文本上下文召回率",
    "faithfulness": "文本证据忠实度",
    "answer_relevancy": "回答相关性",
    "factual_correctness": "回答事实正确性（F1）",
    "multimodal_faithfulness": "图文证据忠实度（0/1）",
    "retrieved_page_hit_at_3": "候选页图前三命中率",
    "retrieved_page_recall": "候选页图参考页覆盖率",
    "page_hit_at_3": "最终回答所用页图前三命中率",
    "page_recall": "最终回答所用页图参考页覆盖率",
}
REFERENCE_METRICS = ("context_precision", "context_recall", "factual_correctness")
FALLBACK_NOTICE = re.compile(r"<p[^>]*>⚠ [^<]*本次回答仅基于文本切片生成，页图未参与理解。</p>\s*$")


def read_events(path):
    if not path.is_file():
        return {}
    content = path.read_text(encoding="utf-8")
    # The request job may still be writing the last record while a follower reads it.
    rows = [json.loads(line) for line in content.split("\n")[:-1] if line.strip()]
    return {row["id"]: row for row in rows}


def append_event(path, value):
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(value, ensure_ascii=False, allow_nan=False) + "\n")


def ask(question, source, base_url, run_id, previous_attempts):
    started = time.perf_counter()
    first_token = None
    answer = None
    completed = False
    last_error = "没有收到完整回答"
    conversation_id = uuid5(NAMESPACE_URL, f"{run_id}/{question['id']}").hex
    user_id = f"ragas-eval-{run_id[-8:]}"
    payload = {
        "conversation_id": conversation_id, "user_id": user_id, "name": f"RAGAS 大模型 {question['id']}",
        "tenant_id": source["tenant_id"], "kb_ids": [source["kb_id"]],
        "messages": [{"role": "user", "content": question["user_input"], "id": conversation_id}],
    }
    try:
        with requests.Session() as session:
            session.trust_env = False
            with session.post(
                f"{base_url}/v1/conversation/completion", json=payload, stream=True, timeout=(5, 155),
                headers={"X-Tenant-Id": source["tenant_id"], "X-User-Id": user_id},
            ) as response:
                response.raise_for_status()
                if "text/event-stream" not in response.headers.get("Content-Type", ""):
                    raise ValueError(str(response.json().get("message") or response.json().get("msg") or "非 SSE 响应"))
                for line in response.iter_lines():
                    if not line.startswith(b"data: "):
                        continue
                    event = json.loads(line[6:])
                    body = event.get("data")
                    if event.get("code", 0) != 0:
                        last_error = str(event.get("message") or event.get("msg") or "应用返回错误")[:180]
                        break
                    if body is True:
                        completed = True
                        break
                    if not isinstance(body, dict) or body.get("is_step_prompt"):
                        continue
                    if first_token is None and body.get("answer"):
                        first_token = time.perf_counter() - started
                    if isinstance(body.get("reference"), dict) and body.get("answer"):
                        answer = body
    except (requests.RequestException, ValueError) as exc:
        last_error = f"{type(exc).__name__}: {exc}"[:180]

    result = {
        "id": question["id"], "conversation_id": conversation_id,
        "attempts": previous_attempts + 1, "latency_s": round(time.perf_counter() - started, 3),
        "first_token_s": round(first_token, 3) if first_token is not None else None,
    }
    if not completed or answer is None:
        return {**result, "status": "error", "error": last_error}

    reference = answer["reference"]
    chunks = reference.get("chunks") or []
    pages = reference.get("pages") or []
    foreign = set()
    for chunk in chunks:
        datasets = chunk.get("dataset_id") or []
        datasets = [datasets] if isinstance(datasets, str) else datasets
        foreign.update(dataset for dataset in datasets if dataset != source["kb_id"])
    if any((page.get("source") or {}).get("kb_id", source["kb_id"]) != source["kb_id"] for page in pages):
        foreign.add("foreign_page")
    used_urls = answer.get("images") or []
    pages_by_url = {page.get("url"): page for page in pages}
    used_pages = [pages_by_url[url]["page_no"] for url in used_urls if url in pages_by_url and pages_by_url[url].get("page_no")]
    return {
        **result, "status": "foreign_context" if foreign else "ok", "foreign_context": sorted(foreign),
        "response": answer["answer"], "retrieved_contexts": [item["content"] for item in chunks if item.get("content")],
        "text_page_numbers": [item.get("page_numbers") or [] for item in chunks],
        "candidate_page_numbers": [page["page_no"] for page in pages if page.get("page_no")],
        "page_numbers_used": used_pages, "images_used": used_urls, "cache_hit": bool(answer.get("cache_hit")),
        "vlm_fallback": bool(FALLBACK_NOTICE.search(answer["answer"])),
    }


def image_data_urls(paths, kb_id, cache):
    prefix = f"/media/pages/{kb_id}/"
    base = (ROOT / "data" / "page_images" / kb_id).resolve()
    data = []
    for url in paths:
        if not url.startswith(prefix):
            raise ValueError("评测仅接受目标知识库的本地页图路径")
        image = (base / url[len(prefix):]).resolve()
        if not image.is_relative_to(base):
            raise ValueError("页图路径不在目标目录内")
        if image not in cache:
            with Image.open(image) as page, io.BytesIO() as output:
                page = page.convert("RGB")
                page.thumbnail((1300, 1300), Image.Resampling.LANCZOS)
                page.save(output, "JPEG", quality=85)
                cache[image] = "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")
        data.append(cache[image])
    return data


def saved_candidate_pages(answers, source, run_id):
    """Recover candidate rank from the original response persisted by Django."""
    import django

    django.setup()
    from __001__rag.models import Conversation

    conversation_ids = [row["conversation_id"] for row in answers.values()
                        if row["status"] == "ok" and "candidate_page_numbers" not in row]
    records = Conversation.objects.filter(id__in=conversation_ids, tenant_id=source["tenant_id"],
                                          user_id=f"ragas-eval-{run_id[-8:]}")
    result = {}
    for conversation_id, payload in records.values_list("id", "reference"):
        history = json.loads(payload or "[]")
        if history:
            result[conversation_id] = [page["page_no"] for page in history[-1].get("pages", []) if page.get("page_no")]
    return result


def reference_fingerprint(question):
    content = json.dumps((question["reference"], question["reference_pages"]), ensure_ascii=False)
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


async def evaluate(out, settings, source, qa_workers, retry_failed, base_url, vision_judge, follow_answers,
                   initial_qa_workers, metric_workers):
    answers_path, scores_path = out / "answers.jsonl", out / "scores.verified.jsonl"
    answers, scores = read_events(answers_path), read_events(scores_path)
    score_limit = asyncio.Semaphore(metric_workers)
    vision_limit = asyncio.Semaphore(4)
    image_cache = {}
    run_id = out.name
    final_questions = out / "testset.with_sources.json"
    questions = json.loads(final_questions.read_text(encoding="utf-8"))
    if len(questions) != 100 or len({row["id"] for row in questions}) != 100:
        raise ValueError("需要 100 道带独立题号和参考答案的题目。")
    async def enrich(new_answers):
        recover = {key: row for key, row in new_answers.items() if row["status"] == "ok"}
        if not recover:
            return
        recovered_pages = await asyncio.to_thread(saved_candidate_pages, recover, source, run_id)
        for answer in recover.values():
            if answer["conversation_id"] in recovered_pages:
                answer["candidate_page_numbers"] = recovered_pages[answer["conversation_id"]]
            answer.setdefault("vlm_fallback", bool(FALLBACK_NOTICE.search(answer["response"])))

    await enrich(answers)
    loop = asyncio.get_running_loop()
    async with AsyncOpenAI(api_key=settings.DASHSCOPE_API_KEY, base_url=settings.DASHSCOPE_BASE_URL,
                           timeout=100, max_retries=2) as client:
        judge = llm_factory("qwen-plus", client=client, temperature=0, max_tokens=5200)
        vl_judge = llm_factory(vision_judge, client=client, temperature=0, max_tokens=1200)
        embeddings = embedding_factory("openai", "text-embedding-v4", client=client)
        evaluators = {
            "context_precision": ContextPrecisionWithReference(llm=judge),
            "context_recall": ContextRecall(llm=judge),
            "faithfulness": Faithfulness(llm=judge),
            "answer_relevancy": AnswerRelevancy(llm=judge, embeddings=embeddings),
            "factual_correctness": FactualCorrectness(llm=judge, mode="f1"),
            "multimodal_faithfulness": MultiModalFaithfulness(llm=vl_judge),
        }

        async def metric(name, arguments):
            async with (vision_limit if name == "multimodal_faithfulness" else score_limit):
                try:
                    value = float((await evaluators[name].ascore(**arguments)).value)
                    if math.isfinite(value):
                        return name, value, ""
                    return name, None, "nonfinite"
                except Exception as exc:
                    return name, None, type(exc).__name__

        async def score(question, answer):
            user_input, reference = question["user_input"], question["reference"]
            response, contexts = FALLBACK_NOTICE.sub("", answer["response"]), answer["retrieved_contexts"]
            query = {
                "context_precision": dict(user_input=user_input, reference=reference, retrieved_contexts=contexts),
                "context_recall": dict(user_input=user_input, reference=reference, retrieved_contexts=contexts),
                "faithfulness": dict(user_input=user_input, response=response, retrieved_contexts=contexts),
                "answer_relevancy": dict(user_input=user_input, response=response),
                "factual_correctness": dict(response=response, reference=reference),
            }
            saved = scores.get(question["id"], {}) if answer["attempts"] == scores.get(question["id"], {}).get("attempts") else {}
            values = dict(saved.get("scores", {}))
            errors = dict(saved.get("errors", {}))
            fingerprint = reference_fingerprint(question)
            if saved.get("reference_fingerprint") != fingerprint:
                for name in REFERENCE_METRICS:
                    values.pop(name, None)
            if not saved.get("response_notice_removed") and answer["vlm_fallback"]:
                for name in ("faithfulness", "answer_relevancy"):
                    values.pop(name, None)
            if answer["images_used"] and values.get("multimodal_faithfulness") is None:
                try:
                    images = image_data_urls(answer["images_used"], source["kb_id"], image_cache)
                    query["multimodal_faithfulness"] = dict(
                        response=response, retrieved_contexts=[*images, *("证据文本：" + text for text in contexts)],
                    )
                except (OSError, ValueError) as exc:
                    errors["multimodal_faithfulness"] = type(exc).__name__
            for name, value, error in await asyncio.gather(*(
                metric(name, arguments) for name, arguments in query.items() if values.get(name) is None
            )):
                values[name] = value
                if error:
                    errors[name] = error
                else:
                    errors.pop(name, None)
            gold = set(question["reference_pages"])
            presented = answer["page_numbers_used"]
            values["page_hit_at_3"] = float(bool(gold.intersection(presented[:3])))
            values["page_recall"] = len(gold.intersection(presented)) / len(gold)
            candidates = answer.get("candidate_page_numbers")
            if candidates is not None:
                values["retrieved_page_hit_at_3"] = float(bool(gold.intersection(candidates[:3])))
                values["retrieved_page_recall"] = len(gold.intersection(candidates)) / len(gold)
            return {"id": question["id"], "attempts": answer["attempts"], "reference_fingerprint": fingerprint,
                    "response_notice_removed": True, "scores": values, "errors": errors}

        with ThreadPoolExecutor(max_workers=qa_workers) as pool:
            async def process(question):
                key = question["id"]
                answer = answers.get(key)
                if answer is None or (retry_failed and answer["status"] != "ok"):
                    answer = await loop.run_in_executor(
                        pool, ask, question, source, base_url, run_id, answer["attempts"] if answer else 0,
                    )
                    answers[key] = answer
                    append_event(answers_path, answer)
                    if len(answers) % 5 == 0 or answer["status"] != "ok":
                        print(f"answers {len(answers)}/100  {key} {answer['status']}  {answer['latency_s']}s", flush=True)
                if answer["status"] == "ok":
                    saved = scores.get(key, {})
                    expected = set(METRICS) - (set() if answer["images_used"] else {"multimodal_faithfulness"})
                    if (saved.get("attempts") != answer["attempts"] or
                        saved.get("reference_fingerprint") != reference_fingerprint(question) or
                        any(saved.get("scores", {}).get(name) is None for name in expected)):
                        scored = await score(question, answer)
                        scores[key] = scored
                        append_event(scores_path, scored)
                        if len(scores) % 5 == 0:
                            print(f"scored with verified references {len(scores)}/100", flush=True)

            if follow_answers:
                # A running request job owns the HTTP workload. Follow its completed
                # records so each question contributes only one original response.
                pending = {question["id"]: question for question in questions}
                tasks = []
                deadline = time.monotonic() + 1800
                while pending and time.monotonic() < deadline:
                    missing = {key: row for key, row in read_events(answers_path).items() if key not in answers}
                    await enrich(missing)
                    answers.update(missing)
                    for key in pending.keys() & answers.keys():
                        tasks.append(asyncio.create_task(process(pending.pop(key))))
                    if pending:
                        await asyncio.sleep(4)
                await asyncio.gather(*tasks)
                if pending:
                    raise RuntimeError(f"线上答题作业仍缺少 {len(pending)} 条响应，已保存完成的评分。")
            else:
                await asyncio.gather(*(process(question) for question in questions))
    write_report(out, source, questions, answers, scores, qa_workers, vision_judge, initial_qa_workers)


def write_report(out, source, questions, answers, scores, workers, vision_judge, initial_workers):
    successful = [row for row in answers.values() if row["status"] == "ok"]
    metrics = {}
    for key in METRICS:
        values = [row["scores"].get(key) for row in scores.values() if row["id"] in answers
                  and answers[row["id"]]["status"] == "ok"
                  and answers[row["id"]]["attempts"] == row["attempts"]]
        values = [value for value in values if value is not None]
        metrics[key] = {"mean": statistics.mean(values) if values else None, "count": len(values)}
    durations = sorted(row["latency_s"] for row in successful)
    first_tokens = sorted(row["first_token_s"] for row in successful if row["first_token_s"] is not None)
    page_counts = [len(row["candidate_page_numbers"]) for row in successful if "candidate_page_numbers" in row]
    by_type = {name: sum(row["question_type"] == name for row in questions) for name in ("single_source", "cross_page")}
    answer_events = (out / "answers.jsonl").read_text(encoding="utf-8").splitlines()
    first_pass = [row for row in map(json.loads, answer_events) if row["attempts"] == 1]
    totals = {
        "question_count": len(questions), "answered": len(successful),
        "vision_answered": sum(bool(row["images_used"]) for row in successful),
        "vlm_fallback": sum(row.get("vlm_fallback", False) for row in successful),
        "cached": sum(row["cache_hit"] for row in successful),
        "foreign_context": sum(row["status"] == "foreign_context" for row in answers.values()),
        "failed_requests": sum(row["status"] == "error" for row in answers.values()),
        "http_attempts": sum(row["attempts"] for row in answers.values()),
        "first_pass_answered": sum(row["status"] == "ok" for row in first_pass),
        "first_pass_vision_answered": sum(bool(row.get("images_used")) for row in first_pass if row["status"] == "ok"),
        "latency_mean_s": round(statistics.mean(durations), 2) if durations else None,
        "latency_p95_s": durations[math.ceil(len(durations) * .95) - 1] if durations else None,
        "first_token_mean_s": round(statistics.mean(first_tokens), 2) if first_tokens else None,
        "first_token_p95_s": first_tokens[math.ceil(len(first_tokens) * .95) - 1] if first_tokens else None,
        "candidate_pages_mean": statistics.mean(page_counts) if page_counts else None,
        "question_types": by_type,
    }
    (out / "summary.verified.json").write_text(json.dumps({"totals": totals, "metrics": metrics}, ensure_ascii=False, indent=2), encoding="utf-8")
    with (out / "per-question.verified.csv").open("w", newline="", encoding="utf-8-sig") as file:
        columns = ["id", "question_type", "user_input", "reference", "reference_pages", "status", "response",
                   "latency_s", "first_token_s", "candidate_page_numbers", "page_numbers_used", "vlm_fallback",
                   "cache_hit", *METRICS, "error", "scoring_errors"]
        writer = csv.DictWriter(file, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for question in questions:
            key = question["id"]
            score = scores.get(key, {})
            writer.writerow({**question, **answers.get(key, {}), **score.get("scores", {}),
                             "scoring_errors": json.dumps(score.get("errors", {}), ensure_ascii=False)})
    score_lines = [
        f"| {label} | {format_score(metrics[key]['mean'])} | {metrics[key]['count']} |"
        for key, label in METRICS.items()
    ]
    sections = [
        "# 大模型知识库 RAGAS 评测", "",
        f"资料范围为《{source['filename']}》，共 {source['indexed_pages']} 张已索引页图和 {source['indexed_text_chunks']} 条文本切片。",
        f"题目使用 RAGAS 和结构化提示合成，参考答案附原 PDF 摘录。按最终参考证据，有 {by_type['single_source']} 道单页题和 {by_type['cross_page']} 道跨页题。同一知识点包含少量不同表述的题目。",
        f"逐题调用实际问答接口。首轮使用 {initial_workers} 个请求线程，首轮有效回答 {totals['first_pass_answered']} 道，使用页图 {totals['first_pass_vision_answered']} 道。"
        + (f"仅重试失败或证据超范围的题，重试使用 {workers} 个请求线程。" if totals['http_attempts'] > len(questions) else "")
        + "文本评委使用 `qwen-plus`，回答相关性的向量模型是 `text-embedding-v4`。",
        f"图文忠实度使用 `{vision_judge}`，评委读取模型实际收到的页图及文本证据。页图供评委打分时最长边缩到 1300 像素。", "",
        f"{len(questions)} 道题中 {totals['answered']} 道获得有效回答，{totals['vision_answered']} 道实际使用页图，{totals['vlm_fallback']} 道出现视觉降级。缓存命中 {totals['cached']} 道。请求失败 {totals['failed_requests']} 道，其他知识库证据 {totals['foreign_context']} 道。", "",
        "| 指标 | 均分 | 有效样本数 |", "| --- | ---: | ---: |", *score_lines, "",
        f"每题最后一次成功请求的平均耗时为 {totals['latency_mean_s']} 秒，P95 为 {totals['latency_p95_s']} 秒。首段正文平均 {totals['first_token_mean_s']} 秒，P95 为 {totals['first_token_p95_s']} 秒。", "",
        f"候选页图取自问答返回的引用顺序，平均每题 {totals['candidate_pages_mean']} 张。本库页图 Top N 为 {source['page_top_n']}，资料只有 {source['indexed_pages']} 页。前三命中率指前 3 张中至少有一张参考页的题目比例。",
        "图文证据忠实度只对实际使用页图的完整回答评分。未送入页图的请求在送入覆盖率中计 0，仍可参与文本指标。评分时去掉系统追加的视觉降级提示。",
        "分数来自同一份小型入门文档的合成题，可作为当前项目基线。题目及参考答案经过引用校验，适用范围是这份资料与本次运行的模型和检索配置。",
    ]
    (out / "report.verified.md").write_text("\n".join(sections) + "\n", encoding="utf-8")
    print(json.dumps({"totals": totals, "metrics": metrics}, ensure_ascii=False), flush=True)


def format_score(value):
    return f"{value:.4f}" if value is not None else "未取得有效分数"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--base-url", default="http://127.0.0.1:9380")
    parser.add_argument("--qa-workers", type=int, default=10)
    parser.add_argument("--initial-qa-workers", type=int)
    parser.add_argument("--metric-workers", type=int, default=10)
    parser.add_argument("--vision-judge", default="qwen3-vl-plus")
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--follow-answers", action="store_true")
    args = parser.parse_args()
    if args.qa_workers < 1 or args.metric_workers < 1:
        parser.error("请求和评分并发数至少为 1。")
    if args.follow_answers and args.retry_failed:
        parser.error("跟随作业期间不能重复发起线上请求。")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "__000__django.settings")
    from django.conf import settings

    source = json.loads((args.out / "source.json").read_text(encoding="utf-8"))
    with FileLock(args.out / ".verified.lock", timeout=1):
        asyncio.run(evaluate(args.out, settings, source, args.qa_workers, args.retry_failed, args.base_url,
                             args.vision_judge, args.follow_answers, args.initial_qa_workers or args.qa_workers,
                             args.metric_workers))
