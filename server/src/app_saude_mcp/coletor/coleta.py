"""Coletor da Google Health API (rota A): incremental, carga inicial e reconciliação.

Cada tipo é um *fluxo* com estado próprio em ``sync_state``: ``pontos:<tipo>`` lê
``dataPoints.list`` e ``rollup:<tipo>`` lê ``dataPoints:dailyRollUp``. A regra que
garante "sem buraco nem duplicata" é sempre a mesma: lê uma janela até a última página
e só então grava os registros e avança o cursor, na mesma transação. Se o processo
morrer no meio, a transação é desfeita e o cursor fica onde estava; a próxima execução
relê a mesma janela e o upsert absorve a repetição.

Falhas (spec, "Coletor da Google Health API" › "Falhas"):

- 401: o cliente renova o access token uma vez e repete (``ClienteGoogleHealth``).
- ``invalid_grant``: para a coleta, marca o Google como desconectado e abre um alerta
  que diz como fazer o login de novo.
- 429 e 5xx: backoff exponencial com jitter respeitando ``Retry-After`` (no cliente); se
  ainda falhar, o fluxo registra o erro e o próximo ciclo retoma do ponto salvo.
- Campo desconhecido: vai inteiro no payload.
- 24 horas sem dado novo de nenhum tipo: alerta.
"""

from __future__ import annotations

import logging
import time as relogio_mono
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from functools import partial
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import sqlalchemy as sa

from ..config import ConfigColeta
from ..db import esquema as e
from ..fase0.google_health import ErroGoogle, LoginNecessario, TipoDado
from . import repositorio as repo
from .alertas import (
    ALERTA_DESCONECTADO,
    ALERTA_SEM_DADOS,
    Notificador,
    mensagem_desconectado,
    mensagem_sem_dados,
)
from .normalizar import (
    Janela,
    Registro,
    RollupDia,
    faixa_ref,
    filtro,
    normalizar_pontos,
    normalizar_rollups,
    tipo_por_id,
)
from .resumo import recalcular_pendentes

log = logging.getLogger(__name__)

#: Chave da trava de sessão do Postgres: dois ciclos nunca rodam juntos no mesmo banco.
CHAVE_TRAVA = 7_301_265_001

#: Se a API devolver vazio numa janela onde o banco tem mais que isto, a reconciliação
#: não apaga nada (proteção contra uma resposta vazia por engano).
LIMITE_APAGAR_TUDO = 10


class Api(Protocol):
    def listar(self, tipo: TipoDado, filtro: str) -> Iterator[dict[str, Any]]: ...

    def rollup_diario(self, tipo: TipoDado, inicio: date, fim: date) -> list[dict[str, Any]]: ...


FabricaApi = Callable[[str], Api]


@dataclass(frozen=True)
class Fluxo:
    tipo: TipoDado
    rollup: bool

    @property
    def nome(self) -> str:
        return f"{'rollup' if self.rollup else 'pontos'}:{self.tipo.id}"


@dataclass
class Resultado:
    status: str = "ok"  # ok | com_erros | desconectado | ocupado
    gravados: int = 0
    apagados: int = 0
    janelas_carga: int = 0
    dias_recalculados: int = 0
    erros: dict[str, str] = field(default_factory=dict)
    alertas: list[str] = field(default_factory=list)

    def como_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "gravados": self.gravados,
            "apagados": self.apagados,
            "janelas_carga": self.janelas_carga,
            "dias_recalculados": self.dias_recalculados,
            "fluxos_com_erro": sorted(self.erros),
            "alertas": self.alertas,
        }


class Desconectado(Exception):
    """Interrompe o ciclo: o Google não aceita mais o refresh token."""


