"""Ajudantes dos testes do coletor. Só dados sintéticos."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx
import sqlalchemy as sa

from app_saude_mcp.coletor import repositorio as repo
from app_saude_mcp.coletor.coleta import Coletor
from app_saude_mcp.config import ConfigColeta
from app_saude_mcp.db import esquema
from app_saude_mcp.fase0 import google_health as gh

#: Chave mestra só de teste, gerada para este arquivo; não protege nada real.
KEK_TESTE = b"o1Xy4vG2pFfL1gq7Q3wz9b2C6s8hT0kR5uJmNvWcYdA="
CLIENTE_TESTE = gh.ClienteOAuth("cliente-teste", "segredo-teste")


@dataclass
class Relogio:
    agora: datetime

    def __call__(self) -> datetime:
        return self.agora

    def avancar(self, **kwargs: float) -> None:
        self.agora += timedelta(**kwargs)


@dataclass
class NotificadorMemoria:
    enviados: list[tuple[str, str]] = field(default_factory=list)

    def enviar(self, kind: str, mensagem: str) -> None:
        self.enviados.append((kind, mensagem))


def conectar_google(engine: sa.Engine, quando: datetime, token: str = "refresh-sintetico") -> None:
    with engine.begin() as con:
        repo.salvar_credencial(con, token, " ".join(gh.SCOPES), KEK_TESTE, quando)


def montar_coletor(
    engine: sa.Engine,
    transporte: httpx.BaseTransport,
    relogio: Relogio,
    notificador: NotificadorMemoria | None = None,
    config: ConfigColeta | None = None,
    esperas: list[float] | None = None,
) -> Coletor:
    http = httpx.Client(transport=transporte)
    registro: list[float] = esperas if esperas is not None else []
    return Coletor(
        engine,
        fabrica_api=lambda token: gh.ClienteGoogleHealth(
            http, CLIENTE_TESTE, token, dormir=registro.append
        ),
        carregar_token=lambda con: repo.carregar_refresh_token(con, KEK_TESTE),
        notificador=notificador if notificador is not None else NotificadorMemoria(),
        config=config,
        agora=relogio,
    )


def versoes_das_linhas(engine: sa.Engine) -> dict[str, list[tuple[Any, ...]]]:
    """(chave, xmin) de cada linha das tabelas de dados.

    ``xmin`` muda sempre que o Postgres reescreve a linha, mesmo com os mesmos valores.
    Se nada mudou, este retrato é idêntico.
    """
    saida: dict[str, list[tuple[Any, ...]]] = {}
    with engine.connect() as con:
        for tabela in esquema.TABELAS_DE_DADOS:
            chave = list(tabela.primary_key.columns)
            linhas = con.execute(
                sa.select(*chave, sa.literal_column("xmin::text")).order_by(*chave)
            ).all()
            saida[tabela.name] = [tuple(linha) for linha in linhas]
    return saida


def contar(engine: sa.Engine, tabela: sa.Table, *condicoes: sa.ColumnElement[bool]) -> int:
    with engine.connect() as con:
        return int(
            con.scalar(sa.select(sa.func.count()).select_from(tabela).where(*condicoes)) or 0
        )
