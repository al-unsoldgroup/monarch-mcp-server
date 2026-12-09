"""Tests for account notes and the card rewards optimizer."""

import json

import pytest

from monarch_mcp_server.tools.accounts import get_accounts, update_account_notes
from monarch_mcp_server.tools.rewards import (
    bucket_for,
    classify_currency,
    find_card_optimization_opportunities,
    get_card_rewards_profiles,
    parse_terms,
    return_pct,
)

WS = 'TERMS: {"pv":1,"fx":0,"foreign_earn":0,"earn":{"other":2}}'
BONVOY = 'Card notes\nTERMS: {"pv":1,"fx":2.5,"earn":{"dining":3,"marriott":5,"other":2}}'


def _cards(client, notes):
    client.get_accounts.return_value = {"accounts": [
        {"id": "ws", "displayName": "WS", "type": {"name": "credit"}, "isActive": True},
        {"id": "bv", "displayName": "Bonvoy", "type": {"name": "credit"}, "isActive": True},
        {"id": "new", "displayName": "New Card", "type": {"name": "credit"}, "isActive": True},
        {"id": "chq", "displayName": "Chequing", "type": {"name": "depository"}, "isActive": True},
    ]}
    client.gql_call.return_value = {"accounts": [
        {"id": k, "notes": v} for k, v in notes.items()
    ]}


def _txn(acc, amount, category, merchant="", statement=""):
    return {"amount": -amount, "date": "2026-11-01", "account": {"id": acc, "displayName": acc},
            "category": {"name": category}, "merchant": {"name": merchant},
            "plaidName": statement}


class TestParsing:
    def test_parses_terms_line_among_other_text(self):
        assert parse_terms(BONVOY)["earn"]["marriott"] == 5

    def test_missing_or_bad_terms_is_none(self):
        assert parse_terms(None) is None
        assert parse_terms("no terms here") is None
        assert parse_terms("TERMS: {not json}") is None
        assert parse_terms('TERMS: {"pv": 1}') is None

    def test_bucket_mapping(self):
        assert bucket_for("Restaurants & Bars", "", "") == "dining"
        assert bucket_for("Hotel", "The Tokyo EDITION", "") == "marriott"
        assert bucket_for("Hotel", "Hilton", "") == "travel"
        assert bucket_for("Software", "", "") == "other"

    def test_return_net_of_fx_and_foreign_earn(self):
        t = parse_terms(BONVOY)
        assert return_pct(t, "dining", False) == 3
        assert return_pct(t, "dining", True) == 0.5
        assert return_pct(parse_terms(WS), "other", True) == 0
        assert return_pct(t, "unknown_bucket", False) == 2


class TestCurrency:
    def test_country_codes_and_places(self):
        assert classify_currency("SUPER COMTAL BARCELONA ESP") == "foreign"
        assert classify_currency("SUNSEABAR SANT ADRIA DEESP") == "foreign"
        assert classify_currency("AplPay SEPHORA COSMEMADRID ES", "USD") == "foreign"
        assert classify_currency("TVL INSURANCE JERSEY CITY NJ", "USD") == "home"
        assert classify_currency("TVL INSURANCE JERSEY CITY NJ", "CAD") == "foreign"
        assert classify_currency("GOODSTONEY MEADOWS MINI THNI AB") == "home"
        assert classify_currency("APPLE.COM/BILL TORONTO") == "home"
        assert classify_currency("UBER TRIP HTTPS://HELP.UBER.COCA", "USD") == "foreign"
        assert classify_currency("CAFE PZ CATALUNA BARCELONA (Apple Pay)") == "foreign"
        assert classify_currency("Mercadona C.C. Arenas - Purchase") == "foreign"
        assert classify_currency("Sp Outlet Pc Online - Purchase") is None

    async def test_unknown_uses_card_prior_and_merchant_votes(self, mock_monarch_client):
        _cards(mock_monarch_client, {"ws": WS, "bv": BONVOY})
        mock_monarch_client.get_transactions.return_value = {"allTransactions": {"results": [
            _txn("ws", 900, "Groceries", "Mercadona", "Mercadona Arenas - Purchase"),
            _txn("ws", 100, "Shopping", "Zara", "Zara - Purchase"),
            _txn("bv", 100, "Shopping", "Zara", "ZARA BARCELONA"),
        ]}}
        result = json.loads(await find_card_optimization_opportunities("2026-11-01", "2026-11-30"))
        # Zara on WS is learned foreign from the Bonvoy purchase: all 1100 foreign.
        assert result["foreign_share_of_spend"] == 1.0
        assert result["currency_mix"]["WS"]["unknown"] == 0


