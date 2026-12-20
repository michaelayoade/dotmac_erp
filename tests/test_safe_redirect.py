"""Return addresses are validated in one place and every caller uses it."""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from starlette.requests import Request

from app.services.auth_web import (
    _is_safe_redirect_url,
    _sanitize_redirect_url,
    auth_web_service,
)
from app.services.safe_redirect import safe_return_path
from app.web.finance import exp as exp_web

HOST = "app.example.test"


def _request(
    path: str = "/login",
    *,
    host: str = HOST,
    port: int = 443,
    scheme: str = "https",
    query: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "headers": [(b"host", host.encode())] + (headers or []),
            "query_string": query,
            "client": ("127.0.0.1", 12345),
            "server": (host, port),
            "scheme": scheme,
        }
    )


ACCEPTED = [
    ("/", "/"),
    ("/dashboard", "/dashboard"),
    (
        "/finance/ar/invoices?status=OPEN&page=2",
        "/finance/ar/invoices?status=OPEN&page=2",
    ),
    ("/expense/claims#comments", "/expense/claims#comments"),
    ("/search?q=a%20b", "/search?q=a%20b"),
    ("/people/%C3%A9", "/people/%C3%A9"),
    ("https://app.example.test/expense?x=1", "/expense?x=1"),
    ("https://APP.example.test:443/expense#top", "/expense#top"),
    ("http://app.example.test/", "/"),
    ("https://app.example.test", "/"),
]

REFUSED = [
    "",
    "dashboard",
    "//other.example.test/x",
    "///other.example.test/x",
    "/\\other.example.test",
    "/\tother.example.test",
    "/\n/other.example.test",
    "/\r/other.example.test",
    "/%2f/other.example.test",
    "/%2F/other.example.test",
    "/%5cother.example.test",
    "/a\\b",
    "/x\x00y",
    "/x\x7fy",
    " /dashboard",
    "/dashboard ",
    "\t/dashboard",
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)",
    "data:text/html,x",
    "https://other.example.test/x",
    "https://app.example.test.other.example.test/x",
    "https://app.example.test@other.example.test/x",
    "https://other.example.test\\@app.example.test/x",
    "https://app.example.test:8443/x",
    "ftp://app.example.test/x",
    "https://app.example.test//other.example.test/x",
    "https://app.example.test/\\other.example.test",
    "/" + "a" * 3000,
]


@pytest.mark.parametrize(("value", "expected"), ACCEPTED)
def test_accepted_values(value, expected):
    assert safe_return_path(value, "/fallback", host=HOST, port=443) == expected


@pytest.mark.parametrize("value", REFUSED)
def test_refused_values_become_the_default(value):
    assert safe_return_path(value, "/fallback", host=HOST, port=443) == "/fallback"


def test_none_and_missing_origin():
    assert safe_return_path(None, "/d") == "/d"
    assert safe_return_path("https://app.example.test/x", "/d") == "/d"
    assert safe_return_path("/x", "/d") == "/x"


def test_percent_encoding_is_not_decoded_for_use():
    value = "/search?q=%2F%2Fx&next=%5C"
    assert safe_return_path(value, "/d") == value


def test_explicit_port_must_match():
    assert (
        safe_return_path("http://app.example.test:8000/x", "/d", host=HOST, port=8000)
        == "/x"
    )
    assert (
        safe_return_path("http://app.example.test:9000/x", "/d", host=HOST, port=8000)
        == "/d"
    )


# --- auth_web caller ---------------------------------------------------------


@pytest.mark.parametrize(("value", "expected"), ACCEPTED)
def test_auth_web_accepts(value, expected):
    request = _request()
    assert _is_safe_redirect_url(value, request) is True
    assert _sanitize_redirect_url(value, request, default="/x") == expected


@pytest.mark.parametrize("value", [v for v in REFUSED if v])
def test_auth_web_refuses(value):
    request = _request()
    assert _is_safe_redirect_url(value, request) is False
    assert _sanitize_redirect_url(value, request, default="/x") == "/x"


# --- expense caller ----------------------------------------------------------


def test_expense_get_uses_the_helper():
    request = _request("/expense/new", query=b"return_to=%2F%2Fother.example.test")
    assert exp_web._safe_return_to(request) == "/expense"
    request = _request("/expense/new", query=b"return_to=/expense/claims?page=2")
    assert exp_web._safe_return_to(request) == "/expense/claims?page=2"
    request = _request("/expense/new", query=b"next=/%5Cother.example.test")
    assert exp_web._safe_return_to(request, "/fb") == "/fb"


def test_expense_referer_is_reduced_and_checked():
    ok = _request(headers=[(b"referer", b"https://app.example.test/expense/9?a=1")])
    assert exp_web._safe_return_to(ok) == "/expense/9?a=1"
    slashes = _request(
        headers=[(b"referer", b"https://app.example.test//other.example.test")]
    )
    assert exp_web._safe_return_to(slashes) == "/expense"
    foreign = _request(headers=[(b"referer", b"https://other.example.test/x")])
    assert exp_web._safe_return_to(foreign) == "/expense"


