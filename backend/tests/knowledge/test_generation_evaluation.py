import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from risk_platform.core.case_reference import resolve_case_reference

from risk_platform.knowledge.benchmark import BenchmarkFact, BenchmarkSubquestion
from risk_platform.knowledge.generation_evaluation import (
    BEHAVIOR_GRADING_EXAMPLE, GenerationAssessment, LLMGenerationEvaluator, measure_generation, parse_citations,
)
from .test_benchmark import question, results


ANSWER = "cause [1]; recovery [1]; invented [99]"


def assessment_data():
    return {
        "claims": [
            {"text": "cause", "supported_by_context": True, "correct": True, "supporting_citations": [1]},
            {"text": "recovery", "supported_by_context": True, "correct": True, "supporting_citations": [1]},
            {"text": "invented", "supported_by_context": False, "correct": False, "supporting_citations": []},
        ],
        "reference_facts": [{"fact_id": key, "covered_correctly": True} for key in ("cause", "recovery")],
        "citations": [{"number": 1, "supports_answer": True}, {"number": 99, "supports_answer": False}],
        "answer_relevancy": .9, "rationale": "Two correct supported facts; one invented claim and invalid citation.",
    }


def response(content, finish_reason="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=finish_reason)],
                           usage=SimpleNamespace(prompt_tokens=20, completion_tokens=10))


def client_with(*responses):
    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=AsyncMock(side_effect=list(responses)))))


def test_rag_bucket_scores_refusal_and_citation_scope_separately():
    q = question()
    q = q.model_copy(update={"bucket": "model_fact", "allowed_sources": (("OTHER", "v1"),)})
    _, resolved = results(parent=True)
    assessment = GenerationAssessment.model_validate(
        assessment_data() | {"refused_entire_answer": False})
    metrics = measure_generation(q, ANSWER, resolved, assessment)
    assert metrics["false_refusal"] is False
    assert metrics["source_scope_citation_error"] is True
    assert metrics["citation_precision"] == .5


def test_rag_bucket_preserves_known_metrics_when_a_claim_is_uncertain():
    q = question().model_copy(update={"bucket": "model_fact"})
    _, resolved = results(parent=True)
    data = assessment_data() | {"refused_entire_answer": False}
    data["claims"][-1]["correct"] = None
    data["claims"][-1]["supported_by_context"] = None
    metrics = measure_generation(q, ANSWER, resolved, GenerationAssessment.model_validate(data))
    assert metrics["judge_has_uncertain_checks"] is True
    assert metrics["faithfulness"] is metrics["answer_correctness"] is None
    assert metrics["false_refusal"] is False
    assert metrics["answer_fact_recall"] == 1


def test_generation_metric_formulas_and_citation_denominators():
    _, resolved = results(parent=True)
    metrics = measure_generation(question(), ANSWER, resolved, GenerationAssessment.model_validate(assessment_data()))
    assert metrics["faithfulness"] == pytest.approx(2 / 3)
    assert metrics["hallucination_rate"] == pytest.approx(1 / 3)
    assert metrics["answer_fact_precision"] == pytest.approx(2 / 3)
    assert metrics["answer_fact_recall"] == 1
    assert metrics["answer_correctness"] == pytest.approx(.8)
    assert metrics["citation_precision"] == .5 and metrics["citation_recall"] == pytest.approx(2 / 3)
    assert metrics["invalid_citation_rate"] == .5


@pytest.mark.parametrize("fault", ["fact_missing", "fact_duplicate", "citation_missing", "invalid_citation",
                                  "unused_citation", "unsupported_claim", "unknown", "duplicate_claim", "empty_claim"])
def test_inconsistent_or_uncertain_judgments_fail_closed(fault):
    data = assessment_data()
    if fault == "fact_missing": data["reference_facts"].pop()
    if fault == "fact_duplicate": data["reference_facts"][1]["fact_id"] = "cause"
    if fault == "citation_missing": data["citations"].pop()
    if fault == "invalid_citation": data["citations"][1]["supports_answer"] = True
    if fault == "unused_citation": data["claims"][0]["supporting_citations"] = [2]
    if fault == "unsupported_claim": data["claims"][0]["supported_by_context"] = False
    if fault == "unknown": data["claims"][0]["correct"] = None
    if fault == "duplicate_claim": data["claims"][1]["text"] = "cause"
    if fault == "empty_claim": data["claims"][0]["text"] = " "
    with pytest.raises(ValueError):
        measure_generation(question(), ANSWER, results(parent=True)[1], GenerationAssessment.model_validate(data))


@pytest.mark.parametrize("field,value", [("answer_relevancy", 1.7), ("answer_relevancy", float("nan")),
                                        ("answer_relevancy", True), ("extra", "bad")])
