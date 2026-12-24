"""Gravar e apagar refeições no Google Health (ADR 0007), contra uma API falsa."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from typing import Any

import jsonschema  # type: ignore[import-untyped]
import pytest
import sqlalchemy as sa
from mcp.client import Client
from mcp.server.auth.provider import AccessToken

from app_saude_mcp.db import esquema as e
from app_saude_mcp.fase0 import google_health as gh
from app_saude_mcp.servidor import ferramentas
from app_saude_mcp.servidor import refeicoes as rf
from fake_escrita import FUSO, FakeEscrita, acesso, conectar

AGORA = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)


def _refeicao(**mudar: Any) -> rf.Refeicao:
    base: dict[str, Any] = {
        "chave": "2026-12-24_1230_arroz-e-feijao",
        "data": "2026-12-24",
        "hora": "12:30",
        "nome": "Arroz e feijão",
        "kcal": 420,
        "carboidratos_g": 70,
        "gorduras_g": 6.5,
        "proteinas_g": 15,
        "quantidade": "1 prato",
    }
    base.update(mudar)
    return rf.Refeicao(**base)


@pytest.fixture
def fake(engine: sa.Engine) -> FakeEscrita:
    conectar(engine, AGORA)
    return FakeEscrita()


def _linhas(engine: sa.Engine) -> list[Any]:
    with engine.connect() as con:
        return list(con.execute(sa.select(e.google_refeicoes)).all())


# ---------------------------------------------------------------------- o ponto enviado


def test_monta_comida_anonima_com_fuso_e_tipo_pela_hora() -> None:
    ponto, inicio, exibido = rf.montar_ponto(_refeicao(), FUSO)
    log = ponto["nutritionLog"]
    assert log["interval"] == {
        "startTime": "2026-12-24T15:30:00Z",
        "endTime": "2026-12-24T15:45:00Z",
        "startUtcOffset": "-10800s",
        "endUtcOffset": "-10800s",
    }
    assert exibido == log["foodDisplayName"] == "Arroz e feijão (1 prato)"
    assert log["mealType"] == "LUNCH"
    assert log["energy"] == {"kcal": 420.0}
    assert log["totalCarbohydrate"] == {"grams": 70.0}
    assert log["totalFat"] == {"grams": 6.5}
    assert log["nutrients"] == [{"nutrient": "PROTEIN", "quantity": {"grams": 15.0}}]
    assert inicio.isoformat() == "2026-12-24T12:30:00-03:00"


def test_campos_opcionais_ficam_de_fora() -> None:
    ponto, _, exibido = rf.montar_ponto(
        _refeicao(carboidratos_g=None, gorduras_g=None, proteinas_g=None, quantidade=None), FUSO
    )
    assert set(ponto["nutritionLog"]) == {"interval", "foodDisplayName", "mealType", "energy"}
    assert exibido == "Arroz e feijão"


@pytest.mark.parametrize(
    ("hora", "refeicao", "tipo"),
    [
        ("07:10", None, "BREAKFAST"),
        ("10:45", None, "BEFORE_LUNCH"),
        ("13:00", None, "LUNCH"),
        ("16:00", None, "BEFORE_DINNER"),
        ("20:00", None, "DINNER"),
        ("23:30", None, "AFTER_DINNER"),
        ("02:00", None, "AFTER_DINNER"),
        ("16:00", "jantar", "DINNER"),
        ("09:00", "Lanche da manhã", "BEFORE_LUNCH"),
        ("09:00", "lanche", "SNACK"),
    ],
)
def test_tipo_de_refeicao(hora: str, refeicao: str | None, tipo: str) -> None:
    ponto, _, _ = rf.montar_ponto(_refeicao(hora=hora, refeicao=refeicao), FUSO)
    assert ponto["nutritionLog"]["mealType"] == tipo


@pytest.mark.parametrize(
    "mudar",
    [
        {"data": "24/12/2026"},
        {"hora": "25:00"},
        {"hora": "meio-dia"},
        {"nome": "   "},
        {"kcal": -1},
        {"proteinas_g": 200_000},
        {"refeicao": "brunch"},
        {"nome": "x" * 130},
    ],
)
def test_recusa_valores_invalidos(mudar: dict[str, Any]) -> None:
    with pytest.raises(rf.ErroRefeicao):
        rf.montar_ponto(_refeicao(**mudar), FUSO)


def test_chave_padrao_no_formato_do_painel() -> None:
    assert (
        rf.chave_padrao("2026-12-24", "7:05", "Pão de queijo!") == "2026-12-24_0705_pao-de-queijo"
    )


# ---------------------------------------------------------------------- registrar e apagar


def test_registra_guarda_o_nome_e_nao_duplica(engine: sa.Engine, fake: FakeEscrita) -> None:
    r1 = rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    assert r1.status == "criada" and r1.google_data_point
    assert len(fake.pontos) == 1
    (linha,) = _linhas(engine)
    assert linha.estado == "gravada" and linha.data_point == r1.google_data_point

    r2 = rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    assert r2.status == "ja_registrada" and r2.google_data_point == r1.google_data_point
    assert fake.chamadas == ["criar"]
    assert len(fake.pontos) == 1


def test_valores_novos_substituem(engine: sa.Engine, fake: FakeEscrita) -> None:
    r1 = rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    r2 = rf.registrar(engine, acesso(fake), FUSO, _refeicao(kcal=380))
    assert r2.status == "substituida" and r2.google_data_point != r1.google_data_point
    assert r2.google_data_point and list(fake.pontos) == [r2.google_data_point]
    assert fake.pontos[r2.google_data_point]["nutritionLog"]["energy"] == {"kcal": 380.0}
    assert fake.chamadas == ["criar", "apagar", "criar"]


def test_apagar(engine: sa.Engine, fake: FakeEscrita) -> None:
    r1 = rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    r2 = rf.apagar(engine, acesso(fake), FUSO, r1.id_refeicao)
    assert r2.status == "apagada" and r2.google_data_point == r1.google_data_point
    assert fake.pontos == {} and _linhas(engine) == []
    assert rf.apagar(engine, acesso(fake), FUSO, r1.id_refeicao).status == "nao_encontrada"
    # depois de apagada, registrar de novo cria outra
    assert rf.registrar(engine, acesso(fake), FUSO, _refeicao()).status == "criada"


def test_falha_do_google_nao_marca_como_gravada(engine: sa.Engine, fake: FakeEscrita) -> None:
    fake.falhas["criar"] = 1
    with pytest.raises(gh.ErroGoogle):
        rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    (linha,) = _linhas(engine)
    assert linha.estado == "pendente" and linha.data_point is None
    r = rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    assert r.status == "criada" and len(fake.pontos) == 1


def test_queda_depois_de_criar_nao_duplica(engine: sa.Engine, fake: FakeEscrita) -> None:
    fake.cair_depois_de_criar = True
    with pytest.raises(KeyboardInterrupt):
        rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    assert len(fake.pontos) == 1
    r = rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    assert r.status == "ja_registrada" and r.google_data_point in fake.pontos
    assert len(fake.pontos) == 1
    assert fake.chamadas == ["criar", "listar"]
    (linha,) = _linhas(engine)
    assert linha.estado == "gravada"


def test_queda_e_valores_novos_apagam_o_orfao(engine: sa.Engine, fake: FakeEscrita) -> None:
    fake.cair_depois_de_criar = True
    with pytest.raises(KeyboardInterrupt):
        rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    r = rf.registrar(engine, acesso(fake), FUSO, _refeicao(kcal=300))
    assert r.status == "substituida"
    assert list(fake.pontos) == [r.google_data_point]


def test_operacao_sem_resposta_fica_pendente_e_recupera(
    engine: sa.Engine, fake: FakeEscrita
) -> None:
    fake.concluir = False
    assert rf.registrar(engine, acesso(fake), FUSO, _refeicao()).status == "pendente"
    fake.concluir = True
    r = rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    assert r.status == "ja_registrada" and len(fake.pontos) == 1


def test_duas_chamadas_ao_mesmo_tempo_criam_um_ponto(engine: sa.Engine, fake: FakeEscrita) -> None:
    resultados: list[str] = []
    barreira = threading.Barrier(4)

    def chamar() -> None:
        barreira.wait()
        resultados.append(rf.registrar(engine, acesso(fake), FUSO, _refeicao()).status)

    threads = [threading.Thread(target=chamar) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(resultados) == ["criada", "ja_registrada", "ja_registrada", "ja_registrada"]
    assert len(fake.pontos) == 1


def test_sem_permissao_de_escrita_no_google(engine: sa.Engine) -> None:
    conectar(engine, AGORA, com_escrita=False)
    fake = FakeEscrita()
    with pytest.raises(rf.ErroRefeicao, match="/admin"):
        rf.registrar(engine, acesso(fake), FUSO, _refeicao())
    assert fake.chamadas == []


def test_google_desconectado(engine: sa.Engine) -> None:
    with pytest.raises(rf.ErroRefeicao, match="conectado"):
        rf.registrar(engine, acesso(FakeEscrita()), FUSO, _refeicao())


def test_chave_invalida(engine: sa.Engine, fake: FakeEscrita) -> None:
    with pytest.raises(rf.ErroRefeicao, match="id_refeicao"):
        rf.registrar(engine, acesso(fake), FUSO, _refeicao(chave="com espaço"))


# ---------------------------------------------------------------------- pelo MCP


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _token(escopos: list[str]) -> AccessToken:
    return AccessToken(token="t", client_id="cliente-teste", scopes=escopos, expires_at=None)


@pytest.mark.anyio
async def test_mcp_exige_escopo_de_escrita(
    engine: sa.Engine, fake: FakeEscrita, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ferramentas, "get_access_token", lambda: _token(["health:read"]))
    async with Client(ferramentas.criar_mcp(engine, FUSO, acesso_google=acesso(fake))) as c:
        r = await c.call_tool(
            "registrar_refeicao",
            {"data": "2026-12-24", "hora": "12:30", "nome": "Arroz", "kcal": 200},
        )
    assert r.is_error
    assert "só tem permissão de leitura" in r.content[0].text  # type: ignore[union-attr]
    assert fake.chamadas == []


@pytest.mark.anyio
async def test_mcp_registra_e_apaga(
    engine: sa.Engine, fake: FakeEscrita, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ferramentas, "get_access_token", lambda: _token(["health:read", "nutrition:write"])
    )
    args = {
        "data": "2026-12-24",
        "hora": "19:40",
        "nome": "Omelete",
        "kcal": 310,
        "proteinas_g": 21,
        "quantidade": "3 ovos",
        "id_refeicao": "2026-12-24_1940_omelete",
    }
    async with Client(ferramentas.criar_mcp(engine, FUSO, acesso_google=acesso(fake))) as c:
        esquemas = {t.name: t for t in (await c.list_tools()).tools}
        r = await c.call_tool("registrar_refeicao", args)
        assert not r.is_error, r.content
        jsonschema.validate(r.structured_content, esquemas["registrar_refeicao"].output_schema)
        assert r.structured_content is not None
        assert r.structured_content["status"] == "criada"
        assert r.structured_content["meal_type"] == "DINNER"
        r = await c.call_tool("registrar_refeicao", args)
        assert r.structured_content and r.structured_content["status"] == "ja_registrada"
        r = await c.call_tool("apagar_refeicao", {"id_refeicao": args["id_refeicao"]})
        assert r.structured_content and r.structured_content["status"] == "apagada"
        r = await c.call_tool("registrar_refeicao", {**args, "kcal": -5})
        assert r.is_error
    assert fake.pontos == {}
    with engine.connect() as con:
        auditoria = con.execute(
            sa.select(e.audit_log.c.tool, e.audit_log.c.status, e.audit_log.c.params).order_by(
                e.audit_log.c.id
            )
        ).all()
    assert [(a.tool, a.status) for a in auditoria][:3] == [
        ("registrar_refeicao", "criada"),
        ("registrar_refeicao", "ja_registrada"),
        ("apagar_refeicao", "apagada"),
    ]
    # nada de nome de comida ou valores no audit_log
    for a in auditoria:
        assert "Omelete" not in str(a.params) and "310" not in str(a.params)


@pytest.mark.anyio
async def test_mcp_erro_do_google_vira_mensagem(
    engine: sa.Engine, fake: FakeEscrita, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ferramentas, "get_access_token", lambda: _token(["nutrition:write"]))
    fake.falhas["criar"] = 1
    async with Client(ferramentas.criar_mcp(engine, FUSO, acesso_google=acesso(fake))) as c:
        r = await c.call_tool(
            "registrar_refeicao",
            {"data": "2026-12-24", "hora": "08:00", "nome": "Café", "kcal": 5},
        )
    assert r.is_error
    assert "não vai" not in r.content[0].text  # type: ignore[union-attr]
    assert "sem duplicar" in r.content[0].text  # type: ignore[union-attr]
