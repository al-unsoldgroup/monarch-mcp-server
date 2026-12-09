"""Credit card rewards profiles and spend optimization.

Card terms live in each credit card account's Monarch notes, on one line that
starts with ``TERMS:`` followed by a JSON object. Keeping them in Monarch means
a card added there shows up here automatically (flagged until it has terms),
and the terms are edited where the card lives rather than in code.

TERMS schema (all keys optional except ``earn``)::

    TERMS: {"pv": 1.0, "fx": 2.5, "foreign_earn": 1.0, "extra_cost": 0.0,
            "earn": {"dining": 3, "grocery": 2, "travel": 3, "marriott": 5,
                     "gas": 3, "entertainment": 2, "other": 2}}

``earn`` is points (or cash-back percent) per dollar in each bucket; missing
buckets fall back to ``other``. ``pv`` is the value of one point in cents, so
a 2% cash-back card is ``earn.other = 2`` with ``pv = 1``. ``fx`` is the
foreign transaction fee in percent. ``foreign_earn`` scales earn on foreign
currency purchases (0 for a card that pays nothing abroad). ``extra_cost`` is
a percent cost on every purchase, e.g. converting CAD to pay a USD card.
"""

import json
import logging
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional

from monarch_mcp_server.app import mcp
from monarch_mcp_server.client import get_monarch_client
from monarch_mcp_server.helpers import json_error, json_success
from monarch_mcp_server.tools.accounts import fetch_account_notes

logger = logging.getLogger(__name__)

BUCKETS = ("dining", "grocery", "travel", "marriott", "gas", "entertainment", "other")

CATEGORY_BUCKETS = {
    "restaurants & bars": "dining",
    "coffee shops": "dining",
    "alcohol & bars": "dining",
    "business travel & meals": "dining",
    "groceries": "grocery",
    "air travel": "travel",
    "travel & vacation": "travel",
    "taxi & ride shares": "travel",
    "public transit": "travel",
    "parking & tolls": "travel",
    "travel visas": "travel",
    "hotel": "travel",
    "gas & fuel": "gas",
    "entertainment, concerts & recreation": "entertainment",
    "entertainment & recreation": "entertainment",
}

MARRIOTT = re.compile(
    r"marriott|bonvoy|westin|sheraton|edition|renaissance|courtyard|ritz|"
    r"st\.? regis|autograph|design hotels|le meridien|aloft|moxy|delta hotels|"
    r"fairfield|springhill|residence inn|w hotel|ac hotel|luxury collection|"
    r"four points|element|tribute portfolio|gaylord",
    re.I,
)

SKIP_CATEGORY = re.compile(r"transfer|credit card payment|payment", re.I)

CANADIAN_SUFFIX = re.compile(
    r"\b(ON|QC|BC|AB|MB|SK|NS|NB|NL|PE|YT|NT|NU|CANADA|CAN)\s*$", re.I
)

TERMS_LINE = re.compile(r"^\s*TERMS:\s*(\{.*\})\s*$", re.M)


def parse_terms(notes: Optional[str]) -> Optional[Dict[str, Any]]:
    """Return the TERMS object from account notes, or None if absent or bad."""
    if not notes:
        return None
    match = TERMS_LINE.search(notes)
    if not match:
        return None
    try:
        terms = json.loads(match.group(1))
    except json.JSONDecodeError:
        return None
    if not isinstance(terms, dict) or not isinstance(terms.get("earn"), dict):
        return None
    return terms


def bucket_for(category: Optional[str], merchant: str, statement: str) -> str:
    """Map a transaction to a reward bucket."""
    name = (category or "").strip().lower()
    bucket = CATEGORY_BUCKETS.get(name, "other")
    if bucket == "travel" and name == "hotel" and MARRIOTT.search(f"{merchant} {statement}"):
        return "marriott"
    if MARRIOTT.search(merchant or ""):
        return "marriott"
    return bucket


def return_pct(terms: Dict[str, Any], bucket: str, foreign: bool) -> float:
    """Net reward percent for one dollar on this card, after fees."""
    earn = terms.get("earn", {})
    rate = earn.get(bucket, earn.get("other", 0)) or 0
    value = float(rate) * float(terms.get("pv", 1.0))
    cost = float(terms.get("extra_cost", 0.0))
    if foreign:
        value *= float(terms.get("foreign_earn", 1.0))
        cost += float(terms.get("fx", 0.0))
    return value - cost


def blended_pct(terms, bucket, p_foreign: float) -> float:
    return p_foreign * return_pct(terms, bucket, True) + (1 - p_foreign) * return_pct(
        terms, bucket, False
    )


def foreign_probability(statement: str, default_share: float) -> float:
    """1.0 if the statement says foreign, 0.0 if Canadian, else the default."""
    if CANADIAN_SUFFIX.search(statement or ""):
        return 0.0
    return default_share


async def load_card_profiles(client) -> List[Dict[str, Any]]:
    accounts = (await client.get_accounts()).get("accounts", [])
    notes = await fetch_account_notes(client)
    profiles = []
    for acc in accounts:
        if ((acc.get("type") or {}).get("name") or "") != "credit":
            continue
        active = acc.get("isActive") if "isActive" in acc else not acc.get("deactivatedAt")
        if not active or acc.get("isHidden"):
            continue
        acc_id = str(acc.get("id"))
        terms = parse_terms(notes.get(acc_id))
        profiles.append(
            {
                "account_id": acc_id,
                "name": acc.get("displayName") or acc.get("name"),
                "institution": (acc.get("institution") or {}).get("name"),
                "balance": acc.get("currentBalance"),
                "terms": terms,
                "missing_terms": terms is None,
            }
        )
    return profiles


