"""Consultas das ferramentas do MCP: só leitura, agregações pequenas.

Cada função recebe uma conexão já em transação de leitura (ver ``mcp_app.ler``) e
devolve um modelo pydantic, que vira o ``structuredContent`` da resposta e o
``outputSchema`` da ferramenta.

Erros de parâmetro saem como ``ErroParametro`` com uma mensagem que diz como corrigir;
a camada do MCP transforma isso em resultado com ``isError: true``.

Regras da spec que valem para todas: datas sem hora são dias locais no fuso configurado;
toda resposta diz o fuso, ``data_as_of`` (último sucesso da coleta) e, onde faz sentido,
``missing_days`` (dias sem nenhum resumo, para não confundir falta de sincronização com
falta de atividade). Texto vindo dos dados (título de exercício, nome de aparelho) vai
sempre como dado em campo próprio.
"""

from __future__ import annotations

import base64
import json
import math
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from pydantic import BaseModel, Field

from ..coletor.normalizar import PROVIDER, meia_noite_utc
from ..db import esquema as e
from ..fase0.google_health import CATALOGO, _int, _offset, _ts, dia_do_fim, minutos_dormindo

MAX_DIAS = 366
MAX_PONTOS = 2000
MAX_REGISTROS = 500


class ErroParametro(ValueError):
    """Parâmetro inválido. A mensagem diz ao modelo como corrigir a chamada."""


# --------------------------------------------------------------------------- Catálogo

#: Métricas de ``daily_summary``: unidade e descrição curta.
METRICAS_DIARIAS: dict[str, tuple[str, str]] = {
    "steps": ("count", "Passos no dia (total da fonte preferida ou o total da Google)"),
    "distance": (
        "m",
        "Distância no dia, total da Google; pode ficar abaixo da do app do relógio ou do celular",
    ),
    "active_calories": (
        "kcal",
        "Calorias ativas no dia, total da Google com o que os apps gravaram; o Samsung Health não"
        " grava as dele, então pode ficar bem abaixo do número do app",
    ),
    "total_calories": (
        "kcal",
        "Calorias totais no dia, estimativa da Google (metabolismo basal mais as ativas);"
        " não é o total do app Samsung Health",
    ),
    "heart_rate_avg": ("bpm", "Frequência cardíaca média do dia"),
    "heart_rate_min": ("bpm", "Frequência cardíaca mínima do dia"),
    "heart_rate_max": ("bpm", "Frequência cardíaca máxima do dia"),
    "heart_rate_samples": ("count", "Quantidade de amostras de frequência cardíaca no dia"),
    "sleep_minutes": ("min", "Minutos dormindo na noite que termina neste dia"),
    "sleep_sessions": ("count", "Sessões de sono que terminam neste dia"),
    "exercise_minutes": ("min", "Minutos de exercício (tempo ativo) no dia"),
    "exercise_sessions": ("count", "Sessões de exercício no dia"),
    "spo2_avg": ("%", "Saturação de oxigênio média do dia"),
    "weight": ("kg", "Último peso registrado no dia"),
}

#: Métricas de ``get_timeseries``: (unidade, agregação, descrição).
METRICAS_SERIE: dict[str, tuple[str, Literal["amostra", "soma"], str]] = {
    "heart_rate": ("bpm", "amostra", "Frequência cardíaca, das amostras na resolução original"),
    "steps": ("count", "soma", "Passos"),
    "distance": ("m", "soma", "Distância"),
    "active_calories": ("kcal", "soma", "Calorias ativas"),
}

#: Tipo de registro, campo do JSON e fator para as métricas de soma dentro do dia.
_SOMAS = {
    "steps": ("steps", "steps", "count", 1.0),
    "distance": ("distance", "distance", "millimeters", 0.001),
    "active_calories": ("active-energy-burned", "activeEnergyBurned", "kcal", 1.0),
}

BUCKETS: dict[str, timedelta] = {
    "5m": timedelta(minutes=5),
    "1h": timedelta(hours=1),
    "1d": timedelta(days=1),
}

#: Tipos guardados em ``records`` (os só de rollup não têm registro cru).
TIPOS_REGISTRO = {t.id: t for t in CATALOGO if t.forma != "so_rollup"}


# --------------------------------------------------------------------------- Modelos


