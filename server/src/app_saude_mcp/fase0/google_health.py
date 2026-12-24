"""Rota A da fase 0: ler a Google Health API (v4) e medir o que chega.

Endpoints, tipos e escopos foram tirados do documento de descoberta
``https://health.googleapis.com/$discovery/rest?version=v4`` (revisão 20261215) e da
página de tipos de dados ``https://developers.google.com/health/data-types``.
A API ainda está evoluindo; se um tipo mudar de nome, a chamada volta com erro e o
relatório registra o erro naquele tipo sem parar os outros.
"""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import os
import secrets
import statistics
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlencode, urlparse
from zoneinfo import ZoneInfo

import httpx

from . import FUSO_PADRAO

API_BASE = "https://health.googleapis.com/v4"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 (é uma URL, não um segredo)

_SCOPE_PREFIX = "https://www.googleapis.com/auth/googlehealth."
SCOPE_ATIVIDADE = _SCOPE_PREFIX + "activity_and_fitness.readonly"
SCOPE_METRICAS = _SCOPE_PREFIX + "health_metrics_and_measurements.readonly"
SCOPE_SONO = _SCOPE_PREFIX + "sleep.readonly"

#: Só leitura e só o que a fase 0 usa.
SCOPES: tuple[str, ...] = (SCOPE_ATIVIDADE, SCOPE_METRICAS, SCOPE_SONO)

#: Gravar registros de alimentação (``nutrition-log``). Pela descoberta v4 (revisão
#: 20261217), é este escopo que libera create, get, list e batchDelete de nutrição; ele só
#: mexe no que este app gravou. Fica fora de ``SCOPES``: a fase 0 e o coletor só leem.
SCOPE_NUTRICAO_ESCRITA = _SCOPE_PREFIX + "nutrition.writeonly"

#: O que o login pela administração do servidor pede (ADR 0007).
SCOPES_SERVIDOR: tuple[str, ...] = (*SCOPES, SCOPE_NUTRICAO_ESCRITA)

#: Um cliente OAuth do tipo "App para computador" aceita qualquer porta de loopback.
#: O navegador do celular não vai abrir esse endereço, e não precisa: o código fica na
#: barra de endereço e o usuário cola a URL inteira no terminal.
REDIRECT_URI_PADRAO = "http://127.0.0.1:8765/"

ARQUIVO_TOKEN_PADRAO = Path.home() / ".config" / "app-saude-mcp" / "google-token.json"

Forma = Literal["intervalo", "amostra", "diario", "sessao", "sono", "so_rollup"]


@dataclass(frozen=True)
class TipoDado:
    """Um tipo de dado da Google Health API e como consultá-lo."""

    id: str
    nome: str
    forma: Forma
    escopo: str

    @property
    def campo(self) -> str:
        """Nome do campo no JSON do DataPoint (kebab-case vira camelCase)."""
        primeira, *resto = self.id.split("-")
        return primeira + "".join(p[:1].upper() + p[1:] for p in resto)

    @property
    def campo_filtro(self) -> str:
        """Prefixo usado na expressão de filtro (AIP-160), em snake_case."""
        return self.id.replace("-", "_")


