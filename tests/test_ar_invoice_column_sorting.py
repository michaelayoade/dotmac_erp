"""AR invoice sorting applies before pagination."""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.services.finance.ar.web.invoice_web import InvoiceWebService


@pytest.mark.parametrize(
    ("sort", "expected_expression"),
    [
        ("purpose", "coalesce(ar.invoice.purpose"),
        ("tax_amount", "ar.invoice.tax_amount"),
        ("balance_due", "ar.invoice.balance_due"),
        ("customer_name", "coalesce(nullif(ar.customer.trading_name"),
    ],
)
@pytest.mark.parametrize("sort_dir", ["asc", "desc"])
def test_ar_invoice_sort_uses_selected_column_before_pagination(
    monkeypatch: pytest.MonkeyPatch, sort: str, expected_expression: str, sort_dir: str
) -> None:
    db = MagicMock()
    db.execute.return_value.all.return_value = []
    db.scalar.return_value = 0
    monkeypatch.setattr(
        "app.services.finance.ar.web.invoice_web.customer_service.list",
        lambda *_args, **_kwargs: [],
    )

    InvoiceWebService.list_invoices_context(
        db=db,
        organization_id=str(uuid4()),
        search="invoice",
        customer_id=None,
        status=None,
        start_date=None,
        end_date=None,
        page=2,
        limit=25,
        sort=sort,
        sort_dir=sort_dir,
    )

    statement = db.execute.call_args.args[0]
    sql = str(statement)
    assert "ar.invoice.organization_id" in sql
    assert expected_expression in sql
    assert f" {sort_dir.upper()}, ar.invoice.invoice_date DESC" in sql
    assert "ar.invoice.invoice_id" in sql
    assert statement._limit_clause.value == 25
    assert statement._offset_clause.value == 25