@pytest.mark.parametrize(
    ("posted", "expected"),
    [
        ("/expense/claims?page=2", "/expense/claims?page=2"),
        ("//other.example.test", "/expense"),
        ("/\\other.example.test", "/expense"),
        ("javascript:alert(1)", "/expense"),
        ("https://other.example.test/x", "/expense"),
        (None, "/expense"),
    ],
)
def test_expense_post_error_path_checks_the_posted_value(monkeypatch, posted, expected):
    captured: dict = {}

    def boom(**_kwargs):
        raise ValueError("rejected")

    monkeypatch.setattr(exp_web.expense_web_service, "create_expense_from_form", boom)
    monkeypatch.setattr(exp_web.expense_web_service, "form_context", lambda *a, **k: {})
    monkeypatch.setattr(exp_web, "base_context", lambda *a, **k: {})

    def fake_response(_request, _name, context):
        captured.update(context)
        return context

    monkeypatch.setattr(exp_web.templates, "TemplateResponse", fake_response)
    auth = SimpleNamespace(organization_id="org", user_id="user")
    kwargs = {
        name: None
        for name in (
            "currency_code",
            "payee",
            "receipt_reference",
            "notes",
            "project_id",
            "ticket_id",
            "task_id",
            "cost_center_id",
            "business_unit_id",
        )
    }
    exp_web.create_expense(
        request=_request("/expense/new"),
        expense_date="2026-01-01",
        expense_account_id="a",
        amount="1",
        description="d",
        payment_method="CASH",
        payment_account_id="p",
        tax_code_id="t",
        tax_amount="0",
        return_to=posted,
        auth=auth,
        db=object(),
        **kwargs,
    )
    assert captured["return_to"] == expected


# --- rendered sign-in pages --------------------------------------------------

_SCRIPT_VALUE = re.compile(r"const serverNext = (.+?);\n")


def _login_html(next_url: str, *, admin: bool = False, query: bytes = b"") -> str:
    auth = SimpleNamespace(is_authenticated=False, roles=[])
    request = _request("/admin/login" if admin else "/login", query=query)
    method = (
        auth_web_service.admin_login_response
        if admin
        else auth_web_service.login_response
    )
    return method(request, next_url, auth, db=None).body.decode()


def _server_next(html: str) -> str:
    match = _SCRIPT_VALUE.search(html)
    assert match, "server value not rendered"
    return json.loads(
        match.group(1)
        .replace("\\u0026", "&")
        .replace("\\u0027", "'")
        .replace("\\u003c", "<")
        .replace("\\u003e", ">")
    )


@pytest.mark.parametrize("admin", [False, True])
def test_login_script_uses_the_servers_return_path(admin):
    html = _login_html("/finance/ar/invoices?page=2", admin=admin)
    assert _server_next(html) == "/finance/ar/invoices?page=2"


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize(
    "value", ["//other.example.test", "javascript:alert(1)", "/\\other.example.test"]
)
def test_login_falls_back_to_the_default_page(admin, value):
    html = _login_html(value, admin=admin)
    assert _server_next(html) == ("/admin" if admin else "/")


@pytest.mark.parametrize("admin", [False, True])
def test_login_script_uses_only_the_server_value(admin):
    html = _login_html("/x", admin=admin, query=b"next=/elsewhere")
    script = html[html.index("const serverNext") :]
    script = script[: script.index("</script>")]
    assert _server_next(html) == "/x"
    assert "URLSearchParams" not in script
    assert "location.search" not in script
    assert not re.search(r"""get\(\s*['"]next['"]\s*\)""", script)


@pytest.mark.parametrize("admin", [False, True])
def test_login_value_is_encoded_for_the_script(admin):
    awkward = "/a'b\"c</script><script>alert(1)</script>"
    html = _login_html(awkward, admin=admin)
    assert "</script><script>alert(1)" not in html
    assert awkward not in html
    assert _server_next(html) == awkward


def test_login_default_pages_in_the_script():
    html = _login_html("/")
    assert "serverNext !== '/' ? serverNext : '/dashboard'" in html
    assert "serverNext || '/admin'" in _login_html("/admin", admin=True)


# --- navigation targets in templates and scripts ----------------------------

_ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
_QUERY_SOURCE = re.compile(
    r"(?:const|let|var)\s+(\w+)\s*=\s*(?:new\s+)?(?:URLSearchParams\(\s*"
    r"(?:window\.|document\.)?location\.search\s*\)"
    r"|URL\([^)]*\)\.searchParams)"
)
_NAV = r"(?:(?:window\.|document\.)?location(?:\.href)?\s*=(?!=)\s*|(?:window\.)?location\.(?:assign|replace)\(\s*|window\.open\(\s*)"


