"""One live payout per expense claim, proved on real PostgreSQL sessions.

Two requests for the same claim run in two threads, each with its own
session and connection. A counting stand-in replaces the payment provider, so
the assertion is on the number of transfers that would have left the system.

Both threads are held at their first look at ``payment_intent`` until both
have arrived (or a short timeout passes), so the worst interleaving is tried.

Unless a test restores it, the ledger posting done after a successful transfer
is replaced (``process_successful_transfer``) by a stand-in that takes the same
locks in the same order and records the same two facts: intent COMPLETED,
claim PAID.
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from collections.abc import Callable

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy import delete, event, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.db.session_context import tenant_scope_for_session
from app.models.expense.expense_claim import ExpenseClaim, ExpenseClaimStatus
from app.models.finance.core_org.organization import Organization
from app.models.finance.payments.payment_intent import (
    PaymentIntent,
    PaymentIntentStatus,
)
from app.models.people.hr.employee import Employee
from app.schemas.sync.sub_operational import SubExpensePaymentPayload
from app.services.expense.limit_service import ExpenseLimitService
from app.services.finance.payments import payment_service
from app.services.finance.payments.payment_service import PaymentService
from app.services.finance.payments.paystack_client import PaystackConfig
from app.services.sync.sub import expenses as sub_expenses

pytestmark = pytest.mark.integration

_REAL_SETTLE = PaymentService.process_successful_transfer

CONFIG = PaystackConfig(
    secret_key="sk_test", public_key="pk_test", webhook_secret="wh_test"
)


def _fill(model, **given):
    """Build a row with every required column set from its type."""
    import datetime as dt

    values = dict(given)
    for column in sa.inspect(model).columns:
        if column.key in values or column.nullable:
            continue
        if column.default is not None or column.server_default is not None:
            continue
        kind = column.type
        if isinstance(kind, sa.Enum):
            values[column.key] = (
                kind.enum_class(next(iter(kind.enum_class)))
                if kind.enum_class
                else kind.enums[0]
            )
        elif isinstance(kind, sa.Boolean):
            values[column.key] = False
        elif isinstance(kind, sa.DateTime):
            values[column.key] = dt.datetime(2026, 1, 1)
        elif isinstance(kind, sa.Date):
            values[column.key] = dt.date(2026, 1, 1)
        elif isinstance(kind, (sa.Integer, sa.BigInteger)):
            values[column.key] = 1
        elif isinstance(kind, sa.Numeric):
            values[column.key] = Decimal("1")
        elif isinstance(kind, sa.JSON) or "JSON" in type(kind).__name__:
            values[column.key] = {}
        elif "UUID" in type(kind).__name__.upper():
            values[column.key] = uuid.uuid4()
        else:
            values[column.key] = "x"
    return model(**values)


class Died(BaseException):
    """The process went away after the provider accepted the transfer."""


class FakeProvider:
    """Counts transfers; the answer to a transfer is chosen per test.

    It remembers every transfer it accepted, so a later look-up by reference
    finds it, and answers "not found" for a reference it never saw.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.transfer_calls: list[str] = []
        self.verify_calls: list[str] = []
        self.sent: dict[str, SimpleNamespace] = {}
        self.answer = "pending"
        self.delay = 0.4
        self.die_after_send = False
        self.empty_code = False
        self.refuse_with: str | None = None
        self.verify_raises: set[str] = set()
        self.hold: threading.Event | None = None
        self.started = threading.Event()

    def client(self, _config: Any) -> Any:
        provider = self

        class Client:
            def __enter__(self) -> Client:
                return self

            def __exit__(self, *_a: Any) -> bool:
                return False

            def resolve_account(self, **_kw: Any) -> Any:
                return SimpleNamespace(account_name="Example Payee")

            def create_transfer_recipient(self, **_kw: Any) -> Any:
                return SimpleNamespace(recipient_code=f"RCP_{uuid.uuid4().hex[:8]}")

            def initiate_transfer(self, **kw: Any) -> Any:
                from app.services.finance.payments.paystack_client import (
                    PaystackError,
                )

                with provider.lock:
                    provider.transfer_calls.append(kw["reference"])
                    answer = provider.answer
                    refuse = provider.refuse_with
                provider.started.set()
                if provider.hold is not None:
                    provider.hold.wait(timeout=20)
                time.sleep(provider.delay)  # keep the other request waiting
                if refuse:
                    raise PaystackError(refuse, status_code=400)
                record = SimpleNamespace(
                    transfer_code=(
                        "" if provider.empty_code else f"TRF_{uuid.uuid4().hex[:8]}"
                    ),
                    status=answer,
                    reference=kw["reference"],
                    amount=kw["amount"],
                    currency=kw["currency"],
                    recipient_code="RCP_x",
                    reason=None,
                    fee=None,
                    completed_at=None,
                )
                with provider.lock:
                    provider.sent[kw["reference"]] = record
                if provider.die_after_send:
                    raise Died()
                return record

            def verify_transfer(self, reference: str) -> Any:
                from app.services.finance.payments.paystack_client import (
                    PaystackError,
                )

                with provider.lock:
                    provider.verify_calls.append(reference)
                    record = provider.sent.get(reference)
                    broken = reference in provider.verify_raises
                if broken:
                    raise RuntimeError("provider exploded")
                if record is None:
                    raise PaystackError("Transfer not found", status_code=404)
                return record

        return Client()


