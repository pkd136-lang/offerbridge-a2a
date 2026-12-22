"""
Live listings for the MCP servers — homes for sale in Plainsboro, NJ
=====================================================================
Shared by pricing_server.py and inventory_server.py (and, through the
pricing server's list_homes_for_sale tool, by the buyer web page).

WHERE THE DATA COMES FROM (no API key needed)
  HomeHarvest (https://github.com/ZacharyHampton/HomeHarvest), an open-source
  library that reads public Realtor.com listing data:
    • active listings for sale in Plainsboro → the 10 newest are the houses
      the buyer can choose from
    • homes SOLD in Plainsboro in the last 12 months → real comparable sales,
      the sale-to-list ratio and months of inventory
  If HomeHarvest is missing or the site can't be reached (offline, blocked),
  a fixed set of SIMULATED listings is used instead. Every tool result says
  which one you got ("source": "realtor.com" | "simulated").

WHEN
  Each MCP server calls load_listings() as it starts. The snapshot is saved to
  data/listings_plainsboro_nj.json, so every server process (the buyer's, the
  seller's, the web page's) sees the same houses, prices and seller floors.
  A snapshot younger than TTL_HOURS is reused instead of fetching again.

Nothing in this module may print to stdout: in stdio mode, stdout IS the MCP
channel. Log to stderr.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median

try:  # Use the OS certificate store (antivirus / proxies that inspect HTTPS).
    import truststore

    truststore.inject_into_ssl()
except ImportError:
    pass

REPO_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = REPO_ROOT / "data"
LISTINGS_FILE = DATA_DIR / "listings_plainsboro_nj.json"

CITY, STATE, ZIP_CODE = "Plainsboro", "NJ", "08536"
LOCATION = f"{CITY}, {STATE}"
LISTING_COUNT = 10
SOLD_LOOKBACK_DAYS = 365
TTL_HOURS = 6                # reuse a live snapshot this long
FALLBACK_RETRY_MINUTES = 10  # after a failed fetch, retry this soon

_STYLE_TO_TYPE = {
    "SINGLE_FAMILY": "Single Family",
    "TOWNHOMES": "Townhouse",
    "CONDOS": "Condo",
    "CONDO_TOWNHOME": "Condo",
    "CONDO_TOWNHOME_ROWHOME_COOP": "Condo",
    "CONDOP": "Condo",
    "COOP": "Condo",
    "MULTI_FAMILY": "Multi Family",
    "DUPLEX_TRIPLEX": "Multi Family",
    "MOBILE": "Mobile",
    "FARM": "Farm",
    "LAND": "Land",
}


def _log(message: str) -> None:
    print(f"[listings] {message}", file=sys.stderr, flush=True)


# ─── Small helpers ────────────────────────────────────────────────────────────

def normalize(text: str) -> str:
    """Lowercase and collapse punctuation/whitespace so address variants compare equal."""
    text = f" {text.lower()} "
    for long, short in ((" drive ", " dr "), (" road ", " rd "), (" court ", " ct "),
                        (" lane ", " ln "), (" street ", " st "), (" place ", " pl "),
                        (" avenue ", " ave "), (" circle ", " cir "), (" boulevard ", " blvd "),
                        (" apartment ", " apt "), (" unit ", " apt ")):
        text = text.replace(long, short)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def _slug(street: str) -> str:
    return "plainsboro-" + "-".join(normalize(street).split())


def _stable_fraction(key: str) -> float:
    """A repeatable number in [0, 1) derived from key — same on every run and process."""
    return int(hashlib.sha256(key.encode()).hexdigest()[:8], 16) / 0x1_0000_0000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clean(value):
    """pandas NA/NaN/Timestamp → plain JSON values."""
    if value is None:
        return None
    try:
        import pandas as pd

        if value is pd.NA or value is pd.NaT:
            return None
        if isinstance(value, pd.Timestamp):
            return value.date().isoformat()
    except ImportError:
        pass
    if isinstance(value, float) and math.isnan(value):
        return None
    if hasattr(value, "item"):  # numpy scalar
        value = value.item()
    return value


def _int(value) -> int | None:
    value = _clean(value)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _days_ago(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        return (date.today() - date.fromisoformat(str(iso)[:10])).days
    except ValueError:
        return None


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: dict) -> None:
    """Write atomically so another server process never reads half a file."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=DATA_DIR, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, path)
    except OSError:
        Path(tmp).unlink(missing_ok=True)
        raise


# ─── Source 1: Realtor.com via HomeHarvest (live, no key) ─────────────────────

