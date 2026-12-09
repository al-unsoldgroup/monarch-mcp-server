"""Card profile schema: one JSON object per credit card, kept in Monarch notes.

A card's profile lives on one ``TERMS: {json}`` line in its account notes, so a
card added in Monarch is picked up automatically and its terms are edited
where the card lives. The flat keys (``currency``, ``pv``, ``fx``,
``foreign_earn``, ``extra_cost``, ``earn``) drive the reward maths; the nested
objects carry metadata, the points program, benefits and a keep/kill call.

``validate_profile`` checks a profile against ``CARD_PROFILE_SCHEMA`` with a
small built-in validator (the subset of JSON Schema used here), so the server
needs no extra dependency.
"""

import re
from typing import Any, Dict, List

BUCKETS = ("dining", "grocery", "travel", "marriott", "gas", "entertainment", "other")

DATE = r"^\d{4}-\d{2}(-\d{2})?$"
_num = {"type": "number"}
_pct = {"type": "number", "minimum": 0, "maximum": 100}
_date = {"type": "string", "pattern": DATE}
_str = {"type": "string"}

CARD_PROFILE_SCHEMA: Dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "monarch-mcp/card-profile/v1",
    "title": "Credit card profile",
    "description": "Stored as one 'TERMS: {json}' line in the card's Monarch account notes.",
    "type": "object",
    "required": ["earn"],
    "properties": {
        "v": {"const": 1, "description": "Schema version."},
        "card": {
            "type": "object",
            "description": "Card metadata.",
            "properties": {
                "issuer": _str,
                "product": _str,
                "network": {"enum": ["visa", "mastercard", "amex", "other"]},
                "last4": {"type": "string", "pattern": r"^\d{4}$"},
                "country": {"type": "string", "pattern": r"^[A-Z]{2}$"},
                "tier": _str,
            },
        },
        "currency": {"type": "string", "pattern": r"^[A-Z]{3}$",
                     "description": "Billing currency; decides what counts as foreign."},
        "pv": {"type": "number", "minimum": 0,
               "description": "Value of one point in home-currency cents (cash back: 1)."},
        "fx": {**_pct, "description": "Foreign transaction fee, percent."},
        "foreign_earn": {"type": "number", "minimum": 0, "maximum": 1,
                         "description": "Share of earn kept on foreign-currency purchases."},
        "extra_cost": {**_pct, "description": "Percent cost on every purchase, e.g. Wise conversion to pay a USD bill."},
        "earn": {
            "type": "object",
            "description": "Points or cash-back percent per dollar; missing buckets fall back to 'other'.",
            "propertyNames": {"enum": list(BUCKETS)},
            "additionalProperties": {"type": "number", "minimum": 0},
        },
        "acceptance": {
            "type": "object",
            "description": "Share of merchants that take this card (Amex is patchy in Europe). "
                           "Where it is refused, spend falls to the best fully accepted card.",
            "properties": {
                "north_america": {"type": "number", "minimum": 0, "maximum": 1},
                "elsewhere": {"type": "number", "minimum": 0, "maximum": 1},
            },
        },
        "earn_caps": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["buckets", "cap"],
                "properties": {
                    "buckets": {"type": "array", "items": {"enum": list(BUCKETS)}},
                    "cap": {"type": "number", "minimum": 0},
                    "period": {"enum": ["month", "quarter", "year"]},
                    "then": {"type": "number", "minimum": 0},
                },
            },
        },
        "annual_fee": {"type": "number", "minimum": 0},
        "fee_currency": {"type": "string", "pattern": r"^[A-Z]{3}$"},
        "renews": {**_date, "description": "Next annual-fee date (YYYY-MM-DD)."},
        "fee_note": _str,
        "fee_waiver": _str,
        "program": {
            "type": "object",
            "description": "Where the points land.",
            "properties": {
                "name": _str,
                "member_id": _str,
                "balance": {"type": "number", "minimum": 0},
                "balance_as_of": _date,
                "redeem_url": {"type": "string", "pattern": r"^(https?://|app:)"},
                "expires": _str,
            },
        },
        "benefits": {
            "type": "object",
            "properties": {
                "lounge": {
                    "type": "object",
                    "properties": {
                        "provider": _str,
                        "per_year": {"type": "integer", "minimum": 0},
                        "remaining": {"type": "integer", "minimum": 0},
                        "resets": _date,
                    },
                },
                "free_night": {
                    "type": "object",
                    "properties": {
                        "points_cap": {"type": "integer", "minimum": 0},
                        "earned_by": _str,
                        "expires": _date,
                    },
                },
                "status": _str,
                "insurance": {"type": "array", "items": _str},
                "other": {"type": "array", "items": _str},
            },
        },
        "decision": {
            "type": "object",
            "description": "Keep-or-kill call for the next renewal.",
            "properties": {
                "action": {"enum": ["keep", "kill", "downgrade", "retention_call", "sock_drawer"]},
                "reason": _str,
                "review_by": _date,
            },
        },
    },
}

_TYPES = {"object": dict, "array": list, "string": str}


def _check(value: Any, schema: Dict[str, Any], path: str, out: List[str]) -> None:
    t = schema.get("type")
    if t in ("number", "integer"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (
            t == "integer" and not float(value).is_integer()
        ):
            out.append(f"{path}: expected {t}")
            return
        if "minimum" in schema and value < schema["minimum"]:
            out.append(f"{path}: below {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            out.append(f"{path}: above {schema['maximum']}")
    elif t and not isinstance(value, _TYPES[t]):
        out.append(f"{path}: expected {t}")
        return
    if "const" in schema and value != schema["const"]:
        out.append(f"{path}: must be {schema['const']!r}")
    if "enum" in schema and value not in schema["enum"]:
        out.append(f"{path}: must be one of {schema['enum']}")
    if "pattern" in schema and isinstance(value, str) and not re.search(schema["pattern"], value):
        out.append(f"{path}: does not match {schema['pattern']}")
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                out.append(f"{path}.{key}: required")
        names = (schema.get("propertyNames") or {}).get("enum")
        props = schema.get("properties", {})
        for key, sub in value.items():
            if names is not None and key not in names:
                out.append(f"{path}.{key}: unknown key, use one of {names}")
            elif key in props:
                _check(sub, props[key], f"{path}.{key}", out)
            elif isinstance(schema.get("additionalProperties"), dict):
                _check(sub, schema["additionalProperties"], f"{path}.{key}", out)
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            _check(item, schema["items"], f"{path}[{i}]", out)


def validate_profile(profile: Any) -> List[str]:
    """Return a list of problems; empty means the profile is valid."""
    out: List[str] = []
    _check(profile, CARD_PROFILE_SCHEMA, "profile", out)
    return out


def deep_merge(base: Dict[str, Any], patch: Dict[str, Any]) -> Dict[str, Any]:
    """Merge ``patch`` into ``base``; nested objects merge, a None value deletes."""
    merged = dict(base)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged
