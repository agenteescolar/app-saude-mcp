"""As 8 ferramentas do MCP sobre 14 dias sintéticos: lista, esquemas e respostas."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import jsonschema  # type: ignore[import-untyped]
import pytest
import sqlalchemy as sa
from mcp.client import Client

from apoio import Relogio, conectar_google, montar_coletor
from app_saude_mcp import db
from app_saude_mcp.config import ConfigColeta
from app_saude_mcp.db import esquema as e
from app_saude_mcp.servidor.ferramentas import criar_mcp
from fake_google import FakeGoogle, gerar

AGORA = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
FUSO = "America/Sao_Paulo"
ORDEM = [
    "get_sync_status",
    "list_metrics",
    "get_daily_summary",
    "get_timeseries",
    "get_sleep",
    "get_workouts",
    "compare_periods",
    "get_records",
]
ESCRITA = ["registrar_refeicao", "apagar_refeicao"]


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def banco(url_banco: str) -> Iterator[sa.Engine]:
    """Uma coleta sintética para o módulo inteiro (as ferramentas só leem)."""
    eng = db.criar_engine(url_banco)
    nomes = ", ".join(t.name for t in e.metadata.sorted_tables)
    with eng.begin() as con:
        con.execute(sa.text(f"TRUNCATE {nomes} RESTART IDENTITY CASCADE"))
    fake = FakeGoogle(*gerar(14, ate=date(2026, 12, 16), semente=11))
    relogio = Relogio(AGORA)
    conectar_google(eng, relogio.agora)
    res = montar_coletor(
        eng, fake.transporte(), relogio, config=ConfigColeta(data_inicial=date(2026, 12, 1))
    ).ciclo(max_janelas_carga=None)
    assert res.status == "ok", res.erros
    yield eng
    eng.dispose()


async def _chamar(banco: sa.Engine, nome: str, **args: Any) -> Any:
    async with Client(criar_mcp(banco, FUSO)) as cliente:
        ferramentas = {t.name: t for t in (await cliente.list_tools()).tools}
        r = await cliente.call_tool(nome, args)
        if not r.is_error:
            jsonschema.validate(r.structured_content, ferramentas[nome].output_schema)
        return r


@pytest.mark.anyio
async def test_lista_em_ordem_fixa_so_leitura_e_com_esquema(banco: sa.Engine) -> None:
    async with Client(criar_mcp(banco, FUSO)) as cliente:
        ferramentas = (await cliente.list_tools()).tools
    assert [t.name for t in ferramentas] == ORDEM + ESCRITA
    for t in ferramentas:
        assert t.annotations
        if t.name in ESCRITA:
            assert t.annotations.read_only_hint is False
        else:
            assert t.annotations.read_only_hint is True
            assert t.annotations.open_world_hint is False
        assert t.output_schema and t.output_schema["type"] == "object"
        assert t.description and len(t.description) < 250


@pytest.mark.anyio
async def test_todas_respondem_e_passam_no_output_schema(banco: sa.Engine) -> None:
    chamadas: dict[str, dict[str, Any]] = {
        "get_sync_status": {},
        "list_metrics": {},
        "get_daily_summary": {"start_date": "2026-12-08", "end_date": "2026-12-10"},
        "get_timeseries": {"metric": "heart_rate", "start": "2026-12-10", "end": "2026-12-10"},
        "get_sleep": {"start_date": "2026-12-08", "end_date": "2026-12-10"},
        "get_workouts": {"start_date": "2026-12-01", "end_date": "2026-12-15"},
        "compare_periods": {
            "metric": "steps",
            "period_a_start": "2026-12-02",
            "period_a_end": "2026-12-08",
            "period_b_start": "2026-12-09",
            "period_b_end": "2026-12-15",
        },
        "get_records": {"record_type": "steps", "start": "2026-12-10", "end": "2026-12-10"},
    }
    assert list(chamadas) == ORDEM
    for nome, args in chamadas.items():
        r = await _chamar(banco, nome, **args)
        assert not r.is_error, (nome, r.content)
        sc = r.structured_content
        assert sc["timezone"] == FUSO and sc["data_as_of"], nome
        assert r.content[0].text.startswith(nome)
    with banco.connect() as con:
        auditados = con.scalars(sa.select(e.audit_log.c.tool).order_by(e.audit_log.c.id)).all()
    assert auditados[-8:] == ORDEM


@pytest.mark.anyio
async def test_passos_de_um_dia_sao_o_total_desduplicado(banco: sa.Engine) -> None:
    r = await _chamar(
        banco,
        "get_daily_summary",
        start_date="2026-12-10",
        end_date="2026-12-10",
        metrics=["steps"],
    )
    with banco.connect() as con:
        esperado = con.scalar(
            sa.select(e.daily_summary.c.value).where(
                e.daily_summary.c.day == date(2026, 12, 10), e.daily_summary.c.metric == "steps"
            )
        )
    assert r.structured_content["rows"] == [
        {"date": "2026-12-10", "metric": "steps", "value": esperado, "unit": "count"}
    ]
    assert r.structured_content["missing_days"] == []


@pytest.mark.anyio
async def test_status_mostra_o_registro_mais_recente_de_cada_fluxo(banco: sa.Engine) -> None:
    r = await _chamar(banco, "get_sync_status")
    fluxos = {f["data_type"]: f for f in r.structured_content["streams"]}
    with banco.connect() as con:
        ultimo = con.scalar(
            sa.select(sa.func.max(e.records.c.ref_time)).where(e.records.c.record_type == "steps")
        )
    assert ultimo is not None
    assert fluxos["pontos:steps"]["latest_record_at"] == ultimo.astimezone(UTC).isoformat()
    assert fluxos["rollup:steps"]["latest_record_at"] == ultimo.astimezone(UTC).isoformat()


@pytest.mark.anyio
async def test_falta_de_dado_aparece_em_missing_days(banco: sa.Engine) -> None:
    r = await _chamar(banco, "get_daily_summary", start_date="2026-11-28", end_date="2026-12-02")
    assert r.structured_content["missing_days"][:3] == ["2026-11-28", "2026-11-29", "2026-11-30"]


@pytest.mark.anyio
async def test_series_de_fc_e_passos(banco: sa.Engine) -> None:
    r = await _chamar(
        banco,
        "get_timeseries",
        metric="heart_rate",
        start="2026-12-10",
        end="2026-12-10",
        bucket="1h",
    )
    pontos = r.structured_content["points"]
    assert len(pontos) == 24 and pontos[0]["start"] == "2026-12-10T00:00:00-03:00"
    assert sum(p["count"] for p in pontos) == 144
    r = await _chamar(
        banco,
        "get_timeseries",
        metric="heart_rate",
        start="2026-12-09",
        end="2026-12-10",
        bucket="1d",
    )
    assert [p["start"] for p in r.structured_content["points"]] == ["2026-12-09", "2026-12-10"]
    r = await _chamar(
        banco, "get_timeseries", metric="steps", start="2026-12-10", end="2026-12-10", bucket="1h"
    )
    assert len(r.structured_content["points"]) == 24 and r.structured_content["note"]
    r = await _chamar(
        banco, "get_timeseries", metric="steps", start="2026-12-09", end="2026-12-10", bucket="1d"
    )
    assert len(r.structured_content["points"]) == 2


@pytest.mark.anyio
async def test_sono_e_treinos(banco: sa.Engine) -> None:
    r = await _chamar(banco, "get_sleep", start_date="2026-12-10", end_date="2026-12-10")
    (noite,) = r.structured_content["sessions"]
    assert noite["date"] == "2026-12-10" and noite["asleep_minutes"] == 465
    assert noite["minutes_by_stage"] == {"awake": 15, "deep": 90, "light": 210, "rem": 165}
    assert noite["start"] == "2026-12-09T23:00:00-03:00"
    r = await _chamar(banco, "get_workouts", start_date="2026-12-01", end_date="2026-12-15")
    treinos = r.structured_content["workouts"]
    assert treinos and all(t["exercise_type"] == "RUNNING" for t in treinos)
    assert treinos[0]["duration_minutes"] == 40.0 and treinos[0]["calories_kcal"] == 300
    assert treinos[0]["heart_rate_samples"] > 0 and treinos[0]["title"] == "Corrida"
    r = await _chamar(
        banco, "get_workouts", start_date="2026-12-01", end_date="2026-12-15", type="swimming"
    )
    assert r.structured_content["workouts"] == []


@pytest.mark.anyio
async def test_comparar_periodos(banco: sa.Engine) -> None:
    r = await _chamar(
        banco,
        "compare_periods",
        metric="sleep_minutes",
        period_a_start="2026-12-02",
        period_a_end="2026-12-08",
        period_b_start="2026-12-09",
        period_b_end="2026-12-15",
    )
    sc = r.structured_content
    assert sc["period_a"]["mean"] == 465 and sc["difference"] == 0
    assert sc["period_a"]["days_with_data"] == 7


@pytest.mark.anyio
async def test_registros_paginam_sem_repetir(banco: sa.Engine) -> None:
    vistos: list[str] = []
    cursor = None
    for _ in range(10):
        args: dict[str, Any] = {
            "record_type": "steps",
            "start": "2026-12-10",
            "end": "2026-12-10",
            "limit": 20,
        }
        if cursor:
            args["cursor"] = cursor
        r = await _chamar(banco, "get_records", **args)
        vistos += [x["id"] for x in r.structured_content["records"]]
        cursor = r.structured_content["next_cursor"]
        if not cursor:
            break
    assert len(vistos) == len(set(vistos)) > 48
    r = await _chamar(
        banco, "get_records", record_type="exercise", start="2026-12-01", end="2026-12-15"
    )
    assert r.structured_content["records"]


@pytest.mark.parametrize(
    ("nome", "args", "trecho"),
    [
        (
            "get_daily_summary",
            {"start_date": "2025-01-01", "end_date": "2026-12-01"},
            "máximo é 366",
        ),
        ("get_daily_summary", {"start_date": "ontem", "end_date": "2026-12-01"}, "AAAA-MM-DD"),
        (
            "get_daily_summary",
            {"start_date": "2026-12-01", "end_date": "2026-12-02", "metrics": ["passos"]},
            "list_metrics",
        ),
        (
            "get_timeseries",
            {"metric": "heart_rate", "start": "2026-09-01", "end": "2026-11-29", "bucket": "5m"},
            "use 1d",
        ),
        (
            "get_timeseries",
            {"metric": "weight", "start": "2026-12-01", "end": "2026-12-02"},
            "get_daily_summary",
        ),
        (
            "get_records",
            {"record_type": "steps", "start": "2026-12-01", "end": "2026-12-02", "limit": 900},
            "500",
        ),
        (
            "get_records",
            {"record_type": "steps", "start": "2026-12-01", "end": "2026-12-02", "cursor": "xx"},
            "cursor",
        ),
        ("get_sleep", {"start_date": "2026-12-05", "end_date": "2026-12-01"}, "troque"),
    ],
)
@pytest.mark.anyio
async def test_erro_de_parametro_volta_como_resultado_que_ensina(
    banco: sa.Engine, nome: str, args: dict[str, Any], trecho: str
) -> None:
    r = await _chamar(banco, nome, **args)
    assert r.is_error
    assert trecho in r.content[0].text
