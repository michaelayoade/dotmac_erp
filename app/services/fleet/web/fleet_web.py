"""
Fleet Web Service - Context builders for HTML routes.

Provides methods to build template context for fleet management pages.
"""

import logging
from calendar import month_name
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import UUID

if TYPE_CHECKING:
    from fastapi import Request
    from fastapi.responses import RedirectResponse

from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import inspect, or_
from sqlalchemy import select as sa_select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.expense.expense_claim import ExpenseClaim, ExpenseClaimStatus
from app.models.finance.core_org.location import Location
from app.models.finance.gl.account import Account
from app.models.fleet.enums import (
    AssignmentType,
    DocumentType,
    FuelType,
    IncidentSeverity,
    IncidentStatus,
    IncidentType,
    MaintenanceStatus,
    MaintenanceType,
    OwnershipType,
    ReservationStatus,
    VehicleStatus,
    VehicleType,
)
from app.models.fleet.vehicle import Vehicle
from app.models.people.hr.employee import Employee, EmployeeStatus
from app.schemas.fleet.maintenance import MaintenanceComplete
from app.services.common import (
    NotFoundError,
    PaginationParams,
    ServiceError,
    coerce_uuid,
)
from app.services.common_filters import build_active_filters
from app.services.fleet.assignment_service import AssignmentService
from app.services.fleet.document_service import DocumentService
from app.services.fleet.fuel_service import FuelService
from app.services.fleet.incident_service import IncidentService
from app.services.fleet.maintenance_service import MaintenanceService
from app.services.fleet.reservation_service import ReservationService
from app.services.fleet.tracking.traccar_service import FleetTrackingService
from app.services.fleet.vehicle_service import VehicleService
from app.services.recent_activity import get_recent_activity_for_record
from app.models.finance.ap.supplier_invoice import (
    SupplierInvoice,
    SupplierInvoiceStatus,
)
from app.models.finance.ap.supplier_invoice_line import SupplierInvoiceLine

logger = logging.getLogger(__name__)


