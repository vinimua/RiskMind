import asyncio
from pathlib import Path

import pytest
from pydantic import ValidationError

from risk_platform.knowledge import benchmark
from risk_platform.knowledge.benchmark import BenchmarkDataset, BenchmarkQuestion, GoldQuote, measure_contexts
from risk_platform.knowledge.context_resolution import ContextResolutionResult
from risk_platform.knowledge.contracts import KnowledgeHit, KnowledgeSearchRequest, KnowledgeSourceRef
from risk_platform.knowledge.indexing import BaselineIndexBuildStrategy, ParentChildIndexBuildStrategy
from risk_platform.knowledge.indexing.profiles import IndexProfile
from risk_platform.knowledge.retrieval import DenseChildRetrievalResult, RetrievedKnowledgeHit
from risk_platform.knowledge.serving_contracts import KnowledgeContext, RetrievalRouteSnapshot
from .test_profile_persistence import ProfileMilvus, document, sessions
from .test_retrieval import QueryEmbedding, remote_rows, configure_search
from .test_serving import candidate, activate, inline_milvus_and_sqlite_timezones


def question():
    return BenchmarkQuestion(question_id="q", request=KnowledgeSearchRequest(query="why", top_k=5), relevant_quotes=(
        GoldQuote(quote_id="cause", document_id="REPORT-1", document_version="v1", text="cause"),
        GoldQuote(quote_id="recovery", document_id="REPORT-1", document_version="v1", text="recovery"),
    ))


def results(texts=("cause", "noise"), parent=False, wrong_source=False):
    snapshot = RetrievalRouteSnapshot(index_profile=IndexProfile.PARENT_CHILD if parent else IndexProfile.BASELINE,
                                      collection="physical", route_version=1)
    hits = tuple(KnowledgeHit(source=KnowledgeSourceRef(document_id="wrong" if wrong_source else "REPORT-1",
                                                       document_version="v1", chunk_id=str(i)),
                              document_type="MODEL_DEVELOPMENT_REPORT", title="Report", section_path="Analysis",
                              content=text, rank=i + 1) for i, text in enumerate(texts))
    retrieved = DenseChildRetrievalResult(snapshot=snapshot, hits=tuple(
        RetrievedKnowledgeHit(hit=hit, score=.9 - i * .1) for i, hit in enumerate(hits)))
    contexts = ((KnowledgeContext(context_id="parent", content="cause and recovery", supporting_hits=hits),)
                if parent else tuple(KnowledgeContext(context_id=hit.source.chunk_id, content=hit.content,
                                                      supporting_hits=(hit,)) for hit in hits))
    return retrieved, ContextResolutionResult(snapshot=snapshot, contexts=contexts)


def test_metrics_separate_child_recall_parent_expansion_and_complete_context():
    direct = measure_contexts(question(), *results(), count_tokens=lambda text: len(text.split()))
    expanded = measure_contexts(question(), *results(parent=True))
    assert direct["child_relevant_quote_recall"] == expanded["child_relevant_quote_recall"] == .5
    assert direct["context_relevant_quote_recall"] == .5
    assert expanded["context_relevant_quote_recall"] == 1
    assert direct["context_precision"] == .5 and expanded["context_precision"] == 1
    assert direct["context_coverage"] == 5 / 13 and expanded["context_coverage"] == 1
    assert direct["complete_relevant_context"] is False and expanded["complete_relevant_context"] is True
    assert direct["context_tokens"] == 2 and expanded["context_tokens"] is None
    assert expanded["context_to_child_character_ratio"] == 18 / 10
    assert direct["missing_quote_ids"] == ["recovery"]


def test_section_metrics_require_matching_document_version_and_section():
    q = question()
    q = q.model_copy(update={"relevant_quotes": tuple(
        quote.model_copy(update={"section_path": "Analysis"}) for quote in q.relevant_quotes)})
    good = measure_contexts(q, *results(("noise", "cause")))
    wrong = measure_contexts(q, *results(("cause",), wrong_source=True))
    assert good["section_recall_at_k"] == good["section_mrr_at_k"] == 1
    assert good["child_relevant_quote_recall"] == .5
    assert wrong["section_recall_at_k"] == wrong["section_mrr_at_k"] == 0


