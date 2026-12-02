"""实际返回用量的汇总边界；不将估算或缺失数据当成供应商报告。"""
import asyncio
import json
from types import SimpleNamespace
from langchain_core.messages import AIMessage
from risk_platform.core.observability import (
    observation, capture_model_usage, record_usage, record_langchain_usage, summarize_model_usage,
)


def test_parallel_and_thread_usage_cache_and_missing(tmp_path, monkeypatch):
    path = tmp_path / "usage.jsonl"
    monkeypatch.setenv("RISK_MODEL_USAGE_PATH", str(path))
    async def request(task_id):
        with observation("child", model="M", metadata=dict(agent_id="A", plan_id="P", task_id=task_id)):
            record_langchain_usage(AIMessage(content="private", usage_metadata={"input_tokens":10,
                "output_tokens":3,"total_tokens":13,"input_token_details":{"cache_read":4}}))
    def sync_request():
        with observation("plan", model="M"):
            record_usage(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=5, completion_tokens=2, total_tokens=7)))
    async def scenario():
        with capture_model_usage() as records:
            await asyncio.gather(request("T1"), request("T2"), asyncio.to_thread(sync_request))
            with observation("missing", model="M"):
                record_langchain_usage(AIMessage(content="private"))
            try:
                with observation("timeout", model="M", request=True):
                    raise TimeoutError("private")
            except TimeoutError:
                pass
        return records
    records = asyncio.run(scenario())
    report = summarize_model_usage(records)
    assert report["calls"] == 5 and report["reported_total_tokens"] == 33
    assert report["calls_missing_total"] == 2
    child = next(g for g in report["groups"] if g["stage"] == "child")
    assert child["reported_tokens"]["cache_read"] == 8
    assert child["reported_tokens"]["input"] == 20
    saved = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(saved) == 5 and "private" not in path.read_text(encoding="utf-8")
    assert {(r["agent_id"], r["plan_id"], r["task_id"]) for r in saved if r["stage"] == "child"} == {
        ("A", "P", "T1"), ("A", "P", "T2")}
    assert all("task_id" not in r for r in saved if r["stage"] != "child")


def test_preflight_failure_is_not_a_model_request():
    with capture_model_usage() as records:
        try:
            with observation("planning", model="M"):
                raise ValueError("输入预算超限，尚未请求模型")
        except ValueError:
            pass
    assert records == []
