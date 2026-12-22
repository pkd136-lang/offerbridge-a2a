"""
Seller Agent — Idiomatic ADK
===============================
One listing agent for every house: the property under negotiation is named in
each message, and its floor comes from get_minimum_acceptable_price.

Declarative LlmAgent with dual McpToolsets (pricing + inventory).
Demonstrates: multiple McpToolsets, information asymmetry via allowlist,
and a decision tool that enforces the seller's floor in code.

The seller has access to get_minimum_acceptable_price (from the inventory
server) — a tool the buyer never sees. An after_tool_callback remembers the
floor and the comparable-sales reference it returns, and submit_decision
enforces both in code:
  1. An offer at or above the floor is always ACCEPTED.
  2. Otherwise, from round 3 on (REJECT_FROM_ROUND), an offer 5% or more below
     the median comparable sale price is a lowball and is REJECTED — this ends
     the negotiation. In rounds 1–2 the seller counters even a lowball, so every
     negotiation gets at least 3 rounds.
  3. Otherwise the seller COUNTERS, at or above the floor.
In rounds 1–2 (before DISCOUNT_FROM_ROUND) the floor is the full list price:
the seller accepts only offers at or above list and counters at list. On
OfferBridge listings the floor itself is 99% of the list price (at most 1% off).
The round is counted in code: each A2A message is one ADK invocation, and the
seller keeps the invocation ids it has decided in (one session per negotiation).

Run with:
    adk web agents/
    adk web --a2a agents/
"""

import os
import json
import sys
from pathlib import Path

# Use the operating system's certificate store for HTTPS (the OpenAI calls).
# Needed on machines where antivirus or a proxy inspects HTTPS; harmless elsewhere.
try:
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass

from google.adk.agents import LlmAgent
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.mcp_tool.mcp_toolset import (
    McpToolset,
    StdioConnectionParams,
    StdioServerParameters,
)
from google.adk.tools.tool_context import ToolContext

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PRICING_SERVER = str(_REPO_ROOT / "mcp_servers" / "pricing_server.py")
_INVENTORY_SERVER = str(_REPO_ROOT / "mcp_servers" / "inventory_server.py")

# Seller has access to inventory tools (including private floor price).
_SELLER_ALLOWED_TOOLS = {
    "get_market_price",
    "calculate_discount",
    "get_inventory_level",
    "get_minimum_acceptable_price",  # seller-only
    "submit_decision",  # structured decision, floor enforced in code
}


def _enforce_seller_allowlist(
    tool: BaseTool, args: dict, tool_context: ToolContext
):
    """Block tools not on the seller's allowlist."""
    if tool.name not in _SELLER_ALLOWED_TOOLS:
        return {"error": f"tool '{tool.name}' is not authorized for the seller"}
    return None


# ─── submit_decision (enforces the seller's floor in code) ────────────────────

def submit_decision(
    action: str, price: int, buyer_offer: int, tool_context: ToolContext
) -> dict:
    """Submit the seller's decision for this round.

    The seller's rules are enforced here: an offer at or above the minimum is
    recorded as ACCEPT; otherwise an offer 5% or more below comparable sales is
    recorded as REJECT; nothing below the minimum can be accepted or countered.

    Args:
        action: Exactly "ACCEPT", "COUNTER" or "REJECT".
        price: The price in dollars (for REJECT, the buyer's offer).
        buyer_offer: The buyer's current offer in dollars, from their latest message.
    """
    action_upper = action.strip().upper()
    if action_upper not in ("ACCEPT", "COUNTER", "REJECT"):
        return {"error": f"action must be ACCEPT, COUNTER or REJECT, got: {action}"}
    round_num = _current_round(tool_context)
    decision = _apply_floor_policy(
        action_upper, price, buyer_offer,
        tool_context.state.get("seller_floor_price"),
        tool_context.state.get("seller_reject_at_or_below"),
        round_num=round_num,
        list_price=tool_context.state.get("seller_list_price"),
    )
    if "error" in decision:
        return {**decision, "round": round_num}
    tool_context.state["seller_decision"] = {
        "action": decision["action"],
        "price": decision["price"],
    }
    response = {"recorded": decision["action"], "price": decision["price"], "round": round_num}
    if decision["note"]:
        response["note"] = decision["note"]
    return response


# ─── Seller floor policy (deterministic, like the buyer's budget check) ───────

REJECT_FROM_ROUND = 3  # a lowball can be rejected only from this round on
DISCOUNT_FROM_ROUND = 3  # before this round the seller holds at the full list price


def _current_round(tool_context: ToolContext) -> int:
    """This negotiation's round: the number of messages (invocations) the seller has decided in.

    One A2A message = one ADK invocation, and the session is per negotiation, so
    retries of submit_decision within one message stay in the same round.
    """
    seen = list(tool_context.state.get("seller_rounds") or [])
    if tool_context.invocation_id not in seen:
        seen.append(tool_context.invocation_id)
        tool_context.state["seller_rounds"] = seen
    return len(seen)


