"""Banco Postgres: esquema, conexão e migrações (Alembic)."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from ..config import url_do_banco

PASTA_MIGRACOES = Path(__file__).parent / "migracoes"


def criar_engine(url: str | None = None) -> sa.Engine:
    """Engine síncrona (psycopg 3). ``url`` sobrepõe ``DATABASE_URL``."""
    return sa.create_engine(url or url_do_banco(), pool_pre_ping=True, future=True)


def config_alembic(url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(PASTA_MIGRACOES))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def migrar(url: str | None = None, revisao: str = "head") -> None:
    """Leva o banco até ``revisao``. Nunca altere o esquema à mão (regra da spec)."""
    command.upgrade(config_alembic(url or url_do_banco()), revisao)


def desfazer(url: str, revisao: str) -> None:
    command.downgrade(config_alembic(url), revisao)
