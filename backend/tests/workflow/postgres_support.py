"""PostgreSQL 隔离 schema fixture；不依赖业务测试模块。"""
import asyncio
import os
from pathlib import Path
from uuid import uuid4
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
pytestmark = pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要显式启用隔离 PostgreSQL 测试")

def config():
    backend = Path(__file__).resolve().parents[2]
    result = Config(str(backend / "alembic.ini"))
    result.set_main_option("script_location", str(backend / "alembic"))
    result.set_main_option("path_separator", "os")
    return result


@pytest.fixture
def database(monkeypatch):
    schema = "test_ledger_" + uuid4().hex
    url = make_url(os.environ["RISK_DATABASE_URL"])
    admin = create_engine(url)
    isolated = url.update_query_dict({"options": f"-csearch_path={schema}"})
    try:
        with admin.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        monkeypatch.setenv("RISK_DATABASE_URL", isolated.render_as_string(hide_password=False))
        command.upgrade(config(), "20261025_0003")
        engine = create_engine(isolated)
        try:
            with engine.begin() as connection:
                connection.execute(text("""INSERT INTO knowledge_chunks
                    (chunk_id,index_profile,document_id,document_version,document_type,title,section_path,content,source_uri,ingestion_status)
                    VALUES ('legacy','baseline-v1','D','v1','INCIDENT_REPORT','Legacy','','unchanged','knowledge://legacy','PENDING')"""))
            command.upgrade(config(), "head")
            with engine.connect() as connection:
                assert connection.execute(text("SELECT chunk_id,content,ingestion_status FROM knowledge_chunks")).one() == (
                    "legacy", "unchanged", "PENDING")
        finally:
            engine.dispose()
        if hasattr(asyncio, "WindowsSelectorEventLoopPolicy"):
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        yield isolated
    finally:
        # schema is constructed only from a fixed prefix and UUID, never user input.
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        admin.dispose()


def run(database, body):
    async def scenario():
        engine = create_async_engine(database)
        try:
            await body(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()
    asyncio.run(scenario())