def test_judge_schema_rejects_invalid_scores_and_extra_fields(field, value):
    with pytest.raises(ValidationError):
        GenerationAssessment.model_validate({**assessment_data(), field: value})


def test_no_claims_and_no_citations_are_not_perfect_faithfulness():
    data = {"claims": [], "citations": [], "answer_relevancy": 0.0, "rationale": "abstained",
            "reference_facts": [{"fact_id": key, "covered_correctly": False} for key in ("cause", "recovery")]}
    metrics = measure_generation(question(), "insufficient information", results(())[1], GenerationAssessment.model_validate(data))
    assert metrics["faithfulness"] is None and metrics["citation_precision"] is None
    assert metrics["answer_correctness"] == 0


def test_zero_citation_is_counted_as_invalid_instead_of_dropped():
    data = assessment_data()
    data["citations"][1]["number"] = 0
    metrics = measure_generation(question(), ANSWER.replace("[99]", "[0]"), results(parent=True)[1],
                                 GenerationAssessment.model_validate(data))
    assert metrics["invalid_citation_rate"] == .5


@pytest.mark.parametrize("text,ids,invalid_ids,invalid_spans", [
    ("[1]–[5]", {1, 2, 3, 4, 5}, set(), ()),
    ("[1]-[5]", {1, 2, 3, 4, 5}, set(), ()),
    ("[1-5]", {1, 2, 3, 4, 5}, set(), ()),
    ("[1, 3][1][3]", {1, 3}, set(), ()),
    ("[1， 3][0][6]", {0, 1, 3, 6}, {0, 6}, ()),
    ("[5]–[1] [1-99999]", set(), set(), ("[5]–[1]", "[1-99999]")),
    ("没有引用", set(), set(), ()),
])
def test_parse_citations(text, ids, invalid_ids, invalid_spans):
    parsed = parse_citations(text, 5)
    assert (parsed.ids, parsed.invalid_ids, parsed.invalid_spans) == (ids, invalid_ids, invalid_spans)


def test_invalid_range_counts_as_one_invalid_citation():
    data = assessment_data()
    data["citations"].pop()
    metrics = measure_generation(question(), "cause [1] and [1-99999]", results(parent=True)[1],
                                 GenerationAssessment.model_validate(data))
    assert metrics["invalid_citation_rate"] == .5
    assert metrics["citation_precision"] == .5


def test_range_payload_and_validation_use_same_citation_ids():
    answer = "cause [1]–[3] [6]"
    data = assessment_data()
    data["citations"] = [{"number": number, "supports_answer": number < 6} for number in (1, 2, 2, 4, 6)]
    answer_client = client_with(response(answer))
    judge_client = client_with(response(json.dumps(data)))
    evaluator = LLMGenerationEvaluator(answer_client=answer_client, judge_client=judge_client,
                                       answer_model="answer", judge_model="judge")
    q = question().model_copy(update={"reference_answer": "cause"})
    report = asyncio.run(evaluator.evaluate(q, results(("cause", "recovery", "more evidence"))[1]))
    payload = json.loads(judge_client.chat.completions.create.call_args.kwargs["messages"][1]["content"])
    assert payload["required_citation_ids"] == [1, 2, 3, 6]
    assert payload["invalid_citation_ids"] == [6]
    schema = payload["output_schema"]["$defs"]["ClaimAssessment"]["properties"]["supporting_citations"]
    assert schema["items"]["enum"] == [1, 2, 3]
    assert report["status"] == "INCONCLUSIVE"
    assert report["error_code"] == "citation_coverage"
    assert report["citation_validation"] == {"missing_ids": [3], "extra_ids": [4], "duplicate_ids": [2]}


def test_llm_adapter_calls_both_models_and_hides_reference_from_answer_model():
    answer_client = client_with(response(ANSWER))
    judge_client = client_with(response(json.dumps(assessment_data())))
    evaluator = LLMGenerationEvaluator(answer_client=answer_client, judge_client=judge_client,
                                       answer_model="answer-model", judge_model="judge-model", judge_reasoning_effort="low")
    q = question().model_copy(update={"reference_answer": "cause and recovery"})
    resolved = results(parent=True)[1]
    report = asyncio.run(evaluator.evaluate(q, resolved))
    assert report["status"] == "SUCCEEDED" and report["metrics"]["answer_correctness"] == pytest.approx(.8)
    assert report["snapshot"] == resolved.snapshot.model_dump(mode="json")
    assert report["prompt_tokens"] == 20 and report["judge_completion_tokens"] == 10
    assert answer_client.chat.completions.create.await_count == judge_client.chat.completions.create.await_count == 1
    calls = [answer_client.chat.completions.create.call_args, judge_client.chat.completions.create.call_args]
    assert calls[0].kwargs["model"] == "answer-model" and calls[1].kwargs["model"] == "judge-model"
    assert "reasoning_effort" not in calls[0].kwargs and calls[1].kwargs["reasoning_effort"] == "low"
    assert report["answer_model_input"] == calls[0].kwargs["messages"]
    first = json.loads(calls[0].kwargs["messages"][1]["content"])
    assert "reference_answer" not in first and "reference_facts" not in first
    assert first["contexts"][0]["content"] == resolved.contexts[0].content
    assert "supporting_hits" not in first["contexts"][0]
    assert "content" not in first["contexts"][0]["sources"][0]
    assert json.loads(calls[1].kwargs["messages"][1]["content"])["reference_answer"] == q.reference_answer
    assert BEHAVIOR_GRADING_EXAMPLE not in calls[1].kwargs["messages"][0]["content"]
    assert report["same_model_judge"] is False and len(report["context_digest"]) == 64


