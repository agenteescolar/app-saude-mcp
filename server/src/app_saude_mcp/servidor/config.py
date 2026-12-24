"""Configuração do servidor HTTP, só por variáveis de ambiente.

Nada aqui aponta para uma pessoa: cada instalação (a do Igor, a de outra pessoa da casa)
tem as próprias variáveis, o próprio banco e a própria passkey.

- ``URL_PUBLICA``: endereço HTTPS do servidor, sem barra no fim. No Railway, se faltar,
  vem de ``RAILWAY_PUBLIC_DOMAIN``, que o Railway preenche sozinho.
- ``CODIGO_CADASTRO_PASSKEY``: código para cadastrar a primeira passkey. Só vale enquanto
  não houver nenhuma; depois pode ser apagado.
- ``OAUTH_REDIRECTS_PERMITIDOS``: lista separada por vírgula. ``*`` no fim aceita qualquer
  final de caminho; ``http://localhost/...`` e ``http://127.0.0.1/...`` aceitam qualquer porta.
- ``OAUTH_CIMD_HOSTS``: hosts cujos documentos de metadados de cliente (CIMD) o servidor
  aceita buscar.
- ``NOME_INSTALACAO``: nome mostrado nas páginas (padrão "Saúde").
- ``COLETA_AUTOMATICA``: ``0`` desliga o coletor dentro do servidor (padrão: ligado se
  houver ``GOOGLE_CLIENT_ID``). ``COLETA_INTERVALO_MIN``: padrão 30.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from ..config import ErroConfiguracao
from ..fase0 import FUSO_PADRAO

ESCOPO_LEITURA = "health:read"
#: Gravar e apagar refeições no Google Health (ADR 0007). Separado da leitura: um token só
#: com ``health:read`` continua sem poder mudar nada.
ESCOPO_ESCRITA_NUTRICAO = "nutrition:write"
ESCOPO_OFFLINE = "offline_access"
ESCOPOS = (ESCOPO_LEITURA, ESCOPO_ESCRITA_NUTRICAO, ESCOPO_OFFLINE)
#: O que o servidor anuncia como escopos do recurso MCP (401 e metadados do recurso).
ESCOPOS_RECURSO = (ESCOPO_LEITURA, ESCOPO_ESCRITA_NUTRICAO)

REDIRECTS_PADRAO = (
    # Claude na web, no app e no celular.
    "https://claude.ai/api/mcp/auth_callback",
    # Claude Code (porta efêmera; a porta não entra na comparação).
    "http://localhost/callback",
    "http://127.0.0.1/callback",
    # MCP Inspector (fluxo normal e o guiado de depuração).
    "http://localhost/oauth/callback",
    "http://localhost/oauth/callback/debug",
    "http://127.0.0.1/oauth/callback",
    "http://127.0.0.1/oauth/callback/debug",
    # ChatGPT, conector personalizado (docs da OpenAI, consultadas em 16/12/2026).
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
)
CIMD_HOSTS_PADRAO = ("claude.ai", "chatgpt.com")
_LOOPBACK = ("localhost", "127.0.0.1", "[::1]")


@dataclass(frozen=True)
class ConfigServidor:
    url_publica: str
    redirects: tuple[str, ...] = REDIRECTS_PADRAO
    cimd_hosts: tuple[str, ...] = CIMD_HOSTS_PADRAO
    codigo_cadastro: str | None = None
    nome: str = "Saúde"
    fuso: str = FUSO_PADRAO
    coleta_automatica: bool = False
    coleta_intervalo_min: int = 30
    #: Validade do access token, em segundos (spec: 1 hora).
    access_ttl_s: int = 3600
    #: Validade do refresh token, em segundos (90 dias, renovada a cada uso).
    refresh_ttl_s: int = 90 * 86400

    @property
    def host(self) -> str:
        return urlsplit(self.url_publica).netloc

    @property
    def rp_id(self) -> str:
        """Identificador da passkey: o nome do host, sem porta."""
        return urlsplit(self.url_publica).hostname or ""

    @property
    def url_mcp(self) -> str:
        return self.url_publica + "/mcp"

    @property
    def url_metadados_recurso(self) -> str:
        return self.url_publica + "/.well-known/oauth-protected-resource/mcp"

    @classmethod
    def do_ambiente(cls, env: Mapping[str, str] | None = None) -> ConfigServidor:
        env = os.environ if env is None else env
        url = env.get("URL_PUBLICA", "").strip().rstrip("/")
        if not url and env.get("RAILWAY_PUBLIC_DOMAIN", "").strip():
            url = "https://" + env["RAILWAY_PUBLIC_DOMAIN"].strip().rstrip("/")
        if not url:
            raise ErroConfiguracao(
                "Falta URL_PUBLICA (por exemplo https://saude.exemplo.com). No Railway, gere um "
                "domínio público para o serviço e ele preenche RAILWAY_PUBLIC_DOMAIN sozinho."
            )
        validar_url_publica(url)
        codigo = env.get("CODIGO_CADASTRO_PASSKEY", "").strip() or None
        if codigo is not None and len(codigo) < 16:
            raise ErroConfiguracao(
                "CODIGO_CADASTRO_PASSKEY precisa ter pelo menos 16 caracteres. Gere um com "
                "`uv run servidor gerar-codigo`."
            )
        try:
            intervalo = int(env.get("COLETA_INTERVALO_MIN", "30"))
        except ValueError as e:
            raise ErroConfiguracao("COLETA_INTERVALO_MIN precisa ser um número de minutos.") from e
        automatica = env.get("COLETA_AUTOMATICA", "").strip()
        return cls(
            url_publica=url,
            redirects=_lista(env.get("OAUTH_REDIRECTS_PERMITIDOS")) or REDIRECTS_PADRAO,
            cimd_hosts=_lista(env.get("OAUTH_CIMD_HOSTS")) or CIMD_HOSTS_PADRAO,
            codigo_cadastro=codigo,
            nome=env.get("NOME_INSTALACAO", "").strip() or "Saúde",
            fuso=env.get("FUSO", FUSO_PADRAO),
            coleta_automatica=(
                automatica != "0" if automatica else bool(env.get("GOOGLE_CLIENT_ID", "").strip())
            ),
            coleta_intervalo_min=max(5, intervalo),
        )


def validar_url_publica(url: str) -> None:
    partes = urlsplit(url)
    local = partes.hostname in ("localhost", "127.0.0.1")
    if partes.scheme != "https" and not (partes.scheme == "http" and local):
        raise ErroConfiguracao("URL_PUBLICA precisa ser https:// (http só para localhost).")
    if partes.path not in ("", "/") or partes.query or partes.fragment:
        raise ErroConfiguracao(
            "URL_PUBLICA é só o endereço do site, sem caminho, como https://x.com"
        )


def redirect_permitido(uri: str, permitidos: tuple[str, ...]) -> bool:
    """Compara com a lista. Loopback ignora a porta; ``*`` no fim aceita um sufixo simples."""
    alvo = urlsplit(uri)
    if alvo.fragment or alvo.username or alvo.password:
        return False
    for padrao in permitidos:
        p = urlsplit(padrao.rstrip("*"))
        if p.scheme != alvo.scheme or (p.hostname or "") != (alvo.hostname or ""):
            continue
        if (p.hostname or "") in _LOOPBACK or f"[{p.hostname}]" in _LOOPBACK:
            if alvo.scheme == "http" and alvo.path == p.path and not alvo.query:
                return True
            continue
        if p.port != alvo.port:
            continue
        if padrao.endswith("*"):
            resto = alvo.path[len(p.path) :]
            if alvo.path.startswith(p.path) and re.fullmatch(r"[A-Za-z0-9_\-]{1,128}", resto):
                return not alvo.query
            continue
        if alvo.path == p.path and alvo.query == p.query:
            return True
    return False


def _lista(valor: str | None) -> tuple[str, ...]:
    if not valor:
        return ()
    return tuple(p.strip() for p in valor.split(",") if p.strip())
