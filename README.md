# OfferBridge — A2A Real Estate Negotiation
<img src="docs/images/offerbridge-negotiation.jpeg" alt="OfferBridge negotiation page" width="800">

Two AI agents negotiate the price of a house over the **A2A (Agent2Agent) protocol**:

- **buyer_agent** — makes offers for its client, never above the client's confidential budget.
- **seller_agent** — the listing agent for every house. It holds firm at the full list price in rounds 1–2, and from round 3 takes at most **1% off the list price** (its secret minimum, which it never reveals). It always **accepts** an offer that meets its price for that round. Otherwise, from round 3 on, it **rejects** a lowball, any offer 5% or more below the median comparable sale, and a rejection ends the negotiation. It always negotiates at least 3 rounds, so in rounds 1–2 even a lowball gets a counter. Anything in between gets a **counter**.
- **marketplace_agent** — the orchestrator for the **OfferBridge** website. It sits between the buyer and the seller, forwards each offer over A2A, enforces the 5-round limit, and earns a **1% commission, paid by the seller,** on every closed deal. It is plain code with no LLM, so it can never change an offer or a decision.
- **buyer web page** (`buyer_app/`, Streamlit) — the website. It shows 10 homes for sale in **Plainsboro, NJ** with **live data**. You pick one and make your own offers, which go to the marketplace agent, for up to 5 rounds.
- **CLI orchestrator** (`orchestrator/`) — the original classroom demo: a script that relays messages between the buyer agent and the seller agent for 742 Evergreen Terrace, Austin TX.

```
Web page (you)  ──A2A──►  marketplace_agent  ──A2A──►  seller_agent  ──MCP──►  pricing / inventory servers
                 offer      (orchestrator,       offer    ACCEPT / COUNTER / REJECT
                            1% commission)
```

The page never talks to the seller directly: every offer and every answer goes through the marketplace agent.

Each agent gets its market data from **MCP** tool servers, and both run on **Google ADK** with an OpenAI model (`openai/gpt-4o` by default).

