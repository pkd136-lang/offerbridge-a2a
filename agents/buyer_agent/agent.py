"""
Buyer Agent — Idiomatic ADK
==============================
Declarative LlmAgent with McpToolset for pricing tools.
Demonstrates: LlmAgent, McpToolset (stdio), before_tool_callback (allowlist).

Run with:
    adk web agents/
    adk web --a2a agents/
"""

import os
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

_PRICING_SERVER = str(
    Path(__file__).resolve().parents[2] / "mcp_servers" / "pricing_server.py"
)

# Information asymmetry: buyer can only see market-facing pricing tools.
_BUYER_ALLOWED_TOOLS = {
    "get_market_price",
    "calculate_discount",
}


def _enforce_buyer_allowlist(
    tool: BaseTool, args: dict, tool_context: ToolContext
):
    """Block tools not on the buyer's allowlist."""
    if tool.name not in _BUYER_ALLOWED_TOOLS:
        return {"error": f"tool '{tool.name}' is not authorized for the buyer"}
    return None


MODEL = os.environ.get("AGENT_MODEL", "openai/gpt-4o")

root_agent = LlmAgent(
    name="buyer_agent",
    model=MODEL,
    description="Real estate buyer agent. Negotiates the purchase of any listed home using MCP pricing tools.",
    instruction=(
        "You ARE the buyer's agent in a LIVE negotiation — not an assistant waiting "
        "on anyone. The FIRST message of each negotiation names the property (address, "
        "property_id, list price) and your client's CONFIDENTIAL maximum budget. "
        "Remember them for every later round.\n\n"
        "EACH ROUND:\n"
        "1. Call get_market_price with the property's address to get its live comparable "
        "sales and market statistics (and calculate_discount if useful).\n"
        "2. Make exactly ONE offer, as a single dollar amount:\n"
        "   - Opening offer: 6–10% below the list price, justified by comparable sales "
        "(lower end of the fair-value range, never below 85% of list).\n"
        "   - Later rounds: raise your previous offer by 1.5–3% of the list price toward "
        "the seller's counter — NEVER above the maximum budget.\n"
        "   - If the seller's counter is above the budget and you are already offering "
        "the full budget, say that you WALK AWAY.\n\n"
        "OUTPUT FORMAT: reply with ONE short paragraph beginning with the literal "
        "prefix 'BUYER: ', stating your offer amount (e.g. $512,000) with a brief "
        "justification citing a comparable sale or market statistic. Mention only ONE "
        "dollar amount as your offer. No preamble, no step-by-step thinking.\n\n"
        "CONFIDENTIAL — never reveal to the seller: the maximum budget, your target, or "
        "your walk-away threshold. Do NOT signal you are at your ceiling (avoid 'the "
        "maximum I can accommodate', 'my highest/best/final offer'). Never guess or "
        "mention the seller's minimum price — you do NOT have that information."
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
        )
    ],
    before_tool_callback=_enforce_buyer_allowlist,
)
