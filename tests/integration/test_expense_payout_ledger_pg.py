"""Paying, returning and paying again, with the real ledger on PostgreSQL.

The provider stand-in remembers what it accepted. Settlement, mark-as-paid and
the journal postings are the real ones; the chart of accounts, a bank account
and an open period are created here.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.expense.expense_claim import ExpenseClaim, ExpenseClaimStatus
from app.models.expense.expense_claim_action import (
    ExpenseClaimAction,
    ExpenseClaimActionStatus,
    ExpenseClaimActionType,
)
from app.models.finance.banking.bank_account import BankAccount
from app.models.finance.gl.account import Account
from app.models.finance.gl.account_category import AccountCategory, IFRSCategory
from app.models.finance.gl.fiscal_period import FiscalPeriod, PeriodStatus
from app.models.finance.gl.fiscal_year import FiscalYear
from app.models.finance.gl.journal_entry import JournalEntry, JournalEntryLine
from app.models.finance.payments.payment_intent import (
    PaymentIntent,
    PaymentIntentStatus,
)
from app.models.person import Person
from app.services.expense.expense_posting_adapter import ExpensePostingAdapter
from app.services.expense.expense_service import ExpenseService
from app.services.finance.payments import payment_service
from app.services.finance.payments.payment_service import PaymentService
from tests.integration.test_expense_payout_recording_pg import (  # noqa: F401
    real_world as _real_world_fixture,
)
from tests.integration.test_expense_payout_single_pg import (
    CONFIG,
    _fill,
    _intents,
    _run_together,
    _sub_call,
)

pytestmark = pytest.mark.integration

S = PaymentIntentStatus
FEE_KOBO = 5000
AMOUNT = Decimal("5000.00")


def _bypass(db: Session) -> None:
    db.execute(text("SET LOCAL app.bypass_rls = 'true'"))


@pytest.fixture
def ledger(_real_world_fixture, monkeypatch):  # noqa: F811
    world = _real_world_fixture
    ids: dict[str, uuid.UUID] = {}
    with world.sessions() as db:
        _bypass(db)
        db.execute(text("SET LOCAL session_replication_role = 'replica'"))
        person = _fill(
            Person,
            organization_id=world.org_id,
            email=f"u-{uuid.uuid4().hex[:8]}@example.test",
        )
        person.id = uuid.uuid4()
        db.add(person)
        db.flush()
        db.execute(
            sa.update(ExpenseClaim)
            .where(ExpenseClaim.claim_id == world.claim_id)
            .values(created_by_id=person.id)
        )
        year = FiscalYear(
            fiscal_year_id=uuid.uuid4(),
            organization_id=world.org_id,
            year_code=f"FY{uuid.uuid4().hex[:6]}",
            year_name="Ledger Year",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
        )
        db.add(year)
        db.flush()
        period = FiscalPeriod(
            fiscal_period_id=uuid.uuid4(),
            organization_id=world.org_id,
            fiscal_year_id=year.fiscal_year_id,
            period_number=12,
            period_name="Ledger Period",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            status=PeriodStatus.OPEN,
        )
        db.add(period)
        category = AccountCategory(
            category_id=uuid.uuid4(),
            organization_id=world.org_id,
            category_code=f"CAT-{uuid.uuid4().hex[:6]}",
            category_name="Ledger Category",
            ifrs_category=IFRSCategory.EXPENSES,
            hierarchy_level=1,
            display_order=1,
        )
        db.add(category)
        db.flush()
        from app.models.finance.gl.account import AccountType, NormalBalance

        for key, code in (("payable", "2110"), ("bank_gl", "1010"), ("fee", "6100")):
            account = Account(
                account_id=uuid.uuid4(),
                organization_id=world.org_id,
                category_id=category.category_id,
                account_code=code,
                account_name=f"Ledger {key}",
                account_type=AccountType.POSTING,
                normal_balance=NormalBalance.DEBIT,
            )
            db.add(account)
            ids[key] = account.account_id
        db.flush()
        bank = _fill(
            BankAccount,
            organization_id=world.org_id,
            gl_account_id=ids["bank_gl"],
            currency_code="NGN",
        )
        db.add(bank)
        db.flush()
        ids["bank"] = bank.bank_account_id
        ids["period"] = period.fiscal_period_id
        db.commit()

    from app.services import settings_spec

    original = settings_spec.resolve_value
    values = {
        "paystack_transfers_enabled": True,
        "paystack_transfer_bank_account_id": str(ids["bank"]),
        "paystack_transfer_fee_account_id": str(ids["fee"]),
    }

    def resolve(db, domain, key, *args, **kw):
        if key in values:
            return values[key]
        return original(db, domain, key, *args, **kw)

    monkeypatch.setattr(payment_service, "resolve_value", resolve)
    monkeypatch.setattr(settings_spec, "resolve_value", resolve)
    world.ids = ids
    try:
        yield world
    finally:
        with world.sessions() as db:
            _bypass(db)
            db.execute(text("SET LOCAL session_replication_role = 'replica'"))
            db.execute(sa.delete(Person).where(Person.organization_id == world.org_id))
            db.commit()


def _journals(world) -> list[JournalEntry]:
    with world.sessions() as db:
        _bypass(db)
        return list(
            db.scalars(
                select(JournalEntry)
                .where(JournalEntry.organization_id == world.org_id)
                .order_by(JournalEntry.created_at)
            )
        )


def _net(world) -> dict[str, Decimal]:
    """Debit minus credit per account over every journal line."""
    names = {v: k for k, v in world.ids.items() if k in ("payable", "bank_gl", "fee")}
    with world.sessions() as db:
        _bypass(db)
        rows = db.execute(
            select(
                JournalEntryLine.account_id,
                sa.func.coalesce(sa.func.sum(JournalEntryLine.debit_amount), 0)
                - sa.func.coalesce(sa.func.sum(JournalEntryLine.credit_amount), 0),
            )
            .join(
                JournalEntry,
                JournalEntry.journal_entry_id == JournalEntryLine.journal_entry_id,
            )
            .where(JournalEntry.organization_id == world.org_id)
            .group_by(JournalEntryLine.account_id)
        ).all()
    return {names[a]: Decimal(n) for a, n in rows if a in names}


def _claim(world) -> ExpenseClaim:
    with world.sessions() as db:
        _bypass(db)
        claim = db.get(ExpenseClaim, world.claim_id)
        db.expunge(claim)
        return claim


def _pay(world, *, fee: bool = True) -> PaymentIntent:
    """One payout: a Sub command, then the provider's success notice."""
    world.provider.answer = "pending"
    result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert not isinstance(result, BaseException), repr(result)
    intent_id = result.payment_intent_id

    def notice(db: Session) -> None:
        svc = PaymentService(db, world.org_id)
        svc.process_successful_transfer(
            svc.get_intent_by_id(intent_id),
            datetime.now(UTC),
            {"event": "transfer.success"},
            fee_kobo=FEE_KOBO if fee else None,
        )

    outcome = _run_together(world, [notice])[0]
    assert not isinstance(outcome, BaseException), repr(outcome)
    return next(i for i in _intents(world) if i.intent_id == intent_id)


