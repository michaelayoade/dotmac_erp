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
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from uuid import UUID

from app.models.domain_settings import SettingDomain, SettingValueType
from app.schemas.settings import DomainSettingUpdate
from app.services.dotmac_sub.bank_eligibility import (
    bank_account_problem,
    eligible_bank_account_id,
)
from app.services.dotmac_sub.client import CollectionAccountRecord
from app.services.settings_cache import invalidate_setting_cache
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
    """What the page posted, with what the page showed when it was opened.

    ``rows`` maps a Sub receiving account id to the bank id now chosen ("" =
    none); ``originals`` maps the same ids to the value the page SHOWED. Only a
    row whose choice differs from what was shown is written, and only if the
    saved value is still the one that was shown, so two people saving at once
    cannot silently undo each other. ``cash`` and ``cash_original`` do the same
    for the cash select (``cash`` None = not posted, left untouched).
    """

    rows: Mapping[str, str]
    originals: Mapping[str, str]
    cash: str | None = None
    cash_original: str | None = None


def save_receiving_accounts(
    db,
    organization_id: UUID,
    choice: ReceivingAccountsChoice,
    *,
    listed: Mapping[str, CollectionAccountRecord],
    known_ids: Collection[str] = (),
    changed_by_id: str | None = None,
) -> None:
    """Validate every changed choice, then write both settings in ONE commit.

    Any refusal writes nothing. Saved entries that are not posted back (for
    example an account Sub does not list right now) are kept as they are. An id
    that is neither listed by Sub, nor already saved, nor in ``known_ids`` (for
    example accounts seen on held payments) is refused rather than stored
    unchecked.
    """
    from app.services.domain_settings import (
        _lock_setting_identity,
        _log_setting_change,
        payments_settings,
    )

    errors: list[str] = []
    if len(choice.rows) > _MAX_ENTRIES:
        raise ReceivingAccountSettingsError(["too many receiving accounts posted"])

    # Serialise concurrent savers on the two settings, then read what is saved
    # NOW (the locks last until the commit below).
    for key in sorted((MAP_SETTING_KEY, CASH_SETTING_KEY)):
        _lock_setting_identity(db, SettingDomain.payments, key, organization_id)
    saved = read_bank_map(db, organization_id)
    saved_cash = read_cash_bank(db, organization_id) or ""
    known = {_uuid_text(value) for value in known_ids} - {None}

    merged = dict(saved)
    for raw_account_id, raw_bank_id in choice.rows.items():
        account_id = _uuid_text(raw_account_id)
        if account_id is None:
            errors.append("a receiving account id is not valid")
            continue
        record = listed.get(account_id)
        label = record.name if record else f"account {account_id[:8]}"
        posted = (raw_bank_id or "").strip()
        shown_raw = choice.originals.get(raw_account_id)
        if shown_raw is None:
            errors.append(f"{label}: the page did not say what it showed; reload")
            continue
        shown = shown_raw.strip()
        if posted == shown:
            continue  # not changed by this person: whatever is saved stays
        if saved.get(account_id, "") != shown:
            errors.append(
                f"{label}: changed by someone else since this page was opened; reload"
            )
            continue
        if record is None and account_id not in saved and account_id not in known:
            errors.append(f"{label}: not a known receiving account")
            continue
        if not posted:
            merged.pop(account_id, None)
            continue
        bank_id = _uuid_text(posted)
        if bank_id is None:
            errors.append(f"{label}: the chosen bank account is not valid")
            continue
        currency = record.currency if record else None
        problem = bank_account_problem(db, organization_id, UUID(bank_id), currency)
        if problem:
            errors.append(f"{label}: {problem}")
            continue
        merged[account_id] = bank_id

    cash_value = saved_cash
    if choice.cash is not None:
        posted_cash = choice.cash.strip()
        shown_cash = (choice.cash_original or "").strip()
        if choice.cash_original is None:
            errors.append("cash: the page did not say what it showed; reload")
        elif posted_cash != shown_cash:
            if saved_cash != shown_cash:
                errors.append(
                    "cash: changed by someone else since this page was opened; reload"
                )
            elif not posted_cash:
                cash_value = ""
            else:
                normalised = _uuid_text(posted_cash)
                if normalised is None:
                    errors.append("cash: the chosen bank account is not valid")
                else:
                    problem = bank_account_problem(
                        db, organization_id, UUID(normalised), None
                    )
                    if problem:
                        errors.append(f"cash: {problem}")
                    else:
                        cash_value = normalised

    if errors:
        raise ReceivingAccountSettingsError(errors)

    changed: list[str] = []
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
            commit=False,
        )
        changed.append(MAP_SETTING_KEY)
    if cash_value != saved_cash:
        payments_settings.upsert_by_key(
            db,
            CASH_SETTING_KEY,
            DomainSettingUpdate(
                value_type=SettingValueType.string,
                value_text=cash_value,
            ),
            changed_by_id=changed_by_id,
            organization_id=organization_id,
            commit=False,
        )
        changed.append(CASH_SETTING_KEY)
    if changed:
        db.commit()
        for key in changed:
            invalidate_setting_cache(
                SettingDomain.payments, key, organization_id=organization_id
            )
            # The audit line a normal settings save writes (commit=False skips
            # it). Counts only: the value is a bank account id, not a secret.
            _log_setting_change(
                action="UPDATE",
                domain=SettingDomain.payments,
                key=key,
                new_value=merged if key == MAP_SETTING_KEY else cash_value,
            )
