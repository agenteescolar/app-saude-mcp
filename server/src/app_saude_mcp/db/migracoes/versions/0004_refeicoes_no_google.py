"""Refeições gravadas no Google Health pelo MCP (ADR 0007).

Uma linha por refeição, pela chave dada pelo cliente: o nome do dataPoint criado (para
apagar depois) e o hash do que foi enviado (para não gravar duas vezes). Os valores
nutricionais não ficam neste banco.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)
_agora = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "google_refeicoes",
        sa.Column("chave", sa.Text, primary_key=True),
        sa.Column("estado", sa.Text, nullable=False),
        sa.Column("data_point", sa.Text),
        sa.Column("conteudo_hash", sa.Text),
        sa.Column("inicio", TZ),
        sa.Column("nome_exibido", sa.Text),
        sa.Column("criado_em", TZ, nullable=False, server_default=_agora),
        sa.Column("atualizado_em", TZ, nullable=False, server_default=_agora),
        sa.CheckConstraint("estado IN ('pendente', 'gravada')", name="google_refeicoes_estado"),
    )


def downgrade() -> None:
    op.drop_table("google_refeicoes")
