"""Regras de escrita do coletor: reconciliação, versões, tabelas derivadas e resumo diário."""

from __future__ import annotations

import copy
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from apoio import Relogio, conectar_google, contar, montar_coletor
from app_saude_mcp.coletor import repositorio as repo
from app_saude_mcp.coletor.normalizar import normalizar_ponto, tipo_por_id
from app_saude_mcp.coletor.resumo import calcular_dia
from app_saude_mcp.config import ConfigColeta
from app_saude_mcp.db import esquema as e
from fake_google import FakeGoogle, _intervalo, gerar

AGORA = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
FUSO = "America/Sao_Paulo"


@pytest.fixture
def fake() -> FakeGoogle:
    return FakeGoogle(*gerar(14, ate=date(2026, 12, 16), semente=11))


def _config(**kw: Any) -> ConfigColeta:
    return ConfigColeta(**({"data_inicial": date(2026, 12, 1)} | kw))


def _coletar(engine: sa.Engine, fake: FakeGoogle, relogio: Relogio) -> None:
    conectar_google(engine, relogio.agora)
    res = montar_coletor(engine, fake.transporte(), relogio, config=_config()).ciclo(
        max_janelas_carga=None
    )
    assert res.status == "ok", res.erros


def _resumo(engine: sa.Engine, dia: date) -> dict[str, float]:
    with engine.connect() as con:
        return {
            r.metric: r.value
            for r in con.execute(sa.select(e.daily_summary).where(e.daily_summary.c.day == dia))
        }


def test_resumo_diario_usa_o_rollup_e_conta_o_sono_no_dia_do_fim(
    engine: sa.Engine, fake: FakeGoogle
) -> None:
    _coletar(engine, fake, Relogio(AGORA))
    dia = date(2026, 12, 10)
    m = _resumo(engine, dia)
    # Passos: total desduplicado da API, não a soma das duas fontes.
    rollup = fake._rollup(
        "steps",
        {
            "range": {
                "start": {"date": {"year": 2026, "month": 12, "day": 10}},
                "end": {"date": {"year": 2026, "month": 12, "day": 11}},
            }
        },
    )
    assert m["steps"] == float(rollup["rollupDataPoints"][0]["steps"]["countSum"])
    with engine.connect() as con:
        bruto = sum(
            int(p["steps"]["count"])
            for p in con.scalars(
                sa.select(e.records.c.payload).where(e.records.c.record_type == "steps")
            )
            if p["steps"]["interval"]["civilStartTime"]["date"]
            == {"year": 2026, "month": 12, "day": 10}
        )
    assert bruto > m["steps"]  # a soma crua conta passos repetidos
    assert m["total_calories"] == pytest.approx(fake.calorias[dia])
    assert m["sleep_minutes"] == 465 and m["sleep_sessions"] == 1
    assert m["heart_rate_samples"] == 144
    assert 52 <= m["heart_rate_min"] <= m["heart_rate_avg"] <= m["heart_rate_max"] <= 150
    assert "spo2_avg" in m


def test_reconciliacao_apaga_corrige_e_recalcula(engine: sa.Engine, fake: FakeGoogle) -> None:
    relogio = Relogio(AGORA)
    _coletar(engine, fake, relogio)
    dia = date(2026, 12, 14)
    antes = _resumo(engine, dia)

    # Some uma noite inteira de sono e muda uma amostra de FC do mesmo dia.
    sono = next(p for p in fake.pontos["sleep"] if p["name"].endswith(dia.isoformat()))
    fake.pontos["sleep"].remove(sono)
    alvo = next(
        p
        for p in fake.pontos["heart-rate"]
        if p["heartRate"]["sampleTime"]["physicalTime"] == "2026-12-14T15:00:00Z"
    )
    alvo["heartRate"]["beatsPerMinute"] = "199"

    relogio.avancar(hours=25)
    res = montar_coletor(engine, fake.transporte(), relogio, config=_config()).ciclo(
        max_janelas_carga=0
    )
    assert res.apagados == 1

    with engine.connect() as con:
        apagado = con.execute(
            sa.select(e.records.c.deleted_at).where(e.records.c.provider_record_id == sono["name"])
        ).scalar_one()
        estagios = con.scalar(
            sa.select(sa.func.count())
            .select_from(e.sleep_stages)
            .where(e.sleep_stages.c.provider_record_id == sono["name"])
        )
    assert apagado is not None and estagios == 0
    depois = _resumo(engine, dia)
    assert "sleep_minutes" in antes and "sleep_minutes" not in depois
    assert depois["heart_rate_max"] == 199

    # O ponto volta: a linha é restaurada.
    fake.pontos["sleep"].append(sono)
    relogio.avancar(hours=25)
    montar_coletor(engine, fake.transporte(), relogio, config=_config()).ciclo(max_janelas_carga=0)
    assert _resumo(engine, dia)["sleep_minutes"] == antes["sleep_minutes"]