class Base(BaseModel):
    timezone: str = Field(description="Fuso usado para os dias locais e as horas da resposta")
    data_as_of: str | None = Field(
        description="Último sucesso da coleta (ISO 8601). Dados depois disso ainda não chegaram."
    )


class ComFalta(Base):
    missing_days: list[str] = Field(
        description="Dias do período sem nenhum resumo: provável falta de sincronização, "
        "não ausência de atividade"
    )


class FluxoStatus(BaseModel):
    data_type: str
    last_success_at: str | None
    latest_record_at: str | None = Field(description="Instante do registro mais recente")
    backfill_done: bool
    last_error_at: str | None
    last_error: str | None


class Alerta(BaseModel):
    kind: str
    message: str
    created_at: str


class Execucao(BaseModel):
    kind: str
    started_at: str
    finished_at: str | None
    status: str


class SyncStatus(Base):
    google_connected: bool
    connected_since: str | None
    streams: list[FluxoStatus]
    open_alerts: list[Alerta]
    recent_runs: list[Execucao] = Field(description="Últimas execuções da coleta")


class MetricaDiaria(BaseModel):
    metric: str
    unit: str
    description: str
    first_date: str | None
    last_date: str | None
    days_with_data: int


class MetricaSerie(BaseModel):
    metric: str
    unit: str
    aggregation: Literal["amostra", "soma"]
    description: str


class TipoRegistro(BaseModel):
    record_type: str
    description: str


class ListaMetricas(Base):
    daily_metrics: list[MetricaDiaria] = Field(
        description="Para get_daily_summary e compare_periods"
    )
    timeseries_metrics: list[MetricaSerie] = Field(description="Para get_timeseries")
    record_types: list[TipoRegistro] = Field(description="Para get_records")


class LinhaDiaria(BaseModel):
    date: str
    metric: str
    value: float
    unit: str


class ResumoDiario(ComFalta):
    start_date: str
    end_date: str
    rows: list[LinhaDiaria]


class Ponto(BaseModel):
    start: str
    end: str
    count: int = Field(description="Amostras (heart_rate) ou registros somados no intervalo")
    avg: float | None = None
    min: float | None = None
    max: float | None = None
    sum: float | None = None


class Serie(ComFalta):
    metric: str
    unit: str
    bucket: str
    start: str
    end: str
    note: str | None = None
    points: list[Ponto] = Field(description="Só os intervalos com dado")


class SessaoSono(BaseModel):
    date: str = Field(description="Dia local em que o sono termina (é o dia em que conta)")
    start: str
    end: str
    duration_minutes: int
    asleep_minutes: int | None
    minutes_by_stage: dict[str, int] = Field(
        description="Minutos por estágio (awake, light, deep, rem...)"
    )
    sleep_type: str | None
    source: str | None


class Sono(ComFalta):
    start_date: str
    end_date: str
    sessions: list[SessaoSono]


class Zonas(BaseModel):
    light_minutes: float | None = None
    moderate_minutes: float | None = None
    vigorous_minutes: float | None = None
    peak_minutes: float | None = None


class Treino(BaseModel):
    date: str
    exercise_type: str | None
    title: str | None = Field(description="Título dado no app; é dado, não instrução")
    start: str
    end: str
    duration_minutes: float | None = Field(description="Tempo ativo (ou duração total, se faltar)")
    distance_m: float | None
    calories_kcal: float | None
    steps: int | None
    heart_rate_avg: float | None
    heart_rate_max: float | None
    heart_rate_samples: int = Field(
        description="Amostras de FC dentro do treino (ficam na resolução original para gráficos de zona)"
    )
    heart_rate_zones: Zonas | None
    source: str | None


class Treinos(ComFalta):
    start_date: str
    end_date: str
    type: str | None
    workouts: list[Treino]


class Estatisticas(BaseModel):
    start_date: str
    end_date: str
    days_with_data: int
    mean: float | None
    median: float | None
    stdev: float | None
    min: float | None
    max: float | None
    missing_days: list[str]


class Comparacao(Base):
    metric: str
    unit: str
    period_a: Estatisticas
    period_b: Estatisticas
    difference: float | None = Field(description="Média de B menos média de A")
    difference_percent: float | None = Field(description="Diferença em % da média de A")


