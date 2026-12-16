"""Linha de comando da fase 0: ``uv run fase0 <comando>``.

O terminal só mostra caminhos, contagens e mensagens de erro. Valores de saúde vão
apenas para os arquivos em ``dados/saida/``, que ficam fora do git.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from collections.abc import Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from . import FUSO_PADRAO, comparar, google_health, health_connect_export

RAIZ_REPO = Path(__file__).resolve().parents[4]


def pasta_dados() -> Path:
    return Path(os.environ.get("APP_SAUDE_DADOS", RAIZ_REPO / "dados"))


def _janela(args: argparse.Namespace) -> tuple[date, date]:
    fim = args.ate or datetime.now(ZoneInfo(FUSO_PADRAO)).date()
    return fim - timedelta(days=args.dias), fim


def _gravar(saida: Path, nome: str, markdown: str, dados: Any) -> None:
    saida.mkdir(parents=True, exist_ok=True)
    (saida / f"{nome}.md").write_text(markdown, encoding="utf-8")
    (saida / f"{nome}.json").write_text(
        json.dumps(dataclasses.asdict(dados), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Relatório gravado em {saida / (nome + '.md')} (e .json).")


def cmd_google_login(args: argparse.Namespace) -> int:
    cliente = google_health.ClienteOAuth.do_ambiente()
    pedido = google_health.montar_pedido_login(cliente)
    print(
        "1. Abra este endereço no navegador do celular (toque longo > abrir em nova aba):\n\n"
        f"{pedido.url}\n\n"
        "2. Escolha a sua conta, toque em 'Avançado' e continue no app não verificado,\n"
        "   marque todas as permissões e confirme.\n"
        "3. O navegador vai mostrar um erro de conexão em 127.0.0.1. É esperado.\n"
        "   Copie a URL inteira da barra de endereço e cole aqui embaixo.\n"
    )
    url_colada = input("URL: ")
    codigo = google_health.extrair_codigo(url_colada, pedido.state)
    with httpx.Client(timeout=30) as http:
        token = google_health.trocar_codigo(http, cliente, codigo, pedido.code_verifier)
    faltando = google_health.escopos_faltando(token)
    google_health.salvar_token(token, args.arquivo_token)
    print(f"Login feito. Token guardado em {args.arquivo_token} (só você lê).")
    if faltando:
        print("Atenção: você não marcou estas permissões, os tipos delas vão falhar:")
        for s in faltando:
            print(f"  - {s}")
    return 0


def cmd_google_relatorio(args: argparse.Namespace) -> int:
    inicio, fim = _janela(args)
    cliente = google_health.ClienteOAuth.do_ambiente()
    refresh = google_health.carregar_refresh_token(args.arquivo_token)
    with httpx.Client(timeout=60) as http:
        api = google_health.ClienteGoogleHealth(http, cliente, refresh)
        rel = google_health.gerar_relatorio(api, inicio, fim)
    _gravar(args.saida, "rota_a", google_health.relatorio_markdown(rel), rel)
    chegam = sum(t.chega for t in rel.tipos)
    erros = sum(t.erro is not None for t in rel.tipos)
    print(f"Tipos com dados: {chegam} de {len(rel.tipos)}; com erro: {erros}.")
    return 0


def cmd_google_campos(args: argparse.Namespace) -> int:
    """Mostra só os nomes dos campos de um ponto, para depurar o formato sem expor valores."""
    tipos = {t.id: t for t in google_health.CATALOGO if t.forma != "so_rollup"}
    tipo = tipos.get(args.tipo)
    if tipo is None:
        print(f"Tipo desconhecido. Use um destes: {', '.join(tipos)}.", file=sys.stderr)
        return 1
    inicio, fim = _janela(args)
    cliente = google_health.ClienteOAuth.do_ambiente()
    refresh = google_health.carregar_refresh_token(args.arquivo_token)
    with httpx.Client(timeout=60) as http:
        api = google_health.ClienteGoogleHealth(http, cliente, refresh)
        ponto = next(iter(api.listar(tipo, google_health.montar_filtro(tipo, inicio, fim))), None)
    if ponto is None:
        print(f"Nenhum ponto de {tipo.id} entre {inicio} e {fim}. Aumente --dias.")
        return 1
    print(f"Campos do primeiro ponto de {tipo.id} (só nomes e tipos, sem valores):")
    for linha in google_health.estrutura(ponto):
        print(f"  {linha}")
    return 0


def cmd_hc_esquema(args: argparse.Namespace) -> int:
    with health_connect_export.abrir_exportacao(args.zip) as conexao:
        esquema = health_connect_export.inspecionar(conexao)
    for tabela, colunas in esquema.items():
        print(f"{tabela}: {', '.join(colunas)}")
    try:
        health_connect_export.validar_esquema(esquema)
    except health_connect_export.EsquemaInesperado as e:
        print(f"\n{e}", file=sys.stderr)
        return 2
    print("\nEsquema confere com o esperado.")
    return 0


def cmd_hc_relatorio(args: argparse.Namespace) -> int:
    inicio, fim = _janela(args)
    rel = health_connect_export.gerar_relatorio(args.zip, inicio, fim, args.pacote)
    _gravar(args.saida, "rota_c", health_connect_export.relatorio_markdown(rel), rel)
    print(f"Tabelas de registros com dados: {sum(t.registros > 0 for t in rel.inventario)}.")
    print(f"Dias com passos do app comparado: {sum(v > 0 for v in rel.passos_por_dia.values())}.")
    return 0


def cmd_comparar(args: argparse.Namespace) -> int:
    samsung = comparar.ler_samsung(args.samsung)
    rotas = {}
    for nome, arquivo in (("rota A", "rota_a.json"), ("rota C", "rota_c.json")):
        caminho = args.saida / arquivo
        if caminho.exists():
            rotas[nome] = comparar.ler_rota(caminho)
    if not rotas:
        print(
            f"Nenhum rota_a.json ou rota_c.json em {args.saida}. Gere os relatórios antes.",
            file=sys.stderr,
        )
        return 1
    resultados, tabela = comparar.comparar(samsung, rotas)
    destino = args.saida / "comparacao.md"
    destino.write_text(comparar.relatorio_markdown(resultados, tabela), encoding="utf-8")
    for r in resultados:
        print(
            f"{r.rota} {r.metrica}: {r.dias_ok} de {r.dias_total} dias batem. Passou: {'sim' if r.passou else 'não'}."
        )
    print(f"Detalhe em {destino}.")
    return 0


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="fase0", description="Scripts da fase 0 (validação de dados).")
    sub = p.add_subparsers(dest="comando", required=True)

    def janela(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--dias", type=int, default=14, help="quantos dias para trás (padrão 14)")
        sp.add_argument(
            "--ate",
            type=date.fromisoformat,
            default=None,
            help="último dia, exclusivo, AAAA-MM-DD (padrão: hoje em America/Sao_Paulo)",
        )
        sp.add_argument("--saida", type=Path, default=pasta_dados() / "saida")

    token = argparse.ArgumentParser(add_help=False)
    token.add_argument("--arquivo-token", type=Path, default=google_health.ARQUIVO_TOKEN_PADRAO)

    sp = sub.add_parser(
        "google-login", parents=[token], help="consentimento OAuth na Google Health API"
    )
    sp.set_defaults(func=cmd_google_login)

    sp = sub.add_parser(
        "google-relatorio", parents=[token], help="rota A: lê a janela e grava o relatório"
    )
    janela(sp)
    sp.set_defaults(func=cmd_google_relatorio)

    sp = sub.add_parser(
        "google-campos",
        parents=[token],
        help="mostra só os nomes dos campos de um ponto (sem valores), para depurar",
    )
    sp.add_argument("--tipo", default="sleep", help="id do tipo (padrão: sleep)")
    janela(sp)
    sp.set_defaults(func=cmd_google_campos)

    sp = sub.add_parser(
        "hc-esquema", help="rota C: lista tabelas e colunas do ZIP, sem ler valores"
    )
    sp.add_argument("zip", type=Path)
    sp.set_defaults(func=cmd_hc_esquema)

    sp = sub.add_parser("hc-relatorio", help="rota C: totais diários de passos e sono do ZIP")
    sp.add_argument("zip", type=Path)
    sp.add_argument("--pacote", default=health_connect_export.PACOTE_SAMSUNG_HEALTH)
    janela(sp)
    sp.set_defaults(func=cmd_hc_relatorio)

    sp = sub.add_parser("comparar", help="confere rota A e rota C contra o CSV do Samsung Health")
    sp.add_argument("--samsung", type=Path, default=pasta_dados() / "samsung.csv")
    sp.add_argument("--saida", type=Path, default=pasta_dados() / "saida")
    sp.set_defaults(func=cmd_comparar)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (google_health.ErroGoogle, health_connect_export.ErroExportacao) as e:
        print(f"Erro: {e}", file=sys.stderr)
        return 2
    except httpx.HTTPError as e:
        print(
            f"Erro de rede: {type(e).__name__}. Tente de novo em alguns minutos.", file=sys.stderr
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
