# ADR 0007: gravar refeições no Google Health

- Estado: proposto
- Data: 24/12/2026
- Revê: ADR 0005 (o servidor deixa de ser só leitura)

## Contexto

As refeições são anotadas numa conversa com o Claude e guardadas no painel. O pedido é que
elas também fiquem no Google Health, junto com o resto dos dados.

Pelo documento de descoberta v4 (revisão 20261217) e pela página do tipo `nutrition-log`:

- `users.dataTypes.dataPoints.create` aceita um `nutritionLog`. Os escopos do método incluem
  `googlehealth.nutrition.writeonly`, que também libera `get`, `list` e `batchDelete` do que
  o próprio app gravou. A descoberta não lista um `nutrition.readonly`, embora a página cite.
- Uma "comida anônima" leva `interval` (início, fim e os deslocamentos de fuso, todos
  obrigatórios), `foodDisplayName`, `mealType`, `energy.kcal`, `totalCarbohydrate.grams`,
  `totalFat.grams` e `nutrients` (proteína em gramas). Não pode ser editada depois: corrigir
  é apagar e criar de novo.
- `serving` pede o nome de um recurso de unidade (`food-measurement-unit`); a porção vai
  em texto no nome exibido.
- O `create` devolve uma `Operation`; com `done: true`, `response` é o ponto criado, com o
  `name`. A API não tem `operations.get` nem chave de idempotência.
- A página não diz se o registro aparece no app Google Health, no Fitbit ou no Samsung
  Health.

## Decisão

1. **Duas ferramentas novas:** `registrar_refeicao` e `apagar_refeicao`. As 8 de leitura
   seguem iguais e continuam em transação `READ ONLY`.
2. **Escopo MCP separado:** `nutrition:write`. Um token só com `health:read` não grava
   nada: a ferramenta responde que a conexão é só de leitura. O 401 e os metadados do recurso
   passam a anunciar `health:read nutrition:write`; a página de login diz quando o pedido
   inclui gravar refeições. Sem escopo no pedido, continua só leitura.
3. **Escopo Google:** o login pelo `/admin` passa a pedir também
   `googlehealth.nutrition.writeonly`. Se a pessoa desmarcar essa permissão, a coleta segue
   e `registrar_refeicao` recusa com o caminho para reconectar. A fase 0 e o coletor não
   mudam.
4. **Sem duplicar:** cada refeição tem uma chave (a do painel,
   `AAAA-MM-DD_HHMM_nome-curto`; sem chave, ela é montada de data, hora e nome). A tabela
   `google_refeicoes` guarda o nome do ponto e o hash do corpo enviado. Mesma chave e mesmo
   conteúdo: nada é enviado. Conteúdo diferente: apaga o ponto antigo e cria outro. Uma trava
   consultiva do Postgres por chave faz chamadas simultâneas esperarem. A linha fica
   `pendente` antes do `create`; se o processo cair depois de o Google criar e antes de
   guardar o nome, a próxima chamada procura o ponto pelo início e pelo nome antes de criar.
5. **Intervalo:** início na data e hora locais (`FUSO`), fim 15 minutos depois. Sem
   `refeicao`, o `mealType` sai da hora (café até 10:30, lanche da manhã até 11:30, almoço
   até 15:00, lanche da tarde até 18:30, jantar até 22:00, ceia no resto).
6. **O que fica no banco:** chave, estado, nome do ponto, hash, início e nome exibido. Os
   valores nutricionais não ficam aqui (estão no painel e no Google). O `audit_log` guarda só
   a data e o tipo de refeição pedidos e o status.

## Consequências

- Para usar, a pessoa reconecta o Google no `/admin` marcando a permissão de nutrição, e
  reconecta o conector no Claude para o token ganhar `nutrition:write`. O escopo novo
  precisa estar na tela de consentimento do Google Cloud.
- O escopo de nutrição é restrito como os outros; com o app publicado sem verificação
  (ADR 0003), a tela de aviso continua igual.
- A busca de recuperação depende do filtro `nutrition_log.interval.civil_start_time`, que a
  descoberta documenta para sessões em geral; se o Google recusar o filtro, a busca é
  ignorada (fica registrado no log) e uma duplicata só aparece nesse caso raro de queda.
- Não confirmado: se o registro aparece nos apps; se o Google aceita os valores sem
  `serving`. O primeiro teste real responde as duas.