def _row_to_home(row: dict) -> dict | None:
    """One HomeHarvest row → our flat record (shared by for-sale and sold rows)."""
    street = _clean(row.get("full_street_line"))
    if not street or _clean(row.get("city")) != CITY:
        return None
    ptype = _STYLE_TO_TYPE.get(str(_clean(row.get("style")) or ""), "Other")
    full_baths = _int(row.get("full_baths"))
    half_baths = _int(row.get("half_baths")) or 0
    sqft = _int(row.get("sqft"))
    return {
        "street": street,
        "address": f"{street}, {CITY}, {STATE} {_clean(row.get('zip_code')) or ZIP_CODE}",
        "zip_code": _clean(row.get("zip_code")) or ZIP_CODE,
        "property_type": ptype,
        "bedrooms": _int(row.get("beds")),
        "bathrooms": (full_baths + 0.5 * half_baths) if full_baths is not None else None,
        "sqft": sqft if sqft and sqft > 300 else None,
        "year_built": _int(row.get("year_built")),
        "list_price": _int(row.get("list_price")),
    }


def _fetch_realtor() -> tuple[list[dict], list[dict], int]:
    """Return (10 active listings, recent sales, total active listing count)."""
    from homeharvest import scrape_property  # imported here: optional dependency

    active_df = scrape_property(
        location=LOCATION, listing_type="for_sale", exclude_pending=True, limit=200
    )
    sold_df = scrape_property(
        location=LOCATION, listing_type="sold", past_days=SOLD_LOOKBACK_DAYS, limit=500
    )

    active: list[dict] = []
    seen: set[str] = set()
    for row in active_df.to_dict("records"):
        home = _row_to_home(row)
        if not home or not home["list_price"] or home["property_type"] in ("Land", "Farm"):
            continue
        pid = _slug(home["street"])
        if pid in seen:  # the same house is sometimes listed on two MLSs
            continue
        seen.add(pid)
        list_date = _clean(row.get("list_date"))
        home.update({
            "property_id": pid,
            "price_per_sqft": round(home["list_price"] / home["sqft"]) if home["sqft"] else None,
            "days_on_market": _int(row.get("days_on_mls")) or _days_ago(list_date),
            "listed_date": str(list_date)[:10] if list_date else None,
            "lot_sqft": _int(row.get("lot_sqft")),
            "hoa_monthly": _int(row.get("hoa_fee")),
            "estimated_value": _int(row.get("estimated_value")),
            "original_list_price": _int(row.get("original_list_price")),
            "mls_number": _clean(row.get("mls_id")),
            "listing_office": _clean(row.get("office_name")),
            "description": (_clean(row.get("text")) or "")[:600] or None,
            "photo_url": _clean(row.get("primary_photo")),
            "listing_url": _clean(row.get("property_url")),
        })
        active.append(home)

    sold: list[dict] = []
    for row in sold_df.to_dict("records"):
        home = _row_to_home(row)
        sold_price = _int(row.get("sold_price"))
        if not home or not sold_price:
            continue
        home.update({
            "sold_price": sold_price,
            "sold_date": str(_clean(row.get("last_sold_date")) or "")[:10] or None,
            "days_on_market": _int(row.get("days_on_mls")),
        })
        sold.append(home)

    total_active = len(active)
    # Newest listings first; prefer ones with square footage (needed for $/sqft comps).
    active.sort(key=lambda x: (x["sqft"] is None, x["days_on_market"] if x["days_on_market"] is not None else 9999))
    return active[:LISTING_COUNT], sold, total_active


# ─── Source 2: simulated (offline fallback) ───────────────────────────────────
# Plausible Plainsboro housing stock. NOT real listings.

_SIMULATED = [
    # street,                 type,            bd, ba,  sqft, built, list,      dom, hoa
    ("204 Hunters Glen Dr",   "Condo",          2, 2.0, 1_180, 1986,   389_000,  12,  365),
    ("1107 Deer Creek Dr",    "Condo",          1, 1.0,   812, 1985,   299_000,  27,  310),
    ("88 Quail Ridge Dr",     "Condo",          2, 2.0, 1_096, 1984,   365_000,  19,  340),
    ("3 Pheasant Hollow Dr",  "Condo",          2, 1.5, 1_150, 1979,   352_000,  41,  395),
    ("42 Ravens Crest Dr W",  "Townhouse",      3, 2.5, 1_740, 1988,   585_000,   9,  285),
    ("17 Fox Run Dr",         "Townhouse",      2, 2.5, 1_560, 1983,   529_000,  22,  270),
    ("6 Hampshire Dr",        "Townhouse",      3, 2.5, 1_890, 1995,   629_000,  33,  255),
    ("12 Tamarron Dr",        "Single Family",  4, 2.5, 2_640, 1997,   979_000,  15,  None),
    ("25 Wyndham Pl",         "Single Family",  4, 3.5, 3_210, 2003, 1_195_000,  28,  None),
    ("9 Dey Farm Dr",         "Single Family",  5, 4.5, 3_880, 2006, 1_349_000,  52,  None),
]


