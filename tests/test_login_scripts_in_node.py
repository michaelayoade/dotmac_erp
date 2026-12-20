"""Run the real sign-in page scripts under node (skipped when node is absent)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from tests.test_safe_redirect import _login_html

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="node not installed"
)

_RUNNER = r"""
const cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
(async () => {
  const results = [];
  for (const c of cases) {
    for (const step of ['login', 'verifyMfa']) {
      const win = { location: { href: '', search: '?next=/elsewhere' } };
      const fetchStub = async () => ({
        ok: true,
        status: 200,
        json: async () => ({ access_token: 't', roles: ['admin'] }),
      });
      const make = new Function(
        'window', 'document', 'fetch', 'sessionStorage',
        c.script + '\nreturn ' + c.factory + '();'
      );
      const form = make(
        win, { querySelector: () => null }, fetchStub,
        { setItem() {}, getItem() {} }
      );
      form.username = 'u'; form.password = 'p'; form.mfaCode = '1'; form.mfaToken = 'x';
      form.checkAdminRole = async () => true;
      await form[step]();
      results.push({ id: c.id, step, href: win.location.href });
    }
  }
  console.log(JSON.stringify(results));
})();
"""

_CASES = [
    (
        "/finance/ar/invoices?page=2",
        "/finance/ar/invoices?page=2",
        "/finance/ar/invoices?page=2",
    ),
    ("/", "/dashboard", "/"),
    ("//other.example.test", "/dashboard", "/admin"),
    ("javascript:alert(1)", "/dashboard", "/admin"),
    ("/a'b\"</script>", "/a'b\"</script>", "/a'b\"</script>"),
]


def test_sign_in_scripts_go_to_the_server_return_path(tmp_path):
    cases = []
    expected = {}
    for index, (value, user_dest, admin_dest) in enumerate(_CASES):
        for admin, dest in ((False, user_dest), (True, admin_dest)):
            html = _login_html(value, admin=admin)
            match = re.search(
                r"<script>\s*(function (?:admin)?[lL]oginForm[\s\S]*?)</script>", html
            )
            assert match
            case_id = f"{index}-{'admin' if admin else 'user'}"
            cases.append(
                {
                    "id": case_id,
                    "script": match.group(1),
                    "factory": "adminLoginForm" if admin else "loginForm",
                }
            )
            expected[case_id] = dest
    (tmp_path / "cases.json").write_text(json.dumps(cases))
    (tmp_path / "runner.js").write_text(_RUNNER)
    node = shutil.which("node")
    assert node
    out = subprocess.run(  # noqa: S603
        [node, str(tmp_path / "runner.js"), str(tmp_path / "cases.json")],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    results = json.loads(out.stdout)
    assert len(results) == len(cases) * 2
    for row in results:
        assert row["href"] == expected[row["id"]], row
