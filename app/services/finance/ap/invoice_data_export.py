"""Read-only data spreadsheet for AP invoices."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from itertools import islice
from uuid import UUID

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.finance.ap.supplier import Supplier
from app.models.finance.ap.supplier_invoice import SupplierInvoice
from app.services.finance.ap.invoice_query import build_invoice_query
from app.services.finance.ap.supplier_bank_details import (
    decrypt_supplier_account_number,
)

_CENT = Decimal("0.01")
_BATCH_SIZE = 500
_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_HEADERS = (
    "TRANSACTION REFERENCE NUMBER",
    "BENEFICIARY NAME",
    "PAYMENT AMOUNT",
    "PAYMENT DUE DATE",
    "BENEFICIARY CODE",
    "BENEFICIARY ACCOUNT NUMBER",
    "BENEFICIARY BANK SORT CODE",
    "DEBIT ACCOUNT NUMBER",
)


@dataclass(frozen=True)
class InvoiceDataExportFile:
    content: bytes
    content_type: str
    filename: str
    exported_count: int
    missing_count: int


class APInvoiceDataExportService:
    """Export invoice and supplier data without changing invoices."""

    def __init__(self, db: Session, organization_id: UUID):
        self.db = db
        self.organization_id = organization_id

    def export(
        self,
        *,
        ids: list[UUID] | None = None,
        search: str = "",
        status: str = "",
        supplier_id: str = "",
        start_date: str = "",
        end_date: str = "",
    ) -> InvoiceDataExportFile:
        """Export selected invoices or the current filtered list, regardless of status."""
        unique_ids = list(dict.fromkeys(ids)) if ids is not None else None
        if unique_ids is not None:
            invoice_batches = self._selected_batches(unique_ids)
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
            invoices = iter(
                self.db.scalars(stmt.execution_options(yield_per=_BATCH_SIZE))
            )
            invoice_batches = iter(lambda: list(islice(invoices, _BATCH_SIZE)), [])

        workbook = Workbook(write_only=True)
        sheet = workbook.create_sheet("Invoice data export")
        sheet.append([self._text_cell(sheet, header) for header in _HEADERS])

        exported_count = 0
        for batch in invoice_batches:
            supplier_ids = {invoice.supplier_id for invoice in batch}
            suppliers = (
                {
                    supplier.supplier_id: supplier
                    for supplier in self.db.scalars(
                        select(Supplier).where(
                            Supplier.organization_id == self.organization_id,
                            Supplier.supplier_id.in_(supplier_ids),
                        )
                    )
                }
                if supplier_ids
                else {}
            )
            for invoice in batch:
                supplier = suppliers.get(invoice.supplier_id)
                details = (supplier.bank_details or {}) if supplier else {}
                try:
                    account_number = (
                        decrypt_supplier_account_number(self.db, details) or ""
                    )
                except ValueError:
                    account_number = ""
                amount = Decimal(invoice.balance_due or 0).quantize(
                    _CENT, rounding=ROUND_HALF_UP
                )
                amount_cell = WriteOnlyCell(sheet, value=float(amount))
                amount_cell.number_format = "0.00"
                due_date_cell = WriteOnlyCell(sheet, value=invoice.due_date)
                due_date_cell.number_format = "DD/MM/YYYY"
                sheet.append(
                    [
                        self._text_cell(sheet, invoice.invoice_number),
                        self._text_cell(sheet, details.get("account_name")),
                        amount_cell,
                        due_date_cell,
                        self._text_cell(
                            sheet, supplier.supplier_code if supplier else ""
                        ),
                        self._text_cell(sheet, account_number),
                        self._text_cell(sheet, details.get("bank_code")),
                        self._text_cell(
                            sheet, ""
                        ),  # Completed manually after download.
                    ]
                )
                exported_count += 1

        buffer = BytesIO()
        workbook.save(buffer)
        return InvoiceDataExportFile(
            content=buffer.getvalue(),
            content_type=_CONTENT_TYPE,
            filename=f"ap_invoice_data_export_{date.today():%Y%m%d}.xlsx",
            exported_count=exported_count,
            missing_count=(len(unique_ids) - exported_count)
            if unique_ids is not None
            else 0,
        )

    def _selected_batches(self, invoice_ids: list[UUID]):
        for start in range(0, len(invoice_ids), _BATCH_SIZE):
            chunk = invoice_ids[start : start + _BATCH_SIZE]
            found = self.db.scalars(
                select(SupplierInvoice).where(
                    SupplierInvoice.organization_id == self.organization_id,
                    SupplierInvoice.invoice_id.in_(chunk),
                )
            )
            by_id = {invoice.invoice_id: invoice for invoice in found}
            yield [by_id[invoice_id] for invoice_id in chunk if invoice_id in by_id]

    @staticmethod
    def _text_cell(sheet, value: object) -> WriteOnlyCell:
        """Keep identifiers as text and remove characters forbidden in XLSX XML."""
        clean = ILLEGAL_CHARACTERS_RE.sub("", str(value or ""))
        cell = WriteOnlyCell(sheet, value=clean)
        cell.data_type = "s"
        cell.number_format = "@"
        return cell
