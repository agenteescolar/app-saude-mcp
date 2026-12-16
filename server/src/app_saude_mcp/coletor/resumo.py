"""``daily_summary``: uma linha por dia local e métrica.

Recalculado só para os dias em ``dirty_days``, numa transação separada da coleta (se
falhar, os dias continuam marcados e o próximo ciclo tenta de novo). Um valor igual ao
que já está gravado não reescreve a linha.

Totais de passos, distância e calorias vêm do ``dailyRollUp`` da API, que junta as
fontes (ADR 0002). Com uma fonte preferida configurada (ADR 0006), os passos do dia vêm
só dos registros dela, quando ela tem algum naquele dia. Sono conta no dia em que
termina.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert

from ..db import esquema as e
from ..fase0.google_health import _offset, _ts, dia_do_fim, minutos_dormindo
from .normalizar import PROVIDER, meia_noite_utc

Metricas = dict[str, tuple[float, str]]

#: (tipo do rollup, campo do JSON, campo da soma, métrica, fator, unidade)
_ROLLUPS = (
    ("steps", "steps", "countSum", "steps", 1.0, "count"),
    ("distance", "distance", "millimetersSum", "distance", 0.001, "m"),
    ("active-energy-burned", "activeEnergyBurned", "kcalSum", "active_calories", 1.0, "kcal"),
    ("total-calories", "totalCalories", "kcalSum", "total_calories", 1.0, "kcal"),
)

#: Métricas que podem vir da fonte preferida: (métrica, tipo, campo, subcampo, fator, unidade).
#: Só passos: o Samsung Health grava no Health Connect a distância dos exercícios, não a do
#: dia, e nenhuma caloria ativa (ADR 0006).
_DA_FONTE = (("steps", "steps", "steps", "count", 1.0, "count"),)


def _numero(valor: object) -> float | None:
    if isinstance(valor, bool):
        return None
    if isinstance(valor, int | float):
        return float(valor)
    if isinstance(valor, str):
        try:
            return float(valor)
        except ValueError:
            return None
    return None


def _limites(dia: date, fuso: str) -> tuple[datetime, datetime]:
    zona = ZoneInfo(fuso)
    inicio = datetime.combine(dia, time(), tzinfo=zona)
    return inicio, datetime.combine(dia + timedelta(days=1), time(), tzinfo=zona)


def _ativos(tipo: str) -> sa.ColumnElement[bool]:
    return sa.and_(
        e.records.c.provider == PROVIDER,
        e.records.c.record_type == tipo,
        e.records.c.deleted_at.is_(None),
    )


def _duracao_exercicio(dados: Mapping[str, Any]) -> float | None:
    ativo = _offset(dados.get("activeDuration"))
    if ativo is not None:
        return ativo.total_seconds() / 60
    intervalo = dados.get("interval") or {}
    t0, t1 = _ts(intervalo.get("startTime")), _ts(intervalo.get("endTime"))
    if t0 is None or t1 is None:
        return None
    return (t1 - t0).total_seconds() / 60


def _origem_e(fonte: str) -> sa.ColumnElement[bool]:
    """A origem gravada é ``PLATAFORMA/pacote[/aparelho]``; casa o pacote inteiro."""
    return sa.func.split_part(e.records.c.data_origin, "/", 2) == fonte


def _total_da_fonte(
    con: sa.Connection, tipo: str, campo: str, sub: str, fonte: str, inicio: datetime, fim: datetime
) -> float | None:
    """Soma do dia só da fonte; registros com o mesmo início contam uma vez (o maior)."""
    r = e.records.c
    valor = sa.cast(r.payload[campo][sub].astext, sa.Float)
    por_inicio = (
        sa.select(sa.func.max(valor).label("v"))
        .where(_ativos(tipo), _origem_e(fonte), r.start_time >= inicio, r.start_time < fim)
        .group_by(r.start_time)
        .subquery()
    )
    total = con.execute(
        sa.select(sa.func.sum(por_inicio.c.v), sa.func.count()).select_from(por_inicio)
    ).one()
    return float(total[0] or 0) if total[1] else None


def calcular_dia(
    con: sa.Connection, dia: date, fuso: str, fonte_preferida: str | None = None
) -> Metricas:
    """Todas as métricas de um dia local, a partir do que está no banco agora."""
    m: Metricas = {}
    inicio, fim = _limites(dia, fuso)

    rollups = {
        linha.data_type: linha.payload
        for linha in con.execute(
            sa.select(e.daily_rollups.c.data_type, e.daily_rollups.c.payload).where(
                e.daily_rollups.c.provider == PROVIDER, e.daily_rollups.c.day == dia
            )
        )
    }
    for tipo, campo, soma, metrica, fator, unidade in _ROLLUPS:
        valor = _numero(((rollups.get(tipo) or {}).get(campo) or {}).get(soma))
        if valor is not None:
            m[metrica] = (round(valor * fator, 3), unidade)
    if fonte_preferida:
        for metrica, tipo, campo, sub, fator, unidade in _DA_FONTE:
            total = _total_da_fonte(con, tipo, campo, sub, fonte_preferida, inicio, fim)
            if total is not None:
                m[metrica] = (round(total * fator, 3), unidade)

    fc = con.execute(
        sa.select(
            sa.func.avg(e.heart_rate_samples.c.bpm),
            sa.func.min(e.heart_rate_samples.c.bpm),
            sa.func.max(e.heart_rate_samples.c.bpm),
            sa.func.count(),
        ).where(
            e.heart_rate_samples.c.provider == PROVIDER,
            e.heart_rate_samples.c.time >= inicio,
            e.heart_rate_samples.c.time < fim,
        )
    ).one()
    if fc[3]:
        m["heart_rate_avg"] = (round(float(fc[0]), 1), "bpm")
        m["heart_rate_min"] = (float(fc[1]), "bpm")
        m["heart_rate_max"] = (float(fc[2]), "bpm")
        m["heart_rate_samples"] = (float(fc[3]), "count")

    minutos_sono, noites = 0, 0
    for (payload,) in con.execute(
        sa.select(e.records.c.payload).where(
            _ativos("sleep"),
            e.records.c.end_time >= inicio - timedelta(days=1),
            e.records.c.end_time < fim + timedelta(days=1),
        )
    ):
        sono = payload.get("sleep") or {}
        if dia_do_fim(sono.get("interval") or {}, fuso) != dia:
            continue
        minutos = minutos_dormindo(sono)
        if minutos is not None:
            minutos_sono += minutos[0]
            noites += 1
    if noites:
        m["sleep_minutes"] = (float(minutos_sono), "min")
        m["sleep_sessions"] = (float(noites), "count")

    minutos_ex, sessoes = 0.0, 0
    for (payload,) in con.execute(
        sa.select(e.records.c.payload).where(
            _ativos("exercise"), e.records.c.ref_time == meia_noite_utc(dia)
        )
    ):
        sessoes += 1
        minutos_ex += _duracao_exercicio(payload.get("exercise") or {}) or 0.0
    if sessoes:
        m["exercise_minutes"] = (round(minutos_ex, 1), "min")
        m["exercise_sessions"] = (float(sessoes), "count")

    spo2 = con.scalar(
        sa.select(e.records.c.payload)
        .where(_ativos("daily-oxygen-saturation"), e.records.c.ref_time == meia_noite_utc(dia))
        .limit(1)
    )
    if spo2:
        valor = _numero((spo2.get("dailyOxygenSaturation") or {}).get("averagePercentage"))
        if valor is not None:
            m["spo2_avg"] = (valor, "%")

    peso = con.scalar(
        sa.select(e.records.c.payload)
        .where(_ativos("weight"), e.records.c.start_time >= inicio, e.records.c.start_time < fim)
        .order_by(e.records.c.start_time.desc())
        .limit(1)
    )
    if peso:
        gramas = _numero((peso.get("weight") or {}).get("weightGrams"))
        if gramas is not None:
            m["weight"] = (round(gramas / 1000, 2), "kg")
    return m


def gravar_dia(con: sa.Connection, dia: date, metricas: Metricas, agora: datetime) -> int:
    """Grava as métricas do dia; apaga as que sumiram. Devolve quantas linhas mudaram."""
    mudou = 0
    if metricas:
        base = insert(e.daily_summary).values(
            [
                {"day": dia, "metric": k, "value": v, "unit": u, "computed_at": agora}
                for k, (v, u) in sorted(metricas.items())
            ]
        )
        stmt = base.on_conflict_do_update(
            index_elements=["day", "metric"],
            set_={
                "value": base.excluded.value,
                "unit": base.excluded.unit,
                "computed_at": agora,
            },
            where=sa.or_(
                e.daily_summary.c.value != base.excluded.value,
                e.daily_summary.c.unit != base.excluded.unit,
            ),
        ).returning(e.daily_summary.c.metric)
        mudou += len(con.execute(stmt).all())
    apagar = sa.delete(e.daily_summary).where(e.daily_summary.c.day == dia)
    if metricas:
        apagar = apagar.where(e.daily_summary.c.metric.not_in(list(metricas)))
    mudou += con.execute(apagar).rowcount
    return mudou


def recalcular_pendentes(
    engine: sa.Engine,
    fuso: str,
    agora: datetime,
    lote: int = 200,
    fonte_preferida: str | None = None,
) -> tuple[int, int]:
    """Recalcula os dias de ``dirty_days``. Devolve (dias, linhas que mudaram)."""
    dias_total, linhas_total = 0, 0
    while True:
        with engine.begin() as con:
            dias = list(
                con.scalars(
                    sa.select(e.dirty_days.c.day)
                    .order_by(e.dirty_days.c.day)
                    .limit(lote)
                    .with_for_update(skip_locked=True)
                )
            )
            if not dias:
                return dias_total, linhas_total
            for dia in dias:
                linhas_total += gravar_dia(
                    con, dia, calcular_dia(con, dia, fuso, fonte_preferida), agora
                )
            con.execute(sa.delete(e.dirty_days).where(e.dirty_days.c.day.in_(dias)))
            dias_total += len(dias)