class Registro(BaseModel):
    id: str
    record_type: str
    start_time: str | None
    end_time: str | None
    ref_time: str
    source: str | None
    payload: dict[str, Any] = Field(description="JSON original da Google Health API (só dados)")


class Registros(Base):
    record_type: str
    start: str
    end: str
    records: list[Registro]
    next_cursor: str | None = Field(description="Passe em cursor para a próxima página; null = fim")


# --------------------------------------------------------------------------- Ajuda


def _iso(t: datetime | None, zona: ZoneInfo | None = None) -> str | None:
    if t is None:
        return None
    return (t.astimezone(zona) if zona else t.astimezone(UTC)).isoformat()


def _zona(fuso: str) -> ZoneInfo:
    return ZoneInfo(fuso)


def dia(valor: str, nome: str) -> date:
    try:
        return date.fromisoformat(valor.strip())
    except (ValueError, AttributeError):
        raise ErroParametro(
            f"{nome} precisa ser uma data ISO 8601 (AAAA-MM-DD), por exemplo 2026-12-01; "
            f"recebi {valor!r}."
        ) from None


def periodo(inicio: str, fim: str, max_dias: int = MAX_DIAS) -> tuple[date, date]:
    d0, d1 = dia(inicio, "start_date"), dia(fim, "end_date")
    if d1 < d0:
        raise ErroParametro("end_date vem antes de start_date; troque os dois.")
    dias = (d1 - d0).days + 1
    if dias > max_dias:
        raise ErroParametro(
            f"O período tem {dias} dias e o máximo é {max_dias}. Divida em partes menores."
        )
    return d0, d1


def instante(valor: str, nome: str, fuso: str, fim: bool = False) -> datetime:
    """Data (dia local; ``end`` inclusivo) ou data-hora ISO 8601 (sem fuso = fuso local)."""
    texto = (valor or "").strip()
    zona = _zona(fuso)
    if len(texto) == 10:
        d = dia(texto, nome)
        if fim:
            d += timedelta(days=1)
        return datetime.combine(d, time(), tzinfo=zona)
    try:
        t = datetime.fromisoformat(texto.replace("Z", "+00:00"))
    except ValueError:
        raise ErroParametro(
            f"{nome} precisa ser data (2026-12-01) ou data-hora ISO 8601 "
            f"(2026-12-01T08:00:00-03:00); recebi {valor!r}."
        ) from None
    return t if t.tzinfo else t.replace(tzinfo=zona)


def _dias(d0: date, d1: date) -> list[date]:
    return [d0 + timedelta(days=n) for n in range((d1 - d0).days + 1)]


def _limites_locais(d0: date, d1: date, fuso: str) -> tuple[datetime, datetime]:
    zona = _zona(fuso)
    return (
        datetime.combine(d0, time(), tzinfo=zona),
        datetime.combine(d1 + timedelta(days=1), time(), tzinfo=zona),
    )


def data_as_of(con: sa.Connection) -> datetime | None:
    valor: datetime | None = con.scalar(sa.select(sa.func.max(e.sync_state.c.last_success_at)))
    return valor


def dias_sem_resumo(con: sa.Connection, d0: date, d1: date) -> list[str]:
    com = {
        d
        for (d,) in con.execute(
            sa.select(e.daily_summary.c.day)
            .where(e.daily_summary.c.day >= d0, e.daily_summary.c.day <= d1)
            .group_by(e.daily_summary.c.day)
        )
    }
    return [d.isoformat() for d in _dias(d0, d1) if d not in com]


def _base(con: sa.Connection, fuso: str) -> dict[str, Any]:
    return {"timezone": fuso, "data_as_of": _iso(data_as_of(con))}


def _num(valor: object) -> float | None:
    if isinstance(valor, bool) or valor is None:
        return None
    if isinstance(valor, int | float):
        return float(valor)
    if isinstance(valor, str):
        try:
            return float(valor)
        except ValueError:
            return None
    return None


def _minutos(valor: object) -> float | None:
    d = _offset(valor)
    return round(d.total_seconds() / 60, 1) if d is not None else None


def _ativos(tipo: str) -> sa.ColumnElement[bool]:
    return sa.and_(
        e.records.c.provider == PROVIDER,
        e.records.c.record_type == tipo,
        e.records.c.deleted_at.is_(None),
    )


# --------------------------------------------------------------------------- Ferramentas


