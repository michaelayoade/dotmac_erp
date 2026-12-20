"""Recording a payout before sending it, proved on real PostgreSQL sessions.

The provider is a stand-in that remembers what it accepted and answers
"not found" for anything else. Each request runs in its own session and
connection with autoflush off, as the application does, and the real
settlement runs unless a test says otherwise.
"""

from __future__ import annotations

import importlib.util
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.db.session_context import tenant_scope_for_session
from app.models.expense.expense_claim import ExpenseClaim, ExpenseClaimStatus
from app.models.finance.payments.payment_intent import (
    PaymentIntent,
    PaymentIntentStatus,
)
from app.services.expense.expense_service import ExpenseService
from app.schemas.sync.sub_operational import SubExpensePaymentPayload
from app.services.finance.payments.payment_service import PaymentService
from app.services.sync.sub.expenses import _ExpenseSyncMixin
from tests.integration.test_expense_payout_single_pg import (
    CONFIG,
    Died,
    _build_world,
    _fill,
    _intents,
    _no_unexpected_errors,
    _page_pair,
    _run_together,
    _sub_call,
)

pytestmark = pytest.mark.integration

S = PaymentIntentStatus


@pytest.fixture
def real_world(engine, monkeypatch):
    from app.db import session_context

    # The parent unit conftest stubs app.rls; use the real PostgreSQL writers
    # so the tenant setting is armed for every transaction.
    spec = importlib.util.spec_from_file_location(
        "_payout_real_rls", Path(__file__).resolve().parents[2] / "app/rls.py"
    )
    assert spec is not None and spec.loader is not None
    real_rls = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real_rls)
    for name in (
        "set_current_organization_on_connection",
        "set_current_organization_sync",
    ):
        monkeypatch.setattr(session_context, name, getattr(real_rls, name))
    yield from _build_world(engine, monkeypatch, real_settlement=True)


def _in_session(world, job: Callable[[Session], Any]) -> Any:
    """Run one job in its own session in this thread; return result or error."""
    with world.sessions() as db:
        with tenant_scope_for_session(db, world.org_id):
            try:
                result = job(db)
                db.commit()
                return result
            except BaseException as exc:  # noqa: BLE001 - asserted by caller
                db.rollback()
                return exc


def _claim(world) -> ExpenseClaim:
    with world.sessions() as db:
        db.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        claim = db.get(ExpenseClaim, world.claim_id)
        db.expunge(claim)
        return claim


def _set_intents(world, **values: Any) -> None:
    with world.sessions() as db:
        db.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        db.execute(
            sa.update(PaymentIntent)
            .where(PaymentIntent.organization_id == world.org_id)
            .values(**values)
        )
        db.commit()


def _held_send(world, command: uuid.UUID | None = None):
    """Start a send in a thread and hold it inside the provider call."""
    world.provider.hold = threading.Event()
    world.provider.started.clear()
    out: list[Any] = []

    def run() -> None:
        out.extend(_run_together(world, [_sub_call(world, command or uuid.uuid4())]))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert world.provider.started.wait(timeout=15), "the send never reached the call"
    return thread, out


def _release(world, thread: threading.Thread) -> None:
    assert world.provider.hold is not None
    world.provider.hold.set()
    thread.join(timeout=60)
    assert not thread.is_alive()


def _lockable(world, intent_id: uuid.UUID) -> bool:
    """True when the claim row and the intent row can be locked without waiting."""
    with world.sessions() as db:
        db.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        db.execute(text("SET LOCAL lock_timeout = '1s'"))
        try:
            db.execute(
                select(ExpenseClaim.claim_id)
                .where(ExpenseClaim.claim_id == world.claim_id)
                .with_for_update(nowait=True)
            ).first()
            db.execute(
                select(PaymentIntent.intent_id)
                .where(PaymentIntent.intent_id == intent_id)
                .with_for_update(nowait=True)
            ).first()
            return True
        except sa.exc.OperationalError:
            return False


# ---------------------------------------------------------------------------
# 1. The process goes away after the provider accepted the transfer
# ---------------------------------------------------------------------------


def _die_after_send(world) -> uuid.UUID:
    world.provider.die_after_send = True
    result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert isinstance(result, Died)
    world.provider.die_after_send = False
    (intent,) = _intents(world)
    assert intent.status == S.INDETERMINATE
    assert intent.unresolved_since is not None
    assert len(world.provider.transfer_calls) == 1
    return intent.intent_id


