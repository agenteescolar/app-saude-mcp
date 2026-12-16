"""Passkey (WebAuthn) da instalação, com a biblioteca py_webauthn.

Um único usuário por instalação. A primeira passkey só se cadastra com o código de
``CODIGO_CADASTRO_PASSKEY`` e enquanto não houver nenhuma; as seguintes, só com a sessão
de administração (que por sua vez exige uma passkey). Desafios valem 5 minutos e uma vez.

A passkey fica presa ao domínio (``rp_id``): trocar o domínio do servidor exige cadastrar
de novo (ADR 0005).
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
import webauthn
from webauthn.helpers import parse_authentication_credential_json
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from ..db import esquema as e
from .config import ConfigServidor
from .oauth import hash_segredo

DESAFIO_TTL = timedelta(minutes=5)
SESSAO_TTL = timedelta(hours=12)


@dataclass
class Passkeys:
    engine: sa.Engine
    config: ConfigServidor
    agora: Callable[[], datetime] = lambda: datetime.now(UTC)

    # ------------------------------------------------------------------ apoio

    def existe_alguma(self, con: sa.Connection) -> bool:
        return bool(con.scalar(sa.select(sa.func.count()).select_from(e.passkeys)))

    def listar(self, con: sa.Connection) -> list[dict[str, Any]]:
        return [
            {"name": r.name, "created_at": r.created_at, "last_used_at": r.last_used_at}
            for r in con.execute(sa.select(e.passkeys).order_by(e.passkeys.c.created_at))
        ]

    def codigo_confere(self, codigo: str | None) -> bool:
        esperado = self.config.codigo_cadastro
        if not esperado or not codigo:
            return False
        return hmac.compare_digest(esperado.encode(), codigo.strip().encode())

    def _guardar_desafio(
        self, con: sa.Connection, finalidade: str, desafio: bytes, ref: str | None
    ) -> str:
        agora = self.agora()
        con.execute(
            sa.delete(e.webauthn_challenges).where(e.webauthn_challenges.c.expires_at < agora)
        )
        ident = secrets.token_urlsafe(24)
        con.execute(
            sa.insert(e.webauthn_challenges).values(
                id_hash=hash_segredo(ident),
                purpose=finalidade,
                challenge=desafio,
                ref=ref,
                expires_at=agora + DESAFIO_TTL,
            )
        )
        return ident

    def _usar_desafio(self, con: sa.Connection, ident: str, finalidade: str) -> Any:
        return con.execute(
            sa.delete(e.webauthn_challenges)
            .where(
                e.webauthn_challenges.c.id_hash == hash_segredo(ident or ""),
                e.webauthn_challenges.c.purpose == finalidade,
                e.webauthn_challenges.c.expires_at > self.agora(),
            )
            .returning(e.webauthn_challenges.c.challenge, e.webauthn_challenges.c.ref)
        ).first()

    def _descritores(self, con: sa.Connection) -> list[PublicKeyCredentialDescriptor]:
        saida = []
        for cid, transportes in con.execute(
            sa.select(e.passkeys.c.credential_id, e.passkeys.c.transports)
        ):
            lista = []
            for t in filter(None, transportes.split(",")):
                try:
                    lista.append(AuthenticatorTransport(t))
                except ValueError:
                    continue
            saida.append(PublicKeyCredentialDescriptor(id=bytes(cid), transports=lista or None))
        return saida

    # ------------------------------------------------------------------ cadastro

    def opcoes_cadastro(self, con: sa.Connection) -> tuple[str, str]:
        handle = con.scalar(sa.select(e.passkeys.c.user_handle).limit(1))
        opcoes = webauthn.generate_registration_options(
            rp_id=self.config.rp_id,
            rp_name=self.config.nome,
            user_name=self.config.nome,
            user_id=bytes(handle) if handle else secrets.token_bytes(32),
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
            exclude_credentials=self._descritores(con),
        )
        ref = opcoes.user.id.hex()
        ident = self._guardar_desafio(con, "cadastro", opcoes.challenge, ref)
        return ident, webauthn.options_to_json(opcoes)

    def cadastrar(
        self, con: sa.Connection, ident: str, credencial: dict[str, Any] | str, nome: str
    ) -> bool:
        desafio = self._usar_desafio(con, ident, "cadastro")
        if desafio is None:
            return False
        try:
            v = webauthn.verify_registration_response(
                credential=credencial,
                expected_challenge=bytes(desafio.challenge),
                expected_rp_id=self.config.rp_id,
                expected_origin=self.config.url_publica,
                require_user_verification=True,
            )
        except (WebAuthnException, ValueError, KeyError, TypeError):
            return False
        transportes = ""
        if isinstance(credencial, dict):
            lista = (credencial.get("response") or {}).get("transports") or []
            transportes = ",".join(str(t) for t in lista if isinstance(t, str))[:200]
        con.execute(
            sa.insert(e.passkeys).values(
                credential_id=v.credential_id,
                user_handle=bytes.fromhex(desafio.ref),
                public_key=v.credential_public_key,
                sign_count=v.sign_count,
                transports=transportes,
                name=(nome.strip() or "Passkey")[:80],
                created_at=self.agora(),
            )
        )
        return True

    # ------------------------------------------------------------------ login

    def opcoes_login(self, con: sa.Connection, finalidade: str, ref: str | None) -> tuple[str, str]:
        opcoes = webauthn.generate_authentication_options(
            rp_id=self.config.rp_id,
            allow_credentials=self._descritores(con),
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        ident = self._guardar_desafio(con, finalidade, opcoes.challenge, ref)
        return ident, webauthn.options_to_json(opcoes)

    def verificar(
        self, con: sa.Connection, ident: str, credencial: dict[str, Any] | str, finalidade: str
    ) -> tuple[bool, str | None]:
        """Confere a assinatura. Devolve (ok, ref guardada com o desafio)."""
        desafio = self._usar_desafio(con, ident, finalidade)
        if desafio is None:
            return False, None
        try:
            parsed = parse_authentication_credential_json(credencial)
        except (WebAuthnException, ValueError, KeyError, TypeError):
            return False, None
        linha = con.execute(
            sa.select(e.passkeys).where(e.passkeys.c.credential_id == parsed.raw_id)
        ).first()
        if linha is None:
            return False, None
        try:
            v = webauthn.verify_authentication_response(
                credential=parsed,
                expected_challenge=bytes(desafio.challenge),
                expected_rp_id=self.config.rp_id,
                expected_origin=self.config.url_publica,
                credential_public_key=bytes(linha.public_key),
                credential_current_sign_count=linha.sign_count,
                require_user_verification=True,
            )
        except (WebAuthnException, ValueError, KeyError, TypeError):
            return False, None
        con.execute(
            sa.update(e.passkeys)
            .where(e.passkeys.c.credential_id == parsed.raw_id)
            .values(sign_count=v.new_sign_count, last_used_at=self.agora())
        )
        return True, desafio.ref

    # ------------------------------------------------------------------ sessão de administração

    def abrir_sessao(self, con: sa.Connection) -> str:
        token = secrets.token_urlsafe(32)
        agora = self.agora()
        con.execute(sa.delete(e.admin_sessions).where(e.admin_sessions.c.expires_at < agora))
        con.execute(
            sa.insert(e.admin_sessions).values(
                token_hash=hash_segredo(token), created_at=agora, expires_at=agora + SESSAO_TTL
            )
        )
        return token

    def sessao_valida(self, con: sa.Connection, token: str | None) -> bool:
        if not token:
            return False
        return bool(
            con.scalar(
                sa.select(sa.func.count()).where(
                    e.admin_sessions.c.token_hash == hash_segredo(token),
                    e.admin_sessions.c.expires_at > self.agora(),
                )
            )
        )

    def fechar_sessao(self, con: sa.Connection, token: str | None) -> None:
        if token:
            con.execute(
                sa.delete(e.admin_sessions).where(
                    e.admin_sessions.c.token_hash == hash_segredo(token)
                )
            )
