# ADR 0002: a v1 usa a rota A (Google Health API)

Data: 2026-12-16. Estado: aceita, com uma medição pendente (abaixo).

## Contexto

A fase 0 ligou ao mesmo tempo a rota A (Google Health API v4, alimentada pelo app Google
Health a partir do Health Connect) e a rota C (exportação diária do Health Connect para o
Google Drive), para decidir se a v1 precisa do app Android próprio (rota B). As medições
foram feitas em 16/12/2026 na conta brasileira do dono do projeto, com os scripts do
ADR 0001. Este registro guarda só o que chega e com que forma, nunca valores de saúde.

## O que foi medido

**Rota A funciona para a conta do Brasil.** O app Google Health e a API aceitaram a conta, e
`users.getIdentity` respondeu.

| Tipo | Chega? | Forma na API | Atraso medido |
|---|---|---|---|
| Passos | sim | intervalos de ~60 s | instantâneo |
| Distância | sim | intervalos de ~60 s | 45 min a ~7 h |
| Calorias ativas | sim | intervalos de ~60 s | 45 min a ~7 h |
| Calorias totais | sim | só total diário (`dailyRollUp`) | 45 min a ~7 h |
| Frequência cardíaca | sim | amostra a cada ~10 s, origem `com.sec.android.app.shealth` | 45 min a ~7 h |
| Sono | sim | por noite, com estágios | 45 min a ~7 h |
| Exercícios | sim | por sessão | 45 min a ~7 h |
| SpO2 | sim | 1 valor por dia (`daily-oxygen-saturation`) | 45 min a ~7 h |
| Peso | sim | amostra, origem Fitbit | 45 min a ~7 h |
| FC de repouso | não | - | - |
| HRV | não | - | - |
| VO2 máx. | não | - | - |
| Frequência respiratória | não | - | - |
| Gordura corporal | não | - | - |
| Andares | não | - | - |

- Os passos chegam de três fontes ao mesmo tempo (Fitbit MobileTrack, Health Connect do
  celular e Samsung Health). Somar os pontos crus conta os mesmos passos mais de uma vez.
  O `dailyRollUp` da API já desduplica: o total do dia bateu com o app Google Health.
- No único dia completo medido, o total de passos do `dailyRollUp` e o total de sono
  (`summary.minutesAsleep`, depois da correção do PR #5) bateram com o app Google Health.

**Rota C** trouxe os mesmos tipos, mais potência e velocidade, e nenhum histórico anterior a
16/12/2026, porque o Samsung Health só passou a gravar no Health Connect nesse dia.

## Decisão

1. **A v1 usa a rota A.** Os tipos que faltam (FC de repouso, HRV, VO2 máx., frequência
   respiratória, gordura corporal, andares) também não vieram pela rota C, então o app
   próprio (rota B) não os traria: o Samsung Health não os escreve no Health Connect.
   A rota B não entra por enquanto.
2. **A rota C fica como reserva.** Ela só acrescenta potência e velocidade, depende de um
   esquema de SQLite sem documentação e não tem histórico. Se a API mudar ou deixar de
   funcionar no Brasil, ela é o plano B sem app próprio.
3. **Totais diários vêm do `dailyRollUp`**, não da soma dos pontos crus, para passos,
   distância, calorias ativas e calorias totais. Os pontos crus continuam guardados para
   auditoria e detalhe.
4. **Frequência cardíaca é lida amostra a amostra** (`dataPoints.list`), porque chega a cada
   ~10 s e o volume (~8.640 amostras por dia) cabe no Postgres. A spec previa `rollUp` por
   minuto; isso fica como otimização se o volume pesar.
5. A coleta continua com os três escopos de leitura do ADR 0001.

## Pendente

- **Comparação de 12 em 14 dias contra o Samsung Health (critério da fase 0).** Não foi
  feita porque só existe um dia de dados. Fica pendente: refazer com `uv run fase0 comparar`
  quando houver 14 dias. Se falhar, este ADR volta a ser discutido antes da fase 4.
- O atraso foi medido em poucas execuções num dia só; a fase 4 mede de novo com uso real.

## Consequências

- A fase 1 constrói o coletor da Google Health API (com `provider = google_health`) e o
  banco; o modelo de dados guarda `(provider, provider_record_id)` para a rota B ou C
  poderem conviver no mesmo banco depois.
- O alerta de 24 horas sem dado novo e o `data_as_of` das ferramentas MCP precisam
  considerar o atraso de até ~7 h fora do nosso controle.