def _simulated() -> tuple[list[dict], list[dict], int]:
    today = date.today()
    active, sold = [], []
    for street, ptype, bd, ba, sqft, built, price, dom, hoa in _SIMULATED:
        active.append({
            "property_id": _slug(street),
            "street": street,
            "address": f"{street}, {CITY}, {STATE} {ZIP_CODE}",
            "zip_code": ZIP_CODE,
            "property_type": ptype,
            "bedrooms": bd,
            "bathrooms": ba,
            "sqft": sqft,
            "year_built": built,
            "list_price": price,
            "price_per_sqft": round(price / sqft),
            "days_on_market": dom,
            "listed_date": (today - timedelta(days=dom)).isoformat(),
            "lot_sqft": None,
            "hoa_monthly": hoa,
            "estimated_value": None,
            "original_list_price": None,
            "mls_number": None,
            "listing_office": "Simulated listing",
            "description": None,
            "photo_url": None,
            "listing_url": None,
        })
        # Two simulated sales per house: similar homes, sold at 97–101% of list.
        for i, factor in enumerate((0.97, 1.01)):
            sold_list = int(round(price * (0.96 + 0.04 * i), -3))
            sold.append({
                "street": f"Comparable {chr(65 + i)} near {street}",
                "address": f"Comparable {chr(65 + i)} near {street}, {CITY}, {STATE} {ZIP_CODE}",
                "zip_code": ZIP_CODE,
                "property_type": ptype,
                "bedrooms": bd,
                "bathrooms": ba,
                "sqft": sqft + (60 if i else -60),
                "year_built": built,
                "list_price": sold_list,
                "sold_price": int(round(sold_list * factor, -3)),
                "sold_date": (today - timedelta(days=30 + 45 * i)).isoformat(),
                "days_on_market": 14 + 10 * i,
            })
    return active, sold, len(active)


# ─── Public API ───────────────────────────────────────────────────────────────

def _is_fresh(snapshot: dict) -> bool:
    try:
        age = _now() - datetime.fromisoformat(snapshot["fetched_at"])
    except (KeyError, TypeError, ValueError):
        return False
    if snapshot.get("source") == "simulated":
        return age < timedelta(minutes=FALLBACK_RETRY_MINUTES)
    return age < timedelta(hours=TTL_HOURS)


def load_listings(refresh: bool = False) -> dict:
    """Return the snapshot: {"source", "fetched_at", ..., "listings": [10], "recent_sales": [...]}.

    Reuses data/listings_plainsboro_nj.json while it is fresh; otherwise fetches
    from Realtor.com (HomeHarvest) and saves it, or falls back to simulated data.
    """
    if not refresh:
        cached = _read_json(LISTINGS_FILE)
        if cached and cached.get("listings") and _is_fresh(cached):
            return cached

    source, reason = "realtor.com", None
    try:
        active, sold, total_active = _fetch_realtor()
        if not active:
            reason = "Realtor.com returned no active Plainsboro listings"
    except ImportError:
        reason = "homeharvest is not installed (pip install homeharvest)"
    except Exception as e:  # network errors, blocked requests, schema changes
        reason = f"Realtor.com fetch failed: {type(e).__name__}: {e}"
    if reason:
        cached = _read_json(LISTINGS_FILE)
        if cached and cached.get("source") == "realtor.com" and cached.get("listings"):
            _log(f"{reason} — reusing the last live snapshot from {cached['fetched_at']}")
            return cached
        _log(f"{reason} — using simulated listings")
        source = "simulated"
        active, sold, total_active = _simulated()

    snapshot = {
        "source": source,
        "fallback_reason": reason,
        "fetched_at": _now().isoformat(timespec="seconds"),
        "city": CITY,
        "state": STATE,
        "zip_code": ZIP_CODE,
        "active_listing_count": total_active,
        "listings": active,
        "recent_sales": sold,
    }
    try:
        _write_json(LISTINGS_FILE, snapshot)
    except OSError as e:
        _log(f"could not save {LISTINGS_FILE.name}: {e}")
    _log(f"{len(active)} listings and {len(sold)} recent sales loaded from {source}")
    return snapshot


