"""Read-only bank upload export for AP invoices."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.finance.ap.supplier import Supplier
from app.models.finance.ap.supplier_invoice import SupplierInvoice
from app.models.finance.banking.bank_account import BankAccount, BankAccountStatus
from app.services.finance.ap.invoice_query import build_invoice_query
from app.services.finance.ap.supplier_bank_details import (
    decrypt_supplier_account_number,
)
from app.services.finance.banking.bank_upload import BankUploadService, PaymentItem

_CENT = Decimal("0.01")


@dataclass(frozen=True)
class InvoiceBankExportFile:
    content: bytes
    content_type: str
    filename: str
    incomplete_bank_rows: int


class InvoiceBankExportError(Exception):
    """A bank export problem that the web layer maps to an HTTP response."""

    def __init__(self, code: str, message: str, errors: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.errors = errors or []


class APInvoiceBankExportService:
    """Build the supplied bank template from invoices without changing them."""

    def __init__(self, db: Session, organization_id: UUID):
        self.db = db
        self.organization_id = organization_id

    def list_debit_accounts(self) -> list[dict[str, str]]:
        """Show active organization accounts without disclosing full numbers."""
        accounts = self.db.scalars(
            select(BankAccount)
            .where(
                BankAccount.organization_id == self.organization_id,
                BankAccount.status == BankAccountStatus.active,
                BankAccount.bank_name.ilike("%zenith%"),
            )
            .order_by(BankAccount.bank_name, BankAccount.account_name)
        ).all()
        return [
            {
                "id": str(account.bank_account_id),
                "label": f"{account.bank_name} - {account.account_name} (••••{account.account_number[-4:]})",
            }
            for account in accounts
        ]

    def export(
        self,
        *,
        bank_account_id: UUID,
        ids: list[UUID] | None = None,
        search: str = "",
        status: str = "",
        supplier_id: str = "",
        start_date: str = "",
        end_date: str = "",
    ) -> InvoiceBankExportFile:
        """Export the selected IDs or the currently applied list filters."""
        source_account = self.db.scalars(
            select(BankAccount).where(
                BankAccount.organization_id == self.organization_id,
                BankAccount.bank_account_id == bank_account_id,
                BankAccount.status == BankAccountStatus.active,
                BankAccount.bank_name.ilike("%zenith%"),
            )
        ).first()
        if source_account is None:
            raise InvoiceBankExportError(
                "debit_account_not_found", "Debit account not found"
            )
        if not self._valid_account_number(source_account.account_number):
            raise InvoiceBankExportError(
                "invalid_debit_account",
                "Debit account must have a 10-digit account number",
            )

        if ids is not None:
            unique_ids = list(dict.fromkeys(ids))
            if not unique_ids:
                raise InvoiceBankExportError(
                    "no_selection", "Select at least one invoice"
                )
            found = self.db.scalars(
                select(SupplierInvoice).where(
                    SupplierInvoice.organization_id == self.organization_id,
                    SupplierInvoice.invoice_id.in_(unique_ids),
                )
            ).all()
            by_id = {invoice.invoice_id: invoice for invoice in found}
            if len(by_id) != len(unique_ids):
                raise InvoiceBankExportError("invoice_not_found", "Invoice not found")
            invoices = [by_id[invoice_id] for invoice_id in unique_ids]
        else:
            stmt = build_invoice_query(
                self.db,
                str(self.organization_id),
                search=search,
                supplier_id=supplier_id or None,
                status=status,
                start_date=start_date,
                end_date=end_date,
            )
            invoices = list(self.db.scalars(stmt).all())

        if not invoices:
            raise InvoiceBankExportError("no_invoices", "No invoices match this export")

        supplier_ids = {invoice.supplier_id for invoice in invoices}
        suppliers = {
            supplier.supplier_id: supplier
            for supplier in self.db.scalars(
                select(Supplier).where(
                    Supplier.organization_id == self.organization_id,
                    Supplier.supplier_id.in_(supplier_ids),
                )
            ).all()
        }

        items: list[PaymentItem] = []
        errors: list[str] = []
        incomplete_bank_rows = 0
        blank_sort_code_rows = 0
        for invoice in invoices:
            supplier = suppliers.get(invoice.supplier_id)
            details = (supplier.bank_details or {}) if supplier else {}
            reference = str(invoice.invoice_number or "")
            name = str(details.get("account_name") or "").strip()
            code = str(details.get("bank_code") or "").strip()
            beneficiary_code = supplier.supplier_code.strip() if supplier else ""
            account_number = ""
            try:
                account_number = decrypt_supplier_account_number(self.db, details) or ""
            except ValueError:
                # An unavailable supplier destination remains blank in the file.
                account_number = ""

            # Supplier records can carry codes from the wider bank directory.
            # The Zenith template accepts only three or nine digit sort codes.
            # Keep incompatible destination fields blank for manual correction.
            if name and (len(name) > 100 or name.startswith("=")):
                name = ""
            if account_number and not self._valid_account_number(account_number):
                account_number = ""
            if code and (not code.isdigit() or len(code) not in (3, 9)):
                code = ""
            if not name or not account_number or not code:
                incomplete_bank_rows += 1
            if not code:
                blank_sort_code_rows += 1

            row_errors: list[str] = []
            if (
                not reference
                or len(reference) > 30
                or any(char in reference for char in ",;' \t\r\n")
                or reference.startswith("=")
            ):
                row_errors.append("invoice number does not meet bank reference rules")
            if (
                not beneficiary_code
                or len(beneficiary_code) > 35
                or beneficiary_code.startswith("=")
            ):
                row_errors.append("supplier code is missing or invalid")
            if invoice.currency_code.upper() != source_account.currency_code.upper():
                row_errors.append(
                    "invoice currency differs from debit account currency"
                )
            amount = Decimal(invoice.balance_due or 0).quantize(
                _CENT, rounding=ROUND_HALF_UP
            )
            if amount <= 0:
                row_errors.append("balance due must be greater than zero")
            if invoice.due_date is None:
                row_errors.append("invoice due date is missing")
            errors.extend(
                f"{reference or invoice.invoice_id}: {error}" for error in row_errors
            )
            if row_errors:
                continue

            items.append(
                PaymentItem(
                    reference=reference,
                    beneficiary_name=name,
                    amount=amount,
                    account_number=account_number,
                    # A missing code must remain blank rather than being guessed
                    # from a partially configured bank name.
                    bank_name=str(details.get("bank_name") or "") if code else "",
                    bank_code=code,
                    beneficiary_code=beneficiary_code,
                    due_date=invoice.due_date,
                )
            )

        if errors:
            raise InvoiceBankExportError(
                "invalid_rows", "Bank upload export needs corrections", errors
            )

        result = BankUploadService(self.db).generate_upload(
            items=items,
            source_account_number=source_account.account_number,
            payment_date=date.today(),
            bank_format="zenith",
        )
        # The shared writer reports blank sort codes as errors for payment
        # execution. This export intentionally keeps those cells empty.
        if len(result.errors) != blank_sort_code_rows or any(
            not error.startswith("Bank code not found for:") for error in result.errors
        ):
            raise InvoiceBankExportError(
                "generation_failed", "Unable to generate bank export"
            )
        return InvoiceBankExportFile(
            content=result.content,
            content_type=result.content_type,
            filename=f"ap_invoices_bank_upload_{date.today():%Y%m%d}.xlsx",
            incomplete_bank_rows=incomplete_bank_rows,
        )

    @staticmethod
    def _valid_account_number(value: str | None) -> bool:
        return bool(value and len(value) == 10 and value.isdigit())
