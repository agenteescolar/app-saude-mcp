"""Configuração do servidor pelas variáveis de ambiente e o comando ``servidor``."""

from __future__ import annotations

import pytest

from app_saude_mcp.config import ErroConfiguracao
from app_saude_mcp.servidor import cli
from app_saude_mcp.servidor.config import ConfigServidor

CODIGO = "c" * 20


def test_dominio_do_railway_vira_url_publica() -> None:
    c = ConfigServidor.do_ambiente(
        {"RAILWAY_PUBLIC_DOMAIN": "saude-igor.up.railway.app", "GOOGLE_CLIENT_ID": "x"}
    )
    assert c.url_publica == "https://saude-igor.up.railway.app"
    assert c.url_mcp == "https://saude-igor.up.railway.app/mcp"
    assert c.rp_id == "saude-igor.up.railway.app"
    assert c.coleta_automatica is True
    assert c.nome == "Saúde"


def test_variaveis_opcionais() -> None:
    c = ConfigServidor.do_ambiente(
        {
            "URL_PUBLICA": "https://saude.exemplo.com/",
            "CODIGO_CADASTRO_PASSKEY": CODIGO,
            "NOME_INSTALACAO": "Saúde da Ana",
            "COLETA_AUTOMATICA": "0",
            "COLETA_INTERVALO_MIN": "1",
            "OAUTH_CIMD_HOSTS": "claude.ai",
        }
    )
    assert c.url_publica == "https://saude.exemplo.com"
    assert c.codigo_cadastro == CODIGO
    assert c.nome == "Saúde da Ana"
    assert c.coleta_automatica is False
    assert c.coleta_intervalo_min == 5
    assert c.cimd_hosts == ("claude.ai",)


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"URL_PUBLICA": "http://saude.exemplo.com"},
        {"URL_PUBLICA": "https://saude.exemplo.com/mcp"},
        {"URL_PUBLICA": "https://saude.exemplo.com", "CODIGO_CADASTRO_PASSKEY": "curto"},
        {"URL_PUBLICA": "https://saude.exemplo.com", "COLETA_INTERVALO_MIN": "meia hora"},
    ],
    ids=["sem-url", "http", "com-caminho", "codigo-curto", "intervalo"],
)
def test_configuracao_invalida(env: dict[str, str]) -> None:
    with pytest.raises(ErroConfiguracao):
        ConfigServidor.do_ambiente(env)


def test_gerar_codigo(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["gerar-codigo"]) == 0
    codigo = capsys.readouterr().out.strip()
    assert len(codigo) >= 16
    assert (
        ConfigServidor.do_ambiente(
            {"URL_PUBLICA": "https://x.exemplo", "CODIGO_CADASTRO_PASSKEY": codigo}
        ).codigo_cadastro
        == codigo
    )


def test_rodar_sem_configuracao(monkeypatch: pytest.MonkeyPatch) -> None:
    for nome in ("URL_PUBLICA", "RAILWAY_PUBLIC_DOMAIN"):
        monkeypatch.delenv(nome, raising=False)
    assert cli.main(["rodar"]) == 2
