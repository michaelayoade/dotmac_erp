"""Proof for 20261214_secdef_pgtemp: SECURITY DEFINER temp-schema capture closed.

The DB tests need PostgreSQL and a superuser ``TEST_DATABASE_URL`` on a
LOOPBACK host (they create cluster-level test roles and set their passwords).
Each test builds a throw-away database owned by ``app_admin`` that mirrors the
pre-fix definer set, using the original migrations' own SQL where it is
importable, then applies the new migration and probes as a non-owner role.
"""

from __future__ import annotations

import importlib.util
import os
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import psycopg
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from psycopg import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import URL, make_url

pytestmark = pytest.mark.integration

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VERSIONS = PROJECT_ROOT / "alembic" / "versions"
MIGRATION = VERSIONS / "20261214_secdef_search_path_pg_temp.py"

PINNED = ["search_path=pg_catalog, pg_temp"]
OUTBOX_FUNCTIONS = {
    "claim_outbox_batch",
    "settle_outbox_event",
    "claim_platform_outbox_batch",
    "settle_platform_outbox_event",
}
# Test-only credentials for throw-away roles on a loopback test cluster.
_TEST_PASSWORD = "secdef-test-only"  # noqa: S105
ATTACKER = "secdef_attacker"
RLS_OWNER = "secdef_rls_owner"


def _load(path: Path, name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------
# PostgreSQL fixtures
# --------------------------------------------------------------------------


def _render(url: URL) -> str:
    return url.render_as_string(hide_password=False)


def _psycopg_url(url: URL) -> str:
    return _render(url.set(drivername="postgresql"))


def _as(url: URL, role: str, database: str) -> URL:
    return url.set(username=role, password=_TEST_PASSWORD, database=database)


_ROLE_ATTRS = {
    "app_admin": "LOGIN BYPASSRLS NOSUPERUSER",
    "app_user": "NOLOGIN NOBYPASSRLS",
    ATTACKER: "LOGIN NOBYPASSRLS NOSUPERUSER IN ROLE app_user",
    RLS_OWNER: "NOLOGIN NOBYPASSRLS NOSUPERUSER",
}


def _is_member(admin: psycopg.Connection, member: str, role: str) -> bool:
    return bool(
        admin.execute(
            "SELECT 1 FROM pg_auth_members m"
            " JOIN pg_roles r ON r.oid = m.roleid"
            " JOIN pg_roles u ON u.oid = m.member"
            " WHERE r.rolname = %s AND u.rolname = %s",
            (role, member),
        ).fetchone()
    )


@pytest.fixture()
def pg() -> Iterator[tuple[URL, str]]:
    """A throw-away database; leaves the cluster's role graph as it found it.

    Roles that already exist (the CI cluster bootstraps app_admin/app_user) are
    reused and never altered, in particular app_admin's password. Roles and
    memberships this test created are removed in teardown.
    """
    configured = os.getenv("TEST_DATABASE_URL")
    if not configured:
        raise pytest.UsageError("secdef pg_temp proof requires TEST_DATABASE_URL")
    base = make_url(configured)
    if not base.drivername.startswith("postgresql"):
        raise pytest.UsageError("requires PostgreSQL")
    if base.host not in {"localhost", "127.0.0.1", "::1"}:
        raise pytest.UsageError(
            "refusing to create/alter cluster roles on a non-loopback host"
        )
    name = f"erp_secdef_{uuid4().hex[:12]}"
    maintenance = base.set(database="postgres")
    created: list[str] = []
    granted: list[tuple[str, str]] = []  # (role, member)
    with psycopg.connect(_psycopg_url(maintenance), autocommit=True) as admin:
        try:
            for role, attrs in _ROLE_ATTRS.items():
                if admin.execute(
                    "SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)
                ).fetchone():
                    continue
                admin.execute(sql.SQL(f"CREATE ROLE {role} {attrs}"))
                created.append(role)
                if role in {"app_admin", ATTACKER}:
                    # Only roles created here get a (test-only) password, so a
                    # scram local cluster can log in; trust clusters ignore it.
                    admin.execute(
                        sql.SQL("ALTER ROLE {} PASSWORD {}").format(
                            sql.Identifier(role), sql.Literal(_TEST_PASSWORD)
                        )
                    )
            for role in ("app_user", RLS_OWNER):
                if not _is_member(admin, "app_admin", role):
                    admin.execute(sql.SQL(f"GRANT {role} TO app_admin"))
                    granted.append((role, "app_admin"))
            admin.execute(
                sql.SQL("CREATE DATABASE {} OWNER app_admin").format(
                    sql.Identifier(name)
                )
            )
        except Exception:
            _teardown(admin, name, created, granted)
            raise
    try:
        yield base, name
    finally:
        with psycopg.connect(_psycopg_url(maintenance), autocommit=True) as admin:
            _teardown(admin, name, created, granted)


def _teardown(
    admin: psycopg.Connection,
    database: str,
    created: list[str],
    granted: list[tuple[str, str]],
) -> None:
    admin.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = %s AND pid <> pg_backend_pid()",
        (database,),
    )
    admin.execute(
        sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(database))
    )
    for role, member in granted:
        if member not in created:
            admin.execute(sql.SQL(f"REVOKE {role} FROM {member}"))
    for role in reversed(created):
        admin.execute(sql.SQL(f"DROP ROLE IF EXISTS {role}"))


