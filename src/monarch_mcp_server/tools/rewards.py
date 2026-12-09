"""Credit card rewards profiles and spend optimization.

Card terms live in each credit card account's Monarch notes, on one line that
starts with ``TERMS:`` followed by a JSON object. Keeping them in Monarch means
a card added there shows up here automatically (flagged until it has terms),
and the terms are edited where the card lives rather than in code.

The full schema, with card metadata, points program, benefits (lounge passes,
free nights) and a keep/kill decision, is ``card_schema.CARD_PROFILE_SCHEMA``;
``get_card_profile_schema`` returns it and ``set_card_profile`` writes a
validated profile. The reward maths uses only these flat keys::

    TERMS: {"currency": "CAD", "pv": 1.0, "fx": 2.5, "foreign_earn": 1.0, "extra_cost": 0.0,
            "earn": {"dining": 3, "grocery": 2, "travel": 3, "marriott": 5,
                     "gas": 3, "entertainment": 2, "other": 2}}

``earn`` is points (or cash-back percent) per dollar in each bucket; missing
buckets fall back to ``other``. ``pv`` is the value of one point in cents, so
a 2% cash-back card is ``earn.other = 2`` with ``pv = 1``. ``fx`` is the
foreign transaction fee in percent. ``foreign_earn`` scales earn on foreign
currency purchases (0 for a card that pays nothing abroad). ``extra_cost`` is
a percent cost on every purchase, e.g. converting CAD to pay a USD card.
``currency`` is the card's billing currency (``USD`` for a US card), which
decides what counts as foreign for it.
"""

import json
import logging
import re
from collections import defaultdict
from typing import Any, Dict, List, Optional

from monarch_mcp_server.app import mcp
from monarch_mcp_server.client import get_monarch_client
from monarch_mcp_server.helpers import json_error, json_success
from monarch_mcp_server.card_schema import (
    CARD_PROFILE_SCHEMA,
    deep_merge,
    validate_profile,
)
from monarch_mcp_server.helpers import json_rejected, payload_errors
from monarch_mcp_server.tools.accounts import (
    UPDATE_ACCOUNT_NOTES_MUTATION,
    fetch_account_notes,
)

logger = logging.getLogger(__name__)

from monarch_mcp_server.card_schema import BUCKETS  # noqa: E402  (re-export)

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

CA_PROVINCE = re.compile(r"\b(ON|QC|BC|AB|MB|SK|NS|NB|NL|PE|YT|NT|NU|LQC)$")
US_STATE = re.compile(
    r"\b(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|"
    r"MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|"
    r"WY|DC)$"
)
FOREIGN_ISO2 = re.compile(
    r"\b(ES|GB|UK|JP|DE|BE|NL|FR|IT|PT|CH|SE|NO|DK|FI|IE|AT|CZ|PL|GR|TR|MA|MX|BR|AR|"
    r"CL|PE|CO|AU|NZ|SG|TH|KR|HK|AE|IS)$"
)
FOREIGN_ISO3 = re.compile(
    r"(ESP|FRA|DEU|GBR|ITA|PRT|NLD|BEL|CHE|AUT|SWE|NOR|DNK|JPN|MEX|BRA|ARG|CHL|PER|"
    r"COL|MAR|MOR|ISL)$"
)
CANADIAN_PLACE = re.compile(
    r"calgary|toronto|montreal|vancouver|quebec|ottawa|edmonton|wendake|tsuut|"
    r"winnipeg|halifax|victoria|banff|canmore|\bcanada\b",
    re.I,
)
FOREIGN_PLACE = re.compile(
    r"barcelona|madrid|valencia|sevilla|malaga|alicante|bilbao|girona|sitges|"
    r"palma|las palmas|tenerife|ibiza|reus|sabadell|badalona|arenys|catalun|"
    r"stockholm|brno|luxembourg|netherlands|amsterdam|schiphol|paris|london|"
    r"lisboa|lisbon|porto|berlin|munich|zurich|geneva|tokyo|osaka|kyoto|narita|"
    r"shibuya|sao paulo|rio de janeiro|buenos aires|santiago|lima|cusco|ushuaia|"
    r"mexico|cdmx|roma|rome|milan|dublin|copenhagen|oslo|helsinki|prague|vienna|"
    r"athens|istanbul|marrakech|dakhla|morocco|reykjavik",
    re.I,
)
# Language and legal-form cues for merchants in Spain/Catalonia, where Al lives.
FOREIGN_CUE = re.compile(
    r"\bs\.?l\.?u?\.?\b|\bs\.a\.?\b|supermercat|alimentaci|carnisseria|forn |"
    r"fruiteria|farmacia|ferreteria|panaderia|mercadona|consum\b|caprabo|"
    r"bonpreu|condis|el corte ingles|renfe|\btmb\b|bicing|suica|7-eleven japan",
    re.I,
)


