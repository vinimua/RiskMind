"""Multi-user web composition. Read existing investigations with live role grants."""
import asyncio
from functools import partial
from contextlib import AsyncExitStack, asynccontextmanager
from urllib.parse import urlsplit

from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from risk_platform.api.routes.web_auth import router
from risk_platform.api.routes.web_catalogue import router as catalogue_router
from risk_platform.bootstrap import RuntimeSettings, compose_services, required
from risk_platform.db.database import get_database_url
from risk_platform.main import create_app
from risk_platform.web_identity import Account, COOKIE, LoginSession, WebIdentity


def create_web_app():
    origin = required("RISK_WEB_ORIGIN")
    parsed = urlsplit(origin)
    secure = parsed.scheme == "https"
    if (origin != f"{parsed.scheme}://{parsed.netloc}" or not parsed.hostname or parsed.username
            or (not secure and (parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}))):
        raise ValueError("RISK_WEB_ORIGIN must be an HTTPS origin or an HTTP loopback origin")
    async def authenticate(request):
        account = await asyncio.to_thread(app.state.web_identity.account, request.cookies.get(COOKIE))
        if account is None:
            raise PermissionError("Invalid web session")
        return account.actor_id

    @asynccontextmanager
    async def services():
        async with AsyncExitStack() as stack:
            database_url = get_database_url()
            # Existing authorization callbacks are synchronous and also run after external waits.
            policy_engine = create_engine(database_url, pool_pre_ping=True)
            stack.push_async_callback(asyncio.to_thread, policy_engine.dispose)
            engine = create_async_engine(database_url, pool_pre_ping=True)
            stack.push_async_callback(engine.dispose)
            async with engine.connect() as connection:
                for table in (Account, LoginSession):
                    await connection.execute(select(table).limit(0))
            identity = WebIdentity(sessionmaker(policy_engine))
            from risk_platform.conversations.tools import ENTRY_TOOL_NAMES
            settings = RuntimeSettings.from_environment()
            entry_services = await stack.enter_async_context(compose_services(
                settings, phase="REPORT", identity=identity,
                sessions=async_sessionmaker(engine, expire_on_commit=False),
                authorize_resource=partial(identity.authorize_investigation, allowed_models=settings.allowed_model_ids),
                entry_tools=ENTRY_TOOL_NAMES))
            app.state.web_identity = identity
            try:
                yield entry_services
            finally:
                app.state.web_identity = None

    app = create_app(services_context=services, authenticate=authenticate)
    app.state.web_secure_cookie = secure
    app.include_router(router)
    app.include_router(catalogue_router)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, error):
        return JSONResponse({"detail": "请求字段格式不正确"}, status_code=422)

    @app.middleware("http")
    async def enforce_web_origin(request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"} and request.headers.get("origin") != origin:
            return JSONResponse({"detail": "Origin is not allowed"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    return app
