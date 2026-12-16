"""Rota C da fase 0: ler o ZIP da exportação agendada do Health Connect.

O esquema do SQLite é interno e não é documentado pelo Google. Os nomes abaixo vêm do
código-fonte do módulo HealthFitness do Android (AOSP), lido num espelho de outubro de 2026:

- ``ExportManager``: o ZIP leva um único arquivo ``health_connect_export.db``;
- ``RecordHelper``: ``row_id``, ``uuid``, ``app_info_id``, ``last_modified_time``…;
- ``IntervalRecordHelper``: ``start_time``/``end_time`` em milissegundos desde 1970 (UTC) e
  ``start_zone_offset``/``end_zone_offset`` em segundos;
- ``StepsRecordHelper``: tabela ``steps_record_table``, coluna ``count``;
- ``SleepSessionRecordHelper``/``SleepStageRecordHelper``: ``sleep_session_record_table`` e
  ``sleep_stages_table`` (``parent_key``, ``stage_start_time``, ``stage_end_time``,
  ``stage_type``);
- ``AppInfoHelper``: ``application_info_table`` (``row_id``, ``package_name``, ``app_name``).

O Health Connect é atualizado pela Play Store, então o aparelho pode ter outra versão.
Por isso :func:`validar_esquema` confere tudo antes de ler e para com uma mensagem clara.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import zipfile
from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

NOME_DB_ESPERADO = "health_connect_export.db"
CABECALHO_SQLITE = b"SQLite format 3\x00"
PACOTE_SAMSUNG_HEALTH = "com.sec.android.app.shealth"

ESQUEMA_ESPERADO: dict[str, frozenset[str]] = {
    "application_info_table": frozenset({"row_id", "package_name", "app_name"}),
    "steps_record_table": frozenset(
        {"row_id", "uuid", "app_info_id", "start_time", "start_zone_offset", "end_time", "count"}
    ),
    "sleep_session_record_table": frozenset(
        {
            "row_id",
            "uuid",
            "app_info_id",
            "start_time",
            "start_zone_offset",
            "end_time",
            "end_zone_offset",
        }
    ),
    "sleep_stages_table": frozenset(
        {"parent_key", "stage_start_time", "stage_end_time", "stage_type"}
    ),
}

#: SleepSessionRecord.StageType: AWAKE=1, AWAKE_OUT_OF_BED=3, AWAKE_IN_BED=7 não contam como sono.
ESTAGIOS_ACORDADO = frozenset({1, 3, 7})


class ErroExportacao(Exception):
    """O arquivo não é o que esperamos. A mensagem diz o que foi encontrado."""


class EsquemaInesperado(ErroExportacao):
    """O SQLite abriu, mas faltam tabelas ou colunas esperadas."""


@contextmanager
def abrir_exportacao(caminho_zip: Path) -> Iterator[sqlite3.Connection]:
    """Extrai o banco do ZIP para uma pasta temporária e abre só para leitura."""
    if not caminho_zip.is_file():
        raise ErroExportacao(f"Arquivo não encontrado: {caminho_zip}")
    try:
        zf = zipfile.ZipFile(caminho_zip)
    except zipfile.BadZipFile as e:
        raise ErroExportacao(f"{caminho_zip.name} não é um ZIP válido ({e}).") from e
    with zf, tempfile.TemporaryDirectory(prefix="hc-export-") as tmp:
        nomes = zf.namelist()
        candidatos = [n for n in nomes if Path(n).name == NOME_DB_ESPERADO] or [
            n for n in nomes if n.lower().endswith((".db", ".sqlite", ".sqlite3"))
        ]
        if not candidatos:
            raise ErroExportacao(
                f"Nenhum banco .db dentro de {caminho_zip.name}. Arquivos no ZIP: {nomes[:20]}"
            )
        destino = Path(tmp) / "export.db"  # nome fixo: nada do ZIP vira caminho no disco
        with zf.open(candidatos[0]) as origem, destino.open("wb") as saida:
            shutil.copyfileobj(origem, saida)
        with destino.open("rb") as f:
            if f.read(len(CABECALHO_SQLITE)) != CABECALHO_SQLITE:
                raise ErroExportacao(
                    f"{candidatos[0]} não é um banco SQLite. A exportação pode estar "
                    "criptografada ou corrompida; refaça a exportação no celular."
                )
        conexao = sqlite3.connect(f"file:{destino}?mode=ro", uri=True)
        try:
            yield conexao
        finally:
            conexao.close()


def inspecionar(conexao: sqlite3.Connection) -> dict[str, list[str]]:
    """Tabelas e colunas do banco, sem ler nenhum valor."""
    tabelas = [
        str(r[0])
        for r in conexao.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
        )
    ]
    return {t: [str(c[1]) for c in conexao.execute(f'PRAGMA table_info("{t}")')] for t in tabelas}


def validar_esquema(esquema: Mapping[str, list[str]]) -> None:
    problemas: list[str] = []
    for tabela, colunas in ESQUEMA_ESPERADO.items():
        if tabela not in esquema:
            problemas.append(f"falta a tabela {tabela}")
            continue
        faltando = sorted(colunas - set(esquema[tabela]))
        if faltando:
            problemas.append(
                f"{tabela} sem as colunas {', '.join(faltando)} (tem: {', '.join(esquema[tabela])})"
            )
    if problemas:
        parecidas = sorted(t for t in esquema if "step" in t or "sleep" in t or "app" in t)
        raise EsquemaInesperado(
            "O esquema do Health Connect não é o esperado; nada foi lido. "
            + "; ".join(problemas)
            + f". Tabelas parecidas no arquivo: {parecidas or 'nenhuma'}. "
            "Rode 'uv run fase0 hc-esquema' e abra uma issue com a lista de tabelas (ela não tem dados)."
        )


def _dia_local(epoch_ms: int, offset_s: int | None) -> date:
    fuso = timezone(timedelta(seconds=offset_s or 0))
    return datetime.fromtimestamp(epoch_ms / 1000, tz=fuso).date()


def _iso(epoch_ms: int | None) -> str | None:
    return None if epoch_ms is None else datetime.fromtimestamp(epoch_ms / 1000, tz=UTC).isoformat()


@dataclass
class InventarioTabela:
    tabela: str
    registros: int
    apps: dict[str, int] = field(default_factory=dict)
    primeiro: str | None = None
    ultimo: str | None = None


@dataclass
class RelatorioRotaC:
    gerado_em: str
    inicio: str
    fim: str
    pacote: str
    esquema: dict[str, list[str]]
    inventario: list[InventarioTabela]
    #: dia -> pacote -> passos (somados por app; o Health Connect não desduplica aqui)
    passos_por_dia_app: dict[str, dict[str, int]]
    #: dia -> minutos dormindo, só do pacote escolhido (sono conta no dia em que termina)
    sono_minutos_por_dia: dict[str, int]
    #: dia -> minutos entre início e fim da sessão, do pacote escolhido
    sono_na_cama_minutos_por_dia: dict[str, int]
    passos_por_dia: dict[str, int] = field(default_factory=dict)


def _apps(conexao: sqlite3.Connection) -> dict[int, str]:
    return {
        int(r[0]): str(r[1] or "?")
        for r in conexao.execute("SELECT row_id, package_name FROM application_info_table")
    }


def inventariar(
    conexao: sqlite3.Connection, esquema: Mapping[str, list[str]]
) -> list[InventarioTabela]:
    """Para cada tabela *_record_table: quantos registros, de quais apps, primeiro e último."""
    apps = _apps(conexao)
    saida: list[InventarioTabela] = []
    for tabela, colunas in sorted(esquema.items()):
        if not tabela.endswith("_record_table"):
            continue
        tempo = "start_time" if "start_time" in colunas else ("time" if "time" in colunas else None)
        total = int(conexao.execute(f'SELECT COUNT(*) FROM "{tabela}"').fetchone()[0])  # noqa: S608
        item = InventarioTabela(tabela, total)
        if "app_info_id" in colunas:
            for app_id, n in conexao.execute(
                f'SELECT app_info_id, COUNT(*) FROM "{tabela}" GROUP BY app_info_id'  # noqa: S608
            ):
                item.apps[apps.get(int(app_id) if app_id is not None else -1, "?")] = int(n)
        if tempo:
            minimo, maximo = conexao.execute(
                f'SELECT MIN("{tempo}"), MAX("{tempo}") FROM "{tabela}"'  # noqa: S608
            ).fetchone()
            item.primeiro, item.ultimo = _iso(minimo), _iso(maximo)
        saida.append(item)
    return saida


def passos_diarios(
    conexao: sqlite3.Connection, inicio: date, fim: date
) -> dict[str, dict[str, int]]:
    """Passos por dia local (início do registro) e por app, na janela [inicio, fim)."""
    apps = _apps(conexao)
    total: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for inicio_ms, offset, contagem, app_id in conexao.execute(
        "SELECT start_time, start_zone_offset, count, app_info_id FROM steps_record_table"
    ):
        dia = _dia_local(int(inicio_ms), offset)
        if inicio <= dia < fim:
            total[dia.isoformat()][apps.get(int(app_id), "?")] += int(contagem)
    return {d: dict(v) for d, v in sorted(total.items())}


def sono_diario(
    conexao: sqlite3.Connection, inicio: date, fim: date, pacote: str
) -> tuple[dict[str, int], dict[str, int]]:
    """(minutos dormindo, minutos na cama) por dia local de término, para um app."""
    apps = _apps(conexao)
    estagios: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
    for pai, ini, fim_ms, tipo in conexao.execute(
        "SELECT parent_key, stage_start_time, stage_end_time, stage_type FROM sleep_stages_table"
    ):
        estagios[int(pai)].append((int(ini), int(fim_ms), int(tipo)))
    dormindo: dict[str, int] = defaultdict(int)
    na_cama: dict[str, int] = defaultdict(int)
    for row_id, ini, fim_ms, offset_fim, app_id in conexao.execute(
        "SELECT row_id, start_time, end_time, end_zone_offset, app_info_id "
        "FROM sleep_session_record_table"
    ):
        if apps.get(int(app_id)) != pacote:
            continue
        dia = _dia_local(int(fim_ms), offset_fim)
        if not inicio <= dia < fim:
            continue
        minutos_cama = (int(fim_ms) - int(ini)) / 60000
        da_sessao = estagios.get(int(row_id), [])
        if da_sessao:
            minutos_sono = sum(
                (f - i) / 60000 for i, f, t in da_sessao if t not in ESTAGIOS_ACORDADO
            )
        else:
            minutos_sono = minutos_cama
        dormindo[dia.isoformat()] += round(minutos_sono)
        na_cama[dia.isoformat()] += round(minutos_cama)
    return dict(sorted(dormindo.items())), dict(sorted(na_cama.items()))


def gerar_relatorio(
    caminho_zip: Path,
    inicio: date,
    fim: date,
    pacote: str = PACOTE_SAMSUNG_HEALTH,
    agora: datetime | None = None,
) -> RelatorioRotaC:
    agora = agora or datetime.now(UTC)
    with abrir_exportacao(caminho_zip) as conexao:
        esquema = inspecionar(conexao)
        validar_esquema(esquema)
        passos_app = passos_diarios(conexao, inicio, fim)
        dormindo, na_cama = sono_diario(conexao, inicio, fim, pacote)
        inventario = inventariar(conexao, esquema)
    return RelatorioRotaC(
        gerado_em=agora.isoformat(),
        inicio=inicio.isoformat(),
        fim=fim.isoformat(),
        pacote=pacote,
        esquema=esquema,
        inventario=inventario,
        passos_por_dia_app=passos_app,
        sono_minutos_por_dia=dormindo,
        sono_na_cama_minutos_por_dia=na_cama,
        passos_por_dia={d: por_app.get(pacote, 0) for d, por_app in passos_app.items()},
    )


def relatorio_markdown(rel: RelatorioRotaC) -> str:
    def curta(v: str | None) -> str:
        return v[:16].replace("T", " ") if v else "-"

    linhas = [
        "# Fase 0, rota C: exportação do Health Connect",
        "",
        f"Janela: {rel.inicio} até {rel.fim} (fim exclusivo). App comparado: `{rel.pacote}`.",
        "",
        "## O que existe no arquivo",
        "",
        "| Tabela | Registros | Apps | Primeiro (UTC) | Último (UTC) |",
        "|---|---|---|---|---|",
    ]
    for t in rel.inventario:
        apps = "; ".join(f"{k} ({v})" for k, v in t.apps.items()) or "-"
        linhas.append(
            f"| `{t.tabela}` | {t.registros} | {apps} | {curta(t.primeiro)} | {curta(t.ultimo)} |"
        )
    linhas += [
        "",
        "## Totais diários",
        "",
        "Passos somados por app, sem a desduplicação que o Health Connect faz ao agregar. "
        "Sono do app comparado, no dia em que termina.",
        "",
        "| Dia | Passos (app comparado) | Passos por app | Sono (min) | Na cama (min) |",
        "|---|---|---|---|---|",
    ]
    dias = sorted(set(rel.passos_por_dia_app) | set(rel.sono_minutos_por_dia))
    for dia in dias:
        por_app = (
            "; ".join(f"{k}: {v}" for k, v in rel.passos_por_dia_app.get(dia, {}).items()) or "-"
        )
        linhas.append(
            f"| {dia} | {rel.passos_por_dia.get(dia, '-')} | {por_app} | "
            f"{rel.sono_minutos_por_dia.get(dia, '-')} | {rel.sono_na_cama_minutos_por_dia.get(dia, '-')} |"
        )
    linhas += ["", "## Tabelas e colunas", ""]
    for tabela, colunas in rel.esquema.items():
        linhas.append(f"- `{tabela}`: {', '.join(colunas)}")
    linhas.append("")
    return "\n".join(linhas)
