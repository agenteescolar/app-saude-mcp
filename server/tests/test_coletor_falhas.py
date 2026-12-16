"""Uma falha da tabela "Erros" (e das falhas do coletor) por teste. Dados sintéticos.

Cobre os critérios de aceite da fase 1:

- coleta 3 vezes seguidas não muda nenhuma linha;
- processo morto no meio da carga inicial termina sem buraco nem duplicata;
- invalid_grant para a coleta e gera alerta.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa

from apoio import (
    NotificadorMemoria,
    Relogio,
    conectar_google,
    contar,
    montar_coletor,
    versoes_das_linhas,
)
from app_saude_mcp.coletor import repositorio as repo
from app_saude_mcp.coletor.alertas import ALERTA_DESCONECTADO, ALERTA_SEM_DADOS
from app_saude_mcp.config import ConfigColeta
from app_saude_mcp.db import esquema as e
from fake_google import FakeGoogle, Morte, gerar, responder

#: 16/12/2026 às 15:00 em Brasília. Os dados sintéticos cobrem 3 semanas antes disso.
AGORA = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
DIAS = 21
TIPOS = ConfigColeta().tipos


@pytest.fixture
def dados() -> tuple[dict[str, list[dict[str, Any]]], dict[date, float]]:
    return gerar(DIAS, ate=date(2026, 12, 16))


@pytest.fixture
def fake(dados: tuple[dict[str, list[dict[str, Any]]], dict[date, float]]) -> FakeGoogle:
    return FakeGoogle(*dados)


def _config(**kwargs: Any) -> ConfigColeta:
    # A carga para na data inicial: o teste sabe exatamente quantas janelas existem.
    base: dict[str, Any] = {"data_inicial": date(2026, 11, 20)}
    return ConfigColeta(**(base | kwargs))


def _chaves(engine: sa.Engine) -> dict[str, str]:
    with engine.connect() as con:
        return {
            r.provider_record_id: r.payload_hash
            for r in con.execute(
                sa.select(e.records.c.provider_record_id, e.records.c.payload_hash).where(
                    e.records.c.deleted_at.is_(None)
                )
            )
        }


def _coletar_tudo(engine: sa.Engine, fake: FakeGoogle, relogio: Relogio, **kw: Any) -> None:
    conectar_google(engine, relogio.agora - timedelta(days=1))
    res = montar_coletor(engine, fake.transporte(), relogio, config=_config(), **kw).ciclo(
        max_janelas_carga=None
    )
    assert res.status == "ok", res.erros


# --------------------------------------------------------------------------- Critério 1


def test_coletar_3_vezes_nao_muda_nenhuma_linha(engine: sa.Engine, fake: FakeGoogle) -> None:
    relogio = Relogio(AGORA)
    _coletar_tudo(engine, fake, relogio)
    assert contar(engine, e.records) == fake.total_pontos(TIPOS)
    assert contar(engine, e.daily_summary) > 0
    antes = versoes_das_linhas(engine)
    coletor = montar_coletor(engine, fake.transporte(), relogio, config=_config())
    for _ in range(3):
        relogio.avancar(minutes=30)
        res = coletor.ciclo(max_janelas_carga=None, reconciliar=True)
        assert res.status == "ok", res.erros
        assert res.apagados == 0
        assert versoes_das_linhas(engine) == antes
    assert contar(engine, e.dirty_days) == 0


# --------------------------------------------------------------------------- Critério 2


def _referencia(url_banco: str, dados: Any) -> dict[str, str]:
    """Chaves e hashes de uma carga sem interrupção, num banco limpo."""
    eng = sa.create_engine(url_banco)
    try:
        with eng.begin() as con:
            nomes = ", ".join(t.name for t in e.metadata.sorted_tables)
            con.execute(sa.text(f"TRUNCATE {nomes} RESTART IDENTITY CASCADE"))
        relogio = Relogio(AGORA)
        conectar_google(eng, AGORA)
        res = montar_coletor(
            eng, FakeGoogle(*dados).transporte(), relogio, config=_config()
        ).carga_inicial()
        assert res.status == "ok"
        return _chaves(eng)
    finally:
        eng.dispose()


def _cobertura_sem_buraco(engine: sa.Engine) -> None:
    with engine.connect() as con:
        for st in con.execute(sa.select(e.sync_state)):
            assert st.backfill_done, st.stream
            assert st.backfill_cursor == date(2026, 11, 20), st.stream


@pytest.mark.parametrize("morrer_na", [2, 5, 9, 14, 23, 31, 40])
def test_morte_no_meio_da_carga_sem_buraco_nem_duplicata(
    url_banco: str, engine: sa.Engine, dados: Any, morrer_na: int
) -> None:
    referencia = _referencia(url_banco, dados)
    with engine.begin() as con:
        nomes = ", ".join(t.name for t in e.metadata.sorted_tables)
        con.execute(sa.text(f"TRUNCATE {nomes} RESTART IDENTITY CASCADE"))
    relogio = Relogio(AGORA)
    conectar_google(engine, AGORA)
    fake = FakeGoogle(*dados)
    fake.morrer_na_chamada = morrer_na
    coletor = montar_coletor(engine, fake.transporte(), relogio, config=_config())
    with pytest.raises(Morte):
        coletor.carga_inicial()
    fake.morrer_na_chamada = None
    # "Religar": um coletor novo, como um processo novo.
    res = montar_coletor(engine, fake.transporte(), relogio, config=_config()).carga_inicial()
    assert res.status == "ok"
    assert _chaves(engine) == referencia
    _cobertura_sem_buraco(engine)


def test_morte_no_meio_da_gravacao_desfaz_a_janela(
    url_banco: str, engine: sa.Engine, dados: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    referencia = _referencia(url_banco, dados)
    with engine.begin() as con:
        nomes = ", ".join(t.name for t in e.metadata.sorted_tables)
        con.execute(sa.text(f"TRUNCATE {nomes} RESTART IDENTITY CASCADE"))
    relogio = Relogio(AGORA)
    conectar_google(engine, AGORA)
    fake = FakeGoogle(*dados)
    original = repo.marcar_dias
    chamadas = {"n": 0}

    def morrer_na_terceira(con: sa.Connection, dias: Any) -> None:
        chamadas["n"] += 1
        if chamadas["n"] == 3:  # os registros da janela já foram inseridos, sem commit
            raise Morte("morte no meio da transação")
        original(con, dias)

    monkeypatch.setattr(repo, "marcar_dias", morrer_na_terceira)
    with pytest.raises(Morte):
        montar_coletor(engine, fake.transporte(), relogio, config=_config()).carga_inicial()
    monkeypatch.setattr(repo, "marcar_dias", original)
    montar_coletor(engine, fake.transporte(), relogio, config=_config()).carga_inicial()
    assert _chaves(engine) == referencia
    _cobertura_sem_buraco(engine)


_PROCESSO = """
import sys, time
from datetime import date, datetime, UTC
sys.path.insert(0, {tests!r})
import sqlalchemy as sa
from apoio import Relogio, montar_coletor
from fake_google import FakeGoogle, gerar
from app_saude_mcp.config import ConfigColeta
fake = FakeGoogle(*gerar({dias}, ate=date(2026, 12, 16)))
fake.ao_chamar = lambda n: time.sleep(0.02)
eng = sa.create_engine({url!r})
config = ConfigColeta(data_inicial=date(2026, 11, 20))
coletor = montar_coletor(eng, fake.transporte(), Relogio(datetime(2026, 12, 16, 18, tzinfo=UTC)), config=config)
print(coletor.carga_inicial().status, flush=True)
"""


def test_kill_9_no_meio_da_carga_e_religar(url_banco: str, engine: sa.Engine, dados: Any) -> None:
    """Mata um processo de verdade (SIGKILL) várias vezes no meio da carga."""
    referencia = _referencia(url_banco, dados)
    with engine.begin() as con:
        nomes = ", ".join(t.name for t in e.metadata.sorted_tables)
        con.execute(sa.text(f"TRUNCATE {nomes} RESTART IDENTITY CASCADE"))
    conectar_google(engine, AGORA)
    script = _PROCESSO.format(tests=str(Path(__file__).parent), dias=DIAS, url=url_banco)
    env = dict(os.environ)
    mortes = 0
    for espera in (0.4, 0.7, 1.0, 1.3):
        proc = subprocess.Popen([sys.executable, "-c", script], env=env, stdout=subprocess.PIPE)  # noqa: S603
        time.sleep(espera)
        if proc.poll() is None:
            proc.send_signal(signal.SIGKILL)
            mortes += 1
        proc.wait(timeout=30)
    final = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    assert final.stdout.strip() == "ok"
    assert mortes >= 1
    assert _chaves(engine) == referencia
    _cobertura_sem_buraco(engine)


# --------------------------------------------------------------------------- Critério 3


def test_invalid_grant_para_a_coleta_e_gera_alerta(engine: sa.Engine, fake: FakeGoogle) -> None:
    relogio = Relogio(AGORA)
    conectar_google(engine, AGORA - timedelta(days=1))
    fake.token_modo = "invalid_grant"
    aviso = NotificadorMemoria()
    coletor = montar_coletor(
        engine, fake.transporte(), relogio, notificador=aviso, config=_config()
    )

    res = coletor.ciclo()

    assert res.status == "desconectado"
    assert fake.chamadas_dados == 0  # nenhum dado lido, nada gravado
    assert contar(engine, e.records) == 0
    with engine.connect() as con:
        cred = con.execute(sa.select(e.provider_credentials)).one()
        alerta = con.execute(sa.select(e.alerts).where(e.alerts.c.resolved_at.is_(None))).one()
    assert cred.status == "disconnected"
    assert cred.refresh_token_ct is None  # o token morto não fica guardado
    assert alerta.kind == ALERTA_DESCONECTADO
    assert alerta.notified_at is not None
    assert [k for k, _ in aviso.enviados] == [ALERTA_DESCONECTADO]
    assert "uv run coletor conectar" in aviso.enviados[0][1]

    # Os ciclos seguintes nem chamam o Google e não repetem o aviso.
    chamadas = fake.chamadas
    relogio.avancar(minutes=30)
    assert coletor.ciclo().status == "desconectado"
    assert fake.chamadas == chamadas
    assert len(aviso.enviados) == 1

    # Depois do novo login, a coleta volta.
    fake.token_modo = "ok"
    conectar_google(engine, relogio.agora)
    with engine.begin() as con:
        repo.resolver_alerta(con, ALERTA_DESCONECTADO, relogio.agora)
    assert coletor.ciclo(max_janelas_carga=None).status == "ok"
    assert contar(engine, e.records) == fake.total_pontos(TIPOS)


def test_invalid_grant_no_meio_do_ciclo_para_tudo(engine: sa.Engine, fake: FakeGoogle) -> None:
    """O access token vence no meio e a renovação recebe invalid_grant: nada mais é lido."""
    relogio = Relogio(AGORA)
    conectar_google(engine, AGORA)
    coletor = montar_coletor(engine, fake.transporte(), relogio, config=_config())

    def revogar(n: int) -> None:
        if n == 4:
            fake.token_modo = "invalid_grant"
            fake.chamadas_token += 1  # o access token em uso deixa de valer (401)

    fake.ao_chamar = revogar
    res = coletor.ciclo()
    assert res.status == "desconectado"
    dados_ate_revogar = fake.chamadas_dados
    relogio.avancar(minutes=30)
    coletor.ciclo()
    assert fake.chamadas_dados == dados_ate_revogar


# --------------------------------------------------------------------------- Outras falhas


def test_401_renova_uma_vez_e_repete(engine: sa.Engine, fake: FakeGoogle) -> None:
    relogio = Relogio(AGORA)
    conectar_google(engine, AGORA)
    fake.respostas_injetadas.append(responder(401))
    res = montar_coletor(
        engine,
        fake.transporte(),
        relogio,
        config=_config(tipos=("daily-oxygen-saturation",), tipos_rollup=()),
    ).ciclo(max_janelas_carga=0, reconciliar=False)
    assert res.status == "ok"
    assert fake.chamadas_token == 2
    assert contar(engine, e.records) > 0


def test_429_respeita_retry_after(engine: sa.Engine, fake: FakeGoogle) -> None:
    relogio = Relogio(AGORA)
    conectar_google(engine, AGORA)
    esperas: list[float] = []
    fake.respostas_injetadas.append(responder(429, **{"Retry-After": "7"}))
    res = montar_coletor(
        engine,
        fake.transporte(),
        relogio,
        config=_config(tipos=("daily-oxygen-saturation",), tipos_rollup=()),
        esperas=esperas,
    ).ciclo(max_janelas_carga=0, reconciliar=False)
    assert res.status == "ok"
    assert esperas == [7.0]


def test_5xx_persistente_registra_erro_e_o_ciclo_seguinte_retoma(
    engine: sa.Engine, fake: FakeGoogle
) -> None:
    relogio = Relogio(AGORA)
    conectar_google(engine, AGORA)
    esperas: list[float] = []
    config = _config(tipos=("daily-oxygen-saturation", "sleep"), tipos_rollup=())

    def sono_fora_do_ar(request: httpx.Request) -> httpx.Response | None:
        if "/dataTypes/sleep/" in request.url.path:
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}})
        return None

    fake.respostas_injetadas.extend([sono_fora_do_ar] * 5)  # as 5 tentativas do cliente
    coletor = montar_coletor(engine, fake.transporte(), relogio, config=config, esperas=esperas)
    res = coletor.ciclo(max_janelas_carga=0, reconciliar=False)
    assert res.status == "com_erros"
    assert set(res.erros) == {"pontos:sleep"}
    assert len(esperas) == 5 and all(0 < s <= 61 for s in esperas)  # backoff com jitter
    with engine.connect() as con:
        sono = repo.estado(con, "pontos:sleep")
        peso = repo.estado(con, "pontos:daily-oxygen-saturation")
    assert sono.incremental_cursor is None and sono.last_error
    assert peso.incremental_cursor == AGORA  # o outro tipo seguiu
    assert contar(engine, e.records, e.records.c.record_type == "daily-oxygen-saturation") > 0

    relogio.avancar(minutes=30)
    res = coletor.ciclo(max_janelas_carga=0, reconciliar=False)
    assert res.status == "ok"
    with engine.connect() as con:
        sono = repo.estado(con, "pontos:sleep")
    assert sono.incremental_cursor == relogio.agora and sono.last_error is None
    assert contar(engine, e.records, e.records.c.record_type == "sleep") > 0


def test_campo_desconhecido_vai_para_o_payload(engine: sa.Engine, fake: FakeGoogle) -> None:
    relogio = Relogio(AGORA)
    conectar_google(engine, AGORA)
    for p in fake.pontos["weight"]:
        p["weight"]["campoQueAindaNaoExiste"] = {"x": 1}
        p["outroCampoNovo"] = "sim"
    montar_coletor(
        engine, fake.transporte(), relogio, config=_config(tipos=("weight",), tipos_rollup=())
    ).ciclo(max_janelas_carga=None)
    with engine.connect() as con:
        payloads = list(con.scalars(sa.select(e.records.c.payload)))
    assert payloads
    assert all(
        p["weight"]["campoQueAindaNaoExiste"] == {"x": 1} and p["outroCampoNovo"] == "sim"
        for p in payloads
    )


def test_24_horas_sem_dado_novo_gera_alerta_uma_vez(engine: sa.Engine, fake: FakeGoogle) -> None:
    relogio = Relogio(AGORA)
    aviso = NotificadorMemoria()
    _coletar_tudo(engine, fake, relogio, notificador=aviso)
    coletor = montar_coletor(
        engine, fake.transporte(), relogio, notificador=aviso, config=_config()
    )
    relogio.avancar(hours=23)
    assert ALERTA_SEM_DADOS not in coletor.ciclo().alertas
    relogio.avancar(hours=2)
    assert coletor.ciclo().alertas == [ALERTA_SEM_DADOS]
    relogio.avancar(minutes=30)
    coletor.ciclo()
    assert [k for k, _ in aviso.enviados] == [ALERTA_SEM_DADOS]
    assert "celular" in aviso.enviados[0][1]

    # Chega dado novo: o alerta fecha sozinho.
    novo = dict(fake.pontos["weight"][-1])
    novo["weight"] = dict(novo["weight"]) | {"weightGrams": 71_234}
    novo["weight"]["sampleTime"] = dict(novo["weight"]["sampleTime"]) | {
        "physicalTime": (relogio.agora - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    }
    fake.pontos["weight"].append(novo)
    relogio.avancar(minutes=30)
    coletor.ciclo()
    assert contar(engine, e.alerts, e.alerts.c.resolved_at.is_(None)) == 0


def test_duas_coletas_ao_mesmo_tempo_a_segunda_desiste(engine: sa.Engine, fake: FakeGoogle) -> None:
    relogio = Relogio(AGORA)
    conectar_google(engine, AGORA)
    coletor = montar_coletor(engine, fake.transporte(), relogio, config=_config())
    with engine.connect() as outra:
        outra.execute(sa.text("SELECT pg_advisory_lock(7301265001)"))
        assert coletor.ciclo().status == "ocupado"
        outra.execute(sa.text("SELECT pg_advisory_unlock(7301265001)"))
    assert fake.chamadas == 0


def test_sem_credencial_nao_chama_o_google(engine: sa.Engine, fake: FakeGoogle) -> None:
    res = montar_coletor(engine, fake.transporte(), Relogio(AGORA), config=_config()).ciclo()
    assert res.status == "desconectado"
    assert fake.chamadas == 0
