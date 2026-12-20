"""Immutable imports and reads of precomputed metric snapshots."""
import argparse
import asyncio
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from risk_platform.execution.metrics import DefinitionPage, MetricPage, MetricsServiceError
from risk_platform.workflow.persistence.contracts import canonical_json


class MetricImport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    batch_id: str = Field(min_length=1, max_length=128)
    source: str = Field(min_length=1, max_length=500)
    pages: tuple[MetricPage, ...] = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def validate_pages(self):
        requests = set()
        for page in self.pages:
            if (page.result_set_version != self.batch_id or page.request.cursor is not None
                    or page.next_cursor is not None or page.status != "AVAILABLE"):
                raise ValueError("Import requires full available snapshots with the batch ID as their version")
            if page.request in requests:
                raise ValueError("Duplicate metric request within batch")
            requests.add(page.request)
        if len({page.data_kind for page in self.pages}) != 1:
            raise ValueError("A batch must contain a single data kind")
        return self


async def import_metrics(sessions, batch: MetricImport):
    payload = canonical_json(batch)
    async with sessions.begin() as session:
        await session.execute(text("""INSERT INTO metric_snapshot_imports(batch_id,payload)
            VALUES (:id,:payload) ON CONFLICT (batch_id) DO NOTHING"""), dict(id=batch.batch_id, payload=payload))
        stored = await session.scalar(text("SELECT payload FROM metric_snapshot_imports WHERE batch_id=:id"),
                                      dict(id=batch.batch_id))
        if stored != payload:
            raise ValueError("Batch ID already identifies different data")


class PostgresMetricsClient:
    def __init__(self, sessions, model_id, *, data_kind):
        self.sessions = sessions
        self.model_id = model_id
        self.data_kind = data_kind

    async def call(self, name, request):
        if request.model_id != self.model_id:
            raise MetricsServiceError("METRICS_ACCESS_DENIED")
        if request.cursor is not None:
            raise MetricsServiceError("METRICS_INVALID_REQUEST")
        base = """SELECT page FROM metric_snapshot_imports i
            CROSS JOIN LATERAL jsonb_array_elements(i.payload::jsonb->'pages') AS entry(page)
            WHERE page->'request'->>'model_id'=:model AND page->>'data_kind'=:kind
            AND (CAST(:metric AS text) IS NULL OR page->'request'->>'metric'=:metric)"""
        params = dict(model=self.model_id, kind=self.data_kind, metric=request.metric)
        if name == "query_model_metrics":
            async with self.sessions() as session:
                page = await session.scalar(text(base + """
                    AND page->'request'=CAST(:request AS jsonb)
                    ORDER BY i.imported_at DESC, i.batch_id DESC LIMIT 1"""),
                    params | {"request": request.model_dump_json()})
            return MetricPage.model_validate(page) if page is not None else MetricPage(
                request=request, data_kind=self.data_kind, status="NO_DATA", result_set_version="no-data", items=())
        if name != "list_metric_definitions":
            raise MetricsServiceError("METRICS_INVALID_REQUEST")
        async with self.sessions() as session:
            rows = await session.scalars(text(base.replace("SELECT page", "SELECT DISTINCT page->'request'")), params)
            from risk_platform.execution.metrics import MetricQuery
            queries = [MetricQuery.model_validate(row) for row in rows]
        definitions = {}
        for query in queries:
            key = (query.metric, query.definition_version)
            groups, windows = definitions.setdefault(key, (set(), set()))
            groups.add(query.group_by)
            windows.add((query.start_date, query.end_date))
        return DefinitionPage(model_id=self.model_id, data_kind=self.data_kind, items=[
            dict(model_id=self.model_id, metric=metric, version=version, description=metric,
                 groups=sorted(groups), windows=sorted(windows))
            for (metric, version), (groups, windows) in sorted(definitions.items())
        ])


def main():
    from risk_platform.db.database import dispose_engine, get_session_factory

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("batch", type=Path)
    options = parser.parse_args()
    batch = MetricImport.model_validate_json(options.batch.read_bytes())

    async def run():
        try:
            await import_metrics(get_session_factory(), batch)
        finally:
            await dispose_engine()

    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(run())
    print(f"Stored {batch.batch_id} ({len(batch.pages)} snapshots)")


if __name__ == "__main__":
    main()
