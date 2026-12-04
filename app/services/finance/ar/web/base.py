"""
AR Web Service Base - Shared utilities and view transformers.

Provides common functions for AR web services including:
- View transformers for customers, invoices, receipts
- Parsing helpers for status values
- Account and reference data queries
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from app.models.finance.ar.customer import Customer, CustomerType
from app.models.finance.ar.customer_payment import CustomerPayment, PaymentStatus
from app.models.finance.ar.invoice import Invoice, InvoiceStatus
from app.models.finance.ar.invoice_line import InvoiceLine
from app.models.finance.ar.payment_allocation import PaymentAllocation
from app.models.finance.core_org.cost_center import CostCenter
from app.models.finance.core_org.project import Project
from app.models.finance.gl.account import Account
from app.models.finance.gl.account_category import AccountCategory, IFRSCategory
from app.services.finance.common import (
    format_currency,
    format_date,
    format_date_display,
    format_file_size,
    parse_date,
    parse_enum_safe,
)
from app.services.formatters import format_datetime

logger = logging.getLogger(__name__)


# ==============================================================================
# Parsing Utilities
# ==============================================================================


def parse_customer_type(value: str | None) -> CustomerType:
    """Parse customer type from string value."""
    parsed = parse_enum_safe(CustomerType, value, CustomerType.COMPANY)
    return parsed or CustomerType.COMPANY


def parse_invoice_status(value: str | None) -> InvoiceStatus | None:
    """Parse invoice status from string value."""
    if not value:
        return None
    status_map = {
        "PARTIAL": InvoiceStatus.PARTIALLY_PAID,
        "APPLIED": InvoiceStatus.PAID,
        "VOIDED": InvoiceStatus.VOID,
        "CANCELLED": InvoiceStatus.VOID,
    }
    if value in status_map:
        return status_map[value]
    try:
        return InvoiceStatus(value)
    except ValueError:
        return None


def parse_receipt_status(value: str | None) -> PaymentStatus | None:
    """Parse receipt/payment status from string value."""
    if not value:
        return None
    status_map = {
        "DRAFT": PaymentStatus.PENDING,
        "POSTED": PaymentStatus.CLEARED,
        "VOIDED": PaymentStatus.VOID,
        # Backward-compatible alias used by older list filter links/UI.
        "CANCELLED": PaymentStatus.VOID,
    }
    return status_map.get(value)


def normalize_date_range_filters(
    start_date: str | None,
    end_date: str | None,
    query_params: Mapping[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Normalize date-range inputs, including backward-compatible aliases."""
    params = query_params or {}
    normalized_start = start_date or params.get("from_date") or params.get("date_from")
    normalized_end = end_date or params.get("to_date") or params.get("date_to")
    return normalized_start, normalized_end


# ==============================================================================
# Display/Label Utilities
# ==============================================================================


def customer_display_name(customer: Customer) -> str:
    """Get display name for a customer."""
    return customer.trading_name or customer.legal_name


def invoice_status_label(status: InvoiceStatus) -> str:
    """Get display label for invoice status."""
    if status == InvoiceStatus.PARTIALLY_PAID:
        return "PARTIAL"
    return str(status.value)


def receipt_status_label(status: PaymentStatus) -> str:
    """Get display label for receipt/payment status."""
    if status == PaymentStatus.CLEARED:
        return "POSTED"
    if status == PaymentStatus.PENDING:
        return "DRAFT"
    if status in {PaymentStatus.VOID, PaymentStatus.BOUNCED, PaymentStatus.REVERSED}:
        return "VOIDED"
    return str(status.value)


# ==============================================================================
# View Transformers - Customers
# ==============================================================================


def customer_option_view(customer: Customer) -> dict:
    """Transform customer to option/select view."""
    return {
        "customer_id": str(customer.customer_id),
        "customer_name": customer_display_name(customer),
        "customer_code": customer.customer_code,
        "currency_code": customer.currency_code,
        "payment_terms_days": customer.credit_terms_days,
        "default_tax_code_id": str(customer.default_tax_code_id)
        if customer.default_tax_code_id
        else None,
        "is_vat_exempt": getattr(customer, "is_vat_exempt", False),
    }


