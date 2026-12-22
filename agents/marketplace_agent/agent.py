"""
Marketplace Agent — the website's orchestrator (ADK custom agent, no LLM)
==========================================================================
"OfferBridge" is the website the buyer uses. Its agent sits in the
middle of every negotiation and earns a commission when a deal closes:

    buyer web page ──A2A──► marketplace_agent ──A2A──► seller_agent
                    offer     (this file)       offer    ACCEPT / COUNTER / REJECT

What it does for each offer:
  1. Checks it: a known listing, a whole-dollar price, the negotiation still
     open, at most MAX_ROUNDS offers.
  2. Forwards it to the seller agent over A2A (discovered from its Agent Card),
     keeping one seller conversation (contextId) per negotiation.
  3. Reads the seller's decision from its submit_decision tool result — the
     recorded decision, not the prose.
  4. On ACCEPT: charges the seller its commission (COMMISSION_PCT of the sale
     price), records the deal in data/marketplace_deals.json, and closes the
     negotiation. REJECT or the round limit also close it.

Why no LLM: the marketplace handles money and must never change an offer or a
decision. Plain code is predictable; the seller agent does the negotiating.

Talking to it (what the web page sends, as an A2A DataPart — or the same JSON as text):
    {"action": "offer", "property_id": "...", "offer": 345000, "message": "optional"}
    {"action": "accept_counter"}      accept the listing agent's latest counter
    {"action": "walk_away"}
A counter is a binding offer from the seller (submit_decision only records
counters at or above the seller's minimum), so accepting it closes the deal at
that price without another round. After the last round, the seller's final
counter stays open ("final_counter") until the buyer accepts it or walks away.
It replies with a text summary plus a DataPart holding the structured result
(see _result()). One A2A contextId = one negotiation.

Run with:
    adk web --a2a agents/
"""

from __future__ import annotations

import json
import logging
import math
import os
import sys
import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from pathlib import Path

try:  # OS certificate store (antivirus / proxies that inspect HTTPS)
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass

