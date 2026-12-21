"""The Sub receiving-account settings page and the held-payment panel."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import jinja2
import pytest
from starlette.datastructures import FormData
from starlette.requests import Request

from app.models.sync import SyncHistory, SyncJobStatus
from app.models.sync.sync_history import HELD_PAYMENTS_ENTRY
from app.services.admin import sub_receiving_accounts_web as web
from app.services.dotmac_sub import held_payments
from app.services.dotmac_sub.client import (
    CollectionAccountRecord,
    DotmacSubAuthenticationError,
    DotmacSubAuthorizationError,
    DotmacSubError,
)
from app.services.dotmac_sub.held_payments import HeldPaymentRow, HeldPayments
from app.services.dotmac_sub.receiving_accounts import ReceivingAccountSettingsError
from app.templates import templates
from app.web import admin as admin_routes
from app.web.deps import require_admin_access

ORG = uuid.uuid4()
ACCOUNT = str(uuid.uuid4())
BANK = str(uuid.uuid4())
OTHER_BANK = str(uuid.uuid4())
FULL_NUMBER = "0123456789"


def sub_account(account_id=ACCOUNT, name="Main", currency="NGN"):
    return CollectionAccountRecord(account_id, name, "Example", "6789", currency, True)


@pytest.fixture
def world(monkeypatch):
    state = SimpleNamespace(
        listing=web.SubAccountsListing("ok", {ACCOUNT: sub_account()}),
        saved={},
        cash=None,
        held=HeldPayments((), 0, None),
        options=[
            {"id": BANK, "label": "Main - Example (NGN)", "currency": "NGN"},
            {"id": OTHER_BANK, "label": "Dollar - Example (USD)", "currency": "USD"},
        ],
    )
    monkeypatch.setattr(web, "load_sub_accounts", lambda db, org: state.listing)
    monkeypatch.setattr(web, "read_bank_map", lambda db, org: dict(state.saved))
    monkeypatch.setattr(web, "read_cash_bank", lambda db, org: state.cash)
    monkeypatch.setattr(web, "eligible_bank_options", lambda db, org: state.options)
    monkeypatch.setattr(web, "latest_held_payments", lambda db, org: state.held)
    return state


def render(context):
    """Render the page against a stub base so only its own markup is checked."""
    env = templates.env.overlay(
        loader=jinja2.ChoiceLoader(
            [
                jinja2.DictLoader(
                    {
                        "admin/base_admin.html": (
                            "{% block page_title %}{% endblock %}"
                            "{% block content %}{% endblock %}"
                        )
                    }
                ),
                templates.env.loader,
            ]
        )
    )
    request = SimpleNamespace(
        state=SimpleNamespace(
            csrf_form='<input type="hidden" name="csrf_token" value="t">'
        ),
        query_params={},
    )
    return env.get_template("admin/settings/sub_receiving_accounts.html").render(
        request=request, **context
    )


# ---- reading Sub -----------------------------------------------------------


calls: list = []


def listing_with(monkeypatch, *, configured=True, error=None, accounts=()):
    calls.clear()

    class Client:
        def __init__(self, config):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_collection_accounts(self, **kwargs):
            calls.append((dict(vars(config)), kwargs))
            if error is not None:
                raise error
            return list(accounts)

    import app.services.dotmac_sub as sub_package

    config = SimpleNamespace(
        is_configured=lambda: configured, timeout=60.0, max_retries=3
    )
    monkeypatch.setattr(
        sub_package.DotmacSubConfig, "for_org", classmethod(lambda cls, db, org: config)
    )
    monkeypatch.setattr(sub_package, "DotmacSubClient", Client)
    return web.load_sub_accounts(MagicMock(), ORG)


def test_listing_ok(monkeypatch):
    listing = listing_with(monkeypatch, accounts=[sub_account()])
    assert listing.status == "ok" and list(listing.accounts) == [ACCOUNT]


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({"configured": False}, "not_configured"),
        ({"error": DotmacSubAuthenticationError("no", status_code=401)}, "refused"),
        ({"error": DotmacSubAuthorizationError("no", status_code=403)}, "refused"),
        ({"error": DotmacSubError("down")}, "unreachable"),
        ({"error": OSError("boom")}, "unreachable"),
    ],
)
def test_listing_failures_never_raise(monkeypatch, kwargs, status):
    listing = listing_with(monkeypatch, **kwargs)
    assert (listing.status, listing.accounts) == (status, {})


# ---- the page --------------------------------------------------------------


def test_page_lists_sub_accounts_by_name_and_last_four_only(world):
    context = web.sub_receiving_accounts_web_service.page_context(MagicMock(), ORG)
    html = render(context)
    assert "Main" in html and "6789" in html
    assert FULL_NUMBER not in html
    assert 'name="receiving__' + ACCOUNT + '"' in html
    assert 'name="cash_bank_account_id"' in html
    assert 'name="csrf_token"' in html


def test_page_opens_when_sub_is_down_and_keeps_saved_choices(world):
    world.listing = web.SubAccountsListing("unreachable", {})
    world.saved = {ACCOUNT: BANK}
    world.cash = BANK
    context = web.sub_receiving_accounts_web_service.page_context(MagicMock(), ORG)
    assert context["sub_status"] == "unreachable"
    assert [(r["account_id"], r["selected"], r["listed"]) for r in context["rows"]] == [
        (ACCOUNT, BANK, False)
    ]
    html = render(context)
    assert "Dotmac Sub could not be reached." in html
    assert f'<option value="{BANK}" selected>' in html
    assert html.count(f'<option value="{BANK}" selected>') == 2  # row and cash


@pytest.mark.parametrize("status", ["refused", "not_configured"])
def test_page_says_when_sub_refuses_or_is_unconfigured(world, status):
    world.listing = web.SubAccountsListing(status, {})
    html = render(web.sub_receiving_accounts_web_service.page_context(MagicMock(), ORG))
    assert web._STATUS_TEXT[status] in html


def test_a_saved_bank_that_is_no_longer_eligible_stays_selected_not_dropped(world):
    gone = str(uuid.uuid4())
    world.saved = {ACCOUNT: gone}
    world.cash = gone
    context = web.sub_receiving_accounts_web_service.page_context(MagicMock(), ORG)
    html = render(context)
    assert html.count(f'<option value="{gone}" selected>Unavailable bank account') == 2


def test_row_options_follow_the_sub_account_currency(world):
    html = render(web.sub_receiving_accounts_web_service.page_context(MagicMock(), ORG))
    row = html.split('name="receiving__' + ACCOUNT + '"')[1].split("</select>")[0]
    assert BANK in row and OTHER_BANK not in row
    cash = html.split('name="cash_bank_account_id"')[1]
    assert BANK in cash and OTHER_BANK in cash


def test_page_shows_refusals_and_the_held_panel(world):
    world.held = HeldPayments(
        (
            HeldPaymentRow("Bank Transfer", "Main", ACCOUNT, 4),
            HeldPaymentRow("Cash", None, None, 1),
        ),
        5,
        datetime(2026, 12, 20, tzinfo=timezone.utc),
    )
    context = web.sub_receiving_accounts_web_service.page_context(MagicMock(), ORG)
    context["errors"] = ["Main: bank account is not active"]
    html = render(context)
    assert "Main: bank account is not active" in html
    assert "Payments held: 5" in html and "Bank Transfer" in html and "Cash" in html
    assert 'href="/admin/settings/payments/sub-receiving-accounts"' in html


def test_nothing_held_shows_no_panel(world):
    html = render(web.sub_receiving_accounts_web_service.page_context(MagicMock(), ORG))
    assert "Payments held" not in html


def test_template_has_no_unsafe_filters_or_prose():
    source = Path("templates/admin/settings/sub_receiving_accounts.html").read_text()
    assert "| safe" in source and source.count("| safe") == 1  # the CSRF field
    assert "<p " not in source


# ---- saving ----------------------------------------------------------------


def test_save_passes_posted_rows_and_cash_through(world, monkeypatch):
    seen = {}

    def fake_save(db, org, choice, *, listed, changed_by_id, known_ids=()):
        seen.update(
            rows=dict(choice.rows),
            cash=choice.cash,
            listed=set(listed),
            who=changed_by_id,
        )

    monkeypatch.setattr(web, "save_receiving_accounts", fake_save)
    errors, _ = web.sub_receiving_accounts_web_service.save(
        MagicMock(),
        ORG,
        {
            "receiving__" + ACCOUNT: BANK,
            "cash_bank_account_id": "",
            "csrf_token": "t",
            "other": "x",
        },
        changed_by_id="user-1",
    )
    assert errors == []
    assert seen == {
        "rows": {ACCOUNT: BANK},
        "cash": "",
        "listed": {ACCOUNT},
        "who": "user-1",
    }


def test_save_without_cash_field_leaves_cash_untouched(world, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        web,
        "save_receiving_accounts",
        lambda db, org, choice, **kw: seen.update(cash=choice.cash),
    )
    web.sub_receiving_accounts_web_service.save(MagicMock(), ORG, {})
    assert seen == {"cash": None}


def test_refused_save_returns_reasons_and_keeps_the_session_usable(world, monkeypatch):
    def refuse(*args, **kwargs):
        raise ReceivingAccountSettingsError(["Main: bank account is not active"])

    monkeypatch.setattr(web, "save_receiving_accounts", refuse)
    db = MagicMock()
    errors, listing = web.sub_receiving_accounts_web_service.save(db, ORG, {})
    assert errors == ["Main: bank account is not active"]
    assert listing is world.listing
    # A rollback would clear the tenant scope the page needs to list banks.
    db.rollback.assert_not_called()


# ---- the routes ------------------------------------------------------------

PATH = "/admin/settings/payments/sub-receiving-accounts"


def route(method):
    found = [
        r for r in admin_routes.router.routes if r.path == PATH and method in r.methods
    ]
    assert len(found) == 1
    return found[0]


def test_routes_sit_behind_the_admin_dependency_like_the_other_payment_settings():
    assert any(
        d.dependency is require_admin_access for d in admin_routes.router.dependencies
    )
    route("GET")
    route("POST")


def request_for(method="POST"):
    return Request({"type": "http", "method": method, "path": PATH, "headers": []})


def auth():
    return SimpleNamespace(organization_id=ORG, user_id=uuid.uuid4(), is_admin=True)


def test_post_redirects_after_a_successful_save(monkeypatch):
    calls = []
    monkeypatch.setattr(
        admin_routes.sub_receiving_accounts_web_service,
        "save",
        lambda db, org, data, **kw: calls.append((org, data, kw)) or ([], None),
    )
    request = request_for()
    request.state.csrf_form = FormData(
        [("receiving__" + ACCOUNT, BANK), ("csrf_token", "t")]
    )
    response = asyncio.run(
        route("POST").endpoint(request=request, db=MagicMock(), auth=auth())
    )
    assert (
        response.status_code == 303
        and response.headers["location"] == PATH + "?saved=1"
    )
    assert calls[0][0] == ORG and calls[0][1]["receiving__" + ACCOUNT] == BANK


def test_post_reshows_the_page_with_reasons_when_refused(monkeypatch):
    service = admin_routes.sub_receiving_accounts_web_service
    monkeypatch.setattr(
        service,
        "save",
        lambda *a, **k: (["Main: bank account is not active"], "listing"),
    )
    refill = {}
    monkeypatch.setattr(
        service,
        "page_context",
        lambda db, org, **kw: refill.update(kw) or {"rows": []},
    )
    monkeypatch.setattr(admin_routes, "_admin_base_context", lambda *a, **k: {})
    rendered = {}
    monkeypatch.setattr(
        admin_routes.templates,
        "TemplateResponse",
        lambda request, name, context: (
            rendered.update(name=name, context=context) or "page"
        ),
    )
    request = request_for()
    request.state.csrf_form = FormData([])
    out = asyncio.run(
        route("POST").endpoint(request=request, db=MagicMock(), auth=auth())
    )
    assert out == "page"
    assert rendered["name"] == "admin/settings/sub_receiving_accounts.html"
    assert rendered["context"]["errors"] == ["Main: bank account is not active"]
    # The page is shown again from the first listing and the posted values.
    assert refill["listing"] == "listing" and "posted" in refill


# ---- the held panel's source ----------------------------------------------


def history(entity_types, *, held=None, status=SyncJobStatus.COMPLETED, minute=0):
    run = SyncHistory()
    run.entity_types = entity_types
    run.status = status
    run.started_at = datetime(2026, 12, 20, 10, minute, tzinfo=timezone.utc)
    run.completed_at = run.started_at
    run.errors = None
    if held is not None:
        run.record_held_payments(held)
    return run


def latest(monkeypatch, runs):
    db = MagicMock()
    db.scalars.return_value.all.return_value = runs
    return held_payments.latest_held_payments(db, ORG)


ROWS = [
    {
        "channel": "Bank Transfer",
        "receiving_account": "Main",
        "receiving_account_id": ACCOUNT,
        "count": 3,
    },
    {
        "channel": "Cash",
        "receiving_account": None,
        "receiving_account_id": None,
        "count": 0,
    },
]


def test_held_count_reads_the_newest_run_that_covered_payments(monkeypatch):
    runs = [
        history(["resellers"], minute=9),  # did not read payments: skipped
        history(["payments"], held=ROWS, minute=5),
        history(["payments"], held=[{"channel": "x", "count": 9}], minute=1),
    ]
    result = latest(monkeypatch, runs)
    assert result.total == 3
    assert [(r.channel, r.receiving_account, r.count) for r in result.rows] == [
        ("Bank Transfer", "Main", 3)
    ]


def test_held_count_clears_once_a_later_run_holds_nothing(monkeypatch):
    runs = [
        history(["payments"], minute=7),  # payments went in: no held entry
        history(["payments"], held=ROWS, minute=3),
    ]
    assert latest(monkeypatch, runs).total == 0


@pytest.mark.parametrize(
    "types", [["payments_reconciliation"], ["full_reconciliation"]]
)
def test_reconciliation_runs_also_report_held_payments(monkeypatch, types):
    assert latest(monkeypatch, [history(types, held=ROWS)]).total == 3


def test_no_run_means_nothing_held(monkeypatch):
    result = latest(monkeypatch, [])
    assert (result.total, result.rows, result.as_of) == (0, (), None)


def test_held_query_is_scoped_to_the_organization_and_finished_runs():
    db = MagicMock()
    db.scalars.return_value.all.return_value = []
    held_payments.latest_held_payments(db, ORG)
    statement = db.scalars.call_args.args[0]
    sql = str(statement.compile())
    assert "organization_id" in sql and "source_system" in sql and "status IN" in sql
    assert ORG in statement.compile().params.values()


def test_stored_entry_has_counts_and_names_only():
    run = history(
        ["payments"],
        held=[
            {
                "channel": "Cash",
                "receiving_account": None,
                "receiving_account_id": None,
                "count": 2,
            }
        ],
    )
    entry = next(e for e in run.errors if e["name"] == HELD_PAYMENTS_ENTRY)
    assert set(entry) == {"doctype", "name", "error", "held"}
    assert "amount" not in str(entry) and "customer" not in str(entry)


def test_reader_ignores_malformed_stored_rows(monkeypatch):
    run = history(["payments"])
    run.errors = [
        {
            "name": HELD_PAYMENTS_ENTRY,
            "held": ["junk", {"count": "x"}, {"count": -1}, {"channel": 5, "count": 2}],
        }
    ]
    result = latest(monkeypatch, [run])
    assert [(r.channel, r.count) for r in result.rows] == [(None, 2)]


# ---- review fixes ----------------------------------------------------------


def test_listing_is_one_short_attempt_including_inactive_accounts(monkeypatch):
    listing_with(monkeypatch, accounts=[sub_account()])
    config, kwargs = calls[0]
    assert config["max_retries"] == 1 and config["timeout"] <= 5
    assert "include_inactive" not in kwargs and kwargs["total_seconds"] <= 10


def test_both_routes_keep_blocking_work_off_the_event_loop(monkeypatch):
    seen = []

    async def fake_threadpool(func, *args, **kwargs):
        seen.append(func)
        return func(*args, **kwargs)

    monkeypatch.setattr(admin_routes, "run_in_threadpool", fake_threadpool)
    service = admin_routes.sub_receiving_accounts_web_service
    monkeypatch.setattr(service, "page_context", lambda db, org, **kw: {"rows": []})
    monkeypatch.setattr(service, "save", lambda *a, **k: ([], None))
    monkeypatch.setattr(admin_routes, "_admin_base_context", lambda *a, **k: {})
    monkeypatch.setattr(
        admin_routes.templates, "TemplateResponse", lambda *a, **k: "page"
    )
    # The GET route is a plain function: FastAPI runs it in its own thread.
    assert not asyncio.iscoroutinefunction(route("GET").endpoint)
    request = request_for("GET")
    route("GET").endpoint(request=request, db=MagicMock(), auth=auth())
    post = request_for()
    post.state.csrf_form = FormData([])
    asyncio.run(route("POST").endpoint(request=post, db=MagicMock(), auth=auth()))
    assert len(seen) == 1  # the save


def test_accounts_seen_on_held_payments_get_a_row_even_if_sub_does_not_list_them(
    world,
):
    held_id = str(uuid.uuid4())
    world.held = HeldPayments(
        (HeldPaymentRow("Bank Transfer", "Inactive one", held_id, 2),), 2, None
    )
    context = web.sub_receiving_accounts_web_service.page_context(MagicMock(), ORG)
    rows = {r["account_id"]: r for r in context["rows"]}
    assert held_id in rows and rows[held_id]["name"] == "Inactive one"
    assert 'name="receiving__' + held_id + '"' in render(context)


def test_unnamed_unlisted_rows_show_a_short_id(world):
    world.listing = web.SubAccountsListing("unreachable", {})
    other = str(uuid.uuid4())
    world.saved = {ACCOUNT: BANK, other: BANK}
    html = render(web.sub_receiving_accounts_web_service.page_context(MagicMock(), ORG))
    assert f"Not listed by Sub {ACCOUNT[:8]}" in html
    assert f"Not listed by Sub {other[:8]}" in html
    assert ACCOUNT not in html.replace("receiving__" + ACCOUNT, "").replace(
        "was__" + ACCOUNT, ""
    ).replace('name="receiving__', "")


def test_refused_save_page_keeps_what_was_posted(world):
    world.saved = {ACCOUNT: BANK}
    world.cash = BANK
    posted = {
        "receiving__" + ACCOUNT: OTHER_BANK,
        "cash_bank_account_id": "",
    }
    context = web.sub_receiving_accounts_web_service.page_context(
        MagicMock(), ORG, listing=world.listing, posted=posted
    )
    row = context["rows"][0]
    assert row["selected"] == OTHER_BANK and row["original"] == BANK
    assert context["cash_selected"] == "" and context["cash_original"] == BANK
    html = render(context)
    assert f'name="was__{ACCOUNT}" value="{BANK}"' in html


def test_refused_save_calls_sub_once_and_the_page_options_survive(world, monkeypatch):
    loads = []
    monkeypatch.setattr(
        web, "load_sub_accounts", lambda db, org: loads.append(1) or world.listing
    )

    def refuse(*args, **kwargs):
        raise ReceivingAccountSettingsError(["Main: bank account is not active"])

    monkeypatch.setattr(web, "save_receiving_accounts", refuse)
    service = web.sub_receiving_accounts_web_service
    errors, listing = service.save(MagicMock(), ORG, {})
    context = service.page_context(MagicMock(), ORG, listing=listing, posted={})
    assert errors and loads == [1]
    assert context["bank_options"] == world.options


def test_save_lets_held_account_ids_through(world, monkeypatch):
    held_id = str(uuid.uuid4())
    world.held = HeldPayments(
        (HeldPaymentRow("Bank Transfer", None, held_id, 1),), 1, None
    )
    seen = {}
    monkeypatch.setattr(
        web,
        "save_receiving_accounts",
        lambda db, org, choice, **kw: seen.update(known=list(kw["known_ids"])),
    )
    web.sub_receiving_accounts_web_service.save(MagicMock(), ORG, {})
    assert seen["known"] == [held_id]


def test_save_posts_what_the_page_showed(world, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        web,
        "save_receiving_accounts",
        lambda db, org, choice, **kw: seen.update(
            originals=dict(choice.originals), cash_original=choice.cash_original
        ),
    )
    web.sub_receiving_accounts_web_service.save(
        MagicMock(),
        ORG,
        {
            "receiving__" + ACCOUNT: BANK,
            "was__" + ACCOUNT: "",
            "cash_bank_account_id": "",
            "was_cash_bank_account_id": BANK,
        },
    )
    assert seen == {"originals": {ACCOUNT: ""}, "cash_original": BANK}


def test_an_unknown_run_does_not_hide_the_count(monkeypatch):
    broken = history(["payments"], minute=9)
    broken.record_held_payments([], unknown=True)
    runs = [broken, history(["payments"], held=ROWS, minute=3)]
    assert latest(monkeypatch, runs).total == 3


def test_a_429_never_holds_the_page_for_retry_after(monkeypatch):
    import app.services.dotmac_sub as sub_package

    caps = []

    class Client:
        _RETRY_AFTER_CAP = 60.0

        def __init__(self, config):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_collection_accounts(self, **kwargs):
            caps.append(self._RETRY_AFTER_CAP)
            return []

    config = SimpleNamespace(is_configured=lambda: True, timeout=60.0, max_retries=3)
    monkeypatch.setattr(
        sub_package.DotmacSubConfig, "for_org", classmethod(lambda cls, db, org: config)
    )
    monkeypatch.setattr(sub_package, "DotmacSubClient", Client)
    web.load_sub_accounts(MagicMock(), ORG)
    assert caps == [0.0] and Client._RETRY_AFTER_CAP == 60.0  # this instance only


def test_after_a_conflict_the_other_persons_value_is_selected(world):
    world.saved = {ACCOUNT: BANK}
    world.cash = BANK
    posted = {
        "receiving__" + ACCOUNT: OTHER_BANK,
        "was__" + ACCOUNT: "",  # the page showed it empty; someone saved BANK
        "cash_bank_account_id": OTHER_BANK,
        "was_cash_bank_account_id": "",
    }
    context = web.sub_receiving_accounts_web_service.page_context(
        MagicMock(), ORG, listing=world.listing, posted=posted
    )
    assert context["rows"][0]["selected"] == BANK
    assert context["rows"][0]["original"] == BANK
    assert context["cash_selected"] == BANK