def find_listing(query: str) -> dict | None:
    """Find a listing by property_id, full address, or street address ("42 Edgemere Ave")."""
    q = normalize(query or "")
    if not q:
        return None
    for listing in load_listings()["listings"]:
        pid = normalize(listing["property_id"])
        address = normalize(listing["address"])
        street = normalize(listing["street"])
        if q in (pid, address, street):
            return listing
        # Require street number + name so a bare "12" doesn't match.
        if len(q.split()) >= 2 and (address.startswith(q) or q.startswith(street)):
            return listing
    return None


def _bed_bath(beds, baths) -> str:
    return f"{beds if beds is not None else '?'}/{baths if baths is not None else '?'}"


def comparable_sales(listing: dict, count: int = 5) -> list[dict]:
    """Recent Plainsboro SALES most like this house: same type, similar beds and size, recent."""
    sales = [s for s in load_listings().get("recent_sales", []) if s.get("sqft")]
    sqft = listing.get("sqft") or 0
    beds = listing.get("bedrooms") or 0

    def distance(s: dict) -> float:
        score = 0.0 if s["property_type"] == listing["property_type"] else 3.0
        sale_beds = s.get("bedrooms")
        score += 1.0 if sale_beds is None else abs(sale_beds - beds) * 1.5
        score += abs(s["sqft"] - sqft) / max(sqft, 1) * 4 if sqft else 0
        score += (_days_ago(s.get("sold_date")) or 365) / 365
        return score

    # Prefer truly similar homes: same type and within ±30% of the size. Widen
    # step by step only when fewer than 3 sales qualify.
    pool = sales
    if sqft:
        for tolerance, same_type in ((0.30, True), (0.50, True), (0.50, False)):
            pool = [s for s in sales
                    if abs(s["sqft"] - sqft) <= sqft * tolerance
                    and (not same_type or s["property_type"] == listing["property_type"])]
            if len(pool) >= 3:
                break
        else:
            pool = sales
    pool.sort(key=distance)
    sales = pool
    return [
        {
            "address": s["address"],
            "price": s["sold_price"],
            "sqft": s["sqft"],
            "price_per_sqft": round(s["sold_price"] / s["sqft"]),
            "days_ago": _days_ago(s.get("sold_date")),
            "bed_bath": _bed_bath(s.get("bedrooms"), s.get("bathrooms")),
            "type": s["property_type"],
            "list_price": s.get("list_price"),
            "sale_to_list_pct": round(s["sold_price"] / s["list_price"] * 100, 1) if s.get("list_price") else None,
        }
        for s in sales[:count]
    ]


REJECT_BELOW_COMPS_PCT = 5  # seller rejects offers at least this far below comparable sales
REJECT_FROM_ROUND = 3  # ...but only from this round on: it always negotiates at least 3 rounds
MARKETPLACE_COMMISSION_PCT = 1.0  # the website's fee on a closed deal, paid by the seller
MAX_SELLER_DISCOUNT_PCT = 1.0  # sellers take at most this much off the list price (from round 3)


def comparable_sales_reference(listing: dict) -> dict | None:
    """The comparable-sales price the seller's lowball rule is measured against.

    Median sold price of the comparable sales. An offer at or below
    reject_at_or_below (5% or more under what similar homes sold for) is a
    lowball: the seller rejects it and the negotiation ends — unless the offer
    already meets the seller's minimum, which is always accepted.
    """
    comps = comparable_sales(listing)
    if not comps:
        return None
    reference = int(median(c["price"] for c in comps))
    return {
        "median_comparable_sale_price": reference,
        "reject_at_or_below": int(reference * (1 - REJECT_BELOW_COMPS_PCT / 100)),
        "rule": (
            f"Offers {REJECT_BELOW_COMPS_PCT}% or more below the median comparable sale "
            f"price are lowballs. From round {REJECT_FROM_ROUND} on they are rejected, "
            f"ending the negotiation; in rounds 1–{REJECT_FROM_ROUND - 1} the seller counters "
            "them. An offer that meets the seller's minimum is always accepted."
        ),
        "comparables_used": len(comps),
    }


def valuation(listing: dict) -> dict:
    """Estimated value plus the comparable sales it rests on."""
    comps = comparable_sales(listing)
    comp_estimate = None
    if comps and listing.get("sqft"):
        ppsf = median(c["price_per_sqft"] for c in comps)
        comp_estimate = int(round(ppsf * listing["sqft"], -3))
    elif comps:
        comp_estimate = int(median(c["price"] for c in comps))

    if listing.get("estimated_value"):
        estimate, method = listing["estimated_value"], "Realtor.com estimated value"
    elif comp_estimate:
        estimate, method = comp_estimate, "median $/sqft of comparable recent sales"
    else:
        estimate, method = listing["list_price"], "asking price (no comparable sales found)"
    return {
        "estimated_value": estimate,
        "estimate_method": method,
        "comp_based_estimate": comp_estimate,
        "comparables": comps,
    }


