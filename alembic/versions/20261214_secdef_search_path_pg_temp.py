"""Close the temp-schema (``pg_temp``) capture of ERP's SECURITY DEFINER paths.

PostgreSQL searches a session's temporary schema FIRST for relation and TYPE
names unless ``pg_temp`` is named explicitly in ``search_path`` -- including
under ``SET search_path = ''`` and ``SET search_path = pg_catalog``. A role
holding TEMP on the database (PUBLIC does by default) can therefore plant a
temp domain called ``text`` (or ``uuid``, ``jsonb``, ``timestamptz``,
``record``) and have its CHECK code run as the function owner (``app_admin``,
BYPASSRLS) whenever a definer resolves that bare type name.
``pg_temp`` is never searched for unqualified FUNCTIONS or OPERATORS.

Reachable today: ``public.email_delivery_mature_for_purge(uuid, uuid)`` casts
with a bare ``::text`` and pins ``pg_catalog`` without ``pg_temp``, and is
called by the RESTRICTIVE DELETE policy on ``public.email_delivery``. Every
other ERP definer is type-free today and is pinned here as defence in depth.

Objects touched, and nothing else (no table, index, trigger, policy, role or
database privilege is changed; no row is read or written):

1. ``CREATE OR REPLACE public.email_delivery_mature_for_purge(uuid, uuid)``
   -- every cast ``::pg_catalog.text``, every builtin schema-qualified,
   ``SET search_path = pg_catalog, pg_temp``. Same signature, same result.
2. ``ALTER FUNCTION tenant_catalog.organization_ids(boolean) SET search_path``
3. ``ALTER FUNCTION hr.enforce_employment_type_projection() SET search_path``
4. ``ALTER FUNCTION rpt.refresh_sales_analysis_mv(boolean) SET search_path``
   (all three: ``pg_catalog, pg_temp``; bodies are untouched and already
   type-free and schema-qualified).
4b. ``ALTER FUNCTION platform.guard_email_outbox_retention() SET search_path``
   (invoker trigger function with ``text``/``uuid`` DECLAREs; hardening, since
   no definer writes ``platform.event_outbox`` today).
5. ISOLATED BLOCK ``_replace_app_current_tenant_id``:
   ``CREATE OR REPLACE public.app_current_tenant_id()`` fully qualified
   (``pg_catalog.uuid``, ``pg_catalog.current_setting``) with NO SET clause
   ("shape C", architect review of Starter #1236): it declares no type, so the
   E-3 compile-first capture does not apply, and a SET costs ~63% on RLS
   sequential scans. Kept apart so the final shape can still change.

Not touched: the four outbox claim/settle definers
(``claim_outbox_batch``, ``settle_outbox_event``, ``claim_platform_outbox_batch``,
``settle_platform_outbox_event``). They keep ``search_path = ''`` because the
pinned kernel (a105) verifier requires the empty path; they move with the
kernel a112 adoption.

``CREATE OR REPLACE`` / ``ALTER FUNCTION ... SET`` keep owner and ACL. The
revision re-asserts "no PUBLIC EXECUTE" and grants nothing. Locks are limited
to the ``pg_proc`` rows of these functions; ``lock_timeout`` is bounded so
a blocked replace fails fast instead of queueing behind traffic.

Revision ID: 20261214_secdef_pgtemp
Revises: 20261208_mr_removed_qty
Create Date: 2026-12-14
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision = "20261214_secdef_pgtemp"
down_revision = "20261208_mr_removed_qty"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PINNED_PATH = "pg_catalog, pg_temp"

PURGE_SIG = "public.email_delivery_mature_for_purge(uuid, uuid)"
ORGANIZATION_IDS_SIG = "tenant_catalog.organization_ids(boolean)"
EMPLOYMENT_TYPE_SIG = "hr.enforce_employment_type_projection()"
SALES_MV_SIG = "rpt.refresh_sales_analysis_mv(boolean)"
TENANT_ID_SIG = "public.app_current_tenant_id()"
OUTBOX_GUARD_SIG = "platform.guard_email_outbox_retention()"

#: (signature, search_path to restore on downgrade). ALTER-only functions.
_ALTER_ONLY: tuple[tuple[str, str], ...] = (
    (ORGANIZATION_IDS_SIG, "pg_catalog"),
    (EMPLOYMENT_TYPE_SIG, "pg_catalog"),
    (SALES_MV_SIG, "''"),
)

#: Definers that must already exist, be SECURITY DEFINER and be app_admin-owned.
_OWNED_DEFINERS: tuple[str, ...] = (PURGE_SIG, *(sig for sig, _ in _ALTER_ONLY))

#: Non-definer functions that are replaced or pinned and so must be app_admin-owned.
_OWNED_PLAIN: tuple[str, ...] = (TENANT_ID_SIG, OUTBOX_GUARD_SIG)

_PURGE_PINNED = f"""
CREATE OR REPLACE FUNCTION public.email_delivery_mature_for_purge(
    requested_delivery_id pg_catalog.uuid,
    requested_organization_id pg_catalog.uuid
) RETURNS pg_catalog.bool
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = {PINNED_PATH}
AS $function$
    SELECT COALESCE(
        NULLIF(pg_catalog.current_setting('app.current_organization_id', true), '')
            = requested_organization_id::pg_catalog.text,
        false
    ) AND EXISTS (
        SELECT 1 FROM platform.event_outbox AS event
        WHERE event.event_name = 'email.delivery.requested'
          AND event.payload ->> 'delivery_id'
              = requested_delivery_id::pg_catalog.text
          AND event.headers ->> 'organization_id'
              = requested_organization_id::pg_catalog.text
          AND event.status IN ('PUBLISHED', 'DEAD')
          AND event.terminal_at < pg_catalog.now() - interval '30 days'
    )
