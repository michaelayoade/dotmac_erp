"""The check tool hands the provider configuration to the service."""

from __future__ import annotations

import sys
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

from app.tools import reset_expense_payment_intent as tool


def test_the_tool_passes_the_provider_configuration(monkeypatch):
    claim_id = uuid.uuid4()
    org_id = uuid.uuid4()
    config = object()
    seen: dict = {}

    class FakeService:
        def __init__(self, _db, _org):
            pass

        def resolve_transfer_polling_config(self):
            return config

        def reset_expense_payment_intent(self, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(
                intent=SimpleNamespace(
                    intent_id=uuid.uuid4(), status=SimpleNamespace(value="PROCESSING")
                )
            )

    class FakeDb:
        def get(self, _model, _pk):
            return SimpleNamespace(organization_id=org_id, claim_number="C-1")

        def rollback(self):
            pass

        def commit(self):
            pass

    @contextmanager
    def session(*_args):
        yield FakeDb()

    monkeypatch.setattr(tool, "cross_org_session", session)
    monkeypatch.setattr(tool, "session_for_org", session)
    monkeypatch.setattr(tool, "PaymentService", FakeService)
    monkeypatch.setattr(sys, "argv", ["tool", str(claim_id), "--dry-run"])

    tool.main()

    assert seen["paystack_config"] is config
    assert seen["expense_claim_id"] == claim_id