def _again_by(world, how: str) -> Any:
    if how == "new_command":
        return _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    if how == "page":
        return _run_together(world, [_page_pair(world)])[0]
    raise AssertionError(how)


@pytest.mark.parametrize("how", ["new_command", "page"])
@pytest.mark.parametrize("age_hours", [0, 25])
def test_a_send_that_died_is_never_sent_again(real_world, how, age_hours):
    world = real_world
    intent_id = _die_after_send(world)
    if age_hours:
        past = datetime.now(UTC) - timedelta(hours=age_hours)
        _set_intents(world, expires_at=past, created_at=past)
    result = _again_by(world, how)
    assert len(world.provider.transfer_calls) == 1
    if not isinstance(result, BaseException):
        assert result.payment_intent_id == intent_id
    _no_unexpected_errors([result])
    assert [i.intent_id for i in _intents(world)] == [intent_id]


def test_the_reconciler_finds_the_transfer_a_died_send_made(real_world):
    world = real_world
    intent_id = _die_after_send(world)

    def reconcile(db: Session) -> Any:
        return PaymentService(db, world.org_id).resolve_indeterminate_transfer(
            intent_id, CONFIG
        )

    outcome = _run_together(world, [reconcile])[0]
    assert not isinstance(outcome, BaseException), repr(outcome)
    (intent,) = _intents(world)
    assert intent.status == S.PROCESSING
    assert intent.unresolved_since is None
    assert intent.transfer_code
    assert len(world.provider.transfer_calls) == 1


def test_a_redelivery_the_provider_refuses_is_followed_by_one_transfer(real_world):
    world = real_world
    command = uuid.uuid4()
    world.provider.die_after_send = True
    first = _run_together(world, [_sub_call(world, command)])[0]
    assert isinstance(first, Died)
    world.provider.die_after_send = False
    world.provider.refuse_with = "Insufficient balance"
    again = _run_together(world, [_sub_call(world, command)])[0]
    _no_unexpected_errors([again])
    world.provider.refuse_with = None
    other = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    _no_unexpected_errors([other])
    assert len(world.provider.transfer_calls) == 1


# ---------------------------------------------------------------------------
# 3. While a send is in the provider call
# ---------------------------------------------------------------------------


def test_no_lock_is_held_during_the_provider_call(real_world):
    world = real_world
    thread, out = _held_send(world)
    try:
        (intent,) = _intents(world)
        assert intent.status == S.INDETERMINATE
        assert intent.unresolved_since is not None
        assert _lockable(world, intent.intent_id)
    finally:
        _release(world, thread)
    assert not isinstance(out[0], BaseException), repr(out[0])
    (intent,) = _intents(world)
    assert intent.status == S.PROCESSING
    assert intent.unresolved_since is None


def test_other_requests_during_a_send_start_nothing_and_finish_quickly(real_world):
    world = real_world
    command = uuid.uuid4()
    thread, out = _held_send(world, command)
    results: list[Any] = []
    try:
        results.append(_in_session(world, _sub_call(world, command)))
        results.append(_in_session(world, _sub_call(world, uuid.uuid4())))
        results.append(_in_session(world, _page_pair(world)))
        results.append(
            _in_session(
                world,
                lambda db: PaymentService(
                    db, world.org_id
                ).reset_expense_payment_intent(
                    world.claim_id, force=True, paystack_config=CONFIG
                ),
            )
        )
        claim = _claim(world)
        results.append(
            _in_session(
                world,
                lambda db: ExpenseService(db).withdraw_approval(
                    world.org_id,
                    world.claim_id,
                    approver_id=claim.approver_id,
                    reason="changed my mind",
                ),
            )
        )
        (intent,) = _intents(world)
        assert intent.status == S.INDETERMINATE
        assert len(world.provider.transfer_calls) == 1
    finally:
        _release(world, thread)
    assert not isinstance(out[0], BaseException), repr(out[0])
    (intent,) = _intents(world)
    assert intent.status == S.PROCESSING
    assert _claim(world).status == ExpenseClaimStatus.APPROVED
    assert len(world.provider.transfer_calls) == 1


