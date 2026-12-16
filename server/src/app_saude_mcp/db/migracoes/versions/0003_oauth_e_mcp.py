"""OAuth do MCP, passkeys e audit_log (fase 2).

Tokens, códigos e pedidos ficam só como SHA-256. ``audit_log`` registra cada leitura feita
pelo MCP: ferramenta, parâmetros, linhas devolvidas e duração, sem valores de saúde.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-16
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TZ = sa.DateTime(timezone=True)
_agora = sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "oauth_clients",
        sa.Column("client_id", sa.Text, primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("info", pg.JSONB, nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=_agora),
        sa.Column("updated_at", TZ, nullable=False, server_default=_agora),
        sa.CheckConstraint("kind IN ('dcr', 'cimd')", name="oauth_clients_kind_valido"),
    )
    op.create_table(
        "oauth_auth_requests",
        sa.Column("id_hash", sa.Text, primary_key=True),
        sa.Column("client_id", sa.Text, nullable=False),
        sa.Column("params", pg.JSONB, nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=_agora),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("used_at", TZ),
    )
    op.create_table(
        "oauth_codes",
        sa.Column("code_hash", sa.Text, primary_key=True),
        sa.Column("client_id", sa.Text, nullable=False),
        sa.Column("data", pg.JSONB, nullable=False),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("used_at", TZ),
    )
    op.create_table(
        "oauth_tokens",
        sa.Column("token_hash", sa.Text, primary_key=True),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("client_id", sa.Text, nullable=False),
        sa.Column("family", sa.Text, nullable=False),
        sa.Column("scopes", sa.Text, nullable=False),
        sa.Column("resource", sa.Text, nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=_agora),
        sa.Column("expires_at", TZ, nullable=False),
        sa.Column("revoked_at", TZ),
        sa.CheckConstraint("kind IN ('access', 'refresh')", name="oauth_tokens_kind_valido"),
    )
    op.create_index("oauth_tokens_familia", "oauth_tokens", ["family"])
    op.create_table(
        "passkeys",
        sa.Column("credential_id", sa.LargeBinary, primary_key=True),
        sa.Column("user_handle", sa.LargeBinary, nullable=False),
        sa.Column("public_key", sa.LargeBinary, nullable=False),
        sa.Column("sign_count", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("transports", sa.Text, nullable=False, server_default=""),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("created_at", TZ, nullable=False, server_default=_agora),
        sa.Column("last_used_at", TZ),
    )
    op.create_table(
        "webauthn_challenges",
        sa.Column("id_hash", sa.Text, primary_key=True),
        sa.Column("purpose", sa.Text, nullable=False),
        sa.Column("challenge", sa.LargeBinary, nullable=False),
        sa.Column("ref", sa.Text),
        sa.Column("expires_at", TZ, nullable=False),
    )
    op.create_table(
        "admin_sessions",
        sa.Column("token_hash", sa.Text, primary_key=True),
        sa.Column("created_at", TZ, nullable=False, server_default=_agora),
        sa.Column("expires_at", TZ, nullable=False),
    )
    op.create_table(
        "google_login_requests",
        sa.Column("state_hash", sa.Text, primary_key=True),
        sa.Column("code_verifier", sa.Text, nullable=False),
        sa.Column("expires_at", TZ, nullable=False),
    )
    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("at", TZ, nullable=False, server_default=_agora),
        sa.Column("client_id", sa.Text),
        sa.Column("tool", sa.Text, nullable=False),
        sa.Column("params", pg.JSONB, nullable=False),
        sa.Column("rows", sa.Integer, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("duration_ms", sa.Integer, nullable=False),
    )
    op.create_index("audit_log_quando", "audit_log", ["at"])


def downgrade() -> None:
    op.drop_index("audit_log_quando", "audit_log")
    op.drop_index("oauth_tokens_familia", "oauth_tokens")
    for tabela in (
        "audit_log",
        "google_login_requests",
        "admin_sessions",
        "webauthn_challenges",
        "passkeys",
        "oauth_tokens",
        "oauth_codes",
        "oauth_auth_requests",
        "oauth_clients",
    ):
        op.drop_table(tabela)