def _navigation_from_page_parameters(text: str) -> list[str]:
    problems: list[str] = []
    holders = set(_QUERY_SOURCE.findall(text))
    tainted = set()
    for holder in holders:
        tainted.update(
            re.findall(rf"(?:const|let|var)\s+(\w+)\s*=\s*{holder}\.get\(", text)
        )
    direct = re.compile(_NAV + r"[^;\n]*?(?:\.get\(|URLSearchParams|searchParams)")
    problems += [m.group(0) for m in direct.finditer(text)]
    for name in tainted:
        for m in re.finditer(_NAV + rf"{name}\b", text):
            problems.append(m.group(0))
    return problems


def test_navigation_targets_are_not_page_parameters():
    offenders = {}
    for base, patterns in (("templates", ["*.html"]), ("static/js", ["*.js"])):
        for pattern in patterns:
            for path in sorted((_ROOT / base).rglob(pattern)):
                if "vendor" in path.parts or path.name.endswith(".min.js"):
                    continue
                found = _navigation_from_page_parameters(
                    path.read_text(encoding="utf-8")
                )
                if found:
                    offenders[str(path.relative_to(_ROOT))] = found
    assert offenders == {}


def test_scan_recognises_the_patterns():
    bad = (
        "const params = new URLSearchParams(window.location.search);\n"
        "const next = params.get('next') || '/x';\n"
        "window.location.href = next;\n"
    )
    assert _navigation_from_page_parameters(bad)
    assert _navigation_from_page_parameters(
        "const p = new URLSearchParams(window.location.search);\n"
        "const n = p.get('a');\nwindow.location.assign(n);\n"
    )
    assert _navigation_from_page_parameters(
        "location.href = new URLSearchParams(location.search).get('n');"
    )
    assert _navigation_from_page_parameters(
        "window.location.href = new URL(location.href).searchParams.get('n');"
    )
    assert _navigation_from_page_parameters(
        "const q = new URL(window.location.href).searchParams;\n"
        "const n = q.get('n');\nwindow.location.replace(n);\n"
    )
    assert not _navigation_from_page_parameters("window.location.href = '/login';")


# --- every response method uses the checked value ---------------------------

_UNCHECKED = [
    "//other.example.test/x",
    "/\\other.example.test",
    "https://other.example.test/x",
    "javascript:alert(1)",
]


@pytest.mark.parametrize("value", _UNCHECKED)
def test_signed_in_redirect_uses_the_checked_value(value):
    auth = SimpleNamespace(is_authenticated=True, roles=[])
    response = auth_web_service.login_response(_request(), value, auth, db=None)
    assert response.status_code == 302
    assert response.headers["location"] == "/"


@pytest.mark.parametrize("value", _UNCHECKED)
def test_admin_signed_in_redirect_uses_the_checked_value(value):
    auth = SimpleNamespace(is_authenticated=True, roles=["admin"])
    response = auth_web_service.admin_login_response(
        _request("/admin/login"), value, auth, db=None
    )
    assert response.status_code == 302
    assert response.headers["location"] == "/admin"


@pytest.mark.parametrize("value", _UNCHECKED)
def test_logout_redirect_uses_the_checked_value(value):
    response = auth_web_service.logout_response(_request("/logout"), value)
    assert response.headers["location"] == "/login"


@pytest.mark.parametrize("value", _UNCHECKED)
def test_reset_page_link_uses_the_checked_value(value):
    auth = SimpleNamespace(is_authenticated=False, roles=[])
    response = auth_web_service.reset_password_response(
        _request("/reset-password"), "token", auth, next_url=value
    )
    assert response.context["login_href"] == "/login?next=%2Fdashboard"


def test_reset_page_link_keeps_a_valid_path():
    auth = SimpleNamespace(is_authenticated=False, roles=[])
    response = auth_web_service.reset_password_response(
        _request("/reset-password"), "token", auth, next_url="/finance/home?a=1"
    )
    assert response.context["login_href"] == "/login?next=%2Ffinance%2Fhome%3Fa%3D1"


@pytest.mark.parametrize("value", _UNCHECKED)
def test_expense_edit_form_uses_the_checked_value(monkeypatch, value):
    captured: dict = {}
    monkeypatch.setattr(exp_web, "base_context", lambda *a, **k: {})
    monkeypatch.setattr(exp_web.expense_web_service, "form_context", lambda *a, **k: {})
    monkeypatch.setattr(
        exp_web.templates,
        "TemplateResponse",
        lambda _request, _name, context: captured.update(context) or context,
    )
    request = _request("/expense/abc/edit", query=f"return_to={quote(value)}".encode())
    exp_web.edit_expense_form(
        request=request,
        expense_id="abc",
        auth=SimpleNamespace(organization_id="org"),
        db=object(),
    )
    assert captured["return_to"] == "/expense/abc"
