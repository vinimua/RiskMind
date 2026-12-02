from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from risk_platform.db.database import Base, get_database_url
from risk_platform.conversations import models as conversation_models  # noqa: F401
from risk_platform.memory import models as memory_models  # noqa: F401
from risk_platform.knowledge import models  # noqa: F401
from risk_platform.workflow.persistence import models as ledger_models  # noqa: F401
from risk_platform.workflow.persistence import recovery_models  # noqa: F401
from risk_platform.workflow.persistence import planning_models  # noqa: F401
from risk_platform.conversations import delegation  # noqa: F401


from risk_platform import web_identity  # noqa: F401

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

config.set_main_option("sqlalchemy.url", get_database_url().replace("%", "%%"))
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
