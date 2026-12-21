"""Sub payments routed by receiving account or cash, on PostgreSQL, row security on.

A payment refused for lack of a bank goes in by itself, exactly once, at the
next sync after Finance saves the setting; a third sync changes nothing; and a
posted receipt is never moved to another bank by a later setting.

The sync runs as an ordinary role (not superuser, not owner, no row-security
bypass) with the tenant setting armed on every transaction, so the policies
apply to every statement it issues. Setup and clean-up run as the database
owner. Everything is synthetic.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.db.session_context import tenant_scope_for_session
from app.models.finance.ar.customer import Customer, CustomerType
from app.models.finance.ar.customer_payment import CustomerPayment
from app.models.finance.ar.external_sync import (
    EntityType,
    ExternalSource,
    ExternalSync,
)
from app.models.finance.banking.bank_account import BankAccount, BankAccountStatus
from app.models.finance.core_org.organization import Organization
from app.models.finance.gl.account import Account, AccountType, NormalBalance
from app.models.finance.gl.account_category import AccountCategory, IFRSCategory
from app.models.finance.gl.fiscal_period import FiscalPeriod, PeriodStatus
from app.models.finance.gl.fiscal_year import FiscalYear
from app.models.finance.gl.journal_entry import JournalEntry
from app.services.dotmac_sub import DotmacSubConfig, DotmacSubSyncService
from app.services.dotmac_sub import receiving_accounts as ra
from app.services.dotmac_sub.bank_eligibility import (
    bank_account_problem,
    eligible_bank_account_id,
)
from app.services.dotmac_sub.client import CollectionAccountRecord, PaymentRecord
from app.services.dotmac_sub.sync._constants import SYSTEM_USER_ID

pytestmark = pytest.mark.integration

ROLE = "sub_receiving_rls_probe"
SUB_ACCOUNT = str(uuid.uuid4())
SUB_BILLING_ACCOUNT = "synthetic-billing-account"
T1 = datetime(2026, 12, 15, 9, 0, tzinfo=timezone.utc)
T2 = datetime(2026, 12, 15, 9, 5, tzinfo=timezone.utc)


def _org(code: str) -> Organization:
    return Organization(
        organization_id=uuid.uuid4(),
        organization_code=f"{code}-{uuid.uuid4().hex[:6].upper()}",
        legal_name=f"Synthetic {code}",
        functional_currency_code="NGN",
        presentation_currency_code="NGN",
        fiscal_year_end_month=12,
        fiscal_year_end_day=31,
        is_active=True,
    )


def _gl(org_id, category_id, code, **flags) -> Account:
    return Account(
        account_id=uuid.uuid4(),
        organization_id=org_id,
        category_id=category_id,
        account_code=code,
        account_name=f"Synthetic {code}",
        account_type=flags.pop("account_type", AccountType.POSTING),
        normal_balance=NormalBalance.DEBIT,
        **flags,
    )


def _bank(org_id, gl_id, name, currency="NGN", status=BankAccountStatus.active):
    return BankAccount(
        bank_account_id=uuid.uuid4(),
        organization_id=org_id,
        bank_name="Synthetic Bank",
        account_number="000000" + uuid.uuid4().hex[:4],
        account_name=name,
        currency_code=currency,
        gl_account_id=gl_id,
        status=status,
    )


@pytest.fixture
def real_rls(monkeypatch):
    """The unit conftest stubs app.rls; use the real tenant-setting writers."""
    from app.db import session_context

    spec = importlib.util.spec_from_file_location(
        "_receiving_real_rls", Path(__file__).resolve().parents[2] / "app/rls.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in (
        "set_current_organization_on_connection",
        "set_current_organization_sync",
    ):
        monkeypatch.setattr(session_context, name, getattr(module, name))


@pytest.fixture
def row_security_role(engine):
    with engine.connect() as admin:
        if admin.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": ROLE}):
            admin.execute(text(f"DROP OWNED BY {ROLE}"))
        admin.execute(text(f"DROP ROLE IF EXISTS {ROLE}"))
        admin.execute(text(f"CREATE ROLE {ROLE} NOLOGIN NOSUPERUSER NOBYPASSRLS"))
        schemas = admin.execute(
            text(
                "SELECT nspname FROM pg_namespace "
                "WHERE nspname NOT LIKE 'pg\\_%' AND nspname <> 'information_schema'"
            )
        ).scalars()
        for schema in list(schemas):
            admin.execute(text(f'GRANT USAGE ON SCHEMA "{schema}" TO {ROLE}'))
            admin.execute(
                text(f'GRANT ALL ON ALL TABLES IN SCHEMA "{schema}" TO {ROLE}')
            )
            admin.execute(
                text(f'GRANT ALL ON ALL SEQUENCES IN SCHEMA "{schema}" TO {ROLE}')
            )
            admin.execute(
                text(f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA "{schema}" TO {ROLE}')
            )
        admin.commit()
    try:
        yield ROLE
    finally:
        with engine.connect() as admin:
            admin.execute(text(f"DROP OWNED BY {ROLE}"))
            admin.execute(text(f"DROP ROLE IF EXISTS {ROLE}"))
            admin.commit()


def _wipe(engine, org_ids) -> None:
    """Remove everything the test created for its organizations."""
    sessions = sessionmaker(bind=engine)
    with sessions() as cleanup:
        cleanup.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        cleanup.execute(text("SET LOCAL session_replication_role = 'replica'"))
        cleanup.execute(text("SET LOCAL lock_timeout = '10s'"))
        tables = cleanup.execute(
            text(
                "SELECT c.table_schema, c.table_name, c.column_name "
                "FROM information_schema.columns c "
                "JOIN information_schema.tables t "
                "  ON t.table_schema = c.table_schema AND t.table_name = c.table_name "
                "WHERE t.table_type = 'BASE TABLE' "
                "  AND c.column_name IN ('organization_id', 'tenant_id') "
                "  AND c.table_schema NOT IN ('pg_catalog', 'information_schema')"
            )
        ).all()
        for org_id in org_ids:
            for schema, table, column in tables:
                cleanup.execute(
                    text(
                        f'DELETE FROM "{schema}"."{table}" '  # noqa: S608
                        f'WHERE "{column}"::text = :org'
                    ),
                    {"org": str(org_id)},
                )
        cleanup.commit()


class FakeSub:
    """Stands in for Sub's feed: ascending ``updated_at``, inclusive cursor."""

    def __init__(self, payments, channels, accounts):
        self.payments = payments
        self.channels = channels
        self.accounts = accounts

    def get_payment_channels(self):
        if self.channels is None:
            raise RuntimeError("channel list unavailable")
        yield from self.channels

    def get_collection_accounts(self, **_):
        return list(self.accounts)

    def get_payment(self, payment_id):
        return next(p for p in self.payments if p.id == payment_id)

    def get_payments(self, account_id=None, status=None, updated_since=None, **_):
        since = datetime.fromisoformat(updated_since) if updated_since else None
        for pay in sorted(self.payments, key=lambda p: (p.updated_at, p.id)):
            if since is None or pay.updated_at >= since:
                yield pay

    def close(self):
        pass


