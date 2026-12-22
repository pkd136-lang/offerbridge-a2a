"""
Buyer web page — logic (no Streamlit here)
===========================================
  fetch_listings()      MCP client: starts the pricing MCP server over stdio and
                        calls its list_homes_for_sale tool (live Plainsboro data).
  fetch_market_price()  MCP client: get_market_price for one house (its
                        comparable sales, shown before you make an offer).
  send_to_marketplace() A2A client: sends YOUR offer (or walk-away) to the
                        marketplace_agent — the website's orchestrator — at the
                        base URL (http://127.0.0.1:8000). The marketplace
                        forwards it to the seller agent and returns the result:
                        the seller's ACCEPT / COUNTER / REJECT, the negotiation
                        status and, on a deal, its commission.

The page never talks to the seller agent directly:
    page ──A2A──► marketplace_agent ──A2A──► seller_agent
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Callable

import httpx
from a2a.client import A2ACardResolver
from a2a.types import DataPart, Message, Part, Role, Task, TaskState, TextPart
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from orchestrator.a2a_13_orchestrated_negotiation import (  # noqa: E402
    client_for,
    extract_agent_text,
)

PRICING_SERVER = REPO_ROOT / "mcp_servers" / "pricing_server.py"
DEFAULT_BASE_URL = "http://127.0.0.1:8000"
MARKETPLACE_AGENT = "marketplace_agent"
MAX_ROUNDS = 5  # enforced by the marketplace agent; used here for display
REJECT_BELOW_COMPS_PCT = 5  # the seller's lowball rule (enforced in its submit_decision tool)
REJECT_FROM_ROUND = 3  # the seller counters lowballs in earlier rounds

Emit = Callable[[dict], None]


# ─── Listings over MCP ────────────────────────────────────────────────────────

def _tool_json(result) -> dict:
    """The dict a FastMCP tool returned, from structuredContent or the text block."""
    data = result.structuredContent
    if isinstance(data, dict):
        if set(data) == {"result"} and isinstance(data["result"], dict):
            data = data["result"]
        return data
    for block in result.content:
        text = getattr(block, "text", None)
        if text:
            return json.loads(text)
    raise ValueError("the MCP tool returned no data")


async def _call_pricing_tool(tool: str, args: dict) -> dict:
    """Start the pricing MCP server (stdio), call one tool, return its dict."""
    params = StdioServerParameters(command=sys.executable, args=[str(PRICING_SERVER)])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, args)
    if result.isError:
        raise RuntimeError(" ".join(getattr(b, "text", "") for b in result.content))
    data = _tool_json(result)
    if "error" in data:
        raise RuntimeError(data["error"])
    return data


async def fetch_listings(refresh: bool = False) -> dict:
    """list_homes_for_sale: the live Plainsboro listings."""
    return await _call_pricing_tool(
        "list_homes_for_sale",
        {"city": "Plainsboro", "state": "NJ", "limit": 10, "refresh": refresh},
    )


async def fetch_market_price(address: str) -> dict:
    """get_market_price: comparable sales and market statistics for one house."""
    return await _call_pricing_tool("get_market_price", {"address": address})


def comps_reference(market: dict) -> dict | None:
    """The seller's lowball line (5% below the median comparable sale), from the comps the seller uses."""
    prices = sorted(c["price"] for c in market.get("comparable_sales") or [] if c.get("price"))
    if not prices:
        return None
    mid = len(prices) // 2
    median = prices[mid] if len(prices) % 2 else (prices[mid - 1] + prices[mid]) // 2
    return {"median": median, "reject_at_or_below": int(median * (1 - REJECT_BELOW_COMPS_PCT / 100))}


# ─── Agent discovery ──────────────────────────────────────────────────────────

def check_agent(base_url: str, name: str = MARKETPLACE_AGENT) -> str | None:
    """None if the agent's card loads at base_url, else the error."""
    url = f"{base_url.rstrip('/')}/a2a/{name}/.well-known/agent-card.json"
    try:
        httpx.get(url, timeout=3.0).raise_for_status()
        return None
    except httpx.HTTPError as e:
        return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


# ─── One request to the marketplace agent ─────────────────────────────────────

def _reply_parts(task: Task) -> tuple[str, dict | None]:
    """(summary text, structured result) from the task's artifacts."""
    text, data = "", None
    for artifact in task.artifacts or []:
        for part in artifact.parts:
            if isinstance(part.root, TextPart) and not text:
                text = part.root.text
            elif isinstance(part.root, DataPart) and "status" in part.root.data:
                data = part.root.data
    return text, data


async def send_to_marketplace(
    request: dict,
    context_id: str | None,
    emit: Emit,
    base_url: str = DEFAULT_BASE_URL,
) -> dict:
    """Send one request to the marketplace agent over A2A; return its result.

    request: {"action": "offer", "property_id", "offer", "message"}, {"action": "accept_counter"}
             or {"action": "walk_away"}.
    It goes as an A2A DataPart. context_id threads one negotiation (None starts one).

    Returns the marketplace's structured result (status, round, seller's
    reply, deal and commission...) plus "context_id" and "summary".
    """
    url = f"{base_url.rstrip('/')}/a2a/{MARKETPLACE_AGENT}"
    async with httpx.AsyncClient(timeout=300.0) as http:
        emit({"kind": "progress", "text": f"Contacting the marketplace agent at {url}"})
        card = await A2ACardResolver(httpx_client=http, base_url=url).get_agent_card()
        card.url = url  # send where we found it (agent.json hardcodes localhost:8000)
        client = client_for(http, card)
        message = Message(
            message_id=f"msg_{uuid.uuid4().hex[:8]}",
            role=Role.user,
            parts=[Part(root=DataPart(data=request))],
            context_id=context_id,
        )
        if request.get("action") == "offer":
            emit({"kind": "progress", "text": "The marketplace is forwarding your offer to the listing agent"})
        task = None
        async for event in client.send_message(message):
            if isinstance(event, Message):
                raise RuntimeError(f"The marketplace replied with a Message, expected a Task: {event!r}")
            task, _update = event
    if task is None:
        raise RuntimeError("The marketplace sent no response")
    summary, data = _reply_parts(task)
    if task.status.state != TaskState.completed or data is None:
        raise RuntimeError(f"The marketplace task ended {task.status.state.value}: {summary or extract_agent_text(task)}")
    return {**data, "summary": summary, "context_id": task.context_id}