def classify_currency(statement: str, card_currency: str = "CAD") -> Optional[str]:
    """Classify a purchase as ``home`` or ``foreign`` currency for this card.

    Monarch stores no transaction currency, so this reads the statement text:
    trailing country codes (Amex US, BMO), province and state codes, place
    names, and Spanish or Catalan merchant cues. Returns None when the text
    gives nothing away; callers then use a prior learned from the same card.
    """
    s = re.sub(r"\(apple pay\)", "", statement or "", flags=re.I).strip()
    upper = s.upper()
    last = upper.split()[-1] if upper.split() else ""
    if FOREIGN_ISO3.search(last) or FOREIGN_ISO2.search(upper):
        return "foreign"
    if card_currency == "USD":
        if US_STATE.search(upper):
            return "home"
        if CA_PROVINCE.search(upper) or CANADIAN_PLACE.search(s) or upper.endswith("COCA"):
            return "foreign"
    else:
        if CA_PROVINCE.search(upper) or CANADIAN_PLACE.search(s):
            return "home"
        if US_STATE.search(upper):
            return "foreign"
    if FOREIGN_PLACE.search(s) or FOREIGN_CUE.search(s):
        return "foreign"
    return None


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


def acceptance(terms: Dict[str, Any], p_elsewhere: float) -> float:
    """Chance the card is taken, given the share of purchase outside North America."""
    acc = terms.get("acceptance") or {}
    return (1 - p_elsewhere) * float(acc.get("north_america", 1.0)) + p_elsewhere * float(
        acc.get("elsewhere", 1.0))


def expected_pct(cards: Dict[str, Dict[str, Any]], card_id: str, bucket: str,
                 p_foreign: float, p_elsewhere: float) -> float:
    """Return of reaching for this card first, falling back where it is refused."""
    terms = cards[card_id]["terms"]
    acc = acceptance(terms, p_elsewhere)
    own = blended_pct(terms, bucket, p_foreign)
    if acc >= 1:
        return own
    fallback = max(
        (blended_pct(c["terms"], bucket, p_foreign) for c in cards.values()
         if acceptance(c["terms"], p_elsewhere) >= 1),
        default=0.0,
    )
    return acc * own + (1 - acc) * fallback


def blended_pct(terms, bucket, p_foreign: float) -> float:
    return p_foreign * return_pct(terms, bucket, True) + (1 - p_foreign) * return_pct(
        terms, bucket, False
    )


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
                "problems": validate_profile(terms) if terms else [],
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


def replace_terms_line(notes: Optional[str], profile: Dict[str, Any]) -> str:
    """Put ``profile`` on the notes' TERMS line, keeping every other line."""
    line = "TERMS: " + json.dumps(profile, separators=(",", ":"), ensure_ascii=False)
    body = re.sub(r"^[ \t]*TERMS:[^\n]*(\n|$)", "", notes or "", flags=re.M).rstrip()
    return f"{body}\n{line}" if body else line


@mcp.tool()
async def get_card_profile_schema() -> str:
    """Return the JSON Schema for a card profile (the notes' TERMS line).

    Use it to render or edit card metadata, earn rates, point value, fees,
    renewal, points program (member number, balance, redeem link), benefits
    (lounge passes, free nights, status) and the keep/kill decision.
    """
    return json_success({"schema": CARD_PROFILE_SCHEMA, "notes_line_prefix": "TERMS: "})


@mcp.tool()
async def set_card_profile(
    account_id: str,
    profile: Dict[str, Any],
    merge: bool = True,
    dry_run: bool = False,
) -> str:
    """Attach or update a card profile on a Monarch credit card account.

    Validates against ``get_card_profile_schema`` and writes the profile to
    the account notes' ``TERMS:`` line, leaving the rest of the notes alone.

    Args:
        account_id: Credit card account (see get_card_rewards_profiles).
        profile: Profile fields. With ``merge`` they are deep-merged into the
            existing profile (a null value deletes a key), e.g.
            ``{"benefits": {"lounge": {"remaining": 2}}}``.
        merge: False replaces the whole profile.
        dry_run: Return the validated result without writing.
    """
    try:
        if not isinstance(profile, dict):
            return json_rejected("set_card_profile", {"problems": ["profile must be an object"]})
        client = await get_monarch_client()
        notes = (await fetch_account_notes(client)).get(str(account_id))
        current = parse_terms(notes) or {}
        new = deep_merge(current, profile) if merge else dict(profile)
        new.setdefault("v", 1)
        problems = validate_profile(new)
        if problems:
            return json_rejected("set_card_profile", {"problems": problems})
        new_notes = replace_terms_line(notes, new)
        if dry_run:
            return json_success({"dry_run": True, "account_id": account_id,
                                 "profile": new, "notes": new_notes})
        result = await client.gql_call(
            operation="Common_UpdateAccountNotes",
            graphql_query=UPDATE_ACCOUNT_NOTES_MUTATION,
            variables={"input": {"id": account_id, "notes": new_notes}},
        )
        errors = payload_errors(result, "updateAccount")
        if errors:
            return json_rejected("set_card_profile", errors)
        return json_success({"updated": True, "account_id": account_id, "profile": new})
    except Exception as e:
        return json_error("set_card_profile", e)


