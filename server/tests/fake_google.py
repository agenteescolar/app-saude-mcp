"""Google Health API falsa, em memória, com dados sintéticos. Nenhum dado real.

Entende o mesmo filtro AIP-160 que o coletor monta, pagina como a API e calcula o
``dailyRollUp`` por dia civil. Permite injetar falhas (401, 429, 5xx, invalid_grant) e
uma "morte" do processo numa chamada qualquer.
"""

from __future__ import annotations

import copy
import json
import random
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app_saude_mcp.fase0 import google_health as gh

FUSO = "America/Sao_Paulo"
_FILTRO = re.compile(r'^(\S+) >= "([^"]+)" AND (\S+) < "([^"]+)"$')

#: campo do JSON de cada tipo, como em TipoDado.campo
CAMPO = {t.id: t.campo for t in gh.CATALOGO}

#: Fontes sintéticas: o mesmo passo pode vir de duas, como na conta real (ADR 0002).
FONTES = (
    {"platform": "HEALTH_CONNECT", "application": {"packageName": "com.exemplo.relogio"}},
    {"platform": "FITBIT", "application": {"packageName": "com.exemplo.celular"}},
)


class Morte(BaseException):
    """Simula o processo morrendo: não é Exception, ninguém no coletor a captura."""


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _data_json(d: date) -> dict[str, int]:
    return {"year": d.year, "month": d.month, "day": d.day}


def _civil(t: datetime) -> dict[str, Any]:
    local = t.astimezone(ZoneInfo(FUSO))
    return {
        "date": _data_json(local.date()),
        "time": {"hours": local.hour, "minutes": local.minute},
    }


def _intervalo(t0: datetime, t1: datetime) -> dict[str, Any]:
    return {
        "startTime": _iso(t0),
        "endTime": _iso(t1),
        "startUtcOffset": "-10800s",
        "endUtcOffset": "-10800s",
        "civilStartTime": _civil(t0),
        "civilEndTime": _civil(t1),
    }


def gerar(
    dias: int, ate: date, semente: int = 7
) -> tuple[dict[str, list[dict[str, Any]]], dict[date, float]]:
    """Pontos sintéticos de ``dias`` dias locais terminando em ``ate`` (exclusivo).

    Devolve (pontos por tipo, calorias totais por dia).
    """
    rnd = random.Random(semente)
    zona = ZoneInfo(FUSO)
    pontos: dict[str, list[dict[str, Any]]] = defaultdict(list)
    calorias: dict[date, float] = {}
    for n in range(dias):
        dia = ate - timedelta(days=dias - n)
        meia_noite = datetime(dia.year, dia.month, dia.day, tzinfo=zona)
        for slot in range(48):  # passos e distância a cada 30 min, de duas fontes às vezes
            t0 = meia_noite + timedelta(minutes=30 * slot)
            t1 = t0 + timedelta(minutes=30)
            fontes = FONTES if slot % 5 == 0 else FONTES[:1]
            for fonte in fontes:
                pontos["steps"].append(
                    {
                        "dataSource": fonte,
                        "steps": {
                            "interval": _intervalo(t0, t1),
                            "count": str(rnd.randint(0, 900)),
                        },
                    }
                )
            pontos["distance"].append(
                {
                    "dataSource": FONTES[0],
                    "distance": {
                        "interval": _intervalo(t0, t1),
                        "millimeters": str(rnd.randint(0, 600_000)),
                    },
                }
            )
            if slot % 2 == 0:
                pontos["active-energy-burned"].append(
                    {
                        "dataSource": FONTES[0],
                        "activeEnergyBurned": {
                            "interval": _intervalo(t0, t1 + timedelta(minutes=30)),
                            "kcal": round(rnd.uniform(0, 80), 2),
                        },
                    }
                )
        for m in range(0, 24 * 60, 10):  # FC a cada 10 min
            t = meia_noite + timedelta(minutes=m)
            pontos["heart-rate"].append(
                {
                    "dataSource": FONTES[0],
                    "heartRate": {
                        "sampleTime": {
                            "physicalTime": _iso(t),
                            "utcOffset": "-10800s",
                            "civilTime": _civil(t),
                        },
                        "beatsPerMinute": str(rnd.randint(52, 150)),
                    },
                }
            )
        # Noite que termina neste dia: 23:00 da véspera às 07:00, com estágios.
        s0 = meia_noite - timedelta(hours=1)
        estagios, t = [], s0
        for tipo, minutos in (
            ("AWAKE", 15),
            ("LIGHT", 150),
            ("DEEP", 90),
            ("REM", 165),
            ("LIGHT", 60),
        ):
            estagios.append(
                {
                    "type": tipo,
                    "startTime": _iso(t),
                    "endTime": _iso(t + timedelta(minutes=minutos)),
                }
            )
            t += timedelta(minutes=minutos)
        pontos["sleep"].append(
            {
                "name": f"users/me/dataTypes/sleep/dataPoints/sono-{dia.isoformat()}",
                "dataSource": FONTES[0],
                "sleep": {
                    "interval": _intervalo(s0, t),
                    "stages": estagios,
                    "summary": {"minutesAsleep": "465", "minutesAwake": "15"},
                    "updateTime": _iso(t + timedelta(hours=1)),
                    "type": "STAGES",
                },
            }
        )
        if n % 3 == 0:
            e0 = meia_noite + timedelta(hours=18)
            pontos["exercise"].append(
                {
                    "name": f"users/me/dataTypes/exercise/dataPoints/treino-{dia.isoformat()}",
                    "dataSource": FONTES[0],
                    "exercise": {
                        "interval": _intervalo(e0, e0 + timedelta(minutes=45)),
                        "exerciseType": "RUNNING",
                        "displayName": "Corrida",
                        "activeDuration": "2400s",
                        "metricsSummary": {"caloriesKcal": 300},
                        "updateTime": _iso(e0 + timedelta(hours=1)),
                    },
                }
            )
        pontos["daily-oxygen-saturation"].append(
            {
                "dataSource": FONTES[0],
                "dailyOxygenSaturation": {
                    "date": _data_json(dia),
                    "averagePercentage": round(rnd.uniform(94, 99), 1),
                    "lowerBoundPercentage": 92.0,
                    "upperBoundPercentage": 99.0,
                },
            }
        )
        if n % 7 == 0:
            tp = meia_noite + timedelta(hours=7)
            pontos["weight"].append(
                {
                    "dataSource": FONTES[1],
                    "weight": {
                        "sampleTime": {
                            "physicalTime": _iso(tp),
                            "utcOffset": "-10800s",
                            "civilTime": _civil(tp),
                        },
                        "weightGrams": 70_000 + rnd.randint(-500, 500),
                    },
                }
            )
        calorias[dia] = round(rnd.uniform(1800, 2800), 1)
    return dict(pontos), calorias