class Coletor:
    def __init__(
        self,
        engine: sa.Engine,
        fabrica_api: FabricaApi,
        carregar_token: Callable[[sa.Connection], str],
        notificador: Notificador,
        config: ConfigColeta | None = None,
        agora: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._fabrica_api = fabrica_api
        self._carregar_token = carregar_token
        self._notificador = notificador
        self.config = config or ConfigColeta()
        self._agora = agora
        self.fluxos: tuple[Fluxo, ...] = tuple(
            [Fluxo(tipo_por_id(t), rollup=False) for t in self.config.tipos]
            + [Fluxo(tipo_por_id(t), rollup=True) for t in self.config.tipos_rollup]
        )

    # ------------------------------------------------------------------ Entradas

    def ciclo(
        self, max_janelas_carga: int | None = 20, reconciliar: bool | None = None
    ) -> Resultado:
        """Um ciclo completo: incremental, um pedaço da carga inicial, reconciliação se
        estiver na hora, recálculo dos dias e checagem de dado parado."""
        return self._rodar("ciclo", max_janelas_carga, incremental=True, reconciliar=reconciliar)

    def carga_inicial(self, max_janelas: int | None = None) -> Resultado:
        return self._rodar("carga_inicial", max_janelas, incremental=False, reconciliar=False)

    def reconciliacao(self) -> Resultado:
        return self._rodar("reconciliacao", 0, incremental=False, reconciliar=True)

    # ------------------------------------------------------------------ Execução

    @contextmanager
    def _trava(self) -> Iterator[bool]:
        with self._engine.connect() as con:
            ok = bool(con.scalar(sa.select(sa.func.pg_try_advisory_lock(CHAVE_TRAVA))))
            con.commit()
            try:
                yield ok
            finally:
                if ok:
                    con.execute(sa.select(sa.func.pg_advisory_unlock(CHAVE_TRAVA)))
                    con.commit()

    def _rodar(
        self,
        kind: str,
        max_janelas: int | None,
        incremental: bool,
        reconciliar: bool | None,
    ) -> Resultado:
        res = Resultado()
        with self._trava() as livre:
            if not livre:
                res.status = "ocupado"
                log.info("coleta_ocupada", extra={"kind": kind})
                return res
            inicio = relogio_mono.monotonic()
            run_id = self._abrir_execucao(kind)
            try:
                self._executar(res, max_janelas, incremental, reconciliar)
            except BaseException:
                self._fechar_execucao(run_id, "falhou", res)
                raise
            res.dias_recalculados = recalcular_pendentes(
                self._engine,
                self.config.fuso,
                self._agora(),
                fonte_preferida=self.config.fonte_preferida,
            )[0]
            if res.status != "desconectado":
                self._checar_dado_parado(res)
            if res.status == "ok" and res.erros:
                res.status = "com_erros"
            self._fechar_execucao(run_id, res.status, res)
            log.info(
                "coleta_fim",
                extra={
                    "kind": kind,
                    "duracao_s": round(relogio_mono.monotonic() - inicio, 2),
                    **res.como_dict(),
                },
            )
        return res

    def _executar(
        self,
        res: Resultado,
        max_janelas: int | None,
        incremental: bool,
        reconciliar: bool | None,
    ) -> None:
        try:
            with self._engine.connect() as con:
                token = self._carregar_token(con)
        except repo.GoogleDesconectado as e:
            res.status = "desconectado"
            res.erros["credencial"] = str(e)
            return
        api = self._fabrica_api(token)
        try:
            if incremental:
                for f in self.fluxos:
                    self._passo(res, f, partial(self._incremental, api, f, res))
            if max_janelas != 0:
                for f in self.fluxos:
                    self._passo(res, f, partial(self._carga, api, f, res, max_janelas))
            for f in self.fluxos:
                if reconciliar is False:
                    break
                acao = partial(self._reconciliar, api, f, res, forcar=bool(reconciliar))
                self._passo(res, f, acao)
        except Desconectado:
            res.status = "desconectado"

    def _passo(self, res: Resultado, f: Fluxo, acao: Callable[[], None]) -> None:
        if f.nome in res.erros:
            return  # esse fluxo já falhou neste ciclo; tenta de novo no próximo
        try:
            acao()
        except LoginNecessario as e:
            self._desconectar(res, str(e))
            raise Desconectado from e
        except ErroGoogle as e:
            res.erros[f.nome] = str(e)
            with self._engine.begin() as con:
                repo.registrar_erro(con, f.nome, str(e), self._agora())
            log.warning("fluxo_falhou", extra={"fluxo": f.nome, "erro": type(e).__name__})

    # ------------------------------------------------------------------ Leitura

    def _ler(
        self, api: Api, f: Fluxo, janela: Janela
    ) -> tuple[list[Registro] | list[RollupDia], int]:
        if f.rollup:
            d0, d1 = janela.dias()
            return normalizar_rollups(f.tipo, api.rollup_diario(f.tipo, d0, d1)), 0
        pontos = list(api.listar(f.tipo, filtro(f.tipo, janela)))
        return normalizar_pontos(f.tipo, pontos, self.config.fuso)

    def _gravar(self, con: sa.Connection, f: Fluxo, itens: Sequence[Any]) -> int:
        agora = self._agora()
        if f.rollup:
            return len(repo.gravar_rollups(con, itens, agora))
        return len(repo.gravar_registros(con, itens, self.config.fuso, agora))

    def _hoje_local(self) -> date:
        return self._agora().astimezone(ZoneInfo(self.config.fuso)).date()

    # ------------------------------------------------------------------ Incremental

    def _incremental(self, api: Api, f: Fluxo, res: Resultado) -> None:
        agora = self._agora()
        with self._engine.begin() as con:
            st = repo.estado(con, f.nome)
            if st.backfill_anchor is None:
                repo.atualizar_estado(
                    con,
                    f.nome,
                    agora,
                    backfill_anchor=self._hoje_local(),
                    backfill_cursor=self._hoje_local() + timedelta(days=1),
                )
        base = st.incremental_cursor or agora
        janela = Janela(base - timedelta(hours=self.config.sobreposicao_horas), agora)
        itens, descartados = self._ler(api, f, janela)
        with self._engine.begin() as con:
            repo.estado(con, f.nome, travar=True)
            self._gravar(con, f, itens)
            repo.atualizar_estado(
                con,
                f.nome,
                self._agora(),
                incremental_cursor=agora,
                last_success_at=self._agora(),
                last_error=None,
                last_error_at=None,
            )
        res.gravados += len(itens)
        if descartados:
            log.info("pontos_descartados", extra={"fluxo": f.nome, "quantidade": descartados})

    # ------------------------------------------------------------------ Carga inicial

    def _carga(self, api: Api, f: Fluxo, res: Resultado, max_janelas: int | None) -> None:
        feitas = 0
        passo = timedelta(days=self.config.janela_carga_dias)
        while max_janelas is None or feitas < max_janelas:
            with self._engine.begin() as con:
                st = repo.estado(con, f.nome)
                if st.backfill_cursor is None:
                    hoje = self._hoje_local()
                    repo.atualizar_estado(
                        con,
                        f.nome,
                        self._agora(),
                        backfill_anchor=hoje,
                        backfill_cursor=hoje + timedelta(days=1),
                    )
                    st = repo.estado(con, f.nome)
            if st.backfill_done or st.backfill_cursor is None:
                return
            fim = st.backfill_cursor
            inicio = fim - passo
            limite = self.config.data_inicial
            if limite is not None:
                if fim <= limite:
                    with self._engine.begin() as con:
                        repo.atualizar_estado(con, f.nome, self._agora(), backfill_done=True)
                    return
                inicio = max(inicio, limite)
            itens, _ = self._ler(api, f, Janela.de_dias(inicio, fim))
            com_dado = any(i.com_valor if isinstance(i, RollupDia) else True for i in itens)
            with self._engine.begin() as con:
                atual = repo.estado(con, f.nome, travar=True)
                if atual.backfill_cursor != fim:
                    return  # outra execução já avançou esta janela
                self._gravar(con, f, itens)
                vazias = 0 if com_dado else atual.backfill_empty_windows + 1
                terminou = vazias >= self.config.janelas_vazias_para_parar or (
                    limite is not None and inicio <= limite
                )
                repo.atualizar_estado(
                    con,
                    f.nome,
                    self._agora(),
                    backfill_cursor=inicio,
                    backfill_empty_windows=vazias,
                    backfill_done=terminou,
                )
            feitas += 1
            res.janelas_carga += 1
            res.gravados += len(itens)
            log.info(
                "carga_janela",
                extra={"fluxo": f.nome, "desde": inicio.isoformat(), "terminou": terminou},
            )
            if terminou:
                return

    # ------------------------------------------------------------------ Reconciliação

    def _janela_reconciliacao(self) -> Janela:
        zona = ZoneInfo(self.config.fuso)
        primeiro = self._hoje_local() - timedelta(days=self.config.dias_reconciliacao)
        return Janela(
            datetime.combine(primeiro, time(), tzinfo=zona).astimezone(UTC), self._agora()
        )

    def _reconciliar(self, api: Api, f: Fluxo, res: Resultado, forcar: bool) -> None:
        agora = self._agora()
        with self._engine.connect() as con:
            st = repo.estado(con, f.nome)
            con.commit()
        intervalo = timedelta(hours=self.config.reconciliar_a_cada_horas)
        if (
            not forcar
            and st.last_reconciled_at is not None
            and agora - st.last_reconciled_at < intervalo
        ):
            return
        janela = self._janela_reconciliacao()
        itens, _ = self._ler(api, f, janela)
        with self._engine.begin() as con:
            repo.estado(con, f.nome, travar=True)
            self._gravar(con, f, itens)
            if not f.rollup:
                faixa = faixa_ref(f.tipo, janela)
                chaves = [i.provider_record_id for i in itens if isinstance(i, Registro)]
                if not chaves and repo.contar_ativos(con, f.tipo.id, faixa) > LIMITE_APAGAR_TUDO:
                    log.warning("reconciliacao_sem_apagar", extra={"fluxo": f.nome})
                else:
                    res.apagados += repo.apagar_ausentes(
                        con, f.tipo.id, faixa, chaves, self.config.fuso, self._agora()
                    )
            repo.atualizar_estado(con, f.nome, self._agora(), last_reconciled_at=agora)
        res.gravados += len(itens)

    # ------------------------------------------------------------------ Alertas

    def _alertar(self, res: Resultado, kind: str, mensagem: str) -> None:
        with self._engine.begin() as con:
            abriu = repo.abrir_alerta(con, kind, mensagem, self._agora())
        res.alertas.append(kind)
        if abriu:
            self._notificador.enviar(kind, mensagem)
            with self._engine.begin() as con:
                repo.marcar_notificado(con, kind, self._agora())

    def _desconectar(self, res: Resultado, motivo: str) -> None:
        with self._engine.begin() as con:
            repo.marcar_desconectado(con, "invalid_grant", self._agora())
        res.erros["credencial"] = motivo
        self._alertar(res, ALERTA_DESCONECTADO, mensagem_desconectado())

    def _checar_dado_parado(self, res: Resultado) -> None:
        agora = self._agora()
        with self._engine.begin() as con:
            ultimo = repo.ultimo_dado_novo(con)
            desde = repo.conectado_desde(con)
            referencia = (
                max(t for t in (ultimo, desde) if t is not None) if (ultimo or desde) else None
            )
            limite = timedelta(hours=self.config.horas_sem_dado_para_alertar)
            if referencia is None or agora - referencia <= limite:
                repo.resolver_alerta(con, ALERTA_SEM_DADOS, agora)
                return
        horas = int((agora - referencia).total_seconds() // 3600)
        self._alertar(res, ALERTA_SEM_DADOS, mensagem_sem_dados(horas))

    # ------------------------------------------------------------------ Execuções

    def _abrir_execucao(self, kind: str) -> int:
        with self._engine.begin() as con:
            return int(
                con.scalar(
                    sa.insert(e.collection_runs)
                    .values(kind=kind, started_at=self._agora())
                    .returning(e.collection_runs.c.id)
                )
                or 0
            )

    def _fechar_execucao(self, run_id: int, status: str, res: Resultado) -> None:
        with self._engine.begin() as con:
            con.execute(
                sa.update(e.collection_runs)
                .where(e.collection_runs.c.id == run_id)
                .values(finished_at=self._agora(), status=status, stats=res.como_dict())
            )


def estados(engine: sa.Engine) -> list[Mapping[str, Any]]:
    """Estado de cada fluxo, para o comando ``status`` (sem valores de saúde)."""
    with engine.connect() as con:
        return [dict(r._mapping) for r in con.execute(sa.select(e.sync_state).order_by("stream"))]
