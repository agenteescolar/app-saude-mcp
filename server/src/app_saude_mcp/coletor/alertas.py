"""Alertas do coletor.

Um alerta é uma linha em ``alerts`` (no máximo uma aberta por tipo) e um aviso enviado
pelo :class:`Notificador`. Na fase 1 o aviso vai para o log do serviço, que a hospedagem
mostra; e-mail ou push entram na fase 3 (spec, "Observabilidade"). As mensagens nunca
têm valores de saúde nem tokens.
"""

from __future__ import annotations

import logging
from typing import Protocol

ALERTA_DESCONECTADO = "google_desconectado"
ALERTA_SEM_DADOS = "sem_dados_novos"

log = logging.getLogger("app_saude_mcp.alertas")


class Notificador(Protocol):
    def enviar(self, kind: str, mensagem: str) -> None: ...


class NotificadorLog:
    """Escreve o alerta no log com nível WARNING (o padrão da fase 1)."""

    def enviar(self, kind: str, mensagem: str) -> None:
        log.warning("ALERTA %s: %s", kind, mensagem, extra={"alerta": kind})


def mensagem_desconectado() -> str:
    return (
        "O Google não aceita mais o acesso desta instalação (invalid_grant) e a coleta parou. "
        "Para voltar: abra o Codespace com DATABASE_URL e GOOGLE_TOKEN_KEK desta instalação e "
        "rode `uv run coletor conectar`, faça o login com a conta Google dona dos dados e "
        "cole a URL de retorno. A coleta volta no ciclo seguinte e a carga recupera o que "
        "ficou para trás. Com o app OAuth em modo Teste isso acontece a cada 7 dias; veja o "
        "ADR 0003."
    )


def mensagem_sem_dados(horas: int) -> str:
    return (
        f"Nenhum dado novo chegou da Google Health API há {horas} horas. A causa costuma "
        "estar no celular: confira se o Samsung Health e o app Google Health estão "
        "sincronizando e se a pulseira está pareada."
    )