class Gate:
    """Hold each thread at its first look at payment_intent until both arrive."""

    def __init__(self, parties: int = 2, timeout: float = 1.5) -> None:
        self.barrier = threading.Barrier(parties, timeout=timeout)
        self.seen = threading.local()

    def hook(self, state: Any) -> None:
        if not state.is_select or getattr(self.seen, "done", False):
            return
        if "payment_intent" not in str(state.statement):
            return
        self.seen.done = True
        try:
            self.barrier.wait()
        except threading.BrokenBarrierError:
            pass


@pytest.fixture
def world(engine, monkeypatch):
    yield from _build_world(engine, monkeypatch, real_settlement=False)


@pytest.fixture
def real_world(engine, monkeypatch):
    yield from _build_world(engine, monkeypatch, real_settlement=True)


def _build_world(engine, monkeypatch, *, real_settlement: bool):
    # Application sessions: autoflush off, expire on commit.
    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=True)
    org_id = uuid.uuid4()
    source_claim_id = f"sub-claim-{uuid.uuid4().hex[:8]}"
    with sessions() as setup:
        setup.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        setup.execute(text("SET LOCAL session_replication_role = 'replica'"))
        setup.add(
            Organization(
                organization_id=org_id,
                organization_code=f"PAY-{uuid.uuid4().hex[:8].upper()}",
                legal_name="Single Payout Canary",
                functional_currency_code="NGN",
                presentation_currency_code="NGN",
                fiscal_year_end_month=12,
                fiscal_year_end_day=31,
                is_active=True,
            )
        )
        setup.flush()
        employee = _fill(
            Employee,
            organization_id=org_id,
            person_id=uuid.uuid4(),
            employee_code=f"E-{uuid.uuid4().hex[:6]}",
            personal_email="payee@example.test",
        )
        setup.add(employee)
        setup.flush()
        claim = _fill(
            ExpenseClaim,
            organization_id=org_id,
            employee_id=employee.employee_id,
            approver_id=employee.employee_id,
            claim_number=f"CLM-{uuid.uuid4().hex[:8]}",
            status=ExpenseClaimStatus.APPROVED,
            net_payable_amount=Decimal("5000.00"),
            currency_code="NGN",
            recipient_bank_code="058",
            recipient_account_number="0123456789",
            source_system="sub",
            source_reference=source_claim_id,
        )
        claim.recipient_account_number_encrypted = None
        setup.add(claim)
        setup.commit()
        claim_id = claim.claim_id

    provider = FakeProvider()
    monkeypatch.setattr(payment_service, "PaystackClient", provider.client)
    monkeypatch.setattr(
        payment_service,
        "resolve_value",
        lambda _db, _domain, key, **_kw: (
            True if key == "paystack_transfers_enabled" else None
        ),
    )
    monkeypatch.setattr(
        ExpenseLimitService, "check_approver_weekly_budget", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        PaymentService, "resolve_transfer_polling_config", lambda _self: CONFIG
    )
    monkeypatch.setattr(
        sub_expenses._ExpenseSyncMixin,
        "_require_employee_by_email",
        lambda _self, _org, _email: SimpleNamespace(person_id=None),
    )

    def settle(self, intent, completed_at, gateway_response, fee_kobo=None, **_extra):
        # Same lock order as the real method: claim row, then the intent.
        self.db.execute(
            select(ExpenseClaim.claim_id)
            .where(ExpenseClaim.claim_id == intent.source_id)
            .with_for_update()
        ).first()
        locked = self.db.scalar(
            select(PaymentIntent)
            .where(PaymentIntent.intent_id == intent.intent_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        locked.status = PaymentIntentStatus.COMPLETED
        claim = self.db.get(ExpenseClaim, intent.source_id)
        claim.status = ExpenseClaimStatus.PAID
        self.db.flush()

    if not real_settlement:
        monkeypatch.setattr(PaymentService, "process_successful_transfer", settle)

    try:
        yield SimpleNamespace(
            engine=engine,
            sessions=sessions,
            org_id=org_id,
            claim_id=claim_id,
            source_claim_id=source_claim_id,
            provider=provider,
        )
    finally:
        with sessions() as cleanup:
            cleanup.execute(text("SET LOCAL app.bypass_rls = 'true'"))
            cleanup.execute(text("SET LOCAL session_replication_role = 'replica'"))
            cleanup.execute(text("SET LOCAL lock_timeout = '5s'"))
            for model in (PaymentIntent, ExpenseClaim, Employee, Organization):
                cleanup.execute(
                    delete(model).where(model.organization_id == org_id)
                    if model is not Organization
                    else delete(Organization).where(
                        Organization.organization_id == org_id
                    )
                )
            cleanup.commit()


def _run_together(world, jobs: list[Callable[[Session], Any]]) -> list[Any]:
    """Run each job in its own thread and session; return result or exception."""
    gate = Gate(parties=len(jobs))

    class GatedSession(Session):
        pass

    event.listen(GatedSession, "do_orm_execute", gate.hook)
    factory = sessionmaker(
        bind=world.engine, class_=GatedSession, autoflush=False, expire_on_commit=True
    )
    results: list[Any] = [None] * len(jobs)

    def worker(index: int, job: Callable[[Session], Any]) -> None:
        with factory() as db:
            with tenant_scope_for_session(db, world.org_id):
                try:
                    results[index] = job(db)
                    db.commit()
                except BaseException as exc:  # noqa: BLE001 - asserted by caller
                    db.rollback()
                    results[index] = exc

    threads = [
        threading.Thread(target=worker, args=(i, job), daemon=True)
        for i, job in enumerate(jobs)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert all(not t.is_alive() for t in threads), "a request blocked indefinitely"
    return results


def _no_unexpected_errors(results: list[Any]) -> None:
    """A refusal is fine. A deadlock or any other database error is not."""
    for result in results:
        if isinstance(result, BaseException):
            assert isinstance(result, HTTPException), repr(result)


def _intents(world) -> list[PaymentIntent]:
    with world.sessions() as check:
        check.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        return list(
            check.scalars(
                select(PaymentIntent)
                .where(PaymentIntent.organization_id == world.org_id)
                .order_by(PaymentIntent.created_at)
            )
        )


def _sub_call(world, command_id: uuid.UUID) -> Callable[[Session], Any]:
    def job(db: Session) -> Any:
        return sub_expenses._ExpenseSyncMixin(db).initiate_expense_payment(
            world.org_id,
            world.source_claim_id,
            SubExpensePaymentPayload(
                command_id=command_id,
                initiated_by_email="manager@example.test",
                initiated_at=datetime.now(UTC),
            ),
        )

    return job


def _page_pair(world) -> Callable[[Session], Any]:
    """Finance page: create in one request, initiate in a second one."""

    def job(db: Session) -> Any:
        svc = PaymentService(db, world.org_id)
        created = svc.create_expense_payment_intent(world.claim_id, CONFIG)
        intent_id = created.intent_id
        db.commit()
        with world.sessions() as second:
            with tenant_scope_for_session(second, world.org_id):
                try:
                    svc2 = PaymentService(second, world.org_id)
                    intent = svc2.get_intent_by_id(intent_id)
                    if intent is None or intent.status != PaymentIntentStatus.PENDING:
                        raise HTTPException(status_code=400, detail="not pending")
                    result = svc2.initiate_expense_transfer(intent, CONFIG)
                    second.commit()
                    return result
                except BaseException:
                    second.rollback()
                    raise

    return job


@pytest.mark.parametrize("answer", ["pending", "success"])
def test_same_command_id_twice_starts_one_transfer(world, answer):
    world.provider.answer = answer
    command = uuid.uuid4()
    results = _run_together(world, [_sub_call(world, command)] * 2)
    _no_unexpected_errors(results)
    assert len(world.provider.transfer_calls) == 1
    answered = [r for r in results if not isinstance(r, BaseException)]
    assert answered, results
    assert len({r.payment_intent_id for r in answered}) == 1
    assert len(_intents(world)) == 1
    assert _intents(world)[0].status == PaymentIntentStatus.PROCESSING
    for response in answered:
        assert response.payment_status in {"processing", "indeterminate"}


@pytest.mark.parametrize("answer", ["pending", "success"])
def test_two_command_ids_start_one_transfer(world, answer):
    world.provider.answer = answer
    results = _run_together(
        world, [_sub_call(world, uuid.uuid4()), _sub_call(world, uuid.uuid4())]
    )
    _no_unexpected_errors(results)
    assert len(world.provider.transfer_calls) == 1
    assert len(_intents(world)) == 1


@pytest.mark.parametrize("answer", ["pending", "success"])
def test_two_finance_page_pairs_start_one_transfer(world, answer):
    world.provider.answer = answer
    results = _run_together(world, [_page_pair(world), _page_pair(world)])
    _no_unexpected_errors(results)
    assert len(world.provider.transfer_calls) == 1
    assert len(_intents(world)) == 1


def test_repeated_command_id_after_a_notice_returns_first_state(world):
    world.provider.answer = "success"
    command = uuid.uuid4()
    first = _run_together(world, [_sub_call(world, command)])[0]
    assert first.payment_status == "processing"
    with world.sessions() as db:
        db.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        db.execute(
            sa.update(PaymentIntent)
            .where(PaymentIntent.organization_id == world.org_id)
            .values(status=PaymentIntentStatus.COMPLETED)
        )
        db.commit()
    again = _run_together(world, [_sub_call(world, command)])[0]
    assert not isinstance(again, BaseException), repr(again)
    assert again.payment_intent_id == first.payment_intent_id
    assert again.payment_status == "completed"
    assert len(world.provider.transfer_calls) == 1


def test_retry_after_a_failed_payout_still_works(world):
    world.provider.answer = "failed"
    first = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert first.payment_status == "failed" and first.retryable
    world.provider.answer = "pending"
    second = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert not isinstance(second, BaseException), repr(second)
    assert second.payment_intent_id != first.payment_intent_id
    assert second.payment_status == "processing"
    assert len(world.provider.transfer_calls) == 2


def test_retry_after_an_unsent_expired_intent_still_works(world):
    def make_stale(db: Session) -> Any:
        svc = PaymentService(db, world.org_id)
        intent = svc.create_expense_payment_intent(world.claim_id, CONFIG)
        intent.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
        return intent.intent_id

    stale_id = _run_together(world, [make_stale])[0]
    assert not isinstance(stale_id, BaseException), repr(stale_id)
    world.provider.answer = "pending"
    second = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert not isinstance(second, BaseException), repr(second)
    assert second.payment_intent_id != stale_id
    assert second.payment_status == "processing"
    by_id = {i.intent_id: i for i in _intents(world)}
    assert by_id[stale_id].status == PaymentIntentStatus.EXPIRED
    assert len(world.provider.transfer_calls) == 1


def test_a_sent_intent_past_its_expiry_is_never_expired_into_a_second_payout(world):
    world.provider.answer = "pending"
    first = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert first.payment_status == "processing"
    with world.sessions() as db:
        db.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        db.execute(
            sa.update(PaymentIntent)
            .where(PaymentIntent.organization_id == world.org_id)
            .values(expires_at=datetime.now(UTC) - timedelta(hours=1))
        )
        db.commit()
    second = _run_together(world, [_page_pair(world)])[0]
    # The page flow gets the sent intent back and cannot initiate it again.
    assert isinstance(second, HTTPException)
    assert len(world.provider.transfer_calls) == 1
    intents = _intents(world)
    assert len(intents) == 1
    assert intents[0].status == PaymentIntentStatus.PROCESSING


def test_a_success_answer_is_settled_by_the_notice_path(real_world):
    """The Sub route with the real settlement and the real mark-as-paid."""
    world = real_world
    world.provider.answer = "success"
    command = uuid.uuid4()
    first = _run_together(world, [_sub_call(world, command)])[0]
    assert not isinstance(first, BaseException), repr(first)
    assert first.payment_status == "processing"
    assert first.claim_status == "approved"
    intent_id = first.payment_intent_id

    def notice(db: Session) -> Any:
        svc = PaymentService(db, world.org_id)
        svc.process_successful_transfer(
            svc.get_intent_by_id(intent_id), datetime.now(UTC), {"event": "notice"}
        )

    assert not isinstance(_run_together(world, [notice])[0], BaseException)
    intents = _intents(world)
    assert [i.status for i in intents] == [PaymentIntentStatus.COMPLETED]
    again = _run_together(world, [_sub_call(world, command)])[0]
    assert not isinstance(again, BaseException), repr(again)
    assert again.payment_intent_id == first.payment_intent_id
    assert again.payment_status == "completed"
    assert again.claim_status == "paid"
    assert len(world.provider.transfer_calls) == 1