def _payment(pay_id, channel, account, updated_at, amount="150.00"):
    return PaymentRecord(
        id=pay_id,
        account_id=SUB_BILLING_ACCOUNT,
        billing_account_id=None,
        amount=Decimal(amount),
        currency="NGN",
        status="succeeded",
        paid_at=datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc),
        external_id=f"ref-{pay_id}",
        payment_channel_id=channel,
        collection_account_id=account,
        updated_at=updated_at,
    )


@pytest.fixture
def world(engine, real_rls, row_security_role):
    admin = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    org_a, org_b = _org("RCVA"), _org("RCVB")
    ids = SimpleNamespace(org_a=org_a.organization_id, org_b=org_b.organization_id)
    with admin() as setup:
        setup.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        setup.add_all([org_a, org_b])
        setup.flush()
        fy = FiscalYear(
            fiscal_year_id=uuid.uuid4(),
            organization_id=ids.org_a,
            year_code="FY2026",
            year_name="FY 2026",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            is_closed=False,
        )
        setup.add(fy)
        setup.flush()
        setup.add(
            FiscalPeriod(
                fiscal_period_id=uuid.uuid4(),
                organization_id=ids.org_a,
                fiscal_year_id=fy.fiscal_year_id,
                period_number=12,
                period_name="December 2026",
                start_date=date(2026, 12, 1),
                end_date=date(2026, 12, 31),
                status=PeriodStatus.OPEN,
            )
        )
        categories = {}
        for org in (ids.org_a, ids.org_b):
            categories[org] = AccountCategory(
                category_id=uuid.uuid4(),
                organization_id=org,
                category_code="ASSETS",
                category_name="Assets",
                ifrs_category=IFRSCategory.ASSETS,
                hierarchy_level=1,
                display_order=1,
            )
            setup.add(categories[org])
        setup.flush()
        cat_a, cat_b = categories[ids.org_a], categories[ids.org_b]
        ar = _gl(
            ids.org_a,
            cat_a.category_id,
            "1100",
            account_type=AccountType.CONTROL,
            subledger_type="AR",
        )
        gl = {
            name: _gl(ids.org_a, cat_a.category_id, code)
            for name, code in (("main", "1201"), ("cash", "1202"), ("usd", "1203"))
        }
        gl["inactive"] = _gl(ids.org_a, cat_a.category_id, "1204")
        gl["inactive_gl"] = _gl(ids.org_a, cat_a.category_id, "1205", is_active=False)
        gl["no_posting"] = _gl(
            ids.org_a, cat_a.category_id, "1206", is_posting_allowed=False
        )
        gl["other_org"] = _gl(ids.org_b, cat_b.category_id, "1201")
        setup.add_all([ar, *gl.values()])
        setup.flush()
        banks = SimpleNamespace(
            main=_bank(ids.org_a, gl["main"].account_id, "Main"),
            cash=_bank(ids.org_a, gl["cash"].account_id, "Cash drawer"),
            usd=_bank(ids.org_a, gl["usd"].account_id, "Dollar", currency="USD"),
            inactive=_bank(
                ids.org_a,
                gl["inactive"].account_id,
                "Closed",
                status=BankAccountStatus.closed,
            ),
            inactive_gl=_bank(ids.org_a, gl["inactive_gl"].account_id, "Dead GL"),
            no_posting=_bank(ids.org_a, gl["no_posting"].account_id, "Locked GL"),
            other_org=_bank(ids.org_b, gl["other_org"].account_id, "Elsewhere"),
        )
        setup.add_all(vars(banks).values())
        customer = Customer(
            customer_id=uuid.uuid4(),
            organization_id=ids.org_a,
            customer_code="SYN-CUS-1",
            customer_type=CustomerType.COMPANY,
            legal_name="Synthetic Customer",
            credit_terms_days=30,
            currency_code="NGN",
            ar_control_account_id=ar.account_id,
            is_active=True,
        )
        setup.add(customer)
        setup.flush()
        setup.add(
            ExternalSync(
                organization_id=ids.org_a,
                source=ExternalSource.DOTMAC_SUB,
                entity_type=EntityType.BILLING_ACCOUNT,
                external_id=SUB_BILLING_ACCOUNT,
                local_entity_id=customer.customer_id,
            )
        )
        setup.commit()
        ids.ar_id = ar.account_id
        ids.customer_id = customer.customer_id
        ids.banks = SimpleNamespace(
            **{name: bank.bank_account_id for name, bank in vars(banks).items()}
        )

    @event.listens_for(Session, "after_begin")
    def _as_ordinary_role(_session, _transaction, connection):  # noqa: ANN001
        if getattr(_session, "_receiving_probe", False):
            connection.execute(text(f"SET LOCAL ROLE {row_security_role}"))

    sessions = sessionmaker(bind=engine, autoflush=False, expire_on_commit=True)
    ids.admin = admin
    ids.sessions = sessions
    try:
        yield ids
    finally:
        event.remove(Session, "after_begin", _as_ordinary_role)
        _wipe(engine, [ids.org_a, ids.org_b])


