# ADR 0003: login do Google e o prazo de 7 dias do modo Teste

Data: 2026-12-16. Estado: aceita, com uma confirmação pendente (fim deste texto).

## Contexto

O cliente OAuth do projeto está com o público em **Teste**. Nesse modo o Google faz o login de
cada usuário de teste vencer **7 dias** depois do consentimento, e o refresh token vence junto.
Na fase 0 isso não importava (uma leitura só). O coletor da fase 1 roda sozinho, então toda
semana o Google responde `invalid_grant` e a coleta para.

Também está previsto rodar uma segunda instalação para outra pessoa da casa, com banco e
deploy próprios, usando o mesmo cliente do Google Cloud.

## O que o Google permite hoje

Pesquisado em 16/12/2026 nas páginas oficiais:

- [Manage App Audience](https://support.google.com/cloud/answer/15549945) (Google Cloud):
  em Teste, até 100 usuários de teste, e "authorizations by a test user will expire seven
  days from the time of consent". Em produção, qualquer conta Google pode autorizar. Escopos
  sensíveis ou restritos sem verificação mostram a tela "app não verificado" e têm um teto de
  **100 usuários novos na vida do projeto**, que não zera.
- [App verification](https://developers.google.com/health/app-verification) (Google Health
  API): "most scopes for the Google Health API are restricted". Verificar escopo restrito
  exige avaliação de segurança anual (CASA) por um avaliador terceirizado, de 500 a 4.500
  dólares por ano, de 2 a 6 semanas. Sem verificação, "it's limited to 100 users".
- [Get started with the Google Auth Platform](https://support.google.com/cloud/answer/15544987):
  existe o modo **Pessoal**, escolhido ao criar o projeto. Não precisa de verificação, não tem
  o teto de usuários nem o prazo de 7 dias. Mas só a conta que criou o projeto pode autorizar,
  outras contas recebem `client_user_mismatch`, e o modo não muda depois.
- Fóruns do Google relatam, sem resposta oficial, o botão "Publicar app" desativado em apps
  de uso pessoal até a página de Branding estar completa, e o prazo de 7 dias continuar por
  algumas horas logo depois de publicar.

## Opções

1. **Continuar em Teste.** Nada a configurar. Custo: entrar de novo toda semana, para cada
   instalação. O coletor para e avisa, então não perde dado (a janela incremental de 48 h e a
   reconciliação de 7 dias recuperam o que ficou para trás, se o login for refeito em até 7
   dias).
2. **Publicar em produção sem verificar.** Um clique em "Publicar app" (depois de completar o
   Branding: nome, e-mail de suporte, e-mail do desenvolvedor). Cada login mostra a tela "app
   não verificado" uma vez; daí o refresh token não vence por prazo. Gasta 1 dos 100 usuários
   novos por conta, para sempre, o que sobra para uso em casa. Serve para as duas instalações
   com o mesmo cliente.
3. **Projeto novo em modo Pessoal.** Sem prazo e sem tela de aviso, mas só para a conta que
   criou o projeto. A segunda pessoa teria que criar o próprio projeto e cliente no Google
   Cloud. A página não diz se os escopos da Google Health API são aceitos nesse modo.
4. **Verificar o app (CASA).** Feito para apps públicos. Caro e demorado para duas pessoas.

## Decisão

- **Recomendação: opção 2.** É a única que mantém um só cliente para as duas instalações e
  acaba com o login semanal, sem custo. A opção 3 fica como reserva se o Google não deixar
  publicar. A opção 1 é o estado atual e continua funcionando, só que com login semanal.
- **Configuração por instalação.** Nada no código aponta para uma conta. Cada instalação tem
  `DATABASE_URL`, `GOOGLE_TOKEN_KEK` e o refresh token cifrado no próprio banco. O cliente
  (`GOOGLE_CLIENT_ID` e `GOOGLE_CLIENT_SECRET`) pode ser o mesmo; a pessoa entra com a conta
  dela no `conectar` da instalação dela. Em Teste, a conta dela precisa estar na lista de
  usuários de teste.
- **`invalid_grant` para tudo e avisa.** O coletor apaga o token cifrado, marca a credencial
  como desconectada, não chama mais o Google e abre o alerta `google_desconectado` uma vez.
  O texto do alerta diz como entrar de novo: no Codespace, com `DATABASE_URL` e
  `GOOGLE_TOKEN_KEK` desta instalação, rodar `uv run coletor conectar` e entrar com a conta
  dona dos dados. Na fase 1 o alerta vai para o log (JSON); o canal de notificação fica para
  a fase 2.
- **O `conectar` mostra o prazo.** A resposta do Google traz `refresh_token_expires_in` quando
  o app está em Teste. O comando diz quantos dias o login vale, ou que não há prazo. É assim
  que se confirma a opção 2 na prática.
- **Login por cópia de URL até a fase 2.** O `conectar` usa o mesmo cliente "App para
  computador" da fase 0 (PKCE, retorno em `127.0.0.1`, copiar a URL). A rota web
  `/admin/google/connect` com cliente "Web Server" entra quando houver servidor publicado.

## Pendente

Depois de publicar, rodar `uv run coletor conectar` de novo e conferir que a saída diz que não
há prazo. Se ainda disser 6 dias, esperar algumas horas e repetir. Se continuar, tirar o
acesso do app em myaccount.google.com/permissions e entrar de novo. Se o botão "Publicar app"
não ativar, seguir para a opção 3.