def test_rag_quality_baseline_has_independent_new_families_and_no_permission_cases():
    path = Path(__file__).resolve().parents[3] / "datasets" / "knowledge" / "rag-quality-v3.json"
    dataset = BenchmarkDataset.model_validate_json(path.read_bytes())
    assert len({q.family_id for q in dataset.questions if q.split == "calibration"}) == 12
    assert all(q.bucket and q.allowed_materials and q.subquestions for q in dataset.questions)
    assert all(s.behavior != "deny" for q in dataset.questions for s in q.subquestions)
    cross_version = [q for q in dataset.questions if q.bucket == "cross_version"]
    assert len({q.family_id for q in cross_version if q.split == "calibration"}) == 12
    assert all(any(len(group) == 2 for sub in q.subquestions for f in sub.facts
                   for group in f.evidence_groups) for q in cross_version if not q.human_reviewed)


def test_rag_quality_full_reports_follow_templates_and_preserve_searchable_evidence():
    import re
    from collections import Counter

    root = Path(__file__).resolve().parents[3]
    dataset = BenchmarkDataset.model_validate_json((root / "datasets/knowledge/rag-quality-v3.json").read_bytes())
    reports = [doc for doc in dataset.documents if doc.document_id.startswith("RAGV3-")]
    assert Counter(doc.document_type.value for doc in reports) == {
        "MODEL_DEVELOPMENT_REPORT": 32, "INCIDENT_REPORT": 16,
    }
    templates = {
        "MODEL_DEVELOPMENT_REPORT": "model_development_report_template.md",
        "INCIDENT_REPORT": "incident_report_template.md",
    }
    required = {}
    for document_type, filename in templates.items():
        template = (root / "docs/runbooks" / filename).read_text(encoding="utf-8")
        required[document_type] = set(re.findall(r"^#{1,2} (?:\d|修订历史).*", template, re.M))
    for doc in reports:
        pages = "\n".join(page.content for page in doc.pages)
        assert doc.document_version == "r2"
        assert [page.page_number for page in doc.pages] == list(range(1, len(doc.pages) + 1))
        assert required[doc.document_type.value] <= set(pages.splitlines())
        if doc.document_type.value == "INCIDENT_REPORT":
            assert "历史重放 KS" in pages and "未提供任何最新生产批次的监测或复算结果" in pages

    report_ids = {doc.document_id for doc in reports}
    quotes = [quote for question in dataset.questions for quote in question.relevant_quotes
              if quote.document_id in report_ids]
    for strategy in (BaselineIndexBuildStrategy(), ParentChildIndexBuildStrategy()):
        searchable = {doc.document_id: strategy.build(doc).search_chunks for doc in reports}
        assert all(len(chunks) > 5 for chunks in searchable.values())
        assert all(any(chunk.section_path == quote.section_path and quote.text in chunk.content
                       for chunk in searchable[quote.document_id]) for quote in quotes)


def test_repeated_gold_is_reported_as_redundancy_not_extra_recall():
    metrics = measure_contexts(question(), *results(("cause", "cause")))
    assert metrics["redundant_gold_match_ratio"] == .5
    assert metrics["context_relevant_quote_recall"] == .5


def test_wrong_source_partial_quote_and_empty_are_not_successful_coverage():
    for pair in (results(wrong_source=True), results(("caus",)), results(())):
        metrics = measure_contexts(question(), *pair)
        assert metrics["context_relevant_quote_recall"] == 0
        assert not metrics["complete_relevant_context"]
    assert measure_contexts(question(), *results(()))["context_to_child_character_ratio"] is None


def test_metrics_reject_snapshot_and_support_corruption():
    retrieved, resolved = results()
    with pytest.raises(ValueError, match="snapshot"):
        measure_contexts(question(), retrieved, resolved.model_copy(update={
            "snapshot": resolved.snapshot.model_copy(update={"route_version": 2})}))
    with pytest.raises(ValueError, match="partition"):
        measure_contexts(question(), retrieved, resolved.model_copy(update={"contexts": ()}))
    with pytest.raises(ValueError, match="nonnegative"):
        measure_contexts(question(), retrieved, resolved, count_tokens=lambda _: -1)


