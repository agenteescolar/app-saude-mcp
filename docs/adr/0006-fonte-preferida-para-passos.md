# ADR 0006: fonte preferida para passos

- Estado: aceito
- Data: 16/12/2026
- Revê: ADR 0002, decisão 3

## Contexto

O ADR 0002 decidiu tirar os totais diários do `dailyRollUp` da Google Health API, porque
somar os pontos crus conta os mesmos passos mais de uma vez: três fontes gravam passos ao
mesmo tempo (Samsung Health, o contador do próprio Health Connect e o Fitbit MobileTrack).
Naquele dia, o total do `dailyRollUp` bateu com o app Google Health. A comparação com o
Samsung Health ficou pendente.

No primeiro dia da fase 2 no ar, ela foi feita e não bateu: o `dailyRollUp` dava algumas
centenas de passos a mais que o registro do próprio Samsung Health no mesmo instante, e o
registro do Samsung Health batia com o app. O `dailyRollUp` junta as fontes com uma regra
própria da Google, que não é a do Samsung Health. O critério de aceite da fase 2 pede o
mesmo número do Samsung Health.

O Samsung Health grava no Health Connect um registro de passos por dia, de meia-noite até a
última sincronização, que cresce ao longo do dia. Com distância e calorias é diferente:

- **Distância:** ele grava só a distância de cada exercício, não a do dia. Num dia com uma
  sessão curta de esteira, o registro dele era uma fração da distância que o app mostra, e
  ficava abaixo do `dailyRollUp`.
- **Calorias ativas:** ele não grava nenhuma, nem as dos exercícios. As do `dailyRollUp`
  vêm só dos contadores do celular, e ficam bem abaixo das "calorias da atividade" do app.
- **Calorias totais:** são uma estimativa da Google (metabolismo basal mais as ativas), com
  outra conta que a do app.

## Decisão

1. **Uma variável `FONTE_PREFERIDA` por instalação**, com o nome do pacote do app (para o
   Samsung Health, `com.sec.android.app.shealth`). Vazia, nada muda: vale o `dailyRollUp`.
2. **Com ela, os passos do dia vêm só dos registros desse app**, quando ele tem algum
   registro que começa naquele dia local. Registros com o mesmo início contam uma vez, o
   maior. Num dia sem registro dele, vale o `dailyRollUp`.
3. **Distância e calorias continuam no `dailyRollUp`**, porque o Samsung Health não as grava
   inteiras. As descrições dessas métricas nas ferramentas dizem que não são os números do
   app, para o modelo não apresentá-las como tal.
4. A série dentro do dia (`get_timeseries` com 5m ou 1h) não muda: o registro diário do
   Samsung Health não diz em que hora os passos aconteceram.

## Consequências

- A instalação do Igor usa `FONTE_PREFERIDA=com.sec.android.app.shealth`. A de outra pessoa
  escolhe a fonte dela, ou nenhuma.
- Distância e calorias do servidor não batem com o app Samsung Health, e não há como fazer
  bater enquanto ele não as gravar no Health Connect.
- Um dia muda quando chega registro novo dele. Hoje, o registro do Samsung Health muda a
  cada sincronização, então o dia é recalculado sozinho. Dias antigos não mudam quando a
  variável ou esta regra mudam; para refazê-los, roda-se `recalcular --desde AAAA-MM-DD`.
- A comparação de 12 em 14 dias do ADR 0002 passa a ser feita contra esta regra.
