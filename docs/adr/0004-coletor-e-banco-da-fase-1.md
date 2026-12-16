# ADR 0004: como o coletor e o banco da fase 1 funcionam

Data: 2026-12-16. Estado: aceita.

## Contexto

A fase 1 guarda no Postgres o que a rota A (ADR 0002) entrega e mantém um resumo por dia.
Critérios de aceite: rodar a coleta 3 vezes não muda nenhuma linha; matar o processo no meio
da carga inicial e reiniciar termina sem buraco nem duplicata; `invalid_grant` para a coleta
e abre alerta.

## Decisões

1. **Python síncrono:** SQLAlchemy Core com psycopg 3 e migrações Alembic dentro do pacote.
   O coletor faz poucas chamadas por ciclo; assíncrono não compensa a complexidade.
   `DATABASE_URL` aceita `postgres://` e `postgresql://` (formato do Railway).
2. **Chave estável por registro.** Sono e exercício têm `name` próprio na API e usam ele. Os
   outros tipos usam `k:` mais um hash de tipo, início e fonte. Assim a mesma leitura
   sempre cai na mesma linha, de qualquer janela que venha. O fim ficava na chave até
   16/12/2026, quando o teste com o celular real mostrou o problema: o Samsung Health grava
   um intervalo de passos "em andamento" e estica o fim a cada sincronização, e cada versão
   virava uma linha nova. Agora, com a mesma chave, vence a versão que termina mais tarde.
   A migração 0002 refaz as chaves antigas e junta as versões repetidas.
3. **Upsert que só escreve quando muda.** `ON CONFLICT DO UPDATE ... WHERE` o hash do payload
   mudou ou a linha estava apagada, e a versão nova não é mais velha (`updateTime`). Linha
   igual não é reescrita (testado com `xmin`), o que garante o critério das 3 coletas.
4. **Uma trava por instalação.** `pg_try_advisory_lock`: se outra coleta está rodando, a nova
   sai com status `ocupado` sem tocar em nada.
5. **Fluxos por tipo.** Cada tipo tem um fluxo de pontos (`pontos:<tipo>`) e os totais têm um
   fluxo de rollup diário (`rollup:<tipo>`), cada um com estado próprio em `sync_state`. Um
   fluxo que falha não para os outros.
6. **Incremental:** relê de 48 h antes do cursor até agora (o Samsung Health às vezes manda
   dado com atraso); o cursor só avança depois de gravar.
7. **Carga inicial:** janelas de 7 dias de hoje para trás. O cursor guarda o fim da próxima
   janela e só avança na mesma transação que grava a janela. Morrer no meio repete a janela,
   e o upsert não duplica. Para em `COLETA_DATA_INICIAL` ou depois de 8 janelas seguidas sem
   dado.
8. **Reconciliação diária:** relê os últimos 7 dias locais uma vez a cada 24 h, corrige o que
   mudou e marca como apagado (`deleted_at`) o que sumiu da API. Se a API devolver vazio e o
   banco tiver mais de 10 registros na faixa, não apaga nada e registra aviso.
9. **Resumo diário:** cada escrita marca os dias locais tocados em `dirty_days`; no fim do
   ciclo, `daily_summary` é recalculado só para esses dias e só grava métrica que mudou.
   Passos, distância e calorias vêm do `dailyRollUp`; sono conta no dia em que termina.
10. **Frequência cardíaca na resolução original.** Cada leitura vira uma linha em
    `heart_rate_samples` (horário exato e bpm), sem média e sem descarte, indexada por
    horário. As sessões de exercício ficam em `records` com início e fim, então as leituras
    de um treino saem de uma junção por horário. Isso basta para os gráficos de zona de
    esforço (baixo, aeróbico, anaeróbico) depois; testado com leituras a cada 5 segundos.
    As zonas em si e a frequência máxima de referência ficam para a fase que fizer os
    gráficos.
11. **Token cifrado no banco.** Envelope com Fernet: uma chave de dados por token, cifrada
    pela chave mestra `GOOGLE_TOKEN_KEK`, que fica só no gerenciador de segredos. Sem a chave,
    o banco sozinho não abre o token.
12. **Alertas:** tabela `alerts` com no máximo um alerta aberto por tipo. Além de
    `google_desconectado` (ADR 0003), há `sem_dados_novos`, aberto quando passam 24 h sem
    registro novo e fechado sozinho quando volta a chegar dado. Na fase 1 o aviso vai para o
    log em JSON.
13. **Nada de valor de saúde em log.** Logs e o comando `status` mostram contagens, cursores,
    erros e uma assinatura (contagem e hash por tabela) para comparar execuções.

## Fica para depois

`audit_log`, `ingest_batches` e a tabela de aparelhos da spec entram quando houver um segundo
provedor ou a API do MCP. O endpoint `dataPoints:reconcile` da API não é usado: a releitura
da janela já cobre o mesmo caso.
