"""Database clashes while payouts settle, proved on real PostgreSQL.

Several notices for one organisation arrive together, the claimants are also
approvers, and returns arrive beside successes. A clash the database stops
(deadlock, serialization failure, lock timeout) undoes the whole settlement and
is delivered again; it is never stored as a result.

The number of repetitions of the two collision cases is read from
``PAYOUT_CLASH_REPS`` (default small, so the suite stays quick).
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import psycopg
import pytest
import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models.expense.expense_claim import ExpenseClaim, ExpenseClaimStatus
from app.models.finance.payments.payment_intent import (
    PaymentIntent,
    PaymentIntentStatus,
)
from app.models.finance.payments.payment_webhook import PaymentWebhook
from app.models.people.hr.employee import Employee
from app.services.common.db_clash import is_db_clash
from app.services.expense.expense_posting_adapter import ExpensePostingAdapter
from app.services.expense.expense_service import ExpenseService
from app.services.finance.payments import webhook_service
from app.services.finance.payments.payment_service import PaymentService
from app.services.finance.payments.webhook_service import WebhookService
from tests.integration.test_expense_payout_ledger_pg import (  # noqa: F401
    _bypass,
    _journals,
    _net,
    ledger as _ledger_fixture,
)
from tests.integration.test_expense_payout_recording_pg import (  # noqa: F401
    real_world as _real_world_fixture,
)
from tests.integration.test_expense_payout_review_pg import (
    _AcceptingSignature,
    _ok,
)
from tests.integration.test_expense_payout_single_pg import (
    CONFIG,
    _fill,
    _intents,
    _run_together,
)

pytestmark = pytest.mark.integration

S = PaymentIntentStatus
REPS = int(os.environ.get("PAYOUT_CLASH_REPS", "3"))
BATCH = 12
FEE_KOBO = 5000


@pytest.fixture
def ledger(_ledger_fixture, monkeypatch):  # noqa: F811
    monkeypatch.setattr(webhook_service, "PaystackClient", _AcceptingSignature)
    return _ledger_fixture


def _report(line: str) -> None:
    """Append a result line to the file named by PAYOUT_CLASH_REPORT, if any."""
    target = os.environ.get("PAYOUT_CLASH_REPORT")
    if target:
        with open(target, "a") as handle:
            handle.write(line + "\n")


def _clash(sqlstate: str = "40P01") -> OperationalError:
    cls = {
        "40P01": psycopg.errors.DeadlockDetected,
        "40001": psycopg.errors.SerializationFailure,
        "55P03": psycopg.errors.LockNotAvailable,
    }[sqlstate]
    return OperationalError("statement", {}, cls("stopped by the database"))


# ---------------------------------------------------------------------------
# Building many claims, each with a sent payout
# ---------------------------------------------------------------------------


def _employees(world, count: int) -> list[uuid.UUID]:
    ids = []
    with world.sessions() as db:
        _bypass(db)
        db.execute(sa.text("SET LOCAL session_replication_role = 'replica'"))
        for _ in range(count):
            employee = _fill(
                Employee,
                organization_id=world.org_id,
                person_id=uuid.uuid4(),
                employee_code=f"E-{uuid.uuid4().hex[:8]}",
                personal_email=f"p-{uuid.uuid4().hex[:8]}@example.test",
            )
            db.add(employee)
            db.flush()
            ids.append(employee.employee_id)
        db.commit()
    return ids


def _sent_payouts(
    world, claimants: list[uuid.UUID], approvers: list[uuid.UUID]
) -> list[tuple[uuid.UUID, uuid.UUID, str, str]]:
    """One APPROVED claim and one PROCESSING payout each; returns their keys."""
    with world.sessions() as db:
        _bypass(db)
        creator = db.scalar(
            select(ExpenseClaim.created_by_id).where(
                ExpenseClaim.claim_id == world.claim_id
            )
        )
    made = []
    with world.sessions() as db:
        _bypass(db)
        db.execute(sa.text("SET LOCAL session_replication_role = 'replica'"))
        for employee_id, approver_id in zip(claimants, approvers, strict=True):
            claim = _fill(
                ExpenseClaim,
                organization_id=world.org_id,
                employee_id=employee_id,
                approver_id=approver_id,
                created_by_id=creator,
                claim_number=f"CLM-{uuid.uuid4().hex[:8]}",
                status=ExpenseClaimStatus.APPROVED,
                net_payable_amount=Decimal("5000.00"),
                currency_code="NGN",
                recipient_bank_code="058",
                recipient_account_number="0123456789",
                source_system="sub",
                source_reference=f"sub-{uuid.uuid4().hex[:8]}",
            )
            claim.recipient_account_number_encrypted = None
            db.add(claim)
            db.flush()
            reference = f"EXP-{uuid.uuid4().hex[:12]}"
            code = f"TRF_{uuid.uuid4().hex[:10]}"
            intent = _fill(
                PaymentIntent,
                organization_id=world.org_id,
                paystack_reference=reference,
                direction="OUTBOUND",
                source_type="EXPENSE_CLAIM",
                source_id=claim.claim_id,
                amount=Decimal("5000.00"),
                currency_code="NGN",
                email="payee@example.test",
                status=S.PROCESSING,
                transfer_code=code,
                transfer_recipient_code="RCP_x",
                bank_account_id=world.ids["bank"],
                intent_metadata={},
            )
            db.add(intent)
            db.flush()
            made.append((claim.claim_id, intent.intent_id, reference, code))
        db.commit()
    return made


def _delivery(world, event: str, reference: str, code: str, **extra: Any):
    import hashlib
    import hmac
    import json

    data = {
        "reference": reference,
        "transfer_code": code,
        "amount": 500000,
        "currency": "NGN",
        **extra,
    }
    body = json.dumps({"event": event, "data": data}).encode()
    signature = hmac.new(b"wh_test", body, hashlib.sha512).hexdigest()

    def job(db: Session) -> str:
        hook = WebhookService(db).process_webhook(event, data, CONFIG, body, signature)
        return hook.status.value

    return job


def _success(world, reference: str, code: str):
    return _delivery(world, "transfer.success", reference, code, fee=FEE_KOBO)


def _return(world, reference: str, code: str):
    return _delivery(world, "transfer.reversed", reference, code, reason="returned")


def _states(world, claim_ids: list[uuid.UUID]) -> dict[uuid.UUID, tuple]:
    with world.sessions() as db:
        _bypass(db)
        claims = {
            c.claim_id: c
            for c in db.scalars(
                select(ExpenseClaim).where(ExpenseClaim.claim_id.in_(claim_ids))
            )
        }
        intents = {
            i.source_id: i
            for i in db.scalars(
                select(PaymentIntent).where(PaymentIntent.source_id.in_(claim_ids))
            )
        }
        return {
            cid: (
                claims[cid].status,
                claims[cid].reimbursement_journal_id,
                intents[cid].status,
                dict(intents[cid].gateway_response or {}),
            )
            for cid in claim_ids
        }


def _wrong_records(world, claim_ids: list[uuid.UUID]) -> list[str]:
    """Records that must never exist, whatever the timing."""
    wrong = []
    for claim_status, journal, intent_status, response in _states(
        world, claim_ids
    ).values():
        if response.get("needs_finance") or response.get("reversal_needs_finance"):
            wrong.append("flagged")
        if claim_status == ExpenseClaimStatus.PAID and journal is None:
            wrong.append("paid without a journal")
        if intent_status == S.COMPLETED and claim_status != ExpenseClaimStatus.PAID:
            wrong.append("sent but claim not paid")
    return wrong


def _deliver_all(world, jobs: list) -> tuple[int, int]:
    """Run the jobs together, then redeliver clashes. Returns (clashes, other)."""
    clashes = 0
    pending = jobs
    for _ in range(8):
        results = _run_together(world, pending)
        retry = []
        for job, result in zip(pending, results, strict=True):
            if isinstance(result, BaseException):
                if not is_db_clash(result):
                    raise AssertionError(f"not a clash: {result!r}") from result
                clashes += 1
                retry.append(job)
        if not retry:
            return clashes, 0
        pending = retry
    raise AssertionError("a delivery kept clashing")


# ---------------------------------------------------------------------------
# The two collision cases
# ---------------------------------------------------------------------------


def _warm(world) -> None:
    """Settle one payout alone, so the journal numbering row already exists."""
    _, _, reference, code = _one_payout(world)
    _ok(_run_together(world, [_success(world, reference, code)])[0])


def test_successes_where_claimants_are_also_approvers(ledger):
    world = ledger
    _warm(world)
    outcomes = {"clashes": 0, "wrong": 0}
    for _ in range(REPS):
        people = _employees(world, BATCH)
        approvers = people[1:] + people[:1]  # each claimant approves another claim
        made = _sent_payouts(world, people, approvers)
        claim_ids = [m[0] for m in made]
        jobs = [_success(world, ref, code) for _, _, ref, code in made]

        results = _run_together(world, jobs)
        # Whatever the timing, nothing wrong is recorded in between.
        assert _wrong_records(world, claim_ids) == []
        outcomes["clashes"] += sum(
            1 for r in results if isinstance(r, BaseException) and is_db_clash(r)
        )
        for r in results:
            assert not isinstance(r, BaseException) or is_db_clash(r), repr(r)
        redo = [
            j
            for j, r in zip(jobs, results, strict=True)
            if isinstance(r, BaseException)
        ]
        if redo:
            _deliver_all(world, redo)

        assert _wrong_records(world, claim_ids) == []
        for state in _states(world, claim_ids).values():
            assert state[0] == ExpenseClaimStatus.PAID
            assert state[1] is not None
            assert state[2] == S.COMPLETED
    _report(f"successes reps={REPS} batch={BATCH} {outcomes}")


def test_successes_and_returns_together_with_one_approver(ledger):
    world = ledger
    _warm(world)
    outcomes = {"clashes": 0}
    for _ in range(REPS):
        approver = _employees(world, 1)[0]
        people = _employees(world, BATCH)
        made = _sent_payouts(world, people, [approver] * BATCH)
        first, second = made[: BATCH // 2], made[BATCH // 2 :]
        for _, _, ref, code in first:  # these are paid first, one at a time
            _ok(_run_together(world, [_success(world, ref, code)])[0])
        claim_ids = [m[0] for m in made]
        jobs = [_return(world, ref, code) for _, _, ref, code in first] + [
            _success(world, ref, code) for _, _, ref, code in second
        ]
        results = _run_together(world, jobs)
        assert _wrong_records(world, claim_ids) == []
        outcomes["clashes"] += sum(
            1 for r in results if isinstance(r, BaseException) and is_db_clash(r)
        )
        for r in results:
            assert not isinstance(r, BaseException) or is_db_clash(r), repr(r)
        redo = [
            j
            for j, r in zip(jobs, results, strict=True)
            if isinstance(r, BaseException)
        ]
        if redo:
            _deliver_all(world, redo)

        states = _states(world, claim_ids)
        for cid, *_ in first:
            claim_status, journal, intent_status, response = states[cid]
            assert claim_status == ExpenseClaimStatus.APPROVED
            assert journal is None
            assert intent_status == S.REVERSED
            assert response["reversal_posting_pending"] is False
        for cid, *_ in second:
            claim_status, journal, intent_status, _ = states[cid]
            assert claim_status == ExpenseClaimStatus.PAID
            assert journal is not None
            assert intent_status == S.COMPLETED
        assert _wrong_records(world, claim_ids) == []
    _report(f"returns reps={REPS} batch={BATCH} {outcomes}")


# ---------------------------------------------------------------------------
# A clash is undone as a whole, never stored as a result
# ---------------------------------------------------------------------------


def _one_payout(world) -> tuple[uuid.UUID, uuid.UUID, str, str]:
    person = _employees(world, 2)
    return _sent_payouts(world, [person[0]], [person[1]])[0]


def _webhooks(world, reference: str) -> list[PaymentWebhook]:
    with world.sessions() as db:
        _bypass(db)
        return list(
            db.scalars(
                select(PaymentWebhook).where(
                    PaymentWebhook.paystack_reference == reference
                )
            )
        )


class _Raising:
    def __init__(self, target, name, error):
        self.target, self.name, self.error = target, name, error
        self.calls = 0

    def __call__(self, *_a, **_k):
        self.calls += 1
        raise self.error


def _patch_clash(monkeypatch, where: str, sqlstate: str = "40P01"):
    error = _clash(sqlstate)
    if where == "mark_paid_replaced":
        replaced = RuntimeError("replaced by the handler")
        replaced.__cause__ = error
        monkeypatch.setattr(
            ExpenseService, "mark_paid", _Raising(ExpenseService, "mark_paid", replaced)
        )
    elif where == "reimbursement_posting":
        monkeypatch.setattr(
            ExpensePostingAdapter,
            "post_expense_reimbursement",
            staticmethod(_Raising(None, "", error)),
        )
    elif where == "fee_posting":
        monkeypatch.setattr(
            ExpensePostingAdapter,
            "post_transfer_fee",
            staticmethod(_Raising(None, "", error)),
        )
    elif where == "ledger_post":
        from app.services.finance.gl.ledger_posting import LedgerPostingService

        monkeypatch.setattr(
            LedgerPostingService,
            "post_journal_entry",
            staticmethod(_Raising(None, "", error)),
        )
    elif where == "ledger_hook":
        import app.services.hooks as hooks

        monkeypatch.setattr(hooks, "emit_hook_event", _Raising(None, "", error))
    else:
        raise AssertionError(where)


@pytest.mark.parametrize("sqlstate", ["40P01", "40001", "55P03"])
@pytest.mark.parametrize(
    "where",
    [
        "mark_paid_replaced",
        "reimbursement_posting",
        "fee_posting",
        "ledger_post",
        "ledger_hook",
    ],
)
def test_a_clash_during_settlement_undoes_it_all_and_is_delivered_again(
    ledger, monkeypatch, where, sqlstate
):
    world = ledger
    claim_id, intent_id, reference, code = _one_payout(world)
    _patch_clash(monkeypatch, where, sqlstate)

    result = _run_together(world, [_success(world, reference, code)])[0]
    assert isinstance(result, BaseException)
    assert is_db_clash(result)
    claim_status, journal, intent_status, response = _states(world, [claim_id])[
        claim_id
    ]
    assert claim_status == ExpenseClaimStatus.APPROVED
    assert journal is None
    assert intent_status == S.PROCESSING
    assert "needs_finance" not in response
    assert _webhooks(world, reference) == []
    assert _journals(world) == []

    monkeypatch.undo()
    monkeypatch.setattr(webhook_service, "PaystackClient", _AcceptingSignature)
    assert _ok(_run_together(world, [_success(world, reference, code)])[0]) == (
        "PROCESSED"
    )
    claim_status, journal, intent_status, response = _states(world, [claim_id])[
        claim_id
    ]
    assert (claim_status, intent_status) == (ExpenseClaimStatus.PAID, S.COMPLETED)
    assert journal is not None
    assert _wrong_records(world, [claim_id]) == []


@pytest.mark.parametrize("where", ["reversal_posting", "fee_reversal_posting"])
def test_a_clash_during_a_return_undoes_it_all(ledger, monkeypatch, where):
    world = ledger
    claim_id, intent_id, reference, code = _one_payout(world)
    _ok(_run_together(world, [_success(world, reference, code)])[0])
    before = len(_journals(world))

    method = {
        "reversal_posting": "post_expense_reimbursement_reversal",
        "fee_reversal_posting": "post_transfer_fee_reversal",
    }[where]
    monkeypatch.setattr(
        ExpensePostingAdapter,
        method,
        staticmethod(_Raising(None, "", _clash())),
    )
    result = _run_together(world, [_return(world, reference, code)])[0]
    assert isinstance(result, BaseException) and is_db_clash(result)
    claim_status, journal, intent_status, response = _states(world, [claim_id])[
        claim_id
    ]
    assert claim_status == ExpenseClaimStatus.PAID
    assert intent_status == S.COMPLETED
    assert "reversal_posting_pending" not in response
    assert len(_journals(world)) == before
    assert len(_webhooks(world, reference)) == 1  # only the success notice

    monkeypatch.undo()
    monkeypatch.setattr(webhook_service, "PaystackClient", _AcceptingSignature)
    assert _ok(_run_together(world, [_return(world, reference, code)])[0]) == (
        "PROCESSED"
    )
    claim_status, journal, intent_status, response = _states(world, [claim_id])[
        claim_id
    ]
    assert (claim_status, intent_status) == (ExpenseClaimStatus.APPROVED, S.REVERSED)
    assert response["reversal_posting_pending"] is False
    assert all(v == 0 for v in _net(world).values())


def test_a_clash_in_the_poller_is_not_a_failed_poll(ledger, monkeypatch):
    world = ledger
    claim_id, intent_id, reference, code = _one_payout(world)
    monkeypatch.setattr(
        PaymentService, "poll_transfer_status", _Raising(None, "", _clash())
    )

    def poll(db: Session) -> Any:
        return PaymentService(db, world.org_id).reconcile_stuck_transfer(
            intent_id, CONFIG
        )

    result = _run_together(world, [poll])[0]
    assert isinstance(result, BaseException) and is_db_clash(result)
    (row,) = [i for i in _intents(world) if i.intent_id == intent_id]
    assert row.status == S.PROCESSING
    assert row.poll_count == 0
    assert not row.last_poll_error


def test_a_clash_rolls_back_one_intent_in_the_task_and_is_tried_again(
    ledger, monkeypatch
):
    import app.db
    from app import tenant_catalog
    from app.tasks import expense as expense_tasks

    world = ledger
    people = _employees(world, 4)
    made = _sent_payouts(world, people[:2], people[2:])
    claim_ids = [m[0] for m in made]
    for _, _intent, ref, code in made:
        world.provider.sent[ref] = type(
            "R",
            (),
            {
                "status": "success",
                "transfer_code": code,
                "reference": ref,
                "amount": 500000,
                "currency": "NGN",
                "recipient_code": "RCP_x",
                "reason": None,
                "fee": None,
                "completed_at": None,
            },
        )()
    with world.sessions() as db:
        _bypass(db)
        db.execute(
            sa.update(PaymentIntent)
            .where(PaymentIntent.organization_id == world.org_id)
            .values(created_at=datetime(2026, 1, 1, tzinfo=UTC))
        )
        db.commit()

    real = PaymentService.reconcile_stuck_transfer
    first_intent = made[0][1]
    state = {"clash": True}

    def reconcile(self, intent_id, config, **kwargs):
        if intent_id == first_intent and state["clash"]:
            raise _clash()
        return real(self, intent_id, config, **kwargs)

    monkeypatch.setattr(PaymentService, "reconcile_stuck_transfer", reconcile)
    monkeypatch.setattr(app.db, "SessionLocal", world.sessions)
    monkeypatch.setattr(tenant_catalog, "organization_ids", lambda **_k: [world.org_id])

    result = expense_tasks.poll_stuck_expense_transfers()
    assert len(result["errors"]) == 1
    states = _states(world, claim_ids)
    assert states[made[0][0]][2] == S.PROCESSING
    assert states[made[1][0]][2] == S.COMPLETED

    state["clash"] = False
    result = expense_tasks.poll_stuck_expense_transfers()
    assert result["errors"] == []
    states = _states(world, claim_ids)
    assert {s[2] for s in states.values()} == {S.COMPLETED}
    assert _wrong_records(world, claim_ids) == []


# ---------------------------------------------------------------------------
# A statement that waits past its timeout is a clash too
# ---------------------------------------------------------------------------


def test_a_notice_that_waits_on_a_held_row_lock_until_the_timeout_records_nothing(
    ledger,
):
    import threading

    world = ledger
    claim_id, intent_id, reference, code = _one_payout(world)
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with world.sessions() as db:
            _bypass(db)
            db.execute(
                select(ExpenseClaim.claim_id)
                .where(ExpenseClaim.claim_id == claim_id)
                .with_for_update()
            ).all()
            held.set()
            release.wait(timeout=30)
            db.rollback()

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(timeout=15)

    inner = _success(world, reference, code)

    def short_timeout(db: Session) -> str:
        db.execute(sa.text("SET LOCAL statement_timeout = '700ms'"))
        return inner(db)

    try:
        result = _run_together(world, [short_timeout])[0]
    finally:
        release.set()
        thread.join(timeout=15)

    assert isinstance(result, BaseException)
    assert is_db_clash(result)
    claim_status, journal, intent_status, response = _states(world, [claim_id])[
        claim_id
    ]
    assert claim_status == ExpenseClaimStatus.APPROVED
    assert journal is None
    assert intent_status == S.PROCESSING
    assert "needs_finance" not in response
    assert _webhooks(world, reference) == []
    assert _journals(world) == []

    assert _ok(_run_together(world, [_success(world, reference, code)])[0]) == (
        "PROCESSED"
    )
    claim_status, journal, intent_status, _ = _states(world, [claim_id])[claim_id]
    assert (claim_status, intent_status) == (ExpenseClaimStatus.PAID, S.COMPLETED)
    assert journal is not None
    assert _wrong_records(world, [claim_id]) == []


# ---------------------------------------------------------------------------
# The check button leaves nothing half saved when the database stops it
# ---------------------------------------------------------------------------


def _check_button(world, claim_id: uuid.UUID):
    from types import SimpleNamespace

    from app.web.finance.payments import reimburse_expense_reset_intent

    def job(db: Session) -> Any:
        auth = SimpleNamespace(organization_id=world.org_id)
        return reimburse_expense_reset_intent(
            str(claim_id), reason=None, force=False, auth=auth, db=db
        )

    return _ok(_run_together(world, [job])[0])


@pytest.mark.parametrize(
    "where",
    [
        "mark_paid_replaced",
        "reimbursement_posting",
        "fee_posting",
        "ledger_post",
        "ledger_hook",
    ],
)
def test_the_check_button_leaves_nothing_half_saved_on_a_clash_in_a_success(
    ledger, monkeypatch, where
):
    from types import SimpleNamespace

    world = ledger
    claim_id, intent_id, reference, code = _one_payout(world)
    world.provider.sent[reference] = SimpleNamespace(
        status="success",
        transfer_code=code,
        reference=reference,
        amount=500000,
        currency="NGN",
        recipient_code="RCP_x",
        reason=None,
        fee=FEE_KOBO,
        completed_at=None,
    )
    with monkeypatch.context() as clashing:
        _patch_clash(clashing, where)
        response = _check_button(world, claim_id)
    assert "error=" in response.headers["location"]
    claim_status, journal, intent_status, response_data = _states(world, [claim_id])[
        claim_id
    ]
    assert claim_status == ExpenseClaimStatus.APPROVED
    assert journal is None
    assert intent_status == S.PROCESSING
    assert "needs_finance" not in response_data
    assert _journals(world) == []

    response = _check_button(world, claim_id)
    assert "success=" in response.headers["location"]
    assert _wrong_records(world, [claim_id]) == []
    claim_status, journal, intent_status, _ = _states(world, [claim_id])[claim_id]
    assert (claim_status, intent_status) == (ExpenseClaimStatus.PAID, S.COMPLETED)
    assert journal is not None


@pytest.mark.parametrize("where", ["reversal_posting", "fee_reversal_posting"])
def test_the_check_button_leaves_nothing_half_saved_on_a_clash_in_a_return(
    ledger, monkeypatch, where
):
    from types import SimpleNamespace

    world = ledger
    claim_id, intent_id, reference, code = _one_payout(world)
    _ok(_run_together(world, [_success(world, reference, code)])[0])
    before = len(_journals(world))
    world.provider.sent[reference] = SimpleNamespace(
        status="reversed",
        transfer_code=code,
        reference=reference,
        amount=500000,
        currency="NGN",
        recipient_code="RCP_x",
        reason="returned",
        fee=None,
        completed_at=None,
    )
    method = {
        "reversal_posting": "post_expense_reimbursement_reversal",
        "fee_reversal_posting": "post_transfer_fee_reversal",
    }[where]
    with monkeypatch.context() as clashing:
        clashing.setattr(
            ExpensePostingAdapter, method, staticmethod(_Raising(None, "", _clash()))
        )
        response = _check_button(world, claim_id)
    assert "error=" in response.headers["location"]
    claim_status, journal, intent_status, response_data = _states(world, [claim_id])[
        claim_id
    ]
    assert claim_status == ExpenseClaimStatus.PAID
    assert journal is not None
    assert intent_status == S.COMPLETED
    assert "reversal_posting_pending" not in response_data
    assert len(_journals(world)) == before

    response = _check_button(world, claim_id)
    assert "success=" in response.headers["location"]
    claim_status, journal, intent_status, response_data = _states(world, [claim_id])[
        claim_id
    ]
    assert (claim_status, intent_status) == (ExpenseClaimStatus.APPROVED, S.REVERSED)
    assert response_data["reversal_posting_pending"] is False
    assert all(v == 0 for v in _net(world).values())