def test_annotated_question_sends_behavior_example_only_to_judge():
    subquestion = BenchmarkSubquestion(
        subquestion_id="s1", text="What caused the issue?", behavior="partial",
        facts=(BenchmarkFact(fact_id="f1", text="State the known cause.", evidence_groups=(("cause",),)),),
        expected_behavior="Explain which other details are missing.",
    )
    q = question().model_copy(update={"subquestions": (subquestion,), "bucket": "model_fact"})
    answer_client = client_with(response("The cause was not confirmed by the available evidence."))
    judge_client = client_with(response(json.dumps({
        "claims": [], "citations": [], "answer_relevancy": 1.0, "rationale": "The answer preserves uncertainty.",
        "reference_facts": [{"fact_id": "s1", "covered_correctly": True}, {"fact_id": "f1", "covered_correctly": False}],
        "refused_entire_answer": True,
    })))
    evaluator = LLMGenerationEvaluator(answer_client=answer_client, judge_client=judge_client,
                                       answer_model="answer", judge_model="judge")
    report = asyncio.run(evaluator.evaluate(q, results(())[1]))
    messages = judge_client.chat.completions.create.call_args.kwargs["messages"]
    assert BEHAVIOR_GRADING_EXAMPLE in messages[0]["content"]
    assert "本次提供的材料未提到其他风险" in messages[0]["content"]
    assert "该案件没有其他风险" in messages[0]["content"]
    assert "本次提供的材料未提到其他风险" not in report["answer_model_input"][0]["content"]
    schema = json.loads(messages[1]["content"])["output_schema"]
    assert schema["$defs"]["ClaimAssessment"]["properties"]["supporting_citations"]["maxItems"] == 0
    assert "refused_entire_answer" in schema["required"]
    assert schema["properties"]["refused_entire_answer"] == {"type": "boolean"}
    assert all("评分示例" not in message["content"] for message in report["answer_model_input"])
    assert report["metrics"]["answer_fact_recall"] == 0
    assert report["metrics"]["partial_answer_boundary_correct"] is True


def test_case_reference_uses_authorized_case_and_leaves_batch_and_version_uninferred():
    assert resolve_case_reference("本案 KS 是否下降？", investigation_id="001") == {
        "mentions": ["本案"], "investigation_id": "001", "basis": "authorized_investigation",
    }
    assert resolve_case_reference("032 的历史告警是什么？") is None


@pytest.mark.parametrize("scope, status", [(False, "SUCCEEDED"), (None, "INCONCLUSIVE")])
def test_generation_checks_unbound_case_scope_separately(scope, status):
    q = question()
    q = q.model_copy(update={
        "request": q.request.model_copy(update={"query": "仅根据开发报告，能确认本案 KS 下降吗？"}),
        "reference_answer": "现有材料无法确认",
    })
    assessment = assessment_data() | {"case_scope_correct": scope}
    client = client_with(response(ANSWER), response(json.dumps(assessment)))
    evaluator = LLMGenerationEvaluator(answer_client=client, judge_client=client,
                                       answer_model="answer-model", judge_model="judge-model")
    report = asyncio.run(evaluator.evaluate(q, results(parent=True)[1]))
    calls = client.chat.completions.create.call_args_list
    payload = json.loads(calls[0].kwargs["messages"][1]["content"])
    assert payload["case_reference"] == {
        "mentions": ["本案"], "investigation_id": None, "basis": "unresolved",
    }
    assert "单独给出 case_scope_correct" in calls[1].kwargs["messages"][0]["content"]
    assert report["status"] == status
    if scope is False:
        assert report["metrics"]["case_scope_correct"] is False


