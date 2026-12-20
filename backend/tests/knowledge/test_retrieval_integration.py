import asyncio
import os
from uuid import uuid4

import pytest
from alembic import command
from pymilvus import MilvusClient
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from risk_platform.knowledge import milvus
from risk_platform.knowledge.contracts import KnowledgeFilters, KnowledgeSearchRequest
from risk_platform.knowledge.indexing.profiles import IndexProfile
from risk_platform.knowledge.ingestion import rebuild_collection
from risk_platform.knowledge.retrieval import retrieve_dense_children
from risk_platform.knowledge.retrieval import ChildRetrievalIntegrityError, sparse_query
from risk_platform.knowledge.serving import validate_serving_collection
from .test_profile_migration import migration_config
from .test_profile_persistence import document, stage
from .test_retrieval import QueryEmbedding
from .test_serving import activate


pytestmark = pytest.mark.skipif(
    any(os.environ.get(name) != "1" for name in ("RUN_POSTGRES_INTEGRATION", "RUN_MILVUS_INTEGRATION")),
    reason="enable PostgreSQL and Milvus integration switches for real dense child retrieval",
)


class FixedEmbedding(QueryEmbedding):
    async def embed_texts(self, texts):
        return [self.vector for _ in texts]


def test_sparse_query_retains_unscoped_entities_and_embedded_identifiers():
    filters = KnowledgeFilters(document_id="REPORT-1", model_id="credit_v3", document_version="r2")
    assert sparse_query("credit_v3 v2.0 REPORT-1 的观察窗口？", filters, "报告 v2.0") == "的观察窗口？"
    assert sparse_query("REPORT-1 与 REPORT-10 的 sim_credit_v3 版本 v3.0", filters) == (
        "与 REPORT-10 的 sim_credit_v3 版本 v3.0"
    )
    assert sparse_query("REPORT-1", filters) == "REPORT-1"


async def exercise_hybrid(url):
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    client = await milvus.acall(MilvusClient, uri=os.environ["MILVUS_URI"])
    names = [f"riskmind_switch_{uuid4().hex}" for _ in range(2)]
    profile = IndexProfile.BASELINE
    issued = []

    class RecordingEmbedding(FixedEmbedding):
        async def embed_texts(self, texts):
            issued.extend(texts)
            return await super().embed_texts(texts)

    options = dict(index_profile=profile, session_factory=sessions, embedding_client=RecordingEmbedding(), milvus_client=client)

    async def plan(query, catalog):
        assert [doc["document_id"] for doc in catalog] == ["REPORT-1", "REPORT-2"]
        return {"routes": [{"source": 1, "query": "REPORT-1 观察窗口"},
                           {"source": 2, "query": "REPORT-2 实际核对措施"}]}

    async def rerank(query, texts):
        assert all(("REPORT-1" if "窗口" in query else "REPORT-2") in doc for doc in texts)
        return list(range(len(texts)))

    request = KnowledgeSearchRequest(query="对照观察窗口和实际核对措施", top_k=2, filters={"model_id": "credit_v3"})
    try:
        await stage(sessions, document("观察窗口为 35 天。"), profile)
        await stage(sessions, document("历史演练按业务日期重新归档。").model_copy(update={"document_id": "REPORT-2"}), profile)
        await stage(sessions, document("别的模型的私有报告。").model_copy(update={"document_id": "PRIVATE", "model_id": "private"}), profile)
        builds = []
        for name, hybrid in zip(names, (False, True), strict=True):
            issued.clear()
            await rebuild_collection(collection=name, hybrid=hybrid, **options)
            assert any(text.startswith("Analysis\n") for text in issued) is hybrid
            builds.append(await validate_serving_collection(collection=name, index_profile=profile,
                                                            session_factory=sessions, milvus_client=client))
        await activate(sessions, client, builds[0], key="old")
        await activate(sessions, client, builds[1], key="hybrid", expected=1)
        result = await retrieve_dense_children(request, **options, plan_search=plan, live_rerank=rerank)
        assert result.snapshot.collection == names[1] and result.snapshot.route_version == 2
        assert [row.hit.source.document_id for row in result.hits] == ["REPORT-1", "REPORT-2"]

        async def outside_catalog(*_):
            return {"routes": [{"source": 3, "query": "私有报告"}]}

        with pytest.raises(ChildRetrievalIntegrityError, match="invalid or duplicate sources"):
            await retrieve_dense_children(request, **options, plan_search=outside_catalog, live_rerank=rerank)
        await activate(sessions, client, builds[0], key="rollback", expected=2)

        async def must_not_call(*_):
            pytest.fail("the rolled-back dense route should not use the model")

        rolled_back = await retrieve_dense_children(request, **options, plan_search=must_not_call, live_rerank=must_not_call)
        assert rolled_back.snapshot.collection == names[0] and rolled_back.snapshot.route_version == 3
    finally:
        def cleanup():
            for name in names:
                if client.has_collection(name):
                    client.drop_collection(name)
            client.close()
        await milvus.acall(cleanup)
        await engine.dispose()