#: Tipos que a spec quer medir. Ordem fixa para o relatório.
CATALOGO: tuple[TipoDado, ...] = (
    TipoDado("steps", "Passos", "intervalo", SCOPE_ATIVIDADE),
    TipoDado("distance", "Distância", "intervalo", SCOPE_ATIVIDADE),
    TipoDado("active-energy-burned", "Calorias ativas", "intervalo", SCOPE_ATIVIDADE),
    TipoDado("total-calories", "Calorias totais", "so_rollup", SCOPE_ATIVIDADE),
    TipoDado("floors", "Andares", "so_rollup", SCOPE_ATIVIDADE),
    TipoDado("heart-rate", "Frequência cardíaca", "amostra", SCOPE_METRICAS),
    TipoDado("daily-resting-heart-rate", "FC de repouso (diária)", "diario", SCOPE_METRICAS),
    TipoDado("heart-rate-variability", "HRV (amostras)", "amostra", SCOPE_METRICAS),
    TipoDado("daily-heart-rate-variability", "HRV (diária)", "diario", SCOPE_METRICAS),
    TipoDado("oxygen-saturation", "SpO2 (amostras)", "amostra", SCOPE_METRICAS),
    TipoDado("daily-oxygen-saturation", "SpO2 (diária)", "diario", SCOPE_METRICAS),
    TipoDado(
        "daily-respiratory-rate", "Frequência respiratória (diária)", "diario", SCOPE_METRICAS
    ),
    TipoDado(
        "respiratory-rate-sleep-summary",
        "Frequência respiratória no sono",
        "amostra",
        SCOPE_METRICAS,
    ),
    TipoDado("weight", "Peso", "amostra", SCOPE_METRICAS),
    TipoDado("body-fat", "Gordura corporal", "amostra", SCOPE_METRICAS),
    TipoDado("vo2-max", "VO2 máx. (amostras)", "amostra", SCOPE_ATIVIDADE),
    TipoDado("daily-vo2-max", "VO2 máx. (diário)", "diario", SCOPE_ATIVIDADE),
    TipoDado("exercise", "Exercícios", "sessao", SCOPE_ATIVIDADE),
    TipoDado("sleep", "Sono", "sono", SCOPE_SONO),
)

#: Limites de página documentados na descoberta (exercise e sleep vão até 25).
_PAGE_SIZE = {"sessao": 25, "sono": 25}
_PAGE_SIZE_PADRAO = 10000
_MAX_PAGINAS = 200
#: dailyRollUp de total-calories (e heart-rate) aceita no máximo 14 dias por chamada.
_ROLLUP_MAX_DIAS = 14


class ErroGoogle(Exception):
    """Falha da API com uma mensagem que diz o que fazer."""


class LoginNecessario(ErroGoogle):
    """O refresh token não existe, venceu ou foi revogado."""


# --------------------------------------------------------------------------- OAuth


@dataclass(frozen=True)
class ClienteOAuth:
    client_id: str
    client_secret: str
    redirect_uri: str = REDIRECT_URI_PADRAO

    @classmethod
    def do_ambiente(cls, env: Mapping[str, str] | None = None) -> ClienteOAuth:
        env = os.environ if env is None else env
        client_id = env.get("GOOGLE_CLIENT_ID", "").strip()
        client_secret = env.get("GOOGLE_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            raise ErroGoogle(
                "Faltam GOOGLE_CLIENT_ID e GOOGLE_CLIENT_SECRET. No Codespaces, cadastre os dois "
                "em github.com/settings/codespaces (Secrets) para este repositório e recrie o "
                "codespace. Veja o README, passo 3."
            )
        return cls(client_id, client_secret, env.get("GOOGLE_REDIRECT_URI", REDIRECT_URI_PADRAO))


@dataclass(frozen=True)
class PedidoLogin:
    url: str
    state: str
    code_verifier: str


def montar_pedido_login(cliente: ClienteOAuth, scopes: tuple[str, ...] = SCOPES) -> PedidoLogin:
    """URL de consentimento com PKCE (S256), access_type=offline e prompt=consent."""
    verifier = secrets.token_urlsafe(64)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    state = secrets.token_urlsafe(24)
    params = {
        "client_id": cliente.client_id,
        "redirect_uri": cliente.redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return PedidoLogin(f"{AUTH_URL}?{urlencode(params)}", state, verifier)


def extrair_codigo(url_colada: str, state_esperado: str) -> str:
    """Lê o ``code`` da URL de retorno que o usuário copiou da barra de endereço."""
    consulta = parse_qs(urlparse(url_colada.strip()).query)
    if "error" in consulta:
        raise ErroGoogle(
            f"O Google recusou o consentimento ({consulta['error'][0]}). "
            "Confira se sua conta está em 'Usuários de teste' na tela de consentimento."
        )
    if consulta.get("state", [""])[0] != state_esperado:
        raise ErroGoogle(
            "O parâmetro state não confere. Comece o login de novo e cole a URL desta tentativa."
        )
    codigo = consulta.get("code", [""])[0]
    if not codigo:
        raise ErroGoogle("A URL colada não tem o parâmetro code. Copie a URL inteira.")
    return codigo


def trocar_codigo(
    http: httpx.Client, cliente: ClienteOAuth, codigo: str, code_verifier: str
) -> dict[str, Any]:
    resposta = http.post(
        TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": codigo,
            "code_verifier": code_verifier,
            "client_id": cliente.client_id,
            "client_secret": cliente.client_secret,
            "redirect_uri": cliente.redirect_uri,
        },
    )
    corpo = _json(resposta)
    if resposta.status_code != 200:
        raise ErroGoogle(f"Troca do código falhou: {corpo.get('error', resposta.status_code)}.")
    if not corpo.get("refresh_token"):
        raise ErroGoogle(
            "O Google não devolveu refresh_token. Remova o acesso do app em "
            "myaccount.google.com/permissions e faça o login de novo."
        )
    return corpo


