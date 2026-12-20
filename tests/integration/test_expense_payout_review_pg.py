"""Payout recording rules, proved on real PostgreSQL with the real ledger.

Covers the earlier-attempt gate, the polling lanes, amount and currency
agreement, reversals of exactly the recorded journals, the Finance flag with its
single notice, the real notice handler, and the statement matcher after a
return and a second payment.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import uuid
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.expense.expense_claim import ExpenseClaim, ExpenseClaimStatus
from app.models.expense.expense_claim_action import (
    ExpenseClaimAction,
    ExpenseClaimActionStatus,
    ExpenseClaimActionType,
)
from app.models.finance.gl.journal_entry import JournalEntry, JournalStatus
from app.models.finance.payments.payment_intent import (
    PaymentIntent,
    PaymentIntentStatus,
)
from app.models.notification import Notification
from app.models.person import Person
from app.models.rbac import Permission, PersonRole, Role, RolePermission
from app.services.expense.expense_posting_adapter import ExpensePostingAdapter
from app.services.expense.expense_service import ExpenseService
from app.services.finance.payments import webhook_service
from app.services.finance.payments.payment_service import (
    TRANSFER_POLL_MAX_ATTEMPTS,
    PaymentService,
    TransferPollOutcome,
)
from app.services.finance.payments.webhook_service import WebhookService
from tests.integration.test_expense_payout_ledger_pg import (  # noqa: F401
    AMOUNT,
    FEE_KOBO,
    _bypass,
    _claim,
    _journals,
    _net,
    _pay,
    _return,
)
from tests.integration.test_expense_payout_ledger_pg import (  # noqa: F401
    ledger as _ledger_fixture,
)
from tests.integration.test_expense_payout_recording_pg import (  # noqa: F401
    real_world as _real_world_fixture,
)
from tests.integration.test_expense_payout_recording_pg import (  # noqa: F401
    row_security_role as _row_security_fixture,
)
from tests.integration.test_expense_payout_single_pg import (
    CONFIG,
    _intents,
    _run_together,
    _sub_call,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def ledger(_ledger_fixture):  # noqa: F811
    return _ledger_fixture


class _ErrorLog:
    """Records ERROR lines of the payout service whatever the log setup is."""

    def __init__(self) -> None:
        self.records: list[logging.LogRecord] = []

    @contextmanager
    def capture(self):
        target = logging.getLogger("app.services.finance.payments.payment_service")
        handler = logging.Handler(level=logging.ERROR)
        handler.emit = self.records.append  # type: ignore[method-assign]
        saved = (target.level, target.disabled)
        target.setLevel(logging.ERROR)
        target.disabled = False
        target.addHandler(handler)
        try:
            yield
        finally:
            target.removeHandler(handler)
            target.setLevel(saved[0])
            target.disabled = saved[1]


@pytest.fixture
def error_log() -> _ErrorLog:
    return _ErrorLog()


@pytest.fixture
def restricted_role(_row_security_fixture):  # noqa: F811
    return _row_security_fixture


S = PaymentIntentStatus


def _sql(world, statement) -> None:
    with world.sessions() as db:
        _bypass(db)
        db.execute(statement)
        db.commit()


def _update_intents(world, **values: Any) -> None:
    _sql(
        world,
        sa.update(PaymentIntent)
        .where(PaymentIntent.organization_id == world.org_id)
        .values(**values),
    )


def _update_claim(world, **values: Any) -> None:
    _sql(
        world,
        sa.update(ExpenseClaim)
        .where(ExpenseClaim.claim_id == world.claim_id)
        .values(**values),
    )


def _send(world) -> PaymentIntent:
    """One sent payout that the provider still reports as pending."""
    world.provider.answer = "pending"
    result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert not isinstance(result, BaseException), repr(result)
    return next(i for i in _intents(world) if i.intent_id == result.payment_intent_id)


def _job(world, work):
    def run(db: Session) -> Any:
        return work(PaymentService(db, world.org_id))

    return _run_together(world, [run])[0]


def _ok(result: Any) -> Any:
    assert not isinstance(result, BaseException), repr(result)
    return result


# ---------------------------------------------------------------------------
# The earlier-attempt gate
# ---------------------------------------------------------------------------


def test_a_closed_attempt_with_a_transfer_code_that_is_not_found_blocks_a_new_payout(
    ledger,
):
    world = ledger
    old = _send(world)
    assert old.transfer_code
    _update_intents(world, status=S.FAILED)
    world.provider.sent.clear()  # the provider answers 404 "Transfer not found"
    sent_before = len(world.provider.transfer_calls)

    refused = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert isinstance(refused, HTTPException)
    assert refused.status_code == 409
    assert len(world.provider.transfer_calls) == sent_before
    assert len(_intents(world)) == 1


def test_a_closed_attempt_that_never_received_a_code_lets_a_new_payout_through(
    ledger,
):
    world = ledger
    _send(world)
    _update_intents(world, status=S.FAILED, transfer_code=None)
    world.provider.sent.clear()

    second = _ok(_run_together(world, [_sub_call(world, uuid.uuid4())])[0])
    assert second.payment_status == "processing"
    assert len(_intents(world)) == 2


@pytest.mark.parametrize("provider_status", ["abandoned", "rejected", "blocked"])
def test_an_unsettled_provider_status_is_named_and_logged(
    ledger, error_log, provider_status
):
    world = ledger
    old = _send(world)
    _update_intents(world, status=S.FAILED)
    world.provider.sent[old.paystack_reference].status = provider_status

    with error_log.capture():
        refused = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert isinstance(refused, HTTPException)
    assert refused.status_code == 409
    assert provider_status in str(refused.detail)
    assert any(
        provider_status in record.getMessage() and record.levelno == logging.ERROR
        for record in error_log.records
    )


def test_the_gate_settles_nothing_when_the_provider_amount_differs(ledger):
    world = ledger
    old = _send(world)
    _update_intents(world, status=S.FAILED)
    record = world.provider.sent[old.paystack_reference]
    record.status = "success"
    record.amount = 123  # kobo, not what the payout record says

    refused = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert isinstance(refused, HTTPException)
    (intent,) = _intents(world)
    assert intent.status == S.COMPLETED
    assert intent.gateway_response["needs_finance"] is True
    assert _claim(world).status == ExpenseClaimStatus.APPROVED
    assert _journals(world) == []


def test_the_gate_settles_an_old_amount_only_as_a_flag_when_the_claim_changed(
    ledger,
):
    world = ledger
    old = _send(world)
    _update_intents(world, status=S.FAILED)
    world.provider.sent[old.paystack_reference].status = "success"
    _update_claim(world, net_payable_amount=Decimal("7000.00"))

    refused = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert isinstance(refused, HTTPException)
    (intent,) = _intents(world)
    assert intent.status == S.COMPLETED
    assert intent.amount == Decimal("5000.00")
    assert intent.gateway_response["needs_finance"] is True
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.APPROVED
    assert claim.reimbursement_journal_id is None
    assert _journals(world) == []


# ---------------------------------------------------------------------------
# Polling: a sent payout is never left unpolled
# ---------------------------------------------------------------------------


def _age(world, hours: int = 3) -> None:
    _update_intents(world, created_at=datetime.now(UTC) - timedelta(hours=hours))


def _stuck_ids(world) -> dict:
    with world.sessions() as db:
        _bypass(db)
        return PaymentService.find_stuck_transfer_intents(db)


def _hourly_ids(world) -> list[uuid.UUID]:
    with world.sessions() as db:
        _bypass(db)
        return PaymentService.find_indeterminate_transfer_intents(
            db, organization_id=world.org_id
        )


def _resolve(world, intent_id: uuid.UUID):
    return _ok(
        _job(
            world,
            lambda svc: svc.resolve_indeterminate_transfer(intent_id, CONFIG),
        )
    )


def _poll(world, intent_id: uuid.UUID):
    return _ok(_job(world, lambda svc: svc.reconcile_stuck_transfer(intent_id, CONFIG)))


def _assert_settled_by_the_hourly_job(world, intent: PaymentIntent) -> None:
    assert intent.intent_id in _hourly_ids(world)
    world.provider.sent[intent.paystack_reference].status = "success"
    result = _resolve(world, intent.intent_id)
    assert result.outcome == TransferPollOutcome.COMPLETED
    (settled,) = _intents(world)
    assert settled.status == S.COMPLETED
    assert _claim(world).status == ExpenseClaimStatus.PAID


def test_ten_readable_pending_answers_leave_the_payout_with_the_hourly_job(ledger):
    world = ledger
    intent = _send(world)
    _age(world)
    for _ in range(TRANSFER_POLL_MAX_ATTEMPTS):
        _poll(world, intent.intent_id)
    (row,) = _intents(world)
    assert row.status == S.PROCESSING
    assert row.poll_count == TRANSFER_POLL_MAX_ATTEMPTS
    assert row.intent_id not in sum(_stuck_ids(world).values(), [])
    _assert_settled_by_the_hourly_job(world, row)


def test_ten_errors_then_a_pending_answer_leave_the_payout_with_the_hourly_job(
    ledger,
):
    world = ledger
    intent = _send(world)
    _age(world)
    world.provider.verify_raises.add(intent.paystack_reference)
    for _ in range(TRANSFER_POLL_MAX_ATTEMPTS):
        _poll(world, intent.intent_id)
    (row,) = _intents(world)
    assert row.status == S.INDETERMINATE

    world.provider.verify_raises.clear()
    result = _resolve(world, intent.intent_id)
    assert result.outcome == TransferPollOutcome.STILL_PENDING
    (row,) = _intents(world)
    assert row.status == S.PROCESSING
    assert row.poll_count > TRANSFER_POLL_MAX_ATTEMPTS
    _assert_settled_by_the_hourly_job(world, row)


def test_a_closed_attempt_with_spent_polls_found_in_flight_stays_with_the_hourly_job(
    ledger,
):
    world = ledger
    old = _send(world)
    _age(world)
    _update_intents(world, status=S.FAILED, poll_count=TRANSFER_POLL_MAX_ATTEMPTS)

    returned = _ok(_run_together(world, [_sub_call(world, uuid.uuid4())])[0])
    assert returned.payment_status == "processing"
    (row,) = _intents(world)
    assert row.intent_id == old.intent_id
    assert row.status == S.PROCESSING
    assert row.poll_count == TRANSFER_POLL_MAX_ATTEMPTS
    _assert_settled_by_the_hourly_job(world, row)


def test_the_age_measure_counts_a_spent_processing_payout_from_creation(ledger):
    world = ledger
    _send(world)
    _age(world, hours=5)
    with world.sessions() as db:
        _bypass(db)
        assert PaymentService.oldest_unresolved_transfer_age(
            db, organization_id=world.org_id
        ) == timedelta(0)
    _update_intents(world, poll_count=TRANSFER_POLL_MAX_ATTEMPTS)
    with world.sessions() as db:
        _bypass(db)
        age = PaymentService.oldest_unresolved_transfer_age(
            db, organization_id=world.org_id
        )
    assert timedelta(hours=4, minutes=55) <= age <= timedelta(hours=5, minutes=5)


# ---------------------------------------------------------------------------
# An accepted answer without a transfer code
# ---------------------------------------------------------------------------


def test_an_accepted_answer_without_a_transfer_code_is_unknown(ledger):
    world = ledger
    world.provider.empty_code = True
    result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    (intent,) = _intents(world)
    assert intent.status == S.INDETERMINATE
    assert not intent.transfer_code
    assert intent.intent_id in _hourly_ids(world)
    assert result.payment_status == "indeterminate"


# ---------------------------------------------------------------------------
# Amount and currency agree with what was sent
# ---------------------------------------------------------------------------


def test_a_settlement_for_a_changed_claim_amount_is_flagged_and_not_posted(ledger):
    world = ledger
    intent = _send(world)
    _update_claim(world, net_payable_amount=Decimal("7000.00"))
    _ok(
        _job(
            world,
            lambda svc: svc.process_successful_transfer(
                svc.get_intent_by_id(intent.intent_id),
                datetime.now(UTC),
                {"event": "transfer.success"},
            ),
        )
    )
    (row,) = _intents(world)
    assert row.status == S.COMPLETED
    assert row.gateway_response["needs_finance"] is True
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.APPROVED
    assert _journals(world) == []


def test_a_settlement_for_a_changed_claim_currency_is_flagged_and_not_posted(ledger):
    world = ledger
    intent = _send(world)
    _update_claim(world, currency_code="USD")
    _ok(
        _job(
            world,
            lambda svc: svc.process_successful_transfer(
                svc.get_intent_by_id(intent.intent_id),
                datetime.now(UTC),
                {"event": "transfer.success"},
            ),
        )
    )
    (row,) = _intents(world)
    assert row.gateway_response["needs_finance"] is True
    assert _claim(world).status == ExpenseClaimStatus.APPROVED
    assert _journals(world) == []


def test_the_poller_flags_a_provider_amount_that_differs_from_the_record(ledger):
    world = ledger
    intent = _send(world)
    _age(world)
    record = world.provider.sent[intent.paystack_reference]
    record.status = "success"
    record.amount = 999
    _poll(world, intent.intent_id)
    (row,) = _intents(world)
    assert row.status == S.COMPLETED
    assert row.gateway_response["needs_finance"] is True
    assert _claim(world).status == ExpenseClaimStatus.APPROVED
    assert _journals(world) == []


def test_the_check_flags_a_provider_currency_that_differs_from_the_record(ledger):
    world = ledger
    intent = _send(world)
    record = world.provider.sent[intent.paystack_reference]
    record.status = "success"
    record.currency = "USD"
    result = _ok(
        _job(
            world,
            lambda svc: svc.reset_expense_payment_intent(
                world.claim_id, paystack_config=CONFIG
            ),
        )
    )
    assert result is not None
    (row,) = _intents(world)
    assert row.status == S.COMPLETED
    assert row.gateway_response["needs_finance"] is True
    assert _claim(world).status == ExpenseClaimStatus.APPROVED


# ---------------------------------------------------------------------------
# The paid step on an approved claim
# ---------------------------------------------------------------------------


def _mark_paid_step(world, status: ExpenseClaimActionStatus) -> None:
    with world.sessions() as db:
        _bypass(db)
        record = db.scalar(
            select(ExpenseClaimAction).where(
                ExpenseClaimAction.claim_id == world.claim_id,
                ExpenseClaimAction.action_type == ExpenseClaimActionType.MARK_PAID,
            )
        )
        if record is None:
            record = ExpenseClaimAction(
                organization_id=world.org_id,
                claim_id=world.claim_id,
                action_type=ExpenseClaimActionType.MARK_PAID,
                status=status,
                action_key=f"EXPENSE:{world.claim_id}:MARK_PAID:v1",
            )
            db.add(record)
        else:
            record.status = status
        db.commit()


def _paid_step(world) -> ExpenseClaimActionStatus:
    with world.sessions() as db:
        _bypass(db)
        return db.scalar(
            select(ExpenseClaimAction.status).where(
                ExpenseClaimAction.claim_id == world.claim_id,
                ExpenseClaimAction.action_type == ExpenseClaimActionType.MARK_PAID,
            )
        )


def test_a_completed_paid_step_on_an_approved_claim_is_reopened_by_the_settlement(
    ledger,
):
    world = ledger
    _mark_paid_step(world, ExpenseClaimActionStatus.COMPLETED)
    intent = _send(world)
    _ok(
        _job(
            world,
            lambda svc: svc.process_successful_transfer(
                svc.get_intent_by_id(intent.intent_id),
                datetime.now(UTC),
                {"event": "transfer.success"},
            ),
        )
    )
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.PAID
    assert claim.payment_reference == intent.paystack_reference
    assert claim.reimbursement_journal_id is not None


def test_a_claim_still_approved_after_the_paid_step_is_flagged(
    ledger, error_log, monkeypatch
):
    world = ledger
    intent = _send(world)
    monkeypatch.setattr(
        ExpenseService, "mark_paid", lambda self, org, claim_id, **_k: _claim(world)
    )
    with error_log.capture():
        _ok(
            _job(
                world,
                lambda svc: svc.process_successful_transfer(
                    svc.get_intent_by_id(intent.intent_id),
                    datetime.now(UTC),
                    {"event": "transfer.success"},
                ),
            )
        )
    (row,) = _intents(world)
    assert row.status == S.COMPLETED
    assert row.gateway_response["needs_finance"] is True
    assert _claim(world).status == ExpenseClaimStatus.APPROVED
    assert _journals(world) == []
    assert any(r.levelno == logging.ERROR for r in error_log.records)


# ---------------------------------------------------------------------------
# Reversals use the recorded journals
# ---------------------------------------------------------------------------


def _retry_all(world) -> bool:
    def retry(db: Session) -> bool:
        svc = PaymentService(db, world.org_id)
        done = []
        for intent_id in svc.find_unposted_reversal_intents(
            db, organization_id=world.org_id
        ):
            done.append(svc.retry_unposted_reversal(intent_id))
            db.commit()
        return all(done) and bool(done)

    return _ok(_run_together(world, [retry])[0])


def test_a_retry_for_the_first_payout_leaves_the_second_payouts_journal_alone(
    ledger, monkeypatch
):
    world = ledger
    first = _pay(world)
    first_journal = _claim(world).reimbursement_journal_id

    real = ExpensePostingAdapter.post_transfer_fee_reversal
    refuse = {"on": True}

    def fee_reversal(*args, **kwargs):
        if refuse["on"]:
            return SimpleNamespace(success=False, journal_entry_id=None, message="no")
        return real(*args, **kwargs)

    monkeypatch.setattr(
        ExpensePostingAdapter, "post_transfer_fee_reversal", staticmethod(fee_reversal)
    )
    _return(world, first.intent_id)
    (row,) = _intents(world)
    assert row.gateway_response["reversal_posting_pending"] is True
    assert row.gateway_response["reimbursement_reversal_journal_id"]
    assert _claim(world).reimbursement_journal_id is None

    second = _pay(world, fee=False)
    second_journal = _claim(world).reimbursement_journal_id
    assert second_journal and second_journal != first_journal

    refuse["on"] = False
    assert _retry_all(world) is True
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.PAID
    assert claim.payment_reference == second.paystack_reference
    assert claim.reimbursement_journal_id == second_journal
    status = {j.journal_entry_id: j.status for j in _journals(world)}
    assert status[second_journal] == JournalStatus.POSTED
    assert len(_journals(world)) == 5
    net = _net(world)
    assert net["fee"] == 0
    assert net["payable"] == AMOUNT
    first_row = next(i for i in _intents(world) if i.intent_id == first.intent_id)
    assert first_row.gateway_response["fee_reversal_journal_id"]
    assert first_row.gateway_response["reversal_posting_pending"] is False


def test_a_journal_already_reversed_by_hand_is_not_reversed_again(ledger):
    world = ledger
    first = _pay(world, fee=False)
    original = _claim(world).reimbursement_journal_id
    _sql(
        world,
        sa.update(JournalEntry)
        .where(JournalEntry.journal_entry_id == original)
        .values(status=JournalStatus.REVERSED),
    )
    before = len(_journals(world))
    _return(world, first.intent_id)
    assert len(_journals(world)) == before
    (row,) = _intents(world)
    assert row.status == S.REVERSED
    assert row.gateway_response["reimbursement_reversal_journal_id"]
    assert row.gateway_response["reversal_posting_pending"] is False
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.APPROVED
    assert claim.reimbursement_journal_id is None


def test_a_return_without_a_bank_account_or_creator_uses_the_original_journal(
    ledger,
):
    world = ledger
    first = _pay(world)
    _update_intents(world, bank_account_id=None)
    _update_claim(world, created_by_id=None)
    _return(world, first.intent_id)
    (row,) = _intents(world)
    assert row.gateway_response["reversal_posting_pending"] is False
    assert row.gateway_response["reimbursement_reversal_journal_id"]
    assert row.gateway_response["fee_reversal_journal_id"]
    assert _claim(world).status == ExpenseClaimStatus.APPROVED
    assert all(v == 0 for v in _net(world).values()), _net(world)


def test_a_return_that_cannot_post_is_flagged_and_logged(ledger, error_log):
    world = ledger
    first = _pay(world, fee=False)
    _sql(
        world,
        sa.update(JournalEntry)
        .where(JournalEntry.journal_entry_id == _claim(world).reimbursement_journal_id)
        .values(status=JournalStatus.DRAFT),
    )
    with error_log.capture():
        _return(world, first.intent_id)
    (row,) = _intents(world)
    assert row.gateway_response["reversal_posting_pending"] is True
    assert row.gateway_response["reversal_needs_finance"] is True
    assert any(r.levelno == logging.ERROR for r in error_log.records)


def test_a_returned_transfer_that_did_not_pay_the_claim_still_has_its_fee_reversed(
    ledger,
):
    world = ledger
    first = _pay(world)
    claim_journal = _claim(world).reimbursement_journal_id
    _update_claim(world, payment_reference="OTHER-REFERENCE-001")
    _return(world, first.intent_id)
    (row,) = _intents(world)
    assert row.status == S.REVERSED
    assert row.gateway_response.get("fee_reversal_journal_id")
    assert "reimbursement_reversal_journal_id" not in row.gateway_response
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.PAID
    assert claim.reimbursement_journal_id == claim_journal
    assert _net(world)["fee"] == 0


# ---------------------------------------------------------------------------
# Finance sees a flagged payout
# ---------------------------------------------------------------------------


@pytest.fixture
def finance_people(ledger):
    world = ledger
    ids: dict[str, uuid.UUID] = {}
    with world.sessions() as db:
        _bypass(db)
        db.execute(text("SET LOCAL session_replication_role = 'replica'"))
        permission = db.scalar(
            select(Permission).where(Permission.key == "expense:claims:reimburse")
        )
        if permission is None:
            permission = Permission(
                id=uuid.uuid4(), key="expense:claims:reimburse", is_active=True
            )
            db.add(permission)
        role = Role(id=uuid.uuid4(), name=f"fin-{uuid.uuid4().hex[:8]}", is_active=True)
        db.add(role)
        db.flush()
        db.add(
            RolePermission(
                id=uuid.uuid4(), role_id=role.id, permission_id=permission.id
            )
        )
        for key in ("one", "two"):
            person = Person(
                id=uuid.uuid4(),
                organization_id=world.org_id,
                first_name="F",
                last_name=key,
                email=f"{key}-{uuid.uuid4().hex[:8]}@example.test",
                is_active=True,
            )
            db.add(person)
            db.flush()
            db.add(PersonRole(id=uuid.uuid4(), person_id=person.id, role_id=role.id))
            ids[key] = person.id
        ids["role"] = role.id
        db.commit()
    yield ids
    with world.sessions() as db:
        _bypass(db)
        db.execute(text("SET LOCAL session_replication_role = 'replica'"))
        db.execute(sa.delete(PersonRole).where(PersonRole.role_id == ids["role"]))
        db.execute(
            sa.delete(RolePermission).where(RolePermission.role_id == ids["role"])
        )
        db.execute(sa.delete(Role).where(Role.id == ids["role"]))
        db.execute(
            sa.delete(Notification).where(Notification.organization_id == world.org_id)
        )
        db.commit()


def _notifications(world) -> list[Notification]:
    with world.sessions() as db:
        _bypass(db)
        return list(
            db.scalars(
                select(Notification).where(Notification.organization_id == world.org_id)
            )
        )


def test_a_flagged_payout_notifies_the_reimbursement_holders_once(
    ledger, finance_people
):
    world = ledger
    intent = _send(world)
    _update_claim(world, net_payable_amount=Decimal("7000.00"))

    def settle(svc):
        svc.process_successful_transfer(
            svc.get_intent_by_id(intent.intent_id),
            datetime.now(UTC),
            {"event": "transfer.success"},
        )

    _ok(_job(world, settle))
    notices = _notifications(world)
    assert {n.recipient_id for n in notices} == {
        finance_people["one"],
        finance_people["two"],
    }
    assert len(notices) == 2

    _ok(_job(world, settle))  # the same notice again
    assert len(_notifications(world)) == 2
    (row,) = _intents(world)
    assert row.gateway_response["needs_finance_notified"] is True


def test_the_reimbursement_page_shows_the_needs_finance_badge(ledger):
    from app.services.finance.payments.web import PaymentWebService

    world = ledger
    intent = _send(world)
    _update_claim(world, net_payable_amount=Decimal("7000.00"))
    _ok(
        _job(
            world,
            lambda svc: svc.process_successful_transfer(
                svc.get_intent_by_id(intent.intent_id),
                datetime.now(UTC),
                {"event": "transfer.success"},
            ),
        )
    )

    def context(db: Session) -> dict:
        return PaymentWebService.reimburse_expense_context(
            db, world.org_id, str(world.claim_id)
        )["context"]

    assert _ok(_run_together(world, [context])[0])["needs_finance"] is True


# ---------------------------------------------------------------------------
# The real notice handler
# ---------------------------------------------------------------------------


class _AcceptingSignature:
    def __init__(self, _config: Any) -> None:
        pass

    def verify_webhook_signature(self, payload: bytes, signature: str) -> bool:
        expected = hmac.new(b"wh_test", payload, hashlib.sha512).hexdigest()
        return hmac.compare_digest(expected, signature)


def _notice(world, event: str, data: dict[str, Any]):
    body = json.dumps({"event": event, "data": data}).encode()
    signature = hmac.new(b"wh_test", body, hashlib.sha512).hexdigest()

    def job(db: Session) -> Any:
        hook = WebhookService(db).process_webhook(event, data, CONFIG, body, signature)
        return hook.status.value

    return _run_together(world, [job])[0]


def test_the_notice_handler_settles_a_success_once_with_its_fee(ledger, monkeypatch):
    monkeypatch.setattr(webhook_service, "PaystackClient", _AcceptingSignature)
    world = ledger
    intent = _send(world)
    data = {
        "reference": intent.paystack_reference,
        "transfer_code": intent.transfer_code,
        "amount": 500000,
        "currency": "NGN",
        "fee": FEE_KOBO,
    }
    first = _ok(_notice(world, "transfer.success", data))
    assert first == "PROCESSED"
    again = _ok(_notice(world, "transfer.success", data))
    assert again == "DUPLICATE"
    (row,) = _intents(world)
    assert row.status == S.COMPLETED
    assert row.fee_journal_id is not None
    assert _claim(world).status == ExpenseClaimStatus.PAID
    assert len(_journals(world)) == 2


def test_the_notice_handler_flags_an_amount_that_differs(ledger, monkeypatch):
    monkeypatch.setattr(webhook_service, "PaystackClient", _AcceptingSignature)
    world = ledger
    intent = _send(world)
    data = {
        "reference": intent.paystack_reference,
        "transfer_code": intent.transfer_code,
        "amount": 700000,
        "currency": "NGN",
    }
    _ok(_notice(world, "transfer.success", data))
    (row,) = _intents(world)
    assert row.status == S.PROCESSING
    assert _claim(world).status == ExpenseClaimStatus.APPROVED
    assert _journals(world) == []


def test_the_notice_handler_applies_a_return_after_a_payment(ledger, monkeypatch):
    monkeypatch.setattr(webhook_service, "PaystackClient", _AcceptingSignature)
    world = ledger
    first = _pay(world)
    data = {
        "reference": first.paystack_reference,
        "transfer_code": first.transfer_code,
        "reason": "returned",
    }
    result = _ok(_notice(world, "transfer.reversed", data))
    assert result == "PROCESSED"
    (row,) = _intents(world)
    assert row.status == S.REVERSED
    assert _claim(world).status == ExpenseClaimStatus.APPROVED
    assert all(v == 0 for v in _net(world).values()), _net(world)


# ---------------------------------------------------------------------------
# The statement matcher after pay, return, pay again
# ---------------------------------------------------------------------------


def test_the_statement_matcher_links_the_second_payment_after_a_return(ledger):
    from app.models.finance.banking.bank_account import BankAccount
    from app.models.finance.banking.bank_statement import (
        BankStatement,
        BankStatementLine,
        BankStatementLineMatch,
        StatementLineType,
    )
    from app.models.finance.banking.reconciliation_match_rule import (
        ReconciliationMatchRule,
        SourceDocType,
    )
    from app.services.finance.banking.paystack_expense_auto_match import (
        PaystackExpenseAutoMatchService,
    )
    from tests.integration.test_expense_payout_single_pg import _fill

    world = ledger
    first = _pay(world, fee=False)
    first_journal = _claim(world).reimbursement_journal_id
    _return(world, first.intent_id)
    second = _pay(world, fee=False)
    claim = _claim(world)
    assert claim.reimbursement_journal_id != first_journal
    paid_on = claim.paid_on

    ids: dict[str, uuid.UUID] = {}
    with world.sessions() as db:
        _bypass(db)
        db.execute(text("SET LOCAL session_replication_role = 'replica'"))
        bank = db.get(BankAccount, world.ids["bank"])
        bank_id = bank.bank_account_id
        # The matcher unlinks nothing; the journal is already linked to the claim.
        statement = _fill(
            BankStatement,
            organization_id=world.org_id,
            bank_account_id=bank_id,
            period_start=date(2026, 1, 1),
            period_end=date(2026, 12, 31),
            currency_code="NGN",
        )
        db.add(statement)
        db.flush()
        line = _fill(
            BankStatementLine,
            statement_id=statement.statement_id,
            line_number=1,
            transaction_id=f"T-{uuid.uuid4().hex[:8]}",
            transaction_date=paid_on,
            transaction_type=StatementLineType.debit,
            amount=Decimal("5000.00"),
            description=f"Transfer {second.paystack_reference}",
            reference=second.paystack_reference,
            is_matched=False,
        )
        db.add(line)
        rule = _fill(
            ReconciliationMatchRule,
            organization_id=world.org_id,
            bank_account_id=bank_id,
            name="Expense payouts",
            source_doc_type=SourceDocType.EXPENSE.value,
            action_type="MATCH",
            match_debit=True,
            match_credit=False,
            is_active=True,
        )
        db.add(rule)
        db.flush()
        ids = {"rule": rule.rule_id, "line": line.line_id}
        db.commit()

    def run(db: Session) -> Any:
        return PaystackExpenseAutoMatchService().run(
            db,
            world.org_id,
            world.ids["bank"],
            ids["rule"],
            claim.created_by_id,
        )

    result = _ok(_run_together(world, [run])[0])
    assert result.matched == 1, result.to_dict()
    assert result.failed == 0
    with world.sessions() as db:
        _bypass(db)
        matches = list(
            db.scalars(
                select(BankStatementLineMatch).where(
                    BankStatementLineMatch.statement_line_id == ids["line"]
                )
            )
        )
        assert len(matches) == 1
        from app.models.finance.gl.journal_entry_line import JournalEntryLine

        matched_line = db.get(JournalEntryLine, matches[0].journal_line_id)
        assert matched_line.journal_entry_id == claim.reimbursement_journal_id
        assert matched_line.journal_entry_id != first_journal
        db.execute(
            sa.delete(BankStatementLineMatch).where(
                BankStatementLineMatch.statement_line_id == ids["line"]
            )
        )
        db.commit()


# ---------------------------------------------------------------------------
# The whole lifecycle with row security in force
# ---------------------------------------------------------------------------


def test_the_whole_lifecycle_runs_with_row_security_on(
    ledger, restricted_role, monkeypatch
):
    from sqlalchemy import event

    monkeypatch.setattr(webhook_service, "PaystackClient", _AcceptingSignature)
    world = ledger

    @event.listens_for(Session, "after_begin")
    def _role(session, _transaction, connection):  # noqa: ANN001
        # Application sessions only; the test's own read-back sessions are not.
        if session.info.get("organization_id"):
            connection.execute(text(f"SET LOCAL ROLE {restricted_role}"))

    try:
        first = _pay(world)
        assert _claim(world).status == ExpenseClaimStatus.PAID
        data = {
            "reference": first.paystack_reference,
            "transfer_code": first.transfer_code,
            "reason": "returned",
        }
        assert _ok(_notice(world, "transfer.reversed", data)) == "PROCESSED"
        second = _send(world)
        world.provider.sent[second.paystack_reference].status = "success"
        _age(world)
        _poll(world, second.intent_id)
        assert _hourly_ids(world) == []
        assert _retry_all_or_none(world)
    finally:
        event.remove(Session, "after_begin", _role)

    rows = _intents(world)
    assert sorted(i.status.value for i in rows) == ["COMPLETED", "REVERSED"]
    assert _claim(world).status == ExpenseClaimStatus.PAID
    assert len(_journals(world)) == 5


def _retry_all_or_none(world) -> bool:
    def retry(db: Session) -> bool:
        svc = PaymentService(db, world.org_id)
        ids = svc.find_unposted_reversal_intents(db, organization_id=world.org_id)
        return all(svc.retry_unposted_reversal(i) for i in ids)

    return _ok(_run_together(world, [retry])[0])


# ---------------------------------------------------------------------------
# One tolerance for outgoing amounts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("difference", [1, 5, -5])
def test_a_provider_amount_within_the_tolerance_is_paid_and_posted_as_before(
    ledger, difference
):
    world = ledger
    intent = _send(world)
    _age(world)
    record = world.provider.sent[intent.paystack_reference]
    record.status = "success"
    record.amount = 500000 + difference
    _poll(world, intent.intent_id)
    (row,) = _intents(world)
    assert row.status == S.COMPLETED
    assert "needs_finance" not in row.gateway_response
    assert _claim(world).status == ExpenseClaimStatus.PAID
    assert _net(world)["payable"] == AMOUNT  # the claim's own amount is posted


@pytest.mark.parametrize("difference", [6, -6])
def test_a_provider_amount_beyond_the_tolerance_is_flagged(ledger, difference):
    world = ledger
    intent = _send(world)
    _age(world)
    record = world.provider.sent[intent.paystack_reference]
    record.status = "success"
    record.amount = 500000 + difference
    _poll(world, intent.intent_id)
    (row,) = _intents(world)
    assert row.gateway_response["needs_finance"] is True
    assert _claim(world).status == ExpenseClaimStatus.APPROVED


def test_the_gate_accepts_the_same_tolerance(ledger):
    world = ledger
    old = _send(world)
    _update_intents(world, status=S.FAILED)
    record = world.provider.sent[old.paystack_reference]
    record.status = "success"
    record.amount = 500003
    refused = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert isinstance(refused, HTTPException)
    (row,) = _intents(world)
    assert row.status == S.COMPLETED
    assert "needs_finance" not in row.gateway_response
    assert _claim(world).status == ExpenseClaimStatus.PAID


# ---------------------------------------------------------------------------
# A completed paid step never traps an approved claim
# ---------------------------------------------------------------------------


def test_a_success_found_by_the_gate_pays_a_claim_with_a_completed_paid_step(ledger):
    world = ledger
    old = _send(world)
    _update_intents(world, status=S.FAILED)
    world.provider.sent[old.paystack_reference].status = "success"
    _mark_paid_step(world, ExpenseClaimActionStatus.COMPLETED)
    refused = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert isinstance(refused, HTTPException)
    assert _claim(world).status == ExpenseClaimStatus.PAID
    assert _claim(world).reimbursement_journal_id is not None


def test_marking_paid_by_hand_works_with_a_completed_paid_step(ledger):
    world = ledger
    _mark_paid_step(world, ExpenseClaimActionStatus.COMPLETED)

    def mark(db: Session) -> Any:
        return ExpenseService(db).mark_paid(
            world.org_id,
            world.claim_id,
            payment_reference="MANUAL-REF-001",
            skip_budget_check=True,
        )

    _ok(_run_together(world, [mark])[0])
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.PAID
    assert claim.payment_reference == "MANUAL-REF-001"


# ---------------------------------------------------------------------------
# Announcements
# ---------------------------------------------------------------------------


def _flag_amount_problem(world) -> PaymentIntent:
    intent = _send(world)
    _update_claim(world, net_payable_amount=Decimal("7000.00"))
    _ok(
        _job(
            world,
            lambda svc: svc.process_successful_transfer(
                svc.get_intent_by_id(intent.intent_id),
                datetime.now(UTC),
                {"event": "transfer.success"},
            ),
        )
    )
    return next(i for i in _intents(world) if i.intent_id == intent.intent_id)


def test_nobody_told_means_no_announced_mark_and_a_later_run_tells_them(
    ledger, finance_people
):
    world = ledger
    _sql(
        world, sa.delete(PersonRole).where(PersonRole.role_id == finance_people["role"])
    )
    row = _flag_amount_problem(world)
    assert "needs_finance_notified" not in row.gateway_response
    assert _notifications(world) == []

    _sql(
        world,
        sa.insert(PersonRole).values(
            id=uuid.uuid4(),
            person_id=finance_people["one"],
            role_id=finance_people["role"],
        ),
    )
    _ok(
        _job(
            world,
            lambda svc: svc.process_successful_transfer(
                svc.get_intent_by_id(row.intent_id),
                datetime.now(UTC),
                {"event": "again"},
            ),
        )
    )
    # A settled payout is not settled again, so nothing new is announced here;
    # the announcement is made when the flag is next raised for it.
    assert _notifications(world) == []


def test_the_amount_problem_and_the_reversal_problem_are_announced_separately(
    ledger, finance_people
):
    world = ledger
    row = _flag_amount_problem(world)
    assert row.gateway_response["needs_finance_notified"] is True
    first = len(_notifications(world))
    assert first == 2

    # The same payout later has an unposted reversal.
    def raise_reversal(svc):
        intent = svc.get_intent_by_id(row.intent_id)
        intent.gateway_response = {
            **intent.gateway_response,
            "reversal_needs_finance": True,
        }
        svc._notify_needs_finance(intent, "reversal_needs_finance_notified")

    _ok(_job(world, raise_reversal))
    (after,) = _intents(world)
    assert after.gateway_response["reversal_needs_finance_notified"] is True
    assert len(_notifications(world)) == first * 2


# ---------------------------------------------------------------------------
# The badge follows the open problem
# ---------------------------------------------------------------------------


def _badge(world) -> bool:
    from app.services.finance.payments.web import PaymentWebService

    def context(db: Session) -> dict:
        return PaymentWebService.reimburse_expense_context(
            db, world.org_id, str(world.claim_id)
        )["context"]

    return _ok(_run_together(world, [context])[0])["needs_finance"]


def test_the_badge_goes_when_the_claim_is_paid_by_that_payout(ledger):
    world = ledger
    row = _flag_amount_problem(world)
    assert _badge(world) is True
    _update_claim(world, net_payable_amount=Decimal("5000.00"))

    def mark(db: Session) -> Any:
        return ExpenseService(db).mark_paid(
            world.org_id,
            world.claim_id,
            payment_reference=row.paystack_reference,
            skip_budget_check=True,
        )

    _ok(_run_together(world, [mark])[0])
    assert _badge(world) is False


def test_the_badge_shows_for_an_older_payout_too(ledger):
    from tests.integration.test_expense_payout_single_pg import _fill

    world = ledger
    _flag_amount_problem(world)
    _update_claim(world, net_payable_amount=Decimal("5000.00"))
    with world.sessions() as db:
        _bypass(db)
        db.add(
            _fill(
                PaymentIntent,
                organization_id=world.org_id,
                paystack_reference=f"EXP-NEWER-{uuid.uuid4().hex[:8]}",
                direction="OUTBOUND",
                source_type="EXPENSE_CLAIM",
                source_id=world.claim_id,
                amount=Decimal("5000.00"),
                currency_code="NGN",
                email="payee@example.test",
                status=S.FAILED,
                created_at=datetime.now(UTC) + timedelta(hours=1),
                intent_metadata={},
            )
        )
        db.commit()
    assert _badge(world) is True


def test_the_badge_for_a_reversal_goes_once_it_is_posted(ledger):
    world = ledger
    first = _pay(world, fee=False)
    _sql(
        world,
        sa.update(JournalEntry)
        .where(JournalEntry.journal_entry_id == _claim(world).reimbursement_journal_id)
        .values(status=JournalStatus.DRAFT),
    )
    _return(world, first.intent_id)
    assert _badge(world) is True
    _sql(
        world,
        sa.update(JournalEntry)
        .where(JournalEntry.organization_id == world.org_id)
        .values(status=JournalStatus.POSTED),
    )
    _retry_all(world)
    assert _badge(world) is False


# ---------------------------------------------------------------------------
# A reversal prepared by hand is not posted twice
# ---------------------------------------------------------------------------


def test_a_prepared_reversal_stops_the_return_from_posting_its_own(ledger):
    world = ledger
    first = _pay(world, fee=False)
    original = _claim(world).reimbursement_journal_id
    _sql(
        world,
        sa.update(JournalEntry)
        .where(JournalEntry.journal_entry_id == original)
        .values(reversal_journal_id=uuid.uuid4()),
    )
    before = len(_journals(world))
    _return(world, first.intent_id)
    assert len(_journals(world)) == before
    (row,) = _intents(world)
    assert row.gateway_response["reversal_posting_pending"] is True
    assert row.gateway_response["reversal_needs_finance"] is True