class Run:
    """One sync pass as the application does it: ordinary role, tenant armed."""

    def __init__(self, world, sub):
        self.world = world
        self.sub = sub

    def sync(self, **kwargs):
        with self.world.sessions() as db:
            db._receiving_probe = True
            with tenant_scope_for_session(db, self.world.org_a):
                assert db.scalar(text("SELECT current_user")) == ROLE
                service = DotmacSubSyncService(
                    db,
                    self.world.org_a,
                    self.world.ar_id,
                    config=DotmacSubConfig(
                        api_url="https://sub.invalid", api_token="t"
                    ),
                )
                service._client = self.sub
                result = service.sync_payments(
                    created_by_user_id=SYSTEM_USER_ID, **kwargs
                )
                posted = service.post_unposted_payments(
                    created_by_user_id=SYSTEM_USER_ID
                )
                db.commit()
                return result, posted

    def save(self, rows=None, cash=None):
        """Save as the page does: the person was shown what is saved now."""
        with self.world.sessions() as db:
            db._receiving_probe = True
            with tenant_scope_for_session(db, self.world.org_a):
                rows = rows or {}
                saved = ra.read_bank_map(db, self.world.org_a)
                ra.save_receiving_accounts(
                    db,
                    self.world.org_a,
                    ra.ReceivingAccountsChoice(
                        rows=rows,
                        originals={key: saved.get(key, "") for key in rows},
                        cash=cash,
                        cash_original=ra.read_cash_bank(db, self.world.org_a) or "",
                    ),
                    listed={a.id: a for a in self.sub.get_collection_accounts()},
                )

    def webhook(self, payment_id):
        """The webhook path: one payment by id, then posting."""
        with self.world.sessions() as db:
            db._receiving_probe = True
            with tenant_scope_for_session(db, self.world.org_a):
                service = DotmacSubSyncService(
                    db,
                    self.world.org_a,
                    self.world.ar_id,
                    config=DotmacSubConfig(
                        api_url="https://sub.invalid", api_token="t"
                    ),
                )
                service._client = self.sub
                result = service.sync_payment_by_id(
                    payment_id, created_by_user_id=SYSTEM_USER_ID
                )
                db.commit()
                return result

    def set_settings(self, bank_map=None, cash=None):
        """Write the settings directly (a stale or hand-made value)."""
        from app.models.domain_settings import SettingValueType
        from app.schemas.settings import DomainSettingUpdate
        from app.services.domain_settings import payments_settings

        with self.world.admin() as db:
            with tenant_scope_for_session(db, self.world.org_a):
                if bank_map is not None:
                    payments_settings.upsert_by_key(
                        db,
                        ra.MAP_SETTING_KEY,
                        DomainSettingUpdate(
                            value_type=SettingValueType.json, value_json=bank_map
                        ),
                        organization_id=self.world.org_a,
                    )
                if cash is not None:
                    payments_settings.upsert_by_key(
                        db,
                        ra.CASH_SETTING_KEY,
                        DomainSettingUpdate(
                            value_type=SettingValueType.string, value_text=cash
                        ),
                        organization_id=self.world.org_a,
                    )

    def read(self, fn):
        with self.world.sessions() as db:
            db._receiving_probe = True
            with tenant_scope_for_session(db, self.world.org_a):
                return fn(db)