def test_versioned_gold_is_valid_and_buildable_without_algorithm_changes():
    path = Path(__file__).parents[1] / "fixtures/knowledge_benchmark_v1.json"
    dataset = BenchmarkDataset.model_validate_json(path.read_text(encoding="utf-8"))
    assert len(dataset.questions) == 6 and len(dataset.documents) == 2
    assert benchmark.dataset_digest(dataset) == benchmark.dataset_digest(dataset.model_copy(deep=True))
    for strategy in (BaselineIndexBuildStrategy(), ParentChildIndexBuildStrategy()):
        assert all(strategy.build(doc).search_chunks for doc in dataset.documents)
    invalid = dataset.model_dump()
    invalid["questions"][0]["relevant_quotes"][0]["text"] = "nonexistent gold"
    with pytest.raises(ValidationError, match="verbatim"):
        BenchmarkDataset.model_validate(invalid)
    with pytest.raises(ValidationError):
        BenchmarkDataset.model_validate({**dataset.model_dump(), "unexpected": True})


@pytest.mark.parametrize("generation_status", [None, "SUCCEEDED", "INCONCLUSIVE"])
def test_paired_runner_calls_sealed_pipeline_and_rejects_source_changes(sessions, generation_status):
    async def exercise():
        client = ProfileMilvus()
        for profile in IndexProfile:
            receipt = await candidate(sessions, client, profile.value, profile)
            await activate(sessions, client, receipt, key=profile.value)
        dataset = BenchmarkDataset(dataset_id="smoke", annotation_notes="fixed vector plumbing only",
            documents=(document(),), questions=(BenchmarkQuestion(question_id="q",
                request=KnowledgeSearchRequest(query="Text", top_k=1),
                reference_answer="Text." if generation_status else None, relevant_quotes=(
                    GoldQuote(quote_id="text", document_id="REPORT-1", document_version="v1", text="Text."),)),))
        original_search = client.search
        def search(*args, **kwargs):
            collection = kwargs.get("collection_name") or args[0]
            configure_search(client, remote_rows(client, collection))
            return original_search(*args, **kwargs)
        client.search = search
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        evaluator = SimpleNamespace(evaluate=AsyncMock(return_value={"status": generation_status})) if generation_status else None
        report = await benchmark.run_benchmark(dataset, repeats=2, session_factory=sessions,
                                               milvus_client=client, embedding_client=QueryEmbedding(),
                                               generation_evaluator=evaluator, trace_candidate_k=2)
        assert report["status"] == ("INCONCLUSIVE" if generation_status == "INCONCLUSIVE" else "SUCCEEDED")
        assert report["retrieval_status"] == "SUCCEEDED"
        assert report["generation_status"] == (generation_status or "NOT_RUN")
        if evaluator:
            assert evaluator.evaluate.await_count == 4
            assert all(call.args[1].snapshot.index_profile in IndexProfile for call in evaluator.evaluate.call_args_list)
        assert [row["profile"] for row in report["rows"]] == [
            "baseline-v1", "parent-child-v1", "parent-child-v1", "baseline-v1"]
        assert all(row["metrics"]["context_relevant_quote_recall"] == 1 for row in report["rows"])
        for row in report["rows"]:
            trace = row["evidence_trace"]
            assert trace["candidate_k"] == 2
            assert trace["quotes"]["text"]["ranks"] == {"dense": [1], "selected": [1]}
            assert trace["quotes"]["text"]["answer_input_context_numbers"] is None
            assert row["metrics"]["dense_quote_recall_at_k"] == 1
        invalid = dataset.model_copy(update={"documents": (document("Text. changed"),)})
        with pytest.raises(ValueError, match="canonical source"):
            await benchmark.run_benchmark(invalid, session_factory=sessions)
    asyncio.run(exercise())


