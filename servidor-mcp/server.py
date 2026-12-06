"""Servidor MCP da Central de Salas (Streamable HTTP, porta 7301, endpoint /mcp).

Usa o SDK oficial `mcp` v2 (revisao 2026-07-28 da spec). O ciclo de MRTR fica
no resolver `escolha_de_sala`: quando o intervalo esta ocupado ele devolve um
`Elicit`, e o SDK responde `resultType: input_required` com `inputRequests` e
`requestState`. O `requestState` e selado (AES-256-GCM, TTL de 10 minutos) com a
chave de REQUEST_STATE_SECRET, entao sobrevive a restart e nao e adulteravel.
"""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import (
    AcceptedElicitation,
    Elicit,
    ElicitationResult,
    MCPServer,
    RequestStateSecurity,
    Resolve,
)
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field, create_model

RAIZ = Path(__file__).resolve().parent.parent
DADOS = RAIZ / "dados"

PORTA = int(os.getenv("MCP_PORT", "7301"))
HOST = os.getenv("MCP_HOST", "127.0.0.1")
STATE_TTL_SEGUNDOS = 600  # 10 min, dentro da faixa de 5 a 30 min exigida

FUSO = timezone(timedelta(hours=-3))  # horario de Sao Paulo
ABRE, FECHA = 8, 20
MAX_DURACAO = timedelta(hours=2)
MAX_ALTERNATIVAS = 3

ERRO_SALA = "Sala inexistente: {sala}"
ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


# --------------------------------------------------------------------------- #
# Segredo do requestState
# --------------------------------------------------------------------------- #
def _segredo() -> str:
    segredo = os.getenv("REQUEST_STATE_SECRET", "")
    if len(segredo.encode()) < 32:
        sys.exit(
            "REQUEST_STATE_SECRET ausente ou curto (minimo 32 bytes). Gere uma com:\n"
            '  python3 -c "import secrets; print(secrets.token_hex(32))"\n'
            "e exporte: export REQUEST_STATE_SECRET=<valor>"
        )
    return segredo


# --------------------------------------------------------------------------- #
# Dominio em memoria (dados/ nunca e alterado: reservas novas ficam so no processo)
# --------------------------------------------------------------------------- #
SALAS: dict[str, dict[str, Any]] = {s["id"]: s for s in json.loads((DADOS / "salas.json").read_text())}
RESERVAS: list[dict[str, Any]] = json.loads((DADOS / "reservas.json").read_text())
_POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text()
POLITICA_VERSAO = _POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()


def _proximo_id() -> str:
    maior = max((int(r["id"].split("-")[1]) for r in RESERVAS), default=0)
    return f"res-{maior + 1:04d}"