# ---------------------------------------------------------------------------
# 4. Notices between the mark and the answer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("notice", ["success", "failed", "reversed"])
def test_a_notice_between_the_mark_and_the_answer_is_kept(real_world, notice):
    world = real_world
    thread, out = _held_send(world)
    try:
        (intent,) = _intents(world)
        intent_id = intent.intent_id

        def apply(db: Session) -> None:
            svc = PaymentService(db, world.org_id)
            row = svc.get_intent_by_id(intent_id)
            now = datetime.now(UTC)
            if notice == "success":
                svc.process_successful_transfer(row, now, {"event": notice})
            elif notice == "failed":
                svc.mark_transfer_failed(row, "rejected", {"event": notice})
            else:
                svc.process_transfer_reversal(row, now, {"event": notice})

        assert not isinstance(_in_session(world, apply), BaseException)
    finally:
        _release(world, thread)
    (intent,) = _intents(world)
    expected = {
        "success": S.COMPLETED,
        "failed": S.FAILED,
        "reversed": S.REVERSED,
    }[notice]
    assert intent.status == expected
    assert intent.transfer_code, "the answer's code is still saved"
    assert len(world.provider.transfer_calls) == 1
    paid = _claim(world).status == ExpenseClaimStatus.PAID
    assert paid == (notice == "success")


# ---------------------------------------------------------------------------
# 5. Notice against poller
# ---------------------------------------------------------------------------


def _processing_intent(world) -> uuid.UUID:
    world.provider.answer = "pending"
    first = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert not isinstance(first, BaseException), repr(first)
    (intent,) = _intents(world)
    world.provider.sent[intent.paystack_reference].status = "success"
    return intent.intent_id


def _notice_job(world, intent_id: uuid.UUID) -> Callable[[Session], Any]:
    def job(db: Session) -> Any:
        svc = PaymentService(db, world.org_id)
        svc.process_successful_transfer(
            svc.get_intent_by_id(intent_id), datetime.now(UTC), {"event": "notice"}
        )

    return job


def _poller_job(world, intent_id: uuid.UUID) -> Callable[[Session], Any]:
    def job(db: Session) -> Any:
        return PaymentService(db, world.org_id).reconcile_stuck_transfer(
            intent_id, CONFIG
        )

    return job


@pytest.mark.parametrize("order", ["notice_first", "poller_first", "together"])
def test_notice_and_poller_settle_once(real_world, monkeypatch, order):
    world = real_world
    intent_id = _processing_intent(world)
    paid_calls: list[uuid.UUID] = []
    original = ExpenseService.mark_paid

    def counted(self, org_id, claim_id, **kw):
        paid_calls.append(claim_id)
        return original(self, org_id, claim_id, **kw)

    monkeypatch.setattr(ExpenseService, "mark_paid", counted)
    notice, poller = _notice_job(world, intent_id), _poller_job(world, intent_id)
    if order == "together":
        results = _run_together(world, [notice, poller])
    elif order == "notice_first":
        results = [_in_session(world, notice), _in_session(world, poller)]
    else:
        results = [_in_session(world, poller), _in_session(world, notice)]
    _no_unexpected_errors(results)
    for result in results:
        assert not isinstance(result, BaseException), repr(result)
    (intent,) = _intents(world)
    assert intent.status == S.COMPLETED
    assert _claim(world).status == ExpenseClaimStatus.PAID
    assert paid_calls == [world.claim_id]


# ---------------------------------------------------------------------------
# 6. Withdrawal against a send, both orders
# ---------------------------------------------------------------------------


def test_withdrawal_before_a_send_stops_the_send(real_world):
    world = real_world
    claim = _claim(world)
    done = _in_session(
        world,
        lambda db: ExpenseService(db).withdraw_approval(
            world.org_id,
            world.claim_id,
            approver_id=claim.approver_id,
            reason="withdrawn first",
        ),
    )
    assert not isinstance(done, BaseException), repr(done)
    result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert isinstance(result, BaseException)
    assert world.provider.transfer_calls == []
    assert _intents(world) == []


def test_withdrawal_after_the_mark_is_refused(real_world):
    world = real_world
    claim = _claim(world)
    thread, out = _held_send(world)
    try:
        refused = _in_session(
            world,
            lambda db: ExpenseService(db).withdraw_approval(
                world.org_id,
                world.claim_id,
                approver_id=claim.approver_id,
                reason="too late",
            ),
        )
        assert isinstance(refused, BaseException)
    finally:
        _release(world, thread)
    assert _claim(world).status == ExpenseClaimStatus.APPROVED
    assert len(world.provider.transfer_calls) == 1
    (intent,) = _intents(world)
    assert intent.status == S.PROCESSING


