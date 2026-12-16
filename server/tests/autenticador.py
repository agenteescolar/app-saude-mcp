"""Autenticador WebAuthn de software, só para testes (atestação "none", chave P-256)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
from dataclasses import dataclass, field
from typing import Any

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec


def b64(dados: bytes) -> str:
    return base64.urlsafe_b64encode(dados).decode().rstrip("=")


def de_b64(texto: str) -> bytes:
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


@dataclass
class Autenticador:
    origem: str
    rp_id: str
    chave: ec.EllipticCurvePrivateKey = field(
        default_factory=lambda: ec.generate_private_key(ec.SECP256R1())
    )
    credential_id: bytes = field(default_factory=lambda: os.urandom(32))
    contador: int = 0
    user_handle: bytes | None = None

    def _cliente(self, tipo: str, desafio: str, origem: str | None) -> bytes:
        return json.dumps(
            {
                "type": tipo,
                "challenge": desafio,
                "origin": origem or self.origem,
                "crossOrigin": False,
            }
        ).encode()

    def _rp_hash(self, rp_id: str | None) -> bytes:
        return hashlib.sha256((rp_id or self.rp_id).encode()).digest()

    def criar(self, opcoes: dict[str, Any], origem: str | None = None) -> dict[str, Any]:
        self.user_handle = de_b64(opcoes["user"]["id"])
        numeros = self.chave.public_key().public_numbers()
        cose = cbor2.dumps(
            {
                1: 2,
                3: -7,
                -1: 1,
                -2: numeros.x.to_bytes(32, "big"),
                -3: numeros.y.to_bytes(32, "big"),
            }
        )
        dados_aut = (
            self._rp_hash(opcoes["rp"]["id"])
            + bytes([0x01 | 0x04 | 0x40])
            + struct.pack(">I", self.contador)
            + bytes(16)
            + struct.pack(">H", len(self.credential_id))
            + self.credential_id
            + cose
        )
        atestacao = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": dados_aut})
        return {
            "id": b64(self.credential_id),
            "rawId": b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(
                    self._cliente("webauthn.create", opcoes["challenge"], origem)
                ),
                "attestationObject": b64(atestacao),
                "transports": ["internal", "hybrid"],
            },
            "clientExtensionResults": {},
        }

    def assinar(self, opcoes: dict[str, Any], origem: str | None = None) -> dict[str, Any]:
        self.contador += 1
        dados_aut = (
            self._rp_hash(opcoes.get("rpId"))
            + bytes([0x01 | 0x04])
            + struct.pack(">I", self.contador)
        )
        cliente = self._cliente("webauthn.get", opcoes["challenge"], origem)
        assinatura = self.chave.sign(
            dados_aut + hashlib.sha256(cliente).digest(), ec.ECDSA(hashes.SHA256())
        )
        return {
            "id": b64(self.credential_id),
            "rawId": b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(cliente),
                "authenticatorData": b64(dados_aut),
                "signature": b64(assinatura),
                "userHandle": b64(self.user_handle) if self.user_handle else None,
            },
            "clientExtensionResults": {},
        }