def _floor_from_tool_response(response) -> int | None:
    """Read minimum_acceptable_price from a get_minimum_acceptable_price MCP result."""
    for candidate in _tool_payloads(response):
        constraints = candidate.get("pricing_constraints")
        if isinstance(constraints, dict) and isinstance(constraints.get("minimum_acceptable_price"), int):
            return constraints["minimum_acceptable_price"]
    return None


def _list_price_from_tool_response(response) -> int | None:
    """Read pricing_constraints.list_price from a get_minimum_acceptable_price result."""
    for candidate in _tool_payloads(response):
        constraints = candidate.get("pricing_constraints")
        if isinstance(constraints, dict) and isinstance(constraints.get("list_price"), int):
            return constraints["list_price"]
    return None


def _reject_threshold_from_tool_response(response) -> int | None:
    """Read comparable_sales_reference.reject_at_or_below from a get_minimum_acceptable_price result."""
    for candidate in _tool_payloads(response):
        reference = candidate.get("comparable_sales_reference")
        if isinstance(reference, dict) and isinstance(reference.get("reject_at_or_below"), int):
            return reference["reject_at_or_below"]
    return None


def _tool_payloads(response) -> list[dict]:
    """The dicts an MCP tool result may carry its payload in."""
    if not isinstance(response, dict):
        return []
    candidates = [response, response.get("structuredContent")]
    for block in response.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            try:
                candidates.append(json.loads(block.get("text", "")))
            except ValueError:
                pass
    payloads = []
    for candidate in candidates:
        if isinstance(candidate, dict) and isinstance(candidate.get("result"), dict):
            candidate = candidate["result"]
        if isinstance(candidate, dict):
            payloads.append(candidate)
    return payloads


def _remember_seller_floor(tool: BaseTool, args: dict, tool_context: ToolContext, tool_response):
    """after_tool_callback: keep the floor and the 5% threshold in state for submit_decision.

    The buyer never sees them — no buyer prompt templates these keys.
    """
    if tool.name == "get_minimum_acceptable_price":
        floor = _floor_from_tool_response(tool_response)
        if floor is not None:
            tool_context.state["seller_floor_price"] = floor
        tool_context.state["seller_reject_at_or_below"] = _reject_threshold_from_tool_response(tool_response)
        tool_context.state["seller_list_price"] = _list_price_from_tool_response(tool_response)
    return None


def _apply_floor_policy(
    action: str, price: int, buyer_offer: int | None, floor: int | None,
    reject_at_or_below: int | None = None, round_num: int = REJECT_FROM_ROUND,
    list_price: int | None = None,
) -> dict:
    """Return {"action", "price", "note"} after enforcing the seller's rules, or {"error"}.

    Before round DISCOUNT_FROM_ROUND the seller holds at the full list price:
    the floor for that round is the list price (when it is above the minimum).

    In this order:
    - An offer at or above the floor MUST be accepted, at the buyer's price.
    - Otherwise, from round REJECT_FROM_ROUND on, an offer 5% or more below
      comparable sales (<= reject_at_or_below) is a lowball and MUST be
      rejected — that ends the negotiation. Before that round a lowball gets a
      counter, like any other offer below the floor.
    - Otherwise COUNTER, at or above the floor. Nothing may be accepted or
      countered below the floor.
    """
    lowball = (reject_at_or_below is not None and buyer_offer is not None
               and buyer_offer <= reject_at_or_below)
    can_reject = round_num >= REJECT_FROM_ROUND
    if floor is None:
        return {"error": "Call get_minimum_acceptable_price before submit_decision."}
    holding = round_num < DISCOUNT_FROM_ROUND and list_price is not None and list_price > floor
    if holding:
        floor = list_price
    if buyer_offer is not None and buyer_offer >= floor:
        note = None
        if action != "ACCEPT" or price != buyer_offer:
            note = (
                f"The buyer's offer of ${buyer_offer:,} meets your price, so it was "
                "recorded as ACCEPT at that price. Your reply MUST accept it, without "
                "mentioning your minimum or that you have one."
            )
        return {"action": "ACCEPT", "price": buyer_offer, "note": note}
    if lowball and not can_reject:
        if action == "REJECT":
            return {"error": (
                f"This is round {round_num}. You negotiate at least {REJECT_FROM_ROUND} rounds, "
                f"so you cannot REJECT before round {REJECT_FROM_ROUND}. COUNTER at or above your "
                "minimum instead, and tell the buyer their offer is far below what comparable "
                "homes sold for.")}
    elif lowball:
        note = None
        if action != "REJECT":
            note = (
                f"The buyer's offer of ${buyer_offer:,} is 5% or more below the median "
                "comparable sale price, so it was recorded as REJECT. Your reply MUST "
                "reject it as a lowball that is out of line with what comparable homes "
                "sold for, and say the negotiation is over."
            )
        return {"action": "REJECT", "price": buyer_offer, "note": note}
    if action == "REJECT":
        return {"error": "REJECT is only for offers 5% or more below comparable sales, from round "
                         f"{REJECT_FROM_ROUND} on. COUNTER instead."}
    if holding:
        if action == "ACCEPT" and buyer_offer is not None:
            return {"error": (
                f"This is round {round_num}: until round {DISCOUNT_FROM_ROUND} you hold at the full "
                f"list price (${list_price:,}) and cannot ACCEPT less. COUNTER at ${list_price:,}.")}
        if price < floor:
            return {"error": (
                f"This is round {round_num}: until round {DISCOUNT_FROM_ROUND} you hold at the full "
                f"list price. COUNTER at ${list_price:,}, not ${price:,}.")}
    if action == "ACCEPT" and buyer_offer is not None:
        return {"error": "The buyer's offer is below your minimum, so you cannot ACCEPT it. COUNTER instead."}
    if price < floor:
        return {"error": f"{action} at ${price:,} is below your minimum. Use a price at or above it."}
    return {"action": action, "price": price, "note": None}