**Live data, no API key.** When an MCP server starts, it loads the active Plainsboro listings and the last 12 months of Plainsboro sales from Realtor.com through [HomeHarvest](https://github.com/ZacharyHampton/HomeHarvest), an open-source library. The agents' comparable sales, sale-to-list ratio and months of supply for those houses are therefore real. Only the seller's floor is generated (92–95.5% of the asking price), because no public source knows it. If Realtor.com can't be reached, the servers fall back to clearly labeled simulated listings.

See [architecture.pdf](architecture.pdf) for diagrams of how the pieces connect and how one round flows.

---

## Project layout

```
a2a-negotiation-project/
├── agents/                      ← the folder you give to `adk web` / `adk run`
│   ├── marketplace_agent/
│   │   ├── __init__.py
│   │   ├── agent.py             ← the website's orchestrator: custom ADK agent, no LLM
│   │   └── agent.json           ← its A2A agent card (streaming: true)
│   ├── buyer_agent/
│   │   ├── __init__.py
│   │   ├── agent.py             ← the buyer LlmAgent (root_agent)
│   │   └── agent.json           ← its A2A agent card (streaming: false)
│   └── seller_agent/
│       ├── __init__.py
│       ├── agent.py             ← the seller LlmAgent + submit_decision tool
│       └── agent.json           ← its A2A agent card (streaming: true)
├── mcp_servers/
│   ├── listings.py              ← loads live Plainsboro listings + recent sales (HomeHarvest)
│   ├── pricing_server.py        ← list_homes_for_sale, get_market_price, calculate_discount
│   └── inventory_server.py      ← get_inventory_level, get_minimum_acceptable_price
├── buyer_app/
│   ├── app.py                   ← the buyer web page (Streamlit)
│   └── negotiation.py           ← MCP client (listings) + A2A negotiation loop
├── data/                        ← listings snapshot shared by all server processes (created at run time)
├── orchestrator/
│   └── a2a_13_orchestrated_negotiation.py   ← runs the negotiation over A2A
├── docs/architecture.html       ← source of architecture.pdf
├── architecture.pdf
├── requirements.txt
├── .env.example
└── README.md
```

You never start the MCP servers yourself: each agent launches the ones it needs as child processes (stdio) when it starts, and so does the web page. The first server to start fetches the listings and saves them to `data/listings_plainsboro_nj.json`. The others reuse that snapshot for 6 hours, so every process sees the same houses and the same seller floors.

---

## 1. Setup (once)

You need **Python 3.10 or newer** and an **OpenAI API key**.

Open a terminal in the project folder (`a2a-negotiation-project`).

**Windows (PowerShell)**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
notepad .env          # set OPENAI_API_KEY=sk-...
```

If PowerShell refuses to run `Activate.ps1`, run this once and try again:
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`

**macOS / Linux**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env             # set OPENAI_API_KEY=sk-...
```

ADK reads `.env` from the project folder automatically. To use a cheaper model, also set `AGENT_MODEL=openai/gpt-4o-mini` in `.env`.

**Check the install** (optional; no API calls):

```
python mcp_servers/pricing_server.py --check
python mcp_servers/inventory_server.py --check
```

Each should print `... OK  tools=[...]`.

> Run every command below from the project folder with the virtual environment activated.

---

## 2a. Buy a house in Plainsboro, NJ on the web page (two terminals)

**Terminal 1 — start both agents as A2A servers** (restart it if it was already running, so it loads the current agent code)

```
adk web --a2a agents/
```

Wait for `Uvicorn running on http://127.0.0.1:8000`.

**Terminal 2 — start the buyer web page**

```
streamlit run buyer_app/app.py
```

It opens <http://localhost:8501>. Then:

1. The sidebar shows whether the marketplace agent at `http://127.0.0.1:8000` is reachable.
2. The page lists the 10 newest homes for sale in Plainsboro with photos and live prices, plus market statistics (active listings, sales in the last 90 days, months of supply, median sale-to-list ratio). It gets them by calling the pricing MCP server's `list_homes_for_sale` tool.
3. Click a row to select a house. The page shows its comparable sales (from `get_market_price`), their median sold price, and the lowball line: from round 3 on, offers at or below 95% of that median are rejected unless they already meet the seller's minimum (in rounds 1–2 they get a counter).
4. Type your offer and, if you like, a message, then press **Send offer**. The page sends it to the marketplace agent as an A2A `DataPart`. The marketplace forwards it to the seller agent, which answers with **ACCEPT**, **COUNTER** or **REJECT**. You see the seller's reply (and the MCP tools it used) and the marketplace's note: the round and the seller's counter, or the commission on a deal. After a counter, press **Accept $…** to buy at the seller's price, make another offer (up to 5 in all), or press **Walk away**. To accept a counter, use the button: a price typed in the message box is not an offer.

The marketplace closes the negotiation when the seller accepts your offer, you accept the seller's counter, the seller rejects a lowball (from round 3 on, an offer below its minimum and 5% or more below the median comparable sale), or you walk away. If the seller counters your fifth offer, you can't make another offer, but its final counter stays open until you accept it or walk away. If your fifth offer gets no counter, the negotiation closes. On a deal it charges the seller 1% of the sale price, shows what the seller nets, and records the deal in `data/marketplace_deals.json`. **Start over** begins a new negotiation (a new A2A context) for the same house.

**The marketplace agent's protocol.** One A2A `contextId` is one negotiation, and the agent keeps the round count, status and the seller's `contextId` in its ADK session. Send a `DataPart` (or the same JSON as text):

```json
{"action": "offer", "property_id": "plainsboro-7406-tamarron-dr", "offer": 345000, "message": "optional"}
{"action": "accept_counter"}
{"action": "walk_away"}
```

`accept_counter` closes the deal at the seller's latest counter without another round: `submit_decision` records a counter only at or above the seller's minimum, so a counter is a firm offer.

It replies with a text summary and a `DataPart` holding the result: `status` (`open`, `deal`, `rejected`, `walked_away`, `final_counter`, `max_rounds`), the open `counter` price, `round`, the seller's `action`, `price` and `text`, and on a deal, a `deal` with `sale_price`, `commission` and `seller_net`. If the seller can't be reached, it returns an `error` and uses no round.

Every house is handled by the same seller agent, which is told the property in each message and looks up that house's floor and comparable-sales reference with `get_minimum_acceptable_price`. The floor is 99% of the list price (rounded up to $100): OfferBridge sellers take at most 1% off, and only from round 3. In rounds 1–2 the seller holds at the full list price. The 1% commission comes out of the sale price. Its `submit_decision` tool enforces the rules in code, in this order: an offer at or above the floor (the list price in rounds 1–2) is **accepted**; otherwise, from round 3 on, an offer 5% or more below the median comparable sale is **rejected** as a lowball; otherwise the seller **counters** at or above its floor (at the list price in rounds 1–2). The tool counts the rounds itself (one per A2A message in the negotiation's session), so the seller always negotiates at least 3 rounds. On 5 of today's 10 houses the lowball line is at or above the seller's minimum, so from round 3 any offer below the minimum is rejected. The buyer agent isn't used on the page; it still plays the buyer in the terminal demo (2b). **Refresh listings** in the sidebar fetches new data from Realtor.com right away.

