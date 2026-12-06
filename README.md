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
- Não encontrei limitação que impedisse algum item; **nada foi executado ainda** (ver abaixo), então eventuais divergências de wire só aparecerão na primeira rodada do validador.

## Saída do validador

**Ainda não foi executada.** O código foi escrito a partir de `exemplos/wire/` e `validador/validar.py`, mas o validador ainda não foi rodado contra esta entrega. A saída completa da última execução será colada aqui depois da primeira rodada.

```
(pendente)
```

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
