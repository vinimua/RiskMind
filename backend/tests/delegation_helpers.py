"""测试中复用已组合的服务，生产代码只接受阶段依赖工厂。"""
from contextlib import asynccontextmanager
from risk_platform.conversations.delegation import process as process_work


async def process(app, identity, **options):
    @asynccontextmanager
    async def services_for(phase):
        yield app
    return await process_work(app.sessions, identity, services_for=services_for, **options)