def customer_form_view(customer: Customer) -> dict:
    """Transform customer to form edit view."""
    contact = customer.primary_contact or {}
    return {
        "customer_id": customer.customer_id,
        "customer_code": customer.customer_code,
        "customer_name": customer_display_name(customer),
        "tax_id": customer.tax_identification_number,
        "default_tax_code_id": customer.default_tax_code_id,
        "currency_code": customer.currency_code,
        "payment_terms_days": customer.credit_terms_days,
        "credit_limit": customer.credit_limit,
        "credit_hold": customer.credit_hold,
        "default_revenue_account_id": customer.default_revenue_account_id,
        "default_receivable_account_id": customer.ar_control_account_id,
        "email": contact.get("email"),
        "phone": contact.get("phone"),
        "billing_address": (customer.billing_address or {}).get("address", ""),
        "shipping_address": (customer.shipping_address or {}).get("address", ""),
        "is_active": customer.is_active,
        "is_vat_exempt": customer.is_vat_exempt,
        "parent_customer_id": str(customer.parent_customer_id)
        if customer.parent_customer_id
        else None,
    }


def customer_list_view(
    customer: Customer,
    balance: Decimal,
    created_by_name: str | None = None,
    balance_trend: list[float] | None = None,
    child_count: int = 0,
    paid_total: Decimal | None = None,
    aging: Mapping[str, object] | None = None,
    dotmac_sub_metrics: Mapping[str, object] | None = None,
) -> dict:
    """Transform customer to list view."""
    # Resolve parent name safely (parent may be eagerly loaded or None)
    parent_name: str | None = None
    parent_id = customer.parent_customer_id
    try:
        parent = customer.parent_customer
        if parent:
            parent_name = customer_display_name(parent)
    except Exception:
        parent_name = None

    metrics = dotmac_sub_metrics or customer.dotmac_sub_metrics or {}
    mrr = Decimal(str(metrics.get("mrr") or "0"))
    arr = Decimal(str(metrics.get("arr") or "0"))
    recurring_count = int(str(metrics.get("recurring_subscription_count") or 0))
    next_renewal_at = metrics.get("next_renewal_at")
    if isinstance(next_renewal_at, str) and "T" in next_renewal_at:
        next_renewal_at = next_renewal_at.split("T", 1)[0]

    aging = aging or {}
    overdue_amount = sum(
        Decimal(str(aging.get(key) or "0"))
        for key in ("days_1_30", "days_31_60", "days_61_90", "over_90")
    )

    return {
        "customer_id": customer.customer_id,
        "customer_code": customer.customer_code,
        "customer_name": customer_display_name(customer),
        "legal_name": customer.legal_name,
        "trading_name": customer.trading_name,
        "tax_id": customer.tax_identification_number,
        "payment_terms_days": customer.credit_terms_days,
        "credit_limit": format_currency(
            customer.credit_limit or Decimal("0"),
            customer.currency_code,
        ),
        "balance": format_currency(balance, customer.currency_code),
        "paid_total": format_currency(
            paid_total or Decimal("0"), customer.currency_code
        ),
        "overdue_amount": format_currency(overdue_amount, customer.currency_code),
        "oldest_overdue_days": aging.get("oldest_days"),
        "subscriber_status": metrics.get("subscriber_status"),
        "service_status": metrics.get("service_status"),
        "recurring_subscription_count": recurring_count,
        "next_renewal_at": next_renewal_at,
        "mrr": format_currency(mrr, customer.currency_code),
        "arr": format_currency(arr, customer.currency_code),
        "balance_trend": balance_trend
        if balance_trend and any(v > 0 for v in balance_trend)
        else None,
        "is_active": customer.is_active,
        "parent_customer_id": str(parent_id) if parent_id else None,
        "parent_customer_name": parent_name,
        "child_count": child_count,
        "created_at": customer.created_at,
        "created_by_user_id": customer.created_by_user_id,
        "created_by_name": created_by_name,
        "updated_at": customer.updated_at,
    }


