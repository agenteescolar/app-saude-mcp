"""Fase 1: registros, tabelas derivadas, estado da coleta, credencial e alertas.

Revision ID: 0001
Revises:
Create Date: 2026-12-16
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)


def _agora() -> sa.TextClause:
    return sa.text("now()")


def upgrade() -> None:
    # Um registro por ponto de dado do provedor. record_key = (provider, provider_record_id).
    op.create_table(
        "records",
        sa.Column("provider", sa.Text, primary_key=True),
        sa.Column("provider_record_id", sa.Text, primary_key=True),
        sa.Column("record_type", sa.Text, nullable=False),
        sa.Column("start_time", TZ),
        sa.Column("end_time", TZ),
        # Instante usado pelo filtro de leitura do tipo; a reconciliação compara por ele.
        sa.Column("ref_time", TZ, nullable=False),
        sa.Column("zone_offset_s", sa.Integer),
        sa.Column("data_origin", sa.Text),
        sa.Column("last_modified", TZ),
        sa.Column("payload", pg.JSONB, nullable=False),
        sa.Column("payload_hash", sa.Text, nullable=False),
        sa.Column("deleted_at", TZ),
        sa.Column("ingested_at", TZ, nullable=False, server_default=_agora()),
        sa.Column("updated_at", TZ, nullable=False, server_default=_agora()),
    )
    op.create_index("records_tipo_ref", "records", ["provider", "record_type", "ref_time"])
    op.create_index("records_tipo_inicio", "records", ["record_type", "start_time"])
    op.create_index("records_atualizado", "records", ["updated_at"])

    op.create_table(
        "heart_rate_samples",
        sa.Column("provider", sa.Text, primary_key=True),
        sa.Column("provider_record_id", sa.Text, primary_key=True),
        sa.Column("time", TZ, primary_key=True),
        sa.Column("bpm", sa.SmallInteger, nullable=False),
        sa.ForeignKeyConstraint(
            ["provider", "provider_record_id"],
            ["records.provider", "records.provider_record_id"],
            ondelete="CASCADE",
        ),
    )
    op.create_index("heart_rate_samples_tempo", "heart_rate_samples", ["time"])

    op.create_table(
        "sleep_stages",
        sa.Column("provider", sa.Text, primary_key=True),
        sa.Column("provider_record_id", sa.Text, primary_key=True),
        sa.Column("start_time", TZ, primary_key=True),
        sa.Column("end_time", TZ, nullable=False),
        sa.Column("stage", sa.Text, nullable=False),
        sa.ForeignKeyConstraint(
            ["provider", "provider_record_id"],
            ["records.provider", "records.provider_record_id"],
            ondelete="CASCADE",
        ),
    )

    # Totais diários devolvidos pela API (dailyRollUp), já desduplicados entre fontes.
    op.create_table(
        "daily_rollups",
        sa.Column("provider", sa.Text, primary_key=True),
        sa.Column("data_type", sa.Text, primary_key=True),
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("payload", pg.JSONB, nullable=False),
        sa.Column("payload_hash", sa.Text, nullable=False),
        sa.Column("fetched_at", TZ, nullable=False, server_default=_agora()),
        sa.Column("updated_at", TZ, nullable=False, server_default=_agora()),
    )

    op.create_table(
        "daily_summary",
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("metric", sa.Text, primary_key=True),
        sa.Column("value", sa.Float, nullable=False),
        sa.Column("unit", sa.Text, nullable=False),
        sa.Column("computed_at", TZ, nullable=False, server_default=_agora()),
    )
    op.create_table(
        "dirty_days",
        sa.Column("day", sa.Date, primary_key=True),
        sa.Column("marked_at", TZ, nullable=False, server_default=_agora()),
    )

    # Progresso da coleta por fluxo: "pontos:<tipo>" ou "rollup:<tipo>".
    op.create_table(
        "sync_state",
        sa.Column("provider", sa.Text, primary_key=True),
        sa.Column("stream", sa.Text, primary_key=True),
        sa.Column("incremental_cursor", TZ),
        sa.Column("backfill_anchor", sa.Date),
        # Fim exclusivo da próxima janela da carga inicial; a janela é [cursor - N dias, cursor).
        sa.Column("backfill_cursor", sa.Date),
        sa.Column("backfill_empty_windows", sa.Integer, nullable=False, server_default="0"),
        sa.Column("backfill_done", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("last_reconciled_at", TZ),
        sa.Column("last_success_at", TZ),
        sa.Column("last_error", sa.Text),
        sa.Column("last_error_at", TZ),
        sa.Column("updated_at", TZ, nullable=False, server_default=_agora()),
    )

    # Refresh token do Google, criptografado com envelope (chave de dados + chave mestra).
    op.create_table(
        "provider_credentials",
        sa.Column("provider", sa.Text, primary_key=True),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("refresh_token_ct", sa.LargeBinary),
        sa.Column("data_key_ct", sa.LargeBinary),
        sa.Column("scope", sa.Text, nullable=False, server_default=""),
        sa.Column("connected_at", TZ),
        sa.Column("disconnected_at", TZ),
        sa.Column("disconnect_reason", sa.Text),
        sa.Column("updated_at", TZ, nullable=False, server_default=_agora()),
        sa.CheckConstraint("status IN ('connected', 'disconnected')", name="status_valido"),
    )

    op.create_table(
        "alerts",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("message", sa.Text, nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=_agora()),
        sa.Column("notified_at", TZ),
        sa.Column("resolved_at", TZ),
    )
    # No máximo um alerta aberto por tipo: o mesmo problema não gera aviso repetido.
    op.create_index(
        "alerts_um_aberto_por_tipo",
        "alerts",
        ["kind"],
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )

    op.create_table(
        "collection_runs",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("started_at", TZ, nullable=False, server_default=_agora()),
        sa.Column("finished_at", TZ),
        sa.Column("status", sa.Text, nullable=False, server_default="running"),
        sa.Column("stats", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
    )


def downgrade() -> None:
    for tabela in (
        "collection_runs",
        "alerts",
        "provider_credentials",
        "sync_state",
        "dirty_days",
        "daily_summary",
        "daily_rollups",
        "sleep_stages",
        "heart_rate_samples",
        "records",
    ):
        op.drop_table(tabela)