@mcp.tool()
async def get_card_rewards_profiles() -> str:
    """List active credit cards with the reward terms stored in their notes.

    Terms come from a ``TERMS: {json}`` line in each card's Monarch account
    notes (see the rewards module docstring for the schema). A card with no
    valid TERMS line is returned with ``missing_terms: true`` so a newly added
    card is visible immediately and can be given terms.
    """
    try:
        client = await get_monarch_client()
        profiles = await load_card_profiles(client)
        return json_success(
            {
                "cards": profiles,
                "missing_terms": [p["name"] for p in profiles if p["missing_terms"]],
                "buckets": list(BUCKETS),
            }
        )
    except Exception as e:
        return json_error("get_card_rewards_profiles", e)


@mcp.tool()
async def find_card_optimization_opportunities(
    start_date: str,
    end_date: str,
    foreign_share: float = 0.0,
    min_purchase: float = 250.0,
    top: int = 25,
) -> str:
    """Find spend that would have earned more on another card you hold.

    Compares every credit card purchase in the window against the best card
    with terms, net of FX fees and per-card costs.

    Args:
        start_date: YYYY-MM-DD.
        end_date: YYYY-MM-DD.
        foreign_share: Probability (0-1) that a purchase is in a foreign
            currency when its statement does not end in a Canadian province.
            Monarch does not record transaction currency, so this is a prior.
        min_purchase: Purchases at or above this amount are listed one by one.
        top: How many large purchases to return.

    Returns:
        ``summary`` (spend, earned, optimal, missed), ``by_category`` (spend,
        card mix, best card, missed value), ``large_purchases`` (single
        purchases with the most missed value), and ``missing_terms`` (cards
        whose spend could not be scored).
    """
    try:
        client = await get_monarch_client()
        profiles = await load_card_profiles(client)
        scored = {p["account_id"]: p for p in profiles if p["terms"]}
        if not scored:
            return json_success(
                {"error": "No card has a TERMS line in its notes yet.",
                 "missing_terms": [p["name"] for p in profiles]}
            )
        card_ids = [p["account_id"] for p in profiles]

        txns: List[Dict[str, Any]] = []
        offset = 0
        while True:
            page = await client.get_transactions(
                limit=500, offset=offset, start_date=start_date,
                end_date=end_date, account_ids=card_ids,
            )
            results = (page.get("allTransactions") or {}).get("results", [])
            txns.extend(results)
            if len(results) < 500:
                break
            offset += 500

        cat = defaultdict(lambda: {"spend": 0.0, "earned": 0.0, "optimal": 0.0,
                                   "cards": defaultdict(float), "best": defaultdict(float)})
        large, unscored = [], defaultdict(float)
        total = {"spend": 0.0, "earned": 0.0, "optimal": 0.0}

        for t in txns:
            amount = -(t.get("amount") or 0)
            category = (t.get("category") or {}).get("name") or "Uncategorized"
            if amount <= 0 or SKIP_CATEGORY.search(category):
                continue
            acc_id = str((t.get("account") or {}).get("id"))
            merchant = (t.get("merchant") or {}).get("name") or ""
            statement = t.get("plaidName") or t.get("originalName") or ""
            if acc_id not in scored:
                unscored[(t.get("account") or {}).get("displayName") or acc_id] += amount
                continue
            bucket = bucket_for(category, merchant, statement)
            p = foreign_probability(statement, foreign_share)
            actual = blended_pct(scored[acc_id]["terms"], bucket, p)
            best_id, best = max(
                ((cid, blended_pct(c["terms"], bucket, p)) for cid, c in scored.items()),
                key=lambda x: x[1],
            )
            earned, optimal = amount * actual / 100, amount * best / 100
            row = cat[category]
            row["spend"] += amount
            row["earned"] += earned
            row["optimal"] += optimal
            row["cards"][scored[acc_id]["name"]] += amount
            row["best"][scored[best_id]["name"]] += amount
            for k, v in (("spend", amount), ("earned", earned), ("optimal", optimal)):
                total[k] += v
            if amount >= min_purchase and optimal - earned > 0.005:
                large.append({
                    "date": t.get("date"), "amount": round(amount, 2),
                    "merchant": merchant or statement, "category": category,
                    "bucket": bucket, "used": scored[acc_id]["name"],
                    "best": scored[best_id]["name"],
                    "used_pct": round(actual, 2), "best_pct": round(best, 2),
                    "missed": round(optimal - earned, 2),
                })

        by_category = sorted(
            (
                {
                    "category": name,
                    "spend": round(r["spend"], 2),
                    "earned": round(r["earned"], 2),
                    "optimal": round(r["optimal"], 2),
                    "missed": round(r["optimal"] - r["earned"], 2),
                    "best_card": max(r["best"].items(), key=lambda x: x[1])[0],
                    "card_mix": {k: round(v, 2) for k, v in
                                 sorted(r["cards"].items(), key=lambda x: -x[1])},
                }
                for name, r in cat.items()
            ),
            key=lambda r: -r["missed"],
        )
        large.sort(key=lambda r: -r["missed"])
        return json_success({
            "window": {"start_date": start_date, "end_date": end_date,
                       "foreign_share": foreign_share},
            "summary": {k: round(v, 2) for k, v in total.items()}
            | {"missed": round(total["optimal"] - total["earned"], 2),
               "transactions": len(txns)},
            "by_category": by_category,
            "large_purchases": large[:top],
            "unscored_spend": {k: round(v, 2) for k, v in unscored.items()},
            "missing_terms": [p["name"] for p in profiles if p["missing_terms"]],
        })
    except Exception as e:
        return json_error("find_card_optimization_opportunities", e)