async def exercise(url):
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    client = await milvus.acall(lambda: MilvusClient(uri=os.environ["MILVUS_URI"]))
    collections = []
    try:
        for profile in IndexProfile:
            name = f"riskmind_child_retrieval_{uuid4().hex}"
            collections.append(name)
            await stage(sessions, document("Authoritative child text."), profile)
            await rebuild_collection(collection=name, index_profile=profile, session_factory=sessions,
                                     embedding_client=FixedEmbedding(), milvus_client=client)
            acceptance = await validate_serving_collection(collection=name, index_profile=profile,
                                                           session_factory=sessions, milvus_client=client)
            await activate(sessions, client, acceptance, key=f"activate-{profile.value}")
            # New authoritative data must not enter an already serving snapshot.
            await stage(sessions, document("Newly staged source", version="v2"), profile)
            result = await retrieve_dense_children(KnowledgeSearchRequest(
                query="Find child text", top_k=3, filters=KnowledgeFilters(document_version="v1")),
                index_profile=profile, session_factory=sessions, embedding_client=FixedEmbedding(), milvus_client=client)
            assert result.snapshot.collection == name and result.snapshot.index_profile == profile
            assert result.snapshot.route_version == 1
            assert len(result.hits) == 1
            assert result.hits[0].hit.content == "Authoritative child text."
            assert result.hits[0].hit.source.document_version == "v1"
            assert result.hits[0].score == pytest.approx(1.0, abs=1e-5)
            trace = {}
            fused = await retrieve_dense_children(KnowledgeSearchRequest(
                query="Authoritative child", top_k=1, filters=KnowledgeFilters(document_version="v1")),
                index_profile=profile, session_factory=sessions, embedding_client=FixedEmbedding(),
                milvus_client=client, hybrid_candidate_k=5, benchmark_trace=trace)
            assert fused.snapshot == result.snapshot
            assert fused.hits[0].hit == result.hits[0].hit
            assert trace["fusion"] == fused.hits and "probe_errors" not in trace
            for ranking in ("dense", "bm25"):
                assert [hit["chunk_id"] for hit in trace[ranking]] == [fused.hits[0].hit.source.chunk_id]
            empty = await retrieve_dense_children(KnowledgeSearchRequest(
                query="query", top_k=3, filters=KnowledgeFilters(document_id="missing-document")),
                index_profile=profile, session_factory=sessions, embedding_client=FixedEmbedding(), milvus_client=client)
            assert empty.hits == ()
    finally:
        def cleanup():
            for collection in collections:
                if client.has_collection(collection):
                    client.drop_collection(collection)
            client.close()
        await milvus.acall(cleanup)
        await engine.dispose()


@pytest.mark.parametrize("scenario", [exercise, exercise_hybrid], ids=["dense", "hybrid-cutover-rollback"])
def test_real_retrieval_uses_verified_route(monkeypatch, scenario):
    schema = f"test_retrieval_{uuid4().hex}"
    root = create_engine(os.environ["RISK_DATABASE_URL"])
    url = make_url(os.environ["RISK_DATABASE_URL"]).update_query_dict({"options": f"-csearch_path={schema}"})
    try:
        with root.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        monkeypatch.setenv("RISK_DATABASE_URL", url.render_as_string(hide_password=False))
        command.upgrade(migration_config(), "head")
        if hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        asyncio.run(scenario(url))
    finally:
        with root.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        root.dispose()