# ---------------------------------------------------------------------------
# 7. A poller batch of two against a notice
# ---------------------------------------------------------------------------


def _second_claim(world) -> tuple[uuid.UUID, str]:
    with world.sessions() as db:
        db.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        db.execute(text("SET LOCAL session_replication_role = 'replica'"))
        first = db.get(ExpenseClaim, world.claim_id)
        source = f"sub-claim-{uuid.uuid4().hex[:8]}"
        claim = _fill(
            ExpenseClaim,
            organization_id=world.org_id,
            employee_id=first.employee_id,
            approver_id=first.approver_id,
            claim_number=f"CLM-{uuid.uuid4().hex[:8]}",
            status=ExpenseClaimStatus.APPROVED,
            net_payable_amount=first.net_payable_amount,
            currency_code="NGN",
            recipient_bank_code="058",
            recipient_account_number="0123456789",
            source_system="sub",
            source_reference=source,
        )
        claim.recipient_account_number_encrypted = None
        db.add(claim)
        db.commit()
        return claim.claim_id, source


def test_a_batch_of_two_against_a_notice_does_not_deadlock(real_world):
    world = real_world
    first_id = _processing_intent(world)
    second_claim_id, second_source = _second_claim(world)
    world.provider.answer = "pending"
    second_call = _run_together(
        world,
        [
            lambda db: _ExpenseSyncMixin(db).initiate_expense_payment(
                world.org_id,
                second_source,
                SubExpensePaymentPayload(
                    command_id=uuid.uuid4(),
                    initiated_by_email="manager@example.test",
                    initiated_at=datetime.now(UTC),
                ),
            )
        ],
    )[0]
    assert not isinstance(second_call, BaseException), repr(second_call)
    by_claim = {i.source_id: i for i in _intents(world)}
    second_id = by_claim[second_claim_id].intent_id
    for intent in _intents(world):
        world.provider.sent[intent.paystack_reference].status = "success"

    def batch(db: Session) -> Any:
        svc = PaymentService(db, world.org_id)
        done = []
        for intent_id in (first_id, second_id):
            done.append(svc.reconcile_stuck_transfer(intent_id, CONFIG))
            db.commit()
        return done

    def notice_second_then_first(db: Session) -> Any:
        svc = PaymentService(db, world.org_id)
        for intent_id in (second_id, first_id):
            svc.process_successful_transfer(
                svc.get_intent_by_id(intent_id), datetime.now(UTC), {"event": "n"}
            )
            db.commit()

    results = _run_together(world, [batch, notice_second_then_first])
    _no_unexpected_errors(results)
    for result in results:
        assert not isinstance(result, BaseException), repr(result)
    assert {i.status for i in _intents(world)} == {S.COMPLETED}


# ---------------------------------------------------------------------------
# 8. Rows recorded before the mark was introduced
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("old_status", ["pending", "expired", "abandoned", "failed"])
def test_the_gate_finds_a_transfer_that_an_earlier_row_does_not_show(
    real_world, old_status
):
    world = real_world
    reference = f"EXP-OLD-{uuid.uuid4().hex[:8]}"
    claim = _claim(world)

    def seed(db: Session) -> None:
        db.add(
            _fill(
                PaymentIntent,
                organization_id=world.org_id,
                paystack_reference=reference,
                direction="OUTBOUND",
                source_type="EXPENSE_CLAIM",
                source_id=world.claim_id,
                amount=claim.net_payable_amount,
                currency_code="NGN",
                email="payee@example.test",
                status=PaymentIntentStatus[old_status.upper()],
                transfer_recipient_code="RCP_old",
                transfer_code=None,
                expires_at=datetime.now(UTC) - timedelta(hours=30),
                intent_metadata={},
            )
        )

    assert not isinstance(_in_session(world, seed), BaseException)
    world.provider.sent[reference] = SimpleNamespace(
        transfer_code="TRF_old",
        status="pending",
        reference=reference,
        amount=0,
        currency="NGN",
        recipient_code="RCP_old",
        reason=None,
        fee=None,
        completed_at=None,
    )
    result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert world.provider.transfer_calls == []
    assert len(_intents(world)) == 1
    (intent,) = _intents(world)
    assert intent.status == S.PROCESSING
    assert intent.transfer_code == "TRF_old"
    _no_unexpected_errors([result])