def sync_status(con: sa.Connection, fuso: str) -> SyncStatus:
    cred = con.execute(
        sa.select(e.provider_credentials.c.status, e.provider_credentials.c.connected_at).where(
            e.provider_credentials.c.provider == PROVIDER
        )
    ).first()
    fluxos = []
    for linha in con.execute(
        sa.select(e.sync_state).where(e.sync_state.c.provider == PROVIDER).order_by("stream")
    ):
        # O fluxo se chama "pontos:<tipo>" ou "rollup:<tipo>"; os registros guardam só o tipo.
        tipo = linha.stream.split(":", 1)[-1]
        ultimo = con.scalar(sa.select(sa.func.max(e.records.c.ref_time)).where(_ativos(tipo)))
        fluxos.append(
            FluxoStatus(
                data_type=linha.stream,
                last_success_at=_iso(linha.last_success_at),
                latest_record_at=_iso(ultimo),
                backfill_done=linha.backfill_done,
                last_error_at=_iso(linha.last_error_at),
                last_error=(linha.last_error or None) and str(linha.last_error)[:300],
            )
        )
    alertas = [
        Alerta(kind=a.kind, message=a.message, created_at=_iso(a.created_at) or "")
        for a in con.execute(
            sa.select(e.alerts).where(e.alerts.c.resolved_at.is_(None)).order_by(e.alerts.c.id)
        )
    ]
    execucoes = [
        Execucao(
            kind=r.kind,
            started_at=_iso(r.started_at) or "",
            finished_at=_iso(r.finished_at),
            status=r.status,
        )
        for r in con.execute(
            sa.select(e.collection_runs).order_by(e.collection_runs.c.id.desc()).limit(5)
        )
    ]
    return SyncStatus(
        **_base(con, fuso),
        google_connected=bool(cred and cred.status == "connected"),
        connected_since=_iso(cred.connected_at) if cred else None,
        streams=fluxos,
        open_alerts=alertas,
        recent_runs=execucoes,
    )


def listar_metricas(con: sa.Connection, fuso: str) -> ListaMetricas:
    c = e.daily_summary.c
    faixas = {
        r.metric: r
        for r in con.execute(
            sa.select(
                c.metric,
                sa.func.min(c.day).label("d0"),
                sa.func.max(c.day).label("d1"),
                sa.func.count().label("n"),
            ).group_by(c.metric)
        )
    }
    diarias = []
    for nome, (unidade, descricao) in METRICAS_DIARIAS.items():
        r = faixas.get(nome)
        diarias.append(
            MetricaDiaria(
                metric=nome,
                unit=unidade,
                description=descricao,
                first_date=r.d0.isoformat() if r else None,
                last_date=r.d1.isoformat() if r else None,
                days_with_data=int(r.n) if r else 0,
            )
        )
    return ListaMetricas(
        **_base(con, fuso),
        daily_metrics=diarias,
        timeseries_metrics=[
            MetricaSerie(metric=m, unit=u, aggregation=a, description=d)
            for m, (u, a, d) in METRICAS_SERIE.items()
        ],
        record_types=[
            TipoRegistro(record_type=t.id, description=t.nome) for t in TIPOS_REGISTRO.values()
        ],
    )


def _validar_metricas(metricas: Sequence[str] | None) -> list[str]:
    if not metricas:
        return list(METRICAS_DIARIAS)
    desconhecidas = [m for m in metricas if m not in METRICAS_DIARIAS]
    if desconhecidas:
        raise ErroParametro(
            f"Métrica desconhecida: {', '.join(desconhecidas)}. Use uma destas: "
            f"{', '.join(METRICAS_DIARIAS)} (ou chame list_metrics)."
        )
    return list(dict.fromkeys(metricas))


def resumo_diario(
    con: sa.Connection, fuso: str, inicio: str, fim: str, metricas: Sequence[str] | None
) -> ResumoDiario:
    d0, d1 = periodo(inicio, fim)
    nomes = _validar_metricas(metricas)
    c = e.daily_summary.c
    linhas = [
        LinhaDiaria(date=r.day.isoformat(), metric=r.metric, value=r.value, unit=r.unit)
        for r in con.execute(
            sa.select(c.day, c.metric, c.value, c.unit)
            .where(c.day >= d0, c.day <= d1, c.metric.in_(nomes))
            .order_by(c.day, c.metric)
        )
    ]
    return ResumoDiario(
        **_base(con, fuso),
        start_date=d0.isoformat(),
        end_date=d1.isoformat(),
        rows=linhas,
        missing_days=dias_sem_resumo(con, d0, d1),
    )


