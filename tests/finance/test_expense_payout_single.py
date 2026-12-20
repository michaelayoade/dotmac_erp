"""Unit rules for keeping one live payout per expense claim."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models.expense.expense_claim import ExpenseClaimStatus
from app.models.finance.payments.payment_intent import (
    PaymentDirection,
    PaymentIntentStatus,
)
from app.services.finance.payments.payment_service import PaymentService
from app.services.finance.payments.paystack_client import PaystackConfig

CFG = PaystackConfig(
    secret_key="sk_test", public_key="pk_test", webhook_secret="wh_test"
)
S = PaymentIntentStatus


def _svc(org: uuid.UUID) -> tuple[PaymentService, MagicMock, list[str]]:
    db = MagicMock()
    svc = PaymentService.__new__(PaymentService)
    svc.db = db
    svc.organization_id = org
    return svc, db, []


def _intent(status: PaymentIntentStatus, **kw: Any) -> Any:
    values: dict[str, Any] = {
        "intent_id": uuid.uuid4(),
        "status": status,
        "transfer_code": None,
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    values.update(kw)
    return SimpleNamespace(**values)


def _claim(org: uuid.UUID) -> Any:
    return SimpleNamespace(
        claim_id=uuid.uuid4(),
        organization_id=org,
        status=ExpenseClaimStatus.APPROVED,
        net_payable_amount=Decimal("100"),
        currency_code="NGN",
        reimbursement_journal_id=None,
    )


def _create_with(svc: PaymentService, claim: Any, by_status: dict, order: list[str]):
    def lock(_claim_id):
        order.append("claim")
        return claim

    def find(_claim_id, statuses, **_kw):
        order.append("lookup")
        return by_status.get(statuses[0])

    svc._lock_expense_claim = lock  # type: ignore[method-assign]
    svc._find_expense_intent = find  # type: ignore[method-assign]
    return svc.create_expense_payment_intent(claim.claim_id, CFG)


def test_create_locks_the_claim_before_any_lookup() -> None:
    org = uuid.uuid4()
    svc, _db, order = _svc(org)
    pending = _intent(S.PENDING)
    result = _create_with(svc, _claim(org), {S.PENDING: pending}, order)
    assert result is pending
    assert order[0] == "claim"
    assert order.count("claim") == 1


def test_create_unknown_claim_is_404() -> None:
    org = uuid.uuid4()
    svc, _db, order = _svc(org)
    svc._lock_expense_claim = lambda _id: None  # type: ignore[method-assign]
    with pytest.raises(HTTPException) as err:
        svc.create_expense_payment_intent(uuid.uuid4(), CFG)
    assert err.value.status_code == 404


def test_create_refuses_when_outcome_unknown() -> None:
    org = uuid.uuid4()
    svc, _db, order = _svc(org)
    with pytest.raises(HTTPException) as err:
        _create_with(
            svc, _claim(org), {S.INDETERMINATE: _intent(S.INDETERMINATE)}, order
        )
    assert err.value.status_code == 409


def test_create_refuses_when_a_payout_already_completed() -> None:
    org = uuid.uuid4()
    svc, _db, order = _svc(org)
    with pytest.raises(HTTPException) as err:
        _create_with(svc, _claim(org), {S.COMPLETED: _intent(S.COMPLETED)}, order)
    assert err.value.status_code == 409


def test_create_returns_a_processing_intent_even_past_its_expiry() -> None:
    org = uuid.uuid4()
    svc, _db, order = _svc(org)
    sent = _intent(
        S.PROCESSING,
        transfer_code="TRF_1",
        expires_at=datetime.now(UTC) - timedelta(hours=1),
    )
    result = _create_with(svc, _claim(org), {S.PROCESSING: sent}, order)
    assert result is sent
    assert sent.status == S.PROCESSING


def test_create_returns_a_live_pending_intent() -> None:
    org = uuid.uuid4()
    svc, _db, order = _svc(org)
    pending = _intent(S.PENDING)
    assert _create_with(svc, _claim(org), {S.PENDING: pending}, order) is pending
    assert pending.status == S.PENDING


def test_create_expires_only_an_unsent_stale_pending_intent() -> None:
    org = uuid.uuid4()
    svc, _db, order = _svc(org)
    stale = _intent(S.PENDING, expires_at=datetime.now(UTC) - timedelta(minutes=1))
    with patch(
        "app.services.finance.payments.payment_service.resolve_value",
        return_value=False,
    ):
        with pytest.raises(HTTPException) as err:
            _create_with(svc, _claim(org), {S.PENDING: stale}, order)
    # Reached the next step (transfers disabled) only after expiring it.
    assert err.value.status_code == 400
    assert stale.status == S.EXPIRED


def test_create_keeps_a_stale_pending_intent_that_has_a_transfer_code() -> None:
    org = uuid.uuid4()
    svc, _db, order = _svc(org)
    odd = _intent(
        S.PENDING,
        transfer_code="TRF_2",
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    assert _create_with(svc, _claim(org), {S.PENDING: odd}, order) is odd
    assert odd.status == S.PENDING


@pytest.mark.parametrize("other", [S.PROCESSING, S.INDETERMINATE, S.COMPLETED])
def test_initiate_refuses_when_another_payout_is_live(other) -> None:
    org = uuid.uuid4()
    svc, _db, _order = _svc(org)
    claim = _claim(org)
    intent = SimpleNamespace(
        intent_id=uuid.uuid4(),
        organization_id=org,
        direction=PaymentDirection.OUTBOUND,
        status=S.PENDING,
        transfer_recipient_code="RCP_1",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        source_type="EXPENSE_CLAIM",
        source_id=claim.claim_id,
        amount=Decimal("100"),
        currency_code="NGN",
    )
    seen: list[Any] = []
    svc._lock_expense_claim = lambda _id: claim  # type: ignore[method-assign]
    svc._find_expense_intent = (  # type: ignore[method-assign]
        lambda _cid, statuses, **kw: seen.append((statuses, kw)) or _intent(other)
    )
    with patch(
        "app.services.finance.payments.payment_service.PaystackClient"
    ) as provider:
        with pytest.raises(HTTPException) as err:
            svc.initiate_expense_transfer(intent, CFG)
        provider.assert_not_called()
    assert err.value.status_code == 409
    assert intent.status == S.PENDING
    assert seen[0][1]["exclude_intent_id"] == intent.intent_id
    assert {S.PROCESSING, S.INDETERMINATE, S.COMPLETED} == set(seen[0][0])