class TestNotesTools:
    async def test_get_accounts_includes_notes(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = {"accounts": [{"id": "acc-1", "notes": "hi"}]}
        result = json.loads(await get_accounts())
        assert result[0]["notes"] == "hi"
        assert result[1]["notes"] is None

    async def test_get_accounts_survives_notes_failure(self, mock_monarch_client):
        mock_monarch_client.gql_call.side_effect = RuntimeError("boom")
        result = json.loads(await get_accounts())
        assert len(result) == 2 and result[0]["notes"] is None

    async def test_update_account_notes_writes(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = {"updateAccount": {
            "account": {"id": "acc-1", "displayName": "X", "notes": "new"}, "errors": None}}
        result = json.loads(await update_account_notes("acc-1", "new"))
        assert result["updated"] is True and result["notes"] == "new"
        variables = mock_monarch_client.gql_call.call_args.kwargs["variables"]
        assert variables == {"input": {"id": "acc-1", "notes": "new"}}

    async def test_update_account_notes_dry_run_does_not_write(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = {"accounts": [{"id": "acc-1", "notes": "old"}]}
        result = json.loads(await update_account_notes("acc-1", "new", dry_run=True))
        assert result["current"] == "old" and result["proposed"] == "new"
        assert mock_monarch_client.gql_call.call_args.kwargs["operation"] == "Web_GetAccountNotes"

    async def test_update_account_notes_reports_rejection(self, mock_monarch_client):
        mock_monarch_client.gql_call.return_value = {"updateAccount": {
            "account": None, "errors": {"message": "nope"}}}
        result = json.loads(await update_account_notes("acc-1", "x"))
        assert result["success"] is False


class TestProfiles:
    async def test_lists_credit_cards_and_flags_missing_terms(self, mock_monarch_client):
        _cards(mock_monarch_client, {"ws": WS, "bv": BONVOY})
        result = json.loads(await get_card_rewards_profiles())
        assert [c["name"] for c in result["cards"]] == ["WS", "Bonvoy", "New Card"]
        assert result["missing_terms"] == ["New Card"]


class TestOptimizer:
    async def test_flags_large_purchase_on_worse_card(self, mock_monarch_client):
        _cards(mock_monarch_client, {"ws": WS, "bv": BONVOY})
        mock_monarch_client.get_transactions.return_value = {"allTransactions": {"results": [
            _txn("ws", 1000, "Hotel", "Westin", "WESTIN CALGARY AB"),
            _txn("bv", 100, "Restaurants & Bars", "Cafe", "CAFE TORONTO ON"),
            _txn("new", 50, "Shopping"),
            _txn("ws", 500, "Credit Card Payment"),
        ]}}
        result = json.loads(await find_card_optimization_opportunities(
            "2026-11-01", "2026-11-30", min_purchase=250))
        assert result["summary"]["spend"] == 1100
        assert result["summary"]["missed"] == 30.0
        top = result["large_purchases"][0]
        assert top["used"] == "WS" and top["best"] == "Bonvoy" and top["missed"] == 30.0
        assert result["by_category"][0]["category"] == "Hotel"
        assert result["unscored_spend"] == {"new": 50}
        assert result["missing_terms"] == ["New Card"]

    async def test_foreign_share_penalises_fx_card(self, mock_monarch_client):
        _cards(mock_monarch_client, {"ws": WS, "bv": BONVOY})
        mock_monarch_client.get_transactions.return_value = {"allTransactions": {"results": [
            _txn("bv", 1000, "Shopping", "Zara", "ZARA BARCELONA"),
        ]}}
        result = json.loads(await find_card_optimization_opportunities(
            "2026-11-01", "2026-11-30", foreign_share=1.0))
        # Bonvoy abroad: 2 - 2.5 = -0.5%; WS abroad earns 0: best is WS at 0%.
        assert result["summary"]["earned"] == -5.0
        assert result["summary"]["optimal"] == 0.0

    async def test_no_terms_anywhere(self, mock_monarch_client):
        _cards(mock_monarch_client, {})
        result = json.loads(await find_card_optimization_opportunities("2026-11-01", "2026-11-30"))
        assert "error" in result


class TestCardProfileSchema:
    def test_full_profile_is_valid(self):
        from monarch_mcp_server.card_schema import validate_profile
        p = {"v": 1, "card": {"issuer": "Scotiabank", "network": "visa", "last4": "6717"},
             "currency": "CAD", "pv": 1.0, "fx": 0, "earn": {"dining": 2, "other": 1},
             "annual_fee": 150, "renews": "2027-01-07",
             "program": {"name": "Scene+", "balance": 19723, "redeem_url": "https://x.example"},
             "benefits": {"lounge": {"provider": "DragonPass", "per_year": 6, "remaining": 4}},
             "decision": {"action": "keep"}}
        assert validate_profile(p) == []

    def test_bad_profile_lists_problems(self):
        from monarch_mcp_server.card_schema import validate_profile
        problems = validate_profile({"earn": {"food": 2}, "fx": "2.5",
                                     "decision": {"action": "maybe"},
                                     "benefits": {"lounge": {"per_year": 1.5}}})
        text = " ".join(problems)
        assert "earn.food" in text and "profile.fx" in text
        assert "decision.action" in text and "lounge.per_year" in text
        assert validate_profile({}) == ["profile.earn: required"]

    def test_deep_merge_and_delete(self):
        from monarch_mcp_server.card_schema import deep_merge
        out = deep_merge({"a": {"b": 1, "c": 2}, "d": 1}, {"a": {"b": 5}, "d": None})
        assert out == {"a": {"b": 5, "c": 2}}

    def test_replace_terms_line_keeps_other_notes(self):
        from monarch_mcp_server.tools.rewards import replace_terms_line, parse_terms
        notes = 'Card notes\nTERMS: {"earn":{"other":1}}\nMore'
        out = replace_terms_line(notes, {"earn": {"other": 2}})
        assert out.startswith("Card notes\nMore\nTERMS:")
        assert parse_terms(out)["earn"]["other"] == 2

    @pytest.mark.asyncio
    async def test_set_card_profile_merges_and_writes(self, mock_monarch_client):
        from monarch_mcp_server.tools.rewards import set_card_profile
        mock_monarch_client.gql_call.side_effect = [
            {"accounts": [{"id": "1", "notes": 'x\nTERMS: {"earn":{"other":1},"pv":1}'}]},
            {"updateAccount": {"account": {"id": "1"}, "errors": None}},
        ]
        out = json.loads(await set_card_profile("1", {"benefits": {"lounge": {"remaining": 3}}}))
        assert out["updated"] and out["profile"]["pv"] == 1
        written = mock_monarch_client.gql_call.call_args.kwargs["variables"]["input"]["notes"]
        assert written.startswith("x\nTERMS:") and '"remaining":3' in written

    @pytest.mark.asyncio
    async def test_set_card_profile_rejects_invalid(self, mock_monarch_client):
        from monarch_mcp_server.tools.rewards import set_card_profile
        mock_monarch_client.gql_call.side_effect = [{"accounts": [{"id": "1", "notes": ""}]}]
        out = json.loads(await set_card_profile("1", {"earn": {"other": -1}}))
        assert out["success"] is False and mock_monarch_client.gql_call.call_count == 1


def test_amex_falls_back_where_refused():
    from monarch_mcp_server.tools.rewards import expected_pct
    cards = {
        "amex": {"terms": {"earn": {"other": 4}, "acceptance": {"north_america": 1, "elsewhere": 0.25}}},
        "visa": {"terms": {"earn": {"other": 1}}},
    }
    assert expected_pct(cards, "amex", "other", 1.0, 0.0) == 4
    assert expected_pct(cards, "amex", "other", 1.0, 1.0) == 0.25 * 4 + 0.75 * 1
    assert expected_pct(cards, "visa", "other", 1.0, 1.0) == 1