---

## 2b. Run the original Austin negotiation in the terminal (two terminals)

**Terminal 1 — start both agents as A2A servers**

```
adk web --a2a agents/
```

Wait for `Uvicorn running on http://127.0.0.1:8000`. Leave it running.
This one server hosts all three agents:

| Agent | A2A endpoint | Agent card |
|---|---|---|
| marketplace_agent | `http://127.0.0.1:8000/a2a/marketplace_agent` | `…/a2a/marketplace_agent/.well-known/agent-card.json` |
| buyer_agent | `http://127.0.0.1:8000/a2a/buyer_agent` | `…/a2a/buyer_agent/.well-known/agent-card.json` |
| seller_agent | `http://127.0.0.1:8000/a2a/seller_agent` | `…/a2a/seller_agent/.well-known/agent-card.json` |

You can open the agent-card URLs in a browser to see what each agent advertises.

**Terminal 2 — run the orchestrator**

```
python orchestrator/a2a_13_orchestrated_negotiation.py
```

Options:

```
python orchestrator/a2a_13_orchestrated_negotiation.py --max-rounds 8
python orchestrator/a2a_13_orchestrated_negotiation.py --base-url http://127.0.0.1:8000
```

### What you will see

```
STEP 1: Agent Card Discovery
  Buyer  ... streaming=False → use message/send + tasks/get polling
  Seller ... streaming=True  → use message/stream

STEP 2: Multi-Round Negotiation via A2A
ROUND 1
  → Sending to BUYER ...         [buyer ⇠ poll] task ... completed after 7 polls
  ← BUYER: Our initial offer is $425,000 ...
  → Sending to SELLER ...        [seller ⇢ stream] calling get_market_price, get_inventory_level, get_minimum_acceptable_price
                                 [seller ⇢ stream] calling submit_decision
  ← SELLER: We COUNTER at $477,000 ...
ROUND 2 ...  buyer $438,000 → seller COUNTER $470,000
ROUND 3 ...  buyer $447,000 → seller ACCEPT
DEAL REACHED in round 3!  Seller recorded ACCEPT at $447,000 (from submit_decision).
```

LLM output varies, so the prices and the number of rounds change from run to run. The negotiation ends with one of:

| Outcome | When |
|---|---|
| `deal` | The seller's `submit_decision` tool recorded **ACCEPT** |
| `seller_rejected` | The seller recorded **REJECT**: from round 3 on, the offer was below the seller's minimum and 5% or more below comparable sales, a lowball (at or below $439,850 for the Austin house) |
| `buyer_walked_away` | The buyer's reply says it will **walk away** |
| `max_rounds` | No agreement after `--max-rounds` (default 5) |
| `buyer_task_failed` / `seller_task_failed` | An agent's task did not complete (for example, a bad API key) |

Stop the server with **Ctrl+C** in terminal 1.

---

## 3. Run the buyer or the seller on its own

Each agent works without the other. You play the other side by typing the messages.

### In the terminal (`adk run`)

```
adk run agents/buyer_agent
```

You are the seller. Try:

1. `Make your opening offer for 742 Evergreen Terrace. Use your pricing tools first.`
2. `SELLER: We COUNTER at $477,000 — the house has $75,000 in recent upgrades.`

```
adk run agents/seller_agent
```

You are the buyer. Try:

1. `BUYER: We offer $430,000 based on recent comparable sales.`  ← rounds 1–2: the seller counters at the list price
2. `BUYER: We can go to $440,000.`
3. `BUYER: We can go to $446,000.`  ← round 3, at or above the secret minimum, so the seller must accept

Type `exit` to quit.

### In the browser (`adk web`)

```
adk web agents/
```

Open <http://127.0.0.1:8000> and pick **buyer_agent** or **seller_agent** from the dropdown at the top left. The web UI also shows every tool call, its arguments and its result, and the session state. To chat with both agents at once, open the page in two tabs and pick a different agent in each.

---

## 4. How it works (short version)