def test_the_gate_lets_a_clearly_unknown_reference_through(real_world):
    world = real_world
    world.provider.answer = "failed"
    first = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert first.payment_status == "failed"
    world.provider.sent.clear()  # the provider has no record of it
    _set_intents(world, transfer_code=None)  # and it never gave a code
    world.provider.answer = "pending"
    second = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert not isinstance(second, BaseException), repr(second)
    assert second.payment_status == "processing"
    assert len(world.provider.transfer_calls) == 2


# ---------------------------------------------------------------------------
# 9. A late success after the row was closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("closed", [S.EXPIRED, S.FAILED, S.ABANDONED])
def test_a_late_success_settles_a_closed_row(real_world, closed):
    world = real_world
    intent_id = _processing_intent(world)
    _set_intents(world, status=closed)
    assert not isinstance(
        _in_session(world, _notice_job(world, intent_id)), BaseException
    )
    (intent,) = _intents(world)
    assert intent.status == S.COMPLETED
    assert _claim(world).status == ExpenseClaimStatus.PAID


def test_a_late_success_beside_another_payout_changes_nothing_on_the_claim(
    real_world,
):
    world = real_world
    intent_id = _processing_intent(world)
    with world.sessions() as db:
        db.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        db.execute(
            sa.update(ExpenseClaim)
            .where(ExpenseClaim.claim_id == world.claim_id)
            .values(status=ExpenseClaimStatus.PAID, payment_reference="OTHER-REF")
        )
        db.commit()
    assert not isinstance(
        _in_session(world, _notice_job(world, intent_id)), BaseException
    )
    (intent,) = _intents(world)
    assert intent.status == S.COMPLETED
    assert intent.gateway_response["needs_finance"] is True
    claim = _claim(world)
    assert claim.status == ExpenseClaimStatus.PAID
    assert claim.payment_reference == "OTHER-REF"
    assert claim.reimbursement_journal_id is None


# ---------------------------------------------------------------------------
# 10. The tenant setting after every commit, as the application's own role
# ---------------------------------------------------------------------------


ROLE = "payout_rls_probe"


