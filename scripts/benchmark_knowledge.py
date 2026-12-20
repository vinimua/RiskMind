"""离线知识评测入口；失败输出不确定，不包含供应商异常正文。"""
import argparse
import asyncio
import json
import os
from collections import Counter
from pathlib import Path
from statistics import mean
import httpx
import openai
from risk_platform.core.llm import DEFAULT_BASE_URL as DEEPSEEK_BASE_URL
from risk_platform.knowledge.benchmark import BenchmarkDataset, run_benchmark
from risk_platform.knowledge.embeddings import DEFAULT_SILICONFLOW_BASE_URL, get_embedding_client
from risk_platform.knowledge.generation_evaluation import LLMGenerationEvaluator

ZHIPU_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
DEFAULT_JUDGE_MODEL = "glm-5.3-flash"
BGE_RERANK_MODEL = "BAAI/bge-reranker-v2-m3"


def macro_metrics(records):
    result = {}
    for key in sorted({key for record in records for key in record}):
        values = [record.get(key) for record in records]
        if all(value is None or type(value) in (bool, int, float) for value in values):
            applicable = [value for value in values if value is not None]
            result[key] = mean(applicable) if applicable else None
    return result


async def execute(args):
    stage = "embedding_configuration"
    answer_client = judge_client = rerank_client = None
    try:
        embedding = get_embedding_client()
        dataset = BenchmarkDataset.model_validate_json(args.dataset.read_text(encoding="utf-8"))
        split = getattr(args, "split", None)
        if any(question.split is not None for question in dataset.questions):
            if split is None:
                raise ValueError("Annotated datasets require an explicit evaluation split")
            questions = tuple(question for question in dataset.questions if question.split == split)
            if not questions:
                raise ValueError("Evaluation split contains no questions")
            dataset = dataset.model_copy(update={"questions": questions})
        evaluator = None
        if getattr(args, "evaluate_generation", False):
            stage = "generation_configuration"
            answer_client = openai.AsyncOpenAI(api_key=os.environ["DEEPSEEK_API_KEY"],
                base_url=os.environ.get("DEEPSEEK_BASE_URL") or DEEPSEEK_BASE_URL, timeout=120, max_retries=0)
            judge_client = openai.AsyncOpenAI(api_key=os.environ["ZHIPU_API_KEY"],
                base_url=os.environ.get("ZHIPU_BASE_URL") or ZHIPU_BASE_URL, timeout=120, max_retries=0)
            judge_model = args.judge_model or os.environ.get("ZHIPU_MODEL") or DEFAULT_JUDGE_MODEL
            evaluator = LLMGenerationEvaluator(answer_client=answer_client, judge_client=judge_client,
                                               answer_model=args.answer_model or os.environ.get("DEEPSEEK_MODEL", ""),
                                               judge_model=judge_model,
                                               judge_reasoning_effort="low" if judge_model == DEFAULT_JUDGE_MODEL else None)
        retrieval = getattr(args, "retrieval", "dense")
        rerank_model = getattr(args, "rerank_model", None)
        options = {}
        if retrieval == "rrf":
            options["hybrid_candidate_k"] = args.candidate_k
        if rerank_model:
            stage = "reranker_configuration"
            endpoint = os.environ.get("RAG_RERANK_URL")
            if endpoint:
                api_key = os.environ["RAG_RERANK_API_KEY"]
            elif rerank_model == BGE_RERANK_MODEL:
                endpoint = f"{DEFAULT_SILICONFLOW_BASE_URL}/rerank"
                api_key = os.environ.get("RAG_RERANK_API_KEY") or os.environ["SILICONFLOW_API_KEY"]
            else:
                raise ValueError("custom reranker requires RAG_RERANK_URL and RAG_RERANK_API_KEY")
            rerank_client = httpx.AsyncClient(timeout=30, headers={
                "Authorization": "Bearer " + api_key,
            })

            async def rerank(query, documents):
                response = await rerank_client.post(endpoint, json={
                    "model": rerank_model, "query": query, "documents": documents,
                    "top_n": len(documents),
                })
                response.raise_for_status()
                return [result["index"] for result in response.json()["results"]]

            options["rerank"] = rerank
            if retrieval == "dense":
                options["dense_candidate_k"] = args.candidate_k
        stage = "pipeline"
        report = await run_benchmark(dataset, repeats=args.repeats, embedding_client=embedding,
                                     generation_evaluator=evaluator, trace_candidate_k=args.candidate_k, **options)
        report["retrieval_configuration"] = {
            "strategy": retrieval,
            "candidate_k": options.get("hybrid_candidate_k", options.get("dense_candidate_k")),
            "diagnostic_minimum_dense_probe_k": args.candidate_k,
            "rrf_k": 60 if retrieval == "rrf" else None,
            "rerank_model": rerank_model,
        }
        if not report["rows"]:
            raise ValueError("评测没有返回行")
        summary = {}
        for profile in {row["profile"] for row in report["rows"]}:
            rows = [r for r in report["rows"] if r["profile"] == profile]
            value = {"macro_metrics": macro_metrics([r["metrics"] for r in rows]),
                "total_ms_mean": mean(r["total_ms"] for r in rows),
                "evidence_gap_counts": dict(Counter(
                    fact["stage"] for row in rows for fact in row.get("diagnosis", {}).get("facts", ())
                    if fact["stage"] is not None)),
                "candidate_probe_errors": dict(Counter(
                    stage for row in rows for stage in row["evidence_trace"]["probe_errors"])),
            }
            if evaluator:
                generations = [r["generation"] for r in rows]
                complete = all(g["status"] == "SUCCEEDED" for g in generations)
                value["generation_macro_metrics"] = macro_metrics([g["metrics"] for g in generations if g["status"] == "SUCCEEDED"])
                for key in ("prompt_tokens", "completion_tokens", "judge_prompt_tokens", "judge_completion_tokens"):
                    value[key+"_total"] = sum(g[key] for g in generations) if complete and all(g.get(key) is not None for g in generations) else None
            summary[profile] = value
        report["summary"] = summary
        buckets = {}
        for profile in summary:
            for bucket in sorted({q.bucket for q in dataset.questions if q.bucket is not None}):
                ids = {q.question_id: q.family_id for q in dataset.questions if q.bucket == bucket}
                group = [row for row in report["rows"]
                         if row["profile"] == profile and row["question_id"] in ids]
                if not group:
                    continue
                per_family = {}
                for row in group:
                    generation = row.get("generation", {})
                    metrics = {**row["metrics"], **generation.get("metrics", {})}
                    per_family.setdefault(ids[row["question_id"]], []).append(metrics)
                buckets.setdefault(profile, {})[bucket] = {
                    "questions": len(ids), "families": len(per_family),
                    "generation_scored": sum(r.get("generation", {}).get("status") == "SUCCEEDED" for r in group),
                    "generation_partially_scored": sum(r.get("generation", {}).get("status") == "PARTIAL" for r in group),
                    "generation_attempts": sum("generation" in r for r in group),
                    "family_macro_metrics": macro_metrics([macro_metrics(r) for r in per_family.values()]),
                }
        if buckets:
            report["by_bucket"] = buckets
    except Exception as error:
        report = dict(status="INCONCLUSIVE", stage=stage, error_type=type(error).__name__)
    finally:
        if answer_client:
            await answer_client.close()
        if judge_client:
            await judge_client.close()
        if rerank_client:
            await rerank_client.aclose()
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["status"] == "SUCCEEDED" else 2


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--split", choices=("development", "calibration", "release"))
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--retrieval", choices=("dense", "rrf"), default="dense")
    parser.add_argument("--candidate-k", type=int, default=50, help="每路混合召回的候选数，也是纯向量诊断探查的最小候选数")
    parser.add_argument("--rerank-model", help="对经 PG 校验的候选精排，例如 BAAI/bge-reranker-v2-m3")
    parser.add_argument("--evaluate-generation", action="store_true")
    parser.add_argument("--answer-model")
    parser.add_argument("--judge-model")
    args = parser.parse_args()
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        return runner.run(execute(args))


if __name__ == "__main__":
    raise SystemExit(main())