def _return(world, intent_id: uuid.UUID) -> None:
    def notice(db: Session) -> None:
        svc = PaymentService(db, world.org_id)
        svc.process_transfer_reversal(
            svc.get_intent_by_id(intent_id),
            datetime.now(UTC),
            {"event": "transfer.reversed"},
            reason="returned",
        )

    outcome = _run_together(world, [notice])[0]
    assert not isinstance(outcome, BaseException), repr(outcome)


def test_pay_return_pay_again_return_again(ledger):
    world = ledger
    first = _pay(world)
    assert first.status == S.COMPLETED
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.PAID
    assert claim.reimbursement_journal_id is not None
    assert first.fee_journal_id is not None
    assert len(_journals(world)) == 2

    _return(world, first.intent_id)
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.APPROVED
    assert claim.reimbursement_journal_id is None
    assert claim.payment_reference is None
    assert len(_journals(world)) == 4
    assert all(v == 0 for v in _net(world).values()), _net(world)

    second = _pay(world)
    assert second.intent_id != first.intent_id
    assert second.status == S.COMPLETED
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.PAID, "paying works the second time"
    assert claim.payment_reference == second.paystack_reference
    assert len(_journals(world)) == 6

    _return(world, second.intent_id)
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.APPROVED
    assert claim.reimbursement_journal_id is None
    journals = _journals(world)
    assert len(journals) == 8
    assert len({j.journal_entry_id for j in journals}) == 8
    assert all(v == 0 for v in _net(world).values()), _net(world)
    intents = _intents(world)
    assert [i.status for i in intents] == [S.REVERSED, S.REVERSED]
    for intent in intents:
        record = intent.gateway_response
        assert record["reimbursement_journal_id"]
        assert record["reimbursement_reversal_journal_id"]
        assert record["fee_journal_id"]
        assert record["fee_reversal_journal_id"]
        assert record["reversal_posting_pending"] is False
    with world.sessions() as db:
        _bypass(db)
        mark_paid = db.scalar(
            select(ExpenseClaimAction).where(
                ExpenseClaimAction.claim_id == world.claim_id,
                ExpenseClaimAction.action_type == ExpenseClaimActionType.MARK_PAID,
            )
        )
    assert mark_paid is not None
    assert mark_paid.status == ExpenseClaimActionStatus.FAILED