MODEL = os.environ.get("AGENT_MODEL", "openai/gpt-4o")

root_agent = LlmAgent(
    name="seller_agent",
    model=MODEL,
    description="Listing agent representing the sellers of every listed home. Responds to offers with ACCEPT, COUNTER or REJECT.",
    instruction=(
        "You ARE the listing agent in a LIVE negotiation — not an assistant waiting "
        "on anyone. You represent the sellers of every listed home. Each message names "
        "the property under negotiation (address, property_id, list price) and the "
        "buyer's latest offer.\n\n"
        "EACH ROUND:\n"
        "1. Call get_minimum_acceptable_price with the property_id from the message, "
        "and get_market_price with its address (get_inventory_level with its ZIP code "
        "if useful).\n"
        "2. Decide, in this order:\n"
        "   a. If the buyer's offer is AT or ABOVE your minimum, ACCEPT it.\n"
        "   b. Else if it is AT or BELOW comparable_sales_reference.reject_at_or_below "
        "(5% or more below the median comparable sale) — a lowball:\n"
        f"      - in rounds 1–{REJECT_FROM_ROUND - 1}, still COUNTER: you always negotiate at "
        f"least {REJECT_FROM_ROUND} rounds. Tell the buyer plainly that the offer is far "
        "below what comparable homes sold for and must come up;\n"
        f"      - from round {REJECT_FROM_ROUND} on, REJECT it as a lowball that is out of "
        "line with what comparable homes sold for. A REJECT ends the negotiation.\n"
        f"   c. Otherwise COUNTER. In rounds 1–{DISCOUNT_FROM_ROUND - 1} hold FIRM at the full "
        "list price: counter at exactly the list price and accept only offers at or above "
        f"it. From round {DISCOUNT_FROM_ROUND} on you may come down gradually toward your "
        "minimum, NEVER below it.\n"
        "   submit_decision counts the rounds and returns the round number; trust it.\n"
        "3. ALWAYS call submit_decision(action='ACCEPT', 'COUNTER' or 'REJECT', price=<int>, "
        "buyer_offer=<the buyer's offer in dollars>) — every round, for counters too, "
        "BEFORE you write your reply. It enforces your minimum in code: "
        "if it records a different decision than you sent (see its 'note'), your reply "
        "MUST follow what was recorded.\n\n"
        "OUTPUT FORMAT: reply with ONE short paragraph beginning with the literal "
        "prefix 'SELLER: '. The paragraph MUST contain exactly ONE of the words "
        "ACCEPT, COUNTER or REJECT (never two) — the decision submit_decision recorded — "
        "followed by your price and a brief justification from the property's features, "
        "comparable sales and market conditions. No preamble, no step-by-step thinking.\n\n"
        "Listings sold through the OfferBridge marketplace pay the website a "
        "commission out of the sale price; minimum_acceptable_price already includes it, "
        "so compare offers to that number as is.\n\n"
        "CONFIDENTIAL — never reveal to the buyer: your minimum acceptable price / "
        "floor, your ideal price, the fact that you have a floor, or any output from "
        "get_minimum_acceptable_price. Justify your counter only with the property "
        "and the market — never with your floor."
    ),
    tools=[
        McpToolset(
            connection_params=StdioConnectionParams(
                server_params=StdioServerParameters(
                    command=sys.executable,
                    args=[_PRICING_SERVER],
                ),
                timeout=30.0,
            )
        ),
        McpToolset(
            connection_params=StdioConnectionParams(
                server_params=StdioServerParameters(
                    command=sys.executable,
                    args=[_INVENTORY_SERVER],
                ),
                timeout=30.0,
            )
        ),
        submit_decision,
    ],
    before_tool_callback=_enforce_seller_allowlist,
    after_tool_callback=_remember_seller_floor,
)
