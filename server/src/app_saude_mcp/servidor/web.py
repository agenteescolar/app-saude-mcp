"""Páginas e endpoints do navegador: login do OAuth, administração e páginas públicas.

Tudo que muda estado é ``POST`` com JSON, de mesma origem (o cabeçalho ``Origin`` precisa
ser o da instalação) e, na administração, com o cookie de sessão aberto pela passkey.
As páginas não carregam nada de fora; o JavaScript fica em ``/static/passkey.js``.
"""

from __future__ import annotations

import html
import json
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import anyio.to_thread
import httpx
import sqlalchemy as sa
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from .. import cripto
from ..coletor import repositorio as repo
from ..coletor.alertas import ALERTA_DESCONECTADO
from ..db import esquema as e
from ..fase0 import google_health as gh
from .config import ESCOPO_ESCRITA_NUTRICAO, ConfigServidor
from .oauth import ProvedorOAuth, hash_segredo
from .passkey import SESSAO_TTL, Passkeys

log = logging.getLogger(__name__)

COOKIE = "__Host-sessao"
COOKIE_LOCAL = "sessao"  # em http://localhost o prefixo __Host- não vale
GOOGLE_TTL = timedelta(minutes=15)


def _pagina(titulo: str, corpo: str, nome: str) -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{html.escape(titulo)} · {html.escape(nome)}</title>
<link rel="stylesheet" href="/static/estilo.css">
<script src="/static/passkey.js" defer></script>
</head><body><main>
{corpo}
<p class="rodape"><a href="/about">Sobre</a> · <a href="/privacy">Privacidade</a></p>
</main></body></html>"""
    )


@dataclass
class Web:
    engine: sa.Engine
    config: ConfigServidor
    provedor: ProvedorOAuth
    passkeys: Passkeys
    #: Troca do código do Google (injetável nos testes).
    trocar_codigo_google: Callable[[gh.ClienteOAuth, str, str], dict[str, Any]] | None = None
    ambiente: dict[str, str] | None = None

    @property
    def cookie(self) -> str:
        return COOKIE if self.config.url_publica.startswith("https://") else COOKIE_LOCAL

    # ------------------------------------------------------------------ apoio

    def _mesma_origem(self, request: Request) -> bool:
        return request.headers.get("origin", "") == self.config.url_publica

    async def _json(self, request: Request) -> dict[str, Any] | None:
        if not self._mesma_origem(request):
            return None
        try:
            dados = await request.json()
        except (ValueError, UnicodeDecodeError):
            return None
        return dados if isinstance(dados, dict) else None

    def _sessao(self, request: Request) -> bool:
        token = request.cookies.get(self.cookie)
        with self.engine.connect() as con:
            return self.passkeys.sessao_valida(con, token)

    def _com_cookie(self, resposta: Response, token: str) -> Response:
        resposta.set_cookie(
            self.cookie,
            token,
            max_age=int(SESSAO_TTL.total_seconds()),
            httponly=True,
            secure=self.config.url_publica.startswith("https://"),
            samesite="strict",
            path="/",
        )
        return resposta

    @staticmethod
    def _erro(mensagem: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"erro": mensagem}, status_code=status)

    def _protegido(
        self, fn: Callable[[Request, dict[str, Any]], Awaitable[Response]]
    ) -> Callable[[Request], Awaitable[Response]]:
        """POST de administração: mesma origem, JSON e sessão aberta."""

        async def handler(request: Request) -> Response:
            dados = await self._json(request)
            if dados is None:
                return self._erro("Pedido recusado.", 403)
            if not await anyio.to_thread.run_sync(self._sessao, request):
                return self._erro("Entre com a passkey primeiro.", 401)
            return await fn(request, dados)

        return handler

    # ------------------------------------------------------------------ login do OAuth

    async def entrar(self, request: Request) -> Response:
        pedido = request.query_params.get("pedido", "")
        dados = await anyio.to_thread.run_sync(self.provedor.ler_pedido, pedido)
        nome = self.config.nome
        if dados is None:
            return _pagina(
                "Login expirado",
                "<h1>Este pedido de login expirou</h1><p>Volte ao Claude ou ao ChatGPT e "
                "conecte de novo.</p>",
                nome,
            )
        with self.engine.connect() as con:
            tem_passkey = self.passkeys.existe_alguma(con)
        destino = urlsplit(dados["redirect_uri"]).hostname or "?"
        cliente = dados.get("client_name") or dados["client_id"]
        if not tem_passkey:
            corpo = (
                "<h1>Falta cadastrar a passkey</h1><p>Antes de conectar, cadastre a passkey "
                'desta instalação em <a href="/admin">/admin</a> e depois volte e conecte de novo.</p>'
            )
            return _pagina("Entrar", corpo, nome)
        if ESCOPO_ESCRITA_NUTRICAO in (dados.get("scopes") or []):
            acesso = (
                "quer <strong>ler</strong> os dados de saúde desta instalação e "
                "<strong>gravar e apagar refeições</strong> no seu Google Health. Ele não "
                "consegue mudar nenhum outro dado."
            )
        else:
            acesso = (
                "quer <strong>ler</strong> os dados de saúde desta instalação. Nada pode ser "
                "alterado ou apagado por esse acesso."
            )
        corpo = f"""<h1>Conectar aos seus dados de saúde</h1>