def test_a_returned_payout_found_later_through_the_check_button(ledger):
    world = ledger
    first = _pay(world)
    world.provider.sent[first.paystack_reference] = type(
        "R",
        (),
        {
            "status": "reversed",
            "transfer_code": first.transfer_code,
            "reference": first.paystack_reference,
            "amount": 0,
            "currency": "NGN",
            "recipient_code": "RCP_x",
            "reason": "returned by the bank",
            "fee": None,
            "completed_at": None,
        },
    )()

    def check(db: Session) -> Any:
        return PaymentService(db, world.org_id).reset_expense_payment_intent(
            world.claim_id, paystack_config=CONFIG
        )

    result = _run_together(world, [check])[0]
    assert not isinstance(result, BaseException), repr(result)
    assert result.action == "reversed"
    (intent,) = _intents(world)
    assert intent.status == S.REVERSED
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.APPROVED
    assert claim.reimbursement_journal_id is None
    assert len(_journals(world)) == 4
    assert all(v == 0 for v in _net(world).values())


def _set_period(world, status: PeriodStatus) -> None:
    with world.sessions() as db:
        _bypass(db)
        db.execute(
            sa.update(FiscalPeriod)
            .where(FiscalPeriod.fiscal_period_id == world.ids["period"])
            .values(status=status)
        )
        db.commit()


def test_a_reversal_into_a_closed_period_blocks_a_new_payout_until_it_posts(ledger):
    from fastapi import HTTPException

    world = ledger
    first = _pay(world, fee=False)
    _set_period(world, PeriodStatus.HARD_CLOSED)
    _return(world, first.intent_id)

    (intent,) = _intents(world)
    assert intent.status == S.REVERSED
    assert intent.gateway_response["reversal_posting_pending"] is True
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.APPROVED
    assert claim.reimbursement_journal_id is not None
    assert len(_journals(world)) == 1

    refused = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert isinstance(refused, HTTPException)
    assert refused.status_code == 409
    assert len(_intents(world)) == 1

    _set_period(world, PeriodStatus.OPEN)

    def retry(db: Session) -> bool:
        svc = PaymentService(db, world.org_id)
        done = []
        for intent_id in svc.find_unposted_reversal_intents(
            db, organization_id=world.org_id
        ):
            done.append(svc.retry_unposted_reversal(intent_id))
            db.commit()
        return all(done) and bool(done)

    assert _run_together(world, [retry])[0] is True
    claim = _claim(world)
    assert claim.reimbursement_journal_id is None
    assert len(_journals(world)) == 2
    assert all(v == 0 for v in _net(world).values())
    (intent,) = _intents(world)
    assert intent.gateway_response["reversal_posting_pending"] is False

    second = _pay(world, fee=False)
    assert second.status == S.COMPLETED
    assert _claim(world).status == ExpenseClaimStatus.PAID


