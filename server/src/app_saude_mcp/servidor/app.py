"""Monta o app ASGI: MCP em ``/mcp``, OAuth, páginas, segurança e coletor.

Rotas:

- ``/mcp``: Streamable HTTP sem estado, respostas JSON, exige Bearer com ``health:read``.
- ``/.well-known/oauth-protected-resource/mcp``: metadados do recurso (RFC 9728).
- ``/.well-known/oauth-authorization-server``: metadados do servidor (RFC 8414), com
  ``"none"`` e CIMD anunciados (o Claude só usa CIMD quando vê os dois).
- ``/authorize``, ``/token``, ``/register``, ``/revoke``: handlers do SDK.
- ``/entrar``, ``/admin``, ``/about``, ``/privacy``, ``/healthz``, ``/readyz``: ``web.py``.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable
from importlib.resources import files

import httpx
import sqlalchemy as sa
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.middleware.auth_context import AuthContextMiddleware
from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend, RequireAuthMiddleware
from mcp.server.auth.routes import (
    cors_middleware,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthMetadata
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .config import ESCOPO_LEITURA, ESCOPO_OFFLINE, ESCOPOS, ESCOPOS_RECURSO, ConfigServidor
from .ferramentas import criar_mcp
from .oauth import ProvedorOAuth
from .passkey import Passkeys
from .refeicoes import AcessoGoogle
from .web import Web

log = logging.getLogger(__name__)

#: Caminhos com limite de falhas por IP (spec: bloqueio após 10 falhas em 10 minutos).
LIMITADOS = ("/authorize", "/token", "/register", "/revoke", "/entrar", "/admin")
MAX_FALHAS = 10
JANELA_FALHAS = 600.0


class ExigirToken(RequireAuthMiddleware):
    """Como o do SDK, mas o 401/403 também diz o escopo (o Claude lê ``scope``)."""

    async def _send_auth_error(
        self, send: Send, status_code: int, error: str, description: str
    ) -> None:
        partes = [f'error="{error}"', f'error_description="{description}"']
        if self.resource_metadata_url:
            partes.append(f'resource_metadata="{self.resource_metadata_url}"')
        partes.append(f'scope="{" ".join(ESCOPOS_RECURSO)}"')
        corpo = (
            '{"error": "%s", "error_description": "%s"}' % (error, description)  # noqa: UP031
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(corpo)).encode()),
                    (b"www-authenticate", f"Bearer {', '.join(partes)}".encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": corpo})


class LimiteFalhas:
    """Conta respostas 400/401/403 por IP nos caminhos de login e bloqueia com 429."""

    def __init__(self, app: ASGIApp, relogio: Callable[[], float] = time.monotonic) -> None:
        self.app = app
        self.relogio = relogio
        self.falhas: dict[str, deque[float]] = defaultdict(deque)

    def _ip(self, scope: Scope) -> str:
        cliente = scope.get("client")
        return str(cliente[0]) if cliente else "?"

    def bloqueado(self, ip: str) -> bool:
        fila = self.falhas[ip]
        limite = self.relogio() - JANELA_FALHAS
        while fila and fila[0] < limite:
            fila.popleft()
        if not fila:
            self.falhas.pop(ip, None)
            return False
        return len(fila) >= MAX_FALHAS

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        caminho = scope.get("path", "")
        if scope["type"] != "http" or not caminho.startswith(LIMITADOS):
            await self.app(scope, receive, send)
            return
        ip = self._ip(scope)
        if self.bloqueado(ip):
            await send(
                {
                    "type": "http.response.start",
                    "status": 429,
                    "headers": [(b"content-type", b"text/plain"), (b"retry-after", b"600")],
                }
            )
            await send(
                {"type": "http.response.body", "body": b"Muitas falhas. Tente em 10 minutos."}
            )
            return

        async def contar(mensagem: Message) -> None:
            if mensagem["type"] == "http.response.start" and mensagem["status"] in (400, 401, 403):
                self.falhas[ip].append(self.relogio())
                log.info("falha %s em %s", mensagem["status"], caminho)
            await send(mensagem)

        await self.app(scope, receive, contar)


class Cabecalhos:
    """Cabeçalhos de segurança em todas as respostas."""

    CSP = (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
        "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    )

    def __init__(self, app: ASGIApp, https: bool) -> None:
        self.app = app
        self.extras = [
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"),
            (b"x-frame-options", b"DENY"),
            (b"content-security-policy", self.CSP.encode()),
        ]
        if https:
            self.extras.append((b"strict-transport-security", b"max-age=31536000"))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def com_cabecalhos(mensagem: Message) -> None:
            if mensagem["type"] == "http.response.start":
                existentes = {k.lower() for k, _ in mensagem.get("headers", [])}
                mensagem["headers"] = list(mensagem.get("headers", [])) + [
                    (k, v) for k, v in self.extras if k not in existentes
                ]
            await send(mensagem)

        await self.app(scope, receive, com_cabecalhos)


def metadados_servidor(config: ConfigServidor) -> OAuthMetadata:
    base = config.url_publica
    return OAuthMetadata(
        issuer=AnyHttpUrl(base),
        authorization_endpoint=AnyHttpUrl(base + "/authorize"),
        token_endpoint=AnyHttpUrl(base + "/token"),
        registration_endpoint=AnyHttpUrl(base + "/register"),
        revocation_endpoint=AnyHttpUrl(base + "/revoke"),
        scopes_supported=list(ESCOPOS),
        response_types_supported=["code"],
        grant_types_supported=["authorization_code", "refresh_token"],
        token_endpoint_auth_methods_supported=["none", "client_secret_post", "client_secret_basic"],
        revocation_endpoint_auth_methods_supported=[
            "none",
            "client_secret_post",
            "client_secret_basic",
        ],
        code_challenge_methods_supported=["S256"],
        client_id_metadata_document_supported=True,
        service_documentation=AnyHttpUrl(base + "/about"),
    )


class Coletor:
    """Roda o coletor da fase 1 numa thread, a cada ``intervalo_min`` minutos.

    A trava consultiva do Postgres do próprio coletor impede dois ciclos ao mesmo tempo,
    mesmo com mais de uma réplica.
    """

    def __init__(self, engine: sa.Engine, intervalo_min: int) -> None:
        self.engine = engine
        self.intervalo = intervalo_min * 60
        self.parar = threading.Event()
        self.thread: threading.Thread | None = None

    def iniciar(self) -> None:
        self.thread = threading.Thread(target=self._laco, name="coletor", daemon=True)
        self.thread.start()

    def encerrar(self) -> None:
        self.parar.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _laco(self) -> None:
        from ..coletor.cli import montar_coletor

        with httpx.Client(timeout=60) as http:
            while not self.parar.is_set():
                try:
                    res = montar_coletor(self.engine, http).ciclo()
                    log.info(
                        "coleta: status=%s gravados=%d dias=%d",
                        res.status,
                        res.gravados,
                        res.dias_recalculados,
                    )
                except Exception as erro:
                    log.warning("coleta falhou: %s", type(erro).__name__)
                self.parar.wait(self.intervalo)


def criar_app(
    engine: sa.Engine,
    config: ConfigServidor,
    *,
    provedor: ProvedorOAuth | None = None,
    passkeys: Passkeys | None = None,
    web: Web | None = None,
    coletor: bool | None = None,
    hosts_extras: tuple[str, ...] = (),
    acesso_google: AcessoGoogle | None = None,
) -> Starlette:
    provedor = provedor or ProvedorOAuth(engine, config)
    passkeys = passkeys or Passkeys(engine, config)
    web = web or Web(engine, config, provedor, passkeys)

    mcp = criar_mcp(engine, config.fuso, config.nome, acesso_google)
    seguranca = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[config.host, *hosts_extras],
        allowed_origins=[config.url_publica],
    )
    mcp.streamable_http_app(stateless_http=True, json_response=True, transport_security=seguranca)
    gerente = mcp.session_manager

    rotas_auth = create_auth_routes(
        provider=provedor,
        issuer_url=AnyHttpUrl(config.url_publica),
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=list(ESCOPOS),
            default_scopes=[ESCOPO_LEITURA, ESCOPO_OFFLINE],
        ),
        revocation_options=RevocationOptions(enabled=True),
    )
    metadados = Route(
        "/.well-known/oauth-authorization-server",
        endpoint=cors_middleware(
            MetadataHandler(metadados_servidor(config)).handle, ["GET", "OPTIONS"]
        ),
        methods=["GET", "OPTIONS"],
    )
    rotas_auth = [metadados] + [
        r for r in rotas_auth if getattr(r, "path", "") != "/.well-known/oauth-authorization-server"
    ]
    rotas_recurso = create_protected_resource_routes(
        resource_url=AnyHttpUrl(config.url_mcp),
        authorization_servers=[AnyHttpUrl(config.url_publica)],
        scopes_supported=list(ESCOPOS_RECURSO),
        resource_name=config.nome,
    )
    mcp_asgi: ASGIApp = AuthenticationMiddleware(
        AuthContextMiddleware(
            ExigirToken(
                StreamableHTTPASGIApp(gerente),
                [ESCOPO_LEITURA],
                AnyHttpUrl(config.url_metadados_recurso),
            )
        ),
        backend=BearerAuthBackend(provedor, resource_server_url=AnyHttpUrl(config.url_mcp)),
    )
    estaticos = StaticFiles(directory=str(files("app_saude_mcp.servidor") / "estatico"))
    rotas: list[BaseRoute] = [
        Route("/mcp", endpoint=mcp_asgi),
        *rotas_recurso,
        *rotas_auth,
        *web.rotas(),
        Mount("/static", app=estaticos, name="static"),
    ]

    rodar_coletor = config.coleta_automatica if coletor is None else coletor

    @contextlib.asynccontextmanager
    async def ciclo_de_vida(app: Starlette) -> AsyncIterator[None]:
        tarefa = Coletor(engine, config.coleta_intervalo_min) if rodar_coletor else None
        async with gerente.run():
            if tarefa:
                tarefa.iniciar()
            try:
                yield
            finally:
                if tarefa:
                    tarefa.encerrar()

    app = Starlette(routes=rotas, lifespan=ciclo_de_vida)
    app.add_middleware(LimiteFalhas)
    app.add_middleware(Cabecalhos, https=config.url_publica.startswith("https://"))
    app.state.provedor = provedor
    app.state.passkeys = passkeys
    return app
