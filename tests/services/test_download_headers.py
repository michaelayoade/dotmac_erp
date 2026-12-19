"""One Content-Disposition helper for file names with any characters."""

from __future__ import annotations

import pathlib
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import pytest

from app.api.files import download_staged_form_attachment
from app.services.download_headers import content_disposition
from app.services.expense.web_claims import ExpenseClaimsWebMixin

NAMES = [
    "receipt.pdf",
    "Reçu.pdf",
    "Screenshot 2026-12-19 at 2.15.00\u202fPM.png",
    "Receipt \u2013 fuel.pdf",
    "\u20a65000.jpg",
    'a"b\\c\r\nd.pdf',
    "name with spaces.pdf",
    "100%.pdf",
    "semi;colon.pdf",
    "emoji \U0001f600.png",
    "\u4e2d\u6587.pdf",
    "tab\tname.pdf",
    "a" * 200 + ".pdf",
]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("kind", ["inline", "attachment"])
def test_header_is_latin1_safe_and_keeps_the_real_name(kind, name):
    header = content_disposition(kind, name)

    header.encode("latin-1")
    start, _, extended = header.partition("; filename*=UTF-8''")
    assert start.startswith(f'{kind}; filename="') and start.endswith('"')
    plain = start[len(kind) + len('; filename="') : -1]
    assert plain.isascii() and plain.isprintable()
    assert not any(c in plain for c in '"\\\r\n')
    assert unquote(extended) == name
    assert "\r" not in header and "\n" not in header


def test_empty_name_uses_the_fallback():
    assert content_disposition("inline", "", "receipt").startswith(
        'inline; filename="receipt"'
    )
    assert content_disposition("attachment", None).startswith(
        'attachment; filename="download"'
    )


def test_ordinary_name_is_unchanged():
    assert content_disposition("inline", "receipt.pdf") == (
        "inline; filename=\"receipt.pdf\"; filename*=UTF-8''receipt.pdf"
    )


@pytest.mark.parametrize("name", NAMES)
def test_receipt_handler_uses_the_helper(name):
    assert ExpenseClaimsWebMixin._inline_disposition(name) == content_disposition(
        "inline", name, "receipt"
    )


@pytest.mark.parametrize("name", NAMES)
def test_staged_form_route_header(name):
    org_id, file_id = uuid.uuid4(), uuid.uuid4()
    target = SimpleNamespace(
        original_filename=name, detected_media_type="application/pdf", size_bytes=3
    )
    readable = MagicMock()
    readable.__enter__.return_value = readable
    readable.__exit__.return_value = False
    readable.read.side_effect = [b"abc", b""]
    auth = SimpleNamespace(
        organization_id=org_id,
        person_id=uuid.uuid4(),
        has_module_access=lambda module: True,
    )
    with (
        patch("app.api.files._open_staged", return_value=(target, readable)),
        patch(
            "app.api.files.file_access.form_answer_applicant",
            return_value=uuid.uuid4(),
        ),
    ):
        response = download_staged_form_attachment(
            org_id, file_id, auth=auth, db=MagicMock()
        )
    response.headers["content-disposition"].encode("latin-1")
    assert response.headers["content-disposition"] == content_disposition(
        "inline", name, "file"
    )


ROUTE_FILES = [
    "app/api/files.py",
    "app/services/support/web_attachments.py",
    "app/services/pm/attachment.py",
    "app/services/people/discipline/attachment_service.py",
    "app/services/people/self_service_web.py",
    "app/web/people/hr/employee_extended.py",
    "app/web/people/hr/handbook.py",
    "app/web/people/settings.py",
    "app/web/sla_policies.py",
]


@pytest.mark.parametrize("path", ROUTE_FILES)
def test_routes_that_serve_user_named_files_use_the_helper(path):
    root = pathlib.Path(__file__).resolve().parents[2]
    source = (root / path).read_text()
    assert "content_disposition" in source or "_inline_disposition" in source
    for line in source.splitlines():
        if "Content-Disposition" in line:
            assert 'filename="{' not in line and "filename={" not in line, path
