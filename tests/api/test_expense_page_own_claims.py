"""Expense pages: claim actions need finance access, a right to read all, or ownership.

Also: technicians are refused on submit and delete like on the other pages, and
cash advances are never decided by the person they belong to.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.expense import web_claims
from app.web import deps as web_deps
from app.web.finance import exp as expense_pages

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.seed_rbac import ROLE_PERMISSIONS  # noqa: E402

ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")
ME = uuid.uuid4()
OTHER = uuid.uuid4()


def _auth(role, person=ME):
    return web_deps.WebAuthContext(
        is_authenticated=True,
        person_id=person,
        organization_id=ORG,
        roles=[role],
        scopes=sorted(ROLE_PERMISSIONS[role]),
    )


class _Db:
    def __init__(self, owner_person):
        self.owner_person = owner_person
        self.calls = 0

    def scalar(self, *_a, **_k):
        self.calls += 1
        # first lookup: the claim owner; later ones belong to someone else
        return self.owner_person if self.calls == 1 else uuid.uuid4()

    def commit(self):
        pass

    def rollback(self):
        pass

    def flush(self):
        pass


def _client(auth, owner_person):
    app = FastAPI()
    app.include_router(expense_pages.router)
    app.dependency_overrides[web_deps.require_web_auth] = lambda: auth
    app.dependency_overrides[web_deps.get_db_for_org] = lambda: _Db(owner_person)
    return TestClient(app, raise_server_exceptions=False, follow_redirects=False)


ACTIONS = [
    ("POST", "/expense/claims/{id}/submit", {}),
    ("POST", "/expense/claims/{id}/cancel", {}),
    ("POST", "/expense/claims/{id}/resubmit", {}),
    ("POST", "/expense/claims/{id}/delete", {}),
    ("POST", "/expense/claims/{id}/comments", {"content": "hello"}),
]
SERVICE_CALLS = ["submit_claim", "cancel_claim", "resubmit_claim", "delete_claim"]


def _act(role, owner_person, path, data, person=ME):
    with patch.object(web_claims, "ExpenseService") as service:
        service.return_value.submit_claim.return_value = MagicMock(success=True)
        response = _client(_auth(role, person), owner_person).request(
            "POST", path.format(id=uuid.uuid4()), data=data
        )
    return response, service


def _touched(service):
    return [c[0] for c in service.return_value.method_calls]


@pytest.mark.parametrize("method,path,data", ACTIONS)
def test_staff_on_a_colleagues_claim_get_the_not_found_redirect(method, path, data):
    response, service = _act("employee", OTHER, path, data)
    assert response.status_code == 302
    assert response.headers["location"] == "/expense/claims/list?error=not_found"
    assert not set(_touched(service)) & set(SERVICE_CALLS)


@pytest.mark.parametrize("method,path,data", ACTIONS)
def test_a_missing_claim_gets_the_same_redirect(method, path, data):
    response, _ = _act("employee", None, path, data)
    assert response.headers["location"] == "/expense/claims/list?error=not_found"


@pytest.mark.parametrize("method,path,data", ACTIONS)
def test_staff_may_act_on_their_own_claim(method, path, data):
    response, _ = _act("employee", ME, path, data)
    assert response.headers.get("location") != "/expense/claims/list?error=not_found"
    assert response.status_code != 403


@pytest.mark.parametrize("method,path,data", ACTIONS)
def test_finance_manager_without_the_read_right_still_works(method, path, data):
    assert "expense:claims:read" not in ROLE_PERMISSIONS["finance_manager"]
    response, _ = _act("finance_manager", OTHER, path, data)
    assert response.headers.get("location") != "/expense/claims/list?error=not_found"


@pytest.mark.parametrize("method,path,data", ACTIONS)
def test_someone_who_reads_all_claims_works(method, path, data):
    response, _ = _act("expense_approver", OTHER, path, data)
    assert response.headers.get("location") != "/expense/claims/list?error=not_found"


@pytest.mark.parametrize(
    "path", ["/expense/claims/{id}/submit", "/expense/claims/{id}/delete"]
)
def test_technicians_are_refused_on_submit_and_delete(path):
    response, service = _act("technician", ME, path, {})
    assert response.status_code == 403
    assert not set(_touched(service)) & set(SERVICE_CALLS)


@pytest.mark.parametrize(
    "action", ["submit", "cancel", "resubmit", "delete", "comments"]
)
def test_both_mounts_use_the_same_functions(action):
    from app.main import app

    found = {
        r.path: r.endpoint
        for r in app.routes
        if getattr(r, "path", "").endswith(f"/claims/{{claim_id}}/{action}")
        and getattr(r, "endpoint", None) is not None
        and r.endpoint.__module__ == "app.web.finance.exp"
    }
    assert {"/expense", "/finance/expense"} <= {
        path.removesuffix(f"/claims/{{claim_id}}/{action}") for path in found
    }
    assert len(set(found.values())) == 1


@pytest.mark.parametrize("method,path,data", ACTIONS)
def test_a_manager_without_other_rights_is_treated_as_staff_on_these_pages(
    method, path, data
):
    response, service = _act("department_manager", OTHER, path, data)
    assert response.status_code == 403 or (
        response.headers.get("location") == "/expense/claims/list?error=not_found"
    )
    assert not set(_touched(service)) & set(SERVICE_CALLS)


# ---- comments: also the claimant's own approver ----------------------------------


class _SeqDb(_Db):
    """Returns the given answers in order, then a claim stand-in."""

    def __init__(self, *answers):
        self.answers = list(answers)

    def scalar(self, *_a, **_k):
        return self.answers.pop(0) if self.answers else object()


def _comment(db, prefix=""):
    app = FastAPI()
    app.include_router(expense_pages.router)
    app.include_router(expense_pages.router, prefix="/finance")
    auth = _auth("department_manager")
    app.dependency_overrides[web_deps.require_web_auth] = lambda: auth
    app.dependency_overrides[web_deps.get_db_for_org] = lambda: db
    client = TestClient(app, raise_server_exceptions=False, follow_redirects=False)
    with patch.object(web_claims, "comment_service") as comments:
        response = client.post(
            f"{prefix}/expense/claims/{uuid.uuid4()}/comments", data={"content": "hi"}
        )
    return response, comments


@pytest.mark.parametrize("prefix", ["", "/finance"])
def test_a_manager_may_comment_on_their_own_teams_claim(prefix):
    mine = uuid.uuid4()
    # owner person, my employee record, the claimant's approver
    response, comments = _comment(_SeqDb(OTHER, mine, mine), prefix)
    assert response.headers["location"].endswith("action=comment_added")
    comments.add_comment.assert_called_once()


@pytest.mark.parametrize("prefix", ["", "/finance"])
def test_another_teams_claim_gets_the_normal_redirect(prefix):
    response, comments = _comment(_SeqDb(OTHER, uuid.uuid4(), uuid.uuid4()), prefix)
    assert response.headers["location"] == "/expense/claims/list?error=not_found"
    comments.add_comment.assert_not_called()


@pytest.mark.parametrize("prefix", ["", "/finance"])
def test_a_manager_without_an_employee_record_gets_the_redirect(prefix):
    response, comments = _comment(_SeqDb(OTHER, None), prefix)
    assert response.headers["location"] == "/expense/claims/list?error=not_found"
    comments.add_comment.assert_not_called()


def test_other_actions_do_not_take_the_approver_rule():
    mine = uuid.uuid4()
    app = FastAPI()
    app.include_router(expense_pages.router)
    auth = _auth("department_manager")
    app.dependency_overrides[web_deps.require_web_auth] = lambda: auth
    app.dependency_overrides[web_deps.get_db_for_org] = lambda: _SeqDb(
        OTHER, mine, mine
    )
    client = TestClient(app, raise_server_exceptions=False, follow_redirects=False)
    with patch.object(web_claims, "ExpenseService") as service:
        response = client.post(f"/expense/claims/{uuid.uuid4()}/cancel")
    assert response.headers["location"] == "/expense/claims/list?error=not_found"
    service.return_value.cancel_claim.assert_not_called()