def _dt(valor: str) -> datetime:
    try:
        dt = datetime.fromisoformat(valor)
    except (TypeError, ValueError):
        raise ToolError(f"Data/hora invalida (use ISO 8601 com fuso): {valor}") from None
    if dt.tzinfo is None:
        raise ToolError(f"Data/hora sem fuso horario: {valor}")
    return dt


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Aplica sala e politica. Levanta ToolError com as mensagens exatas."""
    if sala not in SALAS:
        raise ToolError(ERRO_SALA.format(sala=sala))
    ini, fi = _dt(inicio), _dt(fim)
    if fi <= ini:
        raise ToolError(ERRO_INTERVALO)
    ini_l, fi_l = ini.astimezone(FUSO), fi.astimezone(FUSO)
    abre = ini_l.replace(hour=ABRE, minute=0, second=0, microsecond=0)
    fecha = ini_l.replace(hour=FECHA, minute=0, second=0, microsecond=0)
    if ini_l < abre or ini_l > fecha or fi_l > fecha or fi_l.date() != ini_l.date():
        raise ToolError(ERRO_JANELA)
    if fi - ini > MAX_DURACAO:
        raise ToolError(ERRO_DURACAO)
    return ini, fi


def conflitos(sala: str, ini: datetime, fi: datetime) -> list[dict[str, Any]]:
    return [
        r
        for r in RESERVAS
        if r["sala"] == sala and _dt(r["inicio"]) < fi and ini < _dt(r["fim"])
    ]


def alternativas(sala: str, ini: datetime, fi: datetime) -> list[str]:
    """Salas livres no intervalo com capacidade >= a da pedida; ate 3; (capacidade, id)."""
    cap = SALAS[sala]["capacidade"]
    candidatas = [
        s for s in SALAS.values() if s["id"] != sala and s["capacidade"] >= cap and not conflitos(s["id"], ini, fi)
    ]
    candidatas.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in candidatas[:MAX_ALTERNATIVAS]]


# --------------------------------------------------------------------------- #
# Modelos de saida (structuredContent)
# --------------------------------------------------------------------------- #
class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


# --------------------------------------------------------------------------- #
# Log em stderr: metodo, id e traceparent de cada request
# --------------------------------------------------------------------------- #
async def log_requests(ctx: Any, call_next: Any) -> Any:
    meta = (ctx.params or {}).get("_meta") or {}
    linha = {
        "ts": round(time.time(), 3),
        "metodo": ctx.method,
        "id": ctx.request_id,
        "traceparent": meta.get("traceparent"),
    }
    print(json.dumps(linha), file=sys.stderr, flush=True)
    return await call_next(ctx)


# --------------------------------------------------------------------------- #
# Servidor
# --------------------------------------------------------------------------- #
mcp = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    request_state_security=RequestStateSecurity(keys=[_segredo()], ttl=STATE_TTL_SEGUNDOS),
    middleware=[log_requests],
)


@mcp.resource("politica://uso", mime_type="text/markdown")
def politica_de_uso() -> str:
    return _POLITICA_TEXTO


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS.values()])


@mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    ini, fi = validar(sala, inicio, fim)
    cs = conflitos(sala, ini, fi)
    return Disponibilidade(
        sala=sala,
        livre=not cs,
        conflitos=[ConflitoOut(id=c["id"], inicio=c["inicio"], fim=c["fim"], responsavel=c["responsavel"]) for c in cs],
    )


def escolha_de_sala(sala: str, inicio: str, fim: str) -> Elicit[Any] | None:
    """Resolver do MRTR: so pergunta quando ha conflito.

    Reexecuta a cada round, entao e deterministico: valida, detecta o conflito e
    calcula as alternativas sempre do mesmo jeito para o mesmo estado.
    """
    ini, fi = validar(sala, inicio, fim)
    if not conflitos(sala, ini, fi):
        return None
    alts = alternativas(sala, ini, fi)
    if not alts:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    escolha = create_model(
        "EscolhaDeSala",
        sala=(Literal[tuple(alts)], Field(description="Sala alternativa escolhida")),  # type: ignore[valid-type]
    )
    return Elicit("A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.", escolha)


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(
    sala: str,
    inicio: str,
    fim: str,
    responsavel: str,
    escolha: Annotated[ElicitationResult[Any], Resolve(escolha_de_sala)],
) -> ReservaOut:
    destino = sala
    if isinstance(escolha, AcceptedElicitation):
        if escolha.data is not None:  # houve conflito e o usuario escolheu uma alternativa
            destino = escolha.data.sala
    else:  # decline ou cancel: conclui normalmente, sem reservar
        return ReservaOut(reservado=False, motivo="recusado")

    ini, fi = validar(destino, inicio, fim)
    if conflitos(destino, ini, fi):  # a sala escolhida pode ter sido tomada no meio tempo
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    reserva = {"id": _proximo_id(), "sala": destino, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    RESERVAS.append(reserva)
    return ReservaOut(
        reserva=reserva["id"],
        sala=destino,
        inicio=inicio,
        fim=fim,
        responsavel=responsavel,
        politica=POLITICA_VERSAO,
    )


if __name__ == "__main__":
    print(f"central-de-salas ouvindo em http://{HOST}:{PORTA}/mcp", file=sys.stderr, flush=True)
    mcp.run("streamable-http", host=HOST, port=PORTA, streamable_http_path="/mcp", json_response=True, stateless_http=True)