def test_reconciliacao_nao_apaga_tudo_se_a_api_devolver_vazio(
    engine: sa.Engine, fake: FakeGoogle
) -> None:
    relogio = Relogio(AGORA)
    _coletar(engine, fake, relogio)
    total = contar(engine, e.records, e.records.c.deleted_at.is_(None))
    fake.pontos["heart-rate"] = []
    relogio.avancar(hours=25)
    montar_coletor(engine, fake.transporte(), relogio, config=_config()).ciclo(max_janelas_carga=0)
    assert contar(engine, e.records, e.records.c.deleted_at.is_(None)) == total


def test_reconciliacao_so_uma_vez_por_dia(engine: sa.Engine, fake: FakeGoogle) -> None:
    relogio = Relogio(AGORA)
    _coletar(engine, fake, relogio)
    coletor = montar_coletor(engine, fake.transporte(), relogio, config=_config())
    relogio.avancar(hours=1)
    fake.pontos["sleep"].pop()
    assert coletor.ciclo(max_janelas_carga=0).apagados == 0  # incremental não apaga
    relogio.avancar(hours=24)
    assert coletor.ciclo(max_janelas_carga=0).apagados == 1


def _registro(sono: dict[str, Any]) -> Any:
    r = normalizar_ponto(tipo_por_id("sleep"), sono, FUSO)
    assert r is not None
    return r


def test_versao_mais_velha_nao_sobrescreve_a_mais_nova(engine: sa.Engine, fake: FakeGoogle) -> None:
    sono = fake.pontos["sleep"][0]
    nova = copy.deepcopy(sono)
    nova["sleep"]["summary"]["minutesAsleep"] = "400"
    nova["sleep"]["updateTime"] = "2026-12-20T00:00:00Z"
    velha = copy.deepcopy(sono)
    velha["sleep"]["summary"]["minutesAsleep"] = "300"
    velha["sleep"]["updateTime"] = "2026-12-19T00:00:00Z"
    with engine.begin() as con:
        repo.gravar_registros(con, [_registro(nova)], FUSO, AGORA)
        assert repo.gravar_registros(con, [_registro(velha)], FUSO, AGORA) == set()
        guardado = con.scalar(sa.select(e.records.c.payload))
    assert guardado is not None
    assert guardado["sleep"]["summary"]["minutesAsleep"] == "400"


