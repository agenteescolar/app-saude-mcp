# app-saude-mcp

Servidor MCP, só de leitura, que leva os dados de saúde da pulseira (Samsung Health →
Health Connect no Android) até o Claude.

O projeto está na **fase 0**: medir qual caminho de dados serve antes de escrever o servidor.
Há dois caminhos em teste:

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
  tests/            testes com dados sintéticos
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
   - **Acesso a dados:** adicione só estes três escopos de leitura:
     - `https://www.googleapis.com/auth/googlehealth.activity_and_fitness.readonly`
     - `https://www.googleapis.com/auth/googlehealth.health_metrics_and_measurements.readonly`
     - `https://www.googleapis.com/auth/googlehealth.sleep.readonly`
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
   **Secrets**, crie dois segredos e dê acesso a este repositório:
   - `GOOGLE_CLIENT_ID`: o ID do cliente do passo 3.
   - `GOOGLE_CLIENT_SECRET`: a chave secreta do passo 3.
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

Ainda não escolhida e nada é publicado na fase 0. O candidato mais provável é o Railway,
onde já existe uma conta; a escolha fica registrada num ADR quando a fase 1 começar.

## Desenvolvimento

```
cd server
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

O CI roda isso a cada push e pull request, além de `pip-audit` e `gitleaks`.

## Licença

MIT. Veja [LICENSE](LICENSE).