def customer_detail_view(customer: Customer, balance: Decimal) -> dict:
    """Transform customer to detail view."""
    contact = customer.primary_contact or {}

    parent_name: str | None = None
    parent_code: str | None = None
    parent_id = customer.parent_customer_id
    try:
        parent = customer.parent_customer
        if parent:
            parent_name = customer_display_name(parent)
            parent_code = parent.customer_code
    except Exception:
        parent_name = None
        parent_code = None

    return {
        "customer_id": customer.customer_id,
        "customer_code": customer.customer_code,
        "customer_name": customer_display_name(customer),
        "tax_id": customer.tax_identification_number,
        "default_tax_code_id": customer.default_tax_code_id,
        "currency_code": customer.currency_code,
        "payment_terms_days": customer.credit_terms_days,
        "credit_limit": format_currency(
            customer.credit_limit or Decimal("0"),
            customer.currency_code,
        ),
        "balance": format_currency(balance, customer.currency_code),
        "default_revenue_account_id": customer.default_revenue_account_id,
        "default_receivable_account_id": customer.ar_control_account_id,
        "email": contact.get("email"),
        "phone": contact.get("phone"),
        "billing_address": (customer.billing_address or {}).get("address", ""),
        "shipping_address": (customer.shipping_address or {}).get("address", ""),
        "is_active": customer.is_active,
        "parent_customer_id": str(parent_id) if parent_id else None,
        "parent_customer_name": parent_name,
        "parent_customer_code": parent_code,
    }


# ==============================================================================
# View Transformers - Invoices
# ==============================================================================


def _format_quantity(qty: Decimal) -> str:
    """Format quantity, stripping unnecessary trailing zeros."""
    normalized = qty.normalize()
    # Avoid scientific notation for very large/small values
    return f"{normalized:f}"


def invoice_line_view(line: InvoiceLine, currency_code: str) -> dict:
    """Transform invoice line to view."""
    return {
        "line_id": line.line_id,
        "line_number": line.line_number,
        "description": line.description,
        "quantity": _format_quantity(line.quantity),
        "unit_price": format_currency(line.unit_price, currency_code),
        "discount_amount": format_currency(line.discount_amount, currency_code),
        "tax_amount": format_currency(line.tax_amount, currency_code),
        "tax_amount_raw": float(line.tax_amount),
        "tax_code_id": line.tax_code_id,
        "line_amount": format_currency(line.line_amount, currency_code),
        "revenue_account_id": line.revenue_account_id,
        "item_id": line.item_id,
        "cost_center_id": line.cost_center_id,
        "project_id": line.project_id,
    }


def _compute_receivable(invoice: Invoice) -> Decimal:
    """Compute effective receivable after deductions."""
    withholding_tax_amount = getattr(invoice, "withholding_tax_amount", Decimal("0"))
    stamp_duty_amount = getattr(invoice, "stamp_duty_amount", Decimal("0"))
    deductions = withholding_tax_amount or Decimal("0")
    if getattr(invoice, "vat_withheld", False):
        deductions += invoice.tax_amount or Decimal("0")
    if (
        getattr(invoice, "stamp_duty_treatment", None) == "DEDUCTED"
        and stamp_duty_amount
    ):
        deductions += stamp_duty_amount
    return invoice.total_amount - deductions


