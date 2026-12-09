"""The data-changes page must not scan the full audit history to open."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from app.services.admin.web._legacy import LegacyAdminWebService
from app.services.admin.web.operations import AdminOperationsMixin
from app.templates import templates


def _audit_row(number: int) -> SimpleNamespace:
    return SimpleNamespace(
        audit_id=uuid4(),
        occurred_at=datetime(2026, 12, 9, tzinfo=UTC),
        table_schema="ar",
        table_name="invoice",
        record_id=str(number),
        action=SimpleNamespace(value="UPDATE"),
        changed_fields=[],
        old_values=None,
        new_values=None,
        user_id=None,
        ip_address=None,
        reason=None,
        correlation_id=None,
        hash_chain=None,
    )


@pytest.mark.parametrize(
    "context_builder",
    [
        LegacyAdminWebService.data_changes_context,
        AdminOperationsMixin.data_changes_context,
    ],
)
@pytest.mark.parametrize(
    "page,returned,visible,has_next", [(1, 21, 20, True), (2, 1, 1, False)]
)
def test_data_changes_reads_only_one_bounded_page(
    context_builder, page, returned, visible, has_next
):
    db = MagicMock()
    db.scalars.return_value.all.return_value = [
        _audit_row(number) for number in range(returned)
    ]

    result = context_builder(
        db,
        organization_id=uuid4(),
        module="ar",
        entity="invoice",
        action="UPDATE",
        search="",
        page=page,
        limit=20,
    )

    assert len(result["logs"]) == visible
    assert result["has_next"] is has_next
    assert result["page"] == page
    statement = db.scalars.call_args.args[0]
    compiled = str(statement.compile(compile_kwargs={"literal_binds": True}))
    assert "LIMIT 21" in compiled
    assert f"OFFSET {(page - 1) * 20}" in compiled
    assert "audit_log.organization_id" in compiled
    db.scalar.assert_not_called()
    db.execute.assert_not_called()


def test_data_changes_navigation_keeps_filters():
    markup = templates.env.from_string(
        '{% from "components/macros.html" import pagination_without_total %}'
        "{{ pagination_without_total(page=2, has_next=true, shown_count=20, "
        'search="invoice 1", filters={"module": "ar", "action": "UPDATE"}) }}'
    ).render()

    assert (
        'href="?page=1&amp;search=invoice%201&amp;module=ar&amp;action=UPDATE"'
        in markup
    )
    assert (
        'href="?page=3&amp;search=invoice%201&amp;module=ar&amp;action=UPDATE"'
        in markup
    )
