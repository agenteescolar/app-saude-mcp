"""Chave composta sem o fim do intervalo.

O celular estica o fim de um intervalo "em andamento" a cada sincronização. Com o fim
na chave, cada versão virava uma linha nova. Esta migração refaz a chave das linhas
``k:`` já gravadas e, onde várias versões do mesmo ponto ficaram, guarda só a ativa que
termina mais tarde. Os dias dessas linhas vão para ``dirty_days``.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-16
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_FILHAS = ("heart_rate_samples", "sleep_stages")


def _chave(tipo: str, inicio: datetime | None, ref: datetime, fonte: Any) -> str:
    # Cópia congelada de normalizar.chave_composta, para a migração não mudar se o
    # código mudar depois.
    partes = [
        tipo,
        (inicio or ref).astimezone(UTC).isoformat(),
        json.dumps(fonte if isinstance(fonte, dict) else {}, sort_keys=True, separators=(",", ":")),
    ]
    return "k:" + hashlib.sha256("|".join(partes).encode()).hexdigest()[:40]


def _trocar_fk(onupdate: str | None) -> None:
    for tabela in _FILHAS:
        nome = f"{tabela}_provider_provider_record_id_fkey"
        op.drop_constraint(nome, tabela, type_="foreignkey")
        op.create_foreign_key(
            nome,
            tabela,
            "records",
            ["provider", "provider_record_id"],
            ["provider", "provider_record_id"],
            ondelete="CASCADE",
            onupdate=onupdate,
        )


def upgrade() -> None:
    _trocar_fk("CASCADE")
    con = op.get_bind()
    linhas = con.execute(
        sa.text(
            "SELECT provider, provider_record_id, record_type, start_time, end_time, ref_time,"
            " payload->'dataSource' AS fonte, deleted_at, updated_at"
            " FROM records WHERE provider_record_id LIKE 'k:%'"
        )
    ).all()
    grupos: dict[tuple[str, str], list[Any]] = {}
    for r in linhas:
        nova = _chave(r.record_type, r.start_time, r.ref_time, r.fonte)
        grupos.setdefault((r.provider, nova), []).append(r)

    piso = datetime.min.replace(tzinfo=UTC)
    dias: set[Any] = set()
    for (provider, nova), versoes in grupos.items():
        versoes.sort(
            key=lambda r: (r.deleted_at is None, r.end_time or piso, r.updated_at),
            reverse=True,
        )
        fica, *saem = versoes
        for r in saem:
            con.execute(
                sa.text("DELETE FROM records WHERE provider = :p AND provider_record_id = :k"),
                {"p": provider, "k": r.provider_record_id},
            )
        if saem:
            # Sem o fuso aqui: marca a data UTC e as vizinhas; recalcular a mais é inofensivo.
            d = fica.ref_time.astimezone(UTC).date()
            dias |= {d - timedelta(days=1), d, d + timedelta(days=1)}
        if fica.provider_record_id != nova:
            con.execute(
                sa.text(
                    "UPDATE records SET provider_record_id = :n"
                    " WHERE provider = :p AND provider_record_id = :k"
                ),
                {"n": nova, "p": provider, "k": fica.provider_record_id},
            )
    for d in sorted(dias):
        con.execute(
            sa.text("INSERT INTO dirty_days (day) VALUES (:d) ON CONFLICT DO NOTHING"), {"d": d}
        )


def downgrade() -> None:
    # As chaves antigas não voltam (o fim de cada versão apagada se perdeu); a próxima
    # coleta regrava o que a API devolver.
    _trocar_fk(None)
