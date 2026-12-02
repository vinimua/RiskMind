"""Account persistence and the authorization policy for the web deployment."""
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, String, delete, func, select
from sqlalchemy.orm import Mapped, mapped_column

from risk_platform.db.database import Base

COOKIE = "riskmind_session"
SESSION_SECONDS = 8 * 60 * 60
passwords = PasswordHasher()
# Used for unknown usernames so verification takes a comparable amount of work.
DUMMY_HASH = passwords.hash(secrets.token_urlsafe(32))


class Account(Base):
    __tablename__ = "web_accounts"
    actor_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(256))
    role: Mapped[str] = mapped_column(String(16))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    __table_args__ = (CheckConstraint("role IN ('user','admin')", name="ck_web_account_role"),)


class LoginSession(Base):
    __tablename__ = "web_login_sessions"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    actor_id: Mapped[str] = mapped_column(ForeignKey("web_accounts.actor_id"), index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_account(sessions, username, password, *, role="user", actor_id=None):
    with sessions.begin() as session:
        session.add(Account(actor_id=actor_id or f"user-{uuid4()}", username=username,
                            password_hash=passwords.hash(password), role=role))


def login(sessions, username, password):
    with sessions() as session:
        account = session.scalar(select(Account).where(Account.username == username))
        actor = account.actor_id if account else None
        original_hash = account.password_hash if account else DUMMY_HASH
    try:
        passwords.verify(original_hash, password)
    except VerifyMismatchError:
        return None
    if actor is None:
        return None
    with sessions.begin() as session:
        account = session.get(Account, actor, with_for_update=True)
        if not account or not account.active or account.password_hash != original_hash:
            return None
        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        session.execute(delete(LoginSession).where(LoginSession.expires_at <= now))
        session.add(LoginSession(digest=token_digest(token), actor_id=actor,
                                 expires_at=now + timedelta(seconds=SESSION_SECONDS)))
    return token


class WebIdentity:
    def __init__(self, sessions):
        self.sessions = sessions

    def account(self, token):
        if not token or len(token) != 43:
            return None
        with self.sessions() as session:
            row = session.execute(select(Account.actor_id, Account.username, Account.role)
                .join(LoginSession, LoginSession.actor_id == Account.actor_id)
                .where(LoginSession.digest == token_digest(token), Account.active.is_(True),
                       LoginSession.expires_at > func.now())).one_or_none()
        return row

    def role(self, actor):
        with self.sessions() as session:
            return session.scalar(select(Account.role).where(Account.actor_id == actor, Account.active.is_(True)))

    def authorize_conversation(self, actor, action, resource):
        return action in {"chat:create", "chat:read", "chat:send"} and self.role(actor) is not None

    def authorize_resource(self, actor, action, resource):
        return action in {"investigation:read", "action:read", "action:download"} and self.role(actor) == "admin"

    def authorize_knowledge(self, actor, action, execution):
        return action == "knowledge:search" and actor == execution.actor_id and self.role(actor) == "admin"

    def authorize_investigation(self, actor, action, resource, *, allowed_models):
        if action in {"investigation:create", "investigation:continue"}:
            return resource.model_id in allowed_models and self.role(actor) == "admin"
        return self.authorize_resource(actor, action, resource)

    def authorize_delegation(self, actor, action, resource, *, allowed_models, action_permissions):
        if action in {"investigation:read", "action:read", "action:download"}:
            return self.authorize_resource(actor, action, resource)
        return (resource.model_id in allowed_models
                and action in {"investigation:continue", *action_permissions}
                and self.role(actor) == "admin")