def test_sono_que_muda_de_horario_recalcula_os_dois_dias(
    engine: sa.Engine, fake: FakeGoogle
) -> None:
    sono = fake.pontos["sleep"][0]
    with engine.begin() as con:
        dias1 = repo.gravar_registros(con, [_registro(sono)], FUSO, AGORA)
    movido = copy.deepcopy(sono)
    fim = datetime.fromisoformat(sono["sleep"]["interval"]["endTime"].replace("Z", "+00:00"))
    movido["sleep"]["interval"]["endTime"] = (fim + timedelta(days=2)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    movido["sleep"]["interval"].pop("civilEndTime")
    with engine.begin() as con:
        dias2 = repo.gravar_registros(con, [_registro(movido)], FUSO, AGORA)
    assert dias1 <= dias2
    assert max(dias2) > max(dias1)


def test_amostras_de_fc_e_estagios_derivados(engine: sa.Engine, fake: FakeGoogle) -> None:
    _coletar(engine, fake, Relogio(AGORA))
    assert contar(engine, e.heart_rate_samples) == len(fake.pontos["heart-rate"])
    assert contar(engine, e.sleep_stages) == 5 * len(fake.pontos["sleep"])
    with engine.connect() as con:
        origens = set(con.scalars(sa.select(e.records.c.data_origin).distinct()))
    assert any("com.exemplo.relogio" in o for o in origens)


def test_fc_do_treino_fica_amostra_por_amostra_e_cruza_com_a_sessao(
    engine: sa.Engine, fake: FakeGoogle
) -> None:
    """Zonas de esforço precisam de cada leitura do treino, sem média nem descarte."""
    treino = fake.pontos["exercise"][-1]
    inicio = datetime.fromisoformat(treino["exercise"]["interval"]["startTime"])
    modelo = fake.pontos["heart-rate"][0]
    densas = []
    for i in range(45 * 12):  # uma leitura a cada 5 segundos durante 45 minutos
        t = inicio + timedelta(seconds=5 * i)
        p = copy.deepcopy(modelo)
        p["heartRate"]["sampleTime"]["physicalTime"] = t.isoformat().replace("+00:00", "Z")
        p["heartRate"]["beatsPerMinute"] = str(100 + i % 80)
        densas.append(p)
    fake.pontos["heart-rate"] += densas

    _coletar(engine, fake, Relogio(AGORA))

    sessao = e.records.alias("sessao")
    fc = e.heart_rate_samples
    with engine.connect() as con:
        linhas = con.execute(
            sa.select(fc.c.time, fc.c.bpm)
            .join(
                sessao,
                sa.and_(fc.c.time >= sessao.c.start_time, fc.c.time < sessao.c.end_time),
            )
            .where(
                sessao.c.record_type == "exercise",
                sessao.c.provider_record_id == treino["name"],
            )
            .order_by(fc.c.time)
        ).all()
    guardadas = {linha.time: linha.bpm for linha in linhas}
    for i in range(45 * 12):
        assert guardadas[inicio + timedelta(seconds=5 * i)] == 100 + i % 80


def test_intervalo_em_andamento_que_cresce_continua_uma_linha_so(
    engine: sa.Engine, fake: FakeGoogle
) -> None:
    """O celular estica o fim de um intervalo de passos a cada sincronização.

    Visto no aparelho real em 16/12/2026: cada versão virava uma linha nova.
    """
    relogio = Relogio(AGORA)
    _coletar(engine, fake, relogio)
    ultimo = max(fake.pontos["steps"], key=lambda p: p["steps"]["interval"]["endTime"])
    linhas = contar(engine, e.records)
    ativas = contar(engine, e.records, e.records.c.deleted_at.is_(None))

    for _ in range(3):
        intervalo = ultimo["steps"]["interval"]
        t0 = datetime.fromisoformat(intervalo["startTime"])
        t1 = datetime.fromisoformat(intervalo["endTime"]) + timedelta(minutes=3)
        ultimo["steps"]["interval"] = _intervalo(t0, t1)
        ultimo["steps"]["count"] = str(int(ultimo["steps"]["count"]) + 10)
        relogio.avancar(minutes=20)
        res = montar_coletor(engine, fake.transporte(), relogio, config=_config()).ciclo(
            max_janelas_carga=0
        )
        assert res.status == "ok", res.erros
        assert contar(engine, e.records) == linhas
        assert contar(engine, e.records, e.records.c.deleted_at.is_(None)) == ativas

    with engine.connect() as con:
        fim = con.scalar(
            sa.select(e.records.c.end_time).where(
                e.records.c.record_type == "steps", e.records.c.start_time == t0
            )
        )
    assert fim == t1


def test_mesmo_inicio_e_fonte_na_mesma_leitura_fica_a_versao_mais_longa(
    engine: sa.Engine, fake: FakeGoogle
) -> None:
    ponto = copy.deepcopy(
        max(fake.pontos["steps"], key=lambda p: p["steps"]["interval"]["endTime"])
    )
    intervalo = ponto["steps"]["interval"]
    t0 = datetime.fromisoformat(intervalo["startTime"])
    t1 = datetime.fromisoformat(intervalo["endTime"]) + timedelta(minutes=5)
    ponto["steps"]["interval"] = _intervalo(t0, t1)
    fake.pontos["steps"].append(ponto)
    _coletar(engine, fake, Relogio(AGORA))
    with engine.connect() as con:
        fins = list(
            con.scalars(
                sa.select(e.records.c.end_time).where(
                    e.records.c.record_type == "steps", e.records.c.start_time == t0
                )
            )
        )
    assert len(fins) == len({f for f in fins})  # outras fontes podem começar junto
    assert t1 in fins and datetime.fromisoformat(intervalo["endTime"]) not in fins


def _soma_crua(engine: sa.Engine, tipo: str, campo: str, sub: str, pacote: str, dia: date) -> float:
    with engine.connect() as con:
        return sum(
            float(p[campo][sub])
            for p, origem in con.execute(
                sa.select(e.records.c.payload, e.records.c.data_origin).where(
                    e.records.c.record_type == tipo
                )
            )
            if origem.split("/")[1] == pacote
            and p[campo]["interval"]["civilStartTime"]["date"]
            == {"year": dia.year, "month": dia.month, "day": dia.day}
        )


def test_fonte_preferida_vale_para_passos_quando_tem_dado(
    engine: sa.Engine, fake: FakeGoogle
) -> None:
    dia = date(2026, 12, 10)
    relogio = Relogio(AGORA)
    conectar_google(engine, relogio.agora)
    config = _config(fonte_preferida="com.exemplo.celular")
    res = montar_coletor(engine, fake.transporte(), relogio, config=config).ciclo(
        max_janelas_carga=None
    )
    assert res.status == "ok", res.erros
    m = _resumo(engine, dia)
    # O celular grava passos (em parte do dia) e nenhuma distância.
    passos = _soma_crua(engine, "steps", "steps", "count", "com.exemplo.celular", dia)
    assert passos > 0 and m["steps"] == passos
    rollup = fake._rollup(
        "distance",
        {
            "range": {
                "start": {"date": {"year": 2026, "month": 12, "day": 10}},
                "end": {"date": {"year": 2026, "month": 12, "day": 11}},
            }
        },
    )
    mm = float(rollup["rollupDataPoints"][0]["distance"]["millimetersSum"])
    assert m["distance"] == pytest.approx(mm / 1000)
    assert m["total_calories"] == pytest.approx(fake.calorias[dia])


def test_fonte_preferida_nao_vale_para_distancia(engine: sa.Engine, fake: FakeGoogle) -> None:
    # Mesmo quando o app grava distância, ela pode ser só a dos exercícios: vale a da Google.
    dia = date(2026, 12, 10)
    relogio = Relogio(AGORA)
    conectar_google(engine, relogio.agora)
    config = _config(fonte_preferida="com.exemplo.relogio")
    montar_coletor(engine, fake.transporte(), relogio, config=config).ciclo(max_janelas_carga=None)
    mm = _soma_crua(engine, "distance", "distance", "millimeters", "com.exemplo.relogio", dia)
    assert mm > 0
    # Um total da Google diferente do registro do app mostra de onde vem o número.
    with engine.begin() as con:
        con.execute(
            e.daily_rollups.update()
            .where(e.daily_rollups.c.data_type == "distance", e.daily_rollups.c.day == dia)
            .values(payload={"distance": {"millimetersSum": str(mm + 5000)}})
        )
        m = calcular_dia(con, dia, config.fuso, fonte_preferida="com.exemplo.relogio")
    assert m["distance"] == (round((mm + 5000) / 1000, 3), "m")
    assert m["steps"][0] == _soma_crua(
        engine, "steps", "steps", "count", "com.exemplo.relogio", dia
    )