$function$
"""

# Verbatim from 20260929_email_delivery_payload; restored by downgrade only.
_PURGE_ORIGINAL = """
CREATE OR REPLACE FUNCTION public.email_delivery_mature_for_purge(
    requested_delivery_id uuid, requested_organization_id uuid
) RETURNS boolean
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
    SELECT COALESCE(
        NULLIF(current_setting('app.current_organization_id', true), '')
            = requested_organization_id::text,
        false
    ) AND EXISTS (
        SELECT 1 FROM platform.event_outbox AS event
        WHERE event.event_name = 'email.delivery.requested'
          AND event.payload ->> 'delivery_id' = requested_delivery_id::text
          AND event.headers ->> 'organization_id'
              = requested_organization_id::text
          AND event.status IN ('PUBLISHED', 'DEAD')
          AND event.terminal_at < now() - interval '30 days'
    )
$function$
"""

# --- ISOLATED BLOCK: app_current_tenant_id ---------------------------------
# Shape C: fully qualified, deliberately NO `SET search_path` (RLS per-row cost;
# no DECLARE type, so E-3 does not apply). Edit ONLY here if the shape changes.
# The 20260813 adoption markers ("returns uuid", "stable",
# "current_setting('app.current_tenant', true)", "invalid_text_representation")
# are preserved; tests assert that against pg_get_functiondef.
_TENANT_ID_QUALIFIED = """
CREATE OR REPLACE FUNCTION public.app_current_tenant_id()
RETURNS pg_catalog.uuid
LANGUAGE plpgsql
STABLE
AS $$
BEGIN
    RETURN NULLIF(pg_catalog.current_setting('app.current_tenant', true), '')
           ::pg_catalog.uuid;
EXCEPTION
    WHEN invalid_text_representation THEN
        RETURN NULL;
END;
$$
"""

# Verbatim from 20260813_tenant_projection; restored by downgrade only.
_TENANT_ID_ORIGINAL = """
CREATE OR REPLACE FUNCTION public.app_current_tenant_id()
RETURNS uuid
LANGUAGE plpgsql
STABLE
AS $$
BEGIN
    RETURN NULLIF(current_setting('app.current_tenant', true), '')::uuid;
EXCEPTION
    WHEN invalid_text_representation THEN
        RETURN NULL;
END;
$$
"""


def _replace_app_current_tenant_id() -> None:
    # No ACL change: CREATE OR REPLACE keeps the existing grants exactly.
    op.execute(_TENANT_ID_QUALIFIED)


def _restore_app_current_tenant_id() -> None:
    op.execute(_TENANT_ID_ORIGINAL)


# --- end isolated block -----------------------------------------------------


def _require_definer_prerequisites(bind: sa.Connection) -> None:
    owner = str(bind.scalar(sa.text("SELECT current_user")))
    if owner != "app_admin":
        raise RuntimeError(
            f"definer search_path pin must run as 'app_admin', not {owner!r}: "
            "replacing a function under another identity would change its owner "
            "or fail midway"
        )
    for signature in (*_OWNED_DEFINERS, *_OWNED_PLAIN):
        row = bind.execute(
            sa.text(
                """
                SELECT p.prosecdef, pg_get_userbyid(p.proowner)
                  FROM pg_proc AS p
                 WHERE p.oid = to_regprocedure(CAST(:signature AS text))
                """
            ),
            {"signature": signature},
        ).first()
        if row is None:
            raise RuntimeError(f"{signature} does not exist; refusing to continue")
        if row[1] != "app_admin" or (signature in _OWNED_DEFINERS and not row[0]):
            raise RuntimeError(
                f"{signature} drifted: expected owner app_admin"
                f"{' and SECURITY DEFINER' if signature in _OWNED_DEFINERS else ''}"
                f", found definer={row[0]!r} owner={row[1]!r}"
            )


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    _require_definer_prerequisites(bind)
    # Fail fast rather than queue behind live traffic; SET LOCAL ends with the
    # migration transaction.
    op.execute("SET LOCAL lock_timeout = '5s'")

    op.execute(_PURGE_PINNED)
    op.execute(f"REVOKE ALL ON FUNCTION {PURGE_SIG} FROM PUBLIC")
    for signature, _ in _ALTER_ONLY:
        op.execute(f"ALTER FUNCTION {signature} SET search_path = {PINNED_PATH}")
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    # Invoker trigger function with generic DECLARE types (E-3 hardening).
    op.execute(f"ALTER FUNCTION {OUTBOX_GUARD_SIG} SET search_path = {PINNED_PATH}")
    _replace_app_current_tenant_id()


def downgrade() -> None:
    """Restore the pre-fix definitions. This REOPENS the temp-schema capture."""
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    _require_definer_prerequisites(bind)
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(_PURGE_ORIGINAL)
    op.execute(f"REVOKE ALL ON FUNCTION {PURGE_SIG} FROM PUBLIC")
    for signature, original_path in _ALTER_ONLY:
        op.execute(f"ALTER FUNCTION {signature} SET search_path = {original_path}")
    op.execute(f"ALTER FUNCTION {OUTBOX_GUARD_SIG} RESET search_path")
    _restore_app_current_tenant_id()
