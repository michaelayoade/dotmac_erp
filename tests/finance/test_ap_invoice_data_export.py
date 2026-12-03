"""AP invoice data export needs no bank account or payment workflow."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from openpyxl import load_workbook

pytest.importorskip("dotmac_files")
pytest.importorskip("dotmac_kernel")

from app.services.finance.ap import invoice_data_export as export_module  # noqa: E402


def _scalar_result(*, rows=None):
    result = MagicMock()
    result.all.return_value = rows or []
    result.__iter__.return_value = iter(rows or [])
    return result


def _invoice(supplier_id, number, balance, due_date, status):
    return SimpleNamespace(
        invoice_id=uuid4(),
        supplier_id=supplier_id,
        invoice_number=number,
        due_date=due_date,
        balance_due=Decimal(balance),
        status=status,
    )


def _rows(content):
    workbook = load_workbook(BytesIO(content), read_only=True)
    return list(workbook.active.values)


def test_selected_export_uses_invoice_order_and_needs_no_debit_account(monkeypatch):
    org_id, supplier_id = uuid4(), uuid4()
    draft = _invoice(supplier_id, "AP-001", "100.50", date(2026, 12, 4), "DRAFT")
    partial = _invoice(
        supplier_id, "AP-002", "25.25", date(2026, 12, 12), "PARTIALLY_PAID"
    )
    supplier = SimpleNamespace(
        supplier_id=supplier_id,
        supplier_code="SUP-01",
        bank_details={
            "account_name": "Supplier Bank Name",
            "bank_name": "UBA",
            "bank_code": "033",
        },
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(rows=[partial, draft]),
        _scalar_result(rows=[supplier]),
    ]
    monkeypatch.setattr(
        export_module, "decrypt_supplier_account_number", lambda *_: "0001234567"
    )

    result = export_module.APInvoiceDataExportService(db, org_id).export(
        ids=[draft.invoice_id, partial.invoice_id]
    )

    rows = _rows(result.content)
    assert len(rows) == 3
    assert result.exported_count == 2
    assert result.missing_count == 0
    assert [row[0] for row in rows[1:]] == ["AP-001", "AP-002"]
    assert [row[2] for row in rows[1:]] == [100.5, 25.25]
    assert [row[3].date() for row in rows[1:]] == [
        date(2026, 12, 4),
        date(2026, 12, 12),
    ]
    assert all(row[1] == "Supplier Bank Name" for row in rows[1:])
    assert all(row[4:8] == ("SUP-01", "0001234567", "033", None) for row in rows[1:])
    assert (
        "zenith"
        not in " ".join(str(cell or "") for row in rows for cell in row).lower()
    )
    assert len(db.scalars.call_args_list) == 2
    for call in db.scalars.call_args_list:
        assert org_id in call.args[0].compile().params.values()
    db.add.assert_not_called()
    db.flush.assert_not_called()
    db.commit.assert_not_called()


def test_filtered_export_uses_applied_filters_without_status_override(monkeypatch):
    org_id, supplier_id = uuid4(), uuid4()
    invoice = _invoice(supplier_id, "AP-003", "1.00", date(2026, 12, 18), "VOID")
    supplier = SimpleNamespace(
        supplier_id=supplier_id, supplier_code="SUP-01", bank_details=None
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(rows=[invoice]),
        _scalar_result(rows=[supplier]),
    ]
    statement = MagicMock()
    statement.execution_options.return_value = "filtered statement"
    query = MagicMock(return_value=statement)
    monkeypatch.setattr(export_module, "build_invoice_query", query)

    result = export_module.APInvoiceDataExportService(db, org_id).export(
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
    assert _rows(result.content)[1][0] == "AP-003"


def test_zero_balance_and_missing_supplier_bank_details_export_with_blanks():
    org_id, supplier_id = uuid4(), uuid4()
    invoice = _invoice(supplier_id, "AP-004", "0", date(2026, 12, 20), "PAID")
    supplier = SimpleNamespace(
        supplier_id=supplier_id, supplier_code="SUP-01", bank_details=None
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(rows=[invoice]),
        _scalar_result(rows=[supplier]),
    ]

    result = export_module.APInvoiceDataExportService(db, org_id).export(
        ids=[invoice.invoice_id]
    )

    row = _rows(result.content)[1]
    assert row[0] == "AP-004"
    assert row[1] is None
    assert row[2] == 0
    assert row[4] == "SUP-01"
    assert row[5:8] == (None, None, None)


def test_supplier_sort_code_is_preserved_and_formula_like_reference_is_text(
    monkeypatch,
):
    org_id, supplier_id = uuid4(), uuid4()
    invoice = _invoice(supplier_id, "=AP-005", "40", None, "SUBMITTED")
    supplier = SimpleNamespace(
        supplier_id=supplier_id,
        supplier_code="SUP-01",
        bank_details={
            "account_name": "Supplier Bank Name",
            "bank_name": "Other Bank",
            "bank_code": "090405",
        },
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(rows=[invoice]),
        _scalar_result(rows=[supplier]),
    ]
    monkeypatch.setattr(
        export_module, "decrypt_supplier_account_number", lambda *_: "0001234567"
    )

    result = export_module.APInvoiceDataExportService(db, org_id).export(
        ids=[invoice.invoice_id]
    )

    workbook = load_workbook(BytesIO(result.content), read_only=True)
    row = list(workbook.active.rows)[1]
    assert row[0].value == "=AP-005"
    assert row[0].data_type == "s"
    assert row[3].value is None
    assert row[5].value == "0001234567"
    assert row[6].value == "090405"


def test_selected_export_with_missing_or_no_ids_downloads_header_only():
    org_id = uuid4()
    db = MagicMock()
    db.scalars.return_value = _scalar_result(rows=[])

    missing = export_module.APInvoiceDataExportService(db, org_id).export(ids=[uuid4()])
    empty = export_module.APInvoiceDataExportService(db, org_id).export(ids=[])

    assert len(_rows(missing.content)) == 1
    assert len(_rows(empty.content)) == 1
    assert (missing.exported_count, missing.missing_count) == (0, 1)
    assert (empty.exported_count, empty.missing_count) == (0, 0)


def test_missing_selected_invoice_is_reported_without_blocking_available_rows():
    org_id, supplier_id = uuid4(), uuid4()
    invoice = _invoice(supplier_id, "AP-006", "8", date(2026, 12, 30), "DRAFT")
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(rows=[invoice]),
        _scalar_result(rows=[]),
    ]

    result = export_module.APInvoiceDataExportService(db, org_id).export(
        ids=[uuid4(), invoice.invoice_id]
    )

    assert [row[0] for row in _rows(result.content)[1:]] == ["AP-006"]
    assert (result.exported_count, result.missing_count) == (1, 1)


def test_control_characters_are_removed_and_debit_account_remains_blank(monkeypatch):
    org_id, supplier_id = uuid4(), uuid4()
    invoice = _invoice(supplier_id, "AP\x01-007", "10", date(2026, 12, 31), "PAID")
    supplier = SimpleNamespace(
        supplier_id=supplier_id,
        supplier_code="SUP\x02-01",
        bank_details={"account_name": "Example\x03 Name", "bank_code": "033"},
    )
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(rows=[invoice]),
        _scalar_result(rows=[supplier]),
    ]
    monkeypatch.setattr(
        export_module, "decrypt_supplier_account_number", lambda *_: "0001234567"
    )

    result = export_module.APInvoiceDataExportService(db, org_id).export(
        ids=[invoice.invoice_id]
    )

    row = _rows(result.content)[1]
    assert row[0] == "AP-007"
    assert row[1] == "Example Name"
    assert row[4:8] == ("SUP-01", "0001234567", "033", None)


def test_selected_export_reads_large_selection_in_batches(monkeypatch):
    monkeypatch.setattr(export_module, "_BATCH_SIZE", 1)
    org_id, supplier_id = uuid4(), uuid4()
    first = _invoice(supplier_id, "AP-008", "1", None, "DRAFT")
    second = _invoice(supplier_id, "AP-009", "2", None, "PAID")
    db = MagicMock()
    db.scalars.side_effect = [
        _scalar_result(rows=[first]),
        _scalar_result(rows=[]),
        _scalar_result(rows=[second]),
        _scalar_result(rows=[]),
    ]

    result = export_module.APInvoiceDataExportService(db, org_id).export(
        ids=[first.invoice_id, second.invoice_id]
    )

    assert [row[0] for row in _rows(result.content)[1:]] == ["AP-008", "AP-009"]
    assert result.exported_count == 2
    assert len(db.scalars.call_args_list) == 4