def _receipts(world):
    with world.admin() as db:
        db.execute(text("SET LOCAL app.bypass_rls = 'true'"))
        payments = db.scalars(
            select(CustomerPayment)
            .where(CustomerPayment.organization_id == world.org_a)
            .order_by(CustomerPayment.dotmac_sub_id)
        ).all()
        journals = {
            p.dotmac_sub_id: db.scalar(
                select(func.count(JournalEntry.journal_entry_id)).where(
                    JournalEntry.organization_id == world.org_a,
                    JournalEntry.source_document_id == p.payment_id,
                    JournalEntry.source_document_type == "CUSTOMER_PAYMENT",
                )
            )
            for p in payments
        }
        return {
            p.dotmac_sub_id: (
                p.bank_account_id,
                p.journal_entry_id,
                journals[p.dotmac_sub_id],
            )
            for p in payments
        }


@pytest.fixture
def sub(world):
    return FakeSub(
        payments=[
            _payment("pay-transfer", "ch-transfer", SUB_ACCOUNT, T1),
            _payment("pay-cash", "ch-cash", None, T2, amount="40.00"),
        ],
        channels=[
            {"id": "ch-transfer", "name": "Bank Transfer"},
            {"id": "ch-cash", "name": "Cash"},
        ],
        accounts=[
            CollectionAccountRecord(
                SUB_ACCOUNT, "Main account", "Synthetic", "4321", "NGN", True
            )
        ],
    )


