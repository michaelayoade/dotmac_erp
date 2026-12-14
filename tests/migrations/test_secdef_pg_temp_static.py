"""Static (no database) guards for 20261214_secdef_pgtemp.

The PostgreSQL proofs live in tests/integration/test_secdef_search_path_pg_temp.py
because the unit lane deselects `integration` tests.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VERSIONS = PROJECT_ROOT / "alembic" / "versions"
MIGRATION = VERSIONS / "20261214_secdef_search_path_pg_temp.py"
OUTBOX_FUNCTIONS = {
    "claim_outbox_batch",
    "settle_outbox_event",
    "claim_platform_outbox_batch",
    "settle_platform_outbox_event",
}


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: Every migration allowed to contain SECURITY DEFINER. A new definer-bearing
#: migration must be added here deliberately, and pinned as this one pins.
EXPECTED_DEFINER_MIGRATIONS = {
    "20260815_tenant_catalog_discovery.py",
    "20260824_outbox_relay.py",
    "20260828_people_et_activation.py",
    "20260828_people_et_bootstrap.py",
    "20260828_repair_tenant_catalog_runtime_grants.py",
    "20260828_sales_analysis_refresh_definer.py",
    "20260929_email_delivery_payload.py",
    "20261214_secdef_search_path_pg_temp.py",
}


def test_definer_bearing_migrations_are_a_closed_set() -> None:
    found = {
        path.name
        for path in VERSIONS.glob("*.py")
        if re.search(r"SECURITY\s+DEFINER", path.read_text(encoding="utf-8"))
    }
    assert found == EXPECTED_DEFINER_MIGRATIONS


def test_migration_text_pins_every_definer_with_pg_temp_last() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    code = source.split("from __future__", 1)[1]  # exclude the docstring
    assert 'PINNED_PATH = "pg_catalog, pg_temp"' in code
    assert "::pg_catalog.text" in code
    assert "search_path = ''" not in code.split("_PURGE_ORIGINAL", 1)[0]
    # The four outbox functions are deliberately left to the kernel a112 move.
    for name in OUTBOX_FUNCTIONS:
        assert name not in code


def test_migration_is_single_step_after_the_declared_head() -> None:
    module = _load(MIGRATION, "secdef_pgtemp_static")
    assert module.down_revision == "20261208_mr_removed_qty"
    assert module.revision == "20261214_secdef_pgtemp"
