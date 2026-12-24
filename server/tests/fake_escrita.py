"""Escrita falsa de nutrition-log, em memória. Só dados sintéticos."""

from __future__ import annotations

import copy
import itertools
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from app_saude_mcp.coletor import repositorio as repo
from app_saude_mcp.fase0 import google_health as gh
from app_saude_mcp.servidor import refeicoes as rf

_FILTRO = re.compile(r'^(\S+) >= "([^"]+)" AND (\S+) < "([^"]+)"$')
FUSO = "America/Sao_Paulo"


@dataclass
class FakeEscrita:
    pontos: dict[str, dict[str, Any]] = field(default_factory=dict)
    chamadas: list[str] = field(default_factory=list)
    #: Próximas chamadas que falham, por método ("criar", "apagar", "listar").
    falhas: dict[str, int] = field(default_factory=dict)
    #: Se False, o create devolve done=False (operação sem resposta ainda).
    concluir: bool = True
    #: Simula uma queda logo depois de o Google criar o ponto.
    cair_depois_de_criar: bool = False
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def _falhar(self, metodo: str) -> None:
        if self.falhas.get(metodo, 0) > 0:
            self.falhas[metodo] -= 1
            raise gh.ErroGoogle("HTTP 503 UNAVAILABLE: indisponível (sintético)")

    def criar_ponto(self, tipo_id: str, ponto: Mapping[str, Any]) -> dict[str, Any]:
        assert tipo_id == "nutrition-log"
        self.chamadas.append("criar")
        self._falhar("criar")
        nome = f"users/me/dataTypes/nutrition-log/dataPoints/p{next(self._ids)}"
        salvo = {"name": nome, **copy.deepcopy(dict(ponto))}
        self.pontos[nome] = salvo
        if self.cair_depois_de_criar:
            self.cair_depois_de_criar = False
            raise KeyboardInterrupt  # não é Exception: ninguém no servidor captura
        if not self.concluir:
            return {"name": "operations/x", "done": False}
        return {"name": "operations/x", "done": True, "response": salvo}

    def apagar_pontos(self, tipo_id: str, nomes: Sequence[str]) -> dict[str, Any]:
        assert tipo_id == "nutrition-log"
        self.chamadas.append("apagar")
        self._falhar("apagar")
        for n in nomes:
            self.pontos.pop(n, None)
        return {"name": "operations/y", "done": True, "response": {}}

    def listar_pagina(self, tipo_id: str, filtro: str, tamanho: int = 100) -> list[dict[str, Any]]:
        self.chamadas.append("listar")
        self._falhar("listar")
        m = _FILTRO.match(filtro)
        assert m and m[1] == m[3] == "nutrition_log.interval.civil_start_time", filtro
        de, ate = datetime.fromisoformat(m[2]), datetime.fromisoformat(m[4])
        saida = []
        for p in self.pontos.values():
            inicio = datetime.fromisoformat(
                p["nutritionLog"]["interval"]["startTime"].replace("Z", "+00:00")
            )
            local = inicio.astimezone(ZoneInfo(FUSO)).replace(tzinfo=None)
            if de <= local < ate:
                saida.append(copy.deepcopy(p))
        return saida[:tamanho]


KEK = b"o1Xy4vG2pFfL1gq7Q3wz9b2C6s8hT0kR5uJmNvWcYdA="


def acesso(fake: FakeEscrita) -> rf.AcessoGoogle:
    return rf.AcessoGoogle(
        carregar_token=lambda con: repo.carregar_refresh_token(con, KEK),
        fabrica=lambda token: fake,
    )


def conectar(engine: sa.Engine, quando: datetime, com_escrita: bool = True) -> None:
    escopos = gh.SCOPES_SERVIDOR if com_escrita else gh.SCOPES
    with engine.begin() as con:
        repo.salvar_credencial(con, "refresh-sintetico", " ".join(escopos), KEK, quando)
