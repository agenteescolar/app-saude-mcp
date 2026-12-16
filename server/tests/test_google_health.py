"""Testes da rota A com um servidor falso (httpx.MockTransport). Dados sintéticos."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from app_saude_mcp.fase0 import cli
from app_saude_mcp.fase0 import google_health as gh

CLIENTE = gh.ClienteOAuth("id-teste.apps.googleusercontent.com", "segredo-teste")
INICIO, FIM = date(2026, 12, 1), date(2026, 12, 15)
AGORA = datetime(2026, 12, 15, 12, tzinfo=UTC)

Handler = Callable[[httpx.Request], httpx.Response]


def _tipo(id_: str) -> gh.TipoDado:
    return next(t for t in gh.CATALOGO if t.id == id_)


def _token_ok(request: httpx.Request) -> httpx.Response | None:
    if str(request.url) == gh.TOKEN_URL:
        return httpx.Response(200, json={"access_token": "at", "expires_in": 3600})
    return None


def _api(handler: Handler) -> tuple[gh.ClienteGoogleHealth, list[httpx.Request]]:
    chamadas: list[httpx.Request] = []

    def registrar(request: httpx.Request) -> httpx.Response:
        chamadas.append(request)
        return _token_ok(request) or handler(request)

    http = httpx.Client(transport=httpx.MockTransport(registrar))
    return gh.ClienteGoogleHealth(http, CLIENTE, "rt", dormir=lambda _: None), chamadas


# ------------------------------------------------------------------ catálogo e filtros


def test_nomes_de_campo_saem_do_id() -> None:
    assert _tipo("heart-rate").campo == "heartRate"
    assert _tipo("daily-vo2-max").campo == "dailyVo2Max"
    assert _tipo("daily-heart-rate-variability").campo_filtro == "daily_heart_rate_variability"


@pytest.mark.parametrize(
    ("id_", "esperado"),
    [
        (
            "steps",
            'steps.interval.start_time >= "2026-12-01T00:00:00Z" AND steps.interval.start_time < "2026-12-15T00:00:00Z"',
        ),
        (
            "heart-rate",
            'heart_rate.sample_time.physical_time >= "2026-12-01T00:00:00Z" AND heart_rate.sample_time.physical_time < "2026-12-15T00:00:00Z"',
        ),
        (
            "daily-resting-heart-rate",
            'daily_resting_heart_rate.date >= "2026-12-01" AND daily_resting_heart_rate.date < "2026-12-15"',
        ),
        (
            "exercise",
            'exercise.interval.civil_start_time >= "2026-12-01" AND exercise.interval.civil_start_time < "2026-12-15"',
        ),
        (
            "sleep",
            'sleep.interval.end_time >= "2026-12-01T00:00:00Z" AND sleep.interval.end_time < "2026-12-15T00:00:00Z"',
        ),
    ],
)
def test_filtros(id_: str, esperado: str) -> None:
    assert gh.montar_filtro(_tipo(id_), INICIO, FIM) == esperado


def test_so_rollup_nao_tem_filtro_de_list() -> None:
    with pytest.raises(ValueError, match="só aceita rollup"):
        gh.montar_filtro(_tipo("floors"), INICIO, FIM)


# ------------------------------------------------------------------ OAuth


def test_url_de_login_pede_offline_pkce_e_so_leitura() -> None:
    pedido = gh.montar_pedido_login(CLIENTE)
    q = parse_qs(urlparse(pedido.url).query)
    assert q["access_type"] == ["offline"]
    assert q["code_challenge_method"] == ["S256"]
    assert q["state"] == [pedido.state]
    escopos = q["scope"][0].split()
    assert escopos == list(gh.SCOPES)
    assert all(s.endswith(".readonly") for s in escopos)


def test_extrair_codigo_confere_state() -> None:
    url = "http://127.0.0.1:8765/?state=abc&code=4/xyz&scope=s"
    assert gh.extrair_codigo(url, "abc") == "4/xyz"
    with pytest.raises(gh.ErroGoogle, match="state não confere"):
        gh.extrair_codigo(url, "outro")
    with pytest.raises(gh.ErroGoogle, match="recusou"):
        gh.extrair_codigo("http://127.0.0.1:8765/?error=access_denied&state=abc", "abc")
    with pytest.raises(gh.ErroGoogle, match="não tem o parâmetro code"):
        gh.extrair_codigo("http://127.0.0.1:8765/?state=abc", "abc")


def test_cliente_do_ambiente_exige_segredos() -> None:
    with pytest.raises(gh.ErroGoogle, match="GOOGLE_CLIENT_ID"):
        gh.ClienteOAuth.do_ambiente({})
    c = gh.ClienteOAuth.do_ambiente({"GOOGLE_CLIENT_ID": "a", "GOOGLE_CLIENT_SECRET": "b"})
    assert c.redirect_uri == gh.REDIRECT_URI_PADRAO


def test_trocar_codigo_e_salvar_token(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        corpo = parse_qs(request.content.decode())
        assert corpo["grant_type"] == ["authorization_code"]
        assert corpo["code_verifier"] == ["v"]
        return httpx.Response(200, json={"refresh_token": "rt", "scope": gh.SCOPE_SONO})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    token = gh.trocar_codigo(http, CLIENTE, "c", "v")
    assert gh.escopos_faltando(token) == [gh.SCOPE_ATIVIDADE, gh.SCOPE_METRICAS]

    arquivo = tmp_path / "t" / "token.json"
    gh.salvar_token(token, arquivo)
    assert arquivo.stat().st_mode & 0o777 == 0o600
    assert gh.carregar_refresh_token(arquivo, env={}) == "rt"
    assert gh.carregar_refresh_token(arquivo, env={"GOOGLE_REFRESH_TOKEN": "env"}) == "env"
    with pytest.raises(gh.LoginNecessario):
        gh.carregar_refresh_token(tmp_path / "nao-existe.json", env={})


def test_troca_sem_refresh_token_explica() -> None:
    http = httpx.Client(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"access_token": "x"}))
    )
    with pytest.raises(gh.ErroGoogle, match="refresh_token"):
        gh.trocar_codigo(http, CLIENTE, "c", "v")


def test_invalid_grant_pede_novo_login() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    api = gh.ClienteGoogleHealth(http, CLIENTE, "rt")
    with pytest.raises(gh.LoginNecessario, match="7 dias"):
        api.identidade()


# ------------------------------------------------------------------ chamadas


def test_401_renova_uma_vez_e_429_respeita_retry_after() -> None:
    respostas = iter(
        [
            httpx.Response(401),
            httpx.Response(429, headers={"Retry-After": "7"}),
            httpx.Response(200, json={"healthUserId": "u"}),
        ]
    )
    esperas: list[float] = []

    def registrar(request: httpx.Request) -> httpx.Response:
        return _token_ok(request) or next(respostas)

    http = httpx.Client(transport=httpx.MockTransport(registrar))
    api = gh.ClienteGoogleHealth(http, CLIENTE, "rt", dormir=esperas.append)
    assert api.identidade() == {"healthUserId": "u"}
    assert esperas == [7.0]


def test_erro_da_api_vira_mensagem() -> None:
    api, _ = _api(
        lambda r: httpx.Response(
            403, json={"error": {"status": "PERMISSION_DENIED", "message": "escopo faltando"}}
        )
    )
    with pytest.raises(gh.ErroGoogle, match="HTTP 403 PERMISSION_DENIED: escopo faltando"):
        api.identidade()


def test_listar_pagina_ate_o_fim() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("pageToken")
        if token is None:
            return httpx.Response(200, json={"dataPoints": [{"n": 1}], "nextPageToken": "p2"})
        return httpx.Response(200, json={"dataPoints": [{"n": 2}]})

    api, chamadas = _api(handler)
    pontos = list(api.listar(_tipo("steps"), "f"))
    assert pontos == [{"n": 1}, {"n": 2}]
    lista = [c for c in chamadas if "dataPoints" in str(c.url)]
    assert lista[0].url.path == "/v4/users/me/dataTypes/steps/dataPoints"
    assert lista[0].url.params["pageSize"] == "10000"


def test_rollup_diario_quebra_em_blocos_de_14_dias() -> None:
    corpos: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        corpos.append(json.loads(request.content))
        return httpx.Response(200, json={"rollupDataPoints": []})

    api, _ = _api(handler)
    api.rollup_diario(_tipo("total-calories"), date(2026, 11, 1), date(2026, 12, 1))
    assert [c["range"]["start"]["date"]["day"] for c in corpos] == [1, 15, 29]
    assert corpos[-1]["range"]["end"]["date"] == {"year": 2026, "month": 12, "day": 1}


# ------------------------------------------------------------------ relatório


def _ponto_passos(dia: int, hora: int, minutos: int) -> dict[str, Any]:
    ini = datetime(2026, 12, dia, hora, tzinfo=UTC)
    fim = ini.replace(minute=minutos)
    return {
        "steps": {
            "interval": {
                "startTime": ini.isoformat().replace("+00:00", "Z"),
                "endTime": fim.isoformat().replace("+00:00", "Z"),
            },
            "count": "100",
        },
        "dataSource": {
            "platform": "HEALTH_CONNECT",
            "application": {"packageName": "com.sec.android.app.shealth"},
            "device": {"manufacturer": "Samsung", "displayName": "Galaxy Fit"},
        },
    }


def _ponto_sono() -> dict[str, Any]:
    return {
        "sleep": {
            "interval": {
                "startTime": "2026-12-10T02:00:00Z",
                "endTime": "2026-12-10T10:00:00Z",
                "civilEndTime": {
                    "date": {"year": 2026, "month": 12, "day": 10},
                    "time": {"hours": 7},
                },
            },
            "stages": [{"type": "LIGHT"}],
            "summary": {"minutesAsleep": "430"},
        },
        "dataSource": {
            "platform": "HEALTH_CONNECT",
            "application": {"packageName": "com.sec.android.app.shealth"},
        },
    }


def _api_relatorio() -> gh.ClienteGoogleHealth:
    def handler(request: httpx.Request) -> httpx.Response:
        caminho = request.url.path
        if caminho.endswith("/identity"):
            return httpx.Response(200, json={"healthUserId": "u"})
        if caminho.endswith("steps/dataPoints"):
            return httpx.Response(
                200, json={"dataPoints": [_ponto_passos(10, 12, 1), _ponto_passos(14, 18, 1)]}
            )
        if caminho.endswith("steps/dataPoints:dailyRollUp"):
            return httpx.Response(
                200,
                json={
                    "rollupDataPoints": [
                        {
                            "civilStartTime": {"date": {"year": 2026, "month": 12, "day": 10}},
                            "steps": {"countSum": "8123"},
                        }
                    ]
                },
            )
        if caminho.endswith("floors/dataPoints:dailyRollUp"):
            return httpx.Response(
                200, json={"rollupDataPoints": [{"civilStartTime": {}, "floors": {}}]}
            )
        if caminho.endswith("sleep/dataPoints"):
            return httpx.Response(200, json={"dataPoints": [_ponto_sono()]})
        if caminho.endswith("heart-rate-variability/dataPoints"):
            return httpx.Response(
                400, json={"error": {"status": "INVALID_ARGUMENT", "message": "filtro"}}
            )
        if caminho.endswith(":dailyRollUp"):
            return httpx.Response(200, json={"rollupDataPoints": []})
        return httpx.Response(200, json={})

    return _api(handler)[0]


def test_relatorio_por_tipo() -> None:
    rel = gh.gerar_relatorio(_api_relatorio(), INICIO, FIM, agora=AGORA)
    por_id = {t.id: t for t in rel.tipos}

    assert [t.id for t in rel.tipos] == [t.id for t in gh.CATALOGO]
    assert rel.conta_ligada
    passos = por_id["steps"]
    assert passos.chega and passos.pontos == 2
    assert passos.granularidade == "intervalos de ~60 s"
    assert passos.fontes == {"HEALTH_CONNECT/com.sec.android.app.shealth/Samsung Galaxy Fit": 2}
    assert passos.ultimo == "2026-12-14T18:01:00+00:00"
    assert passos.atraso == "18.0 h"
    assert not por_id["heart-rate"].chega
    assert por_id["heart-rate-variability"].erro == "HTTP 400 INVALID_ARGUMENT: filtro"
    assert por_id["floors"].chega is False  # rollup com campo vazio não conta
    assert por_id["sleep"].granularidade == "por noite; 1 de 1 com estágios"
    assert rel.passos_por_dia == {"2026-12-10": 8123}
    assert rel.sono_minutos_por_dia == {"2026-12-10": 430}

    texto = gh.relatorio_markdown(rel)
    assert "| Passos (`steps`) | sim | 2 |" in texto
    assert "| 2026-12-10 | 8123 | 430 |" in texto


def test_identidade_falhando_vira_aviso() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/identity"):
            return httpx.Response(
                404, json={"error": {"status": "NOT_FOUND", "message": "sem conta"}}
            )
        return httpx.Response(200, json={})

    rel = gh.gerar_relatorio(
        _api(handler)[0], INICIO, FIM, agora=AGORA, catalogo=(_tipo("weight"),)
    )
    assert not rel.conta_ligada
    assert "users.getIdentity falhou" in rel.avisos[0]


def test_granularidade_de_amostras_e_diarios() -> None:
    hr = _tipo("heart-rate")
    pontos = [
        {"heartRate": {"sampleTime": {"physicalTime": f"2026-12-10T10:0{i}:00Z"}}} for i in range(4)
    ]
    assert gh.granularidade(hr, pontos) == "amostra a cada ~60 s"
    assert gh.granularidade(hr, pontos[:1]) == "1 amostra"
    diario = _tipo("daily-resting-heart-rate")
    ponto = {"dailyRestingHeartRate": {"date": {"year": 2026, "month": 12, "day": 9}}}
    assert gh.granularidade(diario, [ponto]) == "1 valor por dia"
    assert gh.tempos_do_ponto(diario, ponto)[0] == datetime(2026, 12, 9, tzinfo=UTC)


def test_humanizar() -> None:
    assert gh.humanizar(0) == "instantâneo"
    assert gh.humanizar(300) == "5 min"
    assert gh.humanizar(7200) == "2.0 h"
    assert gh.humanizar(3 * 86400) == "3.0 dias"


def test_cli_google_relatorio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "a")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "b")
    monkeypatch.setenv("GOOGLE_REFRESH_TOKEN", "rt")
    api = _api_relatorio()
    monkeypatch.setattr(gh, "ClienteGoogleHealth", lambda *a, **k: api)
    saida = tmp_path / "s"
    assert cli.main(["google-relatorio", "--ate", "2026-12-15", "--saida", str(saida)]) == 0
    dados = json.loads((saida / "rota_a.json").read_text())
    assert dados["passos_por_dia"] == {"2026-12-10": 8123}
    assert "8123" not in capsys.readouterr().out


def test_cli_sem_segredos_falha_com_mensagem(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    assert cli.main(["google-relatorio"]) == 2
    assert "GOOGLE_CLIENT_ID" in capsys.readouterr().err


def test_cli_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "a")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "b")
    pedido = gh.PedidoLogin("https://exemplo", "st", "v")
    monkeypatch.setattr(gh, "montar_pedido_login", lambda c: pedido)
    monkeypatch.setattr("builtins.input", lambda _: "http://127.0.0.1:8765/?state=st&code=c")
    monkeypatch.setattr(
        gh,
        "trocar_codigo",
        lambda *a: {"refresh_token": "rt-secreto-xyz", "scope": " ".join(gh.SCOPES)},
    )
    arquivo = tmp_path / "tok.json"
    assert cli.main(["google-login", "--arquivo-token", str(arquivo)]) == 0
    assert json.loads(arquivo.read_text())["refresh_token"] == "rt-secreto-xyz"
    assert "rt-secreto-xyz" not in capsys.readouterr().out
