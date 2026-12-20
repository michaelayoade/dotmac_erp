"""Stand-ins for the row-locking helpers of PaymentService in mock-based tests.

The helpers read the database; mock sessions cannot answer them. Intents built
by a test are registered here, and the helpers answer from the registry.
"""

from __future__ import annotations

from typing import Any

_INTENTS: dict[Any, Any] = {}


def register(intent: Any) -> Any:
    _INTENTS[intent.intent_id] = intent
    return intent


def install(monkeypatch: Any, service_cls: Any) -> None:
    _INTENTS.clear()
    monkeypatch.setattr(service_cls, "_lock_claim_row", lambda self, *_a: None)
    monkeypatch.setattr(
        service_cls,
        "_lock_transfer_intent",
        lambda self, intent_id: _INTENTS.get(intent_id),
    )
    monkeypatch.setattr(
        service_cls,
        "_load_claim_for_intent",
        lambda self, intent: (
            self.db.get(None, intent.source_id)
            if intent.source_type == "EXPENSE_CLAIM" and intent.source_id
            else None
        ),
    )