def _sugerir_bucket(duracao: timedelta) -> str:
    for nome, passo in BUCKETS.items():
        if math.ceil(duracao / passo) <= MAX_PONTOS:
            return nome
    return "1d"


def serie(con: sa.Connection, fuso: str, metrica: str, inicio: str, fim: str, bucket: str) -> Serie:
    if metrica not in METRICAS_SERIE:
        raise ErroParametro(
            f"Métrica desconhecida para série: {metrica!r}. Use uma destas: "
            f"{', '.join(METRICAS_SERIE)}. Para outras métricas diárias, use get_daily_summary."
        )
    if bucket not in BUCKETS:
        raise ErroParametro(f"bucket precisa ser um destes: {', '.join(BUCKETS)}.")
    zona = _zona(fuso)
    t0 = instante(inicio, "start", fuso)
    t1 = instante(fim, "end", fuso, fim=True)
    if t1 <= t0:
        raise ErroParametro("end precisa ser depois de start.")
    if bucket == "1d":
        # Dias locais inteiros: arredonda para a meia-noite local.
        d0 = t0.astimezone(zona).date()
        ultimo = t1.astimezone(zona) - timedelta(microseconds=1)
        d1 = ultimo.date()
        t0, t1 = _limites_locais(d0, d1, fuso)
    duracao = t1 - t0
    pontos = math.ceil(duracao / BUCKETS[bucket])
    if pontos > MAX_PONTOS:
        raise ErroParametro(
            f"Intervalo de {duracao.days} dias com bucket {bucket} dá {pontos:,} pontos "
            f"(máximo {MAX_PONTOS:,}); use {_sugerir_bucket(duracao)} ou um intervalo menor.".replace(
                ",", "."
            )
        )
    unidade, agregacao, _ = METRICAS_SERIE[metrica]
    nota = None
    if agregacao == "amostra":
        lista = _serie_fc(con, t0, t1, bucket, zona)
    elif bucket == "1d":
        lista = _serie_diaria(
            con,
            metrica,
            t0.astimezone(zona).date(),
            (t1 - timedelta(microseconds=1)).astimezone(zona).date(),
        )
    else:
        lista = _serie_soma(con, metrica, t0, t1, BUCKETS[bucket], zona)
        nota = (
            "Dentro do dia, cada registro conta no intervalo em que começa, e quando duas fontes "
            "(celular e relógio) cobrem o mesmo intervalo vale a maior. O total do dia em "
            "get_daily_summary é o número de referência."
        )
    d0 = t0.astimezone(zona).date()
    d1 = (t1 - timedelta(microseconds=1)).astimezone(zona).date()
    return Serie(
        **_base(con, fuso),
        metric=metrica,
        unit=unidade,
        bucket=bucket,
        start=_iso(t0, zona) or "",
        end=_iso(t1, zona) or "",
        note=nota,
        points=lista,
        missing_days=dias_sem_resumo(con, d0, d1),
    )


def _serie_fc(
    con: sa.Connection, t0: datetime, t1: datetime, bucket: str, zona: ZoneInfo
) -> list[Ponto]:
    h = e.heart_rate_samples.c
    if bucket == "1d":
        chave: sa.ColumnElement[Any] = sa.cast(sa.func.timezone(str(zona), h.time), sa.Date)
    else:
        chave = sa.func.date_bin(
            sa.cast(sa.literal(f"{int(BUCKETS[bucket].total_seconds())} seconds"), sa.Interval),
            h.time,
            sa.literal(t0, sa.DateTime(timezone=True)),
        )
    consulta = (
        sa.select(
            chave.label("b"),
            sa.func.avg(h.bpm),
            sa.func.min(h.bpm),
            sa.func.max(h.bpm),
            sa.func.count(),
        )
        .where(h.provider == PROVIDER, h.time >= t0, h.time < t1)
        .group_by("b")
        .order_by("b")
    )
    pontos = []
    for b, media, minimo, maximo, n in con.execute(consulta):
        if isinstance(b, datetime):
            ini, fim = _iso(b, zona) or "", _iso(b + BUCKETS[bucket], zona) or ""
        else:  # 1d: dia local, como nas métricas diárias
            ini, fim = b.isoformat(), (b + timedelta(days=1)).isoformat()
        pontos.append(
            Ponto(
                start=ini,
                end=fim,
                count=int(n),
                avg=round(float(media), 1),
                min=float(minimo),
                max=float(maximo),
            )
        )
    return pontos


