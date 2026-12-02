from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker

from risk_platform.api.routes.web_auth import Credentials, me, register, sign_in, sign_out
from risk_platform.web_identity import Account, COOKIE, LoginSession, WebIdentity, create_account, token_digest


def test_registration_login_logout_and_live_roles():
    engine = create_engine("sqlite://")
    try:
        Account.__table__.create(engine)
        LoginSession.__table__.create(engine)
        sessions = sessionmaker(engine)
        identity = WebIdentity(sessions)
        state = SimpleNamespace(web_identity=identity, web_secure_cookie=True)
        request = SimpleNamespace(app=SimpleNamespace(state=state), cookies={})
        password = "strong example password"
        user = Credentials(username="Analyst", password=password)
        register(user, request)
        with pytest.raises(HTTPException) as duplicate:
            register(user, request)
        assert duplicate.value.status_code == 409
        response = Response()
        sign_in(user, request, response)
        cookie = response.headers["set-cookie"]
        assert all(attribute in cookie for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Max-Age=28800"))
        token = cookie.split(";", 1)[0].split("=", 1)[1]
        request.cookies[COOKIE] = token
        with sessions() as session:
            record = session.scalar(select(LoginSession))
            assert record.digest == token_digest(token)
            assert record.digest != token
            assert record.expires_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc) > timedelta(hours=7)
        assert me(request) == {"username": "analyst", "role": "user"}
        assert not identity.authorize_resource(record.actor_id, "investigation:read", None)
        sign_out(request, Response())
        assert identity.account(token) is None

        create_account(sessions, "admin", password, role="admin", actor_id="legacy-owner")
        admin = Credentials(username="admin", password=password)
        response = Response()
        sign_in(admin, request, response)
        token = response.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        request.cookies[COOKIE] = token
        assert identity.authorize_resource("legacy-owner", "investigation:read", None)
        assert not identity.authorize_resource("legacy-owner", "investigation:continue", None)
        resource = SimpleNamespace(model_id="M")
        for action in ("investigation:create", "investigation:continue"):
            assert identity.authorize_investigation("legacy-owner", action, resource, allowed_models=("M",))
            assert not identity.authorize_investigation("legacy-owner", action,
                SimpleNamespace(model_id="outside"), allowed_models=("M",))
        assert not identity.authorize_investigation("legacy-owner", "action:approve", resource, allowed_models=("M",))
        grants = {"allowed_models": ("M",), "action_permissions": ("action:request",)}
        assert identity.authorize_delegation("legacy-owner", "investigation:continue", resource, **grants)
        assert not identity.authorize_delegation("legacy-owner", "action:approve", resource, **grants)
        assert not identity.authorize_delegation("legacy-owner", "investigation:continue",
                                                 SimpleNamespace(model_id="outside"), **grants)
        with sessions.begin() as session:
            session.get(Account, "legacy-owner").role = "user"
        assert me(request)["role"] == "user"
        assert not identity.authorize_resource("legacy-owner", "action:download", None)
        assert not identity.authorize_investigation("legacy-owner", "investigation:create", resource, allowed_models=("M",))
        assert not identity.authorize_delegation("legacy-owner", "investigation:continue", resource, **grants)
        with sessions.begin() as session:
            session.execute(update(LoginSession).values(expires_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        assert identity.account(token) is None
        response = Response()
        sign_in(admin, request, response)
        token = response.headers["set-cookie"].split(";", 1)[0].split("=", 1)[1]
        with sessions.begin() as session:
            session.get(Account, "legacy-owner").active = False
        assert identity.account(token) is None
        with pytest.raises(HTTPException) as disabled:
            sign_in(admin, request, Response())
        assert disabled.value.status_code == 401
    finally:
        engine.dispose()