@mcp.tool()
async def find_card_optimization_opportunities(
    start_date: str,
    end_date: str,
    foreign_share: Optional[float] = None,
    min_purchase: float = 250.0,
    top: int = 25,
) -> str:
    """Find spend that would have earned more on another card you hold.

    Compares every credit card purchase in the window against the best card
    with terms, net of FX fees and per-card costs.

    Args:
        start_date: YYYY-MM-DD.
        end_date: YYYY-MM-DD.
        foreign_share: Override for purchases whose currency cannot be read
            from the statement. By default each card's own classified mix is
            used (e.g. a card that is 90% foreign where known is assumed 90%
            foreign where unknown). Monarch stores no transaction currency.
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
                                   "foreign_spend": 0.0,
                                   "cards": defaultdict(float), "best": defaultdict(float)})
        large, unscored = [], defaultdict(float)
        total = {"spend": 0.0, "earned": 0.0, "optimal": 0.0}

        purchases = []
        for t in txns:
            amount = -(t.get("amount") or 0)
            category = (t.get("category") or {}).get("name") or "Uncategorized"
            if amount <= 0 or SKIP_CATEGORY.search(category):
                continue
            acc_id = str((t.get("account") or {}).get("id"))
            if acc_id not in scored:
                unscored[(t.get("account") or {}).get("displayName") or acc_id] += amount
                continue
            merchant = (t.get("merchant") or {}).get("name") or ""
            statement = t.get("plaidName") or t.get("originalName") or ""
            currency = (scored[acc_id]["terms"].get("currency") or "CAD").upper()
            purchases.append({"t": t, "amount": amount, "category": category,
                              "acc_id": acc_id, "merchant": merchant,
                              "statement": statement,
                              "cls": classify_currency(statement, currency)})

        # A merchant seen abroad on one card is abroad on the others too.
        by_merchant = defaultdict(lambda: defaultdict(float))
        for p in purchases:
            if p["cls"] and p["merchant"]:
                by_merchant[p["merchant"]][p["cls"]] += p["amount"]
        for p in purchases:
            if not p["cls"] and p["merchant"] in by_merchant:
                votes = by_merchant[p["merchant"]]
                p["cls"] = max(votes, key=votes.get)
                p["source"] = "merchant"

        # Per-card prior for what is still unknown.
        mix = defaultdict(lambda: {"foreign": 0.0, "home": 0.0, "unknown": 0.0})
        for p in purchases:
            mix[p["acc_id"]][p["cls"] or "unknown"] += p["amount"]
        prior = {}
        for acc_id, m in mix.items():
            known = m["foreign"] + m["home"]
            prior[acc_id] = (foreign_share if foreign_share is not None
                             else (m["foreign"] / known if known else 0.5))

        for p in purchases:
            amount, category, acc_id = p["amount"], p["category"], p["acc_id"]
            bucket = bucket_for(category, p["merchant"], p["statement"])
            pf = {"foreign": 1.0, "home": 0.0}.get(p["cls"], prior[acc_id])
            actual = blended_pct(scored[acc_id]["terms"], bucket, pf)
            pe = {"home": 0.0, "foreign": 1.0}.get(
                classify_currency(p["statement"], "CAD"), prior[acc_id])
            best_id, best = max(
                ((cid, expected_pct(scored, cid, bucket, pf, pe)) for cid in scored),
                key=lambda x: x[1],
            )
            earned, optimal = amount * actual / 100, amount * best / 100
            row = cat[category]
            row["spend"] += amount
            row["foreign_spend"] += amount * pf
            row["earned"] += earned
            row["optimal"] += optimal
            row["cards"][scored[acc_id]["name"]] += amount
            row["best"][scored[best_id]["name"]] += amount
            for k, v in (("spend", amount), ("earned", earned), ("optimal", optimal)):
                total[k] += v
            if amount >= min_purchase and optimal - earned > 0.005:
                large.append({
                    "date": p["t"].get("date"), "amount": round(amount, 2),
                    "merchant": p["merchant"] or p["statement"], "category": category,
                    "bucket": bucket, "currency": p["cls"] or "unknown",
                    "used": scored[acc_id]["name"], "best": scored[best_id]["name"],
                    "used_pct": round(actual, 2), "best_pct": round(best, 2),
                    "missed": round(optimal - earned, 2),
                })

        currency_mix = {
            scored[a]["name"]: {k: round(v, 2) for k, v in m.items()}
            | {"assumed_foreign_share_for_unknown": round(prior[a], 3)}
            for a, m in mix.items()
        }
        foreign_total = sum(m["foreign"] for m in mix.values()) + sum(
            m["unknown"] * prior[a] for a, m in mix.items())
        by_category = sorted(
            (
                {
                    "category": name,
                    "spend": round(r["spend"], 2),
                    "earned": round(r["earned"], 2),
                    "optimal": round(r["optimal"], 2),
                    "missed": round(r["optimal"] - r["earned"], 2),
                    "foreign_share": round(r["foreign_spend"] / r["spend"], 3) if r["spend"] else 0,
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
                       "foreign_share_override": foreign_share},
            "currency_mix": currency_mix,
            "foreign_share_of_spend": round(foreign_total / total["spend"], 3) if total["spend"] else 0,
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
