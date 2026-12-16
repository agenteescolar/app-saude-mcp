from __future__ import annotations

import zipfile
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest

from app_saude_mcp.fase0 import cli
from app_saude_mcp.fase0 import health_connect_export as hc

JANELA = (date(2026, 12, 1), date(2026, 12, 15))


def test_totais_diarios_de_passos_e_sono(exportacao: Callable[..., Path]) -> None:
    rel = hc.gerar_relatorio(exportacao(), *JANELA)

    # 23:30 de Brasília do dia 10 conta no dia 10, mesmo sendo dia 11 em UTC.
    assert rel.passos_por_dia == {"2026-12-10": 500, "2026-12-11": 5000}
    assert rel.passos_por_dia_app["2026-12-11"] == {
        "com.sec.android.app.shealth": 5000,
        "com.google.android.apps.fitness": 3900,
    }
    # Leve 160 + profundo 120 + REM 160; os 40 minutos acordado ficam de fora.
    assert rel.sono_minutos_por_dia == {"2026-12-11": 440}
    assert rel.sono_na_cama_minutos_por_dia == {"2026-12-11": 480}


def test_inventario_lista_tabelas_de_registros(exportacao: Callable[..., Path]) -> None:
    rel = hc.gerar_relatorio(exportacao(), *JANELA)
    por_tabela = {t.tabela: t for t in rel.inventario}

    assert set(por_tabela) == {
        "steps_record_table",
        "sleep_session_record_table",
        "heart_rate_record_table",
        "weight_record_table",
    }
    assert por_tabela["steps_record_table"].registros == 4
    assert por_tabela["steps_record_table"].apps == {
        "com.sec.android.app.shealth": 3,
        "com.google.android.apps.fitness": 1,
    }
    assert por_tabela["heart_rate_record_table"].registros == 0
    assert por_tabela["steps_record_table"].primeiro is not None


def test_janela_corta_dias_fora(exportacao: Callable[..., Path]) -> None:
    rel = hc.gerar_relatorio(exportacao(), date(2026, 12, 11), date(2026, 12, 12))
    assert rel.passos_por_dia == {"2026-12-11": 5000}


def test_esquema_diferente_para_com_mensagem_clara(exportacao: Callable[..., Path]) -> None:
    with pytest.raises(hc.EsquemaInesperado) as erro:
        hc.gerar_relatorio(exportacao(sem_coluna_count=True), *JANELA)
    mensagem = str(erro.value)
    assert "steps_record_table sem as colunas count" in mensagem
    assert "nada foi lido" in mensagem


def test_falta_tabela(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "x.db"
    sqlite3.connect(db).execute("CREATE TABLE outra (a INTEGER)").connection.commit()
    zip_path = tmp_path / "e.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.write(db, "health_connect_export.db")
    with pytest.raises(hc.EsquemaInesperado, match="falta a tabela steps_record_table"):
        hc.gerar_relatorio(zip_path, *JANELA)


def test_zip_sem_banco(tmp_path: Path) -> None:
    zip_path = tmp_path / "vazio.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("leia-me.txt", "nada")
    with pytest.raises(hc.ErroExportacao, match=r"Nenhum banco \.db"):
        hc.gerar_relatorio(zip_path, *JANELA)


def test_banco_que_nao_e_sqlite(tmp_path: Path) -> None:
    zip_path = tmp_path / "cripto.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("health_connect_export.db", b"\x00" * 64)
    with pytest.raises(hc.ErroExportacao, match="não é um banco SQLite"):
        hc.gerar_relatorio(zip_path, *JANELA)


def test_arquivo_que_nao_e_zip(tmp_path: Path) -> None:
    falso = tmp_path / "x.zip"
    falso.write_text("oi")
    with pytest.raises(hc.ErroExportacao, match="não é um ZIP"):
        hc.gerar_relatorio(falso, *JANELA)


def test_nome_do_banco_dentro_do_zip_pode_variar(exportacao: Callable[..., Path]) -> None:
    rel = hc.gerar_relatorio(exportacao(nome_db="pasta/outro_nome.db"), *JANELA)
    assert rel.passos_por_dia["2026-12-11"] == 5000


def test_markdown_tem_as_secoes(exportacao: Callable[..., Path]) -> None:
    texto = hc.relatorio_markdown(hc.gerar_relatorio(exportacao(), *JANELA))
    assert "## O que existe no arquivo" in texto
    assert "| 2026-12-11 | 5000 |" in texto
    assert "`steps_record_table`: " in texto


def test_cli_hc_relatorio_e_esquema(
    exportacao: Callable[..., Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = exportacao()
    saida = tmp_path / "saida"
    args = ["hc-relatorio", str(zip_path), "--ate", "2026-12-15", "--saida", str(saida)]
    assert cli.main(args) == 0
    assert (saida / "rota_c.md").exists()
    assert (saida / "rota_c.json").exists()
    assert "5000" not in capsys.readouterr().out  # valores só no arquivo

    assert cli.main(["hc-esquema", str(zip_path)]) == 0
    assert "Esquema confere" in capsys.readouterr().out

    assert cli.main(["hc-esquema", str(exportacao(sem_coluna_count=True))]) == 2
