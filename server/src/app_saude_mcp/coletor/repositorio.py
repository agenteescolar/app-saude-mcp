"""Escritas e leituras do coletor no Postgres.

Regras de escrita (spec, "Modelo de dados"):

- Upsert por ``(provider, provider_record_id)``. Uma linha só muda quando o conteúdo
  muda (``payload_hash``) ou quando volta depois de apagada; repetir a coleta não
  reescreve nada. Uma versão com ``last_modified`` mais velho nunca sobrescreve uma
  mais nova.
- Apagamento é lógico (``deleted_at``) e as tabelas derivadas acompanham.
- Cada linha que muda marca os dias locais que toca em ``dirty_days``, na mesma
  transação; o ``daily_summary`` é recalculado depois, em outra transação.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, insert

from ..cripto import Envelope, cifrar, decifrar
from ..db import esquema as e
from .normalizar import PROVIDER, Registro, RollupDia, dias_tocados

_LOTE = 1000


def _lotes[T](itens: Sequence[T], tamanho: int = _LOTE) -> Iterable[Sequence[T]]:
    for i in range(0, len(itens), tamanho):
        yield itens[i : i + tamanho]


# --------------------------------------------------------------------------- Registros


def gravar_registros(
    con: sa.Connection, registros: Sequence[Registro], fuso: str, agora: datetime
) -> set[date]:
    """Upsert idempotente. Devolve os dias locais que mudaram."""
    if not registros:
        return set()
    dias: set[date] = set()
    # Registros com id próprio da API (sono, exercício) podem mudar de horário: os dias
    # antigos também precisam de recálculo.
    nomeados = [
        r.provider_record_id for r in registros if not r.provider_record_id.startswith("k:")
    ]
    antigos: dict[str, tuple[datetime | None, datetime | None, datetime]] = {}
    for lote in _lotes(nomeados):
        for linha in con.execute(
            sa.select(
                e.records.c.provider_record_id,
                e.records.c.start_time,
                e.records.c.end_time,
                e.records.c.ref_time,
            ).where(
                e.records.c.provider == PROVIDER,
                e.records.c.provider_record_id.in_(lote),
            )
        ):
            antigos[linha.provider_record_id] = (linha.start_time, linha.end_time, linha.ref_time)

    mudaram: list[Registro] = []
    por_chave = {r.provider_record_id: r for r in registros}
    for bloco in _lotes(registros):
        base = insert(e.records).values(
            [
                {
                    "provider": PROVIDER,
                    "provider_record_id": r.provider_record_id,
                    "record_type": r.record_type,
                    "start_time": r.start_time,
                    "end_time": r.end_time,
                    "ref_time": r.ref_time,
                    "zone_offset_s": r.zone_offset_s,
                    "data_origin": r.data_origin,
                    "last_modified": r.last_modified,
                    "payload": r.payload,
                    "payload_hash": r.payload_hash,
                    "ingested_at": agora,
                    "updated_at": agora,
                }
                for r in bloco
            ]
        )
        novo = base.excluded
        stmt = base.on_conflict_do_update(
            index_elements=[e.records.c.provider, e.records.c.provider_record_id],
            set_={
                "record_type": novo.record_type,
                "start_time": novo.start_time,
                "end_time": novo.end_time,
                "ref_time": novo.ref_time,
                "zone_offset_s": novo.zone_offset_s,
                "data_origin": novo.data_origin,
                "last_modified": novo.last_modified,
                "payload": novo.payload,
                "payload_hash": novo.payload_hash,
                "deleted_at": None,
                "updated_at": agora,
            },
            where=sa.and_(
                sa.or_(
                    e.records.c.payload_hash != novo.payload_hash,
                    e.records.c.deleted_at.is_not(None),
                ),
                sa.or_(
                    novo.last_modified.is_(None),
                    e.records.c.last_modified.is_(None),
                    novo.last_modified >= e.records.c.last_modified,
                ),
            ),
        ).returning(e.records.c.provider_record_id)
        mudaram += [por_chave[linha[0]] for linha in con.execute(stmt)]

    if not mudaram:
        return dias
    chaves = [r.provider_record_id for r in mudaram]
    _apagar_derivados(con, chaves)
    amostras = [
        {"provider": PROVIDER, "provider_record_id": r.provider_record_id, "time": t, "bpm": bpm}
        for r in mudaram
        for t, bpm in r.amostras_fc
    ]
    for lote_a in _lotes(amostras):
        con.execute(insert(e.heart_rate_samples).values(list(lote_a)))
    estagios = [
        {
            "provider": PROVIDER,
            "provider_record_id": r.provider_record_id,
            "start_time": t0,
            "end_time": t1,
            "stage": tipo,
        }
        for r in mudaram
        for t0, t1, tipo in r.estagios
    ]
    for lote_e in _lotes(estagios):
        con.execute(insert(e.sleep_stages).values(list(lote_e)))
    for r in mudaram:
        dias |= r.dias_locais(fuso)
        if r.provider_record_id in antigos:
            dias |= dias_tocados(*antigos[r.provider_record_id], fuso)
    marcar_dias(con, dias)
    return dias


def _apagar_derivados(con: sa.Connection, chaves: Sequence[str]) -> None:
    for lote in _lotes(chaves):
        for tabela in (e.heart_rate_samples, e.sleep_stages):
            con.execute(
                sa.delete(tabela).where(
                    tabela.c.provider == PROVIDER, tabela.c.provider_record_id.in_(lote)
                )
            )


def contar_ativos(con: sa.Connection, record_type: str, faixa: tuple[datetime, datetime]) -> int:
    return int(
        con.scalar(
            sa.select(sa.func.count())
            .select_from(e.records)
            .where(
                e.records.c.provider == PROVIDER,
                e.records.c.record_type == record_type,
                e.records.c.ref_time >= faixa[0],
                e.records.c.ref_time < faixa[1],
                e.records.c.deleted_at.is_(None),
            )
        )
        or 0
    )


def apagar_ausentes(
    con: sa.Connection,
    record_type: str,
    faixa: tuple[datetime, datetime],
    presentes: Sequence[str],
    fuso: str,
    agora: datetime,
) -> int:
    """Apaga (logicamente) os registros da faixa que a API não devolveu mais."""
    stmt = (
        sa.update(e.records)
        .where(
            e.records.c.provider == PROVIDER,
            e.records.c.record_type == record_type,
            e.records.c.ref_time >= faixa[0],
            e.records.c.ref_time < faixa[1],
            e.records.c.deleted_at.is_(None),
            e.records.c.provider_record_id
            != sa.all_(sa.bindparam("presentes", list(presentes), type_=ARRAY(sa.Text))),
        )
        .values(deleted_at=agora, updated_at=agora)
        .returning(
            e.records.c.provider_record_id,
            e.records.c.start_time,
            e.records.c.end_time,
            e.records.c.ref_time,
        )
    )
    apagados = list(con.execute(stmt))
    if not apagados:
        return 0
    _apagar_derivados(con, [a.provider_record_id for a in apagados])
    dias: set[date] = set()
    for a in apagados:
        dias |= dias_tocados(a.start_time, a.end_time, a.ref_time, fuso)
    marcar_dias(con, dias)
    return len(apagados)


# --------------------------------------------------------------------------- Rollups


def gravar_rollups(con: sa.Connection, itens: Sequence[RollupDia], agora: datetime) -> set[date]:
    if not itens:
        return set()
    base = insert(e.daily_rollups).values(
        [
            {
                "provider": PROVIDER,
                "data_type": r.data_type,
                "day": r.day,
                "payload": r.payload,
                "payload_hash": r.payload_hash,
                "fetched_at": agora,
                "updated_at": agora,
            }
            for r in itens
        ]
    )
    stmt = base.on_conflict_do_update(
        index_elements=[
            e.daily_rollups.c.provider,
            e.daily_rollups.c.data_type,
            e.daily_rollups.c.day,
        ],
        set_={
            "payload": base.excluded.payload,
            "payload_hash": base.excluded.payload_hash,
            "updated_at": agora,
        },
        where=e.daily_rollups.c.payload_hash != base.excluded.payload_hash,
    ).returning(e.daily_rollups.c.day)
    dias = {linha[0] for linha in con.execute(stmt)}
    marcar_dias(con, dias)
    return dias


def marcar_dias(con: sa.Connection, dias: Iterable[date]) -> None:
    valores = [{"day": d} for d in sorted(set(dias))]
    if valores:
        con.execute(insert(e.dirty_days).values(valores).on_conflict_do_nothing())


# --------------------------------------------------------------------------- Estado


@dataclass
class Estado:
    stream: str
    incremental_cursor: datetime | None
    backfill_anchor: date | None
    backfill_cursor: date | None
    backfill_empty_windows: int
    backfill_done: bool
    last_reconciled_at: datetime | None
    last_success_at: datetime | None
    last_error: str | None


def estado(con: sa.Connection, stream: str, travar: bool = False) -> Estado:
    con.execute(
        insert(e.sync_state).values(provider=PROVIDER, stream=stream).on_conflict_do_nothing()
    )
    consulta = sa.select(e.sync_state).where(
        e.sync_state.c.provider == PROVIDER, e.sync_state.c.stream == stream
    )
    if travar:
        consulta = consulta.with_for_update()
    linha = con.execute(consulta).one()
    return Estado(
        stream=stream,
        incremental_cursor=linha.incremental_cursor,
        backfill_anchor=linha.backfill_anchor,
        backfill_cursor=linha.backfill_cursor,
        backfill_empty_windows=linha.backfill_empty_windows,
        backfill_done=linha.backfill_done,
        last_reconciled_at=linha.last_reconciled_at,
        last_success_at=linha.last_success_at,
        last_error=linha.last_error,
    )


def atualizar_estado(con: sa.Connection, stream: str, agora: datetime, **valores: Any) -> None:
    con.execute(
        sa.update(e.sync_state)
        .where(e.sync_state.c.provider == PROVIDER, e.sync_state.c.stream == stream)
        .values(updated_at=agora, **valores)
    )


def registrar_erro(con: sa.Connection, stream: str, mensagem: str, agora: datetime) -> None:
    estado(con, stream)
    atualizar_estado(con, stream, agora, last_error=mensagem[:500], last_error_at=agora)


# --------------------------------------------------------------------------- Credencial


class GoogleDesconectado(Exception):
    """Não há credencial válida; a coleta não chama a API."""


def salvar_credencial(
    con: sa.Connection, refresh_token: str, escopo: str, mestra: bytes, agora: datetime
) -> None:
    env = cifrar(refresh_token, mestra)
    valores = {
        "status": "connected",
        "refresh_token_ct": env.texto_cifrado,
        "data_key_ct": env.chave_de_dados_cifrada,
        "scope": escopo,
        "connected_at": agora,
        "disconnected_at": None,
        "disconnect_reason": None,
        "updated_at": agora,
    }
    stmt = insert(e.provider_credentials).values(provider=PROVIDER, **valores)
    con.execute(stmt.on_conflict_do_update(index_elements=["provider"], set_=valores))


def carregar_refresh_token(con: sa.Connection, mestra: bytes) -> str:
    linha = con.execute(
        sa.select(e.provider_credentials).where(e.provider_credentials.c.provider == PROVIDER)
    ).one_or_none()
    if linha is None:
        raise GoogleDesconectado("Google ainda não conectado. Rode: uv run coletor conectar")
    if linha.status != "connected" or not linha.refresh_token_ct or not linha.data_key_ct:
        raise GoogleDesconectado(
            f"Google desconectado ({linha.disconnect_reason or 'sem motivo'}). "
            "Rode: uv run coletor conectar"
        )
    return decifrar(Envelope(linha.refresh_token_ct, linha.data_key_ct), mestra)


def marcar_desconectado(con: sa.Connection, motivo: str, agora: datetime) -> None:
    con.execute(
        sa.update(e.provider_credentials)
        .where(e.provider_credentials.c.provider == PROVIDER)
        .values(
            status="disconnected",
            refresh_token_ct=None,
            data_key_ct=None,
            disconnected_at=agora,
            disconnect_reason=motivo,
            updated_at=agora,
        )
    )


def conectado_desde(con: sa.Connection) -> datetime | None:
    valor: datetime | None = con.scalar(
        sa.select(e.provider_credentials.c.connected_at).where(
            e.provider_credentials.c.provider == PROVIDER,
            e.provider_credentials.c.status == "connected",
        )
    )
    return valor


# --------------------------------------------------------------------------- Alertas


def abrir_alerta(con: sa.Connection, kind: str, mensagem: str, agora: datetime) -> bool:
    """Abre um alerta se não houver outro aberto do mesmo tipo. Devolve se abriu."""
    stmt = (
        insert(e.alerts)
        .values(kind=kind, message=mensagem, created_at=agora)
        .on_conflict_do_nothing(
            index_elements=["kind"], index_where=e.alerts.c.resolved_at.is_(None)
        )
        .returning(e.alerts.c.id)
    )
    return con.execute(stmt).first() is not None


def marcar_notificado(con: sa.Connection, kind: str, agora: datetime) -> None:
    con.execute(
        sa.update(e.alerts)
        .where(e.alerts.c.kind == kind, e.alerts.c.resolved_at.is_(None))
        .values(notified_at=agora)
    )


def resolver_alerta(con: sa.Connection, kind: str, agora: datetime) -> None:
    con.execute(
        sa.update(e.alerts)
        .where(e.alerts.c.kind == kind, e.alerts.c.resolved_at.is_(None))
        .values(resolved_at=agora)
    )


def ultimo_dado_novo(con: sa.Connection) -> datetime | None:
    """Quando um registro foi gravado ou mudou pela última vez (apagamentos não contam).

    Os rollups ficam de fora: todo dia novo ganha uma linha de rollup, mesmo vazia.
    """
    valor: datetime | None = con.scalar(
        sa.select(sa.func.max(e.records.c.updated_at)).where(e.records.c.deleted_at.is_(None))
    )
    return valor
