"""Servidor de autorização OAuth 2.1 embutido, sobre os handlers do SDK do MCP.

O SDK cuida do protocolo (``/authorize``, ``/token``, ``/register``, ``/revoke``, PKCE,
autenticação do cliente). Este módulo é o ``OAuthAuthorizationServerProvider``: guarda
clientes, pedidos, códigos e tokens no Postgres e decide o que vale.

Decisões (ADR 0005):

- Tokens opacos de 256 bits; o banco guarda só o SHA-256. Validar um token é achar o
  hash, conferir validade, revogação e a audiência (``resource`` = URL do MCP).
- Access token de 1 hora; refresh token com rotação a cada uso. Reusar um refresh já
  trocado dá ``invalid_grant``; se o reuso vier mais de 60 s depois da troca (não é só
  uma corrida de duas renovações), a família inteira é revogada.
- Clientes por CIMD (documento de metadados em URL https) só de hosts permitidos
  (claude.ai, chatgpt.com); por DCR, só com redirecionamentos da lista permitida.
- O pedido de ``/authorize`` não emite código: vira um pedido pendente e a pessoa vai
  para ``/entrar``, onde só a passkey da instalação conclui.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import anyio.to_thread
import httpx
import sqlalchemy as sa
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    IdentityAssertionParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import (
    InvalidRedirectUriError,
    OAuthClientInformationFull,
    OAuthToken,
)
from pydantic import AnyUrl, ValidationError
from sqlalchemy.dialects.postgresql import insert

from ..db import esquema as e
from .config import ESCOPO_LEITURA, ESCOPOS, ConfigServidor, redirect_permitido

log = logging.getLogger(__name__)

PEDIDO_TTL = timedelta(minutes=10)
CODIGO_TTL = timedelta(minutes=5)
CIMD_CACHE = timedelta(hours=24)
CIMD_MAX_BYTES = 64 * 1024
MAX_CLIENTES_DCR = 500
GRACA_REUSO = timedelta(seconds=60)

BuscarCimd = Callable[[str], Awaitable[dict[str, Any]]]


def hash_segredo(valor: str) -> str:
    return hashlib.sha256(valor.encode()).hexdigest()


def novo_segredo() -> str:
    return secrets.token_urlsafe(32)


class Cliente(OAuthClientInformationFull):
    """Cliente com as regras desta instalação: loopback em qualquer porta e escopos fixos."""

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is None:
            return super().validate_redirect_uri(None)
        registrados = tuple(str(u) for u in self.redirect_uris or [])
        if not redirect_permitido(str(redirect_uri), registrados):
            raise InvalidRedirectUriError(
                f"Redirect URI '{redirect_uri}' not registered for client"
            )
        return redirect_uri

    def validate_scope(self, requested_scope: str | None) -> list[str] | None:
        """Fica com os escopos conhecidos; sem nenhum, ``health:read``."""
        if requested_scope is None:
            return [ESCOPO_LEITURA]
        conhecidos = [s for s in dict.fromkeys(requested_scope.split()) if s in ESCOPOS]
        return conhecidos or [ESCOPO_LEITURA]


async def buscar_cimd_http(url: str) -> dict[str, Any]:
    """Baixa um documento CIMD: https, sem redirecionamento, até 64 KB, 5 s."""
    async with (
        httpx.AsyncClient(timeout=5, follow_redirects=False) as http,
        http.stream("GET", url, headers={"Accept": "application/json"}) as resposta,
    ):
        if resposta.status_code != 200:
            raise ValueError(f"HTTP {resposta.status_code}")
        corpo = b""
        async for parte in resposta.aiter_bytes():
            corpo += parte
            if len(corpo) > CIMD_MAX_BYTES:
                raise ValueError("documento grande demais")
    dados = json.loads(corpo)
    if not isinstance(dados, dict):
        raise ValueError("documento não é um objeto JSON")
    return dados


class ProvedorOAuth:
    def __init__(
        self,
        engine: sa.Engine,
        config: ConfigServidor,
        buscar_cimd: BuscarCimd = buscar_cimd_http,
        agora: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.engine = engine
        self.config = config
        self.buscar_cimd = buscar_cimd
        self.agora = agora

    # ------------------------------------------------------------------ clientes

    def _cimd_permitido(self, client_id: str) -> bool:
        p = urlsplit(client_id)
        return (
            p.scheme == "https"
            and p.port is None
            and not p.username
            and not p.query
            and not p.fragment
            and len(p.path) > 1
            and (p.hostname or "") in self.config.cimd_hosts
        )

    def _redirects_ok(self, uris: list[AnyUrl] | None) -> bool:
        return bool(uris) and all(
            redirect_permitido(str(u), self.config.redirects) for u in uris or []
        )

    async def get_client(self, client_id: str) -> Cliente | None:
        if client_id.startswith("https://"):
            return await self._cliente_cimd(client_id)
        linha = await anyio.to_thread.run_sync(self._ler_cliente, client_id, "dcr")
        return Cliente.model_validate(linha[0]) if linha else None

    def _ler_cliente(self, client_id: str, kind: str) -> tuple[dict[str, Any], datetime] | None:
        with self.engine.connect() as con:
            r = con.execute(
                sa.select(e.oauth_clients.c.info, e.oauth_clients.c.updated_at).where(
                    e.oauth_clients.c.client_id == client_id, e.oauth_clients.c.kind == kind
                )
            ).first()
        return (r.info, r.updated_at) if r else None

    def _gravar_cliente(self, client_id: str, kind: str, info: dict[str, Any]) -> None:
        agora = self.agora()
        stmt = insert(e.oauth_clients).values(
            client_id=client_id, kind=kind, info=info, created_at=agora, updated_at=agora
        )
        with self.engine.begin() as con:
            con.execute(
                stmt.on_conflict_do_update(
                    index_elements=["client_id"], set_={"info": info, "updated_at": agora}
                )
            )

    async def _cliente_cimd(self, client_id: str) -> Cliente | None:
        if not self._cimd_permitido(client_id):
            log.info("CIMD recusado: host fora da lista")
            return None
        em_cache = await anyio.to_thread.run_sync(self._ler_cliente, client_id, "cimd")
        if em_cache and self.agora() - em_cache[1] < CIMD_CACHE:
            return Cliente.model_validate(em_cache[0])
        try:
            doc = await self.buscar_cimd(client_id)
            if doc.get("client_id") != client_id:
                raise ValueError("client_id do documento não é a URL")
            doc = {**doc, "token_endpoint_auth_method": "none", "client_secret": None}
            if not doc.get("scope"):
                doc["scope"] = " ".join(ESCOPOS)
            cliente = Cliente.model_validate(doc)
        except (ValueError, ValidationError, httpx.HTTPError) as erro:
            log.warning("CIMD inválido (%s)", type(erro).__name__)
            return Cliente.model_validate(em_cache[0]) if em_cache else None
        if not self._redirects_ok(cliente.redirect_uris):
            log.warning("CIMD com redirecionamento fora da lista")
            return None
        await anyio.to_thread.run_sync(
            self._gravar_cliente, client_id, "cimd", cliente.model_dump(mode="json")
        )
        return cliente

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not self._redirects_ok(client_info.redirect_uris):
            raise RegistrationError(
                "invalid_redirect_uri",
                "Este servidor só aceita os redirecionamentos do Claude e do ChatGPT "
                "(lista em OAUTH_REDIRECTS_PERMITIDOS).",
            )

        def gravar() -> None:
            with self.engine.connect() as con:
                total = con.scalar(
                    sa.select(sa.func.count()).where(e.oauth_clients.c.kind == "dcr")
                )
            if (total or 0) >= MAX_CLIENTES_DCR:
                raise RegistrationError("invalid_client_metadata", "Limite de clientes atingido.")
            self._gravar_cliente(
                client_info.client_id or "", "dcr", client_info.model_dump(mode="json")
            )

        await anyio.to_thread.run_sync(gravar)

    # ------------------------------------------------------------------ autorização

    def _resource_ok(self, resource: str | None) -> bool:
        if resource is None:
            return True
        return resource.rstrip("/") == self.config.url_mcp.rstrip("/")

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if not self._resource_ok(params.resource):
            raise AuthorizeError("invalid_target", f"Use resource={self.config.url_mcp}")
        pedido = novo_segredo()
        dados = {
            "state": params.state,
            "scopes": params.scopes or [ESCOPO_LEITURA],
            "code_challenge": params.code_challenge,
            "redirect_uri": str(params.redirect_uri),
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "resource": self.config.url_mcp,
            "client_name": client.client_name,
        }
        agora = self.agora()

        def gravar() -> None:
            with self.engine.begin() as con:
                con.execute(
                    sa.delete(e.oauth_auth_requests).where(
                        e.oauth_auth_requests.c.expires_at < agora
                    )
                )
                con.execute(
                    sa.insert(e.oauth_auth_requests).values(
                        id_hash=hash_segredo(pedido),
                        client_id=client.client_id,
                        params=dados,
                        created_at=agora,
                        expires_at=agora + PEDIDO_TTL,
                    )
                )

        await anyio.to_thread.run_sync(gravar)
        return f"{self.config.url_publica}/entrar?pedido={pedido}"

    def ler_pedido(self, pedido: str) -> dict[str, Any] | None:
        """Pedido pendente e ainda válido (para a página de login)."""
        with self.engine.connect() as con:
            r = con.execute(
                sa.select(e.oauth_auth_requests).where(
                    e.oauth_auth_requests.c.id_hash == hash_segredo(pedido),
                    e.oauth_auth_requests.c.used_at.is_(None),
                    e.oauth_auth_requests.c.expires_at > self.agora(),
                )
            ).first()
        return {"client_id": r.client_id, **r.params} if r else None

    def _usar_pedido(self, con: sa.Connection, pedido: str) -> Any:
        return con.execute(
            sa.update(e.oauth_auth_requests)
            .where(
                e.oauth_auth_requests.c.id_hash == hash_segredo(pedido),
                e.oauth_auth_requests.c.used_at.is_(None),
                e.oauth_auth_requests.c.expires_at > self.agora(),
            )
            .values(used_at=self.agora())
            .returning(e.oauth_auth_requests.c.client_id, e.oauth_auth_requests.c.params)
        ).first()

    def concluir(self, con: sa.Connection, pedido: str) -> str | None:
        """Depois da passkey: emite o código e devolve para onde mandar o navegador."""
        r = self._usar_pedido(con, pedido)
        if r is None:
            return None
        codigo = novo_segredo()
        p = r.params
        con.execute(
            sa.insert(e.oauth_codes).values(
                code_hash=hash_segredo(codigo),
                client_id=r.client_id,
                data=p,
                expires_at=self.agora() + CODIGO_TTL,
            )
        )
        return construct_redirect_uri(p["redirect_uri"], code=codigo, state=p.get("state"))

    def negar(self, con: sa.Connection, pedido: str) -> str | None:
        r = self._usar_pedido(con, pedido)
        if r is None:
            return None
        return construct_redirect_uri(
            r.params["redirect_uri"],
            error="access_denied",
            error_description="A pessoa cancelou o login.",
            state=r.params.get("state"),
        )

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        def ler() -> AuthorizationCode | None:
            with self.engine.connect() as con:
                r = con.execute(
                    sa.select(e.oauth_codes).where(
                        e.oauth_codes.c.code_hash == hash_segredo(authorization_code),
                        e.oauth_codes.c.used_at.is_(None),
                    )
                ).first()
            if r is None or r.client_id != client.client_id:
                return None
            d = r.data
            return AuthorizationCode(
                code=authorization_code,
                scopes=d["scopes"],
                expires_at=r.expires_at.timestamp(),
                client_id=r.client_id,
                code_challenge=d["code_challenge"],
                redirect_uri=AnyUrl(d["redirect_uri"]),
                redirect_uri_provided_explicitly=d["redirect_uri_provided_explicitly"],
                resource=d["resource"],
            )

        return await anyio.to_thread.run_sync(ler)

    # ------------------------------------------------------------------ tokens

    def _emitir(
        self, con: sa.Connection, client_id: str, scopes: list[str], family: str
    ) -> OAuthToken:
        agora = self.agora()
        access, refresh = novo_segredo(), novo_segredo()
        base = {
            "client_id": client_id,
            "family": family,
            "scopes": " ".join(scopes),
            "resource": self.config.url_mcp,
            "created_at": agora,
        }
        con.execute(
            sa.insert(e.oauth_tokens),
            [
                {
                    **base,
                    "token_hash": hash_segredo(access),
                    "kind": "access",
                    "expires_at": agora + timedelta(seconds=self.config.access_ttl_s),
                },
                {
                    **base,
                    "token_hash": hash_segredo(refresh),
                    "kind": "refresh",
                    "expires_at": agora + timedelta(seconds=self.config.refresh_ttl_s),
                },
            ],
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",  # noqa: S106 - tipo do token, não segredo
            expires_in=self.config.access_ttl_s,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        def trocar() -> OAuthToken:
            with self.engine.begin() as con:
                usado = con.execute(
                    sa.update(e.oauth_codes)
                    .where(
                        e.oauth_codes.c.code_hash == hash_segredo(authorization_code.code),
                        e.oauth_codes.c.used_at.is_(None),
                    )
                    .values(used_at=self.agora())
                    .returning(e.oauth_codes.c.code_hash)
                ).first()
                if usado is None:
                    raise TokenError("invalid_grant", "authorization code already used")
                return self._emitir(
                    con, client.client_id or "", authorization_code.scopes, novo_segredo()
                )

        return await anyio.to_thread.run_sync(trocar)

    def _token(self, token: str, kind: str) -> Any:
        with self.engine.connect() as con:
            return con.execute(
                sa.select(e.oauth_tokens).where(
                    e.oauth_tokens.c.token_hash == hash_segredo(token),
                    e.oauth_tokens.c.kind == kind,
                )
            ).first()

    def _revogar_familia(self, con: sa.Connection, family: str) -> None:
        con.execute(
            sa.update(e.oauth_tokens)
            .where(e.oauth_tokens.c.family == family, e.oauth_tokens.c.revoked_at.is_(None))
            .values(revoked_at=self.agora())
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        def ler() -> RefreshToken | None:
            r = self._token(refresh_token, "refresh")
            if r is None or r.client_id != client.client_id:
                return None
            if r.revoked_at is not None:
                if self.agora() - r.revoked_at > GRACA_REUSO:
                    log.warning("refresh token reusado depois da troca: família revogada")
                    with self.engine.begin() as con:
                        self._revogar_familia(con, r.family)
                return None
            return RefreshToken(
                token=refresh_token,
                client_id=r.client_id,
                scopes=r.scopes.split(),
                expires_at=int(r.expires_at.timestamp()),
                resource=r.resource,
            )

        return await anyio.to_thread.run_sync(ler)

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        def trocar() -> OAuthToken:
            with self.engine.begin() as con:
                r = con.execute(
                    sa.update(e.oauth_tokens)
                    .where(
                        e.oauth_tokens.c.token_hash == hash_segredo(refresh_token.token),
                        e.oauth_tokens.c.kind == "refresh",
                        e.oauth_tokens.c.revoked_at.is_(None),
                        e.oauth_tokens.c.expires_at > self.agora(),
                    )
                    .values(revoked_at=self.agora())
                    .returning(e.oauth_tokens.c.family)
                ).first()
                if r is None:
                    raise TokenError("invalid_grant", "refresh token is no longer valid")
                return self._emitir(con, client.client_id or "", scopes, r.family)

        return await anyio.to_thread.run_sync(trocar)

    async def load_access_token(self, token: str) -> AccessToken | None:
        def ler() -> AccessToken | None:
            r = self._token(token, "access")
            if r is None or r.revoked_at is not None or r.expires_at <= self.agora():
                return None
            return AccessToken(
                token=token,
                client_id=r.client_id,
                scopes=r.scopes.split(),
                expires_at=int(r.expires_at.timestamp()),
                resource=r.resource,
                claims={"iss": self.config.url_publica},
            )

        return await anyio.to_thread.run_sync(ler)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        def revogar() -> None:
            kind = "refresh" if isinstance(token, RefreshToken) else "access"
            r = self._token(token.token, kind)
            if r is not None:
                with self.engine.begin() as con:
                    self._revogar_familia(con, r.family)

        await anyio.to_thread.run_sync(revogar)

    async def exchange_identity_assertion(
        self, client: OAuthClientInformationFull, params: IdentityAssertionParams
    ) -> OAuthToken:
        raise TokenError("unsupported_grant_type", "identity assertion is not supported")

    async def verify_token(self, token: str) -> AccessToken | None:
        """``TokenVerifier`` do lado do recurso (o ``/mcp``)."""
        return await self.load_access_token(token)