<p><strong>{html.escape(str(cliente))}</strong> {acesso}</p>
<p>Depois do login, o navegador volta para <strong>{html.escape(destino)}</strong>.</p>
<div id="acoes" data-pedido="{html.escape(pedido)}">
<button id="entrar-passkey" class="principal">Entrar com passkey</button>
<button id="cancelar">Cancelar</button>
</div>
<p id="mensagem" role="status"></p>"""
        return _pagina("Entrar", corpo, nome)

    async def entrar_opcoes(self, request: Request) -> Response:
        dados = await self._json(request)
        pedido = str((dados or {}).get("pedido", ""))
        if dados is None or not await anyio.to_thread.run_sync(self.provedor.ler_pedido, pedido):
            return self._erro("Pedido de login inválido ou expirado.", 400)

        def criar() -> tuple[str, str]:
            with self.engine.begin() as con:
                return self.passkeys.opcoes_login(con, "oauth", hash_segredo(pedido))

        ident, opcoes = await anyio.to_thread.run_sync(criar)
        return JSONResponse({"desafio": ident, "opcoes": json.loads(opcoes)})

    async def entrar_verificar(self, request: Request) -> Response:
        dados = await self._json(request)
        if dados is None:
            return self._erro("Pedido recusado.", 403)
        pedido = str(dados.get("pedido", ""))

        def verificar() -> str | None:
            with self.engine.begin() as con:
                ok, ref = self.passkeys.verificar(
                    con, str(dados.get("desafio", "")), dados.get("credencial") or {}, "oauth"
                )
                if not ok or ref != hash_segredo(pedido):
                    return None
                return self.provedor.concluir(con, pedido)

        destino = await anyio.to_thread.run_sync(verificar)
        if destino is None:
            return self._erro("A passkey não foi aceita. Tente de novo.", 401)
        log.info("login OAuth concluído com passkey")
        return JSONResponse({"redirect": destino})

    async def entrar_cancelar(self, request: Request) -> Response:
        dados = await self._json(request)
        if dados is None:
            return self._erro("Pedido recusado.", 403)

        def negar() -> str | None:
            with self.engine.begin() as con:
                return self.provedor.negar(con, str(dados.get("pedido", "")))

        destino = await anyio.to_thread.run_sync(negar)
        if destino is None:
            return self._erro("Pedido de login inválido ou expirado.")
        return JSONResponse({"redirect": destino})

    # ------------------------------------------------------------------ administração

    def _estado_admin(self) -> dict[str, Any]:
        with self.engine.connect() as con:
            cred = con.execute(
                sa.select(e.provider_credentials.c.status, e.provider_credentials.c.connected_at)
            ).first()
            ultimo = con.scalar(sa.select(sa.func.max(e.sync_state.c.last_success_at)))
            alertas = (
                con.execute(sa.select(e.alerts.c.message).where(e.alerts.c.resolved_at.is_(None)))
                .scalars()
                .all()
            )
            leituras = con.execute(
                sa.select(
                    e.audit_log.c.at, e.audit_log.c.tool, e.audit_log.c.rows, e.audit_log.c.status
                )
                .order_by(e.audit_log.c.id.desc())
                .limit(20)
            ).all()
            return {
                "passkeys": self.passkeys.listar(con),
                "google": cred.status if cred else "nunca conectado",
                "conectado_em": cred.connected_at if cred else None,
                "ultima_coleta": ultimo,
                "alertas": alertas,
                "leituras": leituras,
            }

    async def admin(self, request: Request) -> Response:
        nome = self.config.nome
        if not await anyio.to_thread.run_sync(self._sessao, request):
            with self.engine.connect() as con:
                tem = self.passkeys.existe_alguma(con)
            if not tem:
                if not self.config.codigo_cadastro:
                    corpo = (
                        "<h1>Primeiro acesso</h1><p>Defina a variável CODIGO_CADASTRO_PASSKEY "
                        "no servidor (veja o README, fase 2) e recarregue esta página.</p>"
                    )
                else:
                    corpo = """<h1>Primeiro acesso: cadastrar a passkey</h1>
