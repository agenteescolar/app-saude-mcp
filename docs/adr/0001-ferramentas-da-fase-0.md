# ADR 0001: como a fase 0 roda e o que ela mede

Data: 2026-12-16. Estado: aceita.

## Contexto

A fase 0 compara a rota A (Google Health API) e a rota C (exportação diária do Health
Connect para o Drive) contra o Samsung Health, em 14 dias. O dono do projeto só tem celular,
e o repositório é público.

## Decisões

1. **Codespaces, não GitHub Actions.** Os scripts rodam num GitHub Codespace aberto pelo
   navegador do celular. Num repositório público, logs e artefatos do Actions ficam visíveis
   para outras pessoas, e os relatórios têm valores de saúde. O codespace é privado do dono.
2. **Cliente OAuth "App para computador" com retorno por cópia.** O login usa PKCE e o
   endereço de loopback `http://127.0.0.1:8765/`. O navegador do celular mostra erro de
   conexão; o usuário copia a URL de retorno e cola no terminal. Assim não precisa de
   domínio nem de porta pública. A spec mantém o cliente "Web Server" para a fase 1.
3. **Leitura de uma vez só.** O relatório lê os últimos 14 dias numa execução. Por isso o
   app OAuth pode ficar em modo "Testing" na fase 0, mesmo com o refresh token vencendo em
   7 dias.
4. **Só três escopos de leitura:** `googlehealth.activity_and_fitness.readonly`,
   `googlehealth.health_metrics_and_measurements.readonly` e `googlehealth.sleep.readonly`,
   conferidos no documento de descoberta v4 (revisão 20261215).
5. **Totais da rota A:** passos por `dataPoints:dailyRollUp` (dia civil); sono por
   `summary.minutesAsleep` de cada sessão, somado no dia civil em que ela termina.
6. **Totais da rota C:** passos somados por app no dia local do início do registro, sem a
   desduplicação do Health Connect; a comparação usa só o app escolhido
   (`com.sec.android.app.shealth` por padrão). Sono: soma dos estágios que não são
   "acordado" (tipos 1, 3 e 7); sem estágios, a duração da sessão. Um registro de passos que
   atravessa a meia-noite conta inteiro no dia em que começa.
7. **Esquema do SQLite validado antes de ler.** Tabelas e colunas esperadas vêm do código do
   módulo HealthFitness do Android (AOSP). Se faltar algo, o script para sem ler valores.
8. **Sem banco e sem servidor na fase 0.** Só `httpx` como dependência; FastAPI,
   SQLAlchemy, Alembic e o SDK `mcp` entram na fase 1.

## Consequências

- A fase 0 não mede o atraso band → API de forma contínua; o relatório mostra a idade do
  último dado no momento da execução. Rodar mais de uma vez em horários diferentes dá uma
  ideia do atraso.
- Se o Health Connect do aparelho tiver outro esquema, o `hc-esquema` mostra as tabelas e
  colunas reais (sem valores) para ajustar o leitor.
