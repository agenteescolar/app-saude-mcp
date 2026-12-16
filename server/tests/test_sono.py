"""Sono da rota A: dia de término e minutos dormindo. Dados sintéticos.

Os pontos seguem o esquema ``Sleep`` da descoberta v4 (revisão 20261215): ``interval`` é um
SessionTimeInterval (``startTime``, ``endTime``, ``endUtcOffset`` e ``civilEndTime`` só de
leitura), ``summary`` é só de leitura com int64 em string, e ``stages`` traz
``type``, ``startTime`` e ``endTime``.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import httpx
import pytest

from app_saude_mcp.fase0 import cli
from app_saude_mcp.fase0 import google_health as gh

INICIO, FIM = date(2026, 12, 1), date(2026, 12, 15)


def _estagio(tipo: str, inicio: str, fim: str) -> dict[str, str]:
    return {
        "type": tipo,
        "startTime": f"2026-12-10T{inicio}:00Z",
        "endTime": f"2026-12-10T{fim}:00Z",
        "startUtcOffset": "-10800s",
        "endUtcOffset": "-10800s",
    }


#: Noite de 9 para 10/12: 02:00 a 10:00 UTC (23:00 a 07:00 em Brasília).
ESTAGIOS = [
    _estagio("LIGHT", "02:00", "04:00"),  # 120
    _estagio("DEEP", "04:00", "05:00"),  # 60
    _estagio("AWAKE", "05:00", "05:30"),  # não conta
    _estagio("REM", "05:30", "07:00"),  # 90
    _estagio("LIGHT", "07:00", "10:00"),  # 180
]


def _sono(**extra: Any) -> dict[str, Any]:
    intervalo = {
        "startTime": "2026-12-10T02:00:00Z",
        "endTime": "2026-12-10T10:00:00Z",
        "startUtcOffset": "-10800s",
        "endUtcOffset": "-10800s",
    }
    intervalo.update(extra.pop("interval", {}))
    return {"sleep": {"interval": intervalo, **extra}}


def test_usa_summary_e_civil_end_time_quando_veem() -> None:
    ponto = _sono(
        interval={"civilEndTime": {"date": {"year": 2026, "month": 12, "day": 10}}},
        stages=ESTAGIOS,
        summary={"minutesAsleep": "430", "minutesAwake": "30"},
    )
    assert gh.contar_sono([ponto]) == ({"2026-12-10": 430}, {"resumo": 1})


def test_sem_summary_soma_os_estagios_dormindo() -> None:
    dias, origens = gh.contar_sono([_sono(stages=ESTAGIOS)])
    assert dias == {"2026-12-10": 450}
    assert origens == {"estágios": 1}


def test_summary_sem_minutes_asleep_usa_stages_summary() -> None:
    resumo = {
        "minutesInSleepPeriod": "480",
        "stagesSummary": [
            {"type": "LIGHT", "minutes": "300", "count": "4"},
            {"type": "DEEP", "minutes": "60", "count": "2"},
            {"type": "REM", "minutes": "90", "count": "3"},
            {"type": "AWAKE", "minutes": "30", "count": "5"},
        ],
    }
    assert gh.contar_sono([_sono(summary=resumo)]) == (
        {"2026-12-10": 450},
        {"resumo por estágio": 1},
    )


def test_sono_classico_conta_so_asleep() -> None:
    estagios = [
        _estagio("ASLEEP", "02:00", "05:00"),
        _estagio("RESTLESS", "05:00", "05:20"),
        _estagio("ASLEEP", "05:20", "10:00"),
    ]
    assert gh.sono_por_dia([_sono(stages=estagios)]) == {"2026-12-10": 460}


def test_sem_estagios_usa_o_intervalo() -> None:
    assert gh.contar_sono([_sono()]) == ({"2026-12-10": 480}, {"intervalo": 1})


def test_estagio_sem_horario_nao_inventa_minutos() -> None:
    dias, origens = gh.contar_sono([_sono(stages=[{"type": "LIGHT"}])])
    assert dias == {}
    assert origens == {"sem dados": 1}


@pytest.mark.parametrize(
    ("intervalo", "dia"),
    [
        # Termina 01:30 UTC de 11/12, que ainda é 10/12 em Brasília (offset da API).
        ({"endTime": "2026-12-11T01:30:00Z", "endUtcOffset": "-10800s"}, "2026-12-10"),
        # Sem offset: converte para America/Sao_Paulo.
        ({"endTime": "2026-12-11T01:30:00Z", "endUtcOffset": None}, "2026-12-10"),
        # civilEndTime manda quando vem.
        (
            {
                "endTime": "2026-12-11T01:30:00Z",
                "civilEndTime": {"date": {"year": 2026, "month": 12, "day": 11}},
            },
            "2026-12-11",
        ),
    ],
)
def test_dia_e_o_do_fim_no_horario_local(intervalo: dict[str, Any], dia: str) -> None:
    ponto = _sono(interval={"startTime": "2026-12-10T23:00:00Z", **intervalo})
    assert list(gh.sono_por_dia([ponto])) == [dia]


def test_duas_noites_no_mesmo_dia_somam() -> None:
    soneca = _sono(
        interval={"startTime": "2026-12-10T17:00:00Z", "endTime": "2026-12-10T17:40:00Z"}
    )
    assert gh.sono_por_dia([_sono(stages=ESTAGIOS), soneca]) == {"2026-12-10": 490}


def test_sem_fim_nao_conta() -> None:
    assert gh.contar_sono([{"sleep": {"interval": {}}}, {}]) == ({}, {"sem dados": 2})


def test_aviso_so_quando_falta_summary() -> None:
    assert gh.aviso_sono({"resumo": 3}) is None
    aviso = gh.aviso_sono({"resumo": 1, "estágios": 2, "sem dados": 1})
    assert aviso is not None
    assert "3 noite(s)" in aviso
    assert "2 por estágios" in aviso
    assert "1 sem dados" in aviso


def test_relatorio_conta_sono_sem_summary_e_avisa() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == gh.TOKEN_URL:
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        if request.url.path.endswith("sleep/dataPoints"):
            return httpx.Response(200, json={"dataPoints": [_sono(stages=ESTAGIOS)]})
        return httpx.Response(200, json={})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    api = gh.ClienteGoogleHealth(http, gh.ClienteOAuth("a", "b"), "rt", dormir=lambda _: None)
    sono = next(t for t in gh.CATALOGO if t.id == "sleep")
    rel = gh.gerar_relatorio(api, INICIO, FIM, catalogo=(sono,))
    assert rel.sono_minutos_por_dia == {"2026-12-10": 450}
    texto = gh.relatorio_markdown(rel)
    assert "| 2026-12-10 | - | 450 |" in texto
    assert "> Sono: 1 noite(s) sem summary.minutesAsleep (1 por estágios)" in texto


def test_estrutura_mostra_so_nomes_e_tipos() -> None:
    ponto = _sono(
        stages=ESTAGIOS,
        summary={"minutesAsleep": "430"},
        metadata={"processed": True},
        outOfBedSegments=[],
    )
    ponto["dataSource"] = {"platform": "HEALTH_CONNECT", "application": {}}
    linhas = gh.estrutura(ponto)
    assert "sleep.interval.endTime: texto" in linhas
    assert "sleep.stages[].type: texto" in linhas
    assert "sleep.summary.minutesAsleep: texto" in linhas
    assert "sleep.metadata.processed: bool" in linhas
    assert "sleep.outOfBedSegments[]: lista vazia" in linhas
    assert "dataSource.application: objeto vazio" in linhas
    texto = "\n".join(linhas)
    for valor in ("430", "2026", "LIGHT", "HEALTH_CONNECT", "-10800s"):
        assert valor not in texto
    assert gh.estrutura({"a": [1, 2], "b": None, "c": 3.5}) == [
        "a[]: lista",
        "b: nulo",
        "c: número",
    ]


def _api_cli(pontos: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "a")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "b")
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", "rt")

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == gh.TOKEN_URL:
            return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
        return httpx.Response(200, json={"dataPoints": pontos})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    api = gh.ClienteGoogleHealth(http, gh.ClienteOAuth("a", "b"), "rt")
    monkeypatch.setattr(gh, "ClienteGoogleHealth", lambda *a, **k: api)


def test_cli_google_campos_nao_mostra_valores(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _api_cli([_sono(stages=ESTAGIOS, summary={"minutesAsleep": "430"})], monkeypatch)
    assert cli.main(["google-campos", "--ate", "2026-12-15"]) == 0
    saida = capsys.readouterr().out
    assert "sleep.summary.minutesAsleep: texto" in saida
    assert "430" not in saida
    assert "LIGHT" not in saida


def test_cli_google_campos_sem_pontos_e_tipo_errado(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _api_cli([], monkeypatch)
    assert cli.main(["google-campos", "--ate", "2026-12-15"]) == 1
    assert "Nenhum ponto de sleep" in capsys.readouterr().out
    assert cli.main(["google-campos", "--tipo", "floors"]) == 1
    assert "Tipo desconhecido" in capsys.readouterr().err
