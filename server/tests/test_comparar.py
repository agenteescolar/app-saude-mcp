from __future__ import annotations

import json
from pathlib import Path

import pytest

from app_saude_mcp.fase0 import cli, comparar


def test_tolerancia_de_5_por_cento() -> None:
    assert comparar.bate(10500, 10000)
    assert not comparar.bate(10501, 10000)
    assert not comparar.bate(None, 10000)
    assert comparar.bate(0, 0)


def test_criterio_12_de_14() -> None:
    assert comparar.Resultado("passos", "rota A", 12, 14).passou
    assert not comparar.Resultado("passos", "rota A", 11, 14).passou
    assert not comparar.Resultado("passos", "rota A", 0, 0).passou


def test_cli_comparar(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    samsung = tmp_path / "samsung.csv"
    samsung.write_text("dia,passos,sono_minutos\n2026-12-10,1000,400\n2026-12-11,2000,\n")
    saida = tmp_path / "saida"
    saida.mkdir()
    (saida / "rota_a.json").write_text(
        json.dumps(
            {"passos_por_dia": {"2026-12-10": 1000, "2026-12-11": 2500}, "sono_minutos_por_dia": {}}
        )
    )
    assert cli.main(["comparar", "--samsung", str(samsung), "--saida", str(saida)]) == 0
    saida_texto = capsys.readouterr().out
    assert "rota A passos: 1 de 2 dias batem" in saida_texto
    assert "rota A sono: 0 de 1 dias batem" in saida_texto
    assert "| 2026-12-11 | passos | 2000 | 2500 fora |" in (saida / "comparacao.md").read_text()


def test_cli_comparar_sem_relatorios(tmp_path: Path) -> None:
    samsung = tmp_path / "samsung.csv"
    samsung.write_text("dia,passos,sono_minutos\n")
    assert cli.main(["comparar", "--samsung", str(samsung), "--saida", str(tmp_path)]) == 1
