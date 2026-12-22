"""
Buyer web page — the OfferBridge website
==============================================
Run (with the agents already running: adk web --a2a agents/):
    streamlit run buyer_app/app.py

1. Loads 10 live listings from the pricing MCP server (list_homes_for_sale).
2. You pick one; the page shows its comparable sales (get_market_price).
3. You make every offer yourself. Each goes over A2A to the website's
   marketplace agent (the orchestrator) at http://127.0.0.1:8000, which
   forwards it to the seller agent and reports back:

       this page ──A2A──► marketplace_agent ──A2A──► seller_agent

   The seller ACCEPTs an offer that meets its private minimum, REJECTs a
   lowball (5% or more below the median comparable sale) from round 3 on,
   and otherwise
   COUNTERs. The marketplace enforces 5 rounds and, on a deal, charges the
   seller its 1% commission.
"""

import asyncio

import pandas as pd
import streamlit as st

import negotiation as neg

st.set_page_config(page_title="OfferBridge · Plainsboro homes", page_icon=":material/home:", layout="wide")

# property_id -> {"messages": [...], "context_id": str | None, "status": str, "detail": str | None}
st.session_state.setdefault("negotiations", {})


# ─── Data ─────────────────────────────────────────────────────────────────────

@st.cache_data(ttl="1h", show_spinner="Loading Plainsboro listings from the pricing MCP server…")
def load_listings() -> dict:
    return asyncio.run(neg.fetch_listings())


@st.cache_data(ttl="1h", show_spinner="Loading comparable sales from the pricing MCP server…")
def load_market_price(address: str) -> dict:
    return asyncio.run(neg.fetch_market_price(address))


@st.cache_data(ttl=15, show_spinner=False)
def marketplace_status(base_url: str) -> str | None:
    return neg.check_agent(base_url, neg.MARKETPLACE_AGENT)


def refresh_listings() -> None:
    with st.spinner("Fetching fresh listings…"):
        asyncio.run(neg.fetch_listings(refresh=True))
    load_listings.clear()
    load_market_price.clear()


def money(value) -> str:
    """Dollar text safe for Markdown ($ starts LaTeX in Streamlit Markdown)."""
    return f"\\${value:,.0f}" if value is not None else "—"


def md(text: str) -> str:
    return text.replace("$", "\\$")


# ─── Sidebar: where the marketplace agent lives ───────────────────────────────

with st.sidebar:
    st.header("Marketplace agent")
    base_url = st.text_input("A2A server", value=neg.DEFAULT_BASE_URL, key="base_url")
    agent_error = marketplace_status(base_url)
    if agent_error is None:
        st.badge("Marketplace agent: connected", icon=":material/check_circle:", color="green")
    else:
        st.badge("Marketplace agent: not reachable", icon=":material/error:", color="red")
        st.caption("Start the agents in another terminal: `adk web --a2a agents/`")
    st.caption("Your offers go to the marketplace agent, which forwards them to the "
               "listing agent and takes a 1% commission from the seller on a closed deal.")
    st.button("Check again", icon=":material/refresh:", on_click=marketplace_status.clear)

    st.header("Listings")
    st.button("Refresh listings", icon=":material/sync:", on_click=refresh_listings)


# ─── Header and market snapshot ───────────────────────────────────────────────

st.title("OfferBridge")
st.markdown("**AI-brokered home negotiations over A2A** · homes for sale in Plainsboro, NJ")
st.caption(
    "Pick a house and make your own offers. Our marketplace agent takes each one to the "
    "listing agent over A2A; prices and comparable sales are live from the MCP servers."
)

try:
    data = load_listings()
except Exception as e:  # MCP server failed to start or returned an error
    st.error(f"Could not load listings from the pricing MCP server: {e}", title="No listings")
    st.stop()

if data["source"] == "realtor.com":
    st.caption(
        f":material/cloud_done: Live data from Realtor.com (via HomeHarvest), fetched "
        f"{data['fetched_at'].replace('T', ' ').replace('+00:00', ' UTC')} · "
        f"{data['active_listings_in_city']} active listings in Plainsboro, newest 10 shown"
    )