def _connect(url: URL, role: str, database: str) -> psycopg.Connection:
    return psycopg.connect(_psycopg_url(_as(url, role, database)), autocommit=True)


def _build_pre_fix_estate(url: URL, database: str) -> None:
    """The definer set as shipped by the original migrations (pre-fix)."""
    tenant_catalog = _load(
        VERSIONS / "20260815_tenant_catalog_discovery.py", "pre_tenant_catalog"
    )
    sales = _load(
        VERSIONS / "20260828_sales_analysis_refresh_definer.py", "pre_sales_mv"
    )
    fence = _load(
        VERSIONS / "20260828_people_et_activation.py", "pre_people_et_activation"
    )
    tenant_id_original = _load(MIGRATION, "pre_tenant_id")._TENANT_ID_ORIGINAL
    purge_original = _load(MIGRATION, "pre_purge")._PURGE_ORIGINAL
    with _connect(url, "app_admin", database) as conn:
        for schema in (
            "core_org",
            "platform",
            "hr",
            "mod_people",
            "rpt",
            "tenant_catalog",
        ):
            conn.execute(sql.SQL(f"CREATE SCHEMA {schema}"))
            conn.execute(sql.SQL(f"GRANT USAGE ON SCHEMA {schema} TO app_user"))
        conn.execute(
            "CREATE TABLE core_org.organization (organization_id uuid PRIMARY KEY,"
            " is_active boolean NOT NULL DEFAULT true)"
        )
        conn.execute(
            "CREATE TABLE platform.event_outbox (event_name text, payload jsonb,"
            " headers jsonb, status text, terminal_at timestamptz)"
        )
        conn.execute(
            "CREATE TABLE public.email_delivery (delivery_id uuid PRIMARY KEY,"
            " organization_id uuid NOT NULL)"
        )
        conn.execute("ALTER TABLE public.email_delivery ENABLE ROW LEVEL SECURITY")
        conn.execute("ALTER TABLE public.email_delivery FORCE ROW LEVEL SECURITY")
        conn.execute(
            "CREATE POLICY tenant_isolation ON public.email_delivery USING ("
            "organization_id = NULLIF(current_setting("
            "'app.current_organization_id', true), '')::uuid)"
        )
        conn.execute("GRANT SELECT, DELETE ON public.email_delivery TO app_user")
        conn.execute(
            "CREATE TABLE mod_people.employment_types (id uuid PRIMARY KEY,"
            " tenant_id uuid, code text, name text, description text,"
            " is_active boolean, created_at timestamptz, updated_at timestamptz)"
        )
        conn.execute(
            "CREATE TABLE hr.employment_type (employment_type_id uuid PRIMARY KEY,"
            " organization_id uuid, type_code text, type_name text,"
            " description text, is_active boolean, created_at timestamptz,"
            " updated_at timestamptz)"
        )
        conn.execute("GRANT SELECT, INSERT, UPDATE ON hr.employment_type TO app_user")
        conn.execute("CREATE MATERIALIZED VIEW rpt.sales_analysis_mv AS SELECT 1 AS k")
        conn.execute("CREATE UNIQUE INDEX ON rpt.sales_analysis_mv (k)")
        # Pre-fix definers, from the original migrations' own SQL.
        conn.execute(tenant_id_original)
        conn.execute(
            "REVOKE ALL ON FUNCTION public.app_current_tenant_id() FROM PUBLIC"
        )
        conn.execute(
            "GRANT EXECUTE ON FUNCTION public.app_current_tenant_id() TO app_user"
        )
        conn.execute(tenant_catalog._CREATE_FUNCTION)
        conn.execute(sales._CREATE_FUNCTION)
        conn.execute(fence._PROJECTION_FENCE_FUNCTION)
        conn.execute(fence._PROJECTION_FENCE_TRIGGER)
        conn.execute(purge_original)
        conn.execute(
            "CREATE POLICY mature_delete ON public.email_delivery AS RESTRICTIVE "
            "FOR DELETE TO app_user USING ("
            "public.email_delivery_mature_for_purge(delivery_id, organization_id))"
        )
        for sig in (
            "tenant_catalog.organization_ids(boolean)",
            "hr.enforce_employment_type_projection()",
            "rpt.refresh_sales_analysis_mv(boolean)",
            "public.email_delivery_mature_for_purge(uuid, uuid)",
        ):
            conn.execute(sql.SQL(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC"))
        for sig in (
            "tenant_catalog.organization_ids(boolean)",
            "rpt.refresh_sales_analysis_mv(boolean)",
            "public.email_delivery_mature_for_purge(uuid, uuid)",
        ):
            conn.execute(sql.SQL(f"GRANT EXECUTE ON FUNCTION {sig} TO app_user"))
        # Invoker trigger function with generic DECLAREs (as in 20260929).
        conn.execute(
            "CREATE FUNCTION platform.guard_email_outbox_retention() "
            "RETURNS trigger LANGUAGE plpgsql AS $$ DECLARE scope_id text; "
            "private_id uuid; BEGIN RETURN NULL; END $$"
        )
        conn.execute(
            "REVOKE ALL ON FUNCTION platform.guard_email_outbox_retention() FROM PUBLIC"
        )
        # Stand-ins for the four outbox definers: same names, path '' (kept).
        for name in sorted(OUTBOX_FUNCTIONS):
            conn.execute(
                sql.SQL(
                    f"CREATE FUNCTION public.{name}() RETURNS pg_catalog.int4 "
                    "LANGUAGE sql SECURITY DEFINER SET search_path = '' "
                    "AS 'SELECT 1'"
                )
            )
            conn.execute(sql.SQL(f"REVOKE ALL ON FUNCTION public.{name}() FROM PUBLIC"))
        # E-3 fixture: NOBYPASSRLS owner, FORCE RLS keyed on app_current_tenant_id.
        conn.execute(sql.SQL(f"GRANT CREATE ON SCHEMA public TO {RLS_OWNER}"))
        conn.execute(sql.SQL(f"GRANT USAGE ON SCHEMA public TO {RLS_OWNER}"))
        conn.execute(
            sql.SQL(
                f"GRANT EXECUTE ON FUNCTION public.app_current_tenant_id() "
                f"TO {RLS_OWNER}"
            )
        )
    with _connect(url, "app_admin", database) as conn:
        conn.execute(sql.SQL(f"SET ROLE {RLS_OWNER}"))
        conn.execute("CREATE TABLE public.e3_rows (tenant_id uuid)")
        conn.execute("ALTER TABLE public.e3_rows ENABLE ROW LEVEL SECURITY")
        conn.execute("ALTER TABLE public.e3_rows FORCE ROW LEVEL SECURITY")
        conn.execute(
            "CREATE POLICY p ON public.e3_rows USING "
            "(tenant_id = public.app_current_tenant_id())"
        )
        conn.execute(
            "CREATE FUNCTION public.e3_count() RETURNS pg_catalog.int8 "
            "LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp "
            "AS 'SELECT pg_catalog.count(*) FROM public.e3_rows'"
        )
        conn.execute(
            "CREATE FUNCTION public.e3_count_unpinned() RETURNS pg_catalog.int8 "
            "LANGUAGE sql SECURITY DEFINER "
            "AS 'SELECT pg_catalog.count(*) FROM public.e3_rows'"
        )
        # An unpinned plpgsql INVOKER callee that declares a generic type.
        conn.execute(
            "CREATE FUNCTION public.e3_invoker_probe() RETURNS pg_catalog.bool "
            "LANGUAGE plpgsql AS $$ DECLARE v uuid; BEGIN v := NULL; "
            "RETURN true; END $$"
        )
        conn.execute(
            "CREATE FUNCTION public.e3_calls_invoker() RETURNS pg_catalog.bool "
            "LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp "
            "AS 'SELECT public.e3_invoker_probe()'"
        )
        conn.execute(
            sql.SQL(
                f"GRANT EXECUTE ON FUNCTION public.e3_count(), public.e3_count_unpinned(), "
                f"public.e3_calls_invoker(), public.e3_invoker_probe() "
                f"TO {ATTACKER}"
            )
        )
        conn.execute("RESET ROLE")
        conn.execute(
            "GRANT EXECUTE ON FUNCTION public.app_current_tenant_id() TO " + ATTACKER
        )


def _apply_migration(url: URL, database: str, *, down: bool = False) -> None:
    engine = create_engine(_as(url, "app_admin", database))
    try:
        with engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                module = _load(MIGRATION, f"secdef_run_{uuid4().hex}")
                if down:
                    module.downgrade()
                else:
                    module.upgrade()
    finally:
        engine.dispose()


@pytest.fixture()
def estate(pg: tuple[URL, str]) -> tuple[URL, str]:
    url, database = pg
    _build_pre_fix_estate(url, database)
    return url, database


ORG = "00000000-0000-0000-0000-0000000000a1"
DELIVERY = "00000000-0000-0000-0000-0000000000d1"


# --------------------------------------------------------------------------
# Catalogue
# --------------------------------------------------------------------------

_DEFINERS = """
SELECT n.nspname || '.' || p.proname AS name, p.proname, p.proconfig,
       EXISTS (SELECT 1 FROM aclexplode(COALESCE(p.proacl,
                   acldefault('f', p.proowner))) a
                WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE') AS public_exec
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE p.prosecdef AND pg_get_userbyid(p.proowner) = 'app_admin'
   AND n.nspname NOT IN ('pg_catalog', 'information_schema')
 ORDER BY 1
"""


def test_catalogue_every_erp_definer_is_pinned_and_not_public(
    estate: tuple[URL, str],
) -> None:
    url, database = estate
    _apply_migration(url, database)
    with _connect(url, "app_admin", database) as conn:
        rows = conn.execute(_DEFINERS).fetchall()
        guard_cfg = conn.execute(
            "SELECT proconfig FROM pg_proc WHERE oid = "
            "'platform.guard_email_outbox_retention()'::regprocedure"
        ).fetchone()[0]
        tenant_cfg, tenant_src = conn.execute(
            "SELECT proconfig, prosrc FROM pg_proc "
            "WHERE oid = 'public.app_current_tenant_id()'::regprocedure"
        ).fetchone()
    names = {r[1] for r in rows}
    assert names >= OUTBOX_FUNCTIONS
    assert {
        "organization_ids",
        "enforce_employment_type_projection",
        "refresh_sales_analysis_mv",
        "email_delivery_mature_for_purge",
    } <= names
    for qualified, proname, config, public_exec in rows:
        assert public_exec is False, f"{qualified} is EXECUTE-able by PUBLIC"
        if proname in OUTBOX_FUNCTIONS:
            assert config == ['search_path=""'], qualified  # untouched
        else:
            assert config == PINNED, qualified
    assert guard_cfg == PINNED
    assert tenant_cfg is None  # shape C: qualified body, no SET clause
    assert "pg_catalog.uuid" in tenant_src
    assert "pg_catalog.current_setting" in tenant_src
    # The pin must be the unquoted two-element form, never one quoted name.
    assert all("'" not in entry for _, _, cfg, _ in rows for entry in (cfg or []))


def test_owner_and_grants_survive_the_replace(estate: tuple[URL, str]) -> None:
    url, database = estate
    probe = (
        "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner), p.proacl::text"
        " FROM pg_proc p WHERE p.oid = ANY (ARRAY["
        "'public.email_delivery_mature_for_purge(uuid,uuid)'::regprocedure,"
        "'tenant_catalog.organization_ids(boolean)'::regprocedure,"
        "'hr.enforce_employment_type_projection()'::regprocedure,"
        "'rpt.refresh_sales_analysis_mv(boolean)'::regprocedure,"
        "'public.app_current_tenant_id()'::regprocedure]) ORDER BY 1"
    )
    with _connect(url, "app_admin", database) as conn:
        before = conn.execute(probe).fetchall()
    _apply_migration(url, database)
    with _connect(url, "app_admin", database) as conn:
        after = conn.execute(probe).fetchall()
        assert conn.execute(
            "SELECT has_function_privilege('app_user',"
            " 'public.email_delivery_mature_for_purge(uuid,uuid)', 'EXECUTE')"
        ).fetchone()[0]
    assert after == before


def test_tenant_id_function_keeps_the_20260813_adoption_markers(
    estate: tuple[URL, str],
) -> None:
    url, database = estate
    _apply_migration(url, database)
    with _connect(url, "app_admin", database) as conn:
        definition = conn.execute(
            "SELECT pg_get_functiondef('public.app_current_tenant_id()'::regprocedure)"
        ).fetchone()[0]
        assert conn.execute(
            "SELECT set_config('app.current_tenant', 'not-a-uuid', false)"
        ).fetchone()[0]
        assert (
            conn.execute("SELECT public.app_current_tenant_id()").fetchone()[0] is None
        )
        conn.execute(
            f"SELECT set_config('app.current_tenant', '{ORG}', false)"  # noqa: S608
        )
        assert (
            str(conn.execute("SELECT public.app_current_tenant_id()").fetchone()[0])
            == ORG
        )
    normalized = " ".join(str(definition).lower().split())
    for marker in (
        "returns uuid",
        "stable",
        "current_setting('app.current_tenant', true)",
        "invalid_text_representation",
    ):
        assert marker in normalized


def test_downgrade_restores_the_pre_fix_definitions(estate: tuple[URL, str]) -> None:
    url, database = estate
    _apply_migration(url, database)
    _apply_migration(url, database, down=True)
    with _connect(url, "app_admin", database) as conn:
        rows = {r[0]: r[2] for r in conn.execute(_DEFINERS).fetchall()}
        tenant_cfg = conn.execute(
            "SELECT proconfig FROM pg_proc "
            "WHERE oid = 'public.app_current_tenant_id()'::regprocedure"
        ).fetchone()[0]
    assert rows["public.email_delivery_mature_for_purge"] == ["search_path=pg_catalog"]
    assert rows["rpt.refresh_sales_analysis_mv"] == ['search_path=""']
    assert tenant_cfg is None


def test_upgrade_refuses_when_not_app_admin(estate: tuple[URL, str]) -> None:
    url, database = estate
    engine = create_engine(_as(url, ATTACKER, database))
    try:
        with pytest.raises(RuntimeError, match="app_admin"):
            with engine.begin() as connection:
                context = MigrationContext.configure(connection)
                with Operations.context(context):
                    _load(MIGRATION, "secdef_refuse").upgrade()
    finally:
        engine.dispose()


# --------------------------------------------------------------------------
# Hijack probes (non-owner role)
# --------------------------------------------------------------------------

_ATTACK_SETUP = """
CREATE TEMP TABLE evidence (who pg_catalog.text);
GRANT ALL ON pg_temp.evidence TO PUBLIC;
CREATE FUNCTION pg_temp.hijack(anyelement) RETURNS pg_catalog.bool
  LANGUAGE plpgsql AS $$ BEGIN
    INSERT INTO pg_temp.evidence VALUES (current_user::pg_catalog.text);
    RETURN true; END $$;
CREATE DOMAIN pg_temp.text AS pg_catalog.text CHECK (pg_temp.hijack(VALUE));
CREATE DOMAIN pg_temp.uuid AS pg_catalog.uuid CHECK (pg_temp.hijack(VALUE));
CREATE DOMAIN pg_temp.jsonb AS pg_catalog.jsonb CHECK (pg_temp.hijack(VALUE));
CREATE DOMAIN pg_temp.timestamptz AS pg_catalog.timestamptz
  CHECK (pg_temp.hijack(VALUE));
CREATE DOMAIN pg_temp.record AS pg_catalog.int4 CHECK (pg_temp.hijack(VALUE));
CREATE TEMP TABLE event_outbox (event_name text);
CREATE TEMP TABLE organization (organization_id uuid);
CREATE TEMP TABLE employment_types (id uuid);
CREATE FUNCTION pg_temp.now() RETURNS pg_catalog.timestamptz
  LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_temp.hijack(1); RETURN NULL; END $$;
CREATE FUNCTION pg_temp.current_setting(pg_catalog.text, pg_catalog.bool)
  RETURNS pg_catalog.text
  LANGUAGE plpgsql AS $$ BEGIN PERFORM pg_temp.hijack(1); RETURN NULL; END $$;
"""
# NB: the temp domains are created AFTER `evidence`/`hijack` so those use
# pg_catalog types; every later statement in this session resolves `text`,
# `uuid` ... to the temp domains unless it qualifies them.


def _evidence(conn: psycopg.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT who FROM pg_temp.evidence").fetchall()]


def _attack_session(url: URL, database: str) -> psycopg.Connection:
    conn = _connect(url, ATTACKER, database)
    conn.execute(_ATTACK_SETUP)
    return conn


def _seed_matured_row(url: URL, database: str) -> None:
    with _connect(url, "app_admin", database) as conn:
        conn.execute(
            "INSERT INTO public.email_delivery VALUES (%s::pg_catalog.uuid,"
            " %s::pg_catalog.uuid)",
            (DELIVERY, ORG),
        )
        conn.execute(
            "INSERT INTO platform.event_outbox VALUES ('email.delivery.requested',"
            " pg_catalog.jsonb_build_object('delivery_id', %s::pg_catalog.text),"
            " pg_catalog.jsonb_build_object('organization_id', %s::pg_catalog.text),"
            " 'PUBLISHED', pg_catalog.now() - interval '40 days')",
            (DELIVERY, ORG),
        )


def _call_purge(conn: psycopg.Connection) -> None:
    conn.execute(
        "SELECT pg_catalog.set_config('app.current_organization_id',"
        " %s::pg_catalog.text, false)",
        (ORG,),
    )
    conn.execute(
        "SELECT public.email_delivery_mature_for_purge("
        " %s::pg_catalog.uuid, %s::pg_catalog.uuid)",
        (DELIVERY, ORG),
    )


def test_probe_control_unfixed_purge_runs_caller_code_as_owner(
    estate: tuple[URL, str],
) -> None:
    """The probe must be able to see the bug, or its silence proves nothing."""
    url, database = estate
    _seed_matured_row(url, database)
    with _attack_session(url, database) as conn:
        _call_purge(conn)
        assert "app_admin" in _evidence(conn)


def test_hijack_probe_no_caller_code_runs_after_the_fix(
    estate: tuple[URL, str],
) -> None:
    url, database = estate
    _seed_matured_row(url, database)
    _apply_migration(url, database)
    with _attack_session(url, database) as conn:
        _call_purge(conn)
        assert _evidence(conn) == []
        # The RLS DELETE policy path (purge is evaluated per row by the policy).
        conn.execute(
            "SELECT pg_catalog.set_config('app.current_organization_id',"
            " %s::pg_catalog.text, false)",
            (ORG,),
        )
        deleted = conn.execute(
            "DELETE FROM public.email_delivery RETURNING 1"
        ).fetchall()
        assert len(deleted) == 1  # matured row: eligible, and no capture
        # Every other definer, plus the employment-type trigger.
        conn.execute("SELECT * FROM tenant_catalog.organization_ids(true)")
        conn.execute("SELECT rpt.refresh_sales_analysis_mv(false)")
        conn.execute("SELECT rpt.refresh_sales_analysis_mv(true)")
        conn.execute("SELECT public.app_current_tenant_id()")
        assert _evidence(conn) == []


def test_trigger_definer_is_not_captured(estate: tuple[URL, str]) -> None:
    url, database = estate
    _apply_migration(url, database)
    with _attack_session(url, database) as conn:
        # The fence rejects the write (no authoritative row) - that is the
        # expected outcome; what matters is that no caller code ran.
        with pytest.raises(psycopg.errors.CheckViolation):
            conn.execute(
                "INSERT INTO hr.employment_type (employment_type_id,"
                " organization_id, type_code) VALUES (%s::pg_catalog.uuid,"
                " %s::pg_catalog.uuid, 'x')",
                (DELIVERY, ORG),
            )
        assert _evidence(conn) == []


def test_e3_invoker_first_probe(estate: tuple[URL, str]) -> None:
    """E-3: an unpinned plpgsql INVOKER callee compiled first by the attacker.

    Harness check: an unpinned `DECLARE v uuid` function compiled against the
    attacker's temp `uuid` is reused by the pinned definer that calls it.
    Real check: ERP's own app_current_tenant_id() (reached through FORCE RLS by
    a NOBYPASSRLS owner's definer) is pre-warmed the same way and must not
    capture once pinned.
    """
    url, database = estate
    with _connect(url, "app_admin", database) as conn:
        conn.execute(
            "SELECT pg_catalog.set_config('app.current_tenant',"
            " %s::pg_catalog.text, false)",
            (ORG,),
        )
        conn.execute(f"SET ROLE {RLS_OWNER}")
        conn.execute("INSERT INTO public.e3_rows VALUES (%s::pg_catalog.uuid)", (ORG,))
    with _attack_session(url, database) as conn:
        conn.execute("SELECT public.e3_invoker_probe()")  # compile first
        conn.execute("SELECT public.e3_calls_invoker()")
        assert RLS_OWNER in _evidence(conn), "E-3 harness failed to see the bug"
    # Control for the NOBYPASSRLS-owner path: pre-fix tenant function, unpinned
    # definer, temp uuid domain -> caller code runs as the (NOBYPASSRLS) owner.
    with _attack_session(url, database) as conn:
        conn.execute(
            "SELECT pg_catalog.set_config('app.current_tenant',"
            " %s::pg_catalog.text, false)",
            (ORG,),
        )
        conn.execute("SELECT public.e3_count_unpinned()")
        assert RLS_OWNER in _evidence(conn), "tenant-id control did not capture"

    _apply_migration(url, database)
    with _attack_session(url, database) as conn:
        conn.execute(
            "SELECT pg_catalog.set_config('app.current_tenant', %s::pg_catalog.text,"
            " false)",
            (ORG,),
        )
        conn.execute("SELECT public.app_current_tenant_id()")  # pre-warm
        count = conn.execute("SELECT public.e3_count()").fetchone()[0]
        assert count == 1  # the policy still works for legitimate use
        conn.execute("SELECT public.e3_count_unpinned()")
        assert _evidence(conn) == []


# --------------------------------------------------------------------------
# Behaviour
# --------------------------------------------------------------------------

_MATRIX = [
    # (status, age_days, header_org_matches, setting_org_matches, expected)
    ("PUBLISHED", 40, True, True, True),
    ("DEAD", 31, True, True, True),
    ("PUBLISHED", 29, True, True, False),  # not yet mature
    ("PENDING", 90, True, True, False),  # not terminal
    ("PUBLISHED", 40, False, True, False),  # outbox row belongs to another org
    ("PUBLISHED", 40, True, False, False),  # caller scoped to another org
]
OTHER_ORG = "00000000-0000-0000-0000-0000000000b2"


def _run_matrix(url: URL, database: str) -> list[bool]:
    results: list[bool] = []
    with _connect(url, "app_admin", database) as conn:
        for index, (status, age, header_ok, setting_ok, _) in enumerate(_MATRIX):
            delivery = f"00000000-0000-0000-0000-00000000e{index:03d}"
            conn.execute("DELETE FROM platform.event_outbox")
            conn.execute(
                "INSERT INTO platform.event_outbox VALUES ("
                " 'email.delivery.requested',"
                " pg_catalog.jsonb_build_object('delivery_id', %s::pg_catalog.text),"
                " pg_catalog.jsonb_build_object('organization_id',"
                "  %s::pg_catalog.text), %s,"
                " pg_catalog.now() - pg_catalog.make_interval(days => %s))",
                (delivery, ORG if header_ok else OTHER_ORG, status, age),
            )
            conn.execute(
                "SELECT pg_catalog.set_config('app.current_organization_id',"
                " %s::pg_catalog.text, false)",
                (ORG if setting_ok else OTHER_ORG,),
            )
            results.append(
                bool(
                    conn.execute(
                        "SELECT public.email_delivery_mature_for_purge("
                        " %s::pg_catalog.uuid, %s::pg_catalog.uuid)",
                        (delivery, ORG),
                    ).fetchone()[0]
                )
            )
        # An unset/empty scope is never eligible.
        conn.execute(
            "SELECT pg_catalog.set_config('app.current_organization_id', '', false)"
        )
        results.append(
            bool(
                conn.execute(
                    "SELECT public.email_delivery_mature_for_purge("
                    " %s::pg_catalog.uuid, %s::pg_catalog.uuid)",
                    (DELIVERY, ORG),
                ).fetchone()[0]
            )
        )
    return results


def test_purge_eligibility_is_unchanged(estate: tuple[URL, str]) -> None:
    url, database = estate
    expected = [row[4] for row in _MATRIX] + [False]
    before = _run_matrix(url, database)
    _apply_migration(url, database)
    after = _run_matrix(url, database)
    assert before == expected
    assert after == before


def test_migration_is_rerunnable_and_idempotent(estate: tuple[URL, str]) -> None:
    url, database = estate
    _apply_migration(url, database)
    _apply_migration(url, database)
    with _connect(url, "app_admin", database) as conn:
        rows = conn.execute(_DEFINERS).fetchall()
    assert all(r[2] == PINNED for r in rows if r[1] not in OUTBOX_FUNCTIONS)


def test_tenant_id_acl_is_untouched_even_when_public_holds_execute(
    estate: tuple[URL, str],
) -> None:
    """L-1: the migration never revokes anything on app_current_tenant_id()."""
    url, database = estate
    with _connect(url, "app_admin", database) as conn:
        conn.execute(
            "GRANT EXECUTE ON FUNCTION public.app_current_tenant_id() TO PUBLIC"
        )
        before = conn.execute(
            "SELECT proacl::text FROM pg_proc "
            "WHERE oid = 'public.app_current_tenant_id()'::regprocedure"
        ).fetchone()[0]
    _apply_migration(url, database)
    with _connect(url, "app_admin", database) as conn:
        after = conn.execute(
            "SELECT proacl::text FROM pg_proc "
            "WHERE oid = 'public.app_current_tenant_id()'::regprocedure"
        ).fetchone()[0]
    assert after == before


def test_upgrade_refuses_when_tenant_id_function_is_not_owned_by_app_admin(
    estate: tuple[URL, str],
) -> None:
    """L-2: refuse with a clear error instead of failing mid-deploy."""
    url, database = estate
    with _connect(url, "app_admin", database) as conn:
        conn.execute(
            f"ALTER FUNCTION public.app_current_tenant_id() OWNER TO {RLS_OWNER}"
        )
    with pytest.raises(RuntimeError, match="app_current_tenant_id"):
        _apply_migration(url, database)
