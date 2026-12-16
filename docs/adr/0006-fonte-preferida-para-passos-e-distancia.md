# ADR 0006: fonte preferida para passos e distância

- Estado: aceito
- Data: 16/12/2026
- Revê: ADR 0002, decisão 3

## Contexto

O ADR 0002 decidiu tirar os totais diários do `dailyRollUp` da Google Health API, porque
somar os pontos crus conta os mesmos passos mais de uma vez: três fontes gravam passos ao
mesmo tempo (Samsung Health, o contador do próprio Health Connect e o Fitbit MobileTrack).
Naquele dia, o total do `dailyRollUp` bateu com o app Google Health. A comparação com o
Samsung Health ficou pendente.

No primeiro dia da fase 2 no ar, ela foi feita e não bateu. Às 19:33, o `dailyRollUp` dava
5.622 passos e o registro do próprio Samsung Health no mesmo instante dava 5.142. Minutos
depois, o app Samsung Health mostrava 5.186. A distância seguiu o mesmo padrão. O
`dailyRollUp` junta as fontes com uma regra própria da Google, que não é a do Samsung
Health. O critério de aceite da fase 2 pede o mesmo número do Samsung Health.

O Samsung Health grava no Health Connect um registro por dia, de meia-noite até a última
sincronização, que cresce ao longo do dia. Ele não grava calorias ativas.

## Decisão

1. **Uma variável `FONTE_PREFERIDA` por instalação**, com o nome do pacote do app (para o
   Samsung Health, `com.sec.android.app.shealth`). Vazia, nada muda: vale o `dailyRollUp`.
2. **Com ela, passos e distância do dia vêm só dos registros desse app**, quando ele tem
   algum registro que começa naquele dia local. Registros com o mesmo início contam uma
   vez, o maior. Num dia sem registro dele, vale o `dailyRollUp`.
3. **Calorias ativas e totais continuam no `dailyRollUp`**, porque o Samsung Health não as
   grava.
4. A série dentro do dia (`get_timeseries` com 5m ou 1h) não muda: o registro diário do
   Samsung Health não diz em que hora os passos aconteceram.

## Consequências

- A instalação do Igor usa `FONTE_PREFERIDA=com.sec.android.app.shealth`. A de outra pessoa
  escolhe a fonte dela, ou nenhuma.
- Um dia muda quando chega registro novo dele. Hoje, o registro do Samsung Health muda a
  cada sincronização, então o dia é recalculado sozinho. Dias antigos não mudam quando a
  variável muda; para refazê-los, roda-se a reconciliação ou a carga inicial.
- A comparação de 12 em 14 dias do ADR 0002 passa a ser feita contra esta regra.
