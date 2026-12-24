"""O servidor HTTP inteiro: descoberta OAuth, login com passkey, tokens, MCP e páginas.

Tudo em processo (ASGI), com Postgres de verdade e um autenticador WebAuthn de software.
Nenhum dado real.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
import sqlalchemy as sa
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client

from apoio import Relogio, conectar_google, montar_coletor
from app_saude_mcp.config import ConfigColeta
from app_saude_mcp.db import esquema as e
from app_saude_mcp.fase0 import google_health as gh
from app_saude_mcp.servidor.app import LimiteFalhas, criar_app
from app_saude_mcp.servidor.config import REDIRECTS_PADRAO, ConfigServidor, redirect_permitido
from app_saude_mcp.servidor.oauth import ProvedorOAuth, hash_segredo
from app_saude_mcp.servidor.passkey import Passkeys
from app_saude_mcp.servidor.web import Web
from autenticador import Autenticador
from fake_escrita import FakeEscrita, acesso, conectar
from fake_google import FakeGoogle, gerar

URL = "http://localhost:8000"
CODIGO = "codigo-de-cadastro-sintetico-123"
REDIRECT = "http://localhost:3333/callback"
ORIGEM = {"origin": URL}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class Relogio2:
    """Relógio ajustável compartilhado pelo provedor e pelas passkeys."""

    agora_: datetime = field(default_factory=lambda: datetime.now(UTC))

    def agora(self) -> datetime:
        return self.agora_

    def avancar(self, **kw: float) -> None:
        self.agora_ += timedelta(**kw)


@dataclass
class Ambiente:
    app: Any
    http: httpx2.AsyncClient
    engine: sa.Engine
    relogio: Relogio2
    provedor: ProvedorOAuth
    aut: Autenticador
    cimd: dict[str, dict[str, Any]]

    async def post_json(self, caminho: str, dados: dict[str, Any], **kw: Any) -> httpx2.Response:
        return await self.http.post(caminho, json=dados, headers=ORIGEM, **kw)


async def _montar(engine: sa.Engine, **extras: Any) -> AsyncIterator[Ambiente]:
    config = ConfigServidor(url_publica=URL, codigo_cadastro=CODIGO)
    relogio = Relogio2()
    cimd: dict[str, dict[str, Any]] = {}

    async def buscar(url: str) -> dict[str, Any]:
        if url not in cimd:
            raise ValueError("sem documento")
        return cimd[url]

    provedor = ProvedorOAuth(engine, config, buscar_cimd=buscar, agora=relogio.agora)
    passkeys = Passkeys(engine, config, agora=relogio.agora)
    web = Web(engine, config, provedor, passkeys, **extras)
    app = criar_app(engine, config, provedor=provedor, passkeys=passkeys, web=web, coletor=False)
    transporte = httpx2.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=transporte, base_url=URL) as http,
    ):
        yield Ambiente(app, http, engine, relogio, provedor, Autenticador(URL, "localhost"), cimd)


@pytest.fixture
async def amb(engine: sa.Engine) -> AsyncIterator[Ambiente]:
    async for a in _montar(engine):
        yield a


# ---------------------------------------------------------------------- apoio dos fluxos


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    desafio = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode()
    return verifier, desafio.rstrip("=")


async def _cadastrar_passkey(a: Ambiente) -> None:
    r = await a.post_json("/admin/cadastro/opcoes", {"codigo": CODIGO})
    assert r.status_code == 200, r.text
    corpo = r.json()
    r = await a.post_json(
        "/admin/cadastro/concluir",
        {"desafio": corpo["desafio"], "credencial": a.aut.criar(corpo["opcoes"]), "nome": "Teste"},
    )
    assert r.status_code == 200, r.text
    a.http.cookies.clear()


async def _registrar(a: Ambiente, redirect: str = REDIRECT) -> str:
    r = await a.http.post(
        "/register",
        json={
            "redirect_uris": [redirect],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "client_name": "Cliente de teste",
        },
    )
    assert r.status_code == 201, r.text
    client_id: str = r.json()["client_id"]
    return client_id


async def _autorizar(
    a: Ambiente, client_id: str, desafio: str, *, resource: str = URL + "/mcp", scope: str = ""
) -> httpx2.Response:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": desafio,
        "code_challenge_method": "S256",
        "state": "estado-1",
        "resource": resource,
    }
    if scope:
        params["scope"] = scope
    return await a.http.get("/authorize", params=params)


async def _login_oauth(a: Ambiente, location: str) -> str:
    pedido = parse_qs(urlsplit(location).query)["pedido"][0]
    pagina = await a.http.get(location)
    assert "Cliente de teste" in pagina.text and "localhost" in pagina.text
    r = await a.post_json("/entrar/opcoes", {"pedido": pedido})
    assert r.status_code == 200, r.text
    corpo = r.json()
    r = await a.post_json(
        "/entrar/verificar",
        {
            "pedido": pedido,
            "desafio": corpo["desafio"],
            "credencial": a.aut.assinar(corpo["opcoes"]),
        },
    )
    assert r.status_code == 200, r.text
    destino: str = r.json()["redirect"]
    assert destino.startswith(REDIRECT)
    q = parse_qs(urlsplit(destino).query)
    assert q["state"] == ["estado-1"]
    return q["code"][0]


async def _tokens(a: Ambiente, *, scope: str = "") -> tuple[str, dict[str, Any]]:
    client_id = await _registrar(a)
    verifier, desafio = _pkce()
    r = await _autorizar(a, client_id, desafio, scope=scope)
    assert r.status_code == 302, r.text
    codigo = await _login_oauth(a, r.headers["location"])
    r = await a.http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": codigo,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": URL + "/mcp",
        },
    )
    assert r.status_code == 200, r.text
    return client_id, r.json()


def _cliente_mcp(a: Ambiente, token: str) -> Client:
    http = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=a.app),
        base_url=URL,
        headers={"authorization": f"Bearer {token}"},
    )
    return Client(streamable_http_client(URL + "/mcp", http_client=http))


async def _mcp_status(a: Ambiente, token: str | None) -> httpx2.Response:
    cab = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
    if token:
        cab["authorization"] = f"Bearer {token}"
    return await a.http.post(
        "/mcp",
        headers=cab,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )


# ---------------------------------------------------------------------- descoberta


@pytest.mark.anyio
async def test_descoberta(amb: Ambiente) -> None:
    r = await _mcp_status(amb, None)
    assert r.status_code == 401
    cab = r.headers["www-authenticate"]
    assert f'resource_metadata="{URL}/.well-known/oauth-protected-resource/mcp"' in cab
    assert 'scope="health:read nutrition:write"' in cab

    prm = (await amb.http.get("/.well-known/oauth-protected-resource/mcp")).json()
    assert prm["resource"] == URL + "/mcp"
    assert [s.rstrip("/") for s in prm["authorization_servers"]] == [URL]
    assert prm["scopes_supported"] == ["health:read", "nutrition:write"]

    asm = (await amb.http.get("/.well-known/oauth-authorization-server")).json()
    assert asm["issuer"].rstrip("/") == URL
    assert asm["client_id_metadata_document_supported"] is True
    assert "none" in asm["token_endpoint_auth_methods_supported"]
    assert asm["code_challenge_methods_supported"] == ["S256"]
    assert set(asm["scopes_supported"]) == {"health:read", "nutrition:write", "offline_access"}
    assert "authorization_response_iss_parameter_supported" not in asm


@pytest.mark.anyio
async def test_paginas_publicas_e_cabecalhos(amb: Ambiente) -> None:
    for caminho in ("/", "/about", "/privacy", "/healthz", "/readyz"):
        r = await amb.http.get(caminho)
        assert r.status_code == 200, caminho
        assert r.headers["x-content-type-options"] == "nosniff"
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "Limited Use" in (await amb.http.get("/privacy")).text
    assert (await amb.http.get("/static/passkey.js")).status_code == 200


# ---------------------------------------------------------------------- fluxo completo


@pytest.mark.anyio
async def test_fluxo_completo_e_passos_de_ontem(amb: Ambiente) -> None:
    # dados sintéticos: 3 dias até "hoje"
    hoje = datetime.now(UTC).date()
    fake = FakeGoogle(*gerar(3, ate=hoje, semente=5))
    relogio = Relogio(datetime.now(UTC))
    conectar_google(amb.engine, relogio.agora)
    res = montar_coletor(
        amb.engine,
        fake.transporte(),
        relogio,
        config=ConfigColeta(data_inicial=hoje - timedelta(2)),
    ).ciclo(max_janelas_carga=None)
    assert res.status == "ok", res.erros

    await _cadastrar_passkey(amb)
    client_id, tok = await _tokens(amb)
    assert tok["token_type"].lower() == "bearer"
    assert tok["expires_in"] == 3600
    # sem scope no pedido (como o Claude faz quando o 401 já diz o escopo): só leitura,
    # e o refresh token vem mesmo assim
    assert tok["scope"] == "health:read"
    assert tok["refresh_token"]

    ontem = (datetime.now(UTC) - timedelta(hours=3)).date() - timedelta(days=1)
    with amb.engine.connect() as con:
        esperado = con.execute(
            sa.select(e.daily_summary.c.value).where(
                e.daily_summary.c.metric == "steps", e.daily_summary.c.day == ontem
            )
        ).scalar_one()

    async with _cliente_mcp(amb, tok["access_token"]) as mcp:
        nomes = [t.name for t in (await mcp.list_tools()).tools]
        assert len(nomes) == 10
        resultado = await mcp.call_tool(
            "get_daily_summary",
            {"start_date": ontem.isoformat(), "end_date": ontem.isoformat(), "metrics": ["steps"]},
        )
    assert not resultado.is_error, resultado.content
    assert resultado.structured_content is not None
    assert resultado.structured_content["rows"] == [
        {"date": ontem.isoformat(), "metric": "steps", "value": esperado, "unit": "count"}
    ]

    with amb.engine.connect() as con:
        auditoria = con.execute(sa.select(e.audit_log.c.tool, e.audit_log.c.client_id)).all()
    assert ("get_daily_summary", client_id) in [tuple(x) for x in auditoria]

    # depois de 1 hora o access token vence e o refresh renova sozinho
    amb.relogio.avancar(hours=1, seconds=1)
    assert (await _mcp_status(amb, tok["access_token"])).status_code == 401
    r = await amb.http.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": client_id,
            "resource": URL + "/mcp",
        },
    )
    assert r.status_code == 200, r.text
    novo = r.json()
    assert novo["refresh_token"] != tok["refresh_token"]
    assert (await _mcp_status(amb, novo["access_token"])).status_code == 200

    # reusar o refresh antigo falha
    r = await amb.http.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": client_id,
        },
    )
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"

    # revogar derruba a família
    # o handler do SDK exige o campo client_secret, mesmo vazio, para clientes públicos
    r = await amb.http.post(
        "/revoke",
        data={"token": novo["refresh_token"], "client_id": client_id, "client_secret": ""},
    )
    assert r.status_code == 200, r.text
    assert (await _mcp_status(amb, novo["access_token"])).status_code == 401


@pytest.mark.anyio
async def test_codigo_so_vale_uma_vez_e_exige_pkce(amb: Ambiente) -> None:
    await _cadastrar_passkey(amb)
    client_id = await _registrar(amb)
    verifier, desafio = _pkce()
    r = await _autorizar(amb, client_id, desafio)
    codigo = await _login_oauth(amb, r.headers["location"])
    base = {
        "grant_type": "authorization_code",
        "code": codigo,
        "redirect_uri": REDIRECT,
        "client_id": client_id,
    }
    r = await amb.http.post("/token", data={**base, "code_verifier": "errado" * 8})
    assert r.status_code == 400
    r = await amb.http.post("/token", data={**base, "code_verifier": verifier})
    assert r.status_code == 200
    r = await amb.http.post("/token", data={**base, "code_verifier": verifier})
    assert r.status_code == 400


# ---------------------------------------------------------------------- tokens recusados


def _gravar_token(a: Ambiente, *, resource: str, scopes: str, validade: timedelta) -> str:
    token = secrets.token_urlsafe(32)
    agora = a.relogio.agora()
    with a.engine.begin() as con:
        con.execute(
            sa.insert(e.oauth_clients).values(
                client_id="cliente-x", kind="dcr", info={"client_id": "cliente-x"}, created_at=agora
            )
        )
        con.execute(
            sa.insert(e.oauth_tokens).values(
                token_hash=hash_segredo(token),
                kind="access",
                client_id="cliente-x",
                scopes=scopes,
                resource=resource,
                family="fam-x",
                expires_at=agora + validade,
                created_at=agora,
            )
        )
    return token


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("resource", "scopes", "validade", "status"),
    [
        ("https://outro.exemplo/mcp", "health:read", timedelta(hours=1), 401),
        (URL + "/mcp", "health:read", timedelta(seconds=-1), 401),
        (URL + "/mcp", "offline_access", timedelta(hours=1), 403),
        (URL + "/mcp", "health:read", timedelta(hours=1), 200),
    ],
    ids=["audiencia-errada", "vencido", "sem-escopo", "valido"],
)
async def test_tokens_recusados(
    amb: Ambiente, resource: str, scopes: str, validade: timedelta, status: int
) -> None:
    token = _gravar_token(amb, resource=resource, scopes=scopes, validade=validade)
    r = await _mcp_status(amb, token)
    assert r.status_code == status, r.text
    if status != 200:
        assert "www-authenticate" in r.headers
    assert (await _mcp_status(amb, "inventado")).status_code == 401


# ---------------------------------------------------------------------- clientes


@pytest.mark.anyio
async def test_registro_recusa_redirect_estranho(amb: Ambiente) -> None:
    r = await amb.http.post(
        "/register",
        json={
            "redirect_uris": ["https://malicioso.exemplo/cb"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_redirect_uri"


@pytest.mark.anyio
async def test_authorize_recusa_outro_recurso(amb: Ambiente) -> None:
    client_id = await _registrar(amb)
    _, desafio = _pkce()
    r = await _autorizar(amb, client_id, desafio, resource="https://outro.exemplo/mcp")
    assert r.status_code == 302
    assert "error=invalid_target" in r.headers["location"]


@pytest.mark.anyio
async def test_cimd_do_claude(amb: Ambiente) -> None:
    cid = "https://claude.ai/oauth/mcp-oauth-client-metadata"
    amb.cimd[cid] = {
        "client_id": cid,
        "client_name": "Claude",
        "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    cliente = await amb.provedor.get_client(cid)
    assert cliente is not None and cliente.client_name == "Claude"
    # host fora da lista não é buscado
    outro = "https://malicioso.exemplo/meta"
    amb.cimd[outro] = {**amb.cimd[cid], "client_id": outro}
    assert await amb.provedor.get_client(outro) is None
    # documento que não bate com o próprio endereço é recusado
    torto = "https://chatgpt.com/meta"
    amb.cimd[torto] = {**amb.cimd[cid], "client_id": "https://chatgpt.com/outro"}
    assert await amb.provedor.get_client(torto) is None


# ---------------------------------------------------------------------- passkey e administração


@pytest.mark.anyio
async def test_primeira_passkey_exige_codigo(amb: Ambiente) -> None:
    r = await amb.post_json("/admin/cadastro/opcoes", {"codigo": "errado"})
    assert r.status_code == 401
    r = await amb.http.post("/admin/cadastro/opcoes", json={"codigo": CODIGO})
    assert r.status_code == 403  # sem Origin
    r = await amb.http.post(
        "/admin/cadastro/opcoes",
        json={"codigo": CODIGO},
        headers={"origin": "https://outro.exemplo"},
    )
    assert r.status_code == 403
    assert "Cadastrar" in (await amb.http.get("/admin")).text

    await _cadastrar_passkey(amb)
    # com passkey cadastrada, o código não basta
    r = await amb.post_json("/admin/cadastro/opcoes", {"codigo": CODIGO})
    assert r.status_code == 401


@pytest.mark.anyio
async def test_login_admin_e_painel(amb: Ambiente) -> None:
    await _cadastrar_passkey(amb)
    assert (await amb.post_json("/admin/sair", {})).status_code == 401
    r = await amb.post_json("/admin/entrar/opcoes", {})
    corpo = r.json()
    r = await amb.post_json(
        "/admin/entrar/verificar",
        {"desafio": corpo["desafio"], "credencial": amb.aut.assinar(corpo["opcoes"])},
    )
    assert r.status_code == 200, r.text
    painel = (await amb.http.get("/admin")).text
    assert URL + "/mcp" in painel
    # o mesmo desafio não vale duas vezes
    r = await amb.post_json(
        "/admin/entrar/verificar",
        {"desafio": corpo["desafio"], "credencial": amb.aut.assinar(corpo["opcoes"])},
    )
    assert r.status_code == 401
    assert (await amb.post_json("/admin/sair", {})).status_code == 200
    assert URL + "/mcp" not in (await amb.http.get("/admin")).text


@pytest.mark.anyio
async def test_passkey_de_outra_origem_e_recusada(amb: Ambiente) -> None:
    await _cadastrar_passkey(amb)
    r = await amb.post_json("/admin/entrar/opcoes", {})
    corpo = r.json()
    falsa = amb.aut.assinar(corpo["opcoes"], origem="https://phishing.exemplo")
    r = await amb.post_json(
        "/admin/entrar/verificar", {"desafio": corpo["desafio"], "credencial": falsa}
    )
    assert r.status_code == 401


@pytest.mark.anyio
async def test_cancelar_login_volta_com_access_denied(amb: Ambiente) -> None:
    client_id = await _registrar(amb)
    _, desafio = _pkce()
    r = await _autorizar(amb, client_id, desafio)
    pedido = parse_qs(urlsplit(r.headers["location"]).query)["pedido"][0]
    sem_passkey = (await amb.http.get(r.headers["location"])).text
    assert "/admin" in sem_passkey
    r = await amb.post_json("/entrar/cancelar", {"pedido": pedido})
    assert "error=access_denied" in r.json()["redirect"]
    assert "expirou" in (await amb.http.get(f"/entrar?pedido={pedido}")).text


@pytest.mark.anyio
async def test_conectar_google_pela_administracao(engine: sa.Engine) -> None:
    trocas: list[tuple[str, str]] = []

    def trocar(_cliente: Any, codigo: str, verifier: str) -> dict[str, Any]:
        trocas.append((codigo, verifier))
        return {"refresh_token": "refresh-sintetico", "scope": "", "expires_in": 3599}

    ambiente = {
        "GOOGLE_CLIENT_ID": "id-sintetico.apps.googleusercontent.com",
        "GOOGLE_CLIENT_SECRET": "segredo-sintetico",
        "GOOGLE_TOKEN_KEK": base64.urlsafe_b64encode(b"k" * 32).decode(),
    }
    async for a in _montar(engine, trocar_codigo_google=trocar, ambiente=ambiente):
        await _cadastrar_passkey(a)
        r = await a.post_json("/admin/entrar/opcoes", {})
        corpo = r.json()
        await a.post_json(
            "/admin/entrar/verificar",
            {"desafio": corpo["desafio"], "credencial": a.aut.assinar(corpo["opcoes"])},
        )
        r = await a.post_json("/admin/google/iniciar", {})
        assert r.status_code == 200, r.text
        pedido = parse_qs(urlsplit(r.json()["url"]).query)
        state = pedido["state"][0]
        # leitura da coleta + gravar alimentação (ADR 0007)
        assert set(pedido["scope"][0].split()) == set(gh.SCOPES_SERVIDOR)
        assert gh.SCOPE_NUTRICAO_ESCRITA in pedido["scope"][0]
        volta = f"http://localhost/?state={state}&code=codigo-sintetico"
        r = await a.post_json("/admin/google/concluir", {"url": volta})
        assert r.status_code == 200, r.text
        assert "gravar alimentação não foi marcada" in r.json()["mensagem"]
        assert trocas and trocas[0][0] == "codigo-sintetico"
        with engine.connect() as con:
            assert (
                con.execute(sa.select(sa.func.count()).select_from(e.provider_credentials)).scalar()
                == 1
            )
        # o mesmo state não vale de novo
        r = await a.post_json("/admin/google/concluir", {"url": volta})
        assert r.status_code == 400


# ---------------------------------------------------------------------- limite de falhas


@pytest.mark.anyio
async def test_limite_de_falhas_bloqueia_com_429(amb: Ambiente) -> None:
    for _ in range(10):
        r = await amb.post_json("/admin/cadastro/opcoes", {"codigo": "errado"})
        assert r.status_code == 401
    r = await amb.post_json("/admin/cadastro/opcoes", {"codigo": CODIGO})
    assert r.status_code == 429
    assert r.headers["retry-after"] == "600"
    assert (await amb.http.get("/healthz")).status_code == 200  # fora dos caminhos limitados


def test_limite_de_falhas_esquece_depois_da_janela() -> None:
    agora = [0.0]
    limite = LimiteFalhas(lambda *_: None, relogio=lambda: agora[0])  # type: ignore[arg-type]
    limite.falhas["1.2.3.4"].extend([0.0] * 10)
    assert limite.bloqueado("1.2.3.4")
    agora[0] = 601.0
    assert not limite.bloqueado("1.2.3.4")


@pytest.mark.parametrize(
    ("uri", "ok"),
    [
        ("https://claude.ai/api/mcp/auth_callback", True),
        ("http://localhost:53682/callback", True),
        ("http://localhost:6274/oauth/callback", True),
        ("http://127.0.0.1:6274/oauth/callback/debug", True),
        ("https://chatgpt.com/connector_platform_oauth_redirect", True),
        ("https://chatgpt.com/connector/oauth/abc_123", True),
        ("https://chatgpt.com/connector/oauth/abc/../x", False),
        ("https://claude.ai/api/mcp/auth_callback?x=1", False),
        ("https://claude.ai.malicioso.exemplo/api/mcp/auth_callback", False),
        ("http://claude.ai/api/mcp/auth_callback", False),
        ("http://localhost:1/outro", False),
        ("https://user@claude.ai/api/mcp/auth_callback", False),
    ],
)
def test_redirects_permitidos(uri: str, ok: bool) -> None:
    assert redirect_permitido(uri, REDIRECTS_PADRAO) is ok


# ---------------------------------------------------------------------- escrita (ADR 0007)


@pytest.mark.anyio
async def test_escopo_de_escrita_aparece_no_login_e_libera_a_ferramenta(
    engine: sa.Engine,
) -> None:

    fake = FakeEscrita()
    conectar(engine, datetime.now(UTC))
    config = ConfigServidor(url_publica=URL, codigo_cadastro=CODIGO)
    relogio = Relogio2()
    provedor = ProvedorOAuth(engine, config, agora=relogio.agora)
    passkeys = Passkeys(engine, config, agora=relogio.agora)
    app = criar_app(
        engine,
        config,
        provedor=provedor,
        passkeys=passkeys,
        web=Web(engine, config, provedor, passkeys),
        coletor=False,
        acesso_google=acesso(fake),
    )
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=URL) as http,
    ):
        a = Ambiente(app, http, engine, relogio, provedor, Autenticador(URL, "localhost"), {})
        await _cadastrar_passkey(a)

        # só leitura: a página diz que nada muda e a ferramenta recusa
        _, leitura = await _tokens(a)
        assert leitura["scope"] == "health:read"
        args = {"data": "2026-12-24", "hora": "12:00", "nome": "Salada", "kcal": 90}
        async with _cliente_mcp(a, leitura["access_token"]) as mcp:
            r = await mcp.call_tool("registrar_refeicao", args)
        assert r.is_error and fake.pontos == {}

        # com o escopo de escrita: a página avisa e a gravação passa
        client_id = await _registrar(a)
        _, desafio = _pkce()
        pedido = await _autorizar(a, client_id, desafio, scope="health:read nutrition:write")
        pagina = await a.http.get(pedido.headers["location"])
        assert "gravar e apagar refeições" in pagina.text
        _, escrita = await _tokens(a, scope="health:read nutrition:write offline_access")
        assert set(escrita["scope"].split()) == {"health:read", "nutrition:write", "offline_access"}
        async with _cliente_mcp(a, escrita["access_token"]) as mcp:
            r = await mcp.call_tool("registrar_refeicao", args)
        assert not r.is_error, r.content
        assert len(fake.pontos) == 1