- **A2A** — `adk web --a2a` publishes each agent's `agent.json` as an agent card and accepts JSON-RPC calls. The orchestrator reads each card and talks to each agent the way that card says it supports:
  - buyer (`streaming: false`) → `message/send` returns at once; the script **polls** `tasks/get` until the task is done.
  - seller (`streaming: true`) → `message/stream`; tool calls arrive **live** as events.
- **One task per message.** Each agent's reply is read from the task's **artifact**. The script reuses each agent's `contextId`, so each agent remembers its own conversation; the two agents never share one.
- **MCP tools** (stdio):
  - web page → `list_homes_for_sale`, `get_market_price` (pricing server)
  - marketplace → no MCP tools: it reads its own listings (`mcp_servers/listings.py`) and talks to the seller over A2A
  - buyer → `get_market_price`, `calculate_discount` (pricing server)
  - seller → the same two, plus `get_inventory_level` and `get_minimum_acceptable_price` (inventory server)
- **Information asymmetry.** A `before_tool_callback` allowlist blocks any tool an agent is not allowed to call. Only the seller can read its minimum price.
- **Rules enforced in code, not left to the LLM.** The seller must call `submit_decision(action, price, buyer_offer)`. That tool:
  - in rounds 1–2 holds at the full list price: it accepts only offers at or above list and counters at list;
  - always records **ACCEPT** when the buyer's offer is at or above the seller's minimum (from round 3; 99% of list on OfferBridge listings);
  - otherwise, from round 3 on, records **REJECT** when the offer is 5% or more below the median comparable sale (a lowball), which ends the negotiation. It counts the rounds itself, and refuses a REJECT in rounds 1–2;
  - refuses to accept, or to counter, below the minimum.
  The orchestrator reads the deal from that tool's result in the task history, not from the seller's prose.

The full picture, with diagrams, is in [architecture.pdf](architecture.pdf).

---

## 5. Troubleshooting

| Problem | Fix |
|---|---|
| `Can't reach the agent: ...` from the orchestrator | Terminal 1 is not running. Start `adk web --a2a agents/` first and wait for `Uvicorn running`. |
| `adk` is not recognized, or it exits without printing anything | Activate the venv. Or call ADK through Python instead: `python -m google.adk.cli web --a2a agents/` (same for `run`). |
| Task ends `failed` with `OpenAIException - Connection error`, or the logs show `CERTIFICATE_VERIFY_FAILED` | Antivirus or a corporate proxy is inspecting HTTPS. Make sure `truststore` is installed (`pip install truststore`; it is in `requirements.txt`). Both agents turn it on automatically, so Python uses the operating system's certificates. Restart terminal 1. |
| `AuthenticationError` / 401 | `OPENAI_API_KEY` in `.env` is missing or wrong. Restart terminal 1 after you fix it. |
| `[Errno 10048]` / address already in use | Something else is on port 8000. Stop it, or use `adk web --a2a --port 8010 agents/` and `python orchestrator/a2a_13_orchestrated_negotiation.py --base-url http://127.0.0.1:8010`. Note: the `url` in each `agent.json` says port 8000. The orchestrator connects to the agent URL from the card, so also change it in both `agent.json` files. |
| LiteLLM warnings about `model cost map` | Harmless; LiteLLM falls back to its built-in price list. |
| The web page says **Simulated listings** | Realtor.com couldn't be reached (offline, or the request was blocked). The reason is shown on the page. Press **Refresh listings** to try again. The servers retry on their own after 10 minutes. |
| The marketplace agent shows **not reachable** on the web page | Terminal 1 isn't running `adk web --a2a agents/`, or it uses another port. Change the A2A server URL in the sidebar to match. |
| The seller's counteroffers ignore the Plainsboro house | Terminal 1 was started before the agents were updated. Stop it with Ctrl+C and start it again. |
| Seller says `⚠ seller did not record a decision` | The LLM skipped `submit_decision` that round. It usually records one the next round; rerun if it keeps happening. |

---

## Regenerating architecture.pdf

`architecture.pdf` is printed from [docs/architecture.html](docs/architecture.html). After you edit the HTML, open it in Chrome or Edge, press **Ctrl+P** and choose **Save as PDF**. Or, on Windows:

```powershell
Start-Process -Wait "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" -ArgumentList @(
  "--headless", "--disable-gpu", "--no-pdf-header-footer",
  "--print-to-pdf=`"$PWD\architecture.pdf`"", "`"$PWD\docs\architecture.html`"")
```