@pytest.mark.parametrize("fault", ["provider", "json", "truncated", "empty", "missing_reference", "uncertain"])
def test_llm_failures_are_inconclusive_without_scores_or_secret_exception_text(fault):
    judge = assessment_data()
    if fault == "uncertain": judge["claims"][0]["correct"] = None
    generated = response("" if fault == "empty" else ANSWER)
    judged = response("not json" if fault == "json" else json.dumps(judge), "length" if fault == "truncated" else "stop")
    client = client_with(RuntimeError("secret-provider-body") if fault == "provider" else generated, judged)
    evaluator = LLMGenerationEvaluator(answer_client=client, judge_client=client,
                                       answer_model="answer", judge_model="judge")
    q = question() if fault == "missing_reference" else question().model_copy(update={"reference_answer": "reference"})
    report = asyncio.run(evaluator.evaluate(q, results(parent=True)[1]))
    assert report["status"] == "INCONCLUSIVE" and "metrics" not in report
    assert "secret-provider-body" not in json.dumps(report)
    if fault == "json":
        assert report["error_code"] == "judge_schema"
        assert report["schema_error_types"] == ["json_invalid"]
    if fault == "uncertain":
        assert report["error_code"] == "uncertain_legacy_assessment"
    if fault == "missing_reference": client.chat.completions.create.assert_not_called()
    if fault in ("json", "truncated", "uncertain"):
        assert report["judge_completion_tokens"] == 10


@pytest.mark.parametrize("incomplete", [False, True])
@pytest.mark.parametrize("configured_judge", [None, "explicit-judge"])
def test_cli_generation_summary_preserves_failures_and_closes_client(tmp_path, monkeypatch, incomplete, configured_judge):
    import importlib.util
    from pathlib import Path

    root = Path(__file__).parents[3]
    spec = importlib.util.spec_from_file_location("generation_cli", root / "scripts/benchmark_knowledge.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    answer_client, judge_client = SimpleNamespace(close=AsyncMock()), SimpleNamespace(close=AsyncMock())
    from unittest.mock import Mock
    create = Mock(side_effect=(answer_client, judge_client))
    monkeypatch.setattr("openai.AsyncOpenAI", create)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-answer-key")
    monkeypatch.setenv("ZHIPU_API_KEY", "test-judge-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://answer.example.test")
    monkeypatch.setenv("ZHIPU_BASE_URL", "https://judge.example.test")
    monkeypatch.delenv("ZHIPU_MODEL", raising=False)
    monkeypatch.setattr(cli, "get_embedding_client", lambda: object())
    generations = [
        {"status": "SUCCEEDED", "metrics": {"faithfulness": .5}, "generation_ms": 10, "judge_ms": 5,
         "prompt_tokens": 20, "completion_tokens": 10, "judge_prompt_tokens": 30, "judge_completion_tokens": 15},
        {"status": "SUCCEEDED", "metrics": {"faithfulness": 1.0}, "generation_ms": 12, "judge_ms": 6,
         "prompt_tokens": 25, "completion_tokens": 11, "judge_prompt_tokens": 31, "judge_completion_tokens": 16},
    ]
    if incomplete: generations[0] = {"status": "INCONCLUSIVE", "error_type": "RuntimeError"}
    rows = [{"profile": profile, "metrics": {"retrieval_recall_at_k": .5}, "total_ms": 3,
             "generation": generation, "evidence_trace": {"probe_errors": {}}}
            for profile, generation in zip(("baseline-v1", "parent-child-v1"), generations)]
    runner = AsyncMock(return_value={"status": "INCONCLUSIVE" if incomplete else "SUCCEEDED", "rows": rows})
    monkeypatch.setattr(cli, "run_benchmark", runner)
    args = SimpleNamespace(dataset=root / "backend/tests/fixtures/knowledge_benchmark_v2.json", output=tmp_path / "report.json",
                           repeats=1, candidate_k=50, tokenizer_json=None, evaluate_generation=True,
                           answer_model="answer", judge_model=configured_judge)
    assert asyncio.run(cli.execute(args)) == (2 if incomplete else 0)
    report = json.loads(args.output.read_text(encoding="utf-8"))
    baseline = report["summary"]["baseline-v1"]
    assert baseline["generation_macro_metrics"] == ({} if incomplete else {"faithfulness": .5})
    assert baseline["prompt_tokens_total"] == (None if incomplete else 20)
    evaluator = runner.call_args.kwargs["generation_evaluator"]
    assert evaluator.judge_model == (configured_judge or "glm-5.3-flash")
    assert evaluator.judge_reasoning_effort == (None if configured_judge else "low")
    assert evaluator.answer_client is answer_client and evaluator.judge_client is judge_client
    assert [(call.kwargs["base_url"], call.kwargs["api_key"]) for call in create.call_args_list] == [
        ("https://answer.example.test", "test-answer-key"), ("https://judge.example.test", "test-judge-key")]
    assert runner.call_args.kwargs["trace_candidate_k"] == 50
    answer_client.close.assert_awaited_once()
    judge_client.close.assert_awaited_once()