@pytest.fixture
def row_security_role(engine):
    """An ordinary role: not a superuser, not the owner, no row-security bypass.

    Granted only what a statement needs to run; row security stays in force.
    """
    with engine.connect() as admin:
        if admin.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": ROLE}):
            admin.execute(text(f"DROP OWNED BY {ROLE}"))
        admin.execute(text(f"DROP ROLE IF EXISTS {ROLE}"))
        admin.execute(text(f"CREATE ROLE {ROLE} NOLOGIN NOSUPERUSER NOBYPASSRLS"))
        schemas = admin.execute(
            text(
                "SELECT nspname FROM pg_namespace "
                "WHERE nspname NOT LIKE 'pg\\_%' AND nspname <> 'information_schema'"
            )
        ).scalars()
        for schema in list(schemas):
            admin.execute(text(f'GRANT USAGE ON SCHEMA "{schema}" TO {ROLE}'))
            admin.execute(
                text(f'GRANT ALL ON ALL TABLES IN SCHEMA "{schema}" TO {ROLE}')
            )
            admin.execute(
                text(f'GRANT ALL ON ALL SEQUENCES IN SCHEMA "{schema}" TO {ROLE}')
            )
            admin.execute(
                text(f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA "{schema}" TO {ROLE}')
            )
        admin.commit()
    try:
        yield ROLE
    finally:
        with engine.connect() as admin:
            admin.execute(text(f"DROP OWNED BY {ROLE}"))
            admin.execute(text(f"DROP ROLE IF EXISTS {ROLE}"))
            admin.commit()


def test_the_tenant_setting_survives_every_commit_of_a_send(real_world):
    world = real_world
    seen: list[str | None] = []

    def probe(db: Session) -> None:
        db.commit()
        seen.append(
            db.execute(
                text("SELECT current_setting('app.current_organization_id', true)")
            ).scalar()
        )
        db.commit()
        seen.append(
            db.execute(
                text("SELECT current_setting('app.current_organization_id', true)")
            ).scalar()
        )

    assert not isinstance(_in_session(world, probe), BaseException)
    assert seen == [str(world.org_id)] * 2
    result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    assert not isinstance(result, BaseException), repr(result)
    assert result.payment_status == "processing"


def test_a_send_runs_with_row_security_on_and_keeps_its_tenant(
    real_world, row_security_role
):
    from sqlalchemy import event

    world = real_world
    with world.sessions() as probe:
        probe.execute(text(f"SET LOCAL ROLE {row_security_role}"))
        assert probe.scalar(text("SELECT current_user")) == row_security_role
        protected = set(
            probe.scalars(
                text(
                    "SELECT n.nspname || '.' || c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.relrowsecurity"
                )
            )
        )
    assert {"expense.expense_claim", "gl.journal_entry"} <= protected

    @event.listens_for(Session, "after_begin")
    def _role(_session, _transaction, connection):  # noqa: ANN001
        connection.execute(text(f"SET LOCAL ROLE {row_security_role}"))

    try:
        result = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
        second = _run_together(world, [_sub_call(world, uuid.uuid4())])[0]
    finally:
        event.remove(Session, "after_begin", _role)
    assert not isinstance(result, BaseException), repr(result)
    assert result.payment_status == "processing"
    _no_unexpected_errors([second])
    assert len(world.provider.transfer_calls) == 1
    (intent,) = _intents(world)
    assert intent.status == S.PROCESSING


# ---------------------------------------------------------------------------
# R18: nothing commits inside the notice handlers
# ---------------------------------------------------------------------------


def test_the_notice_handlers_never_commit(real_world):
    world = real_world
    intent_id = _processing_intent(world)

    def job(db: Session) -> None:
        def refuse(*_a: Any, **_k: Any) -> None:
            raise AssertionError("commit inside the notice path")

        db.commit = refuse  # type: ignore[method-assign]
        svc = PaymentService(db, world.org_id)
        row = svc.get_intent_by_id(intent_id)
        svc.process_successful_transfer(row, datetime.now(UTC), {"event": "n"})
        svc.process_transfer_reversal(row, datetime.now(UTC), {"event": "r"})
        svc.process_transfer_reversal(row, datetime.now(UTC), {"event": "r"})
        svc.mark_transfer_failed(row, "already returned", {})
        del db.commit

    assert not isinstance(_in_session(world, job), BaseException)
    (intent,) = _intents(world)
    assert intent.status == S.REVERSED
    assert _claim(world).status == ExpenseClaimStatus.APPROVED


def test_the_poller_task_keeps_the_first_intent_when_the_second_one_fails(
    real_world, monkeypatch
):
    from app import tenant_catalog
    import app.db
    from app.tasks import expense as expense_tasks

    world = real_world
    first_id = _processing_intent(world)
    second_claim_id, second_source = _second_claim(world)
    world.provider.answer = "pending"
    created = _run_together(
        world,
        [
            lambda db: _ExpenseSyncMixin(db).initiate_expense_payment(
                world.org_id,
                second_source,
                SubExpensePaymentPayload(
                    command_id=uuid.uuid4(),
                    initiated_by_email="manager@example.test",
                    initiated_at=datetime.now(UTC),
                ),
            )
        ],
    )[0]
    assert not isinstance(created, BaseException), repr(created)
    intents = {i.source_id: i for i in _intents(world)}
    second = intents[second_claim_id]
    world.provider.sent[intents[world.claim_id].paystack_reference].status = "success"
    world.provider.verify_raises.add(second.paystack_reference)
    _set_intents(world, created_at=datetime.now(UTC) - timedelta(hours=1))

    # The unit-test configuration points the task's own session factory at
    # SQLite; give it this database and only this organization.
    monkeypatch.setattr(app.db, "SessionLocal", world.sessions)
    monkeypatch.setattr(tenant_catalog, "organization_ids", lambda **_k: [world.org_id])

    result = expense_tasks.poll_stuck_expense_transfers()

    by_id = {i.intent_id: i for i in _intents(world)}
    assert by_id[first_id].status == S.COMPLETED
    assert by_id[second.intent_id].status == S.PROCESSING
    assert result["completed"] == 1
    assert len(result["errors"]) == 1
