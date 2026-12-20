"""Row-by-row tests of the payout recording rules, on mock sessions.

The answer tables for a send, the age rule for an unconfirmed attempt, the gate
in front of a new reference, the check button's table, and the manual
mark-paid endpoints. The real-database behaviour is in
``tests/integration/test_expense_payout_*_pg.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models.expense.expense_claim import ExpenseClaimStatus
from app.models.finance.payments.payment_intent import PaymentIntentStatus
from app.services.finance.payments.payment_service import (
    PaymentService,
    TransferOutcomeUnknown,
)
from app.services.finance.payments.paystack_client import (
    PaystackConfig,
    PaystackError,
    PaystackUnreachable,
)
from tests.finance import payout_stubs
from tests.finance.test_expense_transfer_lifecycle import (
    _claim_lock_then_nothing,
    _make_claim,
    _make_intent,
    _make_paystack_transfer_result,
    _make_paystack_verify_result,
    _org_id,
    _paystack_client_context,
)

S = PaymentIntentStatus
CFG = PaystackConfig(secret_key="sk", public_key="pk", webhook_secret="wh")


@pytest.fixture(autouse=True)
def _stubs(monkeypatch):
    payout_stubs.install(monkeypatch, PaymentService)


@pytest.fixture(autouse=True)
def _budget_gate():
    with patch(
        "app.services.expense.limit_service.ExpenseLimitService.check_approver_weekly_budget"
    ):
        yield


def _svc(db: MagicMock, org_id: uuid.UUID) -> PaymentService:
    svc = PaymentService.__new__(PaymentService)
    svc.db = db
    svc.organization_id = org_id
    return svc


def _send(
    *,
    initiate: Any = None,
    initiate_error: Exception | None = None,
    verify: Any = None,
    verify_error: Exception | None = None,
):
    """Run one send against a stand-in provider; return (intent, claim, error)."""
    org_id = _org_id()
    db = MagicMock()
    claim = _make_claim(org_id=org_id)
    intent = _make_intent(org_id=org_id, source_id=claim.claim_id)
    db.scalar.side_effect = _claim_lock_then_nothing(claim)
    cm = _paystack_client_context(
        initiate_result=initiate, verify_result=verify, verify_error=verify_error
    )
    client = cm.__enter__.return_value
    if initiate_error is not None:
        client.initiate_transfer.side_effect = initiate_error
    error: Exception | None = None
    with patch(
        "app.services.finance.payments.payment_service.PaystackClient",
        return_value=cm,
    ):
        try:
            _svc(db, org_id).initiate_expense_transfer(intent, CFG)
        except (PaystackError, TransferOutcomeUnknown) as exc:
            error = exc
    return intent, claim, error


# ---------------------------------------------------------------------------
# R3: the answer to the send itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("word", ["success", "pending", "otp", "processing", "receipt"])
def test_an_accepted_answer_leaves_the_payout_in_progress(word):
    intent, claim, error = _send(initiate=_make_paystack_transfer_result(status=word))
    assert error is None
    assert intent.status == S.PROCESSING
    assert intent.unresolved_since is None
    assert intent.transfer_code == "TRF_test123"
    assert claim.status == ExpenseClaimStatus.APPROVED


def test_an_unrecognised_word_stays_unresolved():
    intent, _claim, error = _send(
        initiate=_make_paystack_transfer_result(status="teleported")
    )
    assert error is None
    assert intent.status == S.INDETERMINATE
    assert intent.unresolved_since is not None


def test_a_failed_answer_is_failed():
    intent, claim, _ = _send(initiate=_make_paystack_transfer_result(status="failed"))
    assert intent.status == S.FAILED
    assert claim.status == ExpenseClaimStatus.APPROVED


def test_a_reversed_answer_is_reversed():
    intent, _claim, _ = _send(
        initiate=_make_paystack_transfer_result(status="reversed")
    )
    assert intent.status == S.REVERSED


NOT_FOUND = PaystackError("Transfer not found", status_code=404)


@pytest.mark.parametrize(
    ("found", "expected"),
    [
        ("success", S.PROCESSING),
        ("pending", S.PROCESSING),
        ("otp", S.PROCESSING),
        ("failed", S.FAILED),
        ("reversed", S.REVERSED),
        ("teleported", S.INDETERMINATE),
    ],
)
@pytest.mark.parametrize(
    "first_error",
    [
        PaystackUnreachable("Request failed: connect timeout"),
        PaystackError("Request timed out", status_code=None),
        PaystackError("Internal error", status_code=500),
        PaystackError("Insufficient balance", status_code=400),
    ],
)
def test_an_error_followed_by_a_found_transfer_uses_the_found_status(
    first_error, found, expected
):
    intent, _claim, error = _send(
        initiate_error=first_error,
        verify=_make_paystack_verify_result(status=found),
    )
    assert intent.status == expected
    assert error is None


@pytest.mark.parametrize(
    "first_error",
    [
        PaystackError("Insufficient balance", status_code=400),
        PaystackError("Recipient is invalid", status_code=422),
        PaystackError("Insufficient balance"),
    ],
)
def test_a_clear_refusal_and_a_clear_not_found_is_a_refusal(first_error):
    intent, _claim, error = _send(initiate_error=first_error, verify_error=NOT_FOUND)
    assert error is first_error
    assert intent.status == S.FAILED
    assert intent.unresolved_since is None


@pytest.mark.parametrize(
    "first_error",
    [
        PaystackUnreachable("Request failed: connect timeout"),
        PaystackError("Request timed out"),
        PaystackError("Unauthorized", status_code=401),
        PaystackError("Forbidden", status_code=403),
        PaystackError("Timeout", status_code=408),
        PaystackError("Too many requests", status_code=429),
        PaystackError("Server error", status_code=502),
        PaystackError("Reference already exists", status_code=400),
    ],
)
def test_anything_else_with_a_not_found_is_unknown(first_error):
    intent, claim, error = _send(initiate_error=first_error, verify_error=NOT_FOUND)
    assert isinstance(error, TransferOutcomeUnknown)
    assert intent.status == S.INDETERMINATE
    assert intent.unresolved_since is not None
    assert claim.status == ExpenseClaimStatus.APPROVED


@pytest.mark.parametrize(
    "verify_error",
    [
        PaystackUnreachable("Request failed: connect timeout"),
        PaystackError("Unauthorized", status_code=401),
        PaystackError("Too many requests", status_code=429),
        PaystackError("Server error", status_code=500),
        PaystackError("Something else", status_code=400),
    ],
)
def test_a_refusal_with_a_verify_that_is_not_a_clear_not_found_is_unknown(
    verify_error,
):
    intent, _claim, error = _send(
        initiate_error=PaystackError("Insufficient balance", status_code=400),
        verify_error=verify_error,
    )
    assert isinstance(error, TransferOutcomeUnknown)
    assert intent.status == S.INDETERMINATE


# ---------------------------------------------------------------------------
# R7: a clear not-found closes an unconfirmed attempt only after the wait
# ---------------------------------------------------------------------------


def _unresolved(age: timedelta, *, code: str | None = None):
    org_id = _org_id()
    intent = _make_intent(org_id=org_id, status=S.INDETERMINATE, transfer_code=code)
    intent.unresolved_since = datetime.now(UTC) - age
    return org_id, intent


@pytest.mark.parametrize(
    ("age", "closes"),
    [
        (timedelta(minutes=59, seconds=59), False),
        (timedelta(minutes=60), True),
        (timedelta(minutes=61), True),
        (timedelta(minutes=0), False),
    ],
)
def test_the_age_edge_for_a_not_found_answer(age, closes):
    org_id, intent = _unresolved(age)
    svc = _svc(MagicMock(), org_id)
    with patch(
        "app.services.finance.payments.payment_service.resolve_value",
        return_value=None,
    ):
        assert svc._never_received(intent, NOT_FOUND, datetime.now(UTC)) is closes


def test_the_wait_is_a_setting():
    org_id, intent = _unresolved(timedelta(minutes=10))
    svc = _svc(MagicMock(), org_id)
    with patch(
        "app.services.finance.payments.payment_service.resolve_value",
        return_value="5",
    ):
        assert svc._never_received(intent, NOT_FOUND, datetime.now(UTC)) is True


def test_a_transfer_code_means_it_was_received():
    org_id, intent = _unresolved(timedelta(hours=5), code="TRF_x")
    svc = _svc(MagicMock(), org_id)
    with patch(
        "app.services.finance.payments.payment_service.resolve_value",
        return_value=None,
    ):
        assert svc._never_received(intent, NOT_FOUND, datetime.now(UTC)) is False


@pytest.mark.parametrize(
    "error",
    [
        PaystackUnreachable("Request failed"),
        PaystackError("Server error", status_code=500),
        PaystackError("Unauthorized", status_code=401),
    ],
)
def test_only_a_clear_not_found_closes_an_old_attempt(error):
    org_id, intent = _unresolved(timedelta(hours=5))
    svc = _svc(MagicMock(), org_id)
    with patch(
        "app.services.finance.payments.payment_service.resolve_value",
        return_value=None,
    ):
        assert svc._never_received(intent, error, datetime.now(UTC)) is False


# ---------------------------------------------------------------------------
# R8a: the gate in front of a new reference, with two earlier attempts
# ---------------------------------------------------------------------------


def _gate(earlier: list[Any], answers: dict[str, Any]):
    org_id = _org_id()
    db = MagicMock()
    db.scalars.return_value.all.return_value = earlier
    svc = _svc(db, org_id)
    settled: list[str] = []

    def verify(reference: str) -> Any:
        answer = answers[reference]
        if isinstance(answer, Exception):
            raise answer
        return answer

    cm = MagicMock()
    client = cm.__enter__.return_value
    client.verify_transfer.side_effect = verify
    cm.__exit__.return_value = False
    svc.process_successful_transfer = (  # type: ignore[method-assign]
        lambda intent, *_a, **_k: settled.append(intent.paystack_reference)
    )
    svc.process_transfer_reversal = (  # type: ignore[method-assign]
        lambda intent, *_a, **_k: settled.append(
            "reversed:" + intent.paystack_reference
        )
    )
    svc._commit_and_refresh = lambda *_a, **_k: None  # type: ignore[method-assign]
    with patch(
        "app.services.finance.payments.payment_service.PaystackClient",
        return_value=cm,
    ):
        try:
            outcome = svc._gate_earlier_attempts(uuid.uuid4(), CFG)
            error = None
        except HTTPException as exc:
            outcome, error = None, exc
    return outcome, error, settled, db


def _old(status: S, reference: str) -> Any:
    return _make_intent(status=status, org_id=None, transfer_code=None) and _named(
        status, reference
    )


def _named(status: S, reference: str) -> Any:
    intent = _make_intent(status=status)
    intent.paystack_reference = reference
    return intent


def test_the_gate_lets_two_denied_attempts_through():
    first, second = _named(S.FAILED, "A"), _named(S.EXPIRED, "B")
    outcome, error, settled, _ = _gate(
        [first, second],
        {
            "A": _make_paystack_verify_result(status="failed"),
            "B": NOT_FOUND,
        },
    )
    assert outcome is None and error is None and settled == []


def test_the_gate_applies_a_success_and_refuses():
    first, second = _named(S.FAILED, "A"), _named(S.ABANDONED, "B")
    outcome, error, settled, _ = _gate(
        [first, second],
        {"A": NOT_FOUND, "B": _make_paystack_verify_result(status="success")},
    )
    assert settled == ["B"]
    assert error is not None and error.status_code == 409


def test_the_gate_applies_a_return_and_goes_on():
    first, second = _named(S.FAILED, "A"), _named(S.EXPIRED, "B")
    outcome, error, settled, _ = _gate(
        [first, second],
        {"A": _make_paystack_verify_result(status="reversed"), "B": NOT_FOUND},
    )
    assert settled == ["reversed:A"]
    assert error is None


def test_the_gate_returns_an_attempt_that_is_in_flight():
    first, second = _named(S.FAILED, "A"), _named(S.EXPIRED, "B")
    outcome, error, _settled, _ = _gate(
        [first, second],
        {
            "A": NOT_FOUND,
            "B": _make_paystack_verify_result(status="pending", transfer_code="TRF_B"),
        },
    )
    assert error is None
    assert outcome is second
    assert second.status == S.PROCESSING
    assert second.transfer_code == "TRF_B"


@pytest.mark.parametrize(
    "answer",
    [
        PaystackUnreachable("Request failed"),
        PaystackError("Server error", status_code=500),
        PaystackError("Unauthorized", status_code=401),
        _make_paystack_verify_result(status="teleported"),
    ],
)
def test_the_gate_refuses_when_an_attempt_cannot_be_confirmed(answer):
    first, second = _named(S.FAILED, "A"), _named(S.EXPIRED, "B")
    outcome, error, settled, _ = _gate([first, second], {"A": NOT_FOUND, "B": answer})
    assert outcome is None
    assert error is not None and error.status_code == 409
    assert settled == []


# ---------------------------------------------------------------------------
# R14: the check button, row by row
# ---------------------------------------------------------------------------


def _reset(intent_status: S, *, answer: Any = None, code: str | None = "TRF_x"):
    org_id = _org_id()
    db = MagicMock()
    claim = _make_claim(
        org_id=org_id,
        status=ExpenseClaimStatus.PAID
        if intent_status in (S.COMPLETED, S.REVERSED)
        else ExpenseClaimStatus.APPROVED,
    )
    intent = _make_intent(
        org_id=org_id,
        status=intent_status,
        transfer_code=code,
        source_id=claim.claim_id,
    )
    if intent_status == S.COMPLETED:
        claim.payment_reference = intent.paystack_reference
    db.scalars.return_value.all.return_value = [intent]
    svc = _svc(db, org_id)
    svc._lock_expense_claim = lambda _cid: claim  # type: ignore[method-assign]
    cm = MagicMock()
    client = cm.__enter__.return_value
    cm.__exit__.return_value = False
    if isinstance(answer, Exception):
        client.verify_transfer.side_effect = answer
    elif answer is not None:
        client.verify_transfer.return_value = answer
    svc.process_successful_transfer = MagicMock()  # type: ignore[method-assign]
    svc.process_transfer_reversal = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda i, **_k: setattr(i, "status", S.REVERSED)
    )
    svc.mark_transfer_failed = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda i, *_a, **_k: setattr(i, "status", S.FAILED)
    )
    with patch(
        "app.services.finance.payments.payment_service.PaystackClient",
        return_value=cm,
    ):
        try:
            result = svc.reset_expense_payment_intent(
                claim.claim_id, force=True, paystack_config=CFG
            )
            error = None
        except HTTPException as exc:
            result, error = None, exc
    return intent, result, error, svc


def test_pending_without_a_code_is_abandoned():
    intent, result, error, _ = _reset(S.PENDING, code=None)
    assert error is None and result.action == "abandoned"
    assert intent.status == S.ABANDONED


@pytest.mark.parametrize("closed", [S.FAILED, S.EXPIRED, S.ABANDONED])
def test_a_closed_row_is_abandoned(closed):
    intent, result, error, _ = _reset(closed)
    assert error is None and result.action == "abandoned"
    assert intent.status == S.ABANDONED


@pytest.mark.parametrize("live", [S.PROCESSING, S.INDETERMINATE])
def test_a_live_row_is_asked_and_the_answer_applied(live):
    intent, result, error, svc = _reset(
        live, answer=_make_paystack_verify_result(status="failed", reason="no funds")
    )
    assert error is None
    assert intent.status == S.FAILED


@pytest.mark.parametrize("live", [S.PROCESSING, S.INDETERMINATE])
@pytest.mark.parametrize(
    "answer",
    [
        PaystackUnreachable("Request failed"),
        PaystackError("Server error", status_code=500),
    ],
)
def test_a_live_row_that_cannot_be_settled_is_refused_unchanged(live, answer):
    intent, result, error, _ = _reset(live, answer=answer)
    assert error is not None and error.status_code == 409
    assert intent.status == live


def test_a_processing_row_that_is_still_moving_is_refused_unchanged():
    intent, _result, error, _ = _reset(
        S.PROCESSING, answer=_make_paystack_verify_result(status="pending")
    )
    assert error is not None and error.status_code == 409
    assert intent.status == S.PROCESSING


def test_an_unknown_row_the_provider_has_is_moved_to_processing():
    intent, result, error, _ = _reset(
        S.INDETERMINATE,
        answer=_make_paystack_verify_result(status="pending"),
        code=None,
    )
    assert error is None
    assert result.action == "processing"
    assert intent.status == S.PROCESSING
    assert intent.unresolved_since is None


@pytest.mark.parametrize("word", ["reversed", "failed"])
def test_a_completed_row_that_came_back_is_reversed(word):
    intent, result, error, _ = _reset(
        S.COMPLETED, answer=_make_paystack_verify_result(status=word)
    )
    assert error is None and result.action == "reversed"
    assert intent.status == S.REVERSED


def test_a_completed_row_the_provider_confirms_is_refused():
    intent, _result, error, _ = _reset(
        S.COMPLETED, answer=_make_paystack_verify_result(status="success")
    )
    assert error is not None and error.status_code == 409
    assert intent.status == S.COMPLETED


def test_the_force_flag_changes_nothing():
    for force in (False, True):
        org_id = _org_id()
        db = MagicMock()
        claim = _make_claim(org_id=org_id)
        intent = _make_intent(
            org_id=org_id,
            status=S.PROCESSING,
            transfer_code="TRF_x",
            source_id=claim.claim_id,
        )
        db.scalars.return_value.all.return_value = [intent]
        svc = _svc(db, org_id)
        svc._lock_expense_claim = lambda _cid, c=claim: c  # type: ignore[method-assign]
        cm = MagicMock()
        cm.__enter__.return_value.verify_transfer.side_effect = PaystackUnreachable("x")
        cm.__exit__.return_value = False
        with (
            patch(
                "app.services.finance.payments.payment_service.PaystackClient",
                return_value=cm,
            ),
            pytest.raises(HTTPException) as refused,
        ):
            svc.reset_expense_payment_intent(
                claim.claim_id, force=force, paystack_config=CFG
            )
        assert refused.value.status_code == 409
        assert intent.status == S.PROCESSING


def test_the_live_row_is_picked_before_a_completed_one():
    org_id = _org_id()
    claim = _make_claim(org_id=org_id, status=ExpenseClaimStatus.PAID)
    done = _make_intent(org_id=org_id, status=S.COMPLETED, source_id=claim.claim_id)
    live = _make_intent(org_id=org_id, status=S.INDETERMINATE, source_id=claim.claim_id)
    newest_closed = _make_intent(
        org_id=org_id, status=S.FAILED, source_id=claim.claim_id
    )
    svc = _svc(MagicMock(), org_id)
    assert svc._pick_intent_to_check([newest_closed, done, live], claim) is live
    claim.payment_reference = done.paystack_reference
    assert svc._pick_intent_to_check([newest_closed, done], claim) is done
    assert svc._pick_intent_to_check([newest_closed], claim) is newest_closed


# ---------------------------------------------------------------------------
# R17: the manual mark-paid endpoints keep an error away from PAID
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("module", ["app.api.expense", "app.api.people.expense"])
@pytest.mark.parametrize("fails", ["mark_paid", "response"])
def test_an_error_after_mark_paid_leaves_nothing_saved(module, fails):
    import importlib

    api = importlib.import_module(module)
    db = MagicMock()
    savepoint = MagicMock()
    savepoint.__exit__.return_value = False
    db.begin_nested.return_value = savepoint
    claim = SimpleNamespace(claim_id=uuid.uuid4())

    class Boom(Exception):
        pass

    service = MagicMock()
    if fails == "mark_paid":
        service.mark_paid.side_effect = Boom()
    else:
        service.mark_paid.return_value = claim
    kwargs: dict[str, Any] = {
        "claim_id": uuid.uuid4(),
        "request": SimpleNamespace(url=SimpleNamespace(path="/x")),
        "organization_id": uuid.uuid4(),
        "auth": {},
        "db": db,
        "idempotency_key": "key",
    }
    if module == "app.api.expense":
        kwargs["payload"] = SimpleNamespace(payment_reference="REF", payment_date=None)
    else:
        kwargs["_auth"] = {}
        kwargs["payment_reference"] = "REF"

    with (
        patch.object(api, "ExpenseService", return_value=service),
        patch.object(api, "require_idempotency_key", side_effect=lambda k: k),
        patch.object(api, "build_request_hash", return_value="hash"),
        patch.object(api, "check_or_reserve_idempotency", return_value=None),
        patch.object(api, "auth_person_id", return_value=uuid.uuid4()),
        patch.object(api, "IdempotencyService"),
        patch.object(
            api.ExpenseClaimRead,
            "model_validate",
            side_effect=Boom() if fails == "response" else None,
        ),
        patch.object(api, "ensure_claim_access", create=True),
        pytest.raises(Boom),
    ):
        api.mark_claim_paid(**kwargs)

    db.begin_nested.assert_called_once()
    assert savepoint.__exit__.call_args.args[0] is Boom


def test_a_payout_matches_its_claim_only_on_amount_and_currency():
    from decimal import Decimal
    from types import SimpleNamespace

    from app.services.finance.payments.payment_service import PaymentService

    intent = SimpleNamespace(amount=Decimal("5000.00"), currency_code="NGN")

    def claim(amount, currency="NGN"):
        return SimpleNamespace(net_payable_amount=amount, currency_code=currency)

    match = PaymentService._intent_matches_claim
    assert match(intent, claim(Decimal("5000")))
    assert match(intent, claim(Decimal("5000.00"), None))
    assert not match(intent, claim(Decimal("7000.00")))
    assert not match(intent, claim(Decimal("5000.00"), "USD"))
    assert not match(intent, claim(None))


def test_the_providers_amount_and_currency_are_compared_when_stated():
    from decimal import Decimal
    from types import SimpleNamespace

    from app.services.finance.payments.payment_service import PaymentService

    intent = SimpleNamespace(amount=Decimal("5000.00"), currency_code="NGN")
    match = PaymentService._provider_matches_intent
    assert match(intent, 500000, "NGN")
    assert match(intent, None, None)
    assert match(intent, 500005, "NGN")
    assert match(intent, 499995, "NGN")
    assert not match(intent, 500006, "NGN")
    assert not match(intent, 499994, "NGN")
    assert not match(intent, 500000, "USD")


def test_the_needs_finance_flag_is_read_from_either_mark():
    from types import SimpleNamespace

    from app.services.finance.payments.payment_service import PaymentService

    flag = PaymentService.intent_needs_finance
    assert flag(SimpleNamespace(gateway_response={"needs_finance": True}))
    assert flag(SimpleNamespace(gateway_response={"reversal_needs_finance": True}))
    assert not flag(SimpleNamespace(gateway_response={"reversal_needs_finance": False}))
    assert not flag(SimpleNamespace(gateway_response=None))


def test_a_database_clash_is_found_through_the_whole_cause_chain():
    import psycopg
    from sqlalchemy.exc import OperationalError

    from app.services.common.db_clash import is_db_clash

    deadlock = OperationalError("s", {}, psycopg.errors.DeadlockDetected("x"))
    replaced = RuntimeError("replaced")
    replaced.__cause__ = deadlock
    wrapped = ValueError("outer")
    wrapped.__context__ = replaced

    assert is_db_clash(deadlock)
    assert is_db_clash(wrapped)
    assert is_db_clash(OperationalError("s", {}, psycopg.errors.LockNotAvailable("x")))
    assert is_db_clash(
        OperationalError("s", {}, psycopg.errors.SerializationFailure("x"))
    )
    assert not is_db_clash(
        OperationalError("s", {}, psycopg.errors.UniqueViolation("x"))
    )
    assert not is_db_clash(RuntimeError("plain"))
    assert not is_db_clash(None)