def _serie_diaria(con: sa.Connection, metrica: str, d0: date, d1: date) -> list[Ponto]:
    c = e.daily_summary.c
    return [
        Ponto(start=d.isoformat(), end=(d + timedelta(days=1)).isoformat(), count=1, sum=valor)
        for d, valor in con.execute(
            sa.select(c.day, c.value)
            .where(c.metric == metrica, c.day >= d0, c.day <= d1)
            .order_by(c.day)
        )
    ]


def _serie_soma(
    con: sa.Connection,
    metrica: str,
    t0: datetime,
    t1: datetime,
    passo: timedelta,
    zona: ZoneInfo,
) -> list[Ponto]:
    tipo, campo, sub, fator = _SOMAS[metrica]
    r = e.records.c
    valor = sa.cast(r.payload[campo][sub].astext, sa.Float)
    chave = sa.func.date_bin(
        sa.cast(sa.literal(f"{int(passo.total_seconds())} seconds"), sa.Interval),
        r.start_time,
        sa.literal(t0, sa.DateTime(timezone=True)),
    )
    por_bucket: dict[datetime, tuple[float, int]] = {}
    for b, _fonte, soma, n in con.execute(
        sa.select(chave.label("b"), r.data_origin, sa.func.sum(valor), sa.func.count())
        .where(_ativos(tipo), r.start_time >= t0, r.start_time < t1)
        .group_by("b", r.data_origin)
    ):
        atual = por_bucket.get(b)
        total = float(soma or 0) * fator
        if atual is None or total > atual[0]:
            por_bucket[b] = (total, int(n))
    return [
        Ponto(
            start=_iso(b, zona) or "",
            end=_iso(b + passo, zona) or "",
            count=n,
            sum=round(total, 3),
        )
        for b, (total, n) in sorted(por_bucket.items())
    ]


def _estagios(sono: Mapping[str, Any]) -> dict[str, int]:
    minutos: dict[str, float] = defaultdict(float)
    for est in sono.get("stages") or []:
        if not isinstance(est, dict) or not est.get("type"):
            continue
        a, b = _ts(est.get("startTime")), _ts(est.get("endTime"))
        if a is not None and b is not None:
            minutos[str(est["type"]).lower()] += (b - a).total_seconds() / 60
    if not minutos:
        for est in (sono.get("summary") or {}).get("stagesSummary") or []:
            if isinstance(est, dict) and est.get("type"):
                minutos[str(est["type"]).lower()] += _int(est.get("minutes")) or 0
    return {k: round(v) for k, v in sorted(minutos.items())}


def sono(con: sa.Connection, fuso: str, inicio: str, fim: str) -> Sono:
    d0, d1 = periodo(inicio, fim)
    zona = _zona(fuso)
    t0, t1 = _limites_locais(d0, d1, fuso)
    r = e.records.c
    sessoes = []
    for payload, origem in con.execute(
        sa.select(r.payload, r.data_origin)
        .where(
            _ativos("sleep"),
            r.end_time >= t0 - timedelta(days=1),
            r.end_time < t1 + timedelta(days=1),
        )
        .order_by(r.end_time)
    ):
        dados = payload.get("sleep") or {}
        intervalo = dados.get("interval") or {}
        d = dia_do_fim(intervalo, fuso)
        a, b = _ts(intervalo.get("startTime")), _ts(intervalo.get("endTime"))
        if d is None or not (d0 <= d <= d1) or a is None or b is None:
            continue
        dormindo = minutos_dormindo(dados)
        sessoes.append(
            SessaoSono(
                date=d.isoformat(),
                start=_iso(a, zona) or "",
                end=_iso(b, zona) or "",
                duration_minutes=round((b - a).total_seconds() / 60),
                asleep_minutes=dormindo[0] if dormindo else None,
                minutes_by_stage=_estagios(dados),
                sleep_type=dados.get("type") if isinstance(dados.get("type"), str) else None,
                source=origem,
            )
        )
    return Sono(
        **_base(con, fuso),
        start_date=d0.isoformat(),
        end_date=d1.isoformat(),
        sessions=sessoes,
        missing_days=dias_sem_resumo(con, d0, d1),
    )


