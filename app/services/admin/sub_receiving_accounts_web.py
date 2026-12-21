"""Web service for the Sub receiving-account settings page.

Finance chooses which v1 bank account receives the payments of each Sub
receiving account, and which receives cash. Sub's account list is read live
(name and last 4 digits only); when Sub cannot be read the page still opens
with the saved choices.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.finance.banking.bank_account import BankAccount, BankAccountStatus
from app.models.finance.gl.account import Account
from app.services.admin.dotmac_sub_sync_web import dotmac_sub_sync_web_service
from app.services.dotmac_sub.client import CollectionAccountRecord
from app.services.dotmac_sub.held_payments import latest_held_payments
from app.services.dotmac_sub.receiving_accounts import (
    ReceivingAccountSettingsError,
    ReceivingAccountsChoice,
    read_bank_map,
    read_cash_bank,
    save_receiving_accounts,
)

logger = logging.getLogger(__name__)

ROW_FIELD_PREFIX = "receiving__"
CASH_FIELD = "cash_bank_account_id"
ORIGINAL_FIELD_PREFIX = "was__"
CASH_ORIGINAL_FIELD = "was_cash_bank_account_id"
PAGE_PATH = "/admin/settings/payments/sub-receiving-accounts"

_STATUS_TEXT = {
    "ok": "",
    "not_configured": "Dotmac Sub is not configured.",
    "refused": "Dotmac Sub refused the request for its receiving accounts.",
    "unreachable": "Dotmac Sub could not be reached.",
}


@dataclass(frozen=True)
class SubAccountsListing:
    status: str
    accounts: dict[str, CollectionAccountRecord]


def load_sub_accounts(db: Session, organization_id: uuid.UUID) -> SubAccountsListing:
    """Sub's receiving accounts, or why they could not be read. Never raises.

    The call to Sub is made by the Sub integration's own admin service (its
    reviewed owner of a direct Sub client), not constructed here.
    """
    status, accounts = dotmac_sub_sync_web_service.read_collection_accounts(
        db, organization_id
    )
    return SubAccountsListing(status, accounts)


def eligible_bank_options(
    db: Session, organization_id: uuid.UUID
) -> list[dict[str, str]]:
    """Active bank accounts with a postable GL account; no account numbers."""
    banks = db.scalars(
        select(BankAccount)
        .join(Account, Account.account_id == BankAccount.gl_account_id)
        .where(
            BankAccount.organization_id == organization_id,
            BankAccount.status == BankAccountStatus.active,
            Account.organization_id == organization_id,
            Account.is_active.is_(True),
            Account.is_posting_allowed.is_(True),
        )
        .order_by(BankAccount.account_name)
    ).all()
    return [
        {
            "id": str(bank.bank_account_id),
            "label": f"{bank.account_name} - {bank.bank_name} ({bank.currency_code})",
            "currency": bank.currency_code,
        }
        for bank in banks
    ]


def _short_id(account_id: str) -> str:
    return account_id[:8]


class SubReceivingAccountsWebService:
    def page_context(
        self,
        db: Session,
        organization_id: uuid.UUID,
        *,
        listing: SubAccountsListing | None = None,
        posted: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The page's data. ``listing`` reuses an earlier read of Sub (a refused
        save shows the page again without calling Sub twice); ``posted`` refills
        the choices a person had made, so a refusal loses nothing."""
        if listing is None:
            listing = load_sub_accounts(db, organization_id)
        saved = read_bank_map(db, organization_id)
        options = eligible_bank_options(db, organization_id)
        option_ids = {option["id"] for option in options}
        held = latest_held_payments(db, organization_id)
        held_names = {
            row.receiving_account_id: row.receiving_account
            for row in held.rows
            if row.receiving_account_id
        }
        cash_saved = read_cash_bank(db, organization_id) or ""

        posted_rows: dict[str, str] = {}
        posted_cash: str | None = None
        if posted is not None:
            posted_rows = {
                key[len(ROW_FIELD_PREFIX) :]: value
                for key, value in posted.items()
                if key.startswith(ROW_FIELD_PREFIX) and isinstance(value, str)
            }
            value = posted.get(CASH_FIELD)
            posted_cash = value if isinstance(value, str) else None

        posted_was = {
            key[len(ORIGINAL_FIELD_PREFIX) :]: value
            for key, value in (posted or {}).items()
            if key.startswith(ORIGINAL_FIELD_PREFIX) and isinstance(value, str)
        }

        def chosen(account_id: str) -> str:
            now = saved.get(account_id, "")
            # Someone else changed this row since the page was opened: show
            # their value, not the refused choice, so saving again cannot
            # overwrite it unseen.
            if account_id in posted_was and posted_was[account_id] != now:
                return now
            return posted_rows.get(account_id, now)

        rows: list[dict[str, Any]] = []
        for account_id, account in sorted(
            listing.accounts.items(), key=lambda item: item[1].name.lower()
        ):
            rows.append(
                {
                    "account_id": account_id,
                    "name": account.name,
                    "bank_name": account.bank_name,
                    "last4": account.account_last4,
                    "currency": account.currency,
                    "is_active": account.is_active,
                    "listed": True,
                    "original": saved.get(account_id, ""),
                    "selected": chosen(account_id),
                }
            )
        # Saved choices and accounts seen on held payments that Sub did not
        # list (Sub down, or an account it no longer lists) still get a row.
        extra_ids = [
            account_id
            for account_id in [*saved, *held_names]
            if account_id not in listing.accounts
        ]
        for account_id in dict.fromkeys(extra_ids):
            rows.append(
                {
                    "account_id": account_id,
                    "name": held_names.get(account_id),
                    "bank_name": None,
                    "last4": None,
                    "currency": None,
                    "is_active": None,
                    "listed": False,
                    "short_id": _short_id(account_id),
                    "original": saved.get(account_id, ""),
                    "selected": chosen(account_id),
                }
            )
        was_cash = (posted or {}).get(CASH_ORIGINAL_FIELD)
        if posted_cash is None or (
            isinstance(was_cash, str) and was_cash != cash_saved
        ):
            cash_selected = cash_saved
        else:
            cash_selected = posted_cash
        return {
            "sub_status": listing.status,
            "sub_status_text": _STATUS_TEXT.get(listing.status, ""),
            "rows": rows,
            "bank_options": options,
            "unavailable_ids": {
                value
                for value in [
                    *saved.values(),
                    *(row["selected"] for row in rows),
                    cash_saved,
                    cash_selected,
                ]
                if value and value not in option_ids
            },
            "cash_selected": cash_selected,
            "cash_original": cash_saved,
            "held": held,
            "row_field_prefix": ROW_FIELD_PREFIX,
            "original_field_prefix": ORIGINAL_FIELD_PREFIX,
            "cash_field": CASH_FIELD,
            "cash_original_field": CASH_ORIGINAL_FIELD,
            "page_path": PAGE_PATH,
        }

    def save(
        self,
        db: Session,
        organization_id: uuid.UUID,
        form: Mapping[str, Any],
        *,
        changed_by_id: str | None = None,
        listing: SubAccountsListing | None = None,
    ) -> tuple[list[str], SubAccountsListing]:
        """Save the posted choices; returns (refusal reasons, the Sub listing).

        Sub is read once, with one short attempt, only to check currencies; if
        it does not answer the save still goes ahead for the accounts already
        saved or seen on held payments. A refusal writes nothing and leaves the
        session usable so the page can be shown again with what was posted.
        """
        rows = {
            key[len(ROW_FIELD_PREFIX) :]: value
            for key, value in form.items()
            if key.startswith(ROW_FIELD_PREFIX) and isinstance(value, str)
        }
        originals = {
            key[len(ORIGINAL_FIELD_PREFIX) :]: value
            for key, value in form.items()
            if key.startswith(ORIGINAL_FIELD_PREFIX) and isinstance(value, str)
        }
        cash = form.get(CASH_FIELD)
        cash_original = form.get(CASH_ORIGINAL_FIELD)
        if listing is None:
            listing = load_sub_accounts(db, organization_id)
        held_ids = [
            row.receiving_account_id
            for row in latest_held_payments(db, organization_id).rows
            if row.receiving_account_id
        ]
        try:
            save_receiving_accounts(
                db,
                organization_id,
                ReceivingAccountsChoice(
                    rows=rows,
                    originals=originals,
                    cash=cash if isinstance(cash, str) else None,
                    cash_original=(
                        cash_original if isinstance(cash_original, str) else None
                    ),
                ),
                listed=listing.accounts,
                known_ids=held_ids,
                changed_by_id=changed_by_id,
            )
        except ReceivingAccountSettingsError as exc:
            # Nothing was written. No rollback: it would end the transaction
            # that carries the tenant scope the page needs to list banks.
            return exc.errors, listing
        return [], listing


sub_receiving_accounts_web_service = SubReceivingAccountsWebService()