<p>Digite o código de cadastro definido no servidor (CODIGO_CADASTRO_PASSKEY).</p>
<label>Código <input id="codigo" type="password" autocomplete="off"></label>
<label>Nome desta passkey <input id="nome-passkey" value="Celular"></label>
<button id="cadastrar-primeira" class="principal">Cadastrar passkey</button>
<p id="mensagem" role="status"></p>"""
                return _pagina("Administração", corpo, nome)
            corpo = """<h1>Administração</h1>
<button id="admin-entrar" class="principal">Entrar com passkey</button>
<p id="mensagem" role="status"></p>"""
            return _pagina("Administração", corpo, nome)

        est = await anyio.to_thread.run_sync(self._estado_admin)
        passkeys = "".join(
            f"<li>{html.escape(p['name'])} (desde {p['created_at']:%d/%m/%Y})</li>"
            for p in est["passkeys"]
        )
        alertas = "".join(f"<li>{html.escape(a)}</li>" for a in est["alertas"]) or "<li>nenhum</li>"
        leituras = "".join(
            f"<tr><td>{r.at:%d/%m %H:%M}</td><td>{html.escape(r.tool)}</td><td>{r.rows}</td>"
            f"<td>{html.escape(r.status)}</td></tr>"
            for r in est["leituras"]
        )
        ultima = est["ultima_coleta"]
        env = os.environ if self.ambiente is None else self.ambiente
        tem_google = bool(env.get("GOOGLE_CLIENT_ID", "").strip())
        corpo = f"""<h1>Administração</h1>