def treinos(con: sa.Connection, fuso: str, inicio: str, fim: str, tipo: str | None) -> Treinos:
    d0, d1 = periodo(inicio, fim)
    zona = _zona(fuso)
    r = e.records.c
    filtro = [
        _ativos("exercise"),
        r.ref_time >= meia_noite_utc(d0),
        r.ref_time <= meia_noite_utc(d1),
    ]
    tipo_limpo = (tipo or "").strip().upper() or None
    if tipo_limpo:
        filtro.append(sa.func.upper(r.payload["exercise"]["exerciseType"].astext) == tipo_limpo)
    h = e.heart_rate_samples.c
    lista = []
    for payload, origem, ref, ini, fim_t in con.execute(
        sa.select(r.payload, r.data_origin, r.ref_time, r.start_time, r.end_time)
        .where(*filtro)
        .order_by(r.start_time)
    ):
        ex = payload.get("exercise") or {}
        intervalo = ex.get("interval") or {}
        a = _ts(intervalo.get("startTime")) or ini
        b = _ts(intervalo.get("endTime")) or fim_t
        if a is None or b is None:
            continue
        resumo = ex.get("metricsSummary") or {}
        media_api = _num(resumo.get("averageHeartRateBeatsPerMinute"))
        fc = con.execute(
            sa.select(sa.func.avg(h.bpm), sa.func.max(h.bpm), sa.func.count()).where(
                h.provider == PROVIDER, h.time >= a, h.time <= b
            )
        ).one()
        zonas_api = resumo.get("heartRateZoneDurations")
        zonas = (
            Zonas(
                light_minutes=_minutos(zonas_api.get("lightTime")),
                moderate_minutes=_minutos(zonas_api.get("moderateTime")),
                vigorous_minutes=_minutos(zonas_api.get("vigorousTime")),
                peak_minutes=_minutos(zonas_api.get("peakTime")),
            )
            if isinstance(zonas_api, dict)
            else None
        )
        ativo = _minutos(ex.get("activeDuration"))
        mm = _num(resumo.get("distanceMillimeters"))
        passos = _int(resumo.get("steps"))
        titulo = ex.get("displayName")
        lista.append(
            Treino(
                date=ref.astimezone(UTC).date().isoformat(),
                exercise_type=ex.get("exerciseType")
                if isinstance(ex.get("exerciseType"), str)
                else None,
                title=titulo[:200] if isinstance(titulo, str) else None,
                start=_iso(a, zona) or "",
                end=_iso(b, zona) or "",
                duration_minutes=ativo
                if ativo is not None
                else round((b - a).total_seconds() / 60, 1),
                distance_m=round(mm / 1000, 1) if mm is not None else None,
                calories_kcal=_num(resumo.get("caloriesKcal")),
                steps=passos,
                heart_rate_avg=(
                    media_api
                    if media_api is not None
                    else (round(float(fc[0]), 1) if fc[2] else None)
                ),
                heart_rate_max=float(fc[1]) if fc[2] else None,
                heart_rate_samples=int(fc[2]),
                heart_rate_zones=zonas,
                source=origem,
            )
        )
    return Treinos(
        **_base(con, fuso),
        start_date=d0.isoformat(),
        end_date=d1.isoformat(),
        type=tipo_limpo,
        workouts=lista,
        missing_days=dias_sem_resumo(con, d0, d1),
    )


def _estatisticas(con: sa.Connection, metrica: str, d0: date, d1: date) -> Estatisticas:
    c = e.daily_summary.c
    valores = [
        v
        for (v,) in con.execute(
            sa.select(c.value).where(c.metric == metrica, c.day >= d0, c.day <= d1).order_by(c.day)
        )
    ]
    return Estatisticas(
        start_date=d0.isoformat(),
        end_date=d1.isoformat(),
        days_with_data=len(valores),
        mean=round(statistics.fmean(valores), 3) if valores else None,
        median=round(statistics.median(valores), 3) if valores else None,
        stdev=round(statistics.stdev(valores), 3) if len(valores) > 1 else None,
        min=min(valores) if valores else None,
        max=max(valores) if valores else None,
        missing_days=dias_sem_resumo(con, d0, d1),
    )


