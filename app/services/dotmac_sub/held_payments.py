"""Payments Sub sent that ERP is holding for lack of a receiving bank account.

Read from what the sync run history already stores: each completed run that
covered payments either carries one structured ``payments_held`` entry or none.
The newest such run is the answer, so the count clears by itself the first
time a run covers payments and holds none.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.sync import SyncHistory, SyncJobStatus
from app.models.sync.sync_history import HELD_PAYMENTS_ENTRY

_SOURCE = "dotmac_sub"
# ``entity_types`` markers of the runs that read the payments feed.
_PAYMENT_RUN_MARKERS = frozenset(
    {"payments", "payments_reconciliation", "full_reconciliation"}
)
_FINISHED = (SyncJobStatus.COMPLETED, SyncJobStatus.COMPLETED_WITH_ERRORS)
_LOOKBACK_RUNS = 50


@dataclass(frozen=True)
class HeldPaymentRow:
    channel: str | None
    receiving_account: str | None
    receiving_account_id: str | None
    count: int


@dataclass(frozen=True)
class HeldPayments:
    rows: tuple[HeldPaymentRow, ...]
    total: int
    as_of: datetime | None


def _rows(entry: dict[str, Any]) -> tuple[HeldPaymentRow, ...]:
    rows: list[HeldPaymentRow] = []
    for raw in entry.get("held") or []:
        if not isinstance(raw, dict):
            continue
        try:
            count = int(raw.get("count", 0))
        except (TypeError, ValueError):
            continue
        if count <= 0:
            continue
        channel = raw.get("channel")
        account = raw.get("receiving_account")
        account_id = raw.get("receiving_account_id")
        rows.append(
            HeldPaymentRow(
                channel=channel if isinstance(channel, str) else None,
                receiving_account=account if isinstance(account, str) else None,
                receiving_account_id=account_id
                if isinstance(account_id, str)
                else None,
                count=count,
            )
        )
    return tuple(rows)


def latest_held_payments(db: Session, organization_id: UUID) -> HeldPayments:
    """Held payments as of the newest finished run that covered payments."""
    runs = db.scalars(
        select(SyncHistory)
        .where(
            SyncHistory.organization_id == organization_id,
            SyncHistory.source_system == _SOURCE,
            SyncHistory.status.in_(_FINISHED),
        )
        .order_by(SyncHistory.started_at.desc().nullslast())
        .limit(_LOOKBACK_RUNS)
    ).all()
    for run in runs:
        if not _PAYMENT_RUN_MARKERS.intersection(run.entity_types or []):
            continue
        entry = next(
            (e for e in (run.errors or []) if e.get("name") == HELD_PAYMENTS_ENTRY),
            None,
        )
        if entry and entry.get("unknown"):
            continue  # the feed broke in that run: its count says nothing
        rows = _rows(entry) if entry else ()
        return HeldPayments(
            rows=rows,
            total=sum(row.count for row in rows),
            as_of=run.completed_at or run.started_at,
        )
    return HeldPayments(rows=(), total=0, as_of=None)