<h2>Conector</h2>
<p>Endereço para colar no Claude ou no ChatGPT:</p>
<p><code>{html.escape(self.config.url_mcp)}</code></p>
<h2>Google</h2>
<p>Estado: <strong>{html.escape(str(est["google"]))}</strong>.
Última coleta com sucesso: {html.escape(f"{ultima:%d/%m/%Y %H:%M} UTC" if ultima else "nenhuma")}.</p>
<p>Alertas abertos:</p><ul>{alertas}</ul>
{'<button id="google-iniciar">Conectar ou reconectar o Google</button>' if tem_google else "<p>Faltam GOOGLE_CLIENT_ID e GOOGLE_CLIENT_SECRET no servidor.</p>"}
<div id="google-passos" hidden>
<p>1. Abra <a id="google-link" target="_blank" rel="noopener noreferrer">o login do Google</a> e
entre com a conta dona dos dados. 2. No fim, o navegador mostra erro em 127.0.0.1 (é esperado).
3. Copie o endereço inteiro dessa página de erro e cole aqui:</p>
<label>Endereço <input id="google-url" autocomplete="off"></label>
<button id="google-concluir" class="principal">Concluir</button>
</div>
<h2>Passkeys</h2><ul>{passkeys}</ul>
<label>Nome da nova passkey <input id="nome-passkey" value="Outro aparelho"></label>
<button id="cadastrar-outra">Cadastrar outra passkey</button>
<h2>Últimas leituras pelo MCP</h2>
<table><tr><th>Quando (UTC)</th><th>Ferramenta</th><th>Linhas</th><th>Status</th></tr>{leituras}</table>
<p><button id="admin-sair">Sair</button></p>
<p id="mensagem" role="status"></p>"""
        return _pagina("Administração", corpo, nome)

    async def cadastro_opcoes(self, request: Request) -> Response:
        dados = await self._json(request)
        if dados is None:
            return self._erro("Pedido recusado.", 403)
        sessao = await anyio.to_thread.run_sync(self._sessao, request)

        def criar() -> tuple[str, str] | None:
            with self.engine.begin() as con:
                if not sessao:
                    if self.passkeys.existe_alguma(con):
                        return None
                    if not self.passkeys.codigo_confere(str(dados.get("codigo") or "")):
                        return None
                return self.passkeys.opcoes_cadastro(con)

        r = await anyio.to_thread.run_sync(criar)
        if r is None:
            return self._erro("Código errado, ou já existe passkey (entre com ela).", 401)
        return JSONResponse({"desafio": r[0], "opcoes": json.loads(r[1])})

    async def cadastro_concluir(self, request: Request) -> Response:
        dados = await self._json(request)
        if dados is None:
            return self._erro("Pedido recusado.", 403)

        def cadastrar() -> str | None:
            with self.engine.begin() as con:
                ok = self.passkeys.cadastrar(
                    con,
                    str(dados.get("desafio", "")),
                    dados.get("credencial") or {},
                    str(dados.get("nome", "")),
                )
                return self.passkeys.abrir_sessao(con) if ok else None

        token = await anyio.to_thread.run_sync(cadastrar)
        if token is None:
            return self._erro("A passkey não foi cadastrada. Tente de novo.", 400)
        log.info("passkey cadastrada")
        return self._com_cookie(JSONResponse({"ok": True}), token)

    async def admin_opcoes(self, request: Request) -> Response:
        if await self._json(request) is None:
            return self._erro("Pedido recusado.", 403)

        def criar() -> tuple[str, str]:
            with self.engine.begin() as con:
                return self.passkeys.opcoes_login(con, "admin", None)

        ident, opcoes = await anyio.to_thread.run_sync(criar)
        return JSONResponse({"desafio": ident, "opcoes": json.loads(opcoes)})

    async def admin_verificar(self, request: Request) -> Response:
        dados = await self._json(request)
        if dados is None:
            return self._erro("Pedido recusado.", 403)

        def verificar() -> str | None:
            with self.engine.begin() as con:
                ok, _ = self.passkeys.verificar(
                    con, str(dados.get("desafio", "")), dados.get("credencial") or {}, "admin"
                )
                return self.passkeys.abrir_sessao(con) if ok else None

        token = await anyio.to_thread.run_sync(verificar)
        if token is None:
            return self._erro("A passkey não foi aceita. Tente de novo.", 401)
        return self._com_cookie(JSONResponse({"ok": True}), token)

    async def _sair(self, request: Request, dados: dict[str, Any]) -> Response:
        def fechar() -> None:
            with self.engine.begin() as con:
                self.passkeys.fechar_sessao(con, request.cookies.get(self.cookie))

        await anyio.to_thread.run_sync(fechar)
        resposta = JSONResponse({"ok": True})
        resposta.delete_cookie(self.cookie, path="/")
        return resposta

    def _cliente_google(self) -> gh.ClienteOAuth:
        return gh.ClienteOAuth.do_ambiente(self.ambiente)

    async def _google_iniciar(self, request: Request, dados: dict[str, Any]) -> Response:
        try:
            cliente = self._cliente_google()
        except gh.ErroGoogle as erro:
            return self._erro(str(erro))
        pedido = gh.montar_pedido_login(cliente, gh.SCOPES_SERVIDOR)
        agora = datetime.now(UTC)

        def gravar() -> None:
            with self.engine.begin() as con:
                con.execute(
                    sa.delete(e.google_login_requests).where(
                        e.google_login_requests.c.expires_at < agora
                    )
                )
                con.execute(
                    sa.insert(e.google_login_requests).values(
                        state_hash=hash_segredo(pedido.state),
                        code_verifier=pedido.code_verifier,
                        expires_at=agora + GOOGLE_TTL,
                    )
                )

        await anyio.to_thread.run_sync(gravar)
        return JSONResponse({"url": pedido.url})

    async def _google_concluir(self, request: Request, dados: dict[str, Any]) -> Response:
        url = str(dados.get("url", ""))
        state = (parse_qs(urlsplit(url.strip()).query).get("state") or [""])[0]
        agora = datetime.now(UTC)

        def concluir() -> str:
            with self.engine.begin() as con:
                linha = con.execute(
                    sa.delete(e.google_login_requests)
                    .where(
                        e.google_login_requests.c.state_hash == hash_segredo(state),
                        e.google_login_requests.c.expires_at > agora,
                    )
                    .returning(e.google_login_requests.c.code_verifier)
                ).first()
            if linha is None:
                raise gh.ErroGoogle("Este login do Google expirou. Comece de novo.")
            cliente = self._cliente_google()
            codigo = gh.extrair_codigo(url, state)
            trocar = self.trocar_codigo_google or _trocar_codigo_http
            token = trocar(cliente, codigo, linha.code_verifier)
            mestra = cripto.chave_mestra(self.ambiente)
            with self.engine.begin() as con:
                repo.salvar_credencial(
                    con, str(token["refresh_token"]), str(token.get("scope", "")), mestra, agora
                )
                repo.resolver_alerta(con, ALERTA_DESCONECTADO, agora)
            faltando = gh.escopos_faltando(token, gh.SCOPES_SERVIDOR)
            mensagem = "Google conectado. A coleta começa no próximo ciclo."
            if token.get("refresh_token_expires_in"):
                dias = int(token["refresh_token_expires_in"]) // 86_400
                mensagem += (
                    f" Atenção: o Google disse que este login vale só {dias} dia(s), porque o "
                    "app está em modo Teste (veja a ADR 0003)."
                )
            if gh.SCOPE_NUTRICAO_ESCRITA in faltando:
                faltando.remove(gh.SCOPE_NUTRICAO_ESCRITA)
                mensagem += (
                    " A permissão de gravar alimentação não foi marcada: a coleta segue, mas "
                    "registrar_refeicao vai recusar até você conectar de novo e marcar essa."
                )
            if faltando:
                mensagem += f" Faltaram {len(faltando)} permissões; os tipos delas vão falhar."
            return mensagem

        try:
            mensagem = await anyio.to_thread.run_sync(concluir)
        except (gh.ErroGoogle, KeyError) as erro:
            return self._erro(
                str(erro)
                if isinstance(erro, gh.ErroGoogle)
                else "Resposta do Google sem refresh token."
            )
        except Exception as erro:
            log.warning("falha ao conectar o Google: %s", type(erro).__name__)
            return self._erro("Não deu para falar com o Google agora. Tente de novo.", 502)
        log.info("Google conectado pela administração")
        return JSONResponse({"ok": True, "mensagem": mensagem})

    # ------------------------------------------------------------------ páginas públicas

    async def inicio(self, request: Request) -> Response:
        corpo = f"""<h1>{html.escape(self.config.nome)}</h1>