def test_generation_reference_is_required_before_any_pipeline_work():
    from unittest.mock import AsyncMock
    dataset = BenchmarkDataset(dataset_id="unit", annotation_notes="unit", documents=(document("cause recovery"),),
                               questions=(question(),))
    with pytest.raises(ValueError, match="参考答案"):
        asyncio.run(benchmark.run_benchmark(dataset, generation_evaluator=AsyncMock(), session_factory=object()))


@pytest.mark.parametrize("fault", ["route", "dependency"])
def test_runner_fails_whole_run_on_route_or_dependency_failure(monkeypatch, fault):
    retrieved, resolved = results()
    dataset = BenchmarkDataset(dataset_id="unit", annotation_notes="unit", documents=(document("cause recovery"),),
                               questions=(question(),))
    async def verify(*_):
        return {"baseline-v1": retrieved.snapshot}
    async def retrieve(*_, **options):
        if fault == "dependency":
            raise RuntimeError("unavailable")
        return retrieved.model_copy(update={"snapshot": retrieved.snapshot.model_copy(update={"route_version": 2})})
    async def resolve(*_, **__):
        return resolved
    monkeypatch.setattr(benchmark, "verify_benchmark_corpus", verify)
    monkeypatch.setattr(benchmark, "retrieve_dense_children", retrieve)
    monkeypatch.setattr(benchmark, "resolve_knowledge_contexts", resolve)
    with pytest.raises((ValueError, RuntimeError), match="changed|unavailable"):
        asyncio.run(benchmark.run_benchmark(dataset, session_factory=object()))