def invoice_detail_view(invoice: Invoice, customer: Customer | None) -> dict:
    """Transform invoice to detail view."""
    balance = invoice.balance_due
    today = date.today()
    discount_amount = getattr(invoice, "discount_amount", None)
    withholding_tax_amount = getattr(invoice, "withholding_tax_amount", Decimal("0"))
    stamp_duty_amount = getattr(invoice, "stamp_duty_amount", Decimal("0"))
    return {
        "invoice_id": invoice.invoice_id,
        "invoice_number": invoice.invoice_number,
        "invoice_type": invoice.invoice_type.value,
        "customer_id": invoice.customer_id,
        "customer_name": customer_display_name(customer) if customer else "",
        "invoice_date": format_date_display(invoice.invoice_date),
        "due_date": format_date_display(invoice.due_date),
        "currency_code": invoice.currency_code,
        "currency": invoice.currency_code,
        "payment_terms": None,  # Set by invoice_detail_context if available
        "billing_address": getattr(invoice, "billing_address", None),
        "customer_tin": customer.tax_identification_number if customer else None,
        "purpose": getattr(invoice, "purpose", None),
        "subtotal": format_currency(invoice.subtotal, invoice.currency_code),
        "discount_amount": format_currency(discount_amount, invoice.currency_code)
        if discount_amount is not None
        else None,
        "tax_amount": format_currency(invoice.tax_amount, invoice.currency_code),
        "total_amount": format_currency(invoice.total_amount, invoice.currency_code),
        "amount_paid": format_currency(invoice.amount_paid, invoice.currency_code),
        "amount_paid_raw": float(invoice.amount_paid),
        "balance": format_currency(balance, invoice.currency_code),
        "balance_due": balance,
        "withholding_tax": format_currency(
            withholding_tax_amount, invoice.currency_code
        )
        if withholding_tax_amount
        else None,
        "withholding_tax_raw": float(withholding_tax_amount)
        if withholding_tax_amount
        else 0,
        "vat_withheld": getattr(invoice, "vat_withheld", False),
        "vat_withheld_amount": format_currency(
            invoice.tax_amount, invoice.currency_code
        )
        if getattr(invoice, "vat_withheld", False)
        else None,
        "vat_withheld_amount_raw": float(invoice.tax_amount)
        if getattr(invoice, "vat_withheld", False)
        else 0,
        "stamp_duty": format_currency(stamp_duty_amount, invoice.currency_code)
        if stamp_duty_amount
        else None,
        "stamp_duty_raw": float(stamp_duty_amount) if stamp_duty_amount else 0,
        "stamp_duty_treatment_label": (
            "Deducted"
            if getattr(invoice, "stamp_duty_treatment", None) == "DEDUCTED"
            else "Paid Separately"
            if getattr(invoice, "stamp_duty_treatment", None) == "PAID_SEPARATELY"
            else None
        ),
        "amount_receivable": format_currency(
            _compute_receivable(invoice), invoice.currency_code
        )
        if (
            withholding_tax_amount
            or getattr(invoice, "vat_withheld", False)
            or (
                stamp_duty_amount
                and getattr(invoice, "stamp_duty_treatment", None) == "DEDUCTED"
            )
        )
        else None,
        "amount_receivable_raw": float(_compute_receivable(invoice)),
        "status": invoice_status_label(invoice.status),
        "is_overdue": (
            invoice.due_date < today
            and invoice.status not in {InvoiceStatus.PAID, InvoiceStatus.VOID}
        ),
        "notes": invoice.notes,
        "internal_notes": invoice.internal_notes,
        # Audit trail timestamps
        "created_at": format_date(invoice.created_at) if invoice.created_at else None,
        "audit_created_at": format_datetime(invoice.created_at)
        if invoice.created_at
        else None,
        "updated_at": format_datetime(invoice.updated_at)
        if invoice.updated_at
        else None,
        "was_updated": bool(
            invoice.updated_at and invoice.updated_at != invoice.created_at
        ),
        "submitted_at": format_datetime(invoice.submitted_at)
        if getattr(invoice, "submitted_at", None)
        else None,
        "approved_at": format_datetime(invoice.approved_at)
        if getattr(invoice, "approved_at", None)
        else None,
        "posted_at": format_datetime(invoice.posted_at)
        if getattr(invoice, "posted_at", None)
        else None,
        "voided_at": format_datetime(invoice.voided_at)
        if getattr(invoice, "voided_at", None)
        else None,
    }


# ==============================================================================
# View Transformers - Receipts/Payments
# ==============================================================================


def receipt_detail_view(payment: CustomerPayment, customer: Customer | None) -> dict:
    """Transform receipt/payment to detail view."""
    return {
        "receipt_id": payment.payment_id,
        "receipt_number": payment.payment_number,
        "customer_id": payment.customer_id,
        "customer_name": customer_display_name(customer) if customer else "",
        "receipt_date": format_date_display(payment.payment_date),
        "payment_method": payment.payment_method.value,
        "reference_number": payment.reference,
        "description": payment.description,
        "amount": format_currency(payment.amount, payment.currency_code),
        "gross_amount": format_currency(payment.gross_amount, payment.currency_code),
        "wht_amount": format_currency(payment.wht_amount, payment.currency_code)
        if payment.wht_amount
        else None,
        "wht_code_id": payment.wht_code_id,
        "wht_certificate_number": payment.wht_certificate_number,
        "has_wht": payment.wht_amount and payment.wht_amount > 0,
        "status": receipt_status_label(payment.status),
        "currency_code": payment.currency_code,
        "bank_account_id": payment.bank_account_id,
    }


def allocation_view(
    allocation: PaymentAllocation,
    invoice: Invoice | None,
    currency_code: str,
) -> dict:
    """Transform payment allocation to view."""
    return {
        "allocation_id": allocation.allocation_id,
        "invoice_id": allocation.invoice_id,
        "invoice_number": invoice.invoice_number if invoice else "",
        "allocated_amount": format_currency(allocation.allocated_amount, currency_code),
        "discount_taken": format_currency(allocation.discount_taken, currency_code),
        "write_off_amount": format_currency(allocation.write_off_amount, currency_code),
        "exchange_difference": format_currency(
            allocation.exchange_difference,
            currency_code,
        ),
        "allocation_date": format_date_display(allocation.allocation_date),
    }


