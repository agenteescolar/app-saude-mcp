"""Critério de aceite da fase 0: totais diários de passos e sono contra o Samsung Health.

A spec pede que batam em 12 de 14 dias com tolerância de 5%. Os valores do Samsung Health
são anotados à mão pelo Igor num CSV (o app não tem API), com as colunas
``dia,passos,sono_minutos``.
"""

from __future__ import annotations

import csv
import json
import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

TOLERANCIA = 0.05
FRACAO_MINIMA = 12 / 14


@dataclass(frozen=True)
class Resultado:
    metrica: str
    rota: str
    dias_ok: int
    dias_total: int

    @property
    def passou(self) -> bool:
        return self.dias_total > 0 and self.dias_ok >= math.ceil(FRACAO_MINIMA * self.dias_total)


def ler_samsung(caminho: Path) -> dict[str, dict[str, int]]:
    """CSV ``dia,passos,sono_minutos``; células vazias são ignoradas."""
    saida: dict[str, dict[str, int]] = {"passos": {}, "sono": {}}
    with caminho.open(newline="", encoding="utf-8") as f:
        for linha in csv.DictReader(f):
            dia = (linha.get("dia") or "").strip()
            if not dia:
                continue
            for coluna, metrica in (("passos", "passos"), ("sono_minutos", "sono")):
                valor = (linha.get(coluna) or "").strip()
                if valor:
                    saida[metrica][dia] = int(valor)
    return saida


def bate(valor: int | None, referencia: int) -> bool:
    if valor is None:
        return False
    if referencia == 0:
        return valor == 0
    return abs(valor - referencia) / referencia <= TOLERANCIA


def ler_rota(caminho: Path) -> dict[str, dict[str, int]]:
    dados = json.loads(caminho.read_text(encoding="utf-8"))
    return {
        "passos": dados.get("passos_por_dia", {}),
        "sono": dados.get("sono_minutos_por_dia", {}),
    }


def comparar(
    samsung: Mapping[str, Mapping[str, int]], rotas: Mapping[str, Mapping[str, Mapping[str, int]]]
) -> tuple[list[Resultado], list[str]]:
    resultados: list[Resultado] = []
    tabela = [
        "| Dia | Métrica | Samsung | " + " | ".join(rotas) + " |",
        "|---|---|---|" + "---|" * len(rotas),
    ]
    for metrica in ("passos", "sono"):
        referencia = samsung.get(metrica, {})
        oks = dict.fromkeys(rotas, 0)
        for dia in sorted(referencia):
            celulas = []
            for nome, rota in rotas.items():
                valor = rota.get(metrica, {}).get(dia)
                ok = bate(valor, referencia[dia])
                oks[nome] += ok
                celulas.append(f"{'-' if valor is None else valor} {'ok' if ok else 'fora'}")
            tabela.append(
                f"| {dia} | {metrica} | {referencia[dia]} | " + " | ".join(celulas) + " |"
            )
        resultados += [Resultado(metrica, nome, oks[nome], len(referencia)) for nome in rotas]
    return resultados, tabela


def relatorio_markdown(resultados: list[Resultado], tabela: list[str]) -> str:
    linhas = [
        "# Fase 0: comparação com o Samsung Health",
        "",
        f"Critério: bater em pelo menos {FRACAO_MINIMA:.0%} dos dias (12 de 14), "
        f"com tolerância de {TOLERANCIA:.0%}.",
        "",
        "| Rota | Métrica | Dias que batem | Passou? |",
        "|---|---|---|---|",
    ]
    for r in resultados:
        linhas.append(
            f"| {r.rota} | {r.metrica} | {r.dias_ok} de {r.dias_total} | {'sim' if r.passou else 'não'} |"
        )
    return "\n".join([*linhas, "", "## Dia a dia", "", *tabela, ""])