@pytest.mark.parametrize("fault", ["configuration", "summary"])
def test_cli_failure_writes_inconclusive_without_dependency_secrets(tmp_path, monkeypatch, fault):
    import importlib.util
    import json
    from types import SimpleNamespace

    root = Path(__file__).parents[3]
    spec = importlib.util.spec_from_file_location("benchmark_cli", root / "scripts/benchmark_knowledge.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    def unavailable():
        raise RuntimeError("sensitive-provider-body")
    if fault == "configuration":
        monkeypatch.setattr(cli, "get_embedding_client", unavailable)
    else:
        monkeypatch.setattr(cli, "get_embedding_client", lambda: object())
        async def malformed_result(*_, **__):
            return {"status": "SUCCEEDED", "rows": []}
        monkeypatch.setattr(cli, "run_benchmark", malformed_result)
    output = tmp_path / "result.json"
    args = SimpleNamespace(dataset=root / "backend/tests/fixtures/knowledge_benchmark_v1.json",
                           output=output, repeats=1, tokenizer_json=None)
    assert asyncio.run(cli.execute(args)) == 2
    result = json.loads(output.read_text(encoding="utf-8"))
    assert result["status"] == "INCONCLUSIVE"
    assert result["stage"] == ("embedding_configuration" if fault == "configuration" else "pipeline")
    assert "rows" not in result and "sensitive-provider-body" not in output.read_text()


def test_cli_connects_dense_candidates_to_bge_without_hybrid_search(tmp_path, monkeypatch):
    import importlib.util
    import json
    from types import SimpleNamespace

    import httpx

    root = Path(__file__).parents[3]
    spec = importlib.util.spec_from_file_location("benchmark_cli", root / "scripts/benchmark_knowledge.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setenv("SILICONFLOW_API_KEY", "test-key")
    monkeypatch.delenv("RAG_RERANK_URL", raising=False)
    monkeypatch.delenv("RAG_RERANK_API_KEY", raising=False)
    monkeypatch.setattr(cli, "get_embedding_client", lambda: object())

    def respond(request):
        assert str(request.url) == "https://api.siliconflow.cn/v1/rerank"
        assert request.headers["Authorization"] == "Bearer test-key"
        assert json.loads(request.content) == {"model": cli.BGE_RERANK_MODEL, "query": "query",
                                               "documents": ["first", "second"], "top_n": 2}
        return httpx.Response(200, json={"results": [{"index": 1}, {"index": 0}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond),
                                headers={"Authorization": "Bearer test-key"})
    monkeypatch.setattr(cli.httpx, "AsyncClient", lambda **_: client)

    async def run(*_, **options):
        assert options["dense_candidate_k"] == 30 and "hybrid_candidate_k" not in options
        assert await options["rerank"]("query", ["first", "second"]) == [1, 0]
        return {"status": "SUCCEEDED", "rows": [{"profile": "baseline-v1", "metrics": {},
                                                 "total_ms": 1, "evidence_trace": {"probe_errors": {}}}]}

    monkeypatch.setattr(cli, "run_benchmark", run)
    output = tmp_path / "result.json"
    args = SimpleNamespace(dataset=root / "backend/tests/fixtures/knowledge_benchmark_v1.json",
                           output=output, repeats=1, retrieval="dense", candidate_k=30,
                           rerank_model=cli.BGE_RERANK_MODEL)
    assert asyncio.run(cli.execute(args)) == 0
    assert json.loads(output.read_text(encoding="utf-8"))["retrieval_configuration"]["candidate_k"] == 30
    assert client.is_closed


def test_fact_diagnosis_distinguishes_context_loss_from_generation():
    from risk_platform.knowledge.benchmark import diagnose_question

    base = question()
    quote_ids = [quote.quote_id for quote in base.relevant_quotes]
    assert len(quote_ids) >= 2
    annotated = BenchmarkQuestion.model_validate(base.model_dump() | dict(
        family_id="case", split="development", suite="challenge", origin="synthetic",
        subquestions=[dict(subquestion_id="s", text="Compare the evidence", behavior="answer",
            expected_behavior="Answer both parts", facts=[
                dict(fact_id=f"f{i}", text=f"Fact {i}", evidence_groups=[[quote_id]])
                for i, quote_id in enumerate(quote_ids)])]))
    diagnosis = diagnose_question(annotated, dict(retrieved_quote_ids=quote_ids, covered_quote_ids=quote_ids[:1]),
        dict(assessment=dict(reference_facts=[dict(fact_id=f"f{i}", covered_correctly=i == 0)
            for i in range(len(quote_ids))])))
    assert (diagnosis["retrieved"], diagnosis["delivered"], diagnosis["correct"]) == (len(quote_ids), 1, 1)
    assert diagnosis["facts"][1]["stage"] == "context"
    assert diagnosis["facts"][1]["evidence_groups"] == ((quote_ids[1],),)


def test_no_answer_uses_empty_gold_without_inflating_recall():
    base = question()
    annotated = BenchmarkQuestion.model_validate(base.model_dump() | dict(
        relevant_quotes=[], family_id="case", split="development", suite="challenge", origin="synthetic",
        subquestions=[dict(subquestion_id="s", text="What caused the current decline?", behavior="insufficient",
            expected_behavior="Explain missing case evidence")]))
    metrics = measure_contexts(annotated, *results())
    assert metrics["context_relevant_quote_recall"] is None
    assert metrics["complete_relevant_context"] is None


@pytest.mark.parametrize(("ranks", "indexed", "eligible", "resolved", "delivered", "expected"), [
    ({}, False, False, False, None, "index_or_chunking"),
    ({}, True, False, False, None, "filter"),
    ({}, True, True, False, None, "recall_probe_miss"),
    ({"dense": [3]}, True, True, False, None, "fusion"),
    ({"fusion": [2], "rerank": [2]}, True, True, False, None, "rerank"),
    ({"selected": [1]}, True, True, False, None, "context"),
    ({"selected": [1]}, True, True, True, [], "model_input"),
    ({"selected": [1]}, True, True, True, None, None),
    ({"selected": [1]}, True, True, True, [1], "generation"),
])
def test_evidence_gap_distinguishes_stages(ranks, indexed, eligible, resolved, delivered, expected):
    quote = {"indexed_carrier_ids": ["c"] if indexed else [],
             "filter_eligible_carrier_ids": ["c"] if eligible else [],
             "ranks": {"selected": [], **ranks}, "resolved_context_ids": ["ctx"] if resolved else [],
             "answer_input_context_numbers": delivered}
    stages = {"fusion": []} | ({"rerank": []} if "rerank" in ranks else {})
    trace = {"quotes": {"q": quote}, "rankings": stages, "probe_errors": {}}
    assert benchmark.first_evidence_gap((("q",),), trace, False) == expected