def test_the_proof_runs_with_row_security_on(world, sub):
    run = Run(world, sub)

    def probe(db):
        protected = set(
            db.scalars(
                text(
                    "SELECT n.nspname || '.' || c.relname FROM pg_class c "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE c.relrowsecurity"
                )
            )
        )
        return (
            db.scalar(text("SELECT current_user")),
            protected,
            db.scalar(select(func.count(Customer.customer_id))),
        )

    user, protected, visible = run.read(probe)
    assert user == ROLE
    assert {"ar.customer_payment", "ar.customer", "gl.journal_entry"} <= protected
    assert visible == 1  # the tenant's own customer

    # Without the tenant setting the same role sees nothing: row security is on.
    with world.sessions() as db:
        db._receiving_probe = True
        # Clear any tenant or bypass value another test left on this connection.
        db.execute(
            text(
                "SELECT set_config('app.current_organization_id', '', true), "
                "set_config('app.current_tenant', '', true), "
                "set_config('app.bypass_rls', 'false', true)"
            )
        )
        assert db.scalar(select(func.count(Customer.customer_id))) == 0


def test_refused_then_saved_then_one_receipt_each_and_a_third_sync_changes_nothing(
    world, sub
):
    run = Run(world, sub)

    # 1. No setting yet: both payments are refused, held and read again next time.
    first, _ = run.sync()
    assert first.created == 0 and len(first.errors) == 2
    assert sorted(
        (r["channel"], r["receiving_account"], r["count"]) for r in first.held
    ) == [
        ("Bank Transfer", "Main account", 1),
        ("Cash", None, 1),
    ]
    assert _receipts(world) == {}

    # 2. Finance saves the choices.
    run.save(rows={SUB_ACCOUNT: str(world.banks.main)}, cash=str(world.banks.cash))

    # 3. The next sync reads the parked payments again and creates each exactly once.
    second, posted = run.sync()
    assert second.errors == [] and second.held == []
    assert second.created == 2 and posted["errors"] == []
    receipts = _receipts(world)
    assert receipts["pay-transfer"][0] == world.banks.main
    assert receipts["pay-cash"][0] == world.banks.cash
    assert all(
        journal_id is not None and count == 1
        for _b, journal_id, count in receipts.values()
    )

    # 4. A third sync (cursor) and a full re-read (every payment again) change nothing.
    for kwargs in ({}, {"status": "succeeded"}):
        third, posted = run.sync(**kwargs)
        assert third.errors == [] and third.created == 0 and third.updated == 0
        assert posted["posted"] == 0
        assert _receipts(world) == receipts


def test_a_posted_receipt_is_never_moved_by_a_later_setting(world, sub):
    run = Run(world, sub)
    run.save(rows={SUB_ACCOUNT: str(world.banks.main)}, cash=str(world.banks.cash))
    run.sync()
    before = _receipts(world)
    run.save(rows={SUB_ACCOUNT: str(world.banks.cash)}, cash=str(world.banks.main))
    result, posted = run.sync(status="succeeded")
    assert result.errors == [] and result.created == result.updated == 0
    assert _receipts(world) == before


@pytest.mark.parametrize(
    "bank", ["inactive", "inactive_gl", "no_posting", "usd", "other_org"]
)
def test_an_unusable_bank_is_refused_on_save_and_on_use(world, sub, bank):
    run = Run(world, sub)
    bad = getattr(world.banks, bank)

    # Save-time refusal writes nothing.
    with pytest.raises(ra.ReceivingAccountSettingsError):
        run.save(rows={SUB_ACCOUNT: str(bad)})
    assert run.read(lambda db: ra.read_bank_map(db, world.org_a)) == {}

    # Use-time: even if a stale entry exists, the payment is held, not routed.
    run.set_settings(bank_map={SUB_ACCOUNT: str(bad)})
    first, _ = run.sync()
    assert first.created == 0
    assert any(r["receiving_account_id"] == SUB_ACCOUNT for r in first.held)
    assert _receipts(world) == {}