else:
    st.warning(
        f"Live data unavailable ({data.get('fallback_reason')}). Showing simulated listings.",
        title="Simulated listings",
    )

market = data["market"]
with st.container(horizontal=True):
    st.metric("Active listings", market["active_listings"], border=True)
    st.metric("Sales, last 90 days", market["sales_last_90_days"], border=True)
    st.metric("Months of supply", market["inventory_months"] or "—", border=True,
              help="Active listings ÷ monthly sales. Under 3 favors sellers, over 6 favors buyers.")
    st.metric("Median sale-to-list", f"{market['list_to_sale_ratio'] * 100:.1f}%"
              if market["list_to_sale_ratio"] else "—", border=True)
    st.metric("Median sold price", f"${market['median_sold_price']:,}"
              if market["median_sold_price"] else "—", border=True)


# ─── Listings table (pick one) ────────────────────────────────────────────────

homes = data["listings"]
table = pd.DataFrame(
    {
        "Photo": [h.get("photo_url") for h in homes],
        "Address": [h["address"] for h in homes],
        "Type": [h.get("property_type") for h in homes],
        "Beds": [h.get("bedrooms") for h in homes],
        "Baths": [h.get("bathrooms") for h in homes],
        "Sq ft": [h.get("sqft") for h in homes],
        "List price": [h["list_price"] for h in homes],
        "Est. value": [h.get("estimated_value") for h in homes],
        "$/sq ft": [h.get("price_per_sqft") for h in homes],
        "Days listed": [h.get("days_on_market") for h in homes],
        "Listing": [h.get("listing_url") for h in homes],
    }
)

st.subheader("Homes for sale")
selection = st.dataframe(
    table,
    hide_index=True,
    on_select="rerun",
    selection_mode="single-row",
    key="listing_table",
    row_height=60,
    alt="Ten homes for sale in Plainsboro, NJ, with price, size and days on market",
    column_config={
        "Photo": st.column_config.ImageColumn("Photo", width="small"),
        "Address": st.column_config.TextColumn("Address", pinned=True),
        "Sq ft": st.column_config.NumberColumn("Sq ft", format="localized"),
        "List price": st.column_config.NumberColumn("List price", format="$%,d"),
        "Est. value": st.column_config.NumberColumn(
            "Est. value", format="$%,d", help="Realtor.com estimated value"),
        "$/sq ft": st.column_config.NumberColumn("$/sq ft", format="$%,d"),
        "Listing": st.column_config.LinkColumn("Listing", display_text="Open"),
    },
)

rows = selection.selection.rows
if not rows:
    st.info("Select a house in the table to make an offer on it.", icon=":material/touch_app:")
    st.stop()

home = homes[rows[0]]
pid = home["property_id"]
list_price = home["list_price"]


# ─── Selected home ────────────────────────────────────────────────────────────

st.subheader(home["address"])
with st.container(border=True):
    left, right = st.columns([1, 2], vertical_alignment="top")
    with left:
        if home.get("photo_url"):
            st.image(home["photo_url"], alt=f"Photo of {home['address']}")
        if home.get("listing_url"):
            st.link_button("View listing", home["listing_url"], icon=":material/open_in_new:")
    with right:
        with st.container(horizontal=True):
            st.metric("List price", f"${list_price:,}")
            st.metric("Estimated value", f"${home['estimated_value']:,}" if home.get("estimated_value") else "—")
            st.metric("Days listed", home.get("days_on_market") if home.get("days_on_market") is not None else "—")
        facts = [
            home.get("property_type"),
            f"{home['bedrooms']} bd" if home.get("bedrooms") is not None else None,
            f"{home['bathrooms']:g} ba" if home.get("bathrooms") is not None else None,
            f"{home['sqft']:,} sq ft" if home.get("sqft") else None,
            f"built {home['year_built']}" if home.get("year_built") else None,
            f"HOA {money(home['hoa_monthly'])}/mo" if home.get("hoa_monthly") else None,
        ]
        st.markdown(" · ".join(f for f in facts if f))
        if home.get("listing_office"):
            st.caption(f"Listed by {home['listing_office']} · MLS {home.get('mls_number') or '—'}")


