"""Fixtures dos testes: exportação sintética do Health Connect (fase 0) e Postgres (fase 1).

Nenhum dado real."""

from __future__ import annotations

import os
import sqlite3
import zipfile
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa

from app_saude_mcp import db
from app_saude_mcp.config import url_do_banco
from app_saude_mcp.db import esquema

BRT = -3 * 3600  # America/Sao_Paulo, sem horário de verão


def ms(ano: int, mes: int, dia: int, hora: int, minuto: int = 0) -> int:
    """Instante em UTC, em milissegundos."""
    return int(datetime(ano, mes, dia, hora, minuto, tzinfo=UTC).timestamp() * 1000)


def criar_banco(caminho: Path, sem_coluna_count: bool = False) -> None:
    con = sqlite3.connect(caminho)
    con.executescript(
        f"""
        CREATE TABLE application_info_table (
            row_id INTEGER PRIMARY KEY, package_name TEXT, app_name TEXT, app_icon BLOB
        );
        CREATE TABLE steps_record_table (
            row_id INTEGER PRIMARY KEY, uuid BLOB, app_info_id INTEGER, last_modified_time INTEGER,
            start_time INTEGER, start_zone_offset INTEGER, end_time INTEGER,
            end_zone_offset INTEGER, local_date INTEGER
            {"" if sem_coluna_count else ", count INTEGER"}
        );
        CREATE TABLE sleep_session_record_table (
            row_id INTEGER PRIMARY KEY, uuid BLOB, app_info_id INTEGER, last_modified_time INTEGER,
            start_time INTEGER, start_zone_offset INTEGER, end_time INTEGER,
            end_zone_offset INTEGER, notes TEXT, title TEXT
        );
        CREATE TABLE sleep_stages_table (
            row_id INTEGER PRIMARY KEY, parent_key INTEGER, stage_start_time INTEGER,
            stage_end_time INTEGER, stage_type INTEGER
        );
        CREATE TABLE heart_rate_record_table (
            row_id INTEGER PRIMARY KEY, uuid BLOB, app_info_id INTEGER,
            start_time INTEGER, start_zone_offset INTEGER, end_time INTEGER, end_zone_offset INTEGER
        );
        CREATE TABLE weight_record_table (
            row_id INTEGER PRIMARY KEY, uuid BLOB, app_info_id INTEGER, time INTEGER,
            zone_offset INTEGER, weight REAL
        );
        INSERT INTO application_info_table (row_id, package_name, app_name) VALUES
            (1, 'com.sec.android.app.shealth', 'Samsung Health'),
            (2, 'com.google.android.apps.fitness', 'Fit');
        """
    )
    if not sem_coluna_count:
        passos = [
            # 10 de dezembro, 23:30 em Brasília = 11 de dezembro 02:30 UTC: conta no dia 10.
            (1, ms(2026, 12, 11, 2, 30), ms(2026, 12, 11, 2, 45), 500),
            (1, ms(2026, 12, 11, 12), ms(2026, 12, 11, 13), 4000),
            (1, ms(2026, 12, 11, 20), ms(2026, 12, 11, 21), 1000),
            (2, ms(2026, 12, 11, 12), ms(2026, 12, 11, 13), 3900),  # outro app, mesmo período
        ]
        con.executemany(
            "INSERT INTO steps_record_table "
            "(app_info_id, start_time, start_zone_offset, end_time, end_zone_offset, count) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(a, i, BRT, f, BRT, c) for a, i, f, c in passos],
        )
    # Noite de 10 para 11: 23:00 às 07:00 (BRT) = 02:00 às 10:00 UTC do dia 11, com estágios.
    con.execute(
        "INSERT INTO sleep_session_record_table "
        "(row_id, app_info_id, start_time, start_zone_offset, end_time, end_zone_offset) "
        "VALUES (1, 1, ?, ?, ?, ?)",
        (ms(2026, 12, 11, 2), BRT, ms(2026, 12, 11, 10), BRT),
    )
    con.executemany(
        "INSERT INTO sleep_stages_table (parent_key, stage_start_time, stage_end_time, stage_type) "
        "VALUES (1, ?, ?, ?)",
        [
            (ms(2026, 12, 11, 2), ms(2026, 12, 11, 2, 20), 1),  # acordado 20 min
            (ms(2026, 12, 11, 2, 20), ms(2026, 12, 11, 5), 4),  # leve 160
            (ms(2026, 12, 11, 5), ms(2026, 12, 11, 7), 5),  # profundo 120
            (ms(2026, 12, 11, 7), ms(2026, 12, 11, 9, 40), 6),  # REM 160
            (ms(2026, 12, 11, 9, 40), ms(2026, 12, 11, 10), 7),  # acordado na cama 20
        ],
    )
    # Cochilo sem estágios, outro app (não entra no app comparado).
    con.execute(
        "INSERT INTO sleep_session_record_table "
        "(row_id, app_info_id, start_time, start_zone_offset, end_time, end_zone_offset) "
        "VALUES (2, 2, ?, ?, ?, ?)",
        (ms(2026, 12, 11, 17), BRT, ms(2026, 12, 11, 18), BRT),
    )
    con.commit()
    con.close()


@pytest.fixture
def exportacao(tmp_path: Path) -> Callable[..., Path]:
    contador = iter(range(1000))

    def fazer(nome_db: str = "health_connect_export.db", **kwargs: bool) -> Path:
        n = next(contador)
        db = tmp_path / f"origem-{n}.db"
        criar_banco(db, **kwargs)
        zip_path = tmp_path / f"Health Connect {n}.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.write(db, nome_db)
        return zip_path

    return fazer


# --------------------------------------------------------------------------- Postgres (fase 1)


@pytest.fixture(scope="session")
def url_banco() -> str:
    """Postgres de verdade (spec: nada de SQLite no lugar do Postgres).

    No CI vem do contêiner de serviço; localmente, exporte TEST_DATABASE_URL. O banco
    apontado é apagado e recriado: nunca aponte para um banco com dados reais.
    """
    bruto = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not bruto:
        if os.environ.get("CI"):
            pytest.fail("TEST_DATABASE_URL não definido no CI.")
        pytest.skip("Defina TEST_DATABASE_URL para rodar os testes com Postgres.")
    url = url_do_banco({"DATABASE_URL": bruto})
    real = os.environ.get("DATABASE_URL", "").strip()
    if real and url_do_banco({"DATABASE_URL": real}) == url:
        pytest.fail(
            "TEST_DATABASE_URL aponta para o mesmo banco de DATABASE_URL. Os testes apagam o banco."
        )
    engine = sa.create_engine(url)
    with engine.begin() as con:
        con.execute(sa.text("DROP SCHEMA public CASCADE"))
        con.execute(sa.text("CREATE SCHEMA public"))
    engine.dispose()
    db.migrar(url)
    return url


@pytest.fixture
def engine(url_banco: str) -> Iterator[sa.Engine]:
    """Engine com todas as tabelas vazias."""
    eng = sa.create_engine(url_banco)
    nomes = ", ".join(t.name for t in esquema.metadata.sorted_tables)
    with eng.begin() as con:
        con.execute(sa.text(f"TRUNCATE {nomes} RESTART IDENTITY CASCADE"))
    yield eng
    eng.dispose()