def _valor_do_filtro(campo: str, ponto: dict[str, Any], tipo: str) -> str | None:
    dados = ponto.get(CAMPO[tipo]) or {}
    caminho = campo.split(".", 1)[1]
    match caminho:
        case "interval.start_time":
            return str((dados.get("interval") or {}).get("startTime"))
        case "interval.end_time":
            return str((dados.get("interval") or {}).get("endTime"))
        case "sample_time.physical_time":
            return str((dados.get("sampleTime") or {}).get("physicalTime"))
        case "date":
            d = dados.get("date") or {}
            return date(d["year"], d["month"], d["day"]).isoformat()
        case "interval.civil_start_time":
            d = ((dados.get("interval") or {}).get("civilStartTime") or {}).get("date") or {}
            return date(d["year"], d["month"], d["day"]).isoformat()
    raise AssertionError(f"campo de filtro inesperado: {campo}")


def _compara(valor: str, a: str, b: str) -> bool:
    if "T" in a:
        v = datetime.fromisoformat(valor.replace("Z", "+00:00"))
        return (
            datetime.fromisoformat(a.replace("Z", "+00:00"))
            <= v
            < datetime.fromisoformat(b.replace("Z", "+00:00"))
        )
    return a <= valor < b


class FakeGoogle:
    def __init__(
        self, pontos: dict[str, list[dict[str, Any]]], calorias: dict[date, float]
    ) -> None:
        self.pontos = copy.deepcopy(pontos)
        self.calorias = dict(calorias)
        self.token_modo = "ok"
        self.respostas_injetadas: list[Callable[[httpx.Request], httpx.Response | None]] = []
        self.chamadas = 0
        self.chamadas_token = 0
        self.chamadas_dados = 0
        self.morrer_na_chamada: int | None = None
        self.page_size: int | None = None
        self.ao_chamar: Callable[[int], None] | None = None

    # ------------------------------------------------------------------ HTTP

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.chamadas += 1
        if self.ao_chamar is not None:
            self.ao_chamar(self.chamadas)
        if self.morrer_na_chamada is not None and self.chamadas == self.morrer_na_chamada:
            raise Morte(f"morte simulada na chamada {self.chamadas}")
        for i, injetada in enumerate(self.respostas_injetadas):
            resposta = injetada(request)
            if resposta is not None:
                self.respostas_injetadas.pop(i)
                return resposta
        if str(request.url).startswith(gh.TOKEN_URL):
            self.chamadas_token += 1
            if self.token_modo == "invalid_grant":
                return httpx.Response(
                    400,
                    json={
                        "error": "invalid_grant",
                        "error_description": "Token has been expired or revoked.",
                    },
                )
            return httpx.Response(
                200, json={"access_token": f"acesso-{self.chamadas_token}", "expires_in": 3599}
            )
        if request.headers.get("Authorization", "") != f"Bearer acesso-{self.chamadas_token}":
            return httpx.Response(401, json={"error": {"status": "UNAUTHENTICATED"}})
        self.chamadas_dados += 1
        caminho = request.url.path
        tipo = caminho.split("/dataTypes/")[1].split("/")[0]
        if caminho.endswith(":dailyRollUp"):
            return httpx.Response(200, json=self._rollup(tipo, json.loads(request.content)))
        return httpx.Response(200, json=self._listar(tipo, dict(request.url.params)))

    def transporte(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    # ------------------------------------------------------------------ API

    def _listar(self, tipo: str, params: dict[str, str]) -> dict[str, Any]:
        m = _FILTRO.match(params["filter"])
        assert m, params["filter"]
        campo, a, _, b = m.groups()
        todos = [
            p
            for p in self.pontos.get(tipo, [])
            if _compara(_valor_do_filtro(campo, p, tipo) or "", a, b)
        ]
        tamanho = self.page_size or int(params.get("pageSize", 1440))
        inicio = int(params.get("pageToken") or 0)
        pagina = todos[inicio : inicio + tamanho]
        corpo: dict[str, Any] = {"dataPoints": copy.deepcopy(pagina)}
        if inicio + tamanho < len(todos):
            corpo["nextPageToken"] = str(inicio + tamanho)
        return corpo

    def _rollup(self, tipo: str, corpo: dict[str, Any]) -> dict[str, Any]:
        r = corpo["range"]
        d0 = date(**r["start"]["date"])
        d1 = date(**r["end"]["date"])
        zona = ZoneInfo(FUSO)
        somas: dict[date, float] = defaultdict(float)
        vistos: dict[date, bool] = defaultdict(bool)
        if tipo == "total-calories":
            for d, v in self.calorias.items():
                somas[d] += v
                vistos[d] = True
        else:
            campo = CAMPO[tipo]
            valor = {"steps": "count", "distance": "millimeters", "active-energy-burned": "kcal"}[
                tipo
            ]
            ja: set[tuple[str, str]] = set()
            for p in self.pontos.get(tipo, []):
                intervalo = p[campo]["interval"]
                if (intervalo["startTime"], intervalo["endTime"]) in ja:
                    continue  # a API desduplica fontes sobrepostas
                ja.add((intervalo["startTime"], intervalo["endTime"]))
                inicio = datetime.fromisoformat(intervalo["startTime"].replace("Z", "+00:00"))
                d = inicio.astimezone(zona).date()
                somas[d] += float(p[campo][valor])
                vistos[d] = True
        saida = []
        d = d0
        while d < d1:
            ponto: dict[str, Any] = {
                "civilStartTime": {"date": _data_json(d)},
                "civilEndTime": {"date": _data_json(d + timedelta(days=1))},
            }
            if vistos[d]:
                campo_r = CAMPO[tipo]
                soma = somas[d]
                ponto[campo_r] = {
                    "steps": {"countSum": str(int(soma))},
                    "distance": {"millimetersSum": str(int(soma))},
                    "active-energy-burned": {"kcalSum": round(soma, 2)},
                    "total-calories": {"kcalSum": round(soma, 2)},
                }[tipo]
            saida.append(ponto)
            d += timedelta(days=1)
        return {"rollupDataPoints": saida}

    # ------------------------------------------------------------------ Ajudantes de teste

    def total_pontos(self, tipos: tuple[str, ...]) -> int:
        """Pontos distintos (por chave da API ou tipo+intervalo+fonte) dos tipos dados."""
        return sum(len(self.pontos.get(t, [])) for t in tipos)


def responder(status: int, **headers: str) -> Callable[[httpx.Request], httpx.Response | None]:
    """Uma resposta injetada para a próxima chamada de dados (não de token)."""

    def f(request: httpx.Request) -> httpx.Response | None:
        if str(request.url).startswith(gh.TOKEN_URL):
            return None
        return httpx.Response(
            status,
            headers=headers,
            json={"error": {"status": "INJETADO", "message": "falha simulada"}},
        )

    return f