def test_eligibility_and_reasons_on_real_rows(world):
    run = Run(world, FakeSub([], [], []))

    def check(db):
        ok = eligible_bank_account_id(db, world.org_a, world.banks.main, "NGN")
        return {
            "ok": ok,
            "no_currency": eligible_bank_account_id(
                db, world.org_a, world.banks.usd, None
            ),
            "wrong_currency": eligible_bank_account_id(
                db, world.org_a, world.banks.usd, "NGN"
            ),
            "other_org": eligible_bank_account_id(
                db, world.org_a, world.banks.other_org, "NGN"
            ),
            "reasons": {
                name: bank_account_problem(
                    db, world.org_a, getattr(world.banks, name), "NGN"
                )
                for name in (
                    "inactive",
                    "inactive_gl",
                    "no_posting",
                    "usd",
                    "other_org",
                    "main",
                )
            },
        }

    got = run.read(check)
    assert got["ok"] == world.banks.main
    assert got["no_currency"] == world.banks.usd
    assert got["wrong_currency"] is None and got["other_org"] is None
    assert got["reasons"]["main"] is None
    assert "not active" in got["reasons"]["inactive"]
    assert "GL account" in got["reasons"]["inactive_gl"]
    assert "GL account" in got["reasons"]["no_posting"]
    assert "USD" in got["reasons"]["usd"]
    assert "not found" in got["reasons"]["other_org"]


# ---- review fixes ----------------------------------------------------------


def _paystack_world(world, channels):
    return FakeSub(
        payments=[_payment("pay-ps", "ch-ps", SUB_ACCOUNT, T1)],
        channels=channels,
        accounts=[
            CollectionAccountRecord(
                SUB_ACCOUNT, "Main account", "Synthetic", "4321", "NGN", True
            )
        ],
    )


def test_f1_a_failed_channel_list_never_lets_the_map_route_a_rule_channel(world):
    # The channel is a Paystack-rule channel, but its name could not be loaded.
    sub = _paystack_world(world, channels=None)
    run = Run(world, sub)
    run.set_settings(bank_map={SUB_ACCOUNT: str(world.banks.main)})
    result, _ = run.sync()
    assert result.created == 0 and len(result.errors) == 1
    assert [r["count"] for r in result.held] == [1]
    assert _receipts(world) == {}


def test_f1_the_webhook_path_loads_names_so_the_rule_is_not_bypassed(world):
    from app.services.dotmac_sub.sync._bank_mapping import (
        MissingPaymentBankMappingError,
    )

    sub = _paystack_world(world, channels=[{"id": "ch-ps", "name": "Paystack"}])
    run = Run(world, sub)
    run.set_settings(bank_map={SUB_ACCOUNT: str(world.banks.main)})
    # The Paystack rule has no collection bank here: refused, never the map.
    with pytest.raises(MissingPaymentBankMappingError):
        run.webhook("pay-ps")
    assert _receipts(world) == {}


def test_f1_the_webhook_path_routes_a_settings_channel_at_once(world):
    sub = _paystack_world(world, channels=[{"id": "ch-ps", "name": "Bank Transfer"}])
    run = Run(world, sub)
    run.set_settings(bank_map={SUB_ACCOUNT: str(world.banks.main)})
    run.webhook("pay-ps")
    assert _receipts(world)["pay-ps"][0] == world.banks.main


def _refunded(sub, account=SUB_ACCOUNT):
    sub.payments = [
        PaymentRecord(
            **{
                **sub.payments[0].__dict__,
                "status": "partially_refunded",
                "refunded_amount": Decimal("50.00"),
                "updated_at": T2,
                "collection_account_id": account,
            }
        )
    ]


@pytest.mark.parametrize(
    "change", ["mapped_elsewhere", "mapping_cleared", "bank_closed", "corrected_in_sub"]
)
def test_f2_a_posted_receipt_keeps_its_bank_through_a_refund(world, sub, change):
    run = Run(world, sub)
    run.save(rows={SUB_ACCOUNT: str(world.banks.main)})
    run.sync()
    before = _receipts(world)["pay-transfer"]
    assert before[0] == world.banks.main and before[1] is not None

    account = SUB_ACCOUNT
    if change == "mapped_elsewhere":
        run.set_settings(bank_map={SUB_ACCOUNT: str(world.banks.cash)})
    elif change == "mapping_cleared":
        run.set_settings(bank_map={})
    elif change == "bank_closed":
        with world.admin() as db:
            db.execute(text("SET LOCAL app.bypass_rls = 'true'"))
            db.execute(
                text(
                    "UPDATE banking.bank_accounts SET status = 'closed' "
                    "WHERE bank_account_id = :id"
                ),
                {"id": world.banks.main},
            )
            db.commit()
    else:
        account = str(uuid.uuid4())
    sub.payments = [p for p in sub.payments if p.id == "pay-transfer"]
    _refunded(sub, account)
    result, posted = run.sync()
    assert result.errors == [], result.errors
    assert result.updated == 1 and result.held == []
    assert _receipts(world)["pay-transfer"][0] == world.banks.main


