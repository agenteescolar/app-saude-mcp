"""Criptografia de envelope para o refresh token do Google.

Cada token é cifrado com uma chave de dados nova (Fernet: AES-128-CBC com HMAC-SHA256),
e a chave de dados é cifrada com a chave mestra, que só existe na variável de ambiente
``GOOGLE_TOKEN_KEK`` (no gerenciador de segredos da hospedagem). O banco guarda só os
dois textos cifrados; vazar o banco sem a chave mestra não entrega o token.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

from cryptography.fernet import Fernet, InvalidToken

from .config import ErroConfiguracao

VARIAVEL_CHAVE = "GOOGLE_TOKEN_KEK"


class ErroCripto(Exception):
    """A chave mestra não abre o que está no banco."""


@dataclass(frozen=True)
class Envelope:
    texto_cifrado: bytes
    chave_de_dados_cifrada: bytes


def gerar_chave_mestra() -> str:
    return Fernet.generate_key().decode()


def chave_mestra(env: Mapping[str, str] | None = None) -> bytes:
    env = os.environ if env is None else env
    valor = env.get(VARIAVEL_CHAVE, "").strip()
    if not valor:
        raise ErroConfiguracao(
            f"Falta {VARIAVEL_CHAVE}. Gere uma com `uv run coletor gerar-chave` e guarde no "
            "gerenciador de segredos (no Codespace, como segredo do GitHub Codespaces)."
        )
    try:
        Fernet(valor.encode())
    except ValueError as e:
        raise ErroConfiguracao(f"{VARIAVEL_CHAVE} não é uma chave válida.") from e
    return valor.encode()


def cifrar(segredo: str, mestra: bytes) -> Envelope:
    dados = Fernet.generate_key()
    return Envelope(Fernet(dados).encrypt(segredo.encode()), Fernet(mestra).encrypt(dados))


def decifrar(envelope: Envelope, mestra: bytes) -> str:
    try:
        dados = Fernet(mestra).decrypt(envelope.chave_de_dados_cifrada)
        return Fernet(dados).decrypt(envelope.texto_cifrado).decode()
    except InvalidToken as e:
        raise ErroCripto(
            f"{VARIAVEL_CHAVE} não abre o token guardado. Se a chave mudou, conecte o Google "
            "de novo: uv run coletor conectar"
        ) from e
