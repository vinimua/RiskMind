"""离线知识评测入口；失败输出不确定，不包含供应商异常正文。"""
import argparse
import asyncio
import json
import os
from pathlib import Path
from statistics import mean
import openai
from risk_platform.knowledge.benchmark import BenchmarkDataset, run_benchmark
from risk_platform.knowledge.embeddings import get_embedding_client
from risk_platform.knowledge.generation_evaluation import LLMGenerationEvaluator


async def execute(args):
    stage, client = "embedding_configuration", None
    try:
        embedding = get_embedding_client()
        dataset = BenchmarkDataset.model_validate_json(args.dataset.read_text(encoding="utf-8"))
        evaluator = None
        if getattr(args, "evaluate_generation", False):
            client = openai.AsyncOpenAI(api_key=os.environ["RAG_EVAL_API_KEY"], max_retries=0)
            evaluator = LLMGenerationEvaluator(client=client, answer_model=args.answer_model, judge_model=args.judge_model)
        stage = "pipeline"
        report = await run_benchmark(dataset, repeats=args.repeats, embedding_client=embedding, generation_evaluator=evaluator)
        if not report["rows"]:
            raise ValueError("评测没有返回行")
        summary = {}
        for profile in {row["profile"] for row in report["rows"]}:
            rows = [r for r in report["rows"] if r["profile"] == profile]
            value = {"macro_metrics": {key: mean(r["metrics"][key] for r in rows) for key in rows[0]["metrics"]},
                "total_ms_mean": mean(r["total_ms"] for r in rows)}
            if evaluator:
                generations = [r["generation"] for r in rows]
                complete = all(g["status"] == "SUCCEEDED" for g in generations)
                value["generation_macro_metrics"] = {key: mean(g["metrics"][key] for g in generations)
                    for key in generations[0]["metrics"]} if complete else {}
                for key in ("prompt_tokens", "completion_tokens", "judge_prompt_tokens", "judge_completion_tokens"):
                    value[key+"_total"] = sum(g[key] for g in generations) if complete and all(g.get(key) is not None for g in generations) else None
            summary[profile] = value
        report["summary"] = summary
    except Exception as error:
        report = dict(status="INCONCLUSIVE", stage=stage, error_type=type(error).__name__)
    finally:
        if client:
            await client.close()
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if report["status"] == "SUCCEEDED" else 2


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--evaluate-generation", action="store_true")
    parser.add_argument("--answer-model")
    parser.add_argument("--judge-model")
    args = parser.parse_args()
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        return runner.run(execute(args))


if __name__ == "__main__":
    raise SystemExit(main())