# ==============================================================================
# Reference Data Queries
# ==============================================================================


def get_accounts(
    db: Session,
    organization_id: UUID,
    ifrs_category: IFRSCategory,
    subledger_type: str | None = None,
) -> list[Account]:
    """Get accounts filtered by IFRS category and optional subledger type."""
    query = (
        select(Account)
        .join(AccountCategory, Account.category_id == AccountCategory.category_id)
        .where(
            Account.organization_id == organization_id,
            Account.is_active.is_(True),
            AccountCategory.ifrs_category == ifrs_category,
        )
    )
    if subledger_type:
        query = query.where(Account.subledger_type == subledger_type)
    return list(db.scalars(query.order_by(Account.account_code)).all())


def get_cost_centers(db: Session, organization_id: UUID) -> list[CostCenter]:
    """Get active cost centers for organization."""
    return list(
        db.scalars(
            select(CostCenter)
            .where(
                CostCenter.organization_id == organization_id,
                CostCenter.is_active.is_(True),
            )
            .order_by(CostCenter.cost_center_code)
        ).all()
    )


def get_projects(db: Session, organization_id: UUID) -> list[Project]:
    """Get projects for organization."""
    return list(
        db.scalars(
            select(Project)
            .options(
                load_only(
                    Project.project_id,
                    Project.project_code,
                    Project.project_name,
                )
            )
            .where(Project.organization_id == organization_id)
            .order_by(Project.project_code)
        ).all()
    )


def calculate_customer_balance_trends(
    db: Session,
    organization_id: UUID,
    customer_ids: list[UUID],
    months: int = 6,
) -> dict[UUID, list[float]]:
    """
    Calculate monthly balance trends for customers over the last N months.

    Returns a dict mapping customer_id to a list of balance values.
    """
    if not customer_ids:
        return {}

    from dateutil.relativedelta import relativedelta  # type: ignore[import-untyped]

    trends: dict[UUID, list[float]] = {cid: [] for cid in customer_ids}
    today = date.today()

    for i in range(months - 1, -1, -1):
        if i == 0:
            as_of_date = today
        else:
            month_start = today.replace(day=1) - relativedelta(months=i)
            next_month = month_start + relativedelta(months=1)
            as_of_date = next_month - timedelta(days=1)

        balances = db.execute(
            select(
                Invoice.customer_id,
                func.coalesce(func.sum(Invoice.balance_due), 0).label("balance"),
            )
            .where(
                Invoice.organization_id == organization_id,
                Invoice.customer_id.in_(customer_ids),
                Invoice.invoice_date <= as_of_date,
                Invoice.status.in_(
                    [
                        InvoiceStatus.POSTED,
                        InvoiceStatus.PARTIALLY_PAID,
                        InvoiceStatus.PAID,
                        InvoiceStatus.OVERDUE,
                    ]
                ),
            )
            .group_by(Invoice.customer_id)
        ).all()

        balance_map = {row.customer_id: float(row.balance) for row in balances}

        for cid in customer_ids:
            trends[cid].append(balance_map.get(cid, 0.0))

    return trends


# ==============================================================================
# Data Classes
# ==============================================================================


@dataclass
class InvoiceStats:
    """Statistics for invoice list view."""

    total_outstanding: str
    past_due: str
    due_this_week: str
    this_month: str


# Re-export common utilities for convenience
__all__ = [
    # Parsing utilities
    "parse_date",
    "format_date",
    "format_currency",
    "format_file_size",
    "parse_customer_type",
    "parse_invoice_status",
    "parse_receipt_status",
    # Display utilities
    "customer_display_name",
    "invoice_status_label",
    "receipt_status_label",
    # View transformers - customers
    "customer_option_view",
    "customer_form_view",
    "customer_list_view",
    "customer_detail_view",
    # View transformers - invoices
    "invoice_line_view",
    "invoice_detail_view",
    # View transformers - receipts
    "receipt_detail_view",
    "allocation_view",
    # Reference data queries
    "get_accounts",
    "get_cost_centers",
    "get_projects",
    "calculate_customer_balance_trends",
    # Data classes
    "InvoiceStats",
    # Logger
    "logger",
]