def test_f3_cash_with_an_ineligible_saved_entry_is_held_not_sent_to_cash(world, sub):
    sub.payments = [_payment("pay-c", "ch-cash", SUB_ACCOUNT, T1)]
    run = Run(world, sub)
    run.set_settings(
        bank_map={SUB_ACCOUNT: str(world.banks.inactive)}, cash=str(world.banks.cash)
    )
    result, _ = run.sync()
    assert result.created == 0 and len(result.errors) == 1
    assert _receipts(world) == {}


def test_f3_cash_with_no_entry_for_its_account_uses_the_cash_account(world, sub):
    sub.payments = [_payment("pay-c", "ch-cash", SUB_ACCOUNT, T1)]
    run = Run(world, sub)
    run.set_settings(bank_map={}, cash=str(world.banks.cash))
    result, _ = run.sync()
    assert result.created == 1
    assert _receipts(world)["pay-c"][0] == world.banks.cash


def test_m3_two_savers_do_not_silently_undo_each_other(world, sub):
    run = Run(world, sub)
    other_account = str(uuid.uuid4())
    run.set_settings(bank_map={other_account: str(world.banks.cash)})
    # This person's page was opened when nothing was saved for SUB_ACCOUNT, and
    # showed the other account as empty; the other person has saved since.
    with world.sessions() as db:
        db._receiving_probe = True
        with tenant_scope_for_session(db, world.org_a):
            with pytest.raises(ra.ReceivingAccountSettingsError, match="someone else"):
                ra.save_receiving_accounts(
                    db,
                    world.org_a,
                    ra.ReceivingAccountsChoice(
                        rows={
                            SUB_ACCOUNT: str(world.banks.main),
                            other_account: str(world.banks.main),
                        },
                        originals={SUB_ACCOUNT: "", other_account: ""},
                    ),
                    listed={a.id: a for a in sub.get_collection_accounts()},
                    known_ids=[other_account],
                )
    saved = run.read(lambda db: ra.read_bank_map(db, world.org_a))
    assert saved == {other_account: str(world.banks.cash)}


def test_m3_map_and_cash_are_saved_together(world, sub):
    run = Run(world, sub)
    run.save(rows={SUB_ACCOUNT: str(world.banks.main)}, cash=str(world.banks.cash))
    assert run.read(lambda db: ra.read_bank_map(db, world.org_a)) == {
        SUB_ACCOUNT: str(world.banks.main)
    }
    assert run.read(lambda db: ra.read_cash_bank(db, world.org_a)) == str(
        world.banks.cash
    )


@pytest.mark.parametrize("names_load", [True, False])
def test_n1_a_rule_receipt_needs_a_correction_whether_or_not_names_load(
    world, names_load
):
    from app.models.domain_settings import SettingValueType
    from app.schemas.settings import DomainSettingUpdate
    from app.services.domain_settings import payments_settings

    def set_paystack_bank(bank):
        with world.admin() as db:
            with tenant_scope_for_session(db, world.org_a):
                payments_settings.upsert_by_key(
                    db,
                    "paystack_collection_bank_account_id",
                    DomainSettingUpdate(
                        value_type=SettingValueType.string, value_text=str(bank)
                    ),
                    organization_id=world.org_a,
                )

    sub = _paystack_world(world, channels=[{"id": "ch-ps", "name": "Paystack"}])
    run = Run(world, sub)
    set_paystack_bank(world.banks.main)
    run.sync()
    assert _receipts(world)["pay-ps"][0] == world.banks.main

    set_paystack_bank(world.banks.cash)
    sub.channels = [{"id": "ch-ps", "name": "Paystack"}] if names_load else None
    _refunded(sub)
    sub.payments[0] = PaymentRecord(
        **{**sub.payments[0].__dict__, "collection_account_id": SUB_ACCOUNT}
    )
    result, _ = run.sync()
    if names_load:
        assert result.updated == 0 and len(result.errors) == 1
        assert "correction" in str(result.errors).lower()
    else:
        assert result.updated == 0 and result.errors  # held, never reposted
    assert _receipts(world)["pay-ps"][0] == world.banks.main
