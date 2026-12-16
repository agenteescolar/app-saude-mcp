"""Migrações, configuração, criptografia do token e normalização dos pontos."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext

from apoio import KEK_TESTE, Relogio, conectar_google, contar, montar_coletor
from app_saude_mcp import cripto, db
from app_saude_mcp.coletor import cli
from app_saude_mcp.coletor import repositorio as repo
from app_saude_mcp.coletor.normalizar import (
    PROVIDER,
    Janela,
    chave_composta,
    faixa_ref,
    filtro,
    normalizar_ponto,
    tipo_por_id,
)
from app_saude_mcp.config import ConfigColeta, ErroConfiguracao, url_do_banco
from app_saude_mcp.db import esquema as e
from fake_google import FakeGoogle, gerar

FUSO = "America/Sao_Paulo"


# --------------------------------------------------------------------------- Banco


def test_migracoes_vao_e_voltam_e_batem_com_o_esquema(url_banco: str) -> None:
    db.desfazer(url_banco, "base")
    eng = sa.create_engine(url_banco)
    with eng.connect() as con:
        assert not sa.inspect(con).has_table("records")
    db.migrar(url_banco)
    with eng.connect() as con:
        diferencas = compare_metadata(MigrationContext.configure(con), e.metadata)
    eng.dispose()
    assert diferencas == []


def test_migracao_0002_refaz_a_chave_e_junta_as_versoes_do_mesmo_ponto(url_banco: str) -> None:
    """Banco de antes da correção: três versões de um intervalo de passos, cada uma com
    uma chave que incluía o fim, e uma amostra de FC com tabela filha."""
    db.desfazer(url_banco, "0001")
    eng = sa.create_engine(url_banco)
    t0 = datetime(2026, 12, 16, 13, 0, tzinfo=UTC)
    fonte = {"platform": "HEALTH_CONNECT", "device": {"model": "sintetico"}}

    def velha(tipo: str, ini: datetime, fim: datetime) -> str:
        partes = [tipo, ini.isoformat(), fim.isoformat(), json.dumps(fonte, sort_keys=True)]
        return "k:" + hashlib.sha256("|".join(partes).encode()).hexdigest()[:40]

    def linha(chave: str, tipo: str, fim: datetime | None, apagada: bool) -> dict[str, Any]:
        return {
            "provider": PROVIDER,
            "provider_record_id": chave,
            "record_type": tipo,
            "start_time": t0,
            "end_time": fim,
            "ref_time": t0,
            "payload": {"dataSource": fonte},
            "payload_hash": chave,
            "deleted_at": t0 if apagada else None,
        }

    fins = [t0 + timedelta(minutes=m) for m in (5, 10, 15)]
    passos = [linha(velha("steps", t0, f), "steps", f, i == 0) for i, f in enumerate(fins)]
    fc = linha(velha("heart-rate", t0, t0), "heart-rate", None, False)
    sono = linha("nome-da-api", "sleep", fins[0], False)
    existentes = set(sa.inspect(eng).get_table_names())
    nomes = ", ".join(t.name for t in e.metadata.sorted_tables if t.name in existentes)
    try:
        with eng.begin() as con:
            con.execute(sa.text(f"TRUNCATE {nomes} CASCADE"))
            con.execute(sa.insert(e.records), [*passos, fc, sono])
            con.execute(
                sa.insert(e.heart_rate_samples).values(
                    provider=PROVIDER, provider_record_id=fc["provider_record_id"], time=t0, bpm=70
                )
            )
        db.migrar(url_banco)
        with eng.connect() as con:
            chaves = {
                tipo: chave
                for tipo, chave in con.execute(
                    sa.select(e.records.c.record_type, e.records.c.provider_record_id)
                )
            }
            fim = con.scalar(
                sa.select(e.records.c.end_time).where(e.records.c.record_type == "steps")
            )
            amostra = con.scalar(sa.select(e.heart_rate_samples.c.provider_record_id))
            sujos = set(con.scalars(sa.select(e.dirty_days.c.day)))
        assert contar(eng, e.records) == 3
        assert fim == fins[-1]
        assert chaves["steps"] == chave_composta("steps", t0, t0, fonte)
        assert chaves["heart-rate"] == chave_composta("heart-rate", t0, t0, fonte) == amostra
        assert chaves["sleep"] == "nome-da-api"
        assert date(2026, 12, 16) in sujos
    finally:
        with eng.begin() as con:
            con.execute(sa.text(f"TRUNCATE {nomes} CASCADE"))
        eng.dispose()


def test_url_do_banco_aceita_os_formatos_da_hospedagem() -> None:
    assert (
        url_do_banco({"DATABASE_URL": "postgres://u:s@h:5432/b"})
        == "postgresql+psycopg://u:s@h:5432/b"
    )
    assert url_do_banco({"DATABASE_URL": "postgresql://u@h/b"}) == "postgresql+psycopg://u@h/b"
    assert url_do_banco({"DATABASE_URL": "postgresql+psycopg://h/b"}) == "postgresql+psycopg://h/b"
    with pytest.raises(ErroConfiguracao, match="DATABASE_URL"):
        url_do_banco({})
    with pytest.raises(ErroConfiguracao):
        url_do_banco({"DATABASE_URL": "sqlite:///x.db"})


def test_config_por_instalacao() -> None:
    c = ConfigColeta.do_ambiente(
        {
            "COLETA_TIPOS": "steps, sleep",
            "COLETA_DATA_INICIAL": "2025-01-01",
            "FUSO": "Europe/Lisbon",
            "FONTE_PREFERIDA": " com.sec.android.app.shealth ",
        }
    )
    assert c.tipos == ("steps", "sleep")
    assert c.fonte_preferida == "com.sec.android.app.shealth"
    assert c.data_inicial == date(2025, 1, 1)
    assert c.fuso == "Europe/Lisbon"
    assert ConfigColeta.do_ambiente({}) == ConfigColeta()
    with pytest.raises(ErroConfiguracao):
        ConfigColeta.do_ambiente({"COLETA_DATA_INICIAL": "ontem"})


# --------------------------------------------------------------------------- Cripto


def test_envelope_ida_e_volta_e_chave_errada() -> None:
    env = cripto.cifrar("refresh-sintetico", KEK_TESTE)
    assert b"refresh-sintetico" not in env.texto_cifrado + env.chave_de_dados_cifrada
    assert cripto.decifrar(env, KEK_TESTE) == "refresh-sintetico"
    outra = cripto.gerar_chave_mestra().encode()
    with pytest.raises(cripto.ErroCripto, match="conectar"):
        cripto.decifrar(env, outra)


def test_chave_mestra_do_ambiente() -> None:
    with pytest.raises(ErroConfiguracao, match="gerar-chave"):
        cripto.chave_mestra({})
    with pytest.raises(ErroConfiguracao, match="válida"):
        cripto.chave_mestra({"GOOGLE_TOKEN_KEK": "curta"})
    assert cripto.chave_mestra({"GOOGLE_TOKEN_KEK": KEK_TESTE.decode()}) == KEK_TESTE


def test_token_fica_cifrado_no_banco(engine: sa.Engine) -> None:
    conectar_google(engine, datetime(2026, 12, 16, tzinfo=UTC), token="refresh-sintetico-123")
    with engine.connect() as con:
        bruto = con.execute(sa.select(e.provider_credentials)).one()
        assert b"refresh-sintetico-123" not in bytes(bruto.refresh_token_ct)
        assert repo.carregar_refresh_token(con, KEK_TESTE) == "refresh-sintetico-123"


# --------------------------------------------------------------------------- Normalização


@pytest.mark.parametrize(
    ("tipo", "esperado"),
    [
        (
            "steps",
            'steps.interval.start_time >= "2026-12-01T03:00:00Z" AND steps.interval.start_time < "2026-12-02T12:30:00Z"',
        ),
        (
            "heart-rate",
            'heart_rate.sample_time.physical_time >= "2026-12-01T03:00:00Z" AND heart_rate.sample_time.physical_time < "2026-12-02T12:30:00Z"',
        ),
        (
            "sleep",
            'sleep.interval.end_time >= "2026-12-01T03:00:00Z" AND sleep.interval.end_time < "2026-12-02T12:30:00Z"',
        ),
        (
            "daily-oxygen-saturation",
            'daily_oxygen_saturation.date >= "2026-12-01" AND daily_oxygen_saturation.date < "2026-12-03"',
        ),
        (
            "exercise",
            'exercise.interval.civil_start_time >= "2026-12-01" AND exercise.interval.civil_start_time < "2026-12-03"',
        ),
    ],
)
def test_filtros_por_janela(tipo: str, esperado: str) -> None:
    janela = Janela(datetime(2026, 12, 1, 3, tzinfo=UTC), datetime(2026, 12, 2, 12, 30, tzinfo=UTC))
    assert filtro(tipo_por_id(tipo), janela) == esperado


def test_faixa_de_referencia_bate_com_o_filtro() -> None:
    janela = Janela(datetime(2026, 12, 1, 3, tzinfo=UTC), datetime(2026, 12, 2, 12, 30, tzinfo=UTC))
    assert faixa_ref(tipo_por_id("steps"), janela) == (janela.inicio, janela.fim)
    assert faixa_ref(tipo_por_id("exercise"), janela) == (
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2026, 12, 3, tzinfo=UTC),
    )
    assert Janela.de_dias(date(2026, 12, 1), date(2026, 12, 8)).dias() == (
        date(2026, 12, 1),
        date(2026, 12, 8),
    )
    with pytest.raises(ValueError, match="dailyRollUp"):
        filtro(tipo_por_id("total-calories"), janela)
    with pytest.raises(ValueError, match="desconhecido"):
        tipo_por_id("nao-existe")


def test_chave_estavel_sem_name_e_name_quando_existe() -> None:
    pontos, _ = gerar(1, ate=date(2026, 12, 2))
    passo = pontos["steps"][0]
    a = normalizar_ponto(tipo_por_id("steps"), passo, FUSO)
    b = normalizar_ponto(tipo_por_id("steps"), dict(reversed(list(passo.items()))), FUSO)
    assert a is not None and b is not None
    assert a.provider_record_id == b.provider_record_id and a.payload_hash == b.payload_hash
    assert a.provider_record_id.startswith("k:")
    sono = normalizar_ponto(tipo_por_id("sleep"), pontos["sleep"][0], FUSO)
    assert sono is not None and sono.provider_record_id == pontos["sleep"][0]["name"]
    assert sono.last_modified is not None and len(sono.estagios) == 5
    fc = normalizar_ponto(tipo_por_id("heart-rate"), pontos["heart-rate"][0], FUSO)
    assert fc is not None and fc.zone_offset_s == -10800 and len(fc.amostras_fc) == 1


def test_ponto_sem_tempo_e_descartado() -> None:
    assert normalizar_ponto(tipo_por_id("weight"), {"weight": {"weightGrams": 1}}, FUSO) is None
    assert normalizar_ponto(tipo_por_id("weight"), {"outra": {}}, FUSO) is None


def test_exercicio_sem_data_civil_usa_o_offset() -> None:
    p: dict[str, Any] = {
        "exercise": {
            "interval": {
                "startTime": "2026-12-02T01:30:00Z",
                "startUtcOffset": "-10800s",
                "endTime": "2026-12-02T02:00:00Z",
            }
        }
    }
    r = normalizar_ponto(tipo_por_id("exercise"), p, FUSO)
    assert r is not None and r.ref_time == datetime(2026, 12, 1, tzinfo=UTC)


# --------------------------------------------------------------------------- CLI


def test_cli_status_e_ciclo_sem_valores(
    engine: sa.Engine,
    url_banco: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agora = datetime(2026, 12, 16, 18, tzinfo=UTC)
    conectar_google(engine, agora)
    fake = FakeGoogle(*gerar(3, ate=date(2026, 12, 17)))
    config = ConfigColeta(data_inicial=date(2026, 12, 12))
    montar_coletor(engine, fake.transporte(), Relogio(agora), config=config).ciclo(
        max_janelas_carga=None
    )
    monkeypatch.setenv("DATABASE_URL", url_banco)
    assert cli.main(["status"]) == 0
    saida = capsys.readouterr().out
    assert "Google: connected" in saida
    assert "pontos:heart-rate" in saida and "records:" in saida
    # Nenhum valor de saúde no terminal (os bpm sintéticos vão de 52 a 150).
    assert '"bpm"' not in saida and "beatsPerMinute" not in saida
    antes = cli.assinatura(engine)
    montar_coletor(engine, fake.transporte(), Relogio(agora), config=config).ciclo(
        max_janelas_carga=None
    )
    assert cli.assinatura(engine) == antes


def test_cli_erros_de_configuracao_viram_mensagem(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert cli.main(["status"]) == 1
    assert "DATABASE_URL" in capsys.readouterr().err
    monkeypatch.delenv("GOOGLE_TOKEN_KEK", raising=False)
    assert cli.main(["conectar", "--do-arquivo", "/nao/existe"]) == 1


def test_cli_gerar_chave(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["gerar-chave"]) == 0
    chave = capsys.readouterr().out.strip()
    assert cripto.chave_mestra({"GOOGLE_TOKEN_KEK": chave})


def test_cli_conectar_importa_token_da_fase_0(
    engine: sa.Engine,
    url_banco: str,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    arquivo = tmp_path / "google-token.json"
    arquivo.write_text(
        '{"refresh_token": "refresh-sintetico-f0", "scope": "", "refresh_token_expires_in": 604799}'
    )
    monkeypatch.setenv("DATABASE_URL", url_banco)
    monkeypatch.setenv("GOOGLE_TOKEN_KEK", KEK_TESTE.decode())
    assert cli.main(["conectar", "--do-arquivo", str(arquivo)]) == 0
    with engine.connect() as con:
        assert repo.carregar_refresh_token(con, KEK_TESTE) == "refresh-sintetico-f0"
    saida = capsys.readouterr().out
    assert "vale só 6 dia(s)" in saida
    assert "refresh-sintetico-f0" not in saida


def test_cli_recalcular_aplica_a_fonte_preferida(
    engine: sa.Engine,
    url_banco: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agora = datetime(2026, 12, 16, 18, tzinfo=UTC)
    conectar_google(engine, agora)
    fake = FakeGoogle(*gerar(3, ate=date(2026, 12, 17)))
    config = ConfigColeta(data_inicial=date(2026, 12, 12))
    montar_coletor(engine, fake.transporte(), Relogio(agora), config=config).ciclo(
        max_janelas_carga=None
    )

    def passos() -> float:
        with engine.connect() as con:
            valor = con.scalar(
                sa.select(e.daily_summary.c.value).where(
                    e.daily_summary.c.day == date(2026, 12, 15),
                    e.daily_summary.c.metric == "steps",
                )
            )
        assert valor is not None
        return float(valor)

    antes = passos()
    monkeypatch.setenv("DATABASE_URL", url_banco)
    monkeypatch.setenv("FONTE_PREFERIDA", "com.exemplo.celular")
    assert cli.main(["recalcular", "--desde", "2026-12-14", "--ate", "2026-12-16"]) == 0
    assert "Dias recalculados: 3." in capsys.readouterr().out
    assert passos() < antes  # o celular só grava passos em parte do dia
    assert cli.main(["recalcular", "--desde", "ontem"]) == 2