class FleetWebService:
    """Web service methods for fleet management pages."""

    REPORT_EXPENSE_CATEGORY_NAMES = (
        "Vehicle Fuel Expense",
        "Car Repairs and Maintenance",
    )
    FUEL_LOG_ATTACHMENT_ENTITY_TYPE = "FLEET_FUEL_LOG"
    INCIDENT_ATTACHMENT_ENTITY_TYPE = "FLEET_INCIDENT"
    MAINTENANCE_ATTACHMENT_ENTITY_TYPE = "FLEET_MAINTENANCE"

    def __init__(self, db: Session):
        self.db = db

    def _fleet_tables_ready(self) -> bool:
        """Check if fleet schema tables exist to avoid hard failures."""
        try:
            inspector = inspect(self.db.get_bind())
            return inspector.has_table("vehicle", schema="fleet")
        except Exception:
            logger.exception("Failed to inspect fleet schema tables")
            return False

    def _get_locations(self, organization_id: UUID) -> list[Location]:
        """Get active locations (branches) for dropdowns."""
        stmt = (
            sa_select(Location)
            .where(
                Location.organization_id == organization_id,
                Location.is_active == True,  # noqa: E712
            )
            .order_by(Location.location_name.asc())
        )
        return list(self.db.scalars(stmt).all())

    def _get_employees(self, organization_id: UUID) -> list[Employee]:
        """Get active employees for dropdowns."""
        stmt = (
            sa_select(Employee)
            .where(
                Employee.organization_id == organization_id,
                Employee.status == EmployeeStatus.ACTIVE,
            )
            .order_by(Employee.employee_code.asc())
        )
        return list(self.db.scalars(stmt).all())

    def _resolve_active_employee_id_for_auth(
        self, organization_id: UUID, auth: Any
    ) -> UUID:
        """Resolve the current web auth principal to an active HR employee."""
        employee_id = getattr(auth, "employee_id", None)
        person_id = getattr(auth, "person_id", None)
        user_id = getattr(auth, "user_id", None)

        employee_conditions = []
        for candidate in (employee_id, person_id, user_id):
            if candidate is None:
                continue
            candidate_uuid = coerce_uuid(candidate)
            employee_conditions.append(Employee.employee_id == candidate_uuid)
            employee_conditions.append(Employee.person_id == candidate_uuid)

        if not employee_conditions:
            raise ServiceError(
                "Your login is not linked to an active employee record. "
                "Please contact HR/Admin before reporting an incident."
            )

        stmt = (
            sa_select(Employee.employee_id)
            .where(
                Employee.organization_id == coerce_uuid(organization_id),
                Employee.status == EmployeeStatus.ACTIVE,
                or_(*employee_conditions),
            )
            .limit(1)
        )
        resolved_employee_id = self.db.scalar(stmt)
        if not resolved_employee_id:
            raise ServiceError(
                "Your login is not linked to an active employee record. "
                "Please contact HR/Admin before reporting an incident."
            )
        return resolved_employee_id

    def _empty_list_context(self) -> dict[str, Any]:
        return {
            "total": 0,
            "page": 1,
            "total_pages": 1,
            "has_next": False,
            "has_prev": False,
        }

    @staticmethod
    def _vehicle_assignee_label(vehicle: Any) -> str:
        assigned_employee = getattr(vehicle, "assigned_employee", None)
        if assigned_employee:
            return (
                getattr(assigned_employee, "display_name", None)
                or getattr(assigned_employee, "full_name", None)
                or getattr(assigned_employee, "employee_code", None)
                or "Assigned Employee"
            )
        assigned_department_name = getattr(vehicle, "assigned_department_name", None)
        if assigned_department_name:
            return str(assigned_department_name)
        return "Not currently assigned"

    def _vehicle_report_header(
        self, organization_id: UUID, vehicle_id: UUID
    ) -> dict[str, Any]:
        org_id = coerce_uuid(organization_id)
        vid = coerce_uuid(vehicle_id)
        vehicle = VehicleService(self.db, org_id).get_or_raise(vid)
        return {
            "vehicle": vehicle,
            "vehicle_name": f"{getattr(vehicle, 'make', '')} {getattr(vehicle, 'model', '')}".strip(),
            "assigned_to": self._vehicle_assignee_label(vehicle),
        }

    @staticmethod
    def _report_date_conditions(
        date_column: Any,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        year: int | None = None,
        month: int | None = None,
    ) -> list[Any]:
        from sqlalchemy import func

        conditions: list[Any] = []
        if start_date:
            conditions.append(date_column >= start_date)
        if end_date:
            conditions.append(date_column <= end_date)
        if year:
            conditions.append(func.extract("year", date_column) == year)
        if month:
            conditions.append(func.extract("month", date_column) == month)
        return conditions

    @staticmethod
    def _month_options() -> list[dict[str, str]]:
        return [{"value": str(i), "label": month_name[i]} for i in range(1, 13)]

    @staticmethod
    def expense_claim_typeahead(
        db: Session,
        organization_id: str,
        query: str,
        limit: int = 8,
    ) -> dict[str, list[dict[str, str]]]:
        """Search expense claims for fleet linkage fields."""
        org_id = coerce_uuid(organization_id)
        search_term = f"%{query.strip()}%"
        stmt = (
            sa_select(ExpenseClaim)
            .where(
                ExpenseClaim.organization_id == org_id,
                ExpenseClaim.status != ExpenseClaimStatus.CANCELLED,
            )
            .where(
                or_(
                    ExpenseClaim.claim_number.ilike(search_term),
                    ExpenseClaim.purpose.ilike(search_term),
                )
            )
            .order_by(ExpenseClaim.claim_date.desc(), ExpenseClaim.claim_number.desc())
            .limit(limit)
        )
        claims = list(db.scalars(stmt).all())

        items: list[dict[str, str]] = []
        for claim in claims:
            purpose = (claim.purpose or "").strip()
            status = claim.status.value if claim.status else ""
            label = claim.claim_number
            if purpose:
                short_purpose = purpose if len(purpose) <= 60 else f"{purpose[:57]}..."
                label = f"{claim.claim_number} - {short_purpose}"
            if status:
                label = f"{label} ({status})"

            items.append(
                {
                    "ref": str(claim.claim_id),
                    "label": label,
                    "name": claim.claim_number,
                    "claim_number": claim.claim_number,
                }
            )

        return {"items": items}

    # ─────────────────────────────────────────────────────────────
    # Dashboard
    # ─────────────────────────────────────────────────────────────

    def dashboard_context(self, organization_id: UUID) -> dict[str, Any]:
        """Build context for fleet dashboard page."""
        if not self._fleet_tables_ready():
            return {
                "summary": {},
                "due_maintenance": [],
                "due_maintenance_count": 0,
                "expiring_documents": [],
                "expiring_documents_count": 0,
                "pending_reservations": [],
                "pending_reservations_count": 0,
                "active_reservations": [],
                "open_incidents": [],
                "open_incidents_count": 0,
            }
        org_id = coerce_uuid(organization_id)
        vehicle_service = VehicleService(self.db, org_id)
        maintenance_service = MaintenanceService(self.db, org_id)
        reservation_service = ReservationService(self.db, org_id)
        document_service = DocumentService(self.db, org_id)
        incident_service = IncidentService(self.db, org_id)

        # Get summary statistics
        summary = vehicle_service.get_fleet_summary()

        # Get top items for dashboard widgets (SQL LIMIT)
        due_maintenance = maintenance_service.get_due_maintenance(days_ahead=7, limit=5)
        expiring_docs = document_service.get_expiring_documents(days_before=30, limit=5)
        pending_reservations = reservation_service.get_pending_reservations(limit=5)
        active_reservations = reservation_service.get_active_reservations(limit=10)
        open_incidents = incident_service.get_open_incidents(limit=5)

        # Get full counts separately (lightweight count queries)
        all_due = maintenance_service.get_due_maintenance(days_ahead=7)
        all_expiring = document_service.get_expiring_documents(days_before=30)
        all_pending = reservation_service.get_pending_reservations()

        return {
            "summary": summary,
            "due_maintenance": due_maintenance,
            "due_maintenance_count": len(all_due),
            "expiring_documents": expiring_docs,
            "expiring_documents_count": len(all_expiring),
            "pending_reservations": pending_reservations,
            "pending_reservations_count": len(all_pending),
            "active_reservations": active_reservations,
            "open_incidents": open_incidents,
            "open_incidents_count": len(open_incidents),
        }

    # ─────────────────────────────────────────────────────────────
    # Reports
    # ─────────────────────────────────────────────────────────────

    def reports_index_context(self, organization_id: UUID) -> dict[str, Any]:
        """Context for Fleet → Reports landing page."""
        if not self._fleet_tables_ready():
            return {
                "tables_ready": False,
                "linked_expense_claims": 0,
                "linked_invoices": 0,
            }

        org_id = coerce_uuid(organization_id)
        inspector = inspect(self.db.get_bind())

        linked_claims = 0
        if inspector.has_table("expense_claim", schema="expense"):
            from app.models.expense.expense_claim import (
                ExpenseClaim,
                ExpenseClaimStatus,
            )
            from sqlalchemy import func

            linked_claims = (
                self.db.execute(
                    sa_select(func.count())
                    .select_from(ExpenseClaim)
                    .where(
                        ExpenseClaim.organization_id == org_id,
                        ExpenseClaim.vehicle_id.is_not(None),
                        ExpenseClaim.status == ExpenseClaimStatus.PAID,
                    )
                ).scalar_one()
                or 0
            )

        linked_invoices = 0
        if inspector.has_table("supplier_invoice", schema="ap"):
            from sqlalchemy import func

            linked_invoices = (
                self.db.execute(
                    sa_select(func.count())
                    .select_from(SupplierInvoice)
                    .where(
                        SupplierInvoice.organization_id == org_id,
                        SupplierInvoice.vehicle_id.is_not(None),
                        SupplierInvoice.status.notin_(
                            (SupplierInvoiceStatus.REJECTED, SupplierInvoiceStatus.VOID)
                        ),
                    )
                ).scalar_one()
                or 0
            )

        return {
            "tables_ready": True,
            "linked_expense_claims": int(linked_claims),
            "linked_invoices": int(linked_invoices),
        }

    def reports_expenses_context(
        self,
        organization_id: UUID,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict[str, Any]:
        """Context for Fleet → Reports → Expenses."""
        if not self._fleet_tables_ready():
            return {
                "tables_ready": False,
                "vehicle_rows": [],
                "total_amount": Decimal("0"),
                "filter_start_date": start_date.isoformat() if start_date else "",
                "filter_end_date": end_date.isoformat() if end_date else "",
            }

        org_id = coerce_uuid(organization_id)
        inspector = inspect(self.db.get_bind())

        vehicle_totals: dict[UUID, dict[str, Any]] = {}
        if inspector.has_table("expense_claim_item", schema="expense"):
            from app.models.expense.expense_claim import (
                ExpenseCategory,
                ExpenseClaim,
                ExpenseClaimItem,
                ExpenseClaimStatus,
            )
            from sqlalchemy import func

            rows = self.db.execute(
                sa_select(
                    ExpenseClaim.vehicle_id,
                    func.count(func.distinct(ExpenseClaim.claim_id)).label(
                        "claim_count"
                    ),
                    func.coalesce(func.sum(ExpenseClaimItem.claimed_amount), 0).label(
                        "total_amount"
                    ),
                )
                .select_from(ExpenseClaimItem)
                .join(ExpenseClaim, ExpenseClaim.claim_id == ExpenseClaimItem.claim_id)
                .join(
                    ExpenseCategory,
                    ExpenseCategory.category_id == ExpenseClaimItem.category_id,
                )
                .where(
                    ExpenseClaim.organization_id == org_id,
                    ExpenseClaim.vehicle_id.is_not(None),
                    ExpenseClaim.status == ExpenseClaimStatus.PAID,
                    ExpenseCategory.category_name.in_(
                        self.REPORT_EXPENSE_CATEGORY_NAMES
                    ),
                    *self._report_date_conditions(
                        ExpenseClaim.claim_date,
                        start_date=start_date,
                        end_date=end_date,
                    ),
                )
                .group_by(ExpenseClaim.vehicle_id)
            ).all()
            for vid, claim_count, total_amount in rows:
                if vid:
                    vehicle_totals[vid] = {
                        "claim_count": int(claim_count or 0),
                        "total_amount": total_amount or Decimal("0"),
                    }

        vehicles = (
            self.db.scalars(
                sa_select(Vehicle).where(
                    Vehicle.organization_id == org_id,
                    Vehicle.vehicle_id.in_(tuple(vehicle_totals)),
                    Vehicle.status != VehicleStatus.DISPOSED,
                )
            ).all()
            if vehicle_totals
            else []
        )
        vehicle_rows: list[dict[str, Any]] = []
        for v in vehicles:
            vid = getattr(v, "vehicle_id", None)
            if not vid:
                continue
            totals = vehicle_totals.get(vid, {})
            vehicle_rows.append(
                {
                    "vehicle_id": vid,
                    "registration_number": getattr(v, "registration_number", "") or "",
                    "vehicle_label": f"{getattr(v, 'make', '')} {getattr(v, 'model', '')}".strip(),
                    "claim_count": totals.get("claim_count", 0),
                    "total_amount": totals.get("total_amount", Decimal("0")),
                }
            )
        vehicle_rows.sort(key=lambda r: r["total_amount"] or Decimal("0"), reverse=True)

        return {
            "tables_ready": True,
            "vehicle_rows": vehicle_rows,
            "total_amount": sum(
                (row["total_amount"] for row in vehicle_rows), Decimal("0")
            ),
            "filter_start_date": start_date.isoformat() if start_date else "",
            "filter_end_date": end_date.isoformat() if end_date else "",
        }

    def reports_expense_vehicle_context(
        self,
        organization_id: UUID,
        vehicle_id: UUID,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        year: int | None = None,
        month: int | None = None,
        page: int = 1,
        limit: int | None = 25,
    ) -> dict[str, Any]:
        """Context for Fleet → Reports → Expenses for a single vehicle."""
        if not self._fleet_tables_ready():
            raise NotFoundError("Fleet module not initialized.")

        org_id = coerce_uuid(organization_id)
        vid = coerce_uuid(vehicle_id)
        inspector = inspect(self.db.get_bind())
        header_context = self._vehicle_report_header(org_id, vid)
        category_rows: list[dict[str, Any]] = []
        claim_rows: list[dict[str, Any]] = []
        claim_count = 0
        total_amount = Decimal("0")
        claim_filters = [
            ExpenseClaim.organization_id == org_id,
            ExpenseClaim.vehicle_id == vid,
            ExpenseClaim.status == ExpenseClaimStatus.PAID,
            *self._report_date_conditions(
                ExpenseClaim.claim_date,
                start_date=start_date,
                end_date=end_date,
                year=year,
                month=month,
            ),
        ]
        available_years: list[int] = []

        if inspector.has_table("expense_claim", schema="expense"):
            from app.models.expense.expense_claim import ExpenseCategory
            from app.models.expense.expense_claim import ExpenseClaimItem
            from sqlalchemy import func

            available_years = [
                int(year_value)
                for year_value in self.db.scalars(
                    sa_select(func.extract("year", ExpenseClaim.claim_date))
                    .select_from(ExpenseClaimItem)
                    .join(
                        ExpenseClaim,
                        ExpenseClaim.claim_id == ExpenseClaimItem.claim_id,
                    )
                    .join(
                        ExpenseCategory,
                        ExpenseCategory.category_id == ExpenseClaimItem.category_id,
                    )
                    .where(
                        *claim_filters,
                        ExpenseCategory.category_name.in_(
                            self.REPORT_EXPENSE_CATEGORY_NAMES
                        ),
                    )
                    .distinct()
                    .order_by(func.extract("year", ExpenseClaim.claim_date).desc())
                ).all()
                if year_value
            ]
            row = self.db.execute(
                sa_select(
                    func.count(func.distinct(ExpenseClaim.claim_id)).label(
                        "claim_count"
                    ),
                    func.coalesce(func.sum(ExpenseClaimItem.claimed_amount), 0).label(
                        "total_amount"
                    ),
                )
                .select_from(ExpenseClaimItem)
                .join(ExpenseClaim, ExpenseClaim.claim_id == ExpenseClaimItem.claim_id)
                .join(
                    ExpenseCategory,
                    ExpenseCategory.category_id == ExpenseClaimItem.category_id,
                )
                .where(
                    *claim_filters,
                    ExpenseCategory.category_name.in_(
                        self.REPORT_EXPENSE_CATEGORY_NAMES
                    ),
                )
            ).one()
            claim_count = int(row.claim_count or 0)
            total_amount = row.total_amount or Decimal("0")

        if inspector.has_table("expense_claim_item", schema="expense"):
            from app.models.expense.expense_claim import ExpenseCategory
            from app.models.expense.expense_claim import ExpenseClaimItem
            from sqlalchemy import func

            total_amount_expr = func.coalesce(
                func.sum(ExpenseClaimItem.claimed_amount), 0
            ).label("total_amount")
            category_rows = [
                {
                    "category_name": category_name,
                    "total_amount": total_amount or Decimal("0"),
                }
                for category_name, total_amount in self.db.execute(
                    sa_select(
                        ExpenseCategory.category_name,
                        total_amount_expr,
                    )
                    .select_from(ExpenseClaimItem)
                    .join(
                        ExpenseClaim,
                        ExpenseClaim.claim_id == ExpenseClaimItem.claim_id,
                    )
                    .join(
                        ExpenseCategory,
                        ExpenseCategory.category_id == ExpenseClaimItem.category_id,
                    )
                    .where(
                        *claim_filters,
                        ExpenseCategory.category_name.in_(
                            self.REPORT_EXPENSE_CATEGORY_NAMES
                        ),
                    )
                    .group_by(ExpenseCategory.category_name)
                    .order_by(total_amount_expr.desc())
                ).all()
            ]

            claim_pages = max(1, (claim_count + limit - 1) // limit) if limit else 1
            current_page = min(page, claim_pages) if limit else 1
            claim_stmt = (
                sa_select(
                    ExpenseClaim.claim_id,
                    ExpenseClaim.claim_number,
                    ExpenseClaim.claim_date,
                    ExpenseClaim.status,
                    func.coalesce(func.sum(ExpenseClaimItem.claimed_amount), 0),
                )
                .select_from(ExpenseClaimItem)
                .join(
                    ExpenseClaim,
                    ExpenseClaim.claim_id == ExpenseClaimItem.claim_id,
                )
                .join(
                    ExpenseCategory,
                    ExpenseCategory.category_id == ExpenseClaimItem.category_id,
                )
                .where(
                    *claim_filters,
                    ExpenseCategory.category_name.in_(
                        self.REPORT_EXPENSE_CATEGORY_NAMES
                    ),
                )
                .group_by(
                    ExpenseClaim.claim_id,
                    ExpenseClaim.claim_number,
                    ExpenseClaim.claim_date,
                    ExpenseClaim.status,
                )
                .order_by(
                    ExpenseClaim.claim_date.desc(),
                    ExpenseClaim.claim_number.desc(),
                    ExpenseClaim.claim_id.desc(),
                )
            )
            if limit:
                claim_stmt = claim_stmt.offset((current_page - 1) * limit).limit(limit)
            claim_rows = [
                {
                    "claim_id": claim_id,
                    "claim_number": claim_number,
                    "claim_date": claim_date,
                    "status": status.value if status else "",
                    "total_amount": claim_total or Decimal("0"),
                }
                for claim_id, claim_number, claim_date, status, claim_total in self.db.execute(
                    claim_stmt
                ).all()
            ]

        total_pages = max(1, (claim_count + limit - 1) // limit) if limit else 1
        return {
            "tables_ready": True,
            **header_context,
            "claim_count": claim_count,
            "total_amount": total_amount,
            "category_rows": category_rows,
            "claim_rows": claim_rows,
            "page": min(page, total_pages) if limit else 1,
            "limit": limit,
            "total_pages": total_pages,
            "filter_start_date": start_date.isoformat() if start_date else "",
            "filter_end_date": end_date.isoformat() if end_date else "",
            "filter_year": str(year) if year else "",
            "filter_month": str(month) if month else "",
            "year_options": available_years,
            "month_options": self._month_options(),
        }

    def reports_invoices_context(
        self,
        organization_id: UUID,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> dict[str, Any]:
        """Context for Fleet → Reports → Invoices."""
        if not self._fleet_tables_ready():
            return {
                "tables_ready": False,
                "vehicle_rows": [],
                "total_amount": Decimal("0"),
                "filter_start_date": start_date.isoformat() if start_date else "",
                "filter_end_date": end_date.isoformat() if end_date else "",
            }

        org_id = coerce_uuid(organization_id)
        inspector = inspect(self.db.get_bind())

        vehicle_totals: dict[UUID, dict[str, Any]] = {}
        if inspector.has_table("supplier_invoice", schema="ap"):
            from sqlalchemy import func

            rows = self.db.execute(
                sa_select(
                    SupplierInvoice.vehicle_id,
                    func.count(SupplierInvoice.invoice_id).label("invoice_count"),
                    func.coalesce(func.sum(SupplierInvoice.total_amount), 0).label(
                        "total_amount"
                    ),
                )
                .where(
                    SupplierInvoice.organization_id == org_id,
                    SupplierInvoice.vehicle_id.is_not(None),
                    SupplierInvoice.status.notin_(
                            (SupplierInvoiceStatus.REJECTED, SupplierInvoiceStatus.VOID)
                        ),
                    *self._report_date_conditions(
                        SupplierInvoice.invoice_date,
                        start_date=start_date,
                        end_date=end_date,
                    ),
                )
                .group_by(SupplierInvoice.vehicle_id)
            ).all()

            for vid, invoice_count, total_amount in rows:
                if vid:
                    vehicle_totals[vid] = {
                        "invoice_count": int(invoice_count or 0),
                        "total_amount": total_amount or Decimal("0"),
                    }

        vehicles = (
            self.db.scalars(
                sa_select(Vehicle).where(
                    Vehicle.organization_id == org_id,
                    Vehicle.vehicle_id.in_(tuple(vehicle_totals)),
                    Vehicle.status != VehicleStatus.DISPOSED,
                )
            ).all()
            if vehicle_totals
            else []
        )
        vehicle_rows: list[dict[str, Any]] = []
        for v in vehicles:
            vid = getattr(v, "vehicle_id", None)
            if not vid:
                continue
            totals = vehicle_totals.get(vid, {})
            vehicle_rows.append(
                {
                    "vehicle_id": vid,
                    "registration_number": getattr(v, "registration_number", "") or "",
                    "vehicle_label": f"{getattr(v, 'make', '')} {getattr(v, 'model', '')}".strip(),
                    "invoice_count": totals.get("invoice_count", 0),
                    "total_amount": totals.get("total_amount", Decimal("0")),
                }
            )
        vehicle_rows.sort(key=lambda r: r["total_amount"] or Decimal("0"), reverse=True)

        return {
            "tables_ready": True,
            "vehicle_rows": vehicle_rows,
            "total_amount": sum(
                (row["total_amount"] for row in vehicle_rows), Decimal("0")
            ),
            "filter_start_date": start_date.isoformat() if start_date else "",
            "filter_end_date": end_date.isoformat() if end_date else "",
        }

    def reports_invoice_vehicle_context(
        self,
        organization_id: UUID,
        vehicle_id: UUID,
        *,
        start_date: date | None = None,
        end_date: date | None = None,
        year: int | None = None,
        month: int | None = None,
        page: int = 1,
        limit: int | None = 25,
    ) -> dict[str, Any]:
        """Context for Fleet → Reports → Invoices for a single vehicle."""
        if not self._fleet_tables_ready():
            raise NotFoundError("Fleet module not initialized.")

        org_id = coerce_uuid(organization_id)
        vid = coerce_uuid(vehicle_id)
        inspector = inspect(self.db.get_bind())
        header_context = self._vehicle_report_header(org_id, vid)
        category_rows: list[dict[str, Any]] = []
        invoice_rows: list[dict[str, Any]] = []
        invoice_count = 0
        total_amount = Decimal("0")
        invoice_filters = [
            SupplierInvoice.organization_id == org_id,
            SupplierInvoice.vehicle_id == vid,
            SupplierInvoice.status.notin_(
                            (SupplierInvoiceStatus.REJECTED, SupplierInvoiceStatus.VOID)
                        ),
            *self._report_date_conditions(
                SupplierInvoice.invoice_date,
                start_date=start_date,
                end_date=end_date,
                year=year,
                month=month,
            ),
        ]
        available_years: list[int] = []

        if inspector.has_table("supplier_invoice", schema="ap"):
            from sqlalchemy import func

            available_years = [
                int(year_value)
                for year_value in self.db.scalars(
                    sa_select(func.extract("year", SupplierInvoice.invoice_date))
                    .where(
                        SupplierInvoice.organization_id == org_id,
                        SupplierInvoice.vehicle_id == vid,
                        SupplierInvoice.status.notin_(
                            (SupplierInvoiceStatus.REJECTED, SupplierInvoiceStatus.VOID)
                        ),
                    )
                    .distinct()
                    .order_by(func.extract("year", SupplierInvoice.invoice_date).desc())
                ).all()
                if year_value
            ]
            row = self.db.execute(
                sa_select(
                    func.count(SupplierInvoice.invoice_id).label("invoice_count"),
                    func.coalesce(func.sum(SupplierInvoice.total_amount), 0).label(
                        "total_amount"
                    ),
                ).where(*invoice_filters)
            ).one()
            invoice_count = int(row.invoice_count or 0)
            total_amount = row.total_amount or Decimal("0")

        if inspector.has_table(
            "supplier_invoice_line", schema="ap"
        ) and inspector.has_table("account", schema="gl"):
            from sqlalchemy import func

            amount_expr = (
                SupplierInvoiceLine.line_amount + SupplierInvoiceLine.tax_amount
            )
            category_name_expr = func.coalesce(
                (Account.account_code + " - " + Account.account_name),
                "Unassigned",
            ).label("category_name")
            total_amount_expr = func.coalesce(func.sum(amount_expr), 0).label(
                "total_amount"
            )

            category_rows = [
                {
                    "category_name": category_name,
                    "total_amount": total_amount or Decimal("0"),
                }
                for category_name, total_amount in self.db.execute(
                    sa_select(
                        category_name_expr,
                        total_amount_expr,
                    )
                    .select_from(SupplierInvoiceLine)
                    .join(
                        SupplierInvoice,
                        SupplierInvoice.invoice_id == SupplierInvoiceLine.invoice_id,
                    )
                    .join(
                        Account,
                        Account.account_id == SupplierInvoiceLine.expense_account_id,
                        isouter=True,
                    )
                    .where(
                        *invoice_filters,
                    )
                    .group_by(category_name_expr)
                    .order_by(total_amount_expr.desc())
                ).all()
            ]

        if inspector.has_table("supplier_invoice", schema="ap"):
            invoice_pages = max(1, (invoice_count + limit - 1) // limit) if limit else 1
            current_page = min(page, invoice_pages) if limit else 1
            invoice_stmt = (
                sa_select(SupplierInvoice)
                .where(*invoice_filters)
                .order_by(
                    SupplierInvoice.invoice_date.desc(),
                    SupplierInvoice.invoice_number.desc(),
                    SupplierInvoice.invoice_id.desc(),
                )
            )
            if limit:
                invoice_stmt = invoice_stmt.offset((current_page - 1) * limit).limit(
                    limit
                )
            invoice_rows = [
                {
                    "invoice_id": inv.invoice_id,
                    "invoice_number": inv.invoice_number,
                    "invoice_date": inv.invoice_date,
                    "status": inv.status.value if inv.status else "",
                    "total_amount": inv.total_amount or Decimal("0"),
                }
                for inv in self.db.scalars(invoice_stmt).all()
            ]

        total_pages = max(1, (invoice_count + limit - 1) // limit) if limit else 1
        return {
            "tables_ready": True,
            **header_context,
            "invoice_count": invoice_count,
            "total_amount": total_amount,
            "category_rows": category_rows,
            "invoice_rows": invoice_rows,
            "page": min(page, total_pages) if limit else 1,
            "limit": limit,
            "total_pages": total_pages,
            "filter_start_date": start_date.isoformat() if start_date else "",
            "filter_end_date": end_date.isoformat() if end_date else "",
            "filter_year": str(year) if year else "",
            "filter_month": str(month) if month else "",
            "year_options": available_years,
            "month_options": self._month_options(),
        }

    # ─────────────────────────────────────────────────────────────
    # Vehicles
    # ─────────────────────────────────────────────────────────────

    def vehicle_list_context(
        self,
        organization_id: UUID,
        *,
        status: str | None = None,
        vehicle_type: str | None = None,
        department_id: UUID | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Build context for vehicles list page."""
        if not self._fleet_tables_ready():
            context = self._empty_list_context()
            context.update(
                {
                    "vehicles": [],
                    "status_counts": {},
                    "statuses": list(VehicleStatus),
                    "vehicle_types": list(VehicleType),
                    "assignment_types": list(AssignmentType),
                    "current_status": status,
                    "current_type": vehicle_type,
                    "current_department_id": department_id,
                }
            )
            return context
        org_id = coerce_uuid(organization_id)
        service = VehicleService(self.db, org_id)

        # Parse filters
        status_filter = VehicleStatus(status) if status else None
        type_filter = VehicleType(vehicle_type) if vehicle_type else None

        # Get vehicles
        params = PaginationParams(offset=offset, limit=limit)
        result = service.list_vehicles(
            status=status_filter,
            vehicle_type=type_filter,
            params=params,
        )

        # Get status counts
        status_counts = service.count_by_status()

        active_filters = build_active_filters(
            params={"status": status, "vehicle_type": vehicle_type},
            labels={"status": "Status", "vehicle_type": "Vehicle Type"},
        )

        return {
            "vehicles": result.items,
            "total": result.total,
            "page": result.page,
            "total_pages": result.total_pages,
            "has_next": result.has_next,
            "has_prev": result.has_prev,
            "status_counts": status_counts,
            "statuses": list(VehicleStatus),
            "vehicle_types": list(VehicleType),
            "assignment_types": list(AssignmentType),
            "current_status": status,
            "current_type": vehicle_type,
            "current_department_id": department_id,
            "active_filters": active_filters,
        }

    def vehicle_form_context(
        self,
        organization_id: UUID,
        vehicle_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Build context for vehicle create/edit form."""
        if not self._fleet_tables_ready():
            return {
                "vehicle_types": list(VehicleType),
                "fuel_types": list(FuelType),
                "ownership_types": list(OwnershipType),
                "assignment_types": list(AssignmentType),
                "locations": [],
                "employees": [],
                "vehicle": None,
            }
        org_id = coerce_uuid(organization_id)
        context: dict[str, Any] = {
            "vehicle_types": list(VehicleType),
            "fuel_types": list(FuelType),
            "ownership_types": list(OwnershipType),
            "assignment_types": list(AssignmentType),
            "locations": self._get_locations(org_id),
            "employees": self._get_employees(org_id),
            "vehicle": None,
        }

        if vehicle_id:
            service = VehicleService(self.db, org_id)
            context["vehicle"] = service.get_or_raise(vehicle_id)

        return context

    def vehicle_detail_context(
        self,
        organization_id: UUID,
        vehicle_id: UUID,
        *,
        include_tracking: bool = False,
    ) -> dict[str, Any]:
        """Build context for vehicle detail page."""
        if not self._fleet_tables_ready():
            raise NotFoundError("Fleet module not initialized.")
        org_id = coerce_uuid(organization_id)
        vid = coerce_uuid(vehicle_id)

        vehicle_service = VehicleService(self.db, org_id)
        maintenance_service = MaintenanceService(self.db, org_id)
        document_service = DocumentService(self.db, org_id)
        fuel_service = FuelService(self.db, org_id)
        incident_service = IncidentService(self.db, org_id)
        reservation_service = ReservationService(self.db, org_id)
        assignment_service = AssignmentService(self.db, org_id)
        tracking_service = FleetTrackingService(self.db, org_id)

        vehicle = vehicle_service.get_or_raise(vid)

        # Get recent maintenance
        maintenance_result = maintenance_service.list_records(
            vehicle_id=vid,
            params=PaginationParams(limit=5),
        )
        from app.services.fleet.maintenance_finance import (
            expense_claim_ids_by_maintenance,
        )

        maintenance_expense_claim_ids = expense_claim_ids_by_maintenance(
            self.db, org_id, maintenance_result.items
        )

        # Get documents
        documents_result = document_service.list_documents(
            vehicle_id=vid,
            params=PaginationParams(limit=10),
        )

        # Get recent fuel logs
        fuel_result = fuel_service.list_logs(
            vehicle_id=vid,
            params=PaginationParams(limit=10),
        )

        # Get incidents
        incidents_result = incident_service.list_incidents(
            vehicle_id=vid,
            params=PaginationParams(limit=5),
        )

        # Get reservations
        reservations_result = reservation_service.list_reservations(
            vehicle_id=vid,
            params=PaginationParams(limit=5),
        )

        # Get assignment history
        assignments_result = assignment_service.list_assignments(
            vehicle_id=vid,
            params=PaginationParams(limit=5),
        )

        # Calculate fuel efficiency
        efficiency = fuel_service.calculate_efficiency(vid)
        tracker = tracking_service.get_active_tracker(vid) if include_tracking else None

        return {
            "vehicle": vehicle,
            "recent_activity": get_recent_activity_for_record(
                self.db,
                org_id,
                record=vehicle,
                limit=10,
            ),
            "maintenance_records": maintenance_result.items,
            "maintenance_expense_claim_ids": maintenance_expense_claim_ids,
            "documents": documents_result.items,
            "fuel_logs": fuel_result.items,
            "incidents": incidents_result.items,
            "reservations": reservations_result.items,
            "assignments": assignments_result.items,
            "fuel_efficiency": efficiency,
            "statuses": [s.value for s in VehicleStatus],
            "can_read_tracking": include_tracking,
            "tracker": tracker,
            "tracker_connection_status": "Not connected",
            "tracker_last_update": None,
        }

    # ─────────────────────────────────────────────────────────────
    # Maintenance
    # ─────────────────────────────────────────────────────────────

    def maintenance_list_context(
        self,
        organization_id: UUID,
        *,
        vehicle_id: UUID | None = None,
        status: str | None = None,
        maintenance_type: str | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Build context for maintenance list page."""
        if not self._fleet_tables_ready():
            context = self._empty_list_context()
            context.update(
                {
                    "maintenance_records": [],
                    "statuses": [s.value for s in MaintenanceStatus],
                    "maintenance_types": [t.value for t in MaintenanceType],
                    "vehicles": [],
                    "current_status": status,
                    "current_maintenance_type": maintenance_type,
                    "current_vehicle_id": vehicle_id,
                    "finance_handled_ids": set(),
                }
            )
            return context
        org_id = coerce_uuid(organization_id)
        service = MaintenanceService(self.db, org_id)
        vehicle_service = VehicleService(self.db, org_id)

        status_filter = MaintenanceStatus(status) if status else None
        type_filter = MaintenanceType(maintenance_type) if maintenance_type else None

        params = PaginationParams(offset=offset, limit=limit)
        result = service.list_records(
            vehicle_id=vehicle_id,
            status=status_filter,
            maintenance_type=type_filter,
            params=params,
        )
        from app.services.fleet.maintenance_finance import (
            finance_handled_maintenance_ids,
        )

        finance_handled_ids = finance_handled_maintenance_ids(
            self.db, org_id, result.items
        )
        vehicles_result = vehicle_service.list_vehicles(
            status=VehicleStatus.ACTIVE,
            params=PaginationParams(limit=200),
        )

        active_filters = build_active_filters(
            params={
                "status": status,
                "maintenance_type": maintenance_type,
                "vehicle_id": str(vehicle_id) if vehicle_id else None,
            }
        )
        return {
            "maintenance_records": result.items,
            "total": result.total,
            "page": result.page,
            "total_pages": result.total_pages,
            "has_next": result.has_next,
            "has_prev": result.has_prev,
            "statuses": [s.value for s in MaintenanceStatus],
            "maintenance_types": [t.value for t in MaintenanceType],
            "vehicles": vehicles_result.items,
            "current_status": status,
            "current_maintenance_type": maintenance_type,
            "current_vehicle_id": vehicle_id,
            "finance_handled_ids": finance_handled_ids,
            "active_filters": active_filters,
        }

    def maintenance_form_context(
        self,
        organization_id: UUID,
        *,
        vehicle_id: UUID | None = None,
        record_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Build context for maintenance create or edit form."""
        if not self._fleet_tables_ready():
            return {
                "vehicles": [],
                "maintenance_types": [t.value for t in MaintenanceType],
                "statuses": [s.value for s in MaintenanceStatus],
                "selected_vehicle_id": vehicle_id,
                "record": None,
                "is_edit": False,
                "form_action": "/fleet/maintenance/new",
                "maintenance_attachment_max_size": self._maintenance_attachment_max_size_label(),
            }
        org_id = coerce_uuid(organization_id)
        vehicle_service = VehicleService(self.db, org_id)
        record = None
        if record_id is not None:
            record = MaintenanceService(self.db, org_id).get_or_raise(record_id)
            if record.status != MaintenanceStatus.SCHEDULED:
                raise ValueError("Only scheduled maintenance can be edited.")
            from app.services.fleet.maintenance_finance import (
                finance_handled_maintenance_ids,
            )

            if record.maintenance_id in finance_handled_maintenance_ids(
                self.db, org_id, [record]
            ):
                raise ValueError(
                    "Maintenance with financial handling cannot be edited."
                )

        # Get active vehicles for dropdown
        vehicles_result = vehicle_service.list_vehicles(
            status=VehicleStatus.ACTIVE,
            params=PaginationParams(limit=200),
        )

        context: dict[str, Any] = {
            "vehicles": vehicles_result.items,
            "maintenance_types": [t.value for t in MaintenanceType],
            "statuses": [s.value for s in MaintenanceStatus],
            "selected_vehicle_id": record.vehicle_id if record else vehicle_id,
            "record": record,
            "is_edit": record is not None,
            "form_action": (
                f"/fleet/maintenance/{record.maintenance_id}/edit"
                if record
                else "/fleet/maintenance/new"
            ),
            "maintenance_attachments": (
                self._attachment_views(
                    org_id,
                    [record],
                    id_attr="maintenance_id",
                    entity_type=self.MAINTENANCE_ATTACHMENT_ENTITY_TYPE,
                ).get(str(record.maintenance_id), [])
                if record
                else []
            ),
            "maintenance_attachment_max_size": self._maintenance_attachment_max_size_label(),
        }

        return context

    def cancel_maintenance_response(
        self,
        auth: Any,
        record_id: UUID,
    ) -> Any:
        """Cancel open maintenance and return to the list."""
        from fastapi.responses import RedirectResponse

        org_id = coerce_uuid(auth.organization_id)
        user_id = getattr(auth, "user_id", None)
        person_id = getattr(auth, "person_id", None)
        service = MaintenanceService(self.db, org_id)
        try:
            record = service.get_for_update(record_id)
            if record.status not in {
                MaintenanceStatus.SCHEDULED,
                MaintenanceStatus.IN_PROGRESS,
            }:
                raise ValueError("Only open maintenance can be cancelled.")
            from app.services.fleet.maintenance_finance import (
                cancel_finance_handling,
            )

            cancel_finance_handling(self.db, org_id, record, user_id, person_id)
            service.cancel(record_id, reason="Cancelled from maintenance schedule")
            self.db.commit()
        except Exception as exc:
            self.db.rollback()
            logger.warning("Maintenance cancellation failed: %s", exc)
            return RedirectResponse(
                url=f"/fleet/maintenance?error={quote(str(exc)[:200])}",
                status_code=303,
            )
        return RedirectResponse(
            url="/fleet/maintenance?success=Maintenance%20cancelled.",
            status_code=303,
        )

    def start_maintenance_response(self, auth: Any, record_id: UUID) -> Any:
        """Start scheduled maintenance from the detail page."""
        from fastapi.responses import RedirectResponse

        service = MaintenanceService(self.db, coerce_uuid(auth.organization_id))
        try:
            service.get_for_update(record_id)
            service.start(record_id)
            self.db.commit()
            message = "Maintenance started."
            parameter = "success"
        except Exception as exc:
            self.db.rollback()
            logger.warning("Maintenance start failed: %s", exc)
            message = str(exc)[:200]
            parameter = "error"
        return RedirectResponse(
            url=f"/fleet/maintenance/{record_id}?{parameter}={quote(message)}",
            status_code=303,
        )

    async def complete_maintenance_response(
        self, request: "Request", auth: Any, record_id: UUID
    ) -> Any:
        """Record completed maintenance from the detail page."""
        from fastapi.responses import RedirectResponse

        form = getattr(request.state, "csrf_form", None)
        if form is None:
            form = await request.form()
        service = MaintenanceService(self.db, coerce_uuid(auth.organization_id))
        try:
            record = service.get_for_update(record_id)
            form_data = self._coerce_fleet_form_data(form)
            if record.estimated_cost is not None:
                form_data["actual_cost"] = record.estimated_cost
            data = MaintenanceComplete.model_validate(form_data)
            service.complete(record_id, data)
            self.db.commit()
            message = "Maintenance completed."
            parameter = "success"
        except Exception as exc:
            self.db.rollback()
            logger.warning("Maintenance completion failed: %s", exc)
            message = str(exc)[:200]
            parameter = "error"
        return RedirectResponse(
            url=f"/fleet/maintenance/{record_id}?{parameter}={quote(message)}",
            status_code=303,
        )

    @staticmethod
    def _maintenance_attachment_max_size_label() -> str:
        """Return the configured Fleet maintenance attachment upload size."""
        from app.services.file_upload import (
            format_file_size,
            get_fleet_maintenance_attachment_upload,
        )

        return format_file_size(
            get_fleet_maintenance_attachment_upload().config.max_size_bytes
        )

    def maintenance_detail_context(
        self,
        organization_id: UUID,
        record_id: UUID,
    ) -> dict[str, Any]:
        """Build context for maintenance detail page."""
        if not self._fleet_tables_ready():
            raise NotFoundError("Fleet module not initialized.")
        org_id = coerce_uuid(organization_id)
        service = MaintenanceService(self.db, org_id)
        record = service.get_or_raise(record_id)
        from app.services.fleet.maintenance_finance import (
            expense_claim_ids_by_maintenance,
        )

        expense_claim_id = expense_claim_ids_by_maintenance(
            self.db, org_id, [record]
        ).get(record.maintenance_id)
        maintenance_attachments = self._attachment_views(
            org_id,
            [record],
            id_attr="maintenance_id",
            entity_type=self.MAINTENANCE_ATTACHMENT_ENTITY_TYPE,
        ).get(str(record.maintenance_id), [])

        return {
            "record": record,
            "expense_claim_id": expense_claim_id,
            "maintenance_attachments": maintenance_attachments,
            "recent_activity": get_recent_activity_for_record(
                self.db,
                org_id,
                record=record,
                limit=10,
            ),
            "statuses": [s.value for s in MaintenanceStatus],
        }

    # ─────────────────────────────────────────────────────────────
    # Fuel Logs
    # ─────────────────────────────────────────────────────────────

    def fuel_list_context(
        self,
        organization_id: UUID,
        *,
        vehicle_id: UUID | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Build context for fuel logs page."""
        if not self._fleet_tables_ready():
            context = self._empty_list_context()
            context.update(
                {
                    "fuel_logs": [],
                    "logs": [],
                    "fuel_receipts": {},
                    "monthly_summary": [],
                    "fuel_types": [f.value for f in FuelType],
                    "current_vehicle_id": vehicle_id,
                }
            )
            return context
        org_id = coerce_uuid(organization_id)
        service = FuelService(self.db, org_id)

        params = PaginationParams(offset=offset, limit=limit)
        result = service.list_logs(
            vehicle_id=vehicle_id,
            params=params,
        )
        fuel_receipts = self._attachment_views(
            org_id,
            result.items,
            id_attr="fuel_log_id",
            entity_type=self.FUEL_LOG_ATTACHMENT_ENTITY_TYPE,
        )

        # Get monthly summary
        monthly_summary = service.get_monthly_summary(vehicle_id=vehicle_id)

        active_filters = build_active_filters(
            params={"vehicle_id": str(vehicle_id) if vehicle_id else None}
        )
        return {
            "fuel_logs": result.items,
            "logs": result.items,
            "fuel_receipts": fuel_receipts,
            "total": result.total,
            "page": result.page,
            "total_pages": result.total_pages,
            "has_next": result.has_next,
            "has_prev": result.has_prev,
            "monthly_summary": monthly_summary[:6],
            "fuel_types": [f.value for f in FuelType],
            "current_vehicle_id": vehicle_id,
            "active_filters": active_filters,
        }

    def _attachment_views(
        self,
        organization_id: UUID,
        records: list[Any],
        *,
        id_attr: str,
        entity_type: str,
    ) -> dict[str, list[dict[str, Any]]]:
        """Return attachment view data keyed by record ID."""
        record_ids = [getattr(record, id_attr, None) for record in records]
        record_ids = [record_id for record_id in record_ids if record_id]
        if not record_ids:
            return {}

        from app.models.finance.common.attachment import Attachment

        attachments = self.db.scalars(
            sa_select(Attachment).where(
                Attachment.organization_id == organization_id,
                Attachment.entity_type == entity_type,
                Attachment.entity_id.in_(record_ids),
            )
        ).all()

        grouped: dict[str, list[dict[str, Any]]] = {
            str(record_id): [] for record_id in record_ids
        }
        for attachment in attachments:
            grouped.setdefault(str(attachment.entity_id), []).append(
                {
                    "attachment_id": attachment.attachment_id,
                    "file_name": attachment.file_name,
                    "file_size": attachment.file_size,
                    "content_type": attachment.content_type,
                    "download_url": f"/files/attachments/{attachment.attachment_id}",
                }
            )
        return grouped

    def fuel_form_context(
        self,
        organization_id: UUID,
        *,
        vehicle_id: UUID | None = None,
        fuel_log_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Build context for fuel log create/edit form."""
        if not self._fleet_tables_ready():
            return {
                "vehicles": [],
                "fuel_types": [f.value for f in FuelType],
                "selected_vehicle_id": vehicle_id,
                "fuel_receipt_max_size": self._fuel_receipt_max_size_label(),
                "fuel_log": None,
                "fuel_receipts": [],
                "form_action": "/fleet/fuel/new",
                "is_edit": False,
            }
        org_id = coerce_uuid(organization_id)
        vehicle_service = VehicleService(self.db, org_id)
        fuel_log = None
        fuel_receipts: list[dict[str, Any]] = []
        if fuel_log_id is not None:
            fuel_log = FuelService(self.db, org_id).get_or_raise(fuel_log_id)
            vehicle_id = fuel_log.vehicle_id
            fuel_receipts = self._attachment_views(
                org_id,
                [fuel_log],
                id_attr="fuel_log_id",
                entity_type=self.FUEL_LOG_ATTACHMENT_ENTITY_TYPE,
            ).get(str(fuel_log.fuel_log_id), [])

        vehicles_result = vehicle_service.list_vehicles(
            status=VehicleStatus.ACTIVE,
            params=PaginationParams(limit=200),
        )
        vehicles = list(vehicles_result.items)
        if fuel_log and all(v.vehicle_id != fuel_log.vehicle_id for v in vehicles):
            vehicles.append(fuel_log.vehicle)

        return {
            "vehicles": vehicles,
            "fuel_types": [f.value for f in FuelType],
            "selected_vehicle_id": vehicle_id,
            "fuel_receipt_max_size": self._fuel_receipt_max_size_label(),
            "fuel_log": fuel_log,
            "fuel_receipts": fuel_receipts,
            "form_action": f"/fleet/fuel/{fuel_log_id}/edit"
            if fuel_log_id
            else "/fleet/fuel/new",
            "is_edit": fuel_log_id is not None,
        }

    @staticmethod
    def _fuel_receipt_max_size_label() -> str:
        """Return the configured Fleet fuel receipt upload size as display text."""
        from app.services.file_upload import (
            format_file_size,
            get_fleet_fuel_receipt_upload,
        )

        return format_file_size(get_fleet_fuel_receipt_upload().config.max_size_bytes)

    # ─────────────────────────────────────────────────────────────
    # Incidents
    # ─────────────────────────────────────────────────────────────

    def incident_list_context(
        self,
        organization_id: UUID,
        *,
        vehicle_id: UUID | None = None,
        status: str | None = None,
        severity: str | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Build context for incidents list page."""
        if not self._fleet_tables_ready():
            context = self._empty_list_context()
            context.update(
                {
                    "incidents": [],
                    "cost_summary": {},
                    "statuses": [s.value for s in IncidentStatus],
                    "incident_types": [t.value for t in IncidentType],
                    "severities": [s.value for s in IncidentSeverity],
                    "current_status": status,
                    "current_severity": severity,
                    "current_vehicle_id": vehicle_id,
                    "incident_attachments": {},
                }
            )
            return context
        org_id = coerce_uuid(organization_id)
        service = IncidentService(self.db, org_id)

        status_filter = IncidentStatus(status) if status else None
        severity_filter = IncidentSeverity(severity) if severity else None

        params = PaginationParams(offset=offset, limit=limit)
        result = service.list_incidents(
            vehicle_id=vehicle_id,
            status=status_filter,
            severity=severity_filter,
            params=params,
        )
        incident_attachments = self._attachment_views(
            org_id,
            result.items,
            id_attr="incident_id",
            entity_type=self.INCIDENT_ATTACHMENT_ENTITY_TYPE,
        )

        # Get cost summary
        cost_summary = service.get_cost_summary(vehicle_id=vehicle_id)

        active_filters = build_active_filters(
            params={
                "vehicle_id": str(vehicle_id) if vehicle_id else None,
                "status": status,
                "severity": severity,
            }
        )
        return {
            "incidents": result.items,
            "total": result.total,
            "page": result.page,
            "total_pages": result.total_pages,
            "has_next": result.has_next,
            "has_prev": result.has_prev,
            "cost_summary": cost_summary,
            "statuses": [s.value for s in IncidentStatus],
            "incident_types": [t.value for t in IncidentType],
            "severities": [s.value for s in IncidentSeverity],
            "current_status": status,
            "current_severity": severity,
            "current_vehicle_id": vehicle_id,
            "active_filters": active_filters,
            "incident_attachments": incident_attachments,
        }

    def incident_form_context(
        self,
        organization_id: UUID,
        *,
        vehicle_id: UUID | None = None,
        incident_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Build context for incident create/edit form."""
        if not self._fleet_tables_ready():
            return {
                "vehicles": [],
                "incident_types": [t.value for t in IncidentType],
                "severities": [s.value for s in IncidentSeverity],
                "statuses": [s.value for s in IncidentStatus],
                "selected_vehicle_id": vehicle_id,
                "incident_attachment_max_size": self._incident_attachment_max_size_label(),
                "incident": None,
                "incident_attachments": [],
                "form_action": "/fleet/incidents/new",
                "is_edit": False,
            }
        org_id = coerce_uuid(organization_id)
        vehicle_service = VehicleService(self.db, org_id)
        incident = None
        incident_attachments: list[dict[str, Any]] = []
        if incident_id is not None:
            incident = IncidentService(self.db, org_id).get_or_raise(incident_id)
            vehicle_id = incident.vehicle_id
            incident_attachments = self._attachment_views(
                org_id,
                [incident],
                id_attr="incident_id",
                entity_type=self.INCIDENT_ATTACHMENT_ENTITY_TYPE,
            ).get(str(incident.incident_id), [])

        vehicles_result = vehicle_service.list_vehicles(
            include_disposed=False,
            params=PaginationParams(limit=200),
        )
        vehicles = list(vehicles_result.items)
        if incident and all(v.vehicle_id != incident.vehicle_id for v in vehicles):
            vehicles.append(incident.vehicle)

        return {
            "vehicles": vehicles,
            "incident_types": [t.value for t in IncidentType],
            "severities": [s.value for s in IncidentSeverity],
            "statuses": [s.value for s in IncidentStatus],
            "selected_vehicle_id": vehicle_id,
            "incident_attachment_max_size": self._incident_attachment_max_size_label(),
            "incident": incident,
            "incident_attachments": incident_attachments,
            "form_action": f"/fleet/incidents/{incident_id}/edit"
            if incident_id
            else "/fleet/incidents/new",
            "is_edit": incident_id is not None,
        }

    @staticmethod
    def _incident_attachment_max_size_label() -> str:
        """Return the configured Fleet incident attachment upload size as display text."""
        from app.services.file_upload import (
            format_file_size,
            get_fleet_incident_attachment_upload,
        )

        return format_file_size(
            get_fleet_incident_attachment_upload().config.max_size_bytes
        )

    def incident_detail_context(
        self,
        organization_id: UUID,
        incident_id: UUID,
    ) -> dict[str, Any]:
        """Build context for incident detail page."""
        if not self._fleet_tables_ready():
            raise NotFoundError("Fleet module not initialized.")
        org_id = coerce_uuid(organization_id)
        service = IncidentService(self.db, org_id)
        incident = service.get_or_raise(incident_id)
        incident_attachments = self._attachment_views(
            org_id,
            [incident],
            id_attr="incident_id",
            entity_type=self.INCIDENT_ATTACHMENT_ENTITY_TYPE,
        ).get(str(incident.incident_id), [])

        return {
            "incident": incident,
            "incident_attachments": incident_attachments,
            "recent_activity": get_recent_activity_for_record(
                self.db,
                org_id,
                record=incident,
                limit=10,
            ),
            "statuses": [s.value for s in IncidentStatus],
        }

    # ─────────────────────────────────────────────────────────────
    # Reservations
    # ─────────────────────────────────────────────────────────────

    def reservation_list_context(
        self,
        organization_id: UUID,
        *,
        vehicle_id: UUID | None = None,
        status: str | None = None,
        offset: int = 0,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Build context for reservations list page."""
        if not self._fleet_tables_ready():
            context = self._empty_list_context()
            context.update(
                {
                    "reservations": [],
                    "pending_count": 0,
                    "pool_vehicles": [],
                    "statuses": [s.value for s in ReservationStatus],
                    "current_status": status,
                    "current_vehicle_id": vehicle_id,
                }
            )
            return context
        org_id = coerce_uuid(organization_id)
        service = ReservationService(self.db, org_id)
        vehicle_service = VehicleService(self.db, org_id)

        status_filter = ReservationStatus(status) if status else None

        params = PaginationParams(offset=offset, limit=limit)
        result = service.list_reservations(
            vehicle_id=vehicle_id,
            status=status_filter,
            params=params,
        )

        # Get pending count
        pending = service.get_pending_reservations()

        # Get pool vehicles for reference
        pool_vehicles = vehicle_service.list_vehicles(
            assignment_type=AssignmentType.POOL,
            status=VehicleStatus.ACTIVE,
            params=PaginationParams(limit=100),
        )

        active_filters = build_active_filters(
            params={
                "vehicle_id": str(vehicle_id) if vehicle_id else None,
                "status": status,
            }
        )
        return {
            "reservations": result.items,
            "total": result.total,
            "page": result.page,
            "total_pages": result.total_pages,
            "has_next": result.has_next,
            "has_prev": result.has_prev,
            "pending_count": len(pending),
            "pool_vehicles": pool_vehicles.items,
            "statuses": [s.value for s in ReservationStatus],
            "current_status": status,
            "current_vehicle_id": vehicle_id,
            "active_filters": active_filters,
        }

    def reservation_form_context(
        self,
        organization_id: UUID,
    ) -> dict[str, Any]:
        """Build context for reservation create form."""
        if not self._fleet_tables_ready():
            return {"pool_vehicles": []}
        org_id = coerce_uuid(organization_id)
        vehicle_service = VehicleService(self.db, org_id)

        # Get available pool vehicles
        pool_vehicles = vehicle_service.list_vehicles(
            assignment_type=AssignmentType.POOL,
            status=VehicleStatus.ACTIVE,
            params=PaginationParams(limit=100),
        )

        return {
            "pool_vehicles": pool_vehicles.items,
        }

    def reservation_detail_context(
        self,
        organization_id: UUID,
        reservation_id: UUID,
    ) -> dict[str, Any]:
        """Build context for reservation detail page."""
        if not self._fleet_tables_ready():
            raise NotFoundError("Fleet module not initialized.")
        org_id = coerce_uuid(organization_id)
        service = ReservationService(self.db, org_id)
        reservation = service.get_or_raise(reservation_id)

        return {
            "reservation": reservation,
            "recent_activity": get_recent_activity_for_record(
                self.db,
                org_id,
                record=reservation,
                limit=10,
            ),
            "statuses": [s.value for s in ReservationStatus],
        }

    # ─────────────────────────────────────────────────────────────
    # Documents
    # ─────────────────────────────────────────────────────────────

    def document_list_context(
        self,
        organization_id: UUID,
        *,
        vehicle_id: UUID | None = None,
        document_type: str | None = None,
        expired_only: bool = False,
        expiring_soon: bool = False,
        offset: int = 0,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Build context for documents list page."""
        if not self._fleet_tables_ready():
            context = self._empty_list_context()
            context.update(
                {
                    "documents": [],
                    "expiring_count": 0,
                    "expired_count": 0,
                    "document_types": [t.value for t in DocumentType],
                    "current_type": document_type,
                    "current_vehicle_id": vehicle_id,
                }
            )
            return context
        org_id = coerce_uuid(organization_id)
        service = DocumentService(self.db, org_id)
        vehicle_service = VehicleService(self.db, org_id)

        type_filter = DocumentType(document_type) if document_type else None

        params = PaginationParams(offset=offset, limit=limit)
        result = service.list_documents(
            vehicle_id=vehicle_id,
            document_type=type_filter,
            expired_only=expired_only,
            expiring_soon=expiring_soon,
            params=params,
        )

        # Get expiring and expired counts
        expiring = service.get_expiring_documents(days_before=30)
        expired = service.get_expired_documents()
        vehicles_result = vehicle_service.list_vehicles(
            include_disposed=False,
            params=PaginationParams(limit=200),
        )

        active_filters = build_active_filters(
            params={
                "vehicle_id": str(vehicle_id) if vehicle_id else None,
                "document_type": document_type,
            }
        )
        return {
            "documents": result.items,
            "total": result.total,
            "page": result.page,
            "total_pages": result.total_pages,
            "has_next": result.has_next,
            "has_prev": result.has_prev,
            "expiring_count": len(expiring),
            "expired_count": len(expired),
            "vehicles": vehicles_result.items,
            "document_types": [t.value for t in DocumentType],
            "current_type": document_type,
            "current_vehicle_id": vehicle_id,
            "active_filters": active_filters,
        }

    def document_form_context(
        self,
        organization_id: UUID,
        *,
        vehicle_id: UUID | None = None,
        document_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Build context for document create/edit form."""
        if not self._fleet_tables_ready():
            return {
                "vehicles": [],
                "document_types": [t.value for t in DocumentType],
                "document": None,
                "selected_vehicle_id": vehicle_id,
                "form_action": "/fleet/documents/new",
                "is_edit": False,
            }
        org_id = coerce_uuid(organization_id)
        vehicle_service = VehicleService(self.db, org_id)
        document = None
        if document_id is not None:
            document = DocumentService(self.db, org_id).get_or_raise(document_id)
            vehicle_id = document.vehicle_id

        vehicles_result = vehicle_service.list_vehicles(
            include_disposed=False,
            params=PaginationParams(limit=200),
        )
        vehicles = list(vehicles_result.items)
        if document and all(v.vehicle_id != document.vehicle_id for v in vehicles):
            vehicles.append(document.vehicle)

        return {
            "vehicles": vehicles,
            "document_types": [t.value for t in DocumentType],
            "document": document,
            "selected_vehicle_id": vehicle_id,
            "form_action": f"/fleet/documents/{document_id}/edit"
            if document_id
            else "/fleet/documents/new",
            "is_edit": document_id is not None,
        }

    def document_detail_context(
        self,
        organization_id: UUID,
        document_id: UUID,
    ) -> dict[str, Any]:
        """Build context for document detail page."""
        if not self._fleet_tables_ready():
            raise NotFoundError("Fleet module not initialized.")
        org_id = coerce_uuid(organization_id)
        service = DocumentService(self.db, org_id)
        doc = service.get_or_raise(document_id)

        return {
            "document": doc,
            "recent_activity": get_recent_activity_for_record(
                self.db,
                org_id,
                record=doc,
                limit=10,
            ),
            "document_types": [t.value for t in DocumentType],
        }

    # ─── POST form handlers ──────────────────────────────────────────────

    async def create_vehicle_response(
        self,
        request: "Request",
        organization_id: Any,
        user_id: Any,
        db: Session,
    ) -> "RedirectResponse":
        """Handle POST to create a new vehicle from form data."""
        from fastapi.responses import RedirectResponse

        from app.schemas.fleet.vehicle import VehicleCreate
        from app.services.fleet.vehicle_service import VehicleService

        form = await request.form()
        org_id = coerce_uuid(organization_id)
        try:
            reg_number = str(form.get("registration_number", ""))
            # Auto-generate vehicle_code from registration number
            vehicle_code = f"VEH-{reg_number.replace(' ', '').replace('-', '').upper()}"

            data = VehicleCreate(
                vehicle_code=vehicle_code,
                registration_number=reg_number,
                make=str(form.get("make", "")),
                model=str(form.get("model", "")),
                year=int(str(form.get("year", "2024"))),
                vehicle_type=VehicleType(str(form.get("vehicle_type", "sedan"))),
                fuel_type=FuelType(str(form.get("fuel_type", "petrol"))),
                ownership_type=OwnershipType(str(form.get("ownership_type", "owned"))),
                color=str(form.get("color", "")) or None,
                vin=str(form.get("vin_number", "")) or None,
                engine_number=str(form.get("engine_number", "")) or None,
                seating_capacity=int(str(form.get("seating_capacity", "5") or "5")),
                current_odometer=int(str(form.get("current_odometer_km", "0") or "0")),
                license_expiry_date=date.fromisoformat(str(form["license_expiry_date"]))
                if form.get("license_expiry_date")
                else None,
                purchase_date=date.fromisoformat(str(form["acquisition_date"]))
                if form.get("acquisition_date")
                else None,
                purchase_price=Decimal(str(form["purchase_price"]))
                if form.get("purchase_price")
                else None,
                location_id=UUID(str(form["location_id"]))
                if form.get("location_id")
                else None,
                vendor_id=UUID(str(form["supplier_id"]))
                if form.get("supplier_id")
                else None,
                assigned_employee_id=UUID(str(form["assigned_employee_id"]))
                if form.get("assigned_employee_id")
                else None,
                assignment_type=AssignmentType.POOL
                if "is_pool_vehicle" in form
                else AssignmentType.PERSONAL,
                notes=str(form.get("notes", "")) or None,
            )
            svc = VehicleService(db, org_id)
            vehicle = svc.create(data)
            db.commit()
            return RedirectResponse(
                url=f"/fleet/vehicles/{vehicle.vehicle_id}",
                status_code=303,
            )
        except (ServiceError, ValueError, PydanticValidationError) as exc:
            db.rollback()
            logger.warning("Vehicle creation failed: %s", exc)
            message = getattr(exc, "detail", str(exc))
            return RedirectResponse(
                url=f"/fleet/vehicles/new?error={quote(str(message))}",
                status_code=303,
            )
        except SQLAlchemyError:
            db.rollback()
            logger.exception("Vehicle creation failed due to database error")
            return RedirectResponse(
                url="/fleet/vehicles/new?error=Unable%20to%20save%20vehicle."
                "%20Please%20check%20the%20details%20and%20try%20again.",
                status_code=303,
            )

    async def update_vehicle_response(
        self,
        request: "Request",
        organization_id: Any,
        vehicle_id: Any,
        db: Session,
    ) -> "RedirectResponse":
        """Handle POST to update an existing vehicle from form data."""
        from fastapi.responses import RedirectResponse

        from app.schemas.fleet.vehicle import VehicleUpdate
        from app.services.fleet.vehicle_service import VehicleService

        form = await request.form()
        org_id = coerce_uuid(organization_id)
        vid = coerce_uuid(vehicle_id)
        try:
            vtype_raw = str(form.get("vehicle_type", "")) or None
            ftype_raw = str(form.get("fuel_type", "")) or None
            otype_raw = str(form.get("ownership_type", "")) or None
            update_payload: dict[str, Any] = {
                "registration_number": str(form.get("registration_number", "")) or None,
                "make": str(form.get("make", "")) or None,
                "model": str(form.get("model", "")) or None,
                "year": int(str(form["year"])) if form.get("year") else None,
                "vehicle_type": VehicleType(vtype_raw) if vtype_raw else None,
                "fuel_type": FuelType(ftype_raw) if ftype_raw else None,
                "color": str(form.get("color", "")) or None,
                "vin": str(form.get("vin_number", "")) or None,
                "engine_number": str(form.get("engine_number", "")) or None,
                "seating_capacity": int(str(form.get("seating_capacity", "") or "0"))
                or None,
                "ownership_type": OwnershipType(otype_raw) if otype_raw else None,
                "purchase_date": date.fromisoformat(str(form["acquisition_date"]))
                if form.get("acquisition_date")
                else None,
                "license_expiry_date": date.fromisoformat(
                    str(form["license_expiry_date"])
                )
                if form.get("license_expiry_date")
                else None,
                "location_id": UUID(str(form["location_id"]))
                if form.get("location_id")
                else None,
                "assigned_employee_id": UUID(str(form["assigned_employee_id"]))
                if form.get("assigned_employee_id")
                else None,
                "current_odometer": int(str(form["current_odometer_km"]))
                if form.get("current_odometer_km")
                else None,
                "assignment_type": AssignmentType.POOL
                if "is_pool_vehicle" in form
                else AssignmentType.PERSONAL,
                "notes": str(form.get("notes", "")) or None,
            }
            if "purchase_price" in form:
                update_payload["purchase_price"] = (
                    Decimal(str(form["purchase_price"]))
                    if form.get("purchase_price")
                    else None
                )
            if "supplier_id" in form:
                update_payload["vendor_id"] = (
                    UUID(str(form["supplier_id"])) if form.get("supplier_id") else None
                )

            data = VehicleUpdate(**update_payload)
            svc = VehicleService(db, org_id)
            svc.update(vid, data)
            db.commit()
            success = quote("Vehicle saved.")
            return RedirectResponse(
                url=f"/fleet/vehicles/{vehicle_id}/edit?success={success}",
                status_code=303,
            )
        except (ValueError, RuntimeError) as exc:
            logger.warning("Vehicle update failed: %s", exc)
            return RedirectResponse(
                url=f"/fleet/vehicles/{vehicle_id}/edit?error={exc}",
                status_code=303,
            )

    @staticmethod
    def _coerce_fleet_form_data(form: Any) -> dict[str, Any]:
        """Convert fleet form values into schema-friendly Python values."""
        from datetime import date, datetime
        from decimal import Decimal, InvalidOperation

        from starlette.datastructures import UploadFile as StarletteUploadFile

        data: dict[str, Any] = {}
        for key, val in dict(form).items():
            if key.startswith("csrf") or key == "_method":
                continue
            if key in ("expense_claim_name",):
                continue
            if isinstance(val, StarletteUploadFile):
                continue
            str_val = str(val).strip() if val else ""
            if not str_val:
                data[key] = None
                continue
            if key.endswith("_id"):
                try:
                    data[key] = UUID(str_val)
                except ValueError:
                    data[key] = str_val
            elif key.endswith("_date") or key in (
                "scheduled_date",
                "issue_date",
                "expiry_date",
                "incident_date",
                "log_date",
            ):
                try:
                    data[key] = date.fromisoformat(str_val)
                except ValueError:
                    data[key] = str_val
            elif key.endswith("_datetime"):
                try:
                    data[key] = datetime.fromisoformat(str_val)
                except ValueError:
                    data[key] = str_val
            elif key in (
                "estimated_repair_cost",
                "estimated_cost",
                "price_per_liter",
                "total_cost",
                "quantity_liters",
                "odometer_reading",
                "odometer_at_service",
                "estimated_distance_km",
                "coverage_amount",
                "premium_amount",
                "reminder_days_before",
            ):
                try:
                    data[key] = Decimal(str_val)
                except (ValueError, InvalidOperation):
                    data[key] = str_val
            elif key in ("third_party_involved", "is_full_tank"):
                data[key] = str_val.lower() in ("true", "1", "on", "yes")
            else:
                data[key] = str_val
        return data

    async def create_entity_response(
        self,
        request: "Request",
        auth: Any,
        db: Session,
        entity_type: str,
    ) -> Any:
        """Generic handler for fleet entity form creation.

        Parses form data, calls the appropriate service, and redirects.
        """
        from fastapi import HTTPException
        from fastapi.responses import RedirectResponse
        from starlette.datastructures import UploadFile as StarletteUploadFile

        form = await request.form()
        org_id = auth.organization_id
        if org_id is None:
            raise HTTPException(status_code=401, detail="Authentication required")

        user_id = getattr(auth, "user_id", None) or getattr(auth, "person_id", None)
        data = self._coerce_fleet_form_data(form)

        # Map entity type to service + schema + list URL
        from app.schemas.fleet.document import DocumentCreate
        from app.schemas.fleet.fuel import FuelLogCreate
        from app.schemas.fleet.incident import IncidentCreate
        from app.schemas.fleet.maintenance import MaintenanceCreate
        from app.schemas.fleet.reservation import ReservationCreate

        entity_map: dict[str, dict[str, Any]] = {
            "incident": {
                "service_cls": IncidentService,
                "schema_cls": IncidentCreate,
                "list_url": "/fleet/incidents",
                "form_url": "/fleet/incidents/new",
                "extra_fields": {},
            },
            "reservation": {
                "service_cls": ReservationService,
                "schema_cls": ReservationCreate,
                "list_url": "/fleet/reservations",
                "form_url": "/fleet/reservations/new",
                "extra_fields": {"employee_id": user_id},
            },
            "document": {
                "service_cls": DocumentService,
                "schema_cls": DocumentCreate,
                "list_url": "/fleet/documents",
                "form_url": "/fleet/documents/new",
                "extra_fields": {},
            },
            "fuel": {
                "service_cls": FuelService,
                "schema_cls": FuelLogCreate,
                "list_url": "/fleet/fuel",
                "form_url": "/fleet/fuel/new",
                "extra_fields": {"employee_id": user_id},
            },
            "maintenance": {
                "service_cls": MaintenanceService,
                "schema_cls": MaintenanceCreate,
                "list_url": "/fleet/maintenance",
                "form_url": "/fleet/maintenance/new",
                "extra_fields": {},
            },
        }

        cfg = entity_map.get(entity_type)
        if not cfg:
            raise HTTPException(
                status_code=400, detail=f"Unknown entity type: {entity_type}"
            )

        submission_id = None
        try:
            if (
                entity_type == "maintenance"
                and form.get("create_draft_invoice") == "1"
                and form.get("submit_reimbursement") == "1"
            ):
                raise ValueError("Choose only one financial handling option.")
            if entity_type == "maintenance" and form.get("maintenance_submission_id"):
                submission_id = UUID(str(form["maintenance_submission_id"]))
                if MaintenanceService(db, org_id).has_submission(submission_id):
                    return RedirectResponse(url=cfg["list_url"], status_code=303)
            if (
                entity_type == "maintenance"
                and submission_id is None
                and (
                    form.get("create_draft_invoice") == "1"
                    or form.get("submit_reimbursement") == "1"
                )
            ):
                raise ValueError(
                    "Reload the maintenance form before creating financial records."
                )
            if entity_type == "incident":
                data["reported_by_id"] = self._resolve_active_employee_id_for_auth(
                    org_id, auth
                )

            # Add inferred fields
            data.update(cfg["extra_fields"])

            schema = cfg["schema_cls"](**data)
            service = cfg["service_cls"](db, org_id)
            record = (
                service.create(schema, maintenance_id=submission_id)
                if submission_id is not None
                else service.create(schema)
            )
            if entity_type == "maintenance":
                from app.services.fleet.maintenance_finance import create_draft_invoice

                create_draft_invoice(db, org_id, record, form, auth, user_id)

            if entity_type == "fuel":
                uploads = [
                    upload
                    for upload in form.getlist("receipt_files")
                    if isinstance(upload, StarletteUploadFile) and upload.filename
                ]
                for upload in uploads:
                    await self._save_fuel_receipt_attachment(
                        db=db,
                        organization_id=org_id,
                        fuel_log_id=record.fuel_log_id,
                        upload=upload,
                        uploaded_by=user_id,
                    )
            elif entity_type == "incident":
                uploads = [
                    upload
                    for upload in form.getlist("incident_files")
                    if isinstance(upload, StarletteUploadFile) and upload.filename
                ]
                for upload in uploads:
                    await self._save_incident_attachment(
                        db=db,
                        organization_id=org_id,
                        incident_id=record.incident_id,
                        upload=upload,
                        uploaded_by=user_id,
                    )
            elif entity_type == "maintenance":
                uploads = [
                    upload
                    for upload in form.getlist("maintenance_files")
                    if isinstance(upload, StarletteUploadFile) and upload.filename
                ]
                for upload in uploads:
                    await self._save_maintenance_attachment(
                        db=db,
                        organization_id=org_id,
                        maintenance_id=record.maintenance_id,
                        upload=upload,
                        uploaded_by=user_id,
                    )
                if form.get("submit_reimbursement") == "1":
                    from app.services.fleet.maintenance_finance import (
                        submit_reimbursement,
                    )

                    if not auth.has_permission("expense:claims:submit"):
                        raise ValueError(
                            "You do not have permission to submit expense claims."
                        )
                    employee_id = self._resolve_active_employee_id_for_auth(
                        org_id, auth
                    )
                    await submit_reimbursement(
                        db, org_id, record, form, employee_id, user_id, uploads
                    )
            elif entity_type == "document":
                document_upload = form.get("document_file")
                if (
                    isinstance(document_upload, StarletteUploadFile)
                    and document_upload.filename
                ):
                    await self._save_document_file(
                        organization_id=org_id,
                        document=record,
                        upload=document_upload,
                    )
            db.commit()
            logger.info("Created fleet %s for org %s", entity_type, org_id)
        except IntegrityError as exc:
            logger.warning(
                "Fleet %s creation failed due to integrity error", entity_type
            )
            logger.debug("Fleet %s integrity error detail: %s", entity_type, exc)
            db.rollback()
            if submission_id is not None and MaintenanceService(
                db, org_id
            ).has_submission(submission_id):
                return RedirectResponse(url=cfg["list_url"], status_code=303)
            message = (
                "Unable to save this record because one of the selected related "
                "records is no longer available. Please refresh the form and try again."
            )
            return RedirectResponse(
                url=f"{cfg['form_url']}?error={quote(message)}",
                status_code=303,
            )
        except Exception as e:
            logger.warning("Fleet %s creation failed: %s", entity_type, e)
            db.rollback()
            return RedirectResponse(
                url=f"{cfg['form_url']}?error={quote(str(e)[:200])}",
                status_code=303,
            )

        return RedirectResponse(
            url=cfg["list_url"],
            status_code=303,
        )

    async def update_entity_response(
        self,
        request: "Request",
        auth: Any,
        db: Session,
        entity_type: str,
        entity_id: UUID,
    ) -> Any:
        """Handle fleet entity edit form submissions."""
        from fastapi import HTTPException
        from fastapi.responses import RedirectResponse
        from starlette.datastructures import UploadFile as StarletteUploadFile

        form = await request.form()
        org_id = auth.organization_id
        if org_id is None:
            raise HTTPException(status_code=401, detail="Authentication required")

        user_id = getattr(auth, "user_id", None) or getattr(auth, "person_id", None)
        data = self._coerce_fleet_form_data(form)

        from app.schemas.fleet.fuel import FuelLogUpdate
        from app.schemas.fleet.incident import IncidentUpdate
        from app.schemas.fleet.maintenance import MaintenanceUpdate

        entity_map: dict[str, dict[str, Any]] = {
            "fuel": {
                "service_cls": FuelService,
                "schema_cls": FuelLogUpdate,
                "edit_url": f"/fleet/fuel/{entity_id}/edit",
                "redirect_url": "/fleet/fuel",
                "upload_field": "receipt_files",
                "save_attachment": self._save_fuel_receipt_attachment,
                "attachment_id_kw": "fuel_log_id",
            },
            "incident": {
                "service_cls": IncidentService,
                "schema_cls": IncidentUpdate,
                "edit_url": f"/fleet/incidents/{entity_id}/edit",
                "redirect_url": f"/fleet/incidents/{entity_id}",
                "upload_field": "incident_files",
                "save_attachment": self._save_incident_attachment,
                "attachment_id_kw": "incident_id",
            },
            "maintenance": {
                "service_cls": MaintenanceService,
                "schema_cls": MaintenanceUpdate,
                "edit_url": f"/fleet/maintenance/{entity_id}/edit",
                "redirect_url": "/fleet/maintenance",
                "upload_field": "maintenance_files",
                "save_attachment": self._save_maintenance_attachment,
                "attachment_id_kw": "maintenance_id",
            },
        }
        cfg = entity_map.get(entity_type)
        if not cfg:
            raise HTTPException(
                status_code=400, detail=f"Unknown entity type: {entity_type}"
            )

        try:
            if (
                entity_type == "maintenance"
                and form.get("create_draft_invoice") == "1"
                and form.get("submit_reimbursement") == "1"
            ):
                raise ValueError("Choose only one financial handling option.")
            service = cfg["service_cls"](db, org_id)
            if entity_type == "maintenance":
                record = service.get_for_update(entity_id)
                if record.status != MaintenanceStatus.SCHEDULED:
                    raise ValueError("Only scheduled maintenance can be edited.")
                from app.services.fleet.maintenance_finance import (
                    finance_handled_maintenance_ids,
                )

                if record.maintenance_id in finance_handled_maintenance_ids(
                    db, org_id, [record]
                ):
                    raise ValueError(
                        "Maintenance with financial handling cannot be edited."
                    )
            schema = cfg["schema_cls"](**data)
            record = service.update(entity_id, schema)
            if entity_type == "maintenance":
                from app.services.fleet.maintenance_finance import create_draft_invoice

                create_draft_invoice(db, org_id, record, form, auth, user_id)
            uploads = [
                upload
                for upload in form.getlist(cfg["upload_field"])
                if isinstance(upload, StarletteUploadFile) and upload.filename
            ]
            for upload in uploads:
                await cfg["save_attachment"](
                    db=db,
                    organization_id=org_id,
                    **{cfg["attachment_id_kw"]: entity_id},
                    upload=upload,
                    uploaded_by=user_id,
                )
            if entity_type == "maintenance" and form.get("submit_reimbursement") == "1":
                from app.services.fleet.maintenance_finance import (
                    submit_reimbursement,
                )

                if not auth.has_permission("expense:claims:submit"):
                    raise ValueError(
                        "You do not have permission to submit expense claims."
                    )
                employee_id = self._resolve_active_employee_id_for_auth(org_id, auth)
                await submit_reimbursement(
                    db, org_id, record, form, employee_id, user_id, uploads
                )
            db.commit()
            logger.info(
                "Updated fleet %s %s for org %s", entity_type, entity_id, org_id
            )
        except Exception as exc:
            logger.warning("Fleet %s update failed: %s", entity_type, exc)
            db.rollback()
            return RedirectResponse(
                url=f"{cfg['edit_url']}?error={str(exc)[:200]}",
                status_code=303,
            )

        return RedirectResponse(url=cfg["redirect_url"], status_code=303)

    async def update_document_response(
        self,
        request: "Request",
        auth: Any,
        db: Session,
        document_id: UUID,
    ) -> Any:
        """Handle fleet document edit form submissions."""
        from datetime import date
        from decimal import Decimal, InvalidOperation

        from fastapi import HTTPException
        from fastapi.responses import RedirectResponse
        from starlette.datastructures import UploadFile as StarletteUploadFile

        from app.schemas.fleet.document import DocumentUpdate

        form = await request.form()
        org_id = auth.organization_id
        if org_id is None:
            raise HTTPException(status_code=401, detail="Authentication required")

        data: dict[str, Any] = {}
        for key in (
            "document_type",
            "document_number",
            "description",
            "issue_date",
            "expiry_date",
            "provider_name",
            "policy_number",
            "coverage_amount",
            "premium_amount",
            "reminder_days_before",
            "notes",
        ):
            raw_value = form.get(key)
            str_value = str(raw_value).strip() if raw_value is not None else ""
            if not str_value:
                data[key] = None
                continue
            if key in ("issue_date", "expiry_date"):
                try:
                    data[key] = date.fromisoformat(str_value)
                except ValueError:
                    data[key] = str_value
            elif key in ("coverage_amount", "premium_amount"):
                try:
                    data[key] = Decimal(str_value)
                except (ValueError, InvalidOperation):
                    data[key] = str_value
            elif key == "reminder_days_before":
                try:
                    data[key] = int(str_value)
                except ValueError:
                    data[key] = str_value
            else:
                data[key] = str_value

        try:
            service = DocumentService(db, coerce_uuid(org_id))
            document = service.update(document_id, DocumentUpdate(**data))
            upload = form.get("document_file")
            if isinstance(upload, StarletteUploadFile) and upload.filename:
                await self._save_document_file(
                    organization_id=coerce_uuid(org_id),
                    document=document,
                    upload=upload,
                )
            db.commit()
            logger.info("Updated fleet document %s for org %s", document_id, org_id)
        except Exception as exc:
            logger.warning("Fleet document update failed: %s", exc)
            db.rollback()
            return RedirectResponse(
                url=f"/fleet/documents/{document_id}/edit?error={str(exc)[:200]}",
                status_code=303,
            )

        return RedirectResponse(url=f"/fleet/documents/{document_id}", status_code=303)

    async def _save_fuel_receipt_attachment(
        self,
        *,
        db: Session,
        organization_id: UUID,
        fuel_log_id: UUID,
        upload: Any,
        uploaded_by: Any,
    ) -> None:
        """Validate and save a fuel receipt attachment."""
        from datetime import datetime

        from app.models.finance.common.attachment import Attachment, AttachmentCategory
        from app.services.file_upload import (
            FileUploadError,
            get_fleet_fuel_receipt_upload,
        )
        from app.services.finance.common.attachment import _stage_attachment_file
        from app.services.upload_utils import read_upload_bytes

        if uploaded_by is None:
            raise ValueError("Authenticated user is required to upload receipts")

        upload_service = get_fleet_fuel_receipt_upload()
        max_bytes = upload_service.config.max_size_bytes
        file_bytes = await read_upload_bytes(
            upload,
            max_bytes,
            error_detail=f"Receipt image is too large. Maximum size is {max_bytes // (1024 * 1024)}MB.",
        )
        try:
            prepared = _stage_attachment_file(
                db,
                coerce_uuid(organization_id),
                file_data=file_bytes,
                content_type=upload.content_type,
                original_filename=upload.filename,
                config=upload_service.config,
            )
        except FileUploadError as exc:
            raise ValueError(str(exc)) from exc

        attachment = Attachment(
            organization_id=coerce_uuid(organization_id),
            entity_type=self.FUEL_LOG_ATTACHMENT_ENTITY_TYPE,
            entity_id=coerce_uuid(fuel_log_id),
            file_name=upload.filename,
            file_path=prepared.storage_key,
            file_size=prepared.size_bytes,
            content_type=upload.content_type or "application/octet-stream",
            category=AttachmentCategory.RECEIPT,
            description="Fuel purchase receipt",
            storage_provider="S3",
            checksum=prepared.checksum_sha256.removeprefix("sha256:"),
            uploaded_by=coerce_uuid(uploaded_by),
            uploaded_at=datetime.utcnow(),
        )
        db.add(attachment)
        db.flush()

    async def _save_document_file(
        self,
        *,
        organization_id: UUID,
        document: Any,
        upload: Any,
    ) -> None:
        """Validate and stage a fleet document file onto the document record."""
        from app.services.file_upload import (
            FileUploadError,
            get_finance_attachment_upload,
        )
        from app.services.finance.common.attachment import _stage_attachment_file
        from app.services.fleet.document_service import (
            retire_vehicle_document_file,
        )
        from app.services.upload_utils import read_upload_bytes

        upload_service = get_finance_attachment_upload()
        max_bytes = upload_service.config.max_size_bytes
        file_bytes = await read_upload_bytes(
            upload,
            max_bytes,
            error_detail=f"Document file is too large. Maximum size is {max_bytes // (1024 * 1024)}MB.",
        )
        try:
            prepared = _stage_attachment_file(
                self.db,
                coerce_uuid(organization_id),
                file_data=file_bytes,
                content_type=upload.content_type,
                original_filename=upload.filename,
                config=upload_service.config,
            )
        except FileUploadError as exc:
            raise ValueError(str(exc)) from exc

        retire_vehicle_document_file(
            self.db, coerce_uuid(organization_id), document.file_path
        )
        document.file_name = upload.filename
        document.file_path = prepared.storage_key
        self.db.flush()

    async def _save_incident_attachment(
        self,
        *,
        db: Session,
        organization_id: UUID,
        incident_id: UUID,
        upload: Any,
        uploaded_by: Any,
    ) -> None:
        """Validate and save an incident attachment."""
        from datetime import datetime

        from app.models.finance.common.attachment import Attachment, AttachmentCategory
        from app.services.file_upload import (
            FileUploadError,
            get_fleet_incident_attachment_upload,
        )
        from app.services.finance.common.attachment import _stage_attachment_file
        from app.services.upload_utils import read_upload_bytes

        if uploaded_by is None:
            raise ValueError("Authenticated user is required to upload attachments")

        upload_service = get_fleet_incident_attachment_upload()
        max_bytes = upload_service.config.max_size_bytes
        file_bytes = await read_upload_bytes(
            upload,
            max_bytes,
            error_detail=f"Incident attachment is too large. Maximum size is {max_bytes // (1024 * 1024)}MB.",
        )
        try:
            prepared = _stage_attachment_file(
                db,
                coerce_uuid(organization_id),
                file_data=file_bytes,
                content_type=upload.content_type,
                original_filename=upload.filename,
                config=upload_service.config,
            )
        except FileUploadError as exc:
            raise ValueError(str(exc)) from exc

        attachment = Attachment(
            organization_id=coerce_uuid(organization_id),
            entity_type=self.INCIDENT_ATTACHMENT_ENTITY_TYPE,
            entity_id=coerce_uuid(incident_id),
            file_name=upload.filename,
            file_path=prepared.storage_key,
            file_size=prepared.size_bytes,
            content_type=upload.content_type or "application/octet-stream",
            category=AttachmentCategory.OTHER,
            description="Fleet incident attachment",
            storage_provider="S3",
            checksum=prepared.checksum_sha256.removeprefix("sha256:"),
            uploaded_by=coerce_uuid(uploaded_by),
            uploaded_at=datetime.utcnow(),
        )
        db.add(attachment)
        db.flush()

    async def _save_maintenance_attachment(
        self,
        *,
        db: Session,
        organization_id: UUID,
        maintenance_id: UUID,
        upload: Any,
        uploaded_by: Any,
    ) -> None:
        """Validate and save a maintenance attachment."""
        from datetime import datetime

        from app.models.finance.common.attachment import Attachment, AttachmentCategory
        from app.services.file_upload import (
            FileUploadError,
            get_fleet_maintenance_attachment_upload,
        )
        from app.services.finance.common.attachment import _stage_attachment_file
        from app.services.upload_utils import read_upload_bytes

        if uploaded_by is None:
            raise ValueError("Authenticated user is required to upload attachments")

        upload_service = get_fleet_maintenance_attachment_upload()
        max_bytes = upload_service.config.max_size_bytes
        file_bytes = await read_upload_bytes(
            upload,
            max_bytes,
            error_detail=f"Maintenance attachment is too large. Maximum size is {max_bytes // (1024 * 1024)}MB.",
        )
        try:
            prepared = _stage_attachment_file(
                db,
                coerce_uuid(organization_id),
                file_data=file_bytes,
                content_type=upload.content_type,
                original_filename=upload.filename,
                config=upload_service.config,
            )
        except FileUploadError as exc:
            raise ValueError(str(exc)) from exc

        attachment = Attachment(
            organization_id=coerce_uuid(organization_id),
            entity_type=self.MAINTENANCE_ATTACHMENT_ENTITY_TYPE,
            entity_id=coerce_uuid(maintenance_id),
            file_name=upload.filename,
            file_path=prepared.storage_key,
            file_size=prepared.size_bytes,
            content_type=upload.content_type or "application/octet-stream",
            category=AttachmentCategory.OTHER,
            description="Fleet maintenance attachment",
            storage_provider="S3",
            checksum=prepared.checksum_sha256.removeprefix("sha256:"),
            uploaded_by=coerce_uuid(uploaded_by),
            uploaded_at=datetime.utcnow(),
        )
        db.add(attachment)
        db.flush()

    async def cancel_reservation_response(
        self,
        request: "Request",
        auth: Any,
        db: Session,
        reservation_id: UUID,
    ) -> Any:
        """Cancel a reservation and redirect."""
        from fastapi import HTTPException
        from fastapi.responses import RedirectResponse

        await request.form()  # consume form body for CSRF validation
        org_id = auth.organization_id
        if org_id is None:
            raise HTTPException(status_code=401, detail="Authentication required")

        try:
            service = ReservationService(db, org_id)
            service.cancel(reservation_id)
            db.commit()
        except Exception as e:
            logger.warning("Reservation cancel failed: %s", e)
            db.rollback()
            return RedirectResponse(
                url=f"/fleet/reservations/{reservation_id}?error={str(e)[:200]}",
                status_code=303,
            )

        return RedirectResponse(
            url="/fleet/reservations",
            status_code=303,
        )
