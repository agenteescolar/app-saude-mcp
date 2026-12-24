# app-saude-mcp

Servidor MCP que leva os dados de saúde da pulseira (Samsung Health →
Health Connect no Android) até o Claude.

O projeto está na **fase 2**: o servidor MCP com login por passkey, publicado no Railway
(veja [Fase 2 no Railway](#fase-2-no-railway)). A fase 1 é o coletor que guarda os dados no
Postgres ([Fase 1 no Codespace](#fase-1-no-codespace)). A fase 0 escolheu a rota A
([ADR 0002](docs/adr/0002-rota-de-dados-da-v1.md)). Os dois caminhos testados na fase 0:

- **Rota A, Google Health API.** O app Google Health lê o Health Connect e sobe os dados para
  a conta Google; o script lê pela API `health.googleapis.com/v4`.
- **Rota C, exportação do Health Connect.** O próprio Health Connect grava todo dia um
  `Health Connect.zip` no Google Drive, com o banco SQLite inteiro; o script abre esse ZIP.

Os dois relatórios saem com, por tipo de dado: se chega, a granularidade, a fonte e a data do
último dado. Depois, um terceiro comando confere os totais diários de passos e sono contra os
números do Samsung Health (critério da spec: bater em 12 de 14 dias, com 5% de tolerância).

> **Privacidade.** Este repositório é público. Nunca envie para ele exportações, relatórios,
> tokens ou o CSV do Samsung Health. Tudo isso fica na pasta `dados/`, que o `.gitignore`
> deixa de fora, e o token do Google fica em `~/.config/app-saude-mcp/`, fora do repositório.
> O terminal mostra só caminhos e contagens; os valores vão apenas para os arquivos de
> `dados/saida/`.

## Estrutura

```
android/            app Kotlin da rota B (reserva; vazio por enquanto)
server/             código Python (uv, ruff, mypy, pytest)
  src/app_saude_mcp/fase0/
    google_health.py          rota A: OAuth, leitura e relatório
    health_connect_export.py  rota C: ZIP, esquema do SQLite e totais diários
    comparar.py               critério de aceite contra o Samsung Health
    cli.py                    comando `fase0`
  src/app_saude_mcp/coletor/  fase 1: coleta, carga inicial, reconciliação, resumo
  src/app_saude_mcp/db/       tabelas e migrações (Alembic)
  src/app_saude_mcp/servidor/ fase 2: ferramentas MCP, OAuth, passkey e páginas
  Dockerfile        imagem usada pelo Railway
  tests/            testes com dados sintéticos e um Google falso
contracts/          openapi.yaml e exemplos (a partir da fase 1)
docs/               ADRs e o modelo do CSV do Samsung Health
.devcontainer/      ambiente do GitHub Codespaces
.github/workflows/  CI: ruff, mypy, pytest, pip-audit e gitleaks
```

## Fase 0 passo a passo, só com o celular

Tudo abaixo funciona pelo navegador do celular. No Chrome, ligar **"Site para computador"**
(menu ⋮) e virar o celular de lado ajuda bastante no Google Cloud Console e no Codespaces.

### 1. No celular: Samsung Health escrevendo no Health Connect

1. Abra o Samsung Health, vá nas configurações e procure **Health Connect**. Permita que o
   Samsung Health grave todos os tipos de dado.
2. Em **Configurações › Health Connect › Permissões de apps › Samsung Health**, confira que
   está tudo permitido.
3. No Samsung Health, deixe ligado o consentimento de processamento de dados, se ele pedir.

### 2. No celular: app Google Health (só para a rota A)

1. Instale o app **Google Health** pela Play Store e entre com a conta Google que você vai usar
   no teste.
2. Ligue o app ao Health Connect e permita que ele **leia** todos os tipos.
3. Se o app não aparecer na Play Store para a sua conta, anote isso: é um sinal de que a rota A
   não está disponível no Brasil, e a fase 0 segue só com a rota C.

### 3. No Google Cloud Console (rota A)

Os nomes dos menus mudam com o tempo; se algum não bater, procure pelo termo em negrito.

1. Em [console.cloud.google.com](https://console.cloud.google.com), crie um projeto novo, por
   exemplo `app-saude-fase0`.
2. Em **APIs e serviços › Biblioteca**, procure **Google Health API** e ative.
3. Em **Google Auth Platform** (ou **Tela de permissão OAuth**):
   - **Branding:** nome do app e seu e-mail de suporte.
   - **Público:** tipo **Externo**, status **Teste**, e adicione a sua conta Google em
     **Usuários de teste**.
   - **Acesso a dados:** adicione estes três escopos de leitura:
     - `https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly`
     - `https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly`
     - `https://www.googleapis.com/auth/googlehealth.sleep.readonly`

     Para o servidor da fase 2 gravar refeições (ADR 0007), adicione também
     `https://www.googleapis.com/auth/googlehealth.nutrition.writeonly`.
4. Em **Clientes › Criar cliente**, escolha o tipo **App para computador**. Guarde o
   **ID do cliente** e a **chave secreta do cliente**. Não cole os dois em nenhum arquivo do
   repositório.

Em modo Teste o login vale 7 dias. Para a fase 0 isso basta, porque o relatório lê os 14 dias
para trás de uma vez só. Se passar de 7 dias, é só fazer o login de novo.

### 4. No celular: exportação diária do Health Connect (rota C)

1. Em **Configurações › Health Connect › Gerenciar dados › Backup e restauração › Exportação
   agendada**, escolha **diária** e o **Google Drive** como destino (exige Android 14 ou mais
   novo). Os nomes dessa tela variam um pouco entre versões do Android.
2. Espere a primeira exportação aparecer no Drive. Há relato de a primeira vir vazia; se o
   `hc-esquema` (passo 6) mostrar tabelas sem registros, espere a do dia seguinte.

### 5. No GitHub: segredos e Codespace

1. Em [github.com/settings/codespaces](https://github.com/settings/codespaces), na parte
   **Secrets**, crie estes segredos e dê acesso a este repositório (o terceiro só na fase 1):
   - `GOOGLE_CLIENT_ID`: o ID do cliente do passo 3.
   - `GOOGLE_CLIENT_SECRET`: a chave secreta do passo 3.
   - `GOOGLE_TOKEN_KEK`: a chave mestra da fase 1 (veja [Fase 1 no Codespace](#fase-1-no-codespace)).
2. Na página do repositório, toque em **Code › Codespaces › Create codespace on main**.
   O ambiente instala Python 3.12 e o uv sozinho (leva alguns minutos na primeira vez).
3. Abra o terminal (menu ☰ › **Terminal › New Terminal**) e entre na pasta do servidor:

   ```
   cd server
   ```

Se você criou os segredos com o codespace já aberto, pare e reabra o codespace para eles
valerem.

### 6. Rodar os scripts no Codespace

**Rota A (Google Health API)**

```
uv run fase0 google-login
```

O comando mostra um endereço. Abra no navegador do celular, escolha a conta, toque em
**Avançado › Acessar (nome do app) (não seguro)** (o aviso aparece porque o app não é
verificado), marque todas as permissões e confirme. O navegador vai mostrar um erro de
conexão em `127.0.0.1`: isso é esperado. Copie a **URL inteira** da barra de endereço, volte ao
terminal e cole. Depois:

```
uv run fase0 google-relatorio --dias 14
```

Se um tipo chegar mas o total diário sair vazio, este comando mostra só os nomes dos campos
de um ponto, sem nenhum valor, para depurar o formato:

```
uv run fase0 google-campos --tipo sleep --dias 3
```

**Rota C (exportação do Health Connect)**

1. No explorador de arquivos do Codespace, toque e segure a pasta `dados` e escolha
   **Upload...**. O seletor de arquivos do Android mostra o Google Drive: escolha o
   `Health Connect.zip` mais recente.
2. Confira o esquema (só nomes de tabelas e colunas, sem valores):

   ```
   uv run fase0 hc-esquema "../dados/Health Connect.zip"
   ```

   Se aparecer "O esquema do Health Connect não é o esperado", o script para sem ler nada.
   Mande a lista de tabelas que ele mostrou para ajustar o leitor.
3. Gere o relatório:

   ```
   uv run fase0 hc-relatorio "../dados/Health Connect.zip" --dias 14
   ```

   Ele compara o app `com.sec.android.app.shealth` (Samsung Health). Se o relatório mostrar
   outro nome de pacote para o Samsung Health, use `--pacote <nome>`.

**Comparar com o Samsung Health**

1. Copie o modelo: `cp ../docs/samsung-modelo.csv ../dados/samsung.csv`.
2. Abra `dados/samsung.csv` no editor e preencha uma linha por dia, com os números que o app
   Samsung Health mostra: `dia,passos,sono_minutos` (exemplo de linha: `2026-12-15,8123,430`).
3. Rode:

   ```
   uv run fase0 comparar
   ```

Os relatórios ficam em `dados/saida/`: `rota_a.md`, `rota_c.md` e `comparacao.md`. Abra no
editor e use **Open Preview** para ver as tabelas.

`--ate AAAA-MM-DD` muda o último dia da janela (exclusivo; o padrão é hoje no fuso de
Brasília, então só entram dias completos).

### 7. Ao terminar

- Pare o codespace (**Codespaces › Stop**) para não gastar a cota gratuita. Quando a fase 0
  acabar, apague o codespace: o token e os dados que estão nele vão junto.
- Se não for usar a rota A de novo, remova o acesso do app em
  [myaccount.google.com/permissions](https://myaccount.google.com/permissions).
- Registre a decisão (rota A basta, rota C, ou rota B) num ADR em `docs/adr/`.

### Por que não o GitHub Actions

Num repositório público, logs e artefatos das execuções ficam visíveis para outras pessoas, e
os relatórios têm valores de saúde. Por isso a fase 0 roda no Codespace, que é privado seu.
Se um dia o repositório virar privado, dá para criar um job manual com os mesmos comandos.

## Fase 1 no Codespace

O coletor lê a Google Health API e grava num Postgres. No Codespace, esse Postgres roda ao
lado do Python e só existe dentro do seu codespace (some quando o codespace é apagado). Nada
é publicado na internet nesta fase.

### Uma vez só

1. Abra o codespace e reconstrua o ambiente para ganhar o Postgres: menu ☰ › **View ›
   Command Palette** › **Codespaces: Rebuild Container**. Leva alguns minutos.
2. No terminal, gere a chave que cifra o token do Google:

   ```
   cd server
   uv run coletor gerar-chave
   ```

   Copie a linha que aparece e crie o segredo `GOOGLE_TOKEN_KEK` com ela em
   [github.com/settings/codespaces](https://github.com/settings/codespaces), com acesso a
   este repositório. Pare e reabra o codespace para o segredo valer. Sem essa chave, o token
   guardado no banco não abre; se perder, gere outra e rode o `conectar` de novo.
3. Crie as tabelas e entre com a sua conta Google:

   ```
   uv run coletor migrar
   uv run coletor conectar
   ```

   O `conectar` funciona como o `google-login` da fase 0: abra o endereço, entre com a conta
   **dona dos dados**, marque todas as permissões e cole a URL de erro de volta. No fim ele
   diz quantos dias o login vale. Em modo Teste são 7; veja o
   [ADR 0003](docs/adr/0003-login-do-google-e-o-prazo-de-7-dias.md) para tirar esse prazo.

### Carga inicial e coleta

```
uv run coletor carga-inicial
uv run coletor ciclo
uv run coletor status
```

`carga-inicial` busca o histórico de 7 em 7 dias, de hoje para trás, até 8 semanas seguidas
sem dado (ou até `COLETA_DATA_INICIAL=AAAA-MM-DD`, se definido). `ciclo` busca o que chegou
nas últimas 48 h e, uma vez por dia, relê os últimos 7 dias para corrigir e apagar o que
mudou. `status` mostra o login, cada fluxo, os alertas abertos e uma assinatura das tabelas
(contagem e hash), sem nenhum valor de saúde.

### Conferir os critérios de aceite com a sua conta

1. **Coletar 3 vezes não muda nada.** Rode `uv run coletor ciclo` três vezes seguidas e
   `uv run coletor status` depois de cada uma. As linhas de "Assinatura das tabelas" devem
   ficar iguais (a não ser que o celular tenha sincronizado dado novo no meio).
2. **Matar no meio da carga inicial.** Antes da primeira carga, rode
   `uv run coletor carga-inicial`. Enquanto ele roda, abra um segundo terminal e rode
   `pkill -9 -f "coletor carga-inicial"`. Rode `uv run coletor carga-inicial` de novo até
   terminar. `uv run coletor status` deve mostrar "carga completa" em todos os fluxos, sem
   erro, e um `ciclo` depois disso não deve mudar a assinatura. (A comparação linha a linha
   com uma carga sem interrupção roda no CI, com dados sintéticos.)
3. **Login vencido.** Acontece sozinho no 7º dia em modo Teste, ou na hora se você tirar o
   acesso do app em [myaccount.google.com/permissions](https://myaccount.google.com/permissions).
   O próximo `ciclo` termina com código 2, o log mostra o alerta `google_desconectado` com as
   instruções, e os ciclos seguintes não chamam mais o Google até um novo `conectar`.

### Outra pessoa da casa

Cada pessoa tem a própria instalação: outro banco (`DATABASE_URL`), outra `GOOGLE_TOKEN_KEK`
e o próprio `conectar` com a conta dela. O cliente do Google Cloud pode ser o mesmo; em modo
Teste, a conta dela precisa estar na lista de usuários de teste. Nada no código aponta para
uma conta.

## Fase 2 no Railway

O servidor (`uv run servidor rodar`) junta tudo num serviço só: o MCP em `/mcp`, o login
OAuth com passkey, a página de administração em `/admin` e o coletor a cada 30 minutos. As
decisões estão no [ADR 0005](docs/adr/0005-servidor-mcp-e-login-da-fase-2.md).

As 8 ferramentas de leitura: `get_sync_status`, `list_metrics`, `get_daily_summary`,
`get_timeseries`, `get_sleep`, `get_workouts`, `compare_periods` e `get_records`.

E 2 de escrita, que só funcionam para um token com o escopo `nutrition:write` e um Google
conectado com a permissão de nutrição: `registrar_refeicao` (grava uma refeição no Google
Health; a mesma chave com os mesmos valores não duplica) e `apagar_refeicao`. Decisões no
[ADR 0007](docs/adr/0007-refeicoes-no-google-health.md).

### Variáveis do serviço

| Variável | O que é |
| --- | --- |
| `DATABASE_URL` | O Postgres da instalação (no Railway, referência ao banco). |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | O cliente OAuth do Google Cloud (fase 0). |
| `GOOGLE_TOKEN_KEK` | Chave que cifra o token do Google (`uv run coletor gerar-chave`). |
| `CODIGO_CADASTRO_PASSKEY` | Código para cadastrar a primeira passkey (`uv run servidor gerar-codigo`). |
| `URL_PUBLICA` | Opcional. Sem ela, vale o domínio público do Railway. |
| `NOME_INSTALACAO` | Opcional. Nome que aparece no login e no conector (padrão "Saúde"). |
| `FUSO` | Opcional. Padrão `America/Sao_Paulo`. |
| `COLETA_AUTOMATICA` | Opcional. `0` desliga o coletor embutido. |
| `COLETA_INTERVALO_MIN` | Opcional. Minutos entre coletas (padrão 30, mínimo 5). |
| `FONTE_PREFERIDA` | Opcional. App cujos passos valem como total do dia, como `com.sec.android.app.shealth` (Samsung Health). Sem ela, vale o total da API (ADR 0006). |

### Montar uma instalação

1. No Railway, um projeto com um Postgres e um serviço deste repositório, com a pasta
   `server` como raiz. O serviço usa o `Dockerfile` e a checagem de saúde em `/readyz`.
2. As variáveis da tabela acima e um domínio público para o serviço.
3. No Google Cloud, em **Clientes › seu cliente › URIs de redirecionamento autorizados**,
   nada muda: o login do Google continua colando a URL de volta, como na fase 1.
4. Abra `https://SEU-DOMINIO/admin`, digite o código e cadastre a passkey (celular ou
   computador). Depois disso, o código não serve mais para nada.
5. Ainda em `/admin`, toque em **Conectar ou reconectar o Google**, entre com a conta dona dos dados e
   cole a URL de volta. A coleta começa no ciclo seguinte.
6. No Claude: **Configurações › Conectores › Adicionar conector personalizado**, com a URL
   `https://SEU-DOMINIO/mcp`. O Claude abre a página de login; entre com a passkey.
7. No ChatGPT (modo desenvolvedor ligado): **Configurações › Apps e conectores › Criar**,
   com a mesma URL e autenticação OAuth.

### Outra pessoa da casa

Outra instalação inteira: outro serviço, outro Postgres, outra `GOOGLE_TOKEN_KEK`, outro
código e outra passkey, com a conta Google dela. O cliente do Google Cloud pode ser o mesmo.
A passkey fica presa ao domínio, então cada instalação tem o seu.

### Conferir os critérios de aceite

1. **Inspector:** `npx @modelcontextprotocol/inspector`, transporte Streamable HTTP, URL
   `https://SEU-DOMINIO/mcp`, **Connect**. Depois do login, **Tools › List Tools** mostra as
   10, e cada uma responde sem erro de esquema.
2. **Claude:** pergunte "quantos passos fiz ontem" e compare com o Samsung Health. Uma hora
   depois, pergunte de novo: o Claude renova o token sem pedir login.
3. **Tokens recusados:** os testes `test_tokens_recusados` cobrem audiência errada, vencido e
   sem escopo; o `/admin` mostra cada leitura feita pelo MCP.

## O que ainda não foi confirmado

- Se a Google Health API e o app Google Health funcionam para contas do Brasil.
- Quais tipos o Samsung Health de fato publica no Health Connect e com que granularidade
  (é o que a fase 0 mede).
- Os escopos por tipo vêm da página de tipos de dados da API, e os endpoints do documento de
  descoberta v4 (revisão 20261215). A API ainda está mudando; se um tipo mudar de nome, o
  relatório mostra o erro naquele tipo e segue com os outros.
- O esquema do SQLite exportado não tem documentação pública. Os nomes usados saíram do
  código-fonte do Android (módulo HealthFitness, versão de outubro de 2026); a versão do seu
  aparelho pode ser outra, e o `hc-esquema` existe para conferir isso.

## Hospedagem

Railway, desde a fase 2 (veja acima). O coletor sozinho, sem o MCP, ainda roda com
`uv run coletor servico`.

## Desenvolvimento

```
cd server
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

Os testes do banco precisam de um Postgres em `TEST_DATABASE_URL`, que é **apagado e
recriado** a cada execução. No Codespace ele já vem configurado (banco `teste`, separado do
`saude`). Sem a variável, esses testes são pulados localmente e falham no CI.

O CI roda isso a cada push e pull request, além de `pip-audit` e `gitleaks`.

## Licença

MIT. Veja [LICENSE](LICENSE).