import httpx
from a2a.client import A2ACardResolver
from a2a.types import TaskState
from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (_REPO_ROOT, _REPO_ROOT / "mcp_servers"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import listings  # noqa: E402  the website's listing data (mcp_servers/listings.py)
from orchestrator.a2a_13_orchestrated_negotiation import (  # noqa: E402
    ask,
    client_for,
    extract_agent_text,
    seller_decision,
)

logger = logging.getLogger(__name__)

MARKETPLACE_NAME = "OfferBridge"
COMMISSION_PCT = listings.MARKETPLACE_COMMISSION_PCT  # paid by the seller on a closed deal
MAX_ROUNDS = 5
SELLER_URL = os.environ.get("MARKETPLACE_SELLER_URL", "http://127.0.0.1:8000/a2a/seller_agent")
DEALS_FILE = _REPO_ROOT / "data" / "marketplace_deals.json"

# Tags ADK uses to carry an A2A DataPart through a GenAI part (both directions).
_DATA_START, _DATA_END = b"<a2a_datapart_json>", b"</a2a_datapart_json>"

# Per-negotiation state, kept in the ADK session (one session per A2A contextId).
_K = "marketplace:"
OPEN, DEAL, REJECTED, WALKED_AWAY, MAX_ROUNDS_REACHED = (
    "open", "deal", "rejected", "walked_away", "max_rounds")
FINAL_COUNTER = "final_counter"  # rounds used up, but the seller's last counter can still be accepted
ACTIONS = ("offer", "accept_counter", "walk_away")


# ─── Reading the request ──────────────────────────────────────────────────────

def _request_from(content: types.Content | None) -> dict | None:
    """The request dict: from a DataPart (ADK hands it over as a tagged blob) or JSON text."""
    texts = []
    for part in (content.parts if content else None) or []:
        blob = part.inline_data.data if part.inline_data else None
        if blob and blob.startswith(_DATA_START) and blob.endswith(_DATA_END):
            raw = json.loads(blob[len(_DATA_START):-len(_DATA_END)])
            data = raw.get("data", raw) if isinstance(raw, dict) else None
            if isinstance(data, dict):
                return data
        if part.text:
            texts.append(part.text)
    text = "".join(texts).strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
            return data if isinstance(data, dict) else None
        except ValueError:
            return None
    return None


def _data_part(data: dict) -> types.Part:
    """A GenAI part that ADK's A2A server sends to the client as a DataPart."""
    try:
        from google.adk.a2a import _compat  # version-agnostic (a2a-sdk 0.3 / 1.x)

        blob = _compat.data_part_blob_bytes(_compat.make_data_part(data=data))
    except (ImportError, AttributeError):  # fallback: the a2a-sdk 0.3 layout
        blob = json.dumps({"kind": "data", "data": data}).encode()
    return types.Part(inline_data=types.Blob(
        data=_DATA_START + blob + _DATA_END, mime_type="text/plain"))


# ─── Talking to the seller ────────────────────────────────────────────────────

def _property_line(listing: dict) -> str:
    facts = [
        listing.get("property_type"),
        f"{listing['bedrooms']} bd" if listing.get("bedrooms") is not None else None,
        f"{listing['bathrooms']:g} ba" if listing.get("bathrooms") is not None else None,
        f"{listing['sqft']:,} sqft" if listing.get("sqft") else None,
        f"built {listing['year_built']}" if listing.get("year_built") else None,
        f"{listing['days_on_market']} days on market" if listing.get("days_on_market") is not None else None,
    ]
    return (f"{listing['address']} (property_id: {listing['property_id']}), listed at "
            f"${listing['list_price']:,} — " + ", ".join(f for f in facts if f))


def _seller_prompt(listing: dict, offer: int, buyer_text: str, round_num: int) -> str:
    return (
        f"Offer received through the {MARKETPLACE_NAME} marketplace.\n"
        f"Property: {_property_line(listing)}.\n\n"
        f"The buyer's offer this round: ${offer:,} (pass buyer_offer={offer} to "
        f"submit_decision). Their message:\n\n{buyer_text}\n\n"
        f"This is round {round_num} of {MAX_ROUNDS}. Respond with ACCEPT, COUNTER or REJECT."
    )


def _tools_used(task) -> list[str]:
    names: list[str] = []
    for msg in task.history or []:
        for part in msg.parts:
            data = getattr(part.root, "data", None)
            if isinstance(data, dict) and "args" in data and data.get("name") not in names:
                names.append(data.get("name"))
    return [n for n in names if n]


async def _ask_seller(prompt: str, context_id: str | None) -> dict:
    """Send one message to the seller agent over A2A; return its reply and recorded decision."""
    async with httpx.AsyncClient(timeout=180.0) as http:
        card = await A2ACardResolver(httpx_client=http, base_url=SELLER_URL).get_agent_card()
        # Send to where we found the card: agent.json hardcodes localhost:8000.
        card.url = SELLER_URL
        task = await ask(client_for(http, card), "seller", prompt, context_id,
                         log=lambda line: logger.info(line.strip()))
    completed = task.status.state == TaskState.completed
    decision = seller_decision(task) if completed else None
    return {
        "context_id": task.context_id,
        "completed": completed,
        "state": task.status.state.value,
        "text": extract_agent_text(task),
        "action": decision["recorded"] if decision else None,
        "price": decision["price"] if decision else None,
        "tools": _tools_used(task),
    }


# ─── Deals ledger ─────────────────────────────────────────────────────────────

def commission_for(price: int) -> int:
    return int(math.floor(price * COMMISSION_PCT / 100 + 0.5))


def _record_deal(deal: dict) -> None:
    DEALS_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        ledger = json.loads(DEALS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        ledger = []
    ledger.append(deal)
    DEALS_FILE.write_text(json.dumps(ledger, indent=2), encoding="utf-8")


def _close_deal(listing: dict, price: int, round_num: int, closed_by: str) -> dict:
    """Charge the seller's commission, record the deal, and return it."""
    fee = commission_for(price)
    deal = {
        "deal_id": f"deal_{uuid.uuid4().hex[:10]}",
        "closed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "property_id": listing["property_id"],
        "address": listing["address"],
        "list_price": listing["list_price"],
        "sale_price": price,
        "rounds": round_num,
        "closed_by": closed_by,  # "seller_accepted_offer" or "buyer_accepted_counter"
        "commission_pct": COMMISSION_PCT,
        "commission": fee,
        "commission_paid_by": "seller",
        "seller_net": price - fee,
    }
    _record_deal(deal)
    return deal


def _deal_summary(deal: dict) -> str:
    price, fee = deal["sale_price"], deal["commission"]
    return (f"{MARKETPLACE_NAME}: deal closed at ${price:,} in round {deal['rounds']}. "
            f"Marketplace commission ({COMMISSION_PCT:g}%, paid by the seller): ${fee:,}. "
            f"Seller nets ${deal['seller_net']:,}. Deal {deal['deal_id']} recorded.")


# ─── The agent ────────────────────────────────────────────────────────────────

def _result(status: str, round_num: int, **extra) -> dict:
    return {
        "marketplace": MARKETPLACE_NAME,
        "status": status,
        "round": round_num,
        "max_rounds": MAX_ROUNDS,
        "commission_pct": COMMISSION_PCT,
        **extra,
    }


class MarketplaceAgent(BaseAgent):
    """Relays buyer offers to the seller agent and takes a commission on closed deals."""

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        state = ctx.session.state
        delta: dict = {}
        result = await self._handle(_request_from(ctx.user_content), state, delta)
        summary = result.pop("summary")
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(role="model", parts=[types.Part(text=summary), _data_part(result)]),
            actions=EventActions(state_delta=delta),
        )

    async def _handle(self, request: dict | None, state, delta: dict) -> dict:
        status = state.get(_K + "status", OPEN)
        round_num = state.get(_K + "round", 0)
        property_id = state.get(_K + "property_id")

        completed_rounds = round_num

        def error(message: str) -> dict:
            return _result(status, completed_rounds, error=message,
                           summary=f"{MARKETPLACE_NAME}: {message}")

        action = (request or {}).get("action")
        if action not in ACTIONS:
            return error('Send {"action": "offer", "property_id": ..., "offer": <dollars>}, '
                         '{"action": "accept_counter"} or {"action": "walk_away"}.')
        counter_price = state.get(_K + "seller_counter")
        if status == FINAL_COUNTER and action == "offer":
            return error(f"All {MAX_ROUNDS} offers are used. Accept the listing agent's final "
                         f"counter of ${counter_price:,} or walk away.")
        if status not in (OPEN, FINAL_COUNTER):
            return error(f"This negotiation is closed ({status.replace('_', ' ')}). "
                         "Start a new one (a new A2A context).")

        if action == "walk_away":
            delta[_K + "status"] = WALKED_AWAY
            return _result(WALKED_AWAY, round_num,
                           summary=f"{MARKETPLACE_NAME}: the buyer walked away. No commission is charged.")

        if action == "accept_counter":
            listing = listings.find_listing(property_id or "")
            if not counter_price or not listing:
                return error("There is no counter from the listing agent to accept.")
            deal = _close_deal(listing, counter_price, round_num, "buyer_accepted_counter")
            delta.update({_K + "status": DEAL, _K + "seller_counter": None})
            return _result(DEAL, round_num, property_id=property_id, address=listing["address"],
                           offer=counter_price,
                           buyer_text=f"BUYER: We accept your counter of ${counter_price:,}.",
                           deal=deal, summary=_deal_summary(deal))

        # ── Validate the offer ────────────────────────────────────────
        requested_id = str(request.get("property_id") or "")
        if property_id and requested_id != property_id:
            return error(f"This negotiation is for {property_id}. Start a new one for another house.")
        listing = listings.find_listing(requested_id)
        if not listing:
            return error(f"Unknown listing: {requested_id!r}.")
        try:
            offer = int(request.get("offer"))
        except (TypeError, ValueError):
            return error("The offer must be a whole number of dollars.")
        if offer <= 0:
            return error("The offer must be a positive amount.")
        completed_rounds = round_num  # errors below report this: a failed call uses no round
        round_num += 1
        note = str(request.get("message") or "").strip()
        buyer_text = f"BUYER: We offer ${offer:,}." + (f" {note}" if note else "")

        # ── Forward it to the seller ──────────────────────────────────
        try:
            reply = await _ask_seller(_seller_prompt(listing, offer, buyer_text, round_num),
                                      state.get(_K + "seller_context_id"))
        except Exception as e:  # seller unreachable, protocol error
            logger.exception("seller agent call failed")
            return error(f"The listing agent could not be reached: {type(e).__name__}: {e}")
        if not reply["completed"]:
            return error(f"The listing agent's task ended {reply['state']}: {reply['text']}")

        delta.update({
            _K + "property_id": listing["property_id"],
            _K + "round": round_num,
            _K + "seller_context_id": reply["context_id"],
        })
        seller = {k: reply[k] for k in ("action", "price", "text", "tools")}
        common = {"property_id": listing["property_id"], "address": listing["address"],
                  "offer": offer, "buyer_text": buyer_text, "seller": seller}

        # ── Act on the seller's recorded decision ─────────────────────
        # A counter stays open only until the buyer's next offer replaces it.
        countered = reply["action"] == "COUNTER" and bool(reply["price"])
        delta[_K + "seller_counter"] = int(reply["price"]) if countered else None
        if reply["action"] == "ACCEPT":
            deal = _close_deal(listing, reply["price"], round_num, "seller_accepted_offer")
            delta[_K + "status"] = DEAL
            return _result(DEAL, round_num, **common, deal=deal, summary=_deal_summary(deal))
        if reply["action"] == "REJECT":
            delta[_K + "status"] = REJECTED
            return _result(REJECTED, round_num, **common, summary=(
                f"{MARKETPLACE_NAME}: the listing agent rejected the offer of ${offer:,}. "
                "The negotiation is closed. No commission is charged."))
        if round_num >= MAX_ROUNDS:
            if countered:
                delta[_K + "status"] = FINAL_COUNTER
                return _result(FINAL_COUNTER, round_num, **common, counter=reply["price"], summary=(
                    f"{MARKETPLACE_NAME}: that was your last offer ({MAX_ROUNDS} of {MAX_ROUNDS}). "
                    f"The listing agent's final counter is ${reply['price']:,}: accept it to close "
                    "the deal, or walk away."))
            delta[_K + "status"] = MAX_ROUNDS_REACHED
            return _result(MAX_ROUNDS_REACHED, round_num, **common, summary=(
                f"{MARKETPLACE_NAME}: no agreement after {MAX_ROUNDS} rounds. "
                "The negotiation is closed. No commission is charged."))
        counter = (f"The listing agent countered at ${reply['price']:,}: accept it, or make "
                   "another offer." if countered
                   else "The listing agent did not record a decision this round.")
        return _result(OPEN, round_num, **common, counter=reply["price"] if countered else None,
                       summary=f"{MARKETPLACE_NAME}: round {round_num} of {MAX_ROUNDS}. {counter}")


root_agent = MarketplaceAgent(
    name="marketplace_agent",
    description=(
        f"{MARKETPLACE_NAME} marketplace: relays buyer offers to the listing agent over "
        f"A2A and earns a {COMMISSION_PCT:g}% commission (paid by the seller) on closed deals."
    ),
)
