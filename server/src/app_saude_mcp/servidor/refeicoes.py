"""Gravar e apagar refeições no Google Health (tipo ``nutrition-log``), pelo MCP.

Decisões (ADR 0007):

- Cada refeição tem uma chave dada pelo cliente (a mesma do painel, como
  ``2026-12-24_1230_arroz-e-feijao``). A tabela ``google_refeicoes`` guarda, por chave, o
  nome do dataPoint criado e o hash do que foi enviado. Os valores não ficam aqui.
- Chamar de novo com a mesma chave e os mesmos valores não grava outra vez. Com valores
  diferentes, apaga o registro antigo e cria um novo: a API não deixa editar uma "comida
  anônima" (descoberta v4, NutritionLog).
- Duas chamadas ao mesmo tempo para a mesma chave esperam uma pela outra (trava
  consultiva do Postgres por chave, enquanto se fala com o Google).
- A linha nasce ``pendente`` antes da chamada ao Google. Se o processo cair depois de o
  Google criar o ponto e antes de guardar o nome, a próxima chamada procura o ponto pelo
  horário e pelo nome antes de criar outro.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

import sqlalchemy as sa
from pydantic import BaseModel, Field
from sqlalchemy.dialects.postgresql import insert

from ..coletor import repositorio as repo
from ..coletor.normalizar import PROVIDER
from ..db import esquema as e
from ..fase0 import google_health as gh

log = logging.getLogger(__name__)

TIPO = "nutrition-log"
#: Duração do intervalo gravado. A API exige início e fim; a refeição não tem fim medido.
DURACAO = timedelta(minutes=15)
MAX_NOME = 120
MAX_VALOR = 100_000.0  # limite da API para kcal e gramas

#: Nome em português (o que o cliente manda) -> MealType da API.
REFEICOES: dict[str, str] = {
    "cafe_da_manha": "BREAKFAST",
    "lanche_da_manha": "BEFORE_LUNCH",
    "almoco": "LUNCH",
    "lanche_da_tarde": "BEFORE_DINNER",
    "jantar": "DINNER",
    "ceia": "AFTER_DINNER",
    "lanche": "SNACK",
}

#: Sem nome de refeição, o tipo sai da hora local: (até o minuto do dia, exclusivo; tipo).
_FAIXAS = (
    (4 * 60, "AFTER_DINNER"),
    (10 * 60 + 30, "BREAKFAST"),
    (11 * 60 + 30, "BEFORE_LUNCH"),
    (15 * 60, "LUNCH"),
    (18 * 60 + 30, "BEFORE_DINNER"),
    (22 * 60, "DINNER"),
)

Status = Literal["criada", "ja_registrada", "substituida", "pendente", "apagada", "nao_encontrada"]


class ErroRefeicao(Exception):
    """Algo que o cliente precisa corrigir ou que a pessoa precisa fazer (mensagem pronta)."""


class ApiEscrita(Protocol):
    def criar_ponto(self, tipo_id: str, ponto: Mapping[str, Any]) -> dict[str, Any]: ...

    def apagar_pontos(self, tipo_id: str, nomes: Sequence[str]) -> dict[str, Any]: ...

    def listar_pagina(
        self, tipo_id: str, filtro: str, tamanho: int = 100
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class AcessoGoogle:
    """Como abrir o cliente do Google: lê o token guardado e monta a API."""

    carregar_token: Callable[[sa.Connection], str]
    fabrica: Callable[[str], ApiEscrita]


class Refeicao(BaseModel):
    """O que o cliente manda."""

    chave: str
    data: str
    hora: str
    nome: str
    kcal: float
    carboidratos_g: float | None = None
    gorduras_g: float | None = None
    proteinas_g: float | None = None
    quantidade: str | None = None
    refeicao: str | None = None


class ResultadoRefeicao(BaseModel):
    id_refeicao: str = Field(description="Chave da refeição (a mesma do painel)")
    status: Status = Field(
        description="criada, ja_registrada (nada mudou), substituida (valores novos), "
        "pendente (o Google ainda não confirmou), apagada ou nao_encontrada"
    )
    google_data_point: str | None = Field(
        default=None, description="Nome do registro no Google Health"
    )
    inicio: str | None = Field(default=None, description="Início gravado, ISO 8601 com fuso")
    meal_type: str | None = Field(default=None, description="Tipo de refeição no Google")
    mensagem: str


# --------------------------------------------------------------------------- montar o ponto


def _numero(nome: str, valor: float | None) -> float | None:
    if valor is None:
        return None
    if not 0 <= valor <= MAX_VALOR:
        raise ErroRefeicao(f"{nome} precisa estar entre 0 e {MAX_VALOR:.0f}.")
    return round(float(valor), 3)


def _inicio_local(dia: str, hora: str, fuso: str) -> datetime:
    try:
        d = date.fromisoformat(dia)
    except ValueError:
        raise ErroRefeicao("data precisa ser AAAA-MM-DD.") from None
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", hora.strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ErroRefeicao("hora precisa ser HH:MM (24 horas).")
    return datetime.combine(d, time(int(m[1]), int(m[2])), ZoneInfo(fuso))


def tipo_de_refeicao(refeicao: str | None, inicio: datetime) -> str:
    """MealType pelo nome dado; sem nome, pela hora local."""
    if refeicao:
        chave = _slug(refeicao).replace("-", "_")
        if chave not in REFEICOES:
            raise ErroRefeicao("refeicao precisa ser uma de: " + ", ".join(REFEICOES) + ".")
        return REFEICOES[chave]
    minutos = inicio.hour * 60 + inicio.minute
    for ate, tipo in _FAIXAS:
        if minutos < ate:
            return tipo
    return "AFTER_DINNER"


def _slug(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", sem_acento.lower()).strip("-")


def chave_padrao(dia: str, hora: str, nome: str) -> str:
    """Chave no formato do painel: AAAA-MM-DD_HHMM_nome-curto."""
    hhmm = hora.strip().replace(":", "").zfill(4)
    return f"{dia}_{hhmm}_{_slug(nome)[:40]}"


def _iso_utc(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _offset(t: datetime) -> str:
    deslocamento = t.utcoffset() or timedelta(0)
    return f"{int(deslocamento.total_seconds())}s"


def montar_ponto(r: Refeicao, fuso: str) -> tuple[dict[str, Any], datetime, str]:
    """Corpo do dataPoints.create para uma "comida anônima", o início e o nome exibido."""
    nome = " ".join(r.nome.split())
    if not nome:
        raise ErroRefeicao("nome não pode ser vazio.")
    exibido = f"{nome} ({' '.join(r.quantidade.split())})" if r.quantidade else nome
    if len(exibido) > MAX_NOME:
        raise ErroRefeicao(f"nome e quantidade juntos passam de {MAX_NOME} caracteres.")
    inicio = _inicio_local(r.data, r.hora, fuso)
    fim = inicio + DURACAO
    kcal = _numero("kcal", r.kcal)
    log_: dict[str, Any] = {
        "interval": {
            "startTime": _iso_utc(inicio),
            "endTime": _iso_utc(fim),
            "startUtcOffset": _offset(inicio),
            "endUtcOffset": _offset(fim),
        },
        "foodDisplayName": exibido,
        "mealType": tipo_de_refeicao(r.refeicao, inicio),
        "energy": {"kcal": kcal},
    }
    carbo = _numero("carboidratos_g", r.carboidratos_g)
    gordura = _numero("gorduras_g", r.gorduras_g)
    proteina = _numero("proteinas_g", r.proteinas_g)
    if carbo is not None:
        log_["totalCarbohydrate"] = {"grams": carbo}
    if gordura is not None:
        log_["totalFat"] = {"grams": gordura}
    if proteina is not None:
        log_["nutrients"] = [{"nutrient": "PROTEIN", "quantity": {"grams": proteina}}]
    return {"nutritionLog": log_}, inicio, exibido


def _hash(ponto: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(ponto, sort_keys=True).encode()).hexdigest()


# --------------------------------------------------------------------------- Google


def _resultado_da_operacao(op: Mapping[str, Any]) -> str | None:
    """Nome do dataPoint criado, ou None se a operação ainda não terminou."""
    erro = op.get("error")
    if isinstance(erro, Mapping):
        raise gh.ErroGoogle(f"o Google recusou: {erro.get('message', erro.get('code', '?'))}")
    if not op.get("done"):
        return None
    resposta = op.get("response")
    nome = resposta.get("name") if isinstance(resposta, Mapping) else None
    if not isinstance(nome, str) or not nome:
        raise gh.ErroGoogle("o Google confirmou, mas não disse o nome do registro criado.")
    return nome


def _procurar(api: ApiEscrita, inicio: datetime, exibido: str, fuso: str) -> str | None:
    """Acha um ponto já criado com este início e este nome (depois de uma queda)."""
    local = inicio.astimezone(ZoneInfo(fuso)).replace(tzinfo=None)
    ate = local + timedelta(minutes=1)
    campo = "nutrition_log.interval.civil_start_time"
    filtro = (
        f'{campo} >= "{local.isoformat(timespec="seconds")}" AND '
        f'{campo} < "{ate.isoformat(timespec="seconds")}"'
    )
    try:
        pontos = api.listar_pagina(TIPO, filtro)
    except gh.ErroGoogle as erro:
        log.warning("refeicoes: não deu para conferir pontos já criados (%s)", erro)
        return None
    for p in pontos:
        dados = p.get("nutritionLog")
        if isinstance(dados, Mapping) and dados.get("foodDisplayName") == exibido:
            nome = p.get("name")
            if isinstance(nome, str) and nome:
                return nome
    return None


def _apagar(api: ApiEscrita, nome: str) -> None:
    op = api.apagar_pontos(TIPO, [nome])
    erro = op.get("error")
    if isinstance(erro, Mapping):
        raise gh.ErroGoogle(f"o Google não apagou: {erro.get('message', erro.get('code', '?'))}")


def _abrir_api(con: sa.Connection, acesso: AcessoGoogle) -> ApiEscrita:
    linha = con.execute(
        sa.select(e.provider_credentials.c.scope).where(
            e.provider_credentials.c.provider == PROVIDER
        )
    ).one_or_none()
    if linha is not None and gh.SCOPE_NUTRICAO_ESCRITA not in str(linha.scope).split():
        raise ErroRefeicao(
            "O Google ainda não deu a este servidor permissão para gravar alimentação. "
            "Reconecte o Google em /admin e marque a permissão de nutrição."
        )
    try:
        token = acesso.carregar_token(con)
    except repo.GoogleDesconectado as erro:
        raise ErroRefeicao(str(erro)) from None
    return acesso.fabrica(token)


@contextlib.contextmanager
def _trava(engine: sa.Engine, chave: str) -> Iterator[sa.Connection]:
    """Trava consultiva por chave, na sessão: vale entre transações e cai se o processo cair."""
    with engine.connect() as con:
        with con.begin():
            con.execute(sa.text("SET LOCAL lock_timeout = '30s'"))
            con.execute(sa.text("SELECT pg_advisory_lock(hashtextextended(:k, 7))"), {"k": chave})
        try:
            yield con
        finally:
            if con.in_transaction():
                con.rollback()
            con.execute(sa.text("SELECT pg_advisory_unlock(hashtextextended(:k, 7))"), {"k": chave})
            con.commit()


def _ler(con: sa.Connection, chave: str) -> Any:
    with con.begin():
        return con.execute(
            sa.select(e.google_refeicoes).where(e.google_refeicoes.c.chave == chave)
        ).one_or_none()


# --------------------------------------------------------------------------- operações


def registrar(
    engine: sa.Engine,
    acesso: AcessoGoogle,
    fuso: str,
    r: Refeicao,
    agora: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ResultadoRefeicao:
    chave = r.chave.strip()
    if not re.fullmatch(r"[A-Za-z0-9_\-:.]{1,120}", chave):
        raise ErroRefeicao("id_refeicao: só letras sem acento, números, _ - : . (até 120).")
    ponto, inicio, exibido = montar_ponto(r, fuso)
    conteudo = _hash(ponto)
    meal = str(ponto["nutritionLog"]["mealType"])

    def saida(status: Status, nome: str | None, mensagem: str) -> ResultadoRefeicao:
        return ResultadoRefeicao(
            id_refeicao=chave,
            status=status,
            google_data_point=nome,
            inicio=inicio.isoformat(),
            meal_type=meal,
            mensagem=mensagem,
        )

    with _trava(engine, chave) as con:
        linha = _ler(con, chave)
        if linha is not None and linha.estado == "gravada" and linha.conteudo_hash == conteudo:
            return saida(
                "ja_registrada",
                linha.data_point,
                "Esta refeição já estava no Google Health com estes valores; nada foi "
                "gravado de novo.",
            )
        with con.begin():
            api = _abrir_api(con, acesso)
        antigo: str | None = linha.data_point if linha is not None else None
        if linha is not None and antigo is None and linha.inicio and linha.nome_exibido:
            # Uma tentativa anterior não terminou: o ponto pode já existir no Google.
            antigo = _procurar(api, linha.inicio, linha.nome_exibido, fuso)
            if antigo and linha.conteudo_hash == conteudo:
                with con.begin():
                    _gravar(con, chave, antigo, conteudo, inicio, exibido, agora())
                return saida(
                    "ja_registrada",
                    antigo,
                    "Achei no Google Health o registro de uma tentativa anterior; nada foi "
                    "gravado de novo.",
                )
        if antigo:
            _apagar(api, antigo)
        # Antes de chamar o Google, deixa escrito o que vai ser criado, para achar o ponto
        # se o processo cair entre a criação e a gravação do nome.
        with con.begin():
            valores = {
                "estado": "pendente",
                "data_point": None,
                "conteudo_hash": conteudo,
                "inicio": inicio,
                "nome_exibido": exibido,
                "atualizado_em": agora(),
            }
            con.execute(
                insert(e.google_refeicoes)
                .values(chave=chave, **valores)
                .on_conflict_do_update(index_elements=["chave"], set_=valores)
            )
        nome = _resultado_da_operacao(api.criar_ponto(TIPO, ponto))
        if nome is None:
            return saida(
                "pendente",
                None,
                "O Google aceitou o pedido, mas ainda não confirmou. Chame de novo com o "
                "mesmo id_refeicao daqui a pouco; não vai duplicar.",
            )
        with con.begin():
            _gravar(con, chave, nome, conteudo, inicio, exibido, agora())
    if antigo:
        return saida("substituida", nome, "Registro antigo apagado e o novo gravado no Google.")
    return saida("criada", nome, "Refeição gravada no Google Health.")


def _gravar(
    con: sa.Connection,
    chave: str,
    nome: str,
    conteudo: str,
    inicio: datetime,
    exibido: str,
    quando: datetime,
) -> None:
    con.execute(
        sa.update(e.google_refeicoes)
        .where(e.google_refeicoes.c.chave == chave)
        .values(
            estado="gravada",
            data_point=nome,
            conteudo_hash=conteudo,
            inicio=inicio,
            nome_exibido=exibido,
            atualizado_em=quando,
        )
    )


def apagar(engine: sa.Engine, acesso: AcessoGoogle, fuso: str, chave: str) -> ResultadoRefeicao:
    chave = chave.strip()
    with _trava(engine, chave) as con:
        linha = _ler(con, chave)
        if linha is None:
            return ResultadoRefeicao(
                id_refeicao=chave,
                status="nao_encontrada",
                mensagem="Não há refeição com este id_refeicao gravada por este servidor.",
            )
        with con.begin():
            api = _abrir_api(con, acesso)
        nome: str | None = linha.data_point
        if nome is None and linha.inicio is not None and linha.nome_exibido:
            nome = _procurar(api, linha.inicio, linha.nome_exibido, fuso)
        if nome:
            _apagar(api, nome)
        with con.begin():
            con.execute(sa.delete(e.google_refeicoes).where(e.google_refeicoes.c.chave == chave))
    return ResultadoRefeicao(
        id_refeicao=chave,
        status="apagada",
        google_data_point=nome,
        mensagem="Refeição apagada do Google Health."
        if nome
        else "Não havia registro no Google para esta chave; a chave foi esquecida.",
    )
