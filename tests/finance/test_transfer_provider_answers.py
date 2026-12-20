"""Reading provider answers about a transfer."""

from __future__ import annotations

import pytest

from app.services.finance.payments.paystack_client import (
    PaystackClient,
    PaystackConfig,
    PaystackError,
    PaystackUnreachable,
    extract_transfer_fee,
    is_clear_refusal,
    is_duplicate_reference,
    is_transfer_not_found,
)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (PaystackError("Failed to verify transfer: HTTP 404", status_code=404), True),
        (PaystackError("HTTP 400: Transfer not found", status_code=400), True),
        (PaystackError("Transfer not found"), True),
        (PaystackError("code=transfer_not_found", status_code=400), True),
        (PaystackError("HTTP 401: Invalid key", status_code=401), False),
        (PaystackError("HTTP 403: Transfer not found", status_code=403), False),
        (PaystackError("HTTP 408: Transfer not found", status_code=408), False),
        (PaystackError("HTTP 429: Transfer not found", status_code=429), False),
        (PaystackUnreachable("HTTP 500", status_code=500), False),
        (PaystackUnreachable("HTTP 404", status_code=404), False),
        (PaystackUnreachable("Request failed: boom"), False),
        (PaystackError("HTTP 400: Invalid amount", status_code=400), False),
        (PaystackError("HTTP 422: Transfer not found", status_code=422), False),
        (ValueError("Transfer not found"), False),
    ],
)
def test_not_found_is_recognised_only_for_a_clear_answer(error, expected):
    assert is_transfer_not_found(error) is expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (PaystackError("HTTP 400: Invalid amount", status_code=400), True),
        (PaystackError("Recipient is invalid"), True),
        (PaystackError("HTTP 422: nope", status_code=422), True),
        (PaystackError("HTTP 401: key", status_code=401), False),
        (PaystackError("HTTP 403: no", status_code=403), False),
        (PaystackError("HTTP 408: slow", status_code=408), False),
        (PaystackError("HTTP 429: slow down", status_code=429), False),
        (PaystackError("Request timed out"), False),
        (PaystackError("HTTP 400: Reference already exists on a transfer", 400), False),
        (PaystackError("duplicate_transfer_reference"), False),
        (PaystackUnreachable("HTTP 502", status_code=502), False),
        (RuntimeError("boom"), False),
    ],
)
def test_clear_refusal_excludes_answers_that_prove_nothing(error, expected):
    assert is_clear_refusal(error) is expected


def test_duplicate_reference_is_recognised():
    assert is_duplicate_reference(PaystackError("duplicate_transfer_reference"))
    assert not is_duplicate_reference(PaystackError("Invalid amount"))


def test_fee_names_are_read_in_one_place():
    assert extract_transfer_fee({"fee": 5000}) == 5000
    assert extract_transfer_fee({"fees": 5000}) == 5000
    assert extract_transfer_fee({"fee": 0, "fees": 70}) == 70
    assert extract_transfer_fee({"fee": None}) is None
    assert extract_transfer_fee({"fee": True}) is None
    assert extract_transfer_fee({}) is None


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self):
        return None


def _client(monkeypatch, payload):
    client = PaystackClient(PaystackConfig("sk", "pk", "wh"))
    monkeypatch.setattr(
        client,
        "_get_client",
        lambda: type("C", (), {"request": lambda *a, **k: _Response(payload)})(),
    )
    return client


@pytest.mark.parametrize(
    "payload",
    [
        ValueError("not json"),
        ["a list"],
        {"status": True},
        {"status": True, "data": {"transfer_code": "TRF"}},
        {"status": True, "data": None},
    ],
)
@pytest.mark.parametrize("call", ["initiate", "verify"])
def test_a_broken_answer_is_never_a_verdict(monkeypatch, payload, call):
    client = _client(monkeypatch, payload)
    with pytest.raises(PaystackUnreachable):
        if call == "initiate":
            client.initiate_transfer(amount=100, recipient_code="RCP", reference="R")
        else:
            client.verify_transfer("R")


def test_a_status_false_body_is_still_an_answered_refusal(monkeypatch):
    client = _client(monkeypatch, {"status": False, "message": "Transfer not found"})
    with pytest.raises(PaystackError) as err:
        client.verify_transfer("R")
    assert not isinstance(err.value, PaystackUnreachable)
    assert is_transfer_not_found(err.value)
