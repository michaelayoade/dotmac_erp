"""One definition of a v1 bank account that may receive a Sub payment.

Shared by the Paystack collection account, the Sub receiving-account map and
the cash account, on save and on use: same organization, active bank account,
matching currency, and an active GL account that allows posting.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from app.models.finance.banking.bank_account import BankAccount, BankAccountStatus
from app.models.finance.gl.account import Account


def eligible_bank_account_id(
    db,
    organization_id: UUID,
    bank_account_id: UUID,
    currency_code: str | None,
) -> UUID | None:
    """The bank account id when it may receive money, else None.

    ``currency_code=None`` skips the currency condition (used on save, when the
    payment currency is not yet known); every use-time call passes a currency.
    """
    conditions = [
        BankAccount.bank_account_id == bank_account_id,
        BankAccount.organization_id == organization_id,
        BankAccount.status == BankAccountStatus.active,
        Account.organization_id == organization_id,
        Account.is_active.is_(True),
        Account.is_posting_allowed.is_(True),
    ]
    if currency_code is not None:
        conditions.append(BankAccount.currency_code == currency_code)
    found: UUID | None = db.scalar(
        select(BankAccount.bank_account_id)
        .join(Account, Account.account_id == BankAccount.gl_account_id)
        .where(*conditions)
    )
    return found


def bank_account_problem(
    db,
    organization_id: UUID,
    bank_account_id: UUID,
    currency_code: str | None,
) -> str | None:
    """Why a bank account is not eligible, or None when it is.

    The decision is ``eligible_bank_account_id``; the extra reads only name
    the reason for the person saving a setting. No account number is read.
    """
    if (
        eligible_bank_account_id(db, organization_id, bank_account_id, currency_code)
        is not None
    ):
        return None
    bank = db.scalar(
        select(BankAccount).where(
            BankAccount.bank_account_id == bank_account_id,
            BankAccount.organization_id == organization_id,
        )
    )
    if bank is None:
        return "bank account not found in this organization"
    if bank.status != BankAccountStatus.active:
        return "bank account is not active"
    if currency_code is not None and bank.currency_code != currency_code:
        return f"bank account currency is {bank.currency_code}, not {currency_code}"
    return "its GL account is inactive or does not allow posting"
