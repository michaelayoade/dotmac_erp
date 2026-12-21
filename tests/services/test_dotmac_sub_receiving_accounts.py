"""Sub payments routed by receiving account or cash, chosen by Finance.

Covers the resolver (``BankMappingMixin``), the payment record parse, the
change-detection hash, the held count and the save-time validation. Everything
here is synthetic: ids are random and no organization data is involved.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.models.sync.sync_history import HELD_PAYMENTS_ENTRY, SyncHistory
from app.services.dotmac_sub import receiving_accounts as ra
from app.services.dotmac_sub.bank_eligibility import (
    bank_account_problem,
    eligible_bank_account_id,
)
from app.services.dotmac_sub.client import (
    CollectionAccountRecord,
    DotmacSubClient,
    DotmacSubConfig,
    PaymentRecord,
)
from app.services.dotmac_sub.sync._bank_mapping import (
    BankMappingMixin,
    MissingPaymentBankMappingError,
    PostedPaymentBankCorrectionRequiredError,
)
from app.services.dotmac_sub.sync._base import BaseSyncMixin
from app.services.dotmac_sub.sync._payments import PaymentSyncMixin
from app.services.dotmac_sub.sync._types import SyncResult

ACCOUNT_A = str(uuid4())
ACCOUNT_B = str(uuid4())


def payment(account_id: str | None = ACCOUNT_A, channel: str | None = "channel"):
    return PaymentRecord(
        id="synthetic-payment",
        account_id="synthetic-account",
        billing_account_id=None,
        amount=Decimal("100"),
        currency="NGN",
        status="succeeded",
        payment_channel_id=channel,
        collection_account_id=account_id,
    )


def resolver(channel_name: str = "Bank Transfer", rules=None):
    service = BankMappingMixin()
    service.organization_id = uuid4()
    service.db = MagicMock()
    service._bank_account_mapping = {}
    service._default_bank_account_cache = {}
    service._payment_channel_names = {"channel": channel_name}
    service._bank_name_mapping = (
        {"zenith 461": "zenith 461", "paystack": "paystack", "cash": None}
        if rules is None
        else rules
    )
    service._default = MagicMock()
    service._get_default_bank_account = service._default
    return service


class Settings:
    """Stands in for the saved settings and for the eligibility check."""

    def __init__(self, monkeypatch, *, bank_map=None, cash=None, eligible=()):
        self.eligible = set(eligible)  # (bank id, currency) pairs that pass
        self.checked: list[tuple] = []
        values = {ra.MAP_SETTING_KEY: bank_map, ra.CASH_SETTING_KEY: cash}
        monkeypatch.setattr(
            ra,
            "resolve_value",
            lambda db, domain, key, strict=False, *, organization_id: values.get(key),
        )
        monkeypatch.setattr(ra, "eligible_bank_account_id", self._check)

    def _check(self, db, organization_id, bank_id, currency):
        self.checked.append((organization_id, str(bank_id), currency))
        return bank_id if (str(bank_id), currency) in self.eligible else None


def test_map_hit_routes_a_payment_no_rule_matches(monkeypatch):
    bank = str(uuid4())
    Settings(monkeypatch, bank_map={ACCOUNT_A: bank}, eligible={(bank, "NGN")})
    service = resolver()
    assert (
        str(service._get_bank_account_for_channel("channel", "NGN", payment=payment()))
        == bank
    )
    service._default.assert_not_called()


def test_map_ignores_other_receiving_accounts(monkeypatch):
    bank = str(uuid4())
    Settings(monkeypatch, bank_map={ACCOUNT_B: bank}, eligible={(bank, "NGN")})
    assert (
        resolver()._get_bank_account_for_channel(
            "channel", "NGN", payment=payment(ACCOUNT_A)
        )
        is None
    )


def test_payment_without_receiving_account_is_not_routed(monkeypatch):
    bank = str(uuid4())
    Settings(monkeypatch, bank_map={ACCOUNT_A: bank}, eligible={(bank, "NGN")})
    assert (
        resolver()._get_bank_account_for_channel(
            "channel", "NGN", payment=payment(None)
        )
        is None
    )


@pytest.mark.parametrize("why", ["inactive", "other organization", "wrong currency"])
def test_ineligible_map_entry_is_not_used(monkeypatch, why):
    # The eligibility check refuses it (inactive bank, another organization's
    # bank, or a currency that differs from the payment's).
    bank = str(uuid4())
    settings = Settings(monkeypatch, bank_map={ACCOUNT_A: bank}, eligible=())
    service = resolver()
    assert (
        service._get_bank_account_for_channel("channel", "NGN", payment=payment())
        is None
    )
    assert settings.checked == [(service.organization_id, bank, "NGN")]
    service._default.assert_not_called()


def test_malformed_map_entries_are_ignored(monkeypatch):
    Settings(monkeypatch, bank_map={ACCOUNT_A: "not-a-uuid", "bad-key": str(uuid4())})
    assert (
        resolver()._get_bank_account_for_channel("channel", "NGN", payment=payment())
        is None
    )
    Settings(monkeypatch, bank_map=["not", "a", "dict"])
    assert (
        resolver()._get_bank_account_for_channel("channel", "NGN", payment=payment())
        is None
    )


def test_cash_channel_uses_the_cash_setting(monkeypatch):
    cash = str(uuid4())
    Settings(monkeypatch, cash=cash, eligible={(cash, "NGN")})
    service = resolver("Cash")
    assert (
        str(
            service._get_bank_account_for_channel(
                "channel", "NGN", payment=payment(None)
            )
        )
        == cash
    )
    # The cash rule needs no payment at all.
    assert str(service._get_bank_account_for_channel("channel", "NGN")) == cash


def test_cash_channel_prefers_the_receiving_account_entry(monkeypatch):
    bank, cash = str(uuid4()), str(uuid4())
    Settings(
        monkeypatch,
        bank_map={ACCOUNT_A: bank},
        cash=cash,
        eligible={(bank, "NGN"), (cash, "NGN")},
    )
    got = resolver("Cash")._get_bank_account_for_channel(
        "channel", "NGN", payment=payment()
    )
    assert str(got) == bank


def test_cash_without_a_setting_or_with_an_ineligible_one_is_held(monkeypatch):
    Settings(monkeypatch)
    assert (
        resolver("Cash")._get_bank_account_for_channel(
            "channel", "NGN", payment=payment(None)
        )
        is None
    )
    Settings(monkeypatch, cash=str(uuid4()), eligible=())
    service = resolver("Cash")
    assert (
        service._get_bank_account_for_channel("channel", "NGN", payment=payment(None))
        is None
    )
    service._default.assert_not_called()


def test_cash_setting_is_not_used_by_other_channels(monkeypatch):
    cash = str(uuid4())
    Settings(monkeypatch, cash=cash, eligible={(cash, "NGN")})
    assert (
        resolver("Bank Transfer")._get_bank_account_for_channel(
            "channel", "NGN", payment=payment(None)
        )
        is None
    )


def test_cash_channel_does_not_gain_statement_evidence(monkeypatch):
    Settings(monkeypatch)
    service = resolver("Cash")
    service._paystack_bank_from_statement = MagicMock(return_value=uuid4())
    assert (
        service._get_bank_account_for_channel("channel", "NGN", payment=payment(None))
        is None
    )
    service._paystack_bank_from_statement.assert_not_called()


def test_named_rule_that_resolves_is_unchanged_and_ignores_the_settings(monkeypatch):
    Settings(monkeypatch)
    monkeypatch.setattr(
        ra, "resolve_value", MagicMock(side_effect=AssertionError("settings read"))
    )
    service = resolver("Zenith 461")
    bank = uuid4()
    service._match_bank_account = MagicMock(return_value=bank)
    assert (
        service._get_bank_account_for_channel("channel", "NGN", payment=payment())
        == bank
    )


def test_paystack_rule_is_unchanged(monkeypatch):
    bank = str(uuid4())
    Settings(monkeypatch, bank_map={ACCOUNT_A: bank}, eligible={(bank, "NGN")})
    service = resolver("Paystack")
    collection = uuid4()
    service._get_paystack_collection_bank = MagicMock(return_value=collection)
    assert (
        service._get_bank_account_for_channel("channel", "NGN", payment=payment())
        == collection
    )


def test_broken_named_rule_stays_closed_even_with_a_valid_map_entry(monkeypatch):
    bank = str(uuid4())
    settings = Settings(
        monkeypatch, bank_map={ACCOUNT_A: bank}, eligible={(bank, "NGN")}
    )
    service = resolver("Paystack")
    service._get_paystack_collection_bank = MagicMock(return_value=None)
    assert (
        service._get_bank_account_for_channel("channel", "NGN", payment=payment())
        is None
    )
    assert settings.checked == []
    service._default.assert_not_called()


def test_statement_evidence_that_resolves_today_still_wins(monkeypatch):
    other = str(uuid4())
    Settings(monkeypatch, bank_map={ACCOUNT_A: other}, eligible={(other, "NGN")})
    service = resolver("Bank Transfer")
    evidence = uuid4()
    service._paystack_bank_from_statement = MagicMock(return_value=evidence)
    assert (
        service._get_bank_account_for_channel("channel", "NGN", payment=payment())
        == evidence
    )


def test_no_account_never_falls_back_to_a_default_bank(monkeypatch):
    Settings(monkeypatch)
    service = resolver("Bank Transfer")
    service._paystack_bank_from_statement = MagicMock(return_value=None)
    assert (
        service._get_bank_account_for_channel("channel", "NGN", payment=payment())
        is None
    )
    service._default.assert_not_called()


def test_result_for_one_payment_is_not_cached_under_the_channel(monkeypatch):
    bank_a, bank_b = str(uuid4()), str(uuid4())
    Settings(
        monkeypatch,
        bank_map={ACCOUNT_A: bank_a, ACCOUNT_B: bank_b},
        eligible={(bank_a, "NGN"), (bank_b, "NGN")},
    )
    service = resolver("Bank Transfer")
    first = service._get_bank_account_for_channel(
        "channel", "NGN", payment=payment(ACCOUNT_A)
    )
    second = service._get_bank_account_for_channel(
        "channel", "NGN", payment=payment(ACCOUNT_B)
    )
    third = service._get_bank_account_for_channel(
        "channel", "NGN", payment=payment(None)
    )
    assert (str(first), str(second), third) == (bank_a, bank_b, None)
    assert service._bank_account_mapping == {}


def test_cash_result_is_not_cached_under_the_channel(monkeypatch):
    cash = str(uuid4())
    Settings(monkeypatch, cash=cash, eligible={(cash, "NGN")})
    service = resolver("Cash")
    service._get_bank_account_for_channel("channel", "NGN", payment=payment(None))
    assert service._bank_account_mapping == {}


# ---- the one eligibility definition ---------------------------------------


def test_eligibility_query_has_every_guard():
    db = MagicMock()
    org, bank = uuid4(), uuid4()
    eligible_bank_account_id(db, org, bank, "USD")
    statement = db.scalar.call_args.args[0]
    sql = str(statement.compile(compile_kwargs={"literal_binds": True}))
    for guard in (
        "bank_accounts.bank_account_id =",
        "bank_accounts.organization_id =",
        "bank_accounts.currency_code = 'USD'",
        "bank_accounts.status = 'active'",
        "account.organization_id =",
        "account.is_active IS true",
        "account.is_posting_allowed IS true",
    ):
        assert guard in sql
    params = list(statement.compile().params.values())
    assert params.count(org) == 2 and bank in params


def test_eligibility_without_a_currency_drops_only_the_currency_guard():
    db = MagicMock()
    eligible_bank_account_id(db, uuid4(), uuid4(), None)
    sql = str(
        db.scalar.call_args.args[0].compile(compile_kwargs={"literal_binds": True})
    )
    assert "currency_code" not in sql
    assert "account.is_posting_allowed IS true" in sql


def test_paystack_collection_bank_shares_the_eligibility_helper(monkeypatch):
    from app.services.dotmac_sub.sync import _bank_mapping

    bank = uuid4()
    calls = []
    monkeypatch.setattr(_bank_mapping, "resolve_value", lambda *a, **k: str(bank))
    monkeypatch.setattr(
        _bank_mapping,
        "eligible_bank_account_id",
        lambda db, org, bank_id, currency: (
            calls.append((org, bank_id, currency)) or bank_id
        ),
    )
    service = resolver()
    assert service._get_paystack_collection_bank("NGN") == bank
    assert calls == [(service.organization_id, bank, "NGN")]


def test_bank_account_problem_is_none_when_eligible():
    db = MagicMock()
    db.scalar.return_value = uuid4()
    assert bank_account_problem(db, uuid4(), uuid4(), "NGN") is None


@pytest.mark.parametrize(
    ("bank", "expected"),
    [
        (None, "not found"),
        (SimpleNamespace(status=SimpleNamespace(), currency_code="NGN"), "not active"),
    ],
)
def test_bank_account_problem_names_the_reason(bank, expected):
    db = MagicMock()
    db.scalar.side_effect = [None, bank]
    assert expected in bank_account_problem(db, uuid4(), uuid4(), "NGN")


# ---- the payment record ----------------------------------------------------


def client():
    return DotmacSubClient(DotmacSubConfig(api_url="x", api_token="t"))


@pytest.mark.parametrize(
    ("wire", "expected"),
    [
        (ACCOUNT_A, ACCOUNT_A),
        (f"  {ACCOUNT_A.upper()} ", ACCOUNT_A),
        (None, None),
        ("", None),
        ("not-a-uuid", None),
        (123, None),
        ({"id": ACCOUNT_A}, None),
    ],
)
def test_collection_account_id_is_parsed_defensively(wire, expected):
    base = {"id": "p1", "amount": "10.00", "currency": "NGN", "status": "succeeded"}
    item = {**base, "collection_account_id": wire}
    assert client()._parse_payment(item).collection_account_id == expected
    assert client()._parse_payment(base).collection_account_id is None


def test_collection_accounts_keep_name_and_last_four_only():
    full_number = "0123456789"
    pages = [
        [
            {
                "id": ACCOUNT_A,
                "name": " Main ",
                "bank_name": "Example Bank",
                "account_number": full_number,
                "account_last4": "6789",
                "sort_code": "00-00",
                "currency": "ngn",
                "is_active": True,
            },
            {"id": "bad", "name": "No id"},
            {"id": ACCOUNT_B, "name": "Other", "account_last4": full_number},
            "junk",
        ]
    ]
    c = client()
    seen = []

    def fake_request(method, endpoint, params=None, **_):
        seen.append((method, endpoint, dict(params)))
        return {"items": pages.pop(0) if pages else []}

    c._request = fake_request  # type: ignore[method-assign]
    accounts = c.get_collection_accounts()
    assert [(a.id, a.name, a.account_last4, a.currency) for a in accounts] == [
        (ACCOUNT_A, "Main", "6789", "NGN"),
        (ACCOUNT_B, "Other", "6789", None),
    ]
    assert full_number not in repr(accounts)
    assert seen[0][1] == "/collection-accounts/sync"
    assert "is_active" not in seen[0][2]
    assert seen[0][2]["limit"] == 200


def test_collection_accounts_page_through_the_listing():
    c = client()
    full = [{"id": str(uuid4()), "name": f"A{i}"} for i in range(200)]
    rest = [{"id": str(uuid4()), "name": "Last"}]
    offsets = []

    def fake_request(method, endpoint, params=None, **_):
        offsets.append((params["offset"], params["limit"]))
        return {"items": full if params["offset"] == 0 else rest}

    c._request = fake_request  # type: ignore[method-assign]
    assert len(c.get_collection_accounts()) == 201
    assert offsets == [(0, 200), (200, 200)]


# ---- change detection ------------------------------------------------------


def sync_harness(changed=True):
    service = PaymentSyncMixin()
    service.organization_id = uuid4()
    service.db = MagicMock()
    service.db.get.return_value = SimpleNamespace(currency_code="NGN")
    service._compute_hash = lambda data: BaseSyncMixin._compute_hash(service, data)
    service._has_changed = MagicMock(return_value=changed)
    service._get_customer_for_account = MagicMock(return_value=uuid4())
    service._functional_amount = MagicMock(return_value=(Decimal("1"), Decimal("100")))
    service._get_bank_account_for_channel = MagicMock(return_value=None)
    service._find_local_payment = MagicMock()
    service._reverse_posted_payment_gl = MagicMock()
    service._apply_allocations = MagicMock()
    service._record_sync = MagicMock()
    service._ensure_synced_payment_posted = MagicMock()
    service._ensure_wht_terminal_consequence = MagicMock()
    service._payment_channel_names = {}
    service._channel_name = lambda cid: service._payment_channel_names.get(cid, "")
    service._bank_chosen_by_settings = MagicMock(return_value=False)
    return service


def test_receiving_account_is_not_in_the_change_detection_hash():
    service = sync_harness(changed=False)
    service._find_local_payment.return_value = SimpleNamespace(
        journal_entry_id=uuid4(), bank_account_id=uuid4()
    )
    hashes = []
    real = service._compute_hash
    service._compute_hash = lambda data: hashes.append(real(data)) or hashes[-1]
    for account in (None, ACCOUNT_A, ACCOUNT_B):
        service._sync_single_payment(
            payment(account), SyncResult(True, "payments"), None, True
        )
    assert len(hashes) == 3 and len(set(hashes)) == 1


def test_synced_posted_payment_stays_unchanged_and_is_never_re_routed():
    """A payment already synced and posted looks unchanged whatever its
    receiving account; nothing resolves a bank, so nothing can be moved or raise
    a posted-bank correction that parks the cursor."""
    service = sync_harness(changed=False)
    old_bank = uuid4()
    local = SimpleNamespace(journal_entry_id=uuid4(), bank_account_id=old_bank)
    service._find_local_payment.return_value = local
    result = SyncResult(True, "payments")
    service._sync_single_payment(payment(ACCOUNT_B), result, None, True)
    assert result.skipped == 1 and result.created == result.updated == 0
    assert local.bank_account_id == old_bank
    service._get_bank_account_for_channel.assert_not_called()
    service._record_sync.assert_not_called()


def test_posted_receipt_is_never_moved_to_another_bank():
    service = sync_harness(changed=True)
    service._find_local_payment.return_value = SimpleNamespace(
        journal_entry_id=uuid4(), bank_account_id=uuid4()
    )
    service._get_bank_account_for_channel.return_value = uuid4()
    with pytest.raises(PostedPaymentBankCorrectionRequiredError):
        service._sync_single_payment(
            payment(ACCOUNT_A), SyncResult(True, "payments"), None, False
        )
    service.db.add.assert_not_called()


def test_hash_input_has_no_receiving_account_key():
    service = sync_harness(changed=False)
    captured = {}
    service._compute_hash = MagicMock(
        side_effect=lambda data: captured.update(data) or "hash"
    )
    service._find_local_payment.return_value = None
    service._sync_single_payment(
        payment(ACCOUNT_A), SyncResult(True, "payments"), None, True
    )
    assert captured and not any("collection" in key for key in captured)
    assert ACCOUNT_A not in str(captured)


# ---- refused payments are held, and counted by name -------------------------


def held_harness(rows, names=None, fail=None):
    service = sync_harness(changed=True)
    service._payment_channel_names = {"c1": "Bank Transfer", "c2": "Cash"}
    service._get_sync_watermark = MagicMock(return_value=None)
    service._advance_sync_watermark = MagicMock()
    service._load_payment_channels = MagicMock()
    service.client = MagicMock()
    service.client.get_payments.side_effect = lambda **kw: iter(rows)
    if fail is not None:
        service.client.get_collection_accounts.side_effect = fail
    else:
        service.client.get_collection_accounts.return_value = [
            CollectionAccountRecord(i, n, None, "1234", "NGN", True)
            for i, n in (names or {}).items()
        ]
    service._get_bank_account_for_channel.return_value = None
    return service


def test_refused_payments_are_grouped_by_channel_and_account_name():
    rows = [
        replace(payment(ACCOUNT_A, "c1"), id="p1"),
        replace(payment(ACCOUNT_A, "c1"), id="p2"),
        replace(payment(ACCOUNT_B, "c1"), id="p3"),
        replace(payment(None, "c2"), id="p4"),
    ]
    service = held_harness(rows, {ACCOUNT_A: "Main", ACCOUNT_B: "Second"})
    result = service.sync_payments()
    assert len(result.errors) == 4
    assert result.held == [
        {
            "channel": "Bank Transfer",
            "channel_id": "c1",
            "receiving_account": "Main",
            "receiving_account_id": ACCOUNT_A,
            "count": 2,
        },
        {
            "channel": "Bank Transfer",
            "channel_id": "c1",
            "receiving_account": "Second",
            "receiving_account_id": ACCOUNT_B,
            "count": 1,
        },
        {
            "channel": "Cash",
            "channel_id": "c2",
            "receiving_account": None,
            "receiving_account_id": None,
            "count": 1,
        },
    ]
    # Counts, names and ids only: no amount, no customer.
    assert "100" not in str(result.held) and "synthetic-account" not in str(result.held)


def test_a_payment_seen_twice_in_one_run_is_counted_once():
    rows = [replace(payment(ACCOUNT_A, "c1"), id="p1")] * 2
    result = held_harness(rows, {ACCOUNT_A: "Main"}).sync_payments()
    assert [row["count"] for row in result.held] == [1]


def test_held_count_survives_sub_being_unreadable():
    result = held_harness(
        [replace(payment(ACCOUNT_A, "c1"), id="p1")], fail=RuntimeError("down")
    ).sync_payments()
    assert result.held[0]["count"] == 1
    assert result.held[0]["receiving_account"] is None
    assert result.held[0]["receiving_account_id"] == ACCOUNT_A


def test_nothing_is_held_when_every_payment_resolves():
    service = held_harness([replace(payment(ACCOUNT_A, "c1"), id="p1")])
    service._get_bank_account_for_channel.return_value = uuid4()
    service._find_local_payment.return_value = None
    service.db.add = MagicMock()
    service._generate_payment_number = MagicMock(return_value="PMT-1")
    result = service.sync_payments()
    assert result.held == []


def test_a_refused_payment_parks_the_cursor_so_it_is_read_again():
    """The refusal is a positioned failure: the watermark stays at or before the
    refused row, and the inclusive filter re-reads it at the next sync."""
    from datetime import datetime, timezone

    early = datetime(2026, 12, 1, tzinfo=timezone.utc)
    late = datetime(2026, 12, 2, tzinfo=timezone.utc)
    refused = replace(payment(ACCOUNT_A, "c1"), id="p1", updated_at=early)
    fine = replace(payment(ACCOUNT_B, "c1"), id="p2", updated_at=late)
    service = held_harness([refused, fine], {ACCOUNT_A: "Main"})
    service._get_bank_account_for_channel.side_effect = [None, uuid4()]
    service._find_local_payment.return_value = None
    service._generate_payment_number = MagicMock(return_value="PMT-1")
    service.sync_payments()
    cursor = service._advance_sync_watermark.call_args.args[1]
    assert cursor is not None and cursor <= early


def test_history_records_held_rows_without_touching_error_count():
    history = SyncHistory()
    history.error_count = 2
    history.errors = [{"doctype": "dotmac_sub", "name": "x", "error": "boom"}]
    rows = [{"channel": "Cash", "receiving_account": None, "count": 3}]
    history.record_held_payments(rows)
    history.record_held_payments(rows)  # a run reports its held payments once
    held = [e for e in history.errors if e["name"] == HELD_PAYMENTS_ENTRY]
    assert len(held) == 1 and held[0]["held"] == rows
    assert history.error_count == 2
    assert len(history.errors) == 2


# ---- save-time validation --------------------------------------------------


class SaveWorld:
    def __init__(self, monkeypatch, *, saved=None, cash=None, problems=None):
        self.saved = dict(saved or {})
        self.cash = cash
        self.problems = problems or {}
        self.writes: list[tuple[str, object]] = []
        monkeypatch.setattr(ra, "read_bank_map", lambda db, org: dict(self.saved))
        monkeypatch.setattr(ra, "read_cash_bank", lambda db, org: self.cash)
        monkeypatch.setattr(
            ra,
            "bank_account_problem",
            lambda db, org, bank, currency: self.problems.get(str(bank)),
        )
        from app.services import domain_settings

        def upsert(db, key, payload, **kw):
            self.writes.append((key, payload.value_json or payload.value_text))

        monkeypatch.setattr(domain_settings.payments_settings, "upsert_by_key", upsert)
        monkeypatch.setattr(ra, "invalidate_setting_cache", lambda *a, **k: None)

    def save(
        self, rows, cash=None, listed=(), originals=None, cash_original=None, known=()
    ):
        """Post ``rows`` having been shown ``originals`` (default: what is saved)."""
        shown = (
            {key: self.saved.get(key, "") for key in rows}
            if originals is None
            else originals
        )
        ra.save_receiving_accounts(
            MagicMock(),
            uuid4(),
            ra.ReceivingAccountsChoice(
                rows=rows,
                originals=shown,
                cash=cash,
                cash_original=(self.cash or "")
                if cash_original is None
                else cash_original,
            ),
            listed={a.id: a for a in listed},
            known_ids=known,
        )


def sub_account(account_id, name="Main", currency="NGN"):
    return CollectionAccountRecord(account_id, name, None, "1234", currency, True)


def test_save_stores_a_valid_choice(monkeypatch):
    world = SaveWorld(monkeypatch)
    bank = str(uuid4())
    world.save({ACCOUNT_A: bank}, cash="", listed=[sub_account(ACCOUNT_A)])
    assert world.writes == [(ra.MAP_SETTING_KEY, {ACCOUNT_A: bank})]


@pytest.mark.parametrize(
    "reason",
    [
        "bank account is not active",
        "bank account not found in this organization",
        "bank account currency is USD, not NGN",
        "its GL account is inactive or does not allow posting",
    ],
)
def test_save_refuses_an_ineligible_bank_and_writes_nothing(monkeypatch, reason):
    bank, good = str(uuid4()), str(uuid4())
    world = SaveWorld(monkeypatch, problems={bank: reason})
    with pytest.raises(ra.ReceivingAccountSettingsError) as error:
        world.save(
            {ACCOUNT_A: bank, ACCOUNT_B: good},
            cash=bank,
            listed=[sub_account(ACCOUNT_A), sub_account(ACCOUNT_B, "Second")],
        )
    assert reason in str(error.value) and "Main" in str(error.value)
    assert world.writes == []


def test_save_checks_the_bank_against_the_sub_account_currency(monkeypatch):
    seen = []
    SaveWorld(monkeypatch)
    monkeypatch.setattr(
        ra,
        "bank_account_problem",
        lambda db, org, bank, currency: seen.append(currency),
    )
    bank = str(uuid4())
    ra.save_receiving_accounts(
        MagicMock(),
        uuid4(),
        ra.ReceivingAccountsChoice(
            rows={ACCOUNT_A: bank},
            originals={ACCOUNT_A: ""},
            cash=bank,
            cash_original="",
        ),
        listed={ACCOUNT_A: sub_account(ACCOUNT_A, currency="USD")},
    )
    assert seen == ["USD", None]


def test_save_refuses_malformed_and_unknown_ids(monkeypatch):
    world = SaveWorld(monkeypatch)
    with pytest.raises(ra.ReceivingAccountSettingsError) as error:
        world.save(
            {"not-a-uuid": str(uuid4()), ACCOUNT_A: "not-a-uuid"},
            listed=[sub_account(ACCOUNT_A)],
        )
    assert len(error.value.errors) == 2
    with pytest.raises(ra.ReceivingAccountSettingsError):
        world.save({ACCOUNT_B: str(uuid4())}, listed=[sub_account(ACCOUNT_A)])
    assert world.writes == []


def test_entries_not_listed_at_the_moment_are_kept(monkeypatch):
    kept_bank, new_bank = str(uuid4()), str(uuid4())
    world = SaveWorld(monkeypatch, saved={ACCOUNT_B: kept_bank})
    world.save({ACCOUNT_A: new_bank}, listed=[sub_account(ACCOUNT_A)])
    assert world.writes == [
        (ra.MAP_SETTING_KEY, {ACCOUNT_A: new_bank, ACCOUNT_B: kept_bank})
    ]


def test_saving_while_sub_is_down_keeps_and_can_clear_saved_entries(monkeypatch):
    kept, other = str(uuid4()), str(uuid4())
    world = SaveWorld(monkeypatch, saved={ACCOUNT_A: kept, ACCOUNT_B: other})
    world.save({ACCOUNT_A: kept}, listed=[])  # unchanged: kept, not rechecked
    assert world.writes == []
    world.save({ACCOUNT_B: ""}, listed=[])  # explicit clear
    assert world.writes == [(ra.MAP_SETTING_KEY, {ACCOUNT_A: kept})]


def test_unchanged_entry_is_not_revalidated(monkeypatch):
    bank = str(uuid4())
    world = SaveWorld(monkeypatch, saved={ACCOUNT_A: bank}, problems={bank: "gone"})
    world.save({ACCOUNT_A: bank}, listed=[sub_account(ACCOUNT_A)])
    assert world.writes == []


def test_cash_is_validated_stored_and_cleared(monkeypatch):
    world = SaveWorld(monkeypatch)
    bank = str(uuid4())
    world.save({}, cash=bank)
    assert world.writes == [(ra.CASH_SETTING_KEY, bank)]
    world = SaveWorld(monkeypatch, cash=bank)
    world.save({}, cash="")
    assert world.writes == [(ra.CASH_SETTING_KEY, "")]
    world = SaveWorld(monkeypatch, cash=bank)
    world.save({}, cash=None)  # not posted: untouched
    assert world.writes == []
    bad = str(uuid4())
    world = SaveWorld(monkeypatch, problems={bad: "bank account is not active"})
    with pytest.raises(ra.ReceivingAccountSettingsError, match="cash"):
        world.save({}, cash=bad)


def test_map_and_cash_settings_never_inherit_from_another_scope():
    from app.models.domain_settings import SettingDomain
    from app.services.settings_spec import get_spec

    for key in (ra.MAP_SETTING_KEY, ra.CASH_SETTING_KEY):
        spec = get_spec(SettingDomain.payments, key)
        assert spec is not None and spec.inherits is False


def test_error_message_names_the_receiving_account_when_known():
    error = MissingPaymentBankMappingError(
        "p1", "c1", "NGN", collection_account_id=ACCOUNT_A
    )
    assert error.collection_account_id == ACCOUNT_A and ACCOUNT_A in str(error)
    assert "receiving account" not in str(
        MissingPaymentBankMappingError("p1", "c1", "NGN")
    )


def _history():
    run = SyncHistory()
    run.total_records = run.synced_count = run.skipped_count = run.error_count = 0
    run.errors = None
    return run


ROWS = [
    {
        "channel": "Cash",
        "receiving_account": None,
        "receiving_account_id": None,
        "count": 2,
    }
]


def test_incremental_payments_phase_stores_the_held_rows():
    from app.tasks import dotmac_sub as tasks

    run = _history()
    db = MagicMock()
    db.get.return_value = run
    result = SyncResult(True, "payments", held=ROWS)
    tasks._record_incremental_phase_result(db, uuid4(), result)
    assert [e["held"] for e in run.errors if e["name"] == HELD_PAYMENTS_ENTRY] == [ROWS]
    assert run.error_count == 0


def test_a_phase_that_holds_nothing_stores_no_held_entry():
    from app.tasks import dotmac_sub as tasks

    run = _history()
    db = MagicMock()
    db.get.return_value = run
    tasks._record_incremental_phase_result(db, uuid4(), SyncResult(True, "payments"))
    assert run.errors is None


def test_reconciliation_runs_store_the_held_rows_of_their_payments_result():
    from app.tasks import dotmac_sub as tasks

    run = _history()
    db = MagicMock()
    db.get.return_value = run
    tasks._finalize_sync(
        db,
        uuid4(),
        [SyncResult(True, "invoices"), SyncResult(True, "payments", held=ROWS)],
    )
    assert [e["held"] for e in run.errors] == [ROWS]


# ---- review fixes: F1, F2, F3, M3, M4, L4 -----------------------------------


def test_unknown_channel_name_never_uses_the_map_or_the_cash_setting(monkeypatch):
    bank, cash = str(uuid4()), str(uuid4())
    settings = Settings(
        monkeypatch,
        bank_map={ACCOUNT_A: bank},
        cash=cash,
        eligible={(bank, "NGN"), (cash, "NGN")},
    )
    service = resolver("Paystack")
    service._payment_channel_names = {}  # names not loaded (webhook, failed list)
    assert (
        service._get_bank_account_for_channel("channel", "NGN", payment=payment())
        is None
    )
    assert settings.checked == []
    # Statement evidence may still answer.
    evidence = uuid4()
    service._paystack_bank_from_statement = MagicMock(return_value=evidence)
    assert (
        service._get_bank_account_for_channel("channel", "NGN", payment=payment())
        == evidence
    )


def test_no_channel_at_all_still_uses_the_map(monkeypatch):
    bank = str(uuid4())
    Settings(monkeypatch, bank_map={ACCOUNT_A: bank}, eligible={(bank, "NGN")})
    got = resolver()._get_bank_account_for_channel(
        None, "NGN", payment=payment(channel=None)
    )
    assert str(got) == bank


def test_cash_with_an_ineligible_saved_entry_is_held_not_sent_to_cash(monkeypatch):
    bank, cash = str(uuid4()), str(uuid4())
    Settings(
        monkeypatch, bank_map={ACCOUNT_A: bank}, cash=cash, eligible={(cash, "NGN")}
    )
    assert (
        resolver("Cash")._get_bank_account_for_channel(
            "channel", "NGN", payment=payment()
        )
        is None
    )


def test_cash_with_no_entry_for_the_account_uses_the_cash_setting(monkeypatch):
    bank, cash = str(uuid4()), str(uuid4())
    Settings(
        monkeypatch,
        bank_map={ACCOUNT_B: bank},
        cash=cash,
        eligible={(bank, "NGN"), (cash, "NGN")},
    )
    got = resolver("Cash")._get_bank_account_for_channel(
        "channel", "NGN", payment=payment()
    )
    assert str(got) == cash


def test_ineligible_entry_is_held_on_a_non_cash_channel_too(monkeypatch):
    bank = str(uuid4())
    Settings(monkeypatch, bank_map={ACCOUNT_A: bank}, eligible=())
    assert (
        resolver()._get_bank_account_for_channel("channel", "NGN", payment=payment())
        is None
    )


@pytest.mark.parametrize(
    ("name", "is_cash"),
    [
        ("Cash", True),
        ("Cash desk", True),
        ("Cash-on-delivery", True),
        ("Cashless", False),
    ],
)
def test_cash_rule_matches_whole_words_only(monkeypatch, name, is_cash):
    cash = str(uuid4())
    Settings(monkeypatch, cash=cash, eligible={(cash, "NGN")})
    got = resolver(name)._get_bank_account_for_channel(
        "channel", "NGN", payment=payment(None)
    )
    assert (str(got) == cash) is is_cash


def test_posted_receipt_routed_by_settings_keeps_its_bank_whatever_they_say():
    service = sync_harness(changed=True)
    posted_bank = uuid4()
    local = MagicMock(journal_entry_id=uuid4(), bank_account_id=posted_bank)
    service._find_local_payment.return_value = local
    service._bank_chosen_by_settings.return_value = True
    for now in (uuid4(), None):  # mapped elsewhere, or the mapping was cleared
        service._get_bank_account_for_channel.return_value = now
        try:
            service._sync_single_payment(
                payment(ACCOUNT_A), SyncResult(True, "payments"), None, False
            )
        except PostedPaymentBankCorrectionRequiredError:  # pragma: no cover
            pytest.fail("a settings-routed receipt must keep its posted bank")
        except MissingPaymentBankMappingError:  # pragma: no cover
            pytest.fail("a posted receipt must not be held when settings change")
        assert local.bank_account_id == posted_bank


def test_posted_receipt_routed_by_a_rule_still_demands_a_correction():
    service = sync_harness(changed=True)
    service._find_local_payment.return_value = SimpleNamespace(
        journal_entry_id=uuid4(), bank_account_id=uuid4()
    )
    service._bank_chosen_by_settings.return_value = False
    service._get_bank_account_for_channel.return_value = uuid4()
    with pytest.raises(PostedPaymentBankCorrectionRequiredError):
        service._sync_single_payment(
            payment(ACCOUNT_A), SyncResult(True, "payments"), None, False
        )


def test_a_broken_feed_marks_the_held_count_unknown():
    service = held_harness([replace(payment(ACCOUNT_A, "c1"), id="p1")])
    from app.services.dotmac_sub.client import DotmacSubError

    service.client.get_payments.side_effect = DotmacSubError("down")
    result = service.sync_payments()
    assert result.held_unknown is True and result.held == []


def test_a_task_records_an_unknown_count_for_a_broken_feed():
    from app.tasks import dotmac_sub as tasks

    run = _history()
    db = MagicMock()
    db.get.return_value = run
    tasks._record_incremental_phase_result(
        db, uuid4(), SyncResult(False, "payments", held_unknown=True)
    )
    entry = next(e for e in run.errors if e["name"] == HELD_PAYMENTS_ENTRY)
    assert entry["unknown"] is True and run.error_count == 0


def test_webhook_payment_loads_the_channel_names_first(monkeypatch):
    from app.services.dotmac_sub.sync._service import DotmacSubSyncService

    service = DotmacSubSyncService.__new__(DotmacSubSyncService)
    order = []
    service._load_payment_channels = lambda: order.append("names")
    client = MagicMock()

    def stop(_id):
        order.append("get")
        raise RuntimeError("stop")

    client.get_payment.side_effect = stop
    monkeypatch.setattr(DotmacSubSyncService, "client", client)
    with pytest.raises(RuntimeError):
        service.sync_payment_by_id("p1")
    assert order == ["names", "get"]


def test_save_writes_only_changed_rows_in_one_commit(monkeypatch):
    kept, mine, theirs = str(uuid4()), str(uuid4()), str(uuid4())
    world = SaveWorld(monkeypatch, saved={ACCOUNT_B: kept})
    db = MagicMock()
    ra.save_receiving_accounts(
        db,
        uuid4(),
        ra.ReceivingAccountsChoice(
            rows={ACCOUNT_A: mine, ACCOUNT_B: kept},
            originals={ACCOUNT_A: "", ACCOUNT_B: kept},
            cash=theirs,
            cash_original="",
        ),
        listed={ACCOUNT_A: sub_account(ACCOUNT_A)},
    )
    assert [key for key, _ in world.writes] == [ra.MAP_SETTING_KEY, ra.CASH_SETTING_KEY]
    assert world.writes[0][1] == {ACCOUNT_A: mine, ACCOUNT_B: kept}
    db.commit.assert_called_once()


def test_a_row_someone_else_changed_is_refused_not_overwritten(monkeypatch):
    theirs, mine = str(uuid4()), str(uuid4())
    world = SaveWorld(monkeypatch, saved={ACCOUNT_A: theirs})
    with pytest.raises(ra.ReceivingAccountSettingsError, match="someone else"):
        world.save(
            {ACCOUNT_A: mine},
            listed=[sub_account(ACCOUNT_A)],
            originals={ACCOUNT_A: ""},  # the page showed it empty
        )
    assert world.writes == []


def test_a_row_that_was_not_changed_does_not_clear_someone_elses_entry(monkeypatch):
    theirs = str(uuid4())
    world = SaveWorld(monkeypatch, saved={ACCOUNT_A: theirs})
    # The page showed it empty and still posts empty: no change, entry stays.
    world.save(
        {ACCOUNT_A: ""}, listed=[sub_account(ACCOUNT_A)], originals={ACCOUNT_A: ""}
    )
    assert world.writes == []


def test_cash_changed_by_someone_else_is_refused(monkeypatch):
    world = SaveWorld(monkeypatch, cash=str(uuid4()))
    with pytest.raises(ra.ReceivingAccountSettingsError, match="cash"):
        world.save({}, cash=str(uuid4()), cash_original="")
    assert world.writes == []


def test_held_account_ids_pass_the_known_account_check(monkeypatch):
    world = SaveWorld(monkeypatch)
    bank = str(uuid4())
    with pytest.raises(ra.ReceivingAccountSettingsError, match="not a known"):
        world.save({ACCOUNT_A: bank}, listed=[])
    world.save({ACCOUNT_A: bank}, listed=[], known=[ACCOUNT_A])
    assert world.writes == [(ra.MAP_SETTING_KEY, {ACCOUNT_A: bank})]


def test_inactive_accounts_are_kept_and_a_stray_full_number_is_never_read():
    c = client()
    full = "0123456789012"
    items = [
        {"id": ACCOUNT_A, "name": "Open", "is_active": True, "account_last4": "1111"},
        {
            "id": ACCOUNT_B,
            "name": "Closed",
            "is_active": False,
            "account_number": full,
        },
    ]
    c._request = lambda *a, **k: {"items": items}  # type: ignore[method-assign]
    got = {a.id: a for a in c.get_collection_accounts()}
    assert got[ACCOUNT_A].is_active and not got[ACCOUNT_B].is_active
    assert got[ACCOUNT_B].account_last4 is None  # never derived from a number
    assert full not in repr(got)


def test_collection_account_parser_has_no_account_number_handling():
    import inspect

    from app.services.dotmac_sub import client as module

    assert "account_number" not in inspect.getsource(module._parse_collection_account)


def test_unknown_name_posted_receipt_is_not_treated_as_settings_routed():
    """N1: a Paystack-rule receipt must raise the correction error whether or
    not the channel list loaded."""
    service = resolver("Paystack")
    service._payment_channel_names = {}  # list failed
    assert (
        service._bank_chosen_by_settings("channel", "NGN", payment=payment()) is False
    )


def test_saving_logs_each_changed_key_after_the_commit(monkeypatch):
    from app.services import domain_settings

    logged = []
    monkeypatch.setattr(
        domain_settings, "_log_setting_change", lambda **kw: logged.append(kw["key"])
    )
    world = SaveWorld(monkeypatch)
    world.save(
        {ACCOUNT_A: str(uuid4())}, cash=str(uuid4()), listed=[sub_account(ACCOUNT_A)]
    )
    assert logged == [ra.MAP_SETTING_KEY, ra.CASH_SETTING_KEY]
