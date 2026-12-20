"""Which v1 bank account receives a Sub payment, chosen by Finance.

Two organization settings (no table):

* ``sub_receiving_account_bank_map``: Sub receiving account id -> v1 bank
  account id.
* ``sub_cash_bank_account_id``: the v1 bank account for cash payments.

Both are validated when saved and again each time they are used, through the
one eligibility definition in ``bank_eligibility``. A malformed or no longer
eligible entry is treated as absent on use; it never selects a default bank.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from app.models.domain_settings import SettingDomain, SettingValueType
from app.schemas.settings import DomainSettingUpdate
from app.services.dotmac_sub.bank_eligibility import (
    bank_account_problem,
    eligible_bank_account_id,
)
from app.services.dotmac_sub.client import CollectionAccountRecord
from app.services.settings_spec import resolve_value

logger = logging.getLogger(__name__)

MAP_SETTING_KEY = "sub_receiving_account_bank_map"
CASH_SETTING_KEY = "sub_cash_bank_account_id"

_MAX_ENTRIES = 500


class ReceivingAccountSettingsError(ValueError):
    """Saving was refused; nothing was written. ``errors`` names each reason."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def _uuid_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return str(UUID(value.strip()))
    except ValueError:
        return None


def read_bank_map(db, organization_id: UUID) -> dict[str, str]:
    """The saved map, normalised; malformed entries are dropped."""
    raw = resolve_value(
        db,
        SettingDomain.payments,
        MAP_SETTING_KEY,
        organization_id=organization_id,
    )
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    for key, value in raw.items():
        account_id, bank_id = _uuid_text(key), _uuid_text(value)
        if account_id and bank_id:
            result[account_id] = bank_id
    return result


def read_cash_bank(db, organization_id: UUID) -> str | None:
    raw = resolve_value(
        db,
        SettingDomain.payments,
        CASH_SETTING_KEY,
        organization_id=organization_id,
    )
    return _uuid_text(raw)


def has_map_entry(db, organization_id: UUID, sub_account_id: str | None) -> bool:
    account_id = _uuid_text(sub_account_id)
    return bool(account_id and account_id in read_bank_map(db, organization_id))


def bank_for_receiving_account(
    db, organization_id: UUID, sub_account_id: str | None, currency_code: str
) -> UUID | None:
    """The eligible v1 bank saved for this Sub receiving account, else None."""
    account_id = _uuid_text(sub_account_id)
    if not account_id:
        return None
    bank_id = read_bank_map(db, organization_id).get(account_id)
    if not bank_id:
        return None
    return eligible_bank_account_id(db, organization_id, UUID(bank_id), currency_code)


def cash_bank(db, organization_id: UUID, currency_code: str) -> UUID | None:
    """The eligible v1 bank saved for cash, else None."""
    bank_id = read_cash_bank(db, organization_id)
    if not bank_id:
        return None
    return eligible_bank_account_id(db, organization_id, UUID(bank_id), currency_code)


@dataclass(frozen=True)
class ReceivingAccountsChoice:
    """What the page posted: one entry per row shown, plus the cash select.

    ``rows`` maps a Sub receiving account id to a bank id, or "" to clear it.
    ``cash`` is a bank id, "" to clear, or None when the cash select was not
    posted at all (left untouched).
    """

    rows: Mapping[str, str]
    cash: str | None


def save_receiving_accounts(
    db,
    organization_id: UUID,
    choice: ReceivingAccountsChoice,
    *,
    listed: Mapping[str, CollectionAccountRecord],
    changed_by_id: str | None = None,
) -> None:
    """Validate every posted choice, then write; any refusal writes nothing.

    Saved entries that are not posted back (for example an account Sub does not
    list right now) are kept as they are. Posting an id that is neither listed
    by Sub nor already saved is refused rather than stored unchecked.
    """
    from app.services.domain_settings import payments_settings

    errors: list[str] = []
    saved = read_bank_map(db, organization_id)
    if len(choice.rows) > _MAX_ENTRIES:
        raise ReceivingAccountSettingsError(["too many receiving accounts posted"])

    merged = dict(saved)
    for raw_account_id, raw_bank_id in choice.rows.items():
        account_id = _uuid_text(raw_account_id)
        if account_id is None:
            errors.append("a receiving account id is not valid")
            continue
        record = listed.get(account_id)
        label = record.name if record else f"unlisted account {account_id[:8]}"
        if record is None and account_id not in saved:
            errors.append(f"{label}: not a known receiving account")
            continue
        bank_text = (raw_bank_id or "").strip()
        if not bank_text:
            merged.pop(account_id, None)
            continue
        bank_id = _uuid_text(bank_text)
        if bank_id is None:
            errors.append(f"{label}: the chosen bank account is not valid")
            continue
        if saved.get(account_id) == bank_id:
            continue  # unchanged: kept as saved, checked again on every use
        currency = record.currency if record else None
        problem = bank_account_problem(db, organization_id, UUID(bank_id), currency)
        if problem:
            errors.append(f"{label}: {problem}")
            continue
        merged[account_id] = bank_id

    cash_value: str | None = None
    write_cash = choice.cash is not None
    if choice.cash is not None and choice.cash.strip():
        cash_value = _uuid_text(choice.cash)
        if cash_value is None:
            errors.append("cash: the chosen bank account is not valid")
        elif cash_value != read_cash_bank(db, organization_id):
            problem = bank_account_problem(db, organization_id, UUID(cash_value), None)
            if problem:
                errors.append(f"cash: {problem}")

    if errors:
        raise ReceivingAccountSettingsError(errors)

    if merged != saved:
        payments_settings.upsert_by_key(
            db,
            MAP_SETTING_KEY,
            DomainSettingUpdate(
                value_type=SettingValueType.json,
                value_text=None,
                value_json=dict(sorted(merged.items())),
            ),
            changed_by_id=changed_by_id,
            organization_id=organization_id,
        )
    if write_cash and (cash_value or "") != (read_cash_bank(db, organization_id) or ""):
        payments_settings.upsert_by_key(
            db,
            CASH_SETTING_KEY,
            DomainSettingUpdate(
                value_type=SettingValueType.string,
                value_text=cash_value or "",
            ),
            changed_by_id=changed_by_id,
            organization_id=organization_id,
        )
