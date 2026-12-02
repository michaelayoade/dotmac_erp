"""Bank upload export reads invoices without creating ERP payments."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from openpyxl import load_workbook

pytest.importorskip("dotmac_files")
pytest.importorskip("dotmac_kernel")

from app.services.finance.ap import invoice_bank_export as export_module  # noqa: E402
from app.services.finance.banking.bank_upload import (  # noqa: E402
    BankUploadResult,
    BankUploadService,
    PaymentItem,
)


def _scalar_result(*, first=None, rows=None):
    result = MagicMock()
    result.first.return_value = first
    result.all.return_value = rows or []
    return result


def test_selected_export_maps_every_invoice_without_status_gate(monkeypatch):
    org_id, bank_id, supplier_id = uuid4(), uuid4(), uuid4()
    invoice_ids = [uuid4(), uuid4()]
    source = SimpleNamespace(account_number="0123456789", currency_code="NGN")
    invoices = [
        SimpleNamespace(
            invoice_id=invoice_ids[0],
            supplier_id=supplier_id,
            invoice_number="AP-001",
            due_date=date(2026, 12, 4),
            balance_due=Decimal("100.50"),
            currency_code="NGN",
            status="DRAFT",
        ),
        SimpleNamespace(
            invoice_id=invoice_ids[1],
            supplier_id=supplier_id,
            invoice_number="AP-002",
            due_date=date(2026, 12, 12),
            balance_due=Decimal("25.25"),
            currency_code="NGN",
            status="PARTIALLY_PAID",
        ),
    ]
    supplier = SimpleNamespace(
        supplier_id=supplier_id,
        supplier_code="SUP-01",
        bank_details={
            "account_name": "Supplier Bank Name",
            "bank_name": "Example Bank",
            "bank_code": "058",
        },
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(first=source),
        _scalar_result(rows=list(reversed(invoices))),
        _scalar_result(rows=[supplier]),
    ]
    monkeypatch.setattr(
        export_module, "decrypt_supplier_account_number", lambda *_: "0001234567"
    )
    generated = MagicMock(
        return_value=BankUploadResult(
            content=b"xlsx",
            filename="bank.xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            row_count=2,
            total_amount=Decimal("125.75"),
            errors=[],
        )
    )
    monkeypatch.setattr(export_module.BankUploadService, "generate_upload", generated)

    response = export_module.APInvoiceBankExportService(db, org_id).export(
        bank_account_id=bank_id, ids=invoice_ids
    )

    assert response.body == b"xlsx"
    items = generated.call_args.kwargs["items"]
    assert [item.reference for item in items] == ["AP-001", "AP-002"]
    assert [item.due_date for item in items] == [
        date(2026, 12, 4),
        date(2026, 12, 12),
    ]
    assert [item.amount for item in items] == [Decimal("100.50"), Decimal("25.25")]
    assert all(item.beneficiary_name == "Supplier Bank Name" for item in items)
    assert all(item.account_number == "0001234567" for item in items)
    assert all(item.beneficiary_code == "SUP-01" for item in items)
    for call in db.scalars.call_args_list:
        assert org_id in call.args[0].compile().params.values()
    db.add.assert_not_called()
    db.flush.assert_not_called()
    db.commit.assert_not_called()


def test_filtered_export_passes_applied_filters_without_status_override(monkeypatch):
    org_id, bank_id, supplier_id = uuid4(), uuid4(), uuid4()
    invoice = SimpleNamespace(
        invoice_id=uuid4(),
        supplier_id=supplier_id,
        invoice_number="AP-003",
        due_date=date(2026, 12, 20),
        balance_due=Decimal("1.00"),
        currency_code="NGN",
    )
    supplier = SimpleNamespace(
        supplier_id=supplier_id,
        supplier_code="SUP-01",
        bank_details={
            "account_name": "Supplier Bank Name",
            "bank_name": "Example Bank",
            "bank_code": "058",
        },
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(
            first=SimpleNamespace(account_number="0123456789", currency_code="NGN")
        ),
        _scalar_result(rows=[invoice]),
        _scalar_result(rows=[supplier]),
    ]
    query = MagicMock(return_value="filtered statement")
    monkeypatch.setattr(export_module, "build_invoice_query", query)
    monkeypatch.setattr(
        export_module, "decrypt_supplier_account_number", lambda *_: "0001234567"
    )
    monkeypatch.setattr(
        export_module.BankUploadService,
        "generate_upload",
        lambda *_args, **_kwargs: BankUploadResult(
            content=b"xlsx",
            filename="bank.xlsx",
            content_type="xlsx",
            row_count=1,
            total_amount=Decimal("1.00"),
            errors=[],
        ),
    )

    export_module.APInvoiceBankExportService(db, org_id).export(
        bank_account_id=bank_id,
        search="AP-003",
        status="VOID",
        supplier_id=str(supplier_id),
        start_date="2026-12-01",
        end_date="2026-12-31",
    )

    assert query.call_args.kwargs == {
        "search": "AP-003",
        "status": "VOID",
        "supplier_id": str(supplier_id),
        "start_date": "2026-12-01",
        "end_date": "2026-12-31",
    }
    assert query.call_args.args == (db, str(org_id))


def test_bank_export_rejects_zero_balance_without_status_gate(monkeypatch):
    org_id, bank_id, supplier_id, invoice_id = (uuid4() for _ in range(4))
    invoice = SimpleNamespace(
        invoice_id=invoice_id,
        supplier_id=supplier_id,
        invoice_number="AP-004",
        due_date=date(2026, 12, 20),
        balance_due=Decimal("0"),
        currency_code="NGN",
    )
    supplier = SimpleNamespace(
        supplier_id=supplier_id, supplier_code="SUP-01", bank_details=None
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(
            first=SimpleNamespace(account_number="0123456789", currency_code="NGN")
        ),
        _scalar_result(rows=[invoice]),
        _scalar_result(rows=[supplier]),
    ]
    generated = MagicMock()
    monkeypatch.setattr(export_module.BankUploadService, "generate_upload", generated)

    with pytest.raises(HTTPException) as exc:
        export_module.APInvoiceBankExportService(db, org_id).export(
            bank_account_id=bank_id, ids=[invoice_id]
        )

    assert exc.value.status_code == 422
    assert any("balance due" in error for error in exc.value.detail["errors"])
    generated.assert_not_called()


def test_missing_supplier_bank_details_leave_blank_cells():
    org_id, bank_id, supplier_id, invoice_id = (uuid4() for _ in range(4))
    invoice = SimpleNamespace(
        invoice_id=invoice_id,
        supplier_id=supplier_id,
        invoice_number="AP-005",
        due_date=date(2026, 12, 22),
        balance_due=Decimal("40.00"),
        currency_code="NGN",
    )
    supplier = SimpleNamespace(
        supplier_id=supplier_id, supplier_code="SUP-01", bank_details=None
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(
            first=SimpleNamespace(account_number="0123456789", currency_code="NGN")
        ),
        _scalar_result(rows=[invoice]),
        _scalar_result(rows=[supplier]),
    ]

    response = export_module.APInvoiceBankExportService(db, org_id).export(
        bank_account_id=bank_id, ids=[invoice_id]
    )

    row = list(load_workbook(BytesIO(response.body), read_only=True).active.values)[1]
    assert row[0] == "AP-005"
    assert row[1] in (None, "")
    assert row[2] == 40
    assert row[3].date() == date(2026, 12, 22)
    assert row[4] == "SUP-01"
    assert row[5] in (None, "")
    assert row[6] in (None, "")
    assert row[7] == "0123456789"
    assert response.headers["X-Incomplete-Bank-Rows"] == "1"


def test_unsupported_supplier_sort_code_exports_blank_with_warning():
    org_id, bank_id, supplier_id, invoice_id = (uuid4() for _ in range(4))
    invoice = SimpleNamespace(
        invoice_id=invoice_id,
        supplier_id=supplier_id,
        invoice_number="AP-006",
        due_date=date(2026, 12, 22),
        balance_due=Decimal("40.00"),
        currency_code="NGN",
    )
    supplier = SimpleNamespace(
        supplier_id=supplier_id,
        supplier_code="SUP-01",
        bank_details={
            "account_name": "Supplier Bank Name",
            "bank_name": "Moniepoint Microfinance Bank",
            "bank_code": "090405",
        },
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(
            first=SimpleNamespace(account_number="0123456789", currency_code="NGN")
        ),
        _scalar_result(rows=[invoice]),
        _scalar_result(rows=[supplier]),
    ]
    with patch(
        "app.services.finance.ap.invoice_bank_export.decrypt_supplier_account_number",
        return_value="0001234567",
    ):
        response = export_module.APInvoiceBankExportService(db, org_id).export(
            bank_account_id=bank_id, ids=[invoice_id]
        )

    row = list(load_workbook(BytesIO(response.body), read_only=True).active.values)[1]
    assert row[1] == "Supplier Bank Name"
    assert row[5] == "0001234567"
    assert row[6] in (None, "")
    assert response.headers["X-Incomplete-Bank-Rows"] == "1"


def test_zenith_workbook_uses_each_items_due_date():
    service = BankUploadService(MagicMock())
    result = service.generate_upload(
        items=[
            PaymentItem(
                reference="AP-001",
                beneficiary_name="Supplier A",
                amount=Decimal("100.50"),
                account_number="0001234567",
                bank_name="Example Bank",
                bank_code="058",
                beneficiary_code="SUP-01",
                due_date=date(2026, 12, 4),
            ),
            PaymentItem(
                reference="AP-002",
                beneficiary_name="Supplier B",
                amount=Decimal("25.25"),
                account_number="0002345678",
                bank_name="Example Bank",
                bank_code="058",
                beneficiary_code="SUP-02",
                due_date=date(2026, 12, 12),
            ),
        ],
        source_account_number="0123456789",
        payment_date=date(2026, 12, 2),
    )
    workbook = load_workbook(BytesIO(result.content), read_only=True)
    rows = list(workbook.active.values)

    assert len(rows) == 3
    assert [row[3].date() for row in rows[1:]] == [
        date(2026, 12, 4),
        date(2026, 12, 12),
    ]
    assert [row[0] for row in rows[1:]] == ["AP-001", "AP-002"]
    assert [row[7] for row in rows[1:]] == ["0123456789", "0123456789"]
