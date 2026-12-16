"""Ambiente do Alembic: só modo online, com a URL passada pelo código."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context

config = context.config


def rodar() -> None:
    url = config.get_main_option("sqlalchemy.url")
    if not url:
        raise RuntimeError("Alembic sem sqlalchemy.url; use app_saude_mcp.db.migrar().")
    engine = sa.create_engine(url, poolclass=sa.pool.NullPool)
    with engine.connect() as conexao:
        context.configure(connection=conexao, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("Migrações offline não são usadas neste projeto.")
rodar()
