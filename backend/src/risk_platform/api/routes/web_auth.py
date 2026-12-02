"""Web login routes. Business handlers resolve the same account via principal."""
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from risk_platform.web_identity import COOKIE, SESSION_SECONDS, LoginSession, create_account, login, token_digest

router = APIRouter(prefix="/auth")


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=12, max_length=128, repr=False)


def identity(request):
    value = getattr(request.app.state, "web_identity", None)
    if value is None:
        raise HTTPException(503, "登录服务暂不可用")
    return value


@router.post("/register", status_code=204)
def register(body: Credentials, request: Request):
    try:
        create_account(identity(request).sessions, body.username.lower(), body.password)
    except IntegrityError:
        raise HTTPException(409, "用户名已被使用") from None


@router.post("/login", status_code=204)
def sign_in(body: Credentials, request: Request, response: Response):
    manager = identity(request)
    token = login(manager.sessions, body.username.lower(), body.password)
    if token is None:
        raise HTTPException(401, "用户名或密码有误")
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite="lax",
                        secure=request.app.state.web_secure_cookie)


@router.post("/logout", status_code=204)
def sign_out(request: Request, response: Response):
    token = request.cookies.get(COOKIE)
    if token and len(token) == 43:
        with identity(request).sessions.begin() as session:
            session.execute(delete(LoginSession).where(LoginSession.digest == token_digest(token)))
    response.delete_cookie(COOKIE, httponly=True, samesite="lax", secure=request.app.state.web_secure_cookie)


@router.get("/me")
def me(request: Request):
    account = identity(request).account(request.cookies.get(COOKIE))
    if account is None:
        raise HTTPException(401, "登录已失效，请重新登录")
    return {"username": account.username, "role": account.role}
