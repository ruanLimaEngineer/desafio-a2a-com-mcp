"""Agente da Central de Salas: host MCP por dentro, servidor A2A v1.0 por fora.

Sem LLM: o pedido tem formato fixo e a decisao e por regra. O agente NAO tem
regra de sala: conflito, politica e alternativas sao do servidor MCP. Ele so
traduz protocolo.

A PONTE esta em `Agente._chamar_reserva` (input_required do MCP vira
TASK_STATE_INPUT_REQUIRED e o requestState e guardado na Task) e em
`Agente._continuar` (a resposta do cliente A2A volta ao MCP, com id novo).

O cliente MCP e HTTP/JSON-RPC cru de proposito: o cliente do SDK com callback de
elicitation responderia a pergunta sozinho e a Task nunca pausaria.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sys
from itertools import count
from typing import Any

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

PORTA = int(os.getenv("AGENT_PORT", "7300"))
HOST = os.getenv("AGENT_HOST", "127.0.0.1")
URL_PUBLICA = os.getenv("AGENT_PUBLIC_URL", f"http://127.0.0.1:{PORTA}")
MCP_URL = os.getenv("MCP_URL", "http://127.0.0.1:7301/mcp")

PROTOCOLO_MCP = "2026-07-28"
CAPABILITIES = {"elicitation": {"form": {}}}

SUBMITTED, WORKING = "TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"
INPUT_REQUIRED, COMPLETED = "TASK_STATE_INPUT_REQUIRED", "TASK_STATE_COMPLETED"
CANCELED, FAILED = "TASK_STATE_CANCELED", "TASK_STATE_FAILED"
TERMINAIS = {COMPLETED, CANCELED, FAILED}

PEDIDO_RE = re.compile(
    r"^\s*reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
ESCOLHA_RE = re.compile(r"^\s*escolha=(?P<valor>\S+)\s*$", re.IGNORECASE)


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Cliente MCP (HTTP cru, sem sessao: toda requisicao carrega seu proprio _meta)
# --------------------------------------------------------------------------- #
class McpErro(Exception):
    def __init__(self, erro: dict[str, Any]):
        super().__init__(erro.get("message", "erro MCP"))
        self.erro = erro


class ClienteMcp:
    def __init__(self, url: str) -> None:
        self.url = url
        self._ids = count(1)
        self._http = httpx.AsyncClient(timeout=30)

    def _novo_id(self) -> str:
        # id sempre novo por request (inclusive o retry do MRTR)
        return f"ag-{next(self._ids)}-{secrets.token_hex(4)}"

    @staticmethod
    def _meta(traceparent: str | None) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "io.modelcontextprotocol/protocolVersion": PROTOCOLO_MCP,
            "io.modelcontextprotocol/clientInfo": {"name": "agente-central-de-salas", "version": "1.0.0"},
            "io.modelcontextprotocol/clientCapabilities": CAPABILITIES,
        }
        if traceparent:
            meta["traceparent"] = traceparent
        return meta

    async def requisitar(
        self, metodo: str, params: dict[str, Any], traceparent: str | None, nome: str | None = None
    ) -> dict[str, Any]:
        cabecalhos = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": PROTOCOLO_MCP,
            "Mcp-Method": metodo,
        }
        if nome:
            cabecalhos["Mcp-Name"] = nome
        corpo = {
            "jsonrpc": "2.0",
            "id": self._novo_id(),
            "method": metodo,
            "params": {**params, "_meta": self._meta(traceparent)},
        }
        resp = await self._http.post(self.url, json=corpo, headers=cabecalhos)
        dados = _decodificar(resp)
        if "error" in dados:
            raise McpErro(dados["error"])
        return dados.get("result") or {}

    async def listar_ferramentas(self, traceparent: str | None) -> set[str]:
        res = await self.requisitar("tools/list", {}, traceparent)
        return {t["name"] for t in res.get("tools", [])}

    async def ler_versao_politica(self, traceparent: str | None) -> str:
        res = await self.requisitar("resources/read", {"uri": "politica://uso"}, traceparent, nome="politica://uso")
        texto = ((res.get("contents") or [{}])[0]).get("text", "")
        primeira = texto.splitlines()[0] if texto else ""
        return primeira.split(":", 1)[1].strip() if ":" in primeira else ""

    async def chamar_ferramenta(
        self, nome: str, argumentos: dict[str, Any], traceparent: str | None, extra: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        params = {"name": nome, "arguments": argumentos, **(extra or {})}
        return await self.requisitar("tools/call", params, traceparent, nome=nome)


def _decodificar(resp: httpx.Response) -> dict[str, Any]:
    tipo = resp.headers.get("content-type", "")
    if "text/event-stream" in tipo:
        for linha in resp.text.splitlines():
            if linha.startswith("data:"):
                return json.loads(linha[5:].strip())
        return {}
    try:
        return resp.json()
    except ValueError:
        return {"error": {"code": -32603, "message": f"resposta invalida do MCP (HTTP {resp.status_code})"}}


def _texto(result: dict[str, Any]) -> str:
    return " ".join(p.get("text", "") for p in result.get("content", []) if isinstance(p, dict))


# --------------------------------------------------------------------------- #
# Task A2A
# --------------------------------------------------------------------------- #
class Task:
    def __init__(self, traceparent: str | None) -> None:
        self.id = f"task-{secrets.token_hex(6)}"
        self.context_id = f"ctx-{secrets.token_hex(6)}"
        self.estado = SUBMITTED
        self.mensagem_status: dict[str, Any] | None = None
        self.history: list[dict[str, Any]] = []
        self.artifacts: list[dict[str, Any]] = []
        self.lock = asyncio.Lock()
        self.trace_id = _trace_id(traceparent)
        self.politica = ""
        # --- estado PRIVADO da ponte: nunca sai em nenhuma resposta A2A ---
        self.request_state: str | None = None
        self.input_key: str | None = None
        self.alternativas: list[str] = []
        self.argumentos: dict[str, Any] = {}

    def traceparent(self) -> str | None:
        # mesmo trace-id durante toda a Task; span-id novo a cada request
        return f"00-{self.trace_id}-{secrets.token_hex(8)}-01" if self.trace_id else None

    def msg_agente(self, texto: str) -> dict[str, Any]:
        return {
            "messageId": f"msg-{secrets.token_hex(6)}",
            "role": "ROLE_AGENT",
            "parts": [{"text": texto}],
            "taskId": self.id,
            "contextId": self.context_id,
        }

    def definir(self, estado: str, texto: str | None = None) -> None:
        self.estado = estado
        if texto is not None:
            m = self.msg_agente(texto)
            self.mensagem_status = m
            self.history.append(m)

    def serializar(self) -> dict[str, Any]:
        status: dict[str, Any] = {"state": self.estado}
        if self.mensagem_status:
            status["message"] = self.mensagem_status
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": self.history,
            "artifacts": self.artifacts,
        }


def _trace_id(traceparent: str | None) -> str | None:
    if not traceparent:
        return None
    partes = traceparent.split("-")
    return partes[1] if len(partes) == 4 and len(partes[1]) == 32 else None


class ErroRpc(Exception):
    def __init__(self, codigo: int, mensagem: str) -> None:
        super().__init__(mensagem)
        self.codigo, self.mensagem = codigo, mensagem


class Agente:
    def __init__(self) -> None:
        self.mcp = ClienteMcp(MCP_URL)
        self.tasks: dict[str, Task] = {}

    # ----- A2A: SendMessage -------------------------------------------------
    async def send_message(self, params: dict[str, Any], traceparent: str | None) -> dict[str, Any]:
        msg = params.get("message") or {}
        texto = " ".join(p.get("text", "") for p in msg.get("parts", []) if isinstance(p, dict)).strip()
        task_id = msg.get("taskId")

        if task_id:
            task = self.tasks.get(task_id)
            if task is None:
                raise ErroRpc(-32001, f"Task nao encontrada: {task_id}")
            async with task.lock:
                if task.estado in TERMINAIS:
                    raise ErroRpc(-32004, f"Task {task.id} esta em estado terminal ({task.estado}) e nao aceita mensagens")
                if task.estado != INPUT_REQUIRED:
                    raise ErroRpc(-32004, f"Task {task.id} nao esta aguardando resposta ({task.estado})")
                task.history.append(msg)
                if traceparent and not task.trace_id:
                    task.trace_id = _trace_id(traceparent)
                await self._continuar(task, texto)
            return {"task": task.serializar()}

        task = Task(traceparent)
        self.tasks[task.id] = task
        async with task.lock:
            task.history.append(msg)
            task.definir(WORKING)  # SUBMITTED -> WORKING antes de qualquer trabalho
            await self._iniciar(task, texto)
        return {"task": task.serializar()}

    async def get_task(self, params: dict[str, Any]) -> dict[str, Any]:
        task = self.tasks.get(params.get("id", ""))
        if task is None:
            raise ErroRpc(-32001, f"Task nao encontrada: {params.get('id')}")
        return {"task": task.serializar()}

    # ----- Fluxo ---------------------------------------------------------------
    async def _iniciar(self, task: Task, texto: str) -> None:
        m = PEDIDO_RE.match(texto)
        if not m:
            task.definir(
                FAILED,
                "Pedido invalido. Use: reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>",
            )
            return
        task.argumentos = {k: m.group(k) for k in ("sala", "inicio", "fim", "responsavel")}
        try:
            # descoberta em runtime (nada de lista fixa) e leitura do resource
            ferramentas = await self.mcp.listar_ferramentas(task.traceparent())
            if "reservar_sala" not in ferramentas:
                task.definir(FAILED, "O servidor MCP nao oferece a ferramenta reservar_sala")
                return
            task.politica = await self.mcp.ler_versao_politica(task.traceparent())
            await self._chamar_reserva(task, extra=None)
        except McpErro as e:
            task.definir(FAILED, e.erro.get("message", "erro do servidor MCP"))
        except httpx.HTTPError as e:
            task.definir(FAILED, f"Falha ao falar com o servidor MCP: {e}")

    async def _chamar_reserva(self, task: Task, extra: dict[str, Any] | None) -> None:
        res = await self.mcp.chamar_ferramenta("reservar_sala", task.argumentos, task.traceparent(), extra)

        # ===== A PONTE (ida): input_required do MCP vira pausa da Task =====
        if res.get("resultType") == "input_required":
            pedidos = res.get("inputRequests") or {}
            chave = next(iter(pedidos), None)
            if not chave or not res.get("requestState"):
                task.definir(FAILED, "Resposta input_required invalida do servidor MCP")
                return
            campo = (((pedidos[chave].get("params") or {}).get("requestedSchema") or {}).get("properties") or {}).get("sala", {})
            alts = campo.get("enum") or ([campo["const"]] if "const" in campo else [])
            task.input_key = chave
            task.request_state = res["requestState"]  # opaco: so guardar e ecoar
            task.alternativas = list(alts)
            task.definir(INPUT_REQUIRED, "alternativas: " + ", ".join(alts))
            return

        if res.get("isError"):
            task.request_state = None
            task.definir(FAILED, _texto(res))
            return

        dados = res.get("structuredContent") or {}
        task.request_state = None
        if dados.get("reservado") is False:
            task.definir(CANCELED, "Reserva cancelada: alternativas recusadas.")
            return
        reserva = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": task.politica or dados.get("politica"),
        }
        task.artifacts.append(
            {"artifactId": f"art-{secrets.token_hex(6)}", "name": "reserva", "parts": [{"text": json.dumps(reserva)}]}
        )
        task.definir(COMPLETED, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")

    async def _continuar(self, task: Task, texto: str) -> None:
        m = ESCOLHA_RE.match(texto)
        valor = m.group("valor") if m else None

        if valor is None or (valor.lower() != "recusar" and valor not in task.alternativas):
            # escolha invalida: a Task continua pausada e repete a lista
            task.definir(INPUT_REQUIRED, "alternativas: " + ", ".join(task.alternativas))
            return

        task.definir(WORKING)
        if valor.lower() == "recusar":
            resposta = {"action": "decline"}
        else:
            resposta = {"action": "accept", "content": {"sala": valor}}
        # ===== A PONTE (volta): o MESMO tools/call, com id novo, levando
        # inputResponses (mesma chave) e o requestState ecoado sem modificacao =====
        extra = {"inputResponses": {task.input_key: resposta}, "requestState": task.request_state}
        try:
            await self._chamar_reserva(task, extra)
        except McpErro as e:
            task.definir(FAILED, e.erro.get("message", "erro do servidor MCP"))
        except httpx.HTTPError as e:
            task.definir(FAILED, f"Falha ao falar com o servidor MCP: {e}")


# --------------------------------------------------------------------------- #
# HTTP: Agent Card e endpoint JSON-RPC /a2a
# --------------------------------------------------------------------------- #
AGENTE = Agente()


def agent_card() -> dict[str, Any]:
    return {
        "name": "Central de Salas",
        "description": "Reserva salas de reuniao da Hill Valley Tech.",
        "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
        "version": "1.0.0",
        "supportedInterfaces": [{"url": f"{URL_PUBLICA}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "reservar-sala",
                "name": "Reservar sala",
                "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                "tags": ["salas", "agenda"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
                "examples": [
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            }
        ],
    }


async def rota_card(_: Request) -> JSONResponse:
    return JSONResponse(agent_card())


async def rota_a2a(req: Request) -> JSONResponse:
    try:
        corpo = await req.json()
    except ValueError:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON invalido"}})
    rid = corpo.get("id")
    metodo, params = corpo.get("method"), corpo.get("params") or {}
    traceparent = req.headers.get("traceparent")
    try:
        if metodo == "SendMessage":
            resultado = await AGENTE.send_message(params, traceparent)
        elif metodo == "GetTask":
            resultado = await AGENTE.get_task(params)
        else:
            raise ErroRpc(-32601, f"Metodo nao suportado: {metodo}")
    except ErroRpc as e:
        return JSONResponse({"jsonrpc": "2.0", "id": rid, "error": {"code": e.codigo, "message": e.mensagem}})
    return JSONResponse({"jsonrpc": "2.0", "id": rid, "result": resultado})


app = Starlette(
    routes=[
        Route("/.well-known/agent-card.json", rota_card, methods=["GET"]),
        Route("/a2a", rota_a2a, methods=["POST"]),
    ]
)

if __name__ == "__main__":
    log(f"agente A2A ouvindo em http://{HOST}:{PORTA} (MCP em {MCP_URL})")
    uvicorn.run(app, host=HOST, port=PORTA, log_level="warning")