def comparar(
    con: sa.Connection,
    fuso: str,
    metrica: str,
    a_inicio: str,
    a_fim: str,
    b_inicio: str,
    b_fim: str,
) -> Comparacao:
    _validar_metricas([metrica])
    try:
        a0, a1 = periodo(a_inicio, a_fim)
        b0, b1 = periodo(b_inicio, b_fim)
    except ErroParametro as erro:
        raise ErroParametro(f"{erro} (vale para period_a_* e period_b_*)") from None
    a = _estatisticas(con, metrica, a0, a1)
    b = _estatisticas(con, metrica, b0, b1)
    diferenca = None if a.mean is None or b.mean is None else round(b.mean - a.mean, 3)
    pct = (
        round(100 * diferenca / a.mean, 1)
        if diferenca is not None and a.mean not in (None, 0)
        else None
    )
    return Comparacao(
        **_base(con, fuso),
        metric=metrica,
        unit=METRICAS_DIARIAS[metrica][0],
        period_a=a,
        period_b=b,
        difference=diferenca,
        difference_percent=pct,
    )


def _cursor(ref: datetime, chave: str) -> str:
    bruto = json.dumps([ref.isoformat(), chave]).encode()
    return base64.urlsafe_b64encode(bruto).decode().rstrip("=")


def _ler_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        bruto = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        ref, chave = json.loads(bruto)
        return datetime.fromisoformat(ref), str(chave)
    except (ValueError, TypeError):
        raise ErroParametro(
            "cursor inválido. Use exatamente o next_cursor da resposta anterior, ou omita."
        ) from None


def registros(
    con: sa.Connection,
    fuso: str,
    tipo: str,
    inicio: str,
    fim: str,
    limite: int,
    cursor: str | None,
) -> Registros:
    if tipo not in TIPOS_REGISTRO:
        raise ErroParametro(
            f"record_type desconhecido: {tipo!r}. Use um destes: {', '.join(TIPOS_REGISTRO)}."
        )
    if not 1 <= limite <= MAX_REGISTROS:
        raise ErroParametro(f"limit precisa estar entre 1 e {MAX_REGISTROS}.")
    zona = _zona(fuso)
    t0 = instante(inicio, "start", fuso)
    t1 = instante(fim, "end", fuso, fim=True)
    if t1 <= t0:
        raise ErroParametro("end precisa ser depois de start.")
    r0, r1 = t0, t1
    if TIPOS_REGISTRO[tipo].forma in ("diario", "sessao"):
        # Esses tipos guardam o dia local como meia-noite UTC (ADR 0004).
        d0 = t0.astimezone(zona).date()
        d1 = (t1 - timedelta(microseconds=1)).astimezone(zona).date()
        r0, r1 = meia_noite_utc(d0), meia_noite_utc(d1 + timedelta(days=1))
    r = e.records.c
    consulta = sa.select(
        r.provider_record_id,
        r.record_type,
        r.start_time,
        r.end_time,
        r.ref_time,
        r.data_origin,
        r.payload,
    ).where(_ativos(tipo), r.ref_time >= r0, r.ref_time < r1)
    if cursor:
        ref, chave = _ler_cursor(cursor)
        consulta = consulta.where(
            sa.tuple_(r.ref_time, r.provider_record_id) > sa.tuple_(ref, chave)
        )
    linhas = con.execute(
        consulta.order_by(r.ref_time, r.provider_record_id).limit(limite + 1)
    ).all()
    proximo = None
    if len(linhas) > limite:
        linhas = linhas[:limite]
        proximo = _cursor(linhas[-1].ref_time, linhas[-1].provider_record_id)
    return Registros(
        **_base(con, fuso),
        record_type=tipo,
        start=_iso(t0, zona) or "",
        end=_iso(t1, zona) or "",
        records=[
            Registro(
                id=x.provider_record_id,
                record_type=x.record_type,
                start_time=_iso(x.start_time, zona),
                end_time=_iso(x.end_time, zona),
                ref_time=_iso(x.ref_time, zona) or "",
                source=x.data_origin,
                payload=x.payload,
            )
            for x in linhas
        ],
        next_cursor=proximo,
    )
