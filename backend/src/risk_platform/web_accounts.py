"""Provision, disable, or reset a web account from the deployment host."""
import argparse
from getpass import getpass

from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker

from risk_platform.api.routes.web_auth import Credentials
from risk_platform.db.database import get_database_url
from risk_platform.memory.contracts import Identity
from risk_platform.web_identity import Account, LoginSession, create_account, passwords
from pydantic import TypeAdapter


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("username")
    create.add_argument("--role", choices=("user", "admin"), default="user")
    create.add_argument("--bind-actor", help="Keep the original actor ID for legacy data")
    for name in ("disable", "reset-password", "demote"):
        commands.add_parser(name).add_argument("username")
    args = parser.parse_args()
    username = args.username.lower()
    if args.command in {"create", "reset-password"}:
        password = getpass("Password (at least 12 characters): ")
        if password != getpass("Confirm password: "):
            parser.error("Passwords differ")
        try:
            Credentials(username=username, password=password)
        except ValueError:
            parser.error("Invalid username or password length")
    engine = create_engine(get_database_url())
    try:
        sessions = sessionmaker(engine)
        if args.command == "create":
            actor_id = TypeAdapter(Identity).validate_python(args.bind_actor) if args.bind_actor else None
            create_account(sessions, username, password, role=args.role, actor_id=actor_id)
            return
        with sessions.begin() as session:
            account = session.scalar(select(Account).where(Account.username == username).with_for_update())
            if account is None:
                parser.error("Account not found")
            if args.command == "demote":
                account.role = "user"
                return
            if args.command == "disable":
                account.active = False
            else:
                account.password_hash = passwords.hash(password)
            session.execute(delete(LoginSession).where(LoginSession.actor_id == account.actor_id))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