# ─── Comparable sales (what the seller measures offers against) ───────────────

try:
    market_price = load_market_price(home["address"])
except Exception as e:
    market_price = {}
    st.warning(f"Could not load comparable sales: {e}", title="No comparable sales")
reference = neg.comps_reference(market_price)

st.subheader("Comparable sales")
comps = market_price.get("comparable_sales") or []
if comps:
    st.dataframe(
        pd.DataFrame(
            {
                "Address": [c["address"] for c in comps],
                "Sold price": [c["price"] for c in comps],
                "Sq ft": [c.get("sqft") for c in comps],
                "$/sq ft": [c.get("price_per_sqft") for c in comps],
                "Beds/baths": [c.get("bed_bath") for c in comps],
                "Sold (days ago)": [c.get("days_ago") for c in comps],
                "Sold vs list": [c.get("sale_to_list_pct") for c in comps],
            }
        ),
        hide_index=True,
        alt=f"Recent sales of homes similar to {home['address']}",
        column_config={
            "Sold price": st.column_config.NumberColumn(format="$%,d"),
            "Sq ft": st.column_config.NumberColumn(format="localized"),
            "$/sq ft": st.column_config.NumberColumn(format="$%,d"),
            "Sold vs list": st.column_config.NumberColumn(format="%.1f%%"),
        },
    )
if reference:
    st.caption(
        f"Median comparable sale: **{money(reference['median'])}**. An offer of "
        f"**{money(reference['reject_at_or_below'])}** or less ({neg.REJECT_BELOW_COMPS_PCT}% or more "
        f"below it) is a lowball. The seller always negotiates at least {neg.REJECT_FROM_ROUND} "
        f"rounds: in rounds 1–{neg.REJECT_FROM_ROUND - 1} it counters a lowball; from round "
        f"{neg.REJECT_FROM_ROUND} on it rejects it and the negotiation ends — unless the offer "
        "already meets the seller's private minimum, in which case it's accepted."
    )

# ─── Negotiation (through the marketplace agent) ──────────────────────────────

def new_state() -> dict:
    return {"messages": [], "context_id": None, "status": "open", "detail": None, "deal": None}


def restart(property_id: str) -> None:
    st.session_state.negotiations[property_id] = new_state()


def walk_away(property_id: str) -> None:
    """Tell the marketplace; it closes the negotiation (no commission)."""
    state = st.session_state.negotiations[property_id]
    if state["context_id"]:
        try:
            result = asyncio.run(neg.send_to_marketplace(
                {"action": "walk_away"}, state["context_id"], lambda e: None, base_url=base_url))
            state["messages"].append({"role": "marketplace", "round": result["round"],
                                      "text": result["summary"]})
        except Exception as e:  # marketplace unreachable: close it on the page anyway
            state["detail"] = f"{type(e).__name__}: {e}"
    state["status"] = "walked_away"


def accept_counter(property_id: str) -> None:
    """Accept the listing agent's latest counter: the marketplace closes the deal at that price."""
    state = st.session_state.negotiations[property_id]
    state["detail"] = None
    try:
        result = asyncio.run(neg.send_to_marketplace(
            {"action": "accept_counter"}, state["context_id"], lambda e: None, base_url=base_url))
    except Exception as e:  # marketplace unreachable
        state["detail"] = f"{type(e).__name__}: {e}"
        return
    if result.get("error") or result.get("status") != "deal":
        state["detail"] = result.get("error") or result.get("summary")
        return
    state["messages"] += [
        {"role": "buyer", "round": result["round"], "action": "ACCEPT_COUNTER",
         "price": result["offer"], "text": result["buyer_text"]},
        {"role": "marketplace", "round": result["round"], "text": result["summary"]},
    ]
    state["status"] = "deal"
    state["deal"] = result.get("deal")


