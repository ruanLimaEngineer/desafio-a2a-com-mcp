# A Ponte: um agente A2A com MCP por dentro

Dois processos Python, sem LLM:

- **`servidor-mcp/server.py`**: servidor MCP (SDK oficial `mcp==2.3.0`, revisão 2026-07-28 da spec) em Streamable HTTP, porta **7301**, endpoint `/mcp`. Três tools, um resource e o ciclo MRTR na reserva.
- **`agente/agent.py`**: host MCP por dentro (HTTP/JSON-RPC cru) e servidor A2A v1.0 por fora (binding JSON-RPC), porta **7300**, card em `/.well-known/agent-card.json` e endpoint em `/a2a`.

O enunciado original está no histórico do repositório (commit do base).

## Como rodar

Pré-requisitos: [`uv`](https://docs.astral.sh/uv/) (instala o Python 3.12 e as dependências sozinho) e Python 3.10+ para o validador.

```bash
# 1. gere o segredo do requestState (>= 32 bytes) e exporte
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
#    (ou copie .env.example para .env e preencha; os scripts leem o .env)

# 2. terminal 1: servidor MCP (deixe o stderr visivel: ele loga metodo, id e traceparent)
./start-mcp.sh

# 3. terminal 2: agente A2A
./start-agent.sh

# 4. terminal 3: validador (com os dois processos recem-iniciados)
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Nunca versione o valor do segredo. O `.env` está no `.gitignore`.

Portas e URLs podem ser trocadas por `MCP_PORT`, `AGENT_PORT`, `MCP_URL` e `AGENT_PUBLIC_URL`; os padrões são os do enunciado.

## Onde a ponte acontece

Em [`agente/agent.py`](agente/agent.py), método `Agente._chamar_reserva`: quando o `tools/call` de `reservar_sala` volta com `resultType: "input_required"`, o agente lê a `inputRequests` (chave e `enum` de alternativas), guarda a chave e o `requestState` **dentro do objeto `Task`** (campos privados que nunca entram em `serializar()`) e coloca a Task em `TASK_STATE_INPUT_REQUIRED` com a mensagem exata `alternativas: <ids>`. A volta acontece em `Agente._continuar`: o `SendMessage` com `taskId` e `escolha=<valor>` dispara o **mesmo** `tools/call`, com **id JSON-RPC novo** (`ClienteMcp._novo_id`), `inputResponses` com a mesma chave e o `requestState` ecoado sem modificação. O cliente MCP é HTTP cru de propósito: o cliente do SDK com callback de elicitation responderia a pergunta sozinho e a Task nunca pausaria. O agente não tem nenhuma regra de sala: conflito, política e alternativas são decididos pelo servidor MCP (`resolver escolha_de_sala` em `servidor-mcp/server.py`).

## Decisões técnicas

- **Proteção do `requestState`**: o servidor usa `RequestStateSecurity(keys=[REQUEST_STATE_SECRET], ttl=600)` do SDK. O token é **AES-256-GCM** (chave derivada por HKDF-SHA256), então é cifrado e autenticado: qualquer alteração dá `-32602 Invalid or expired requestState`. Além do segredo, o SDK amarra o token ao método, à tool, aos **argumentos** (digest) e ao nome do servidor (audiência), por isso um retry com argumentos adulterados é rejeitado e nunca produz reserva com os valores adulterados.
- **Validade**: 10 minutos (`STATE_TTL_SEGUNDOS = 600`, dentro da faixa de 5 a 30). Como a chave vem do ambiente, o token **sobrevive a restart** do servidor; o servidor não guarda nada em memória entre o `input_required` e o retry (as alternativas são recalculadas, de forma determinística, a cada round).
- **Segredo**: só via `REQUEST_STATE_SECRET`; o processo recusa subir sem ele ou com menos de 32 bytes. Nada hardcoded.
- **Estado das Tasks**: em memória no processo do agente, em um dicionário `id -> Task`, com um `asyncio.Lock` por Task. O estado pausado é por Task, então duas Tasks pausadas ao mesmo tempo não trocam de `requestState`. As reservas também são em memória (permitido pelo enunciado).
- **Sem sessão**: servidor em modo `stateless_http=True`; todo request do agente leva `protocolVersion` e `clientCapabilities` (`{"elicitation": {"form": {}}}`) no `_meta`, mais os headers `MCP-Protocol-Version`, `Mcp-Method` e `Mcp-Name`.
- **Descoberta em runtime**: a cada Task nova o agente faz `tools/list` (e confere que `reservar_sala` existe) e `resources/read politica://uso` (extrai a versão da primeira linha) antes do `tools/call`. Não há lista fixa de tools.
- **traceparent**: o agente guarda o `trace-id` do header do cliente A2A na Task e o propaga em todos os requests MCP daquela Task, com span-id novo a cada request. O servidor registra `metodo`, `id` e `traceparent` de cada request no stderr (JSON por linha).
- **Erros**: `isError: true` da tool vira `TASK_STATE_FAILED` com a mensagem exata no `status.message` e no histórico. `SendMessage` em Task terminal ou inexistente responde erro JSON-RPC (`-32004` e `-32001`).
- **Sem LLM**: o pedido tem formato fixo (`reservar sala=... inicio=... fim=... responsavel=...`) e a resposta à pausa é `escolha=<id>` ou `escolha=recusar`. Não há SDK de LLM nas dependências.

### Limitações e observações do SDK

- O SDK entrega MRTR de primeira classe via `Resolve`/`Elicit` (`mcp.server.mcpserver`); usei esse caminho em vez de montar `input_required` à mão. Com uma única alternativa, o `Literal` do Pydantic gera `const` no schema (aceito pelo enunciado).
- Tool inexistente e `resources/read` de URI inexistente são tratados pelo próprio SDK.
- Não encontrei limitação que impedisse algum item. O validador passou 36/36 na primeira rodada, sem ajustes no código (ver abaixo).

## Saída do validador

Executado de verdade (Python 3.12, `mcp==2.3.0`), com servidor MCP e agente recém-iniciados, `python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301` terminou com **código de saída 0**:

```
trace-id desta execucao: 6968a689b61bd94c816225aa24c53435
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```

### Verificações manuais do fluxo do avaliador (executadas)

- **stderr do MCP:** o agente emite `tools/list`, depois `resources/read` e só então `tools/call`, e os três levam o mesmo trace-id enviado pelo validador no header `traceparent` (span-id novo em cada request).
- **requestState adulterado** (um caractere trocado) -> `-32602` com HTTP 400.
- **Argumentos adulterados no retry** (`sala` diferente da selada) -> o estado é rejeitado com `-32602` (nenhuma reserva é criada).
- **Restart do servidor MCP** entre o `input_required` e o retry (mesmo `REQUEST_STATE_SECRET`) -> a reserva é concluída (`resultType: complete`, `isError: false`).
- **Conflito sem a capability de elicitation em form mode** -> `-32021` com `data.requiredCapabilities` e HTTP 400.

## Estrutura

```
├── servidor-mcp/server.py   servidor MCP (porta 7301)
├── agente/agent.py          agente A2A + host MCP (porta 7300)
├── start-mcp.sh             sobe o servidor MCP
├── start-agent.sh           sobe o agente
├── requirements.txt         dependencias com versoes travadas
├── pyproject.toml
├── .env.example
├── dados/ validador/ exemplos/   (do starter, nao alterados)
```
