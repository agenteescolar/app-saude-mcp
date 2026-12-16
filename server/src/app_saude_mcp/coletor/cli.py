"""Linha de comando do coletor: ``uv run coletor <comando>``.

Configuração só por variáveis de ambiente, uma instalação por banco:

- ``DATABASE_URL``: o Postgres desta instalação.
- ``GOOGLE_CLIENT_ID`` e ``GOOGLE_CLIENT_SECRET``: o cliente OAuth do Google Cloud
  (pode ser o mesmo para mais de uma instalação).
- ``GOOGLE_TOKEN_KEK``: chave mestra que cifra o refresh token no banco.
- Opcionais: ``FUSO``, ``COLETA_TIPOS``, ``COLETA_TIPOS_ROLLUP``, ``COLETA_DATA_INICIAL``,
  ``FONTE_PREFERIDA``.

O terminal e o log mostram só contagens, nomes de tipos e códigos de erro.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import sys
import time
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import sqlalchemy as sa

from .. import cripto, db
from ..config import ConfigColeta, ErroConfiguracao
from ..db import esquema
from ..fase0 import google_health as gh
from . import repositorio as repo
from .alertas import ALERTA_DESCONECTADO, NotificadorLog
from .coleta import Coletor, Resultado, estados
from .resumo import recalcular_pendentes

_CAMPOS_PADRAO_LOG = set(vars(logging.makeLogRecord({})))


class FormatoJson(logging.Formatter):
    """Uma linha JSON por evento, com os campos ``extra`` do registro."""

    def format(self, record: logging.LogRecord) -> str:
        dados: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "nivel": record.levelname,
            "evento": record.getMessage(),
        }
        dados |= {k: v for k, v in vars(record).items() if k not in _CAMPOS_PADRAO_LOG}
        return json.dumps(dados, ensure_ascii=False, default=str)


def _configurar_log() -> None:
    raiz = logging.getLogger()
    if not raiz.handlers:
        h = logging.StreamHandler(sys.stderr)
        h.setFormatter(FormatoJson())
        raiz.addHandler(h)
    raiz.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # a URL leva o filtro da janela


def montar_coletor(engine: sa.Engine, http: httpx.Client) -> Coletor:
    cliente = gh.ClienteOAuth.do_ambiente()
    mestra = cripto.chave_mestra()
    return Coletor(
        engine,
        fabrica_api=lambda token: gh.ClienteGoogleHealth(http, cliente, token),
        carregar_token=lambda con: repo.carregar_refresh_token(con, mestra),
        notificador=NotificadorLog(),
        config=ConfigColeta.do_ambiente(),
    )


def _resumo(res: Resultado) -> int:
    print(
        f"Status: {res.status}. Registros lidos: {res.gravados}; apagados: {res.apagados}; "
        f"janelas da carga: {res.janelas_carga}; dias recalculados: {res.dias_recalculados}."
    )
    for fluxo, erro in sorted(res.erros.items()):
        print(f"  erro em {fluxo}: {erro}")
    for alerta in res.alertas:
        print(f"  alerta aberto: {alerta}")
    return {"ok": 0, "com_erros": 1, "desconectado": 2, "ocupado": 3}[res.status]


def cmd_migrar(args: argparse.Namespace) -> int:
    db.migrar()
    print("Banco migrado até a última versão.")
    return 0


def cmd_gerar_chave(args: argparse.Namespace) -> int:
    print(cripto.gerar_chave_mestra())
    print(
        "Guarde como GOOGLE_TOKEN_KEK no gerenciador de segredos (Codespaces e hospedagem). "
        "Sem ela, o token guardado no banco não abre.",
        file=sys.stderr,
    )
    return 0


def cmd_conectar(args: argparse.Namespace) -> int:
    mestra = cripto.chave_mestra()
    if args.do_arquivo:
        dados = json.loads(Path(args.do_arquivo).read_text())
        token = {
            "refresh_token": dados["refresh_token"],
            "scope": dados.get("scope", ""),
            "refresh_token_expires_in": dados.get("refresh_token_expires_in"),
        }
    else:
        cliente = gh.ClienteOAuth.do_ambiente()
        pedido = gh.montar_pedido_login(cliente)
        print(
            "1. Abra este endereço no navegador e entre com a conta Google DONA DOS DADOS "
            "desta instalação:\n\n"
            f"{pedido.url}\n\n"
            "2. Toque em 'Avançado', continue no app não verificado e marque todas as "
            "permissões.\n3. O navegador mostra erro de conexão em 127.0.0.1 (esperado). "
            "Copie a URL inteira e cole aqui.\n"
        )
        codigo = gh.extrair_codigo(input("URL: "), pedido.state)
        with httpx.Client(timeout=30) as http:
            token = gh.trocar_codigo(http, cliente, codigo, pedido.code_verifier)
    faltando = gh.escopos_faltando(token)
    engine = db.criar_engine()
    agora = datetime.now(UTC)
    with engine.begin() as con:
        repo.salvar_credencial(
            con, str(token["refresh_token"]), str(token.get("scope", "")), mestra, agora
        )
        repo.resolver_alerta(con, ALERTA_DESCONECTADO, agora)
    print("Google conectado. O token ficou cifrado no banco desta instalação.")
    validade = token.get("refresh_token_expires_in")
    if validade:
        dias = int(validade) // 86_400
        print(
            f"O Google avisou que este login vale só {dias} dia(s): o app ainda está em modo "
            "Teste. Antes disso a coleta para e avisa (veja docs/adr/0003)."
        )
    else:
        print("O Google não deu prazo para este login (o app não está em modo Teste).")
    if faltando:
        print("Atenção: estas permissões não foram concedidas e os tipos delas vão falhar:")
        for s in faltando:
            print(f"  - {s}")
    return 0


def cmd_ciclo(args: argparse.Namespace) -> int:
    engine = db.criar_engine()
    with httpx.Client(timeout=60) as http:
        return _resumo(montar_coletor(engine, http).ciclo(max_janelas_carga=args.max_janelas))


def cmd_carga_inicial(args: argparse.Namespace) -> int:
    engine = db.criar_engine()
    with httpx.Client(timeout=60) as http:
        return _resumo(montar_coletor(engine, http).carga_inicial(max_janelas=args.max_janelas))


def cmd_reconciliar(args: argparse.Namespace) -> int:
    engine = db.criar_engine()
    with httpx.Client(timeout=60) as http:
        return _resumo(montar_coletor(engine, http).reconciliacao())


def cmd_recalcular(args: argparse.Namespace) -> int:
    """Refaz o resumo diário de um período, sem ler o Google (depois de mudar a config)."""
    try:
        desde = date.fromisoformat(args.desde)
        ate = date.fromisoformat(args.ate) if args.ate else datetime.now(UTC).date()
    except ValueError:
        print("Use datas AAAA-MM-DD.", file=sys.stderr)
        return 2
    config = ConfigColeta.do_ambiente()
    engine = db.criar_engine()
    with engine.begin() as con:
        repo.marcar_dias(con, [desde + timedelta(days=n) for n in range((ate - desde).days + 1)])
    dias, linhas = recalcular_pendentes(
        engine, config.fuso, datetime.now(UTC), fonte_preferida=config.fonte_preferida
    )
    print(f"Dias recalculados: {dias}. Linhas que mudaram: {linhas}.")
    return 0


def cmd_servico(args: argparse.Namespace) -> int:
    """Roda um ciclo a cada ``--intervalo-min`` minutos até ser interrompido."""
    engine = db.criar_engine()
    with httpx.Client(timeout=60) as http:
        coletor = montar_coletor(engine, http)
        while True:
            res = coletor.ciclo(max_janelas_carga=args.max_janelas)
            _resumo(res)
            time.sleep(args.intervalo_min * 60)


def assinatura(engine: sa.Engine) -> dict[str, tuple[int, str]]:
    """Contagem e um hash de cada tabela de dados (sem nenhum valor), para comparar
    duas execuções: se nada mudou, as assinaturas são iguais."""
    saida: dict[str, tuple[int, str]] = {}
    with engine.connect() as con:
        for tabela in esquema.TABELAS_DE_DADOS:
            colunas = [c for c in tabela.c if c.name not in ("computed_at", "fetched_at")]
            linhas = con.execute(sa.select(*colunas).order_by(*tabela.primary_key.columns)).all()
            h = hashlib.sha256()
            for linha in linhas:
                h.update(repr(tuple(linha)).encode())
            saida[tabela.name] = (len(linhas), h.hexdigest()[:16])
    return saida


def cmd_status(args: argparse.Namespace) -> int:
    engine = db.criar_engine()
    with engine.connect() as con:
        cred = con.execute(
            sa.select(
                esquema.provider_credentials.c.status,
                esquema.provider_credentials.c.disconnect_reason,
            )
        ).first()
        abertos = con.execute(
            sa.select(esquema.alerts.c.kind, esquema.alerts.c.created_at).where(
                esquema.alerts.c.resolved_at.is_(None)
            )
        ).all()
    print(
        f"Google: {cred.status if cred else 'não conectado'}"
        + (f" ({cred.disconnect_reason})" if cred and cred.disconnect_reason else "")
    )
    print("Fluxos:")
    for st in estados(engine):
        carga = "completa" if st["backfill_done"] else f"até {st['backfill_cursor']}"
        erro = f"; último erro: {st['last_error']}" if st["last_error"] else ""
        print(f"  {st['stream']}: último sucesso {st['last_success_at']}; carga {carga}{erro}")
    print("Alertas abertos:" + ("" if abertos else " nenhum"))
    for a in abertos:
        print(f"  {a.kind} desde {a.created_at}")
    print("Assinatura das tabelas (linhas, hash):")
    for nome, (n, h) in assinatura(engine).items():
        print(f"  {nome}: {n} {h}")
    return 0


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="coletor", description="Coletor da Google Health API (fase 1)."
    )
    sub = p.add_subparsers(dest="comando", required=True)
    sub.add_parser("migrar", help="cria ou atualiza as tabelas (Alembic)").set_defaults(
        func=cmd_migrar
    )
    sub.add_parser("gerar-chave", help="gera uma GOOGLE_TOKEN_KEK nova").set_defaults(
        func=cmd_gerar_chave
    )
    sp = sub.add_parser("conectar", help="login no Google e guarda o token cifrado no banco")
    sp.add_argument(
        "--do-arquivo", type=Path, help="importa o token salvo pelo `fase0 google-login`"
    )
    sp.set_defaults(func=cmd_conectar)
    for nome, func, ajuda, padrao in (
        ("ciclo", cmd_ciclo, "um ciclo: incremental, um pedaço da carga, reconciliação diária", 20),
        ("carga-inicial", cmd_carga_inicial, "roda a carga inicial até o fim", None),
    ):
        sp = sub.add_parser(nome, help=ajuda)
        sp.add_argument(
            "--max-janelas", type=int, default=padrao, help="janelas de 7 dias por tipo"
        )
        sp.set_defaults(func=func)
    sub.add_parser("reconciliar", help="relê os últimos 7 dias agora").set_defaults(
        func=cmd_reconciliar
    )
    sp = sub.add_parser("recalcular", help="refaz o resumo diário de um período")
    sp.add_argument("--desde", required=True, help="primeiro dia, AAAA-MM-DD")
    sp.add_argument("--ate", help="último dia, AAAA-MM-DD (padrão: hoje)")
    sp.set_defaults(func=cmd_recalcular)
    sp = sub.add_parser("servico", help="roda um ciclo a cada N minutos")
    sp.add_argument("--intervalo-min", type=int, default=30)
    sp.add_argument("--max-janelas", type=int, default=20)
    sp.set_defaults(func=cmd_servico)
    sub.add_parser(
        "status", help="estado dos fluxos, alertas e assinatura das tabelas"
    ).set_defaults(func=cmd_status)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    _configurar_log()
    args = _parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (ErroConfiguracao, gh.ErroGoogle, cripto.ErroCripto) as e:
        print(f"Erro: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
