# ADR 0005: servidor MCP, login com passkey e deploy da fase 2

Data: 2026-12-16. Estado: aceita.

## Contexto

A fase 2 expõe os dados da fase 1 ao Claude (e ao ChatGPT) como um servidor MCP remoto, só
de leitura, protegido por OAuth 2.1. Critérios de aceite: o MCP Inspector lista as
ferramentas e todas passam na validação do `outputSchema`; o Claude conecta como conector
personalizado, renova o token sozinho depois de 1 hora e responde "quantos passos fiz ontem"
com o mesmo número do Samsung Health; token com audiência errada, vencido ou sem escopo
recebe 401 ou 403.

## Decisões

1. **SDK oficial do MCP para tudo que é protocolo.** O `mcp` (2.3) cuida do Streamable HTTP
   (sem estado, respostas JSON), dos handlers de `/authorize`, `/token`, `/register` e
   `/revoke`, dos metadados RFC 8414 e RFC 9728 e da checagem do Bearer, incluindo a
   audiência (RFC 8707). O projeto implementa só o provedor (onde guardar clientes, códigos
   e tokens) e a página de login. Authlib ficou de fora: duplicaria o que o SDK já faz.
2. **Tokens opacos, guardados só como hash.** Access token de 1 hora e refresh token de 90
   dias, os dois aleatórios, com o SHA-256 no banco. Sem JWT: há um único servidor de
   recurso, então não há o que ganhar com assinatura, e revogar fica imediato. O refresh
   gira a cada uso; reusar um refresh já trocado depois de 60 segundos revoga a família
   inteira (sinal de roubo). Tokens trazem `resource` igual à URL do `/mcp`.
3. **Clientes: CIMD e registro dinâmico.** O Claude usa documento de metadados do cliente
   (CIMD) quando o servidor anuncia `client_id_metadata_document_supported` e o método
   `none`. Só são buscados documentos de `claude.ai` e `chatgpt.com`, sem seguir
   redirecionamento, com limite de tamanho. O registro dinâmico (o que o ChatGPT e o MCP
   Inspector usam) só aceita endereços de volta conhecidos: os do Claude, os do ChatGPT e
   `localhost`/`127.0.0.1` em qualquer porta.
4. **Login com passkey, sem senha.** A página `/entrar` pede a passkey da instalação
   (WebAuthn com verificação do usuário). A passkey fica presa ao domínio: se o domínio
   mudar, é preciso cadastrar outra. A primeira passkey exige o código
   `CODIGO_CADASTRO_PASSKEY`; depois dela, novas passkeys só com sessão aberta. Todo POST de
   login confere a origem.
5. **Uma instalação por pessoa.** Cada pessoa da casa tem o próprio serviço, banco, chave,
   passkey e conta Google. Nada no código aponta para uma conta; tudo vem das variáveis de
   ambiente. Assim a esposa do Igor, com iPhone e ChatGPT, usa uma cópia própria.
6. **Coletor dentro do mesmo processo.** No Railway, um serviço só roda o MCP e, numa
   thread, o ciclo do coletor a cada 30 minutos (`COLETA_AUTOMATICA`). A trava consultiva da
   fase 1 impede dois ciclos ao mesmo tempo. Menos um serviço para pagar e vigiar.
7. **Leitura protegida no banco.** Cada chamada de ferramenta roda numa transação
   `READ ONLY` com `statement_timeout` de 10 s e grava uma linha em `audit_log` (ferramenta,
   cliente, linhas, duração, status), sem valores. Os logs não levam valores de saúde nem
   tokens, e o log de acesso do uvicorn fica desligado.
8. **Leituras na resolução original.** As frequências cardíacas continuam amostra a amostra
   no banco e `get_timeseries` agrega só na consulta (5 min, 1 h ou 1 dia), o que deixa
   para depois os gráficos de zonas de treino.
9. **Limite por IP.** Dez respostas 400/401/403 nos caminhos de login em 10 minutos
   bloqueiam o IP por 10 minutos (429). Fica em memória: com uma réplica, basta.

## Consequências

- Trocar de domínio exige cadastrar a passkey de novo e reconectar o Claude.
- O limite por IP zera quando o serviço reinicia.
- O handler de revogação do SDK exige o campo `client_secret`, mesmo vazio, para clientes
  públicos. O Claude não revoga tokens, então não afeta o uso.
- O Railway aposentou o `railway.json` para serviços novos; a configuração do serviço
  (pasta `server`, Dockerfile, checagem em `/readyz`) é feita no painel.
