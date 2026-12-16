"""Configuração do servidor, lida só de variáveis de ambiente.

Nenhum segredo tem valor padrão. Na hospedagem (Railway, por exemplo), as variáveis vêm
do painel do serviço; no Codespace, do ``devcontainer.json`` e dos segredos do GitHub.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from .fase0 import FUSO_PADRAO


class ErroConfiguracao(Exception):
    """Falta ou está errada uma variável de ambiente; a mensagem diz qual."""


def url_do_banco(env: Mapping[str, str] | None = None) -> str:
    """``DATABASE_URL`` no formato que o SQLAlchemy entende com o driver psycopg 3.

    Railway, Heroku e afins entregam ``postgres://`` ou ``postgresql://``; os dois viram
    ``postgresql+psycopg://``.
    """
    env = os.environ if env is None else env
    url = env.get("DATABASE_URL", "").strip()
    if not url:
        raise ErroConfiguracao(
            "Falta DATABASE_URL (por exemplo postgresql://usuario:senha@host:5432/banco)."
        )
    for prefixo in ("postgres://", "postgresql://"):
        if url.startswith(prefixo):
            return "postgresql+psycopg://" + url[len(prefixo) :]
    if url.startswith("postgresql+psycopg://"):
        return url
    raise ErroConfiguracao("DATABASE_URL precisa começar com postgresql:// ou postgres://.")


@dataclass(frozen=True)
class ConfigColeta:
    """Como o coletor trabalha. Todos os campos têm padrão seguro."""

    fuso: str = FUSO_PADRAO
    #: Tipos de pontos lidos por ``dataPoints.list``. Padrão: os que chegaram na fase 0.
    tipos: tuple[str, ...] = (
        "steps",
        "distance",
        "active-energy-burned",
        "heart-rate",
        "sleep",
        "exercise",
        "daily-oxygen-saturation",
        "weight",
    )
    #: Tipos lidos por ``dailyRollUp`` (totais diários já desduplicados pela API).
    tipos_rollup: tuple[str, ...] = ("steps", "distance", "active-energy-burned", "total-calories")
    #: Sobreposição da coleta incremental, em horas (dados que chegam atrasados).
    sobreposicao_horas: int = 48
    #: Tamanho da janela da carga inicial, em dias.
    janela_carga_dias: int = 7
    #: A carga inicial de um tipo para quando chega a esta data (inclusiva) ...
    data_inicial: date | None = None
    #: ... ou depois de tantas janelas seguidas vazias.
    janelas_vazias_para_parar: int = 8
    #: Quantos dias inteiros a reconciliação relê.
    dias_reconciliacao: int = 7
    #: Intervalo mínimo entre duas reconciliações, em horas.
    reconciliar_a_cada_horas: int = 24
    #: Alerta quando nenhum tipo recebe dado novo por tanto tempo.
    horas_sem_dado_para_alertar: int = 24
    #: App cujos passos e distância valem como total do dia quando ele tem dado naquele dia
    #: (por exemplo ``com.sec.android.app.shealth``). Vazio: o ``dailyRollUp`` da API.
    fonte_preferida: str | None = None

    @classmethod
    def do_ambiente(cls, env: Mapping[str, str] | None = None) -> ConfigColeta:
        env = os.environ if env is None else env
        base = cls()
        tipos = _lista(env.get("COLETA_TIPOS")) or base.tipos
        rollup = _lista(env.get("COLETA_TIPOS_ROLLUP")) or base.tipos_rollup
        inicio = env.get("COLETA_DATA_INICIAL", "").strip()
        try:
            data_inicial = date.fromisoformat(inicio) if inicio else None
        except ValueError as e:
            raise ErroConfiguracao("COLETA_DATA_INICIAL precisa ser AAAA-MM-DD.") from e
        return cls(
            fuso=env.get("FUSO", base.fuso),
            tipos=tipos,
            tipos_rollup=rollup,
            data_inicial=data_inicial,
            fonte_preferida=env.get("FONTE_PREFERIDA", "").strip() or None,
        )


def _lista(valor: str | None) -> tuple[str, ...]:
    if not valor:
        return ()
    return tuple(p.strip() for p in valor.split(",") if p.strip())
