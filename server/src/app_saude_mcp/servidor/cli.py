"""``servidor``: roda o MCP com o OAuth e o coletor, ou gera o código de cadastro.

uv run servidor rodar          # migra o banco e sobe na porta $PORT (padrão 8000)
uv run servidor gerar-codigo   # código para CODIGO_CADASTRO_PASSKEY
"""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import sys

from .. import db
from ..config import ErroConfiguracao
from .config import ConfigServidor


def cmd_rodar(args: argparse.Namespace) -> int:
    import uvicorn

    from .app import criar_app

    config = ConfigServidor.do_ambiente()
    db.migrar()
    engine = db.criar_engine()
    app = criar_app(engine, config)
    uvicorn.run(
        app,
        host=args.host,
        port=int(os.environ.get("PORT", args.porta)),
        proxy_headers=True,
        forwarded_allow_ips="*",
        log_level="info",
        access_log=False,  # o caminho do /entrar leva o id do pedido; nada de log de acesso
    )
    return 0


def cmd_gerar_codigo(args: argparse.Namespace) -> int:
    print(secrets.token_urlsafe(24))
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="servidor", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="comando", required=True)
    sp = sub.add_parser("rodar", help="migra o banco e sobe o servidor")
    sp.add_argument("--host", default="0.0.0.0")  # noqa: S104 - dentro do contêiner
    sp.add_argument("--porta", type=int, default=8000)
    sp.set_defaults(fn=cmd_rodar)
    sp = sub.add_parser("gerar-codigo", help="gera um código para CODIGO_CADASTRO_PASSKEY")
    sp.set_defaults(fn=cmd_gerar_codigo)
    args = p.parse_args(argv)
    try:
        resultado: int = args.fn(args)
        return resultado
    except ErroConfiguracao as erro:
        print(f"Erro de configuração: {erro}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
