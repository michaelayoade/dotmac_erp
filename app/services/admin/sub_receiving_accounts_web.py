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


class SubReceivingAccountsWebService:
    def page_context(self, db: Session, organization_id: uuid.UUID) -> dict[str, Any]:
        listing = load_sub_accounts(db, organization_id)
        saved = read_bank_map(db, organization_id)
        options = eligible_bank_options(db, organization_id)
        option_ids = {option["id"] for option in options}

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
                    "selected": saved.get(account_id, ""),
                }
            )
        for account_id, bank_id in saved.items():
            if account_id not in listing.accounts:
                rows.append(
                    {
                        "account_id": account_id,
                        "name": None,
                        "bank_name": None,
                        "last4": None,
                        "currency": None,
                        "is_active": None,
                        "listed": False,
                        "selected": bank_id,
                    }
                )
        cash_selected = read_cash_bank(db, organization_id) or ""
        held = latest_held_payments(db, organization_id)
        return {
            "sub_status": listing.status,
            "sub_status_text": _STATUS_TEXT.get(listing.status, ""),
            "rows": rows,
            "bank_options": options,
            "unavailable_ids": {
                value
                for value in [*saved.values(), cash_selected]
                if value and value not in option_ids
            },
            "cash_selected": cash_selected,
            "held": held,
            "row_field_prefix": ROW_FIELD_PREFIX,
            "cash_field": CASH_FIELD,
            "page_path": PAGE_PATH,
        }

    def save(
        self,
        db: Session,
        organization_id: uuid.UUID,
        form: Mapping[str, Any],
        *,
        changed_by_id: str | None = None,
    ) -> list[str]:
        """Save the posted choices; returns the refusal reasons (empty = saved)."""
        rows = {
            key[len(ROW_FIELD_PREFIX) :]: value
            for key, value in form.items()
            if key.startswith(ROW_FIELD_PREFIX) and isinstance(value, str)
        }
        cash = form.get(CASH_FIELD)
        listing = load_sub_accounts(db, organization_id)
        try:
            save_receiving_accounts(
                db,
                organization_id,
                ReceivingAccountsChoice(
                    rows=rows, cash=cash if isinstance(cash, str) else None
                ),
                listed=listing.accounts,
                changed_by_id=changed_by_id,
            )
        except ReceivingAccountSettingsError as exc:
            db.rollback()
            return exc.errors
        return []


sub_receiving_accounts_web_service = SubReceivingAccountsWebService()
