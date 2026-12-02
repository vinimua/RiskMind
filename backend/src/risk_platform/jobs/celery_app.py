"""队列只传委派 ID；数据库扫描补偿丢失投递，案件状态仍由 LangGraph 管理。"""

import os

from celery import Celery

broker_url = os.environ.get("RISK_REDIS_URL", "redis://localhost:6379/0")
celery_app = Celery("risk_platform", broker=broker_url, backend=broker_url)
celery_app.conf.update(task_serializer="json", accept_content=["json"], result_serializer="json",
    task_ignore_result=True, worker_prefetch_multiplier=1,
    beat_schedule={"recover-chat-delegations": {"task":"riskmind.scan_delegations", "schedule":5.0}})


@celery_app.task(name="riskmind.process_delegation", acks_late=True, reject_on_worker_lost=True)
def process_delegation(delegation_id):
    # Celery 收到 ID 后，如何准备依赖并进入后台处理
    import asyncio
    from functools import partial
    from risk_platform.bootstrap import RuntimeSettings, compose_services
    from risk_platform.web_identity import WebIdentity
    from risk_platform.conversations.delegation import process
    async def run():
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
        from risk_platform.db.database import get_database_url
        url = get_database_url()
        engine = create_async_engine(url)
        policy_engine = create_engine(url, pool_pre_ping=True)
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            # 配置与客户端也在领取后才准备；重复消息只访问领取数据库。
            identity = WebIdentity(sessionmaker(policy_engine))
            def services_for(phase):
                settings = RuntimeSettings.from_environment()
                return compose_services(settings, identity=identity, phase=phase, sessions=sessions,
                    authorize_resource=partial(identity.authorize_delegation, allowed_models=settings.allowed_model_ids,
                                               action_permissions=settings.action_permissions))
            await process(sessions, delegation_id, services_for=services_for,
                concurrency=int(os.environ.get("RISK_DELEGATION_CONCURRENCY", "4")),
                lease_seconds=int(os.environ.get("RISK_DELEGATION_LEASE_SECONDS", "60")))
        finally:
            await engine.dispose()
            await asyncio.to_thread(policy_engine.dispose)
    # psycopg 的 Windows 异步连接要求 Selector 循环；每个任务独立创建并关闭循环。
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as loop:
        loop.run(run())


@celery_app.task(name="riskmind.scan_delegations")
def scan_delegations():
    import asyncio
    from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
    from risk_platform.db.database import get_database_url
    from risk_platform.conversations.delegation import due
    async def scan():
        # 创建异步数据库引擎
        engine = create_async_engine(get_database_url())
        try:
            # 创建数据库会话工厂
#   本项目的 due() 主要寻找：
# 阶段为 RUN 或 REPORT
# 并且已经到达允许处理时间
# 并且没有有效领取，或者领取期限已经过期
            return await due(async_sessionmaker(engine))
        finally:
            await engine.dispose()
            # 这是同步代码与异步代码之间的桥梁。
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as loop:
        identities = loop.run(scan())
    for identity in identities:
        process_delegation.delay(identity)