<p>Servidor pessoal que deixa o Claude ou o ChatGPT consultarem dados de saúde de uma
pessoa, e registrar as refeições dela, com o consentimento dela.</p>
<p><a href="/admin">Administração</a></p>"""
        return _pagina("Início", corpo, self.config.nome)

    async def sobre(self, request: Request) -> Response:
        corpo = f"""<h1>Sobre</h1>
<p>{html.escape(self.config.nome)} é uma instalação pessoal do projeto app-saude-mcp, de
código aberto. Cada instalação pertence a uma única pessoa, que é dona dos dados e a única
que consegue autorizar o acesso, com a passkey dela.</p>
<p>O servidor lê os dados de saúde dessa pessoa na Google Health API (com o consentimento
dela no Google), guarda uma cópia no banco desta instalação e oferece ferramentas de
leitura para assistentes como o Claude e o ChatGPT. Se a pessoa autorizar, também grava no
Google Health as refeições que ela pedir para registrar.</p>"""
        return _pagina("Sobre", corpo, self.config.nome)

    async def privacidade(self, request: Request) -> Response:
        corpo = """<h1>Política de privacidade</h1>
<p><strong>Quem usa:</strong> só a pessoa dona desta instalação. Não há outros usuários,
anúncios, venda ou compartilhamento de dados com terceiros.</p>
<p><strong>O que é lido do Google:</strong> os tipos de dado de saúde que a pessoa autorizou
na tela de consentimento do Google (atividade, sono, frequência cardíaca, medidas). O uso é
só exibir e resumir esses dados para a própria pessoa.</p>
<p><strong>O que é gravado no Google:</strong> só se a pessoa autorizar a permissão de
nutrição, as refeições que ela pedir ao assistente para registrar (nome, horário, calorias e
macronutrientes). O servidor só apaga ou substitui o que ele mesmo gravou.</p>
<p><strong>Onde fica:</strong> no banco de dados desta instalação. O token do Google fica
cifrado. Os registros de acesso guardam qual ferramenta foi usada e quantas linhas saíram,
sem os valores.</p>
<p><strong>Quem acessa:</strong> o assistente que a pessoa conectar (Claude ou ChatGPT),
depois do login com a passkey dela: para leitura e, se ela autorizar nesse login, para
registrar refeições. O que o assistente lê passa a fazer
parte da conversa nele, sob a política desse serviço.</p>
<p><strong>Como apagar:</strong> a pessoa pode revogar o acesso em
myaccount.google.com/permissions, desconectar o assistente e apagar o banco desta
instalação a qualquer momento.</p>
<p>O uso de informações recebidas das APIs do Google segue a Política de Dados do Usuário
dos Serviços de API do Google, incluindo os requisitos de Uso Limitado.</p>
<p lang="en">The use of information received from Google APIs will adhere to the
<a href="https://developers.google.com/terms/api-services-user-data-policy">Google API Services
User Data Policy</a>, including the Limited Use requirements.</p>"""
        return _pagina("Privacidade", corpo, self.config.nome)

    async def healthz(self, request: Request) -> Response:
        return PlainTextResponse("ok")

    async def readyz(self, request: Request) -> Response:
        def checar() -> bool:
            try:
                with self.engine.connect() as con:
                    con.execute(sa.text("SELECT 1"))
                return True
            except sa.exc.SQLAlchemyError:
                return False

        ok = await anyio.to_thread.run_sync(checar)
        return PlainTextResponse(
            "ok" if ok else "banco indisponível", status_code=200 if ok else 503
        )

    # ------------------------------------------------------------------ rotas

    def rotas(self) -> list[Route]:
        return [
            Route("/", self.inicio),
            Route("/about", self.sobre),
            Route("/privacy", self.privacidade),
            Route("/healthz", self.healthz),
            Route("/readyz", self.readyz),
            Route("/entrar", self.entrar),
            Route("/entrar/opcoes", self.entrar_opcoes, methods=["POST"]),
            Route("/entrar/verificar", self.entrar_verificar, methods=["POST"]),
            Route("/entrar/cancelar", self.entrar_cancelar, methods=["POST"]),
            Route("/admin", self.admin),
            Route("/admin/cadastro/opcoes", self.cadastro_opcoes, methods=["POST"]),
            Route("/admin/cadastro/concluir", self.cadastro_concluir, methods=["POST"]),
            Route("/admin/entrar/opcoes", self.admin_opcoes, methods=["POST"]),
            Route("/admin/entrar/verificar", self.admin_verificar, methods=["POST"]),
            Route("/admin/sair", self._protegido(self._sair), methods=["POST"]),
            Route("/admin/google/iniciar", self._protegido(self._google_iniciar), methods=["POST"]),
            Route(
                "/admin/google/concluir", self._protegido(self._google_concluir), methods=["POST"]
            ),
        ]


def _trocar_codigo_http(cliente: gh.ClienteOAuth, codigo: str, verifier: str) -> dict[str, Any]:
    with httpx.Client(timeout=30) as http:
        return gh.trocar_codigo(http, cliente, codigo, verifier)