def open_counter(state: dict) -> int | None:
    """The listing agent's latest counter, if it is still open (its latest decision)."""
    last_seller = next((m for m in reversed(state["messages"]) if m["role"] == "seller"), None)
    if last_seller and last_seller.get("action") == "COUNTER" and last_seller.get("price"):
        return last_seller["price"]
    return None


AVATARS = {"buyer": ":material/person:", "seller": ":material/real_estate_agent:",
           "marketplace": ":material/storefront:"}
NAMES = {"buyer": "You", "seller": "Listing agent (seller)", "marketplace": "OfferBridge marketplace"}


def render_message(msg: dict) -> None:
    role = msg["role"]
    with st.chat_message("user" if role == "buyer" else "assistant", avatar=AVATARS[role]):
        with st.container(horizontal=True, vertical_alignment="center"):
            st.markdown(f"**Round {msg['round']} · {NAMES[role]}**")
            action, price = msg.get("action"), msg.get("price")
            if action == "OFFER":
                st.badge(f"Offer {money(price)}", icon=":material/sell:", color="blue")
            elif action == "ACCEPT_COUNTER":
                st.badge(f"Accepted counter {money(price)}", icon=":material/handshake:", color="green")
            elif action == "COUNTER":
                st.badge(f"Counter {money(price)}", icon=":material/swap_horiz:", color="orange")
            elif action == "ACCEPT":
                st.badge(f"Accepted {money(price)}", icon=":material/check_circle:", color="green")
            elif action == "REJECT":
                st.badge(f"Rejected {money(price)}", icon=":material/block:", color="red")
            elif role == "seller":
                st.badge("No decision recorded", icon=":material/help:", color="gray")
        st.markdown(md(msg["text"]))
        if msg.get("tools"):
            st.caption("MCP tools used: " + ", ".join(msg["tools"]))


def render_outcome(state: dict) -> None:
    status = state["status"]
    deal = state.get("deal")
    if status == "deal" and deal:
        gap = (deal["sale_price"] - list_price) / list_price * 100
        vs_list = ("at the list price" if abs(gap) < 0.05
                   else f"{abs(gap):.1f}% {'above' if gap > 0 else 'below'} the list price")
        st.success(
            f"Sold to you for {money(deal['sale_price'])} in round {deal['rounds']} — {vs_list}. "
            f"The seller pays the marketplace {money(deal['commission'])} "
            f"({deal['commission_pct']:g}%) and nets {money(deal['seller_net'])}. "
            f"Deal ID {deal['deal_id']}.",
            title="Deal reached", icon=":material/celebration:",
        )
    elif status == "rejected":
        detail = (f" Your offer was at or below {money(reference['reject_at_or_below'])}, "
                  f"{neg.REJECT_BELOW_COMPS_PCT}% or more under the median comparable sale "
                  f"({money(reference['median'])})." if reference else "")
        st.error(f"The listing agent rejected your offer and the marketplace closed the "
                 f"negotiation.{detail}", title="Offer rejected", icon=":material/block:")
    elif status == "walked_away":
        st.info("You walked away from this house.", title="No deal", icon=":material/logout:")
    elif status == "max_rounds":
        st.info(f"No agreement after {neg.MAX_ROUNDS} rounds; the marketplace closed the "
                "negotiation.", title="No deal", icon=":material/hourglass_bottom:")
    if state.get("detail"):
        st.error(md(state["detail"]), title="The marketplace reported a problem")


state = st.session_state.negotiations.setdefault(pid, new_state())
offers = [m for m in state["messages"] if m["role"] == "buyer"]
round_num = len(offers) + 1

st.subheader("Negotiation")
for msg in state["messages"]:
    render_message(msg)
live = st.container()  # this round's messages appear here while the agents work

last_counter = open_counter(state)

