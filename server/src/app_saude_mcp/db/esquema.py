"""Tabelas usadas pelo código (SQLAlchemy Core).

A fonte da verdade do esquema são as migrações em ``migracoes/versions``. Um teste
compara estas definições com o banco migrado para as duas não se separarem.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg

metadata = sa.MetaData()
TZ = sa.DateTime(timezone=True)
_agora = sa.text("now()")

records = sa.Table(
    "records",
    metadata,
    sa.Column("provider", sa.Text, primary_key=True),
    sa.Column("provider_record_id", sa.Text, primary_key=True),
    sa.Column("record_type", sa.Text, nullable=False),
    sa.Column("start_time", TZ),
    sa.Column("end_time", TZ),
    sa.Column("ref_time", TZ, nullable=False),
    sa.Column("zone_offset_s", sa.Integer),
    sa.Column("data_origin", sa.Text),
    sa.Column("last_modified", TZ),
    sa.Column("payload", pg.JSONB, nullable=False),
    sa.Column("payload_hash", sa.Text, nullable=False),
    sa.Column("deleted_at", TZ),
    sa.Column("ingested_at", TZ, nullable=False, server_default=_agora),
    sa.Column("updated_at", TZ, nullable=False, server_default=_agora),
    sa.Index("records_tipo_ref", "provider", "record_type", "ref_time"),
    sa.Index("records_tipo_inicio", "record_type", "start_time"),
    sa.Index("records_atualizado", "updated_at"),
)

heart_rate_samples = sa.Table(
    "heart_rate_samples",
    metadata,
    sa.Column("provider", sa.Text, primary_key=True),
    sa.Column("provider_record_id", sa.Text, primary_key=True),
    sa.Column("time", TZ, primary_key=True),
    sa.Column("bpm", sa.SmallInteger, nullable=False),
    sa.ForeignKeyConstraint(
        ["provider", "provider_record_id"],
        ["records.provider", "records.provider_record_id"],
        ondelete="CASCADE",
        onupdate="CASCADE",
    ),
    sa.Index("heart_rate_samples_tempo", "time"),
)

sleep_stages = sa.Table(
    "sleep_stages",
    metadata,
    sa.Column("provider", sa.Text, primary_key=True),
    sa.Column("provider_record_id", sa.Text, primary_key=True),
    sa.Column("start_time", TZ, primary_key=True),
    sa.Column("end_time", TZ, nullable=False),
    sa.Column("stage", sa.Text, nullable=False),
    sa.ForeignKeyConstraint(
        ["provider", "provider_record_id"],
        ["records.provider", "records.provider_record_id"],
        ondelete="CASCADE",
        onupdate="CASCADE",
    ),
)

daily_rollups = sa.Table(
    "daily_rollups",
    metadata,
    sa.Column("provider", sa.Text, primary_key=True),
    sa.Column("data_type", sa.Text, primary_key=True),
    sa.Column("day", sa.Date, primary_key=True),
    sa.Column("payload", pg.JSONB, nullable=False),
    sa.Column("payload_hash", sa.Text, nullable=False),
    sa.Column("fetched_at", TZ, nullable=False, server_default=_agora),
    sa.Column("updated_at", TZ, nullable=False, server_default=_agora),
)

daily_summary = sa.Table(
    "daily_summary",
    metadata,
    sa.Column("day", sa.Date, primary_key=True),
    sa.Column("metric", sa.Text, primary_key=True),
    sa.Column("value", sa.Float, nullable=False),
    sa.Column("unit", sa.Text, nullable=False),
    sa.Column("computed_at", TZ, nullable=False, server_default=_agora),
)

dirty_days = sa.Table(
    "dirty_days",
    metadata,
    sa.Column("day", sa.Date, primary_key=True),
    sa.Column("marked_at", TZ, nullable=False, server_default=_agora),
)

sync_state = sa.Table(
    "sync_state",
    metadata,
    sa.Column("provider", sa.Text, primary_key=True),
    sa.Column("stream", sa.Text, primary_key=True),
    sa.Column("incremental_cursor", TZ),
    sa.Column("backfill_anchor", sa.Date),
    sa.Column("backfill_cursor", sa.Date),
    sa.Column("backfill_empty_windows", sa.Integer, nullable=False, server_default="0"),
    sa.Column("backfill_done", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column("last_reconciled_at", TZ),
    sa.Column("last_success_at", TZ),
    sa.Column("last_error", sa.Text),
    sa.Column("last_error_at", TZ),
    sa.Column("updated_at", TZ, nullable=False, server_default=_agora),
)

provider_credentials = sa.Table(
    "provider_credentials",
    metadata,
    sa.Column("provider", sa.Text, primary_key=True),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("refresh_token_ct", sa.LargeBinary),
    sa.Column("data_key_ct", sa.LargeBinary),
    sa.Column("scope", sa.Text, nullable=False, server_default=""),
    sa.Column("connected_at", TZ),
    sa.Column("disconnected_at", TZ),
    sa.Column("disconnect_reason", sa.Text),
    sa.Column("updated_at", TZ, nullable=False, server_default=_agora),
    sa.CheckConstraint("status IN ('connected', 'disconnected')", name="status_valido"),
)

alerts = sa.Table(
    "alerts",
    metadata,
    sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("message", sa.Text, nullable=False),
    sa.Column("created_at", TZ, nullable=False, server_default=_agora),
    sa.Column("notified_at", TZ),
    sa.Column("resolved_at", TZ),
    sa.Index(
        "alerts_um_aberto_por_tipo",
        "kind",
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    ),
)

collection_runs = sa.Table(
    "collection_runs",
    metadata,
    sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("started_at", TZ, nullable=False, server_default=_agora),
    sa.Column("finished_at", TZ),
    sa.Column("status", sa.Text, nullable=False, server_default="running"),
    sa.Column("stats", pg.JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")),
)

#: Tabelas de dados de saúde (o critério de idempotência olha só para estas).
TABELAS_DE_DADOS = (records, heart_rate_samples, sleep_stages, daily_rollups, daily_summary)

# --------------------------------------------------------------------------- Fase 2: OAuth e MCP
# Nenhum token ou código fica em texto: só o SHA-256 (``*_hash``). O que vazar do banco não
# serve para entrar.

oauth_clients = sa.Table(
    "oauth_clients",
    metadata,
    sa.Column("client_id", sa.Text, primary_key=True),
    sa.Column("kind", sa.Text, nullable=False),
    sa.Column("info", pg.JSONB, nullable=False),
    sa.Column("created_at", TZ, nullable=False, server_default=_agora),
    sa.Column("updated_at", TZ, nullable=False, server_default=_agora),
    sa.CheckConstraint("kind IN ('dcr', 'cimd')", name="oauth_clients_kind_valido"),
)

oauth_auth_requests = sa.Table(
    "oauth_auth_requests",
    metadata,
    sa.Column("id_hash", sa.Text, primary_key=True),
    sa.Column("client_id", sa.Text, nullable=False),
    sa.Column("params", pg.JSONB, nullable=False),
    sa.Column("created_at", TZ, nullable=False, server_default=_agora),
    sa.Column("expires_at", TZ, nullable=False),
    sa.Column("used_at", TZ),
)

oauth_codes = sa.Table(
    "oauth_codes",
    metadata,
    sa.Column("code_hash", sa.Text, primary_key=True),
    sa.Column("client_id", sa.Text, nullable=False),
    sa.Column("data", pg.JSONB, nullable=False),
    sa.Column("expires_at", TZ, nullable=False),
    sa.Column("used_at", TZ),
)

oauth_tokens = sa.Table(
    "oauth_tokens",
    metadata,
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
    sa.Index("oauth_tokens_familia", "family"),
)

passkeys = sa.Table(
    "passkeys",
    metadata,
    sa.Column("credential_id", sa.LargeBinary, primary_key=True),
    sa.Column("user_handle", sa.LargeBinary, nullable=False),
    sa.Column("public_key", sa.LargeBinary, nullable=False),
    sa.Column("sign_count", sa.BigInteger, nullable=False, server_default="0"),
    sa.Column("transports", sa.Text, nullable=False, server_default=""),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("created_at", TZ, nullable=False, server_default=_agora),
    sa.Column("last_used_at", TZ),
)

webauthn_challenges = sa.Table(
    "webauthn_challenges",
    metadata,
    sa.Column("id_hash", sa.Text, primary_key=True),
    sa.Column("purpose", sa.Text, nullable=False),
    sa.Column("challenge", sa.LargeBinary, nullable=False),
    sa.Column("ref", sa.Text),
    sa.Column("expires_at", TZ, nullable=False),
)

admin_sessions = sa.Table(
    "admin_sessions",
    metadata,
    sa.Column("token_hash", sa.Text, primary_key=True),
    sa.Column("created_at", TZ, nullable=False, server_default=_agora),
    sa.Column("expires_at", TZ, nullable=False),
)

google_login_requests = sa.Table(
    "google_login_requests",
    metadata,
    sa.Column("state_hash", sa.Text, primary_key=True),
    sa.Column("code_verifier", sa.Text, nullable=False),
    sa.Column("expires_at", TZ, nullable=False),
)

audit_log = sa.Table(
    "audit_log",
    metadata,
    sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
    sa.Column("at", TZ, nullable=False, server_default=_agora),
    sa.Column("client_id", sa.Text),
    sa.Column("tool", sa.Text, nullable=False),
    sa.Column("params", pg.JSONB, nullable=False),
    sa.Column("rows", sa.Integer, nullable=False),
    sa.Column("status", sa.Text, nullable=False),
    sa.Column("duration_ms", sa.Integer, nullable=False),
    sa.Index("audit_log_quando", "at"),
)

# --------------------------------------------------------------------------- Escrita no Google
# Refeições gravadas no Google Health pelo MCP (ADR 0007). Uma linha por refeição, pela chave
# que o cliente dá (a mesma do painel). Guarda o nome do dataPoint para poder apagar e o hash do
# que foi enviado para não gravar de novo a mesma coisa. Os valores nutricionais não ficam aqui.

google_refeicoes = sa.Table(
    "google_refeicoes",
    metadata,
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