def market_stats() -> dict:
    """Plainsboro market statistics computed from the live snapshot."""
    snapshot = load_listings()
    active = snapshot["listings"]
    sales = snapshot.get("recent_sales", [])
    recent = [s for s in sales if (_days_ago(s.get("sold_date")) or 9999) <= 90]
    ratios = [s["sold_price"] / s["list_price"] for s in sales if s.get("list_price")]
    sold_doms = [s["days_on_market"] for s in sales if s.get("days_on_market") is not None]
    active_doms = [x["days_on_market"] for x in active if x.get("days_on_market") is not None]
    monthly_sales = len(recent) / 3 if recent else len(sales) / 12 if sales else 0
    total_active = snapshot.get("active_listing_count") or len(active)
    months_supply = round(total_active / monthly_sales, 1) if monthly_sales else None
    condition = (
        "balanced" if months_supply is None else
        "hot" if months_supply < 3 else
        "cold" if months_supply > 6 else
        "balanced"
    )
    return {
        "condition": condition,
        "inventory_months": months_supply,
        "active_listings": total_active,
        "sales_last_90_days": len(recent),
        "sales_last_12_months": len(sales),
        "median_days_on_market": int(median(sold_doms)) if sold_doms else (
            int(median(active_doms)) if active_doms else None),
        "avg_days_on_market_active": round(sum(active_doms) / len(active_doms)) if active_doms else None,
        "list_to_sale_ratio": round(median(ratios), 3) if ratios else None,
        "median_sold_price": int(median(s["sold_price"] for s in sales)) if sales else None,
        "yoy_appreciation_pct": None,  # not computable from one year of sales
    }


def seller_constraints(listing: dict) -> dict:
    """The seller's confidential floor for a listing.

    OfferBridge sellers take at most MAX_SELLER_DISCOUNT_PCT (1%) off the list
    price, so the lowest offer they accept (minimum_acceptable_price, the
    number submit_decision enforces) is 99% of the list price. They give that
    discount only from round 3: in rounds 1–2 the seller agent holds at the
    full list price (enforced in its submit_decision tool). The marketplace
    commission comes out of the sale price, so the seller nets 99% of that.
    """
    list_price = listing["list_price"]
    keep = 1 - MARKETPLACE_COMMISSION_PCT / 100
    # rounded UP to $100, so the discount never exceeds MAX_SELLER_DISCOUNT_PCT
    min_offer = int(math.ceil(list_price * (1 - MAX_SELLER_DISCOUNT_PCT / 100) / 100) * 100)
    reference = comparable_sales_reference(listing)
    net_floor = int(min_offer * keep)
    ideal = list_price
    dom = listing.get("days_on_market") or 0
    motivation = "high" if dom >= 60 else "moderate" if dom >= 21 else "low"
    commission_at_min = min_offer - net_floor
    return {
        "property_id": listing["property_id"],
        "display_address": listing["address"],
        "list_price": list_price,
        "minimum_acceptable_price": min_offer,
        "minimum_net_proceeds": net_floor,
        "marketplace_commission_pct": MARKETPLACE_COMMISSION_PCT,
        "ideal_price": ideal,
        "seller_motivation_level": motivation,
        "must_close_by": None,
        "seller_situation": (
            f"On the market {dom} days. Seller is relocating and wants a clean "
            "close within 60 days."
        ),
        "price_floor_reasoning": (
            f"The seller will take at most {MAX_SELLER_DISCOUNT_PCT:g}% off the list price, "
            f"so the lowest acceptable offer is ${min_offer:,} — and only from round 3; "
            "in rounds 1–2 the seller holds at the full list price. The listing is on the "
            f"OfferBridge marketplace, which takes {MARKETPLACE_COMMISSION_PCT:g}% of the "
            f"sale price from the seller at closing (${commission_at_min:,} at the minimum), "
            f"so the seller nets at least ${net_floor:,}."
        ),
        "concessions_willing_to_make": [
            "Flexible closing date (30–60 days)",
            "Include all appliances",
            f"Up to ${int(list_price * 0.005):,} toward the buyer's closing costs",
        ],
        "dealbreakers": [f"Cannot accept an offer below ${min_offer:,}"],
        "comparable_sales_reference": reference,
    }