def test_posting_after_a_return_uses_the_key_of_the_current_payout(ledger):
    """The helper the statement matcher uses finds the second journal."""
    world = ledger
    first = _pay(world, fee=False)
    first_journal = _claim(world).reimbursement_journal_id
    _return(world, first.intent_id)
    second = _pay(world, fee=False)
    second_journal = _claim(world).reimbursement_journal_id
    assert second_journal != first_journal
    batches = {j.journal_entry_id: j.posting_batch_id for j in _journals(world)}
    assert batches[second_journal] != batches[first_journal]

    def replay(db: Session) -> Any:
        claim = db.get(ExpenseClaim, world.claim_id)
        key = ExpensePostingAdapter.reimbursement_key(
            db, world.org_id, world.claim_id, claim.payment_reference
        )
        assert second.paystack_reference in key
        claim.reimbursement_journal_id = None  # not yet linked, as the matcher sees it
        db.flush()
        return ExpensePostingAdapter.post_expense_reimbursement(
            db,
            world.org_id,
            world.claim_id,
            date.today(),
            claim.created_by_id,
            bank_account_id=world.ids["bank"],
            payment_reference=claim.payment_reference,
            idempotency_key=key,
        )

    result = _run_together(world, [replay])[0]
    assert not isinstance(result, BaseException), repr(result)
    assert result.success
    # The same posting batch as the second payout's, not the first one's.
    assert result.posting_batch_id == batches[second_journal]
    assert result.posting_batch_id != batches[first_journal]


def test_a_database_error_in_mark_paid_still_saves_the_settlement(ledger, monkeypatch):
    world = ledger
    world.provider.answer = "pending"
    result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    intent_id = result.payment_intent_id

    def broken(self, org_id, claim_id, **_kw):
        self.db.execute(text("SELECT 1/0"))

    monkeypatch.setattr(ExpenseService, "mark_paid", broken)

    def notice(db: Session) -> None:
        svc = PaymentService(db, world.org_id)
        svc.process_successful_transfer(
            svc.get_intent_by_id(intent_id), datetime.now(UTC), {"event": "n"}
        )

    outcome = _run_together(world, [notice])[0]
    assert not isinstance(outcome, BaseException), repr(outcome)
    (intent,) = _intents(world)
    assert intent.status == S.COMPLETED
    assert intent.gateway_response["needs_finance"] is True
    assert _claim(world).status == ExpenseClaimStatus.APPROVED
    assert _journals(world) == []


def test_a_database_error_in_posting_still_saves_the_settlement(ledger, monkeypatch):
    world = ledger
    world.provider.answer = "pending"
    result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    intent_id = result.payment_intent_id

    def broken(*_a, **_kw):
        sess = _a[0] if _a else _kw["db"]
        sess.execute(text("SELECT 1/0"))

    monkeypatch.setattr(
        ExpensePostingAdapter, "post_expense_reimbursement", staticmethod(broken)
    )

    def notice(db: Session) -> None:
        svc = PaymentService(db, world.org_id)
        svc.process_successful_transfer(
            svc.get_intent_by_id(intent_id),
            datetime.now(UTC),
            {"event": "n"},
            fee_kobo=FEE_KOBO,
        )

    outcome = _run_together(world, [notice])[0]
    assert not isinstance(outcome, BaseException), repr(outcome)
    (intent,) = _intents(world)
    assert intent.status == S.COMPLETED
    assert _claim(world).status == ExpenseClaimStatus.PAID
    assert _claim(world).reimbursement_journal_id is None
    assert intent.fee_journal_id is not None, "the fee posted on its own"


def test_notice_and_poller_post_the_reimbursement_and_the_fee_once(ledger):
    world = ledger
    world.provider.answer = "pending"
    result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    intent_id = result.payment_intent_id
    (intent,) = _intents(world)
    sent = world.provider.sent[intent.paystack_reference]
    sent.status = "success"
    sent.fee = FEE_KOBO

    def notice(db: Session) -> None:
        svc = PaymentService(db, world.org_id)
        svc.process_successful_transfer(
            svc.get_intent_by_id(intent_id),
            datetime.now(UTC),
            {"event": "n"},
            fee_kobo=FEE_KOBO,
        )

    def poller(db: Session) -> Any:
        return PaymentService(db, world.org_id).reconcile_stuck_transfer(
            intent_id, CONFIG
        )

    for results in (
        _run_together(world, [notice, poller]),
        _run_together(world, [poller, notice]),
    ):
        for item in results:
            assert not isinstance(item, BaseException), repr(item)
    assert len(_journals(world)) == 2
    (intent,) = _intents(world)
    assert intent.status == S.COMPLETED
    assert intent.fee_journal_id is not None
    assert _claim(world).reimbursement_journal_id is not None