def escopos_faltando(token: Mapping[str, Any], pedidos: tuple[str, ...] = SCOPES) -> list[str]:
    concedidos = set(str(token.get("scope", "")).split())
    return [s for s in pedidos if s not in concedidos]


def salvar_token(token: Mapping[str, Any], arquivo: Path = ARQUIVO_TOKEN_PADRAO) -> None:
    """Guarda só o refresh token e os escopos, com permissão 600, fora do repositório."""
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    conteudo = {
        "refresh_token": token["refresh_token"],
        "scope": token.get("scope", ""),
        "obtido_em": datetime.now(UTC).isoformat(),
    }
    fd = os.open(arquivo, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(conteudo, f)


def carregar_refresh_token(
    arquivo: Path = ARQUIVO_TOKEN_PADRAO, env: Mapping[str, str] | None = None
) -> str:
    env = os.environ if env is None else env
    if env.get("GOOGLE_REFRESH_TOKEN"):
        return env["GOOGLE_REFRESH_TOKEN"]
    if not arquivo.exists():
        raise LoginNecessario("Ainda não há login. Rode: uv run fase0 google-login")
    return str(json.loads(arquivo.read_text())["refresh_token"])


# --------------------------------------------------------------------------- Cliente HTTP


class ClienteGoogleHealth:
    """Cliente mínimo: renova o access token, repete em 429/5xx e pagina."""

    def __init__(
        self,
        http: httpx.Client,
        cliente: ClienteOAuth,
        refresh_token: str,
        dormir: Callable[[float], None] = time.sleep,
        tentativas: int = 5,
    ) -> None:
        self._http = http
        self._cliente = cliente
        self._refresh_token = refresh_token
        self._dormir = dormir
        self._tentativas = tentativas
        self._access_token: str | None = None
        self._expira_em = 0.0

    def _renovar(self) -> None:
        resposta = self._http.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
                "client_id": self._cliente.client_id,
                "client_secret": self._cliente.client_secret,
            },
        )
        corpo = _json(resposta)
        if corpo.get("error") == "invalid_grant":
            raise LoginNecessario(
                "O Google não aceitou mais o refresh token (invalid_grant). Com o app OAuth em "
                "modo 'Testing' ele vence em 7 dias. Rode de novo: uv run fase0 google-login"
            )
        if resposta.status_code != 200 or "access_token" not in corpo:
            raise ErroGoogle(
                f"Não deu para renovar o acesso: {corpo.get('error', resposta.status_code)}."
            )
        self._access_token = str(corpo["access_token"])
        self._expira_em = time.monotonic() + float(corpo.get("expires_in", 3600)) - 60

    def _token(self) -> str:
        if self._access_token is None or time.monotonic() >= self._expira_em:
            self._renovar()
        assert self._access_token is not None  # noqa: S101 (para o mypy)
        return self._access_token

    def chamar(
        self,
        metodo: str,
        caminho: str,
        *,
        params: Mapping[str, str | int] | None = None,
        corpo: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        renovou = False
        for tentativa in range(self._tentativas):
            resposta = self._http.request(
                metodo,
                f"{API_BASE}/{caminho}",
                params=params,
                json=corpo,
                headers={"Authorization": f"Bearer {self._token()}"},
            )
            if resposta.status_code == 401 and not renovou:
                self._access_token = None
                renovou = True
                continue
            if resposta.status_code == 429 or resposta.status_code >= 500:
                espera = (
                    _retry_after(resposta) or min(2**tentativa, 60) + secrets.randbelow(1000) / 1000
                )
                self._dormir(espera)
                continue
            if resposta.status_code >= 400:
                erro = _json(resposta).get("error", {})
                msg = erro.get("message", "") if isinstance(erro, dict) else str(erro)
                status = erro.get("status", "") if isinstance(erro, dict) else ""
                raise ErroGoogle(f"HTTP {resposta.status_code} {status}: {msg}".strip())
            return _json(resposta)
        raise ErroGoogle(
            f"{caminho}: a API continuou falhando depois de {self._tentativas} tentativas."
        )

    def identidade(self) -> dict[str, Any]:
        """users.getIdentity: confirma que a conta está ligada ao Google Health."""
        return self.chamar("GET", "users/me/identity")

    def listar(self, tipo: TipoDado, filtro: str) -> Iterator[dict[str, Any]]:
        """users.dataTypes.dataPoints.list, até a última página."""
        token = ""
        for _ in range(_MAX_PAGINAS):
            params: dict[str, str | int] = {
                "filter": filtro,
                "pageSize": _PAGE_SIZE.get(tipo.forma, _PAGE_SIZE_PADRAO),
            }
            if token:
                params["pageToken"] = token
            pagina = self.chamar("GET", f"users/me/dataTypes/{tipo.id}/dataPoints", params=params)
            yield from pagina.get("dataPoints", [])
            token = str(pagina.get("nextPageToken", ""))
            if not token:
                return
        raise ErroGoogle(f"{tipo.id}: mais de {_MAX_PAGINAS} páginas; use uma janela menor.")

    def criar_ponto(self, tipo_id: str, ponto: Mapping[str, Any]) -> dict[str, Any]:
        """users.dataTypes.dataPoints.create: devolve a Operation (``done``, ``response``)."""
        return self.chamar("POST", f"users/me/dataTypes/{tipo_id}/dataPoints", corpo=ponto)

    def apagar_pontos(self, tipo_id: str, nomes: Sequence[str]) -> dict[str, Any]:
        """users.dataTypes.dataPoints.batchDelete pelos nomes dos pontos."""
        return self.chamar(
            "POST",
            f"users/me/dataTypes/{tipo_id}/dataPoints:batchDelete",
            corpo={"names": list(nomes)},
        )

    def listar_pagina(self, tipo_id: str, filtro: str, tamanho: int = 100) -> list[dict[str, Any]]:
        """Uma página de dataPoints.list, para conferências pequenas."""
        pagina = self.chamar(
            "GET",
            f"users/me/dataTypes/{tipo_id}/dataPoints",
            params={"filter": filtro, "pageSize": tamanho},
        )
        pontos = pagina.get("dataPoints", [])
        return [p for p in pontos if isinstance(p, dict)]

    def rollup_diario(self, tipo: TipoDado, inicio: date, fim: date) -> list[dict[str, Any]]:
        """users.dataTypes.dataPoints.dailyRollUp em blocos de até 14 dias, [inicio, fim)."""
        saida: list[dict[str, Any]] = []
        bloco = inicio
        while bloco < fim:
            ate = min(bloco + timedelta(days=_ROLLUP_MAX_DIAS), fim)
            token = ""
            while True:
                corpo: dict[str, Any] = {
                    "range": {
                        "start": {"date": _data_json(bloco)},
                        "end": {"date": _data_json(ate)},
                    },
                    "windowSizeDays": 1,
                    "pageSize": _ROLLUP_MAX_DIAS,
                }
                if token:
                    corpo["pageToken"] = token
                pagina = self.chamar(
                    "POST", f"users/me/dataTypes/{tipo.id}/dataPoints:dailyRollUp", corpo=corpo
                )
                saida.extend(pagina.get("rollupDataPoints", []))
                token = str(pagina.get("nextPageToken", ""))
                if not token:
                    break
            bloco = ate
        return saida


def _json(resposta: httpx.Response) -> dict[str, Any]:
    try:
        corpo = resposta.json()
    except ValueError:
        return {}
    return corpo if isinstance(corpo, dict) else {}


def _retry_after(resposta: httpx.Response) -> float | None:
    valor = resposta.headers.get("Retry-After", "")
    return float(valor) if valor.isdigit() else None


def _data_json(d: date) -> dict[str, int]:
    return {"year": d.year, "month": d.month, "day": d.day}


# --------------------------------------------------------------------------- Filtros e leitura


def montar_filtro(tipo: TipoDado, inicio: date, fim: date) -> str:
    """Filtro AIP-160 para a janela [inicio, fim) conforme a forma do tipo."""
    t0, t1 = f"{inicio.isoformat()}T00:00:00Z", f"{fim.isoformat()}T00:00:00Z"
    d0, d1 = inicio.isoformat(), fim.isoformat()
    c = tipo.campo_filtro
    match tipo.forma:
        case "intervalo":
            return f'{c}.interval.start_time >= "{t0}" AND {c}.interval.start_time < "{t1}"'
        case "amostra":
            return f'{c}.sample_time.physical_time >= "{t0}" AND {c}.sample_time.physical_time < "{t1}"'
        case "diario":
            return f'{c}.date >= "{d0}" AND {c}.date < "{d1}"'
        case "sessao":
            return f'{c}.interval.civil_start_time >= "{d0}" AND {c}.interval.civil_start_time < "{d1}"'
        case "sono":
            return f'{c}.interval.end_time >= "{t0}" AND {c}.interval.end_time < "{t1}"'
        case "so_rollup":
            raise ValueError(f"{tipo.id} só aceita rollup, não list")


def _ts(valor: object) -> datetime | None:
    if not isinstance(valor, str) or not valor:
        return None
    return datetime.fromisoformat(valor.replace("Z", "+00:00"))


def _data(valor: object) -> date | None:
    if isinstance(valor, dict) and valor.get("year"):
        return date(int(valor["year"]), int(valor.get("month") or 1), int(valor.get("day") or 1))
    return None


def tempos_do_ponto(
    tipo: TipoDado, ponto: Mapping[str, Any]
) -> tuple[datetime | None, datetime | None]:
    """(início, fim) de um DataPoint; para amostras os dois são o mesmo instante."""
    dados = ponto.get(tipo.campo, {})
    if not isinstance(dados, dict):
        return None, None
    if "interval" in dados:
        intervalo = dados["interval"]
        return _ts(intervalo.get("startTime")), _ts(intervalo.get("endTime"))
    if "sampleTime" in dados:
        t = _ts(dados["sampleTime"].get("physicalTime"))
        return t, t
    d = _data(dados.get("date"))
    if d is not None:
        inicio = datetime(d.year, d.month, d.day, tzinfo=UTC)
        return inicio, inicio + timedelta(days=1)
    return None, None


def descrever_fonte(ponto: Mapping[str, Any]) -> str:
    fonte = ponto.get("dataSource") or {}
    app = (fonte.get("application") or {}).get("packageName") or "-"
    aparelho = fonte.get("device") or {}
    nome_aparelho = " ".join(
        str(x) for x in (aparelho.get("manufacturer"), aparelho.get("displayName")) if x
    )
    partes = [str(fonte.get("platform") or "?"), app]
    if nome_aparelho:
        partes.append(nome_aparelho)
    return "/".join(partes)


def humanizar(segundos: float) -> str:
    if segundos <= 0:
        return "instantâneo"
    if segundos < 90:
        return f"{round(segundos)} s"
    if segundos < 90 * 60:
        return f"{round(segundos / 60)} min"
    if segundos < 36 * 3600:
        return f"{round(segundos / 3600, 1)} h"
    return f"{round(segundos / 86400, 1)} dias"


def granularidade(tipo: TipoDado, pontos: Sequence[Mapping[str, Any]]) -> str:
    if not pontos:
        return "-"
    if tipo.forma == "diario":
        return "1 valor por dia"
    if tipo.forma == "sono":
        com_estagios = sum(1 for p in pontos if (p.get("sleep") or {}).get("stages"))
        return f"por noite; {com_estagios} de {len(pontos)} com estágios"
    if tipo.forma == "sessao":
        return "por sessão"
    tempos = [tempos_do_ponto(tipo, p) for p in pontos]
    if tipo.forma == "intervalo":
        duracoes = [(f - i).total_seconds() for i, f in tempos if i and f]
        return f"intervalos de ~{humanizar(statistics.median(duracoes))}" if duracoes else "?"
    instantes = sorted(i for i, _ in tempos if i)
    if len(instantes) < 2:
        return "1 amostra"
    gaps = [(b - a).total_seconds() for a, b in itertools.pairwise(instantes)]
    return f"amostra a cada ~{humanizar(statistics.median(gaps))}"


# --------------------------------------------------------------------------- Relatório


@dataclass
class LinhaTipo:
    id: str
    nome: str
    chega: bool = False
    pontos: int = 0
    granularidade: str = "-"
    fontes: dict[str, int] = field(default_factory=dict)
    primeiro: str | None = None
    ultimo: str | None = None
    atraso: str | None = None
    erro: str | None = None


@dataclass
class RelatorioRotaA:
    gerado_em: str
    inicio: str
    fim: str
    conta_ligada: bool
    tipos: list[LinhaTipo]
    passos_por_dia: dict[str, int]
    sono_minutos_por_dia: dict[str, int]
    avisos: list[str] = field(default_factory=list)


def _linha_de_pontos(tipo: TipoDado, pontos: list[dict[str, Any]], agora: datetime) -> LinhaTipo:
    linha = LinhaTipo(tipo.id, tipo.nome, chega=bool(pontos), pontos=len(pontos))
    linha.granularidade = granularidade(tipo, pontos)
    linha.fontes = dict(Counter(descrever_fonte(p) for p in pontos).most_common())
    inicios = [i for i, _ in (tempos_do_ponto(tipo, p) for p in pontos) if i]
    fins = [f for _, f in (tempos_do_ponto(tipo, p) for p in pontos) if f]
    if inicios:
        linha.primeiro = min(inicios).isoformat()
    if fins:
        ultimo = max(fins)
        linha.ultimo = ultimo.isoformat()
        linha.atraso = humanizar(max((agora - ultimo).total_seconds(), 0))
    return linha


#: Estágios que contam como tempo dormindo (os mesmos que a API soma em minutesAsleep).
ESTAGIOS_DORMINDO = frozenset({"LIGHT", "DEEP", "REM", "ASLEEP"})

#: De onde saíram os minutos de uma noite, na ordem em que são tentados.
OrigemSono = Literal["resumo", "resumo por estágio", "estágios", "intervalo"]


def _offset(valor: object) -> timedelta | None:
    """Duração no formato JSON do protobuf (``"-10800s"``)."""
    if not isinstance(valor, str) or not valor.endswith("s"):
        return None
    try:
        return timedelta(seconds=float(valor[:-1]))
    except ValueError:
        return None


def _int(valor: object) -> int | None:
    """int64 chega como string no JSON; aceita também número."""
    if isinstance(valor, bool):
        return None
    if isinstance(valor, int | float):
        return int(valor)
    if isinstance(valor, str) and valor.strip().lstrip("-").isdigit():
        return int(valor)
    return None


def dia_do_fim(intervalo: Mapping[str, Any], fuso: str = FUSO_PADRAO) -> date | None:
    """Dia civil em que um SessionTimeInterval termina.

    Ordem: ``civilEndTime.date`` (só leitura, pode faltar), depois ``endTime`` com
    ``endUtcOffset``, depois ``endTime`` convertido para o fuso padrão.
    """
    civil = _data((intervalo.get("civilEndTime") or {}).get("date"))
    if civil is not None:
        return civil
    fim = _ts(intervalo.get("endTime"))
    if fim is None:
        return None
    offset = _offset(intervalo.get("endUtcOffset"))
    if offset is not None:
        return (fim + offset).date()
    return fim.astimezone(ZoneInfo(fuso)).date()


def minutos_dormindo(sono: Mapping[str, Any]) -> tuple[int, OrigemSono] | None:
    """Minutos dormindo de uma noite e de onde saíram.

    ``summary`` é só leitura e a API pode não mandar (por exemplo, sono vindo do Health
    Connect que ainda não foi processado). Por isso: ``summary.minutesAsleep``, depois a
    soma dos estágios dormindo em ``summary.stagesSummary``, depois a soma da duração dos
    estágios dormindo em ``stages``, e por fim a duração do intervalo quando não há estágios.
    """
    resumo = sono.get("summary") or {}
    minutos = _int(resumo.get("minutesAsleep"))
    if minutos is not None:
        return minutos, "resumo"
    por_estagio = [
        e for e in resumo.get("stagesSummary") or [] if isinstance(e, dict) and e.get("type")
    ]
    if por_estagio:
        soma = sum(
            _int(e.get("minutes")) or 0 for e in por_estagio if e["type"] in ESTAGIOS_DORMINDO
        )
        return soma, "resumo por estágio"
    estagios = [e for e in sono.get("stages") or [] if isinstance(e, dict)]
    duracoes: list[float] = []
    for e in estagios:
        inicio, fim = _ts(e.get("startTime")), _ts(e.get("endTime"))
        if inicio is None or fim is None or not e.get("type"):
            duracoes = []
            break
        if e["type"] in ESTAGIOS_DORMINDO:
            duracoes.append((fim - inicio).total_seconds())
        else:
            duracoes.append(0.0)
    if duracoes:
        return round(sum(duracoes) / 60), "estágios"
    intervalo = sono.get("interval") or {}
    inicio, fim = _ts(intervalo.get("startTime")), _ts(intervalo.get("endTime"))
    if inicio is not None and fim is not None and not estagios:
        return round((fim - inicio).total_seconds() / 60), "intervalo"
    return None


def contar_sono(
    pontos: Sequence[Mapping[str, Any]], fuso: str = FUSO_PADRAO
) -> tuple[dict[str, int], Counter[str]]:
    """Minutos dormindo por dia civil de término e quantas noites saíram de cada origem.

    Regra da spec: o sono conta no dia em que termina. Noites sem dia ou sem minutos
    entram no contador como ``"sem dados"``.
    """
    total: dict[str, int] = defaultdict(int)
    origens: Counter[str] = Counter()
    for p in pontos:
        sono = p.get("sleep") or {}
        fim = dia_do_fim(sono.get("interval") or {}, fuso)
        minutos = minutos_dormindo(sono)
        if fim is None or minutos is None:
            origens["sem dados"] += 1
            continue
        total[fim.isoformat()] += minutos[0]
        origens[minutos[1]] += 1
    return dict(sorted(total.items())), origens


def sono_por_dia(pontos: Sequence[Mapping[str, Any]], fuso: str = FUSO_PADRAO) -> dict[str, int]:
    """Minutos dormindo por dia civil de término (regra da spec: o sono conta no dia em que termina)."""
    return contar_sono(pontos, fuso)[0]


def aviso_sono(origens: Mapping[str, int]) -> str | None:
    """Aviso para o relatório quando alguma noite não veio com ``summary.minutesAsleep``."""
    outras = {k: v for k, v in origens.items() if k != "resumo" and v}
    if not outras:
        return None
    partes = ", ".join(
        f"{v} por {k}" if k != "sem dados" else f"{v} sem dados" for k, v in outras.items()
    )
    return (
        f"Sono: {sum(outras.values())} noite(s) sem summary.minutesAsleep ({partes}). "
        "Os minutos dessas noites são calculados aqui e podem diferir do Samsung Health."
    )


def estrutura(valor: object, prefixo: str = "") -> list[str]:
    """Só os nomes dos campos e o tipo de cada folha, sem nenhum valor.

    Listas viram ``campo[]`` com a união dos campos dos itens, sem dizer quantos são.
    """
    if isinstance(valor, dict):
        if not valor:
            return [f"{prefixo}: objeto vazio"]
        linhas: list[str] = []
        for chave in sorted(valor):
            linhas += estrutura(valor[chave], f"{prefixo}.{chave}" if prefixo else str(chave))
        return linhas
    if isinstance(valor, list):
        itens = [v for v in valor if isinstance(v, dict)]
        if not itens:
            return [f"{prefixo}[]: lista" + (" vazia" if not valor else "")]
        unidos: dict[str, Any] = {}
        for item in itens:
            for chave, v in item.items():
                unidos.setdefault(chave, v)
        return estrutura(unidos, f"{prefixo}[]")
    nome = {bool: "bool", int: "número", float: "número", str: "texto"}.get(type(valor), "nulo")
    return [f"{prefixo}: {nome}"]


def passos_por_dia(rollups: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    total: dict[str, int] = {}
    for r in rollups:
        d = _data((r.get("civilStartTime") or {}).get("date"))
        valor = (r.get("steps") or {}).get("countSum")
        if d is not None and valor is not None:
            total[d.isoformat()] = int(valor)
    return dict(sorted(total.items()))


def gerar_relatorio(
    api: ClienteGoogleHealth,
    inicio: date,
    fim: date,
    agora: datetime | None = None,
    catalogo: tuple[TipoDado, ...] = CATALOGO,
) -> RelatorioRotaA:
    """Lê a janela [inicio, fim) de cada tipo. Um erro num tipo não para os outros."""
    agora = agora or datetime.now(UTC)
    avisos: list[str] = []
    conta_ligada = True
    try:
        api.identidade()
    except LoginNecessario:
        raise
    except ErroGoogle as e:
        conta_ligada = False
        avisos.append(
            f"users.getIdentity falhou ({e}). A conta pode não estar ligada ao Google Health."
        )

    linhas: list[LinhaTipo] = []
    passos: dict[str, int] = {}
    sono: dict[str, int] = {}
    for tipo in catalogo:
        try:
            if tipo.forma == "so_rollup":
                rollups = api.rollup_diario(tipo, inicio, fim)
                com_valor = [r for r in rollups if r.get(tipo.campo)]
                linha = LinhaTipo(tipo.id, tipo.nome, chega=bool(com_valor), pontos=len(com_valor))
                linha.granularidade = "só total diário (dailyRollUp)" if com_valor else "-"
                linhas.append(linha)
                continue
            pontos = list(api.listar(tipo, montar_filtro(tipo, inicio, fim)))
            linhas.append(_linha_de_pontos(tipo, pontos, agora))
            if tipo.id == "sleep":
                sono, origens = contar_sono(pontos)
                if aviso := aviso_sono(origens):
                    avisos.append(aviso)
            if tipo.id == "steps":
                passos = passos_por_dia(api.rollup_diario(tipo, inicio, fim))
        except LoginNecessario:
            raise
        except ErroGoogle as e:
            linhas.append(LinhaTipo(tipo.id, tipo.nome, erro=str(e)))
    return RelatorioRotaA(
        gerado_em=agora.isoformat(),
        inicio=inicio.isoformat(),
        fim=fim.isoformat(),
        conta_ligada=conta_ligada,
        tipos=linhas,
        passos_por_dia=passos,
        sono_minutos_por_dia=sono,
        avisos=avisos,
    )


def relatorio_markdown(rel: RelatorioRotaA) -> str:
    def data_curta(v: str | None) -> str:
        return v[:16].replace("T", " ") if v else "-"

    linhas = [
        "# Fase 0, rota A: Google Health API",
        "",
        f"Janela: {rel.inicio} até {rel.fim} (fim exclusivo). Gerado em {data_curta(rel.gerado_em)} UTC.",
        f"Conta ligada ao Google Health: {'sim' if rel.conta_ligada else 'não confirmado'}.",
        "",
    ]
    for a in rel.avisos:
        linhas += [f"> {a}", ""]
    linhas += [
        "| Tipo | Chega? | Pontos | Granularidade | Fonte (plataforma/app/aparelho) | Último dado (UTC) | Atraso | Erro |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for t in rel.tipos:
        fontes = "; ".join(f"{k} ({v})" for k, v in t.fontes.items()) or "-"
        chega = "erro" if t.erro else ("sim" if t.chega else "não")
        linhas.append(
            f"| {t.nome} (`{t.id}`) | {chega} | {t.pontos} | {t.granularidade} | {fontes} | "
            f"{data_curta(t.ultimo)} | {t.atraso or '-'} | {t.erro or ''} |"
        )
    linhas += [
        "",
        "## Totais diários usados na comparação",
        "",
        "| Dia | Passos | Sono (min) |",
        "|---|---|---|",
    ]
    for dia in sorted(set(rel.passos_por_dia) | set(rel.sono_minutos_por_dia)):
        linhas.append(
            f"| {dia} | {rel.passos_por_dia.get(dia, '-')} | {rel.sono_minutos_por_dia.get(dia, '-')} |"
        )
    linhas.append("")
    return "\n".join(linhas)
