"""Do JSON da Google Health API para linhas do banco.

Nada aqui fala com a rede ou com o banco. O payload original vai inteiro para
``records.payload``, inclusive campos que este código não conhece (regra da spec:
"resposta com campo desconhecido: guardar no payload e seguir").
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..fase0.google_health import (
    CATALOGO,
    TipoDado,
    _data,
    _int,
    _offset,
    _ts,
    descrever_fonte,
    tempos_do_ponto,
)

PROVIDER = "google_health"

_POR_ID = {t.id: t for t in CATALOGO}


def tipo_por_id(id_: str) -> TipoDado:
    try:
        return _POR_ID[id_]
    except KeyError as e:
        raise ValueError(
            f"Tipo desconhecido: {id_}. Conhecidos: {', '.join(sorted(_POR_ID))}."
        ) from e


def hash_payload(payload: Any) -> str:
    """SHA-256 do JSON canônico (chaves ordenadas): a ordem dos campos não conta."""
    canonico = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonico.encode()).hexdigest()


def meia_noite_utc(d: date) -> datetime:
    return datetime.combine(d, time(), tzinfo=UTC)


# --------------------------------------------------------------------------- Janelas


@dataclass(frozen=True)
class Janela:
    """Intervalo de tempo [inicio, fim), sempre em UTC."""

    inicio: datetime
    fim: datetime

    @classmethod
    def de_dias(cls, inicio: date, fim: date) -> Janela:
        return cls(meia_noite_utc(inicio), meia_noite_utc(fim))

    def dias(self) -> tuple[date, date]:
        """[d0, d1) em datas: piso do início e teto do fim (em UTC)."""
        d0 = self.inicio.astimezone(UTC).date()
        fim = self.fim.astimezone(UTC)
        d1 = fim.date() if fim.timetz() == time(tzinfo=UTC) else fim.date() + timedelta(days=1)
        return d0, max(d1, d0 + timedelta(days=1))


def _rfc3339(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _por_data(tipo: TipoDado) -> bool:
    return tipo.forma in ("diario", "sessao")


def filtro(tipo: TipoDado, janela: Janela) -> str:
    """Filtro AIP-160 de ``dataPoints.list`` para a janela.

    Tipos diários e sessões filtram por data civil; os outros, por instante.
    """
    c = tipo.campo_filtro
    if _por_data(tipo):
        d0, d1 = (d.isoformat() for d in janela.dias())
        campo = f"{c}.date" if tipo.forma == "diario" else f"{c}.interval.civil_start_time"
        return f'{campo} >= "{d0}" AND {campo} < "{d1}"'
    t0, t1 = _rfc3339(janela.inicio), _rfc3339(janela.fim)
    match tipo.forma:
        case "intervalo":
            campo = f"{c}.interval.start_time"
        case "amostra":
            campo = f"{c}.sample_time.physical_time"
        case "sono":
            campo = f"{c}.interval.end_time"
        case _:
            raise ValueError(f"{tipo.id} só aceita dailyRollUp")
    return f'{campo} >= "{t0}" AND {campo} < "{t1}"'


def faixa_ref(tipo: TipoDado, janela: Janela) -> tuple[datetime, datetime]:
    """A faixa de ``records.ref_time`` que o mesmo filtro cobre.

    A reconciliação só apaga registros dentro desta faixa, para nunca apagar algo que a
    leitura não tinha como devolver.
    """
    if _por_data(tipo):
        d0, d1 = janela.dias()
        return meia_noite_utc(d0), meia_noite_utc(d1)
    return janela.inicio, janela.fim


# --------------------------------------------------------------------------- Registros


@dataclass(frozen=True)
class Registro:
    provider_record_id: str
    record_type: str
    start_time: datetime | None
    end_time: datetime | None
    ref_time: datetime
    zone_offset_s: int | None
    data_origin: str
    last_modified: datetime | None
    payload: dict[str, Any]
    payload_hash: str
    amostras_fc: tuple[tuple[datetime, int], ...] = ()
    estagios: tuple[tuple[datetime, datetime, str], ...] = field(default=())

    def dias_locais(self, fuso: str) -> set[date]:
        """Dias locais que este registro toca: do início ao fim, e o dia da referência."""
        return dias_tocados(self.start_time, self.end_time, self.ref_time, fuso)


def dias_tocados(
    inicio: datetime | None, fim: datetime | None, ref: datetime | None, fuso: str
) -> set[date]:
    zona = ZoneInfo(fuso)
    dias: set[date] = set()
    if ref is not None:
        dias.add(ref.astimezone(zona).date())
        dias.add(ref.astimezone(UTC).date())  # tipos diários guardam a data em meia-noite UTC
    if inicio is not None and fim is not None and fim >= inicio:
        d = inicio.astimezone(zona).date()
        ultimo = fim.astimezone(zona).date()
        while d <= ultimo and len(dias) < 40:
            dias.add(d)
            d += timedelta(days=1)
    elif inicio is not None:
        dias.add(inicio.astimezone(zona).date())
    return dias


def _ref_time(
    tipo: TipoDado,
    dados: Mapping[str, Any],
    inicio: datetime | None,
    fim: datetime | None,
    fuso: str,
) -> datetime | None:
    match tipo.forma:
        case "intervalo" | "amostra":
            return inicio
        case "sono":
            return fim
        case "diario":
            d = _data(dados.get("date"))
            return meia_noite_utc(d) if d else None
        case "sessao":
            intervalo = dados.get("interval") or {}
            d = _data((intervalo.get("civilStartTime") or {}).get("date"))
            if d is None and inicio is not None:
                offset = _offset(intervalo.get("startUtcOffset"))
                local = inicio + offset if offset is not None else inicio.astimezone(ZoneInfo(fuso))
                d = local.date()
            return meia_noite_utc(d) if d else None
        case _:
            return None


def _zone_offset(dados: Mapping[str, Any]) -> int | None:
    for valor in (
        (dados.get("interval") or {}).get("startUtcOffset"),
        (dados.get("sampleTime") or {}).get("utcOffset"),
    ):
        offset = _offset(valor)
        if offset is not None:
            return int(offset.total_seconds())
    return None


def chave_composta(
    tipo_id: str, inicio: datetime | None, ref: datetime, fonte: Mapping[str, Any] | None
) -> str:
    """Chave de um ponto sem ``name``: tipo, início e fonte.

    O fim fica de fora de propósito. O celular grava um intervalo "em andamento" e vai
    esticando o fim a cada sincronização; com o fim na chave, cada versão virava uma
    linha nova (visto no aparelho real em 16/12/2026). Mesmo início e mesma fonte é o
    mesmo ponto, e a versão mais longa vence (``normalizar_pontos``).
    """
    partes = [
        tipo_id,
        (inicio or ref).astimezone(UTC).isoformat(),
        json.dumps(fonte or {}, sort_keys=True, separators=(",", ":")),
    ]
    return "k:" + hashlib.sha256("|".join(partes).encode()).hexdigest()[:40]


def _chave(tipo: TipoDado, ponto: Mapping[str, Any], inicio: datetime | None, ref: datetime) -> str:
    """O ``name`` da API quando existe; senão, :func:`chave_composta`."""
    nome = ponto.get("name")
    if isinstance(nome, str) and nome:
        return nome
    fonte = ponto.get("dataSource")
    return chave_composta(tipo.id, inicio, ref, fonte if isinstance(fonte, dict) else None)


def normalizar_ponto(tipo: TipoDado, ponto: Mapping[str, Any], fuso: str) -> Registro | None:
    """Um DataPoint vira um :class:`Registro`, ou ``None`` se faltar o tempo do filtro."""
    dados = ponto.get(tipo.campo)
    if not isinstance(dados, dict):
        return None
    inicio, fim = tempos_do_ponto(tipo, ponto)
    ref = _ref_time(tipo, dados, inicio, fim, fuso)
    if ref is None:
        return None
    payload = dict(ponto)
    amostras: tuple[tuple[datetime, int], ...] = ()
    if tipo.id == "heart-rate" and inicio is not None:
        bpm = _int(dados.get("beatsPerMinute"))
        if bpm is not None and 1 <= bpm <= 300:
            amostras = ((inicio, bpm),)
    estagios: list[tuple[datetime, datetime, str]] = []
    if tipo.id == "sleep":
        vistos: set[datetime] = set()
        for e in dados.get("stages") or []:
            if not isinstance(e, dict):
                continue
            e0, e1 = _ts(e.get("startTime")), _ts(e.get("endTime"))
            if e0 is None or e1 is None or e0 in vistos:
                continue
            vistos.add(e0)
            estagios.append((e0, e1, str(e.get("type") or "UNKNOWN")))
    return Registro(
        provider_record_id=_chave(tipo, ponto, inicio, ref),
        record_type=tipo.id,
        start_time=inicio,
        end_time=fim,
        ref_time=ref,
        zone_offset_s=_zone_offset(dados),
        data_origin=descrever_fonte(ponto),
        last_modified=_ts(dados.get("updateTime")),
        payload=payload,
        payload_hash=hash_payload(payload),
        amostras_fc=amostras,
        estagios=tuple(estagios),
    )


def _mais_nova(r: Registro) -> tuple[datetime, datetime]:
    piso = datetime.min.replace(tzinfo=UTC)
    return (r.end_time or piso, r.last_modified or piso)


def normalizar_pontos(
    tipo: TipoDado, pontos: Sequence[Mapping[str, Any]], fuso: str
) -> tuple[list[Registro], int]:
    """Registros válidos, sem chave repetida, e quantos foram descartados.

    Com a mesma chave, vence a versão que termina mais tarde (um intervalo em andamento
    só cresce); no empate, a modificada por último; no empate, a última da leitura.
    """
    por_chave: dict[str, Registro] = {}
    descartados = 0
    for p in pontos:
        r = normalizar_ponto(tipo, p, fuso)
        if r is None:
            descartados += 1
            continue
        atual = por_chave.get(r.provider_record_id)
        if atual is None or _mais_nova(r) >= _mais_nova(atual):
            por_chave[r.provider_record_id] = r
    return list(por_chave.values()), descartados


# --------------------------------------------------------------------------- Rollups


@dataclass(frozen=True)
class RollupDia:
    data_type: str
    day: date
    payload: dict[str, Any]
    payload_hash: str
    com_valor: bool


def normalizar_rollups(tipo: TipoDado, rollups: Sequence[Mapping[str, Any]]) -> list[RollupDia]:
    por_dia: dict[date, RollupDia] = {}
    for r in rollups:
        d = _data((r.get("civilStartTime") or {}).get("date"))
        if d is None:
            continue
        payload = dict(r)
        por_dia[d] = RollupDia(
            tipo.id, d, payload, hash_payload(payload), com_valor=bool(r.get(tipo.campo))
        )
    return [por_dia[d] for d in sorted(por_dia)]