if state["status"] == "final_counter":
    if state.get("detail"):
        st.error(md(state["detail"]), title="The marketplace reported a problem")
    st.info(f"You've used all {neg.MAX_ROUNDS} offers. The listing agent's final counter is "
            f"**{money(last_counter)}**: accept it to buy the house, or walk away.",
            title="Final counter", icon=":material/gavel:")
    with st.container(horizontal=True):
        st.button(f"Accept {money(last_counter)}", type="primary", icon=":material/handshake:",
                  on_click=accept_counter, args=(pid,),
                  disabled=agent_error is not None or not last_counter)
        st.button("Walk away", icon=":material/logout:", on_click=walk_away, args=(pid,))
elif state["status"] == "open":
    if state.get("detail"):
        st.error(md(state["detail"]), title="The marketplace reported a problem")
    if last_counter:
        with st.container(border=True):
            st.markdown(f"The listing agent countered at **{money(last_counter)}**. Accept it to "
                        "close the deal now, or make another offer below.")
            st.button(f"Accept {money(last_counter)}", type="primary", icon=":material/handshake:",
                      on_click=accept_counter, args=(pid,), disabled=agent_error is not None,
                      key=f"accept_{pid}_{round_num}")
    with st.form(f"offer_{pid}_{round_num}", border=True):
        st.markdown(f"**Round {round_num} of {neg.MAX_ROUNDS} — your offer**")
        offer = st.number_input(
            "Offer price",
            min_value=int(list_price * 0.5),
            max_value=int(list_price * 1.5),
            value=offers[-1]["price"] if offers else int(round(list_price * 0.93, -3)),
            step=1_000,
            format="%d",
            key=f"offer_amount_{pid}_{round_num}",
        )
        note = st.text_input(
            "Message to the seller (optional)",
            placeholder="e.g. We're pre-approved and can close in 30 days.",
            key=f"offer_note_{pid}_{round_num}",
        )
        submitted = st.form_submit_button(
            "Send offer", type="secondary" if last_counter else "primary", icon=":material/send:",
            disabled=agent_error is not None,
        )
    st.button("Walk away", icon=":material/logout:", on_click=walk_away, args=(pid,),
              disabled=not state["messages"])
    if agent_error is not None:
        st.caption("The marketplace agent isn't reachable — see the sidebar.")

    if submitted:
        state["detail"] = None
        with live:
            pending = {"role": "buyer", "round": round_num, "action": "OFFER", "price": int(offer),
                       "text": f"BUYER: We offer ${int(offer):,}." + (f" {note.strip()}" if note.strip() else "")}
            render_message(pending)
            progress = st.status(":shimmer[The marketplace is taking your offer to the listing agent]")

        def emit(event: dict) -> None:
            progress.update(label=f":shimmer[{md(event['text'])}]")
            progress.caption(md(event["text"]))

        request = {"action": "offer", "property_id": pid, "offer": int(offer), "message": note}
        try:
            result = asyncio.run(neg.send_to_marketplace(
                request, state["context_id"], emit, base_url=base_url))
        except Exception as e:  # marketplace unreachable, protocol errors
            result = {"error": f"{type(e).__name__}: {e}"}

        if result.get("error") or not result.get("seller"):
            state["detail"] = result.get("error") or result.get("summary")  # no round used
            if result.get("context_id"):
                state["context_id"] = result["context_id"]
        else:
            state["context_id"] = result["context_id"]
            seller = result["seller"]
            state["messages"] += [
                {"role": "buyer", "round": result["round"], "action": "OFFER",
                 "price": result["offer"], "text": result["buyer_text"]},
                {"role": "seller", "round": result["round"], "text": seller["text"],
                 "action": seller["action"], "price": seller["price"], "tools": seller["tools"]},
                {"role": "marketplace", "round": result["round"], "text": result["summary"]},
            ]
            state["status"] = result["status"]
            state["deal"] = result.get("deal")
        st.rerun()  # redraw from history with the next round's form
else:
    render_outcome(state)
    st.button("Start over", icon=":material/restart_alt:", on_click=restart, args=(pid,))
