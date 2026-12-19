"""
Shift Scheduling API Router.

Thin API wrapper for Shift Scheduling endpoints. All business logic is in services.
"""

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import (
    get_db_with_org,
    require_current_employee_id,
    require_organization_id,
    require_tenant_auth,
)
from app.models.people.hr.employee import Employee
from app.models.people.scheduling import RotationType, ScheduleStatus, SwapRequestStatus
from app.schemas.people.scheduling import (
    GenerateScheduleResult,
    PatternAssignmentBulkCreate,
    # Assignments
    PatternAssignmentCreate,
    PatternAssignmentListResponse,
    PatternAssignmentRead,
    PatternAssignmentUpdate,
    ScheduleGenerateRequest,
    SchedulePublishRequest,
    # Patterns
    ShiftPatternCreate,
    ShiftPatternListResponse,
    ShiftPatternRead,
    ShiftPatternUpdate,
    ShiftScheduleListResponse,
    # Schedules
    ShiftScheduleRead,
    ShiftScheduleUpdate,
    # Swap Requests
    SwapRequestCreate,
    SwapRequestDecline,
    SwapRequestListResponse,
    SwapRequestRead,
    SwapRequestReview,
    RuleEvaluationRead,
    RuleIssueRead,
    ScheduleAmendmentRequest,
    ScheduleAssignmentRequest,
    ScheduleAssignmentResponse,
    SchedulePublishResponse,
    ScheduleRejectRequest,
    SchedulerEmployeeRead,
    WorkScheduleCreateRequest,
    WorkScheduleRead,
)
from app.services.common import PaginationParams
from app.web.deps import WebAuthContext, require_hr_access, require_web_auth
from app.services.people.scheduling import (
    ScheduleGenerator,
    ScheduleWorkspaceService,
    SchedulingService,
    SwapService,
)
from app.services.people.scheduling.schedule_generator import ScheduleGeneratorError
from app.services.people.scheduling.access import (
    SchedulerAccessError,
    SchedulerAccessService,
)
from app.services.people.scheduling.rules import ScheduleRuleResult
from app.services.people.scheduling.scheduling_service import (
    PatternAssignmentNotFoundError,
    SchedulingServiceError,
    ShiftPatternNotFoundError,
    ShiftScheduleNotFoundError,
)
from app.services.people.scheduling.workspace_service import (
    ScheduleConcurrencyError,
    ScheduleWorkflowError,
)
from app.services.people.scheduling.swap_service import (
    InvalidSwapTransitionError,
    SwapRequestNotFoundError,
    SwapServiceError,
)


def _auth_person_id(auth: dict) -> UUID | None:
    person_id = auth.get("person_id")
    return UUID(str(person_id)) if person_id else None


def _auth_can_manage_all_schedules(auth: dict) -> bool:
    roles = {str(role).strip().lower() for role in auth.get("roles", [])}
    scopes = {str(scope).strip() for scope in auth.get("scopes", [])}
    return bool(
        "admin" in roles
        or roles.intersection({"hr_manager", "hr_director"})
        or scopes.intersection({"hr:access", "hr:schedule:*", "hr:schedule:read"})
    )


def _auth_can_approve_schedules(auth: dict) -> bool:
    roles = {str(role).strip().lower() for role in auth.get("roles", [])}
    scopes = {str(scope).strip() for scope in auth.get("scopes", [])}
    return bool(
        "admin" in roles
        or roles.intersection({"hr_manager", "hr_director"})
        or scopes.intersection(
            {"hr:schedule:*", "hr:schedule:approve", "hr:schedule:publish"}
        )
    )


def _rule_result_read(result: ScheduleRuleResult) -> RuleEvaluationRead:
    return RuleEvaluationRead(
        valid=result.valid,
        errors=[RuleIssueRead(**issue.__dict__) for issue in result.errors],
        warnings=[RuleIssueRead(**issue.__dict__) for issue in result.warnings],
    )


def _assert_schedule_access(
    db: Session,
    organization_id: UUID,
    schedule_id: UUID,
    *,
    actor_employee_id: UUID | None,
    can_view_all: bool,
):
    schedule = ScheduleWorkspaceService(db).get_workspace(organization_id, schedule_id)
    SchedulerAccessService(db).assert_department_access(
        organization_id,
        schedule.department_id,
        actor_employee_id=actor_employee_id,
        can_view_all=can_view_all,
    )
    return schedule


def handle_scheduling_error(e: Exception) -> None:
    """Convert scheduling service errors to appropriate HTTP exceptions."""
    if isinstance(
        e,
        (
            ShiftPatternNotFoundError,
            PatternAssignmentNotFoundError,
            ShiftScheduleNotFoundError,
            SwapRequestNotFoundError,
        ),
    ):
        raise HTTPException(status_code=404, detail=str(e))
    elif isinstance(e, (InvalidSwapTransitionError, ScheduleConcurrencyError)):
        raise HTTPException(status_code=409, detail=str(e))
    elif isinstance(e, SchedulerAccessError):
        raise HTTPException(status_code=403, detail=str(e))
    elif isinstance(
        e,
        (
            SchedulingServiceError,
            ScheduleGeneratorError,
            SwapServiceError,
            ScheduleWorkflowError,
        ),
    ):
        raise HTTPException(status_code=400, detail=str(e))
    raise


router = APIRouter(
    prefix="/scheduling",
    tags=["scheduling"],
    dependencies=[Depends(require_tenant_auth)],
)

# The schedule workspace uses the work-schedule routes below, which
# are open to people with schedule permission but no HR access; the
# rest of this router is for HR managers.
HR_ACCESS = [Depends(require_hr_access)]


# =============================================================================
# Shift Patterns
# =============================================================================


@router.get(
    "/patterns", response_model=ShiftPatternListResponse, dependencies=HR_ACCESS
)
def list_patterns(
    organization_id: UUID = Depends(require_organization_id),
    search: str | None = None,
    is_active: bool | None = None,
    rotation_type: RotationType | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db_with_org),
):
    """List shift patterns."""
    svc = SchedulingService(db)
    result = svc.list_patterns(
        org_id=organization_id,
        search=search,
        is_active=is_active,
        rotation_type=rotation_type,
        pagination=PaginationParams(offset=offset, limit=limit),
    )
    return ShiftPatternListResponse(
        items=[ShiftPatternRead.model_validate(p) for p in result.items],
        total=result.total,
        offset=offset,
        limit=limit,
    )


@router.post(
    "/patterns",
    response_model=ShiftPatternRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=HR_ACCESS,
)
def create_pattern(
    payload: ShiftPatternCreate,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Create a shift pattern."""
    try:
        svc = SchedulingService(db)
        pattern = svc.create_pattern(
            org_id=organization_id,
            pattern_code=payload.pattern_code,
            pattern_name=payload.pattern_name,
            description=payload.description,
            rotation_type=payload.rotation_type,
            cycle_weeks=payload.cycle_weeks,
            work_days=payload.work_days,
            day_work_days=payload.day_work_days,
            night_work_days=payload.night_work_days,
            pattern_lines=(
                [line.model_dump() for line in payload.pattern_lines]
                if payload.pattern_lines
                else None
            ),
            day_shift_type_id=payload.day_shift_type_id,
            night_shift_type_id=payload.night_shift_type_id,
            is_active=payload.is_active,
        )
        return ShiftPatternRead.model_validate(pattern)
    except Exception as e:
        handle_scheduling_error(e)


@router.get(
    "/patterns/{pattern_id}", response_model=ShiftPatternRead, dependencies=HR_ACCESS
)
def get_pattern(
    pattern_id: UUID,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Get a shift pattern by ID."""
    try:
        svc = SchedulingService(db)
        return ShiftPatternRead.model_validate(
            svc.get_pattern(organization_id, pattern_id)
        )
    except Exception as e:
        handle_scheduling_error(e)


@router.patch(
    "/patterns/{pattern_id}", response_model=ShiftPatternRead, dependencies=HR_ACCESS
)
def update_pattern(
    pattern_id: UUID,
    payload: ShiftPatternUpdate,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Update a shift pattern."""
    svc = SchedulingService(db)
    update_data = payload.model_dump(exclude_unset=True)
    pattern = svc.update_pattern(organization_id, pattern_id, **update_data)
    return ShiftPatternRead.model_validate(pattern)


@router.delete(
    "/patterns/{pattern_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=HR_ACCESS,
)
def delete_pattern(
    pattern_id: UUID,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Deactivate a shift pattern."""
    svc = SchedulingService(db)
    svc.delete_pattern(organization_id, pattern_id)


# =============================================================================
# Pattern Assignments
# =============================================================================


@router.get(
    "/assignments", response_model=PatternAssignmentListResponse, dependencies=HR_ACCESS
)
def list_assignments(
    organization_id: UUID = Depends(require_organization_id),
    department_id: UUID | None = None,
    employee_id: UUID | None = None,
    shift_pattern_id: UUID | None = None,
    is_active: bool | None = None,
    effective_date: date | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db_with_org),
):
    """List pattern assignments."""
    svc = SchedulingService(db)
    result = svc.list_assignments(
        org_id=organization_id,
        department_id=department_id,
        employee_id=employee_id,
        shift_pattern_id=shift_pattern_id,
        is_active=is_active,
        effective_date=effective_date,
        pagination=PaginationParams(offset=offset, limit=limit),
    )
    return PatternAssignmentListResponse(
        items=[PatternAssignmentRead.model_validate(a) for a in result.items],
        total=result.total,
        offset=offset,
        limit=limit,
    )


@router.post(
    "/assignments",
    response_model=PatternAssignmentRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=HR_ACCESS,
)
def create_assignment(
    payload: PatternAssignmentCreate,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Create a pattern assignment."""
    svc = SchedulingService(db)
    assignment = svc.create_assignment(
        org_id=organization_id,
        employee_id=payload.employee_id,
        department_id=payload.department_id,
        shift_pattern_id=payload.shift_pattern_id,
        effective_from=payload.effective_from,
        effective_to=payload.effective_to,
        rotation_week_offset=payload.rotation_week_offset,
        is_active=payload.is_active,
    )
    return PatternAssignmentRead.model_validate(assignment)


@router.post("/assignments/bulk", dependencies=HR_ACCESS)
def bulk_create_assignments(
    payload: PatternAssignmentBulkCreate,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Bulk create pattern assignments for multiple employees."""
    svc = SchedulingService(db)
    result = svc.bulk_create_assignments(
        org_id=organization_id,
        employee_ids=payload.employee_ids,
        department_id=payload.department_id,
        shift_pattern_id=payload.shift_pattern_id,
        effective_from=payload.effective_from,
        effective_to=payload.effective_to,
        rotation_week_offset=payload.rotation_week_offset,
    )
    return result


@router.get(
    "/assignments/{assignment_id}",
    response_model=PatternAssignmentRead,
    dependencies=HR_ACCESS,
)
def get_assignment(
    assignment_id: UUID,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Get a pattern assignment by ID."""
    svc = SchedulingService(db)
    return PatternAssignmentRead.model_validate(
        svc.get_assignment(organization_id, assignment_id)
    )


@router.patch(
    "/assignments/{assignment_id}",
    response_model=PatternAssignmentRead,
    dependencies=HR_ACCESS,
)
def update_assignment(
    assignment_id: UUID,
    payload: PatternAssignmentUpdate,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Update a pattern assignment."""
    svc = SchedulingService(db)
    update_data = payload.model_dump(exclude_unset=True)
    assignment = svc.update_assignment(organization_id, assignment_id, **update_data)
    return PatternAssignmentRead.model_validate(assignment)


@router.delete(
    "/assignments/{assignment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=HR_ACCESS,
)
def delete_assignment(
    assignment_id: UUID,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """End a pattern assignment."""
    svc = SchedulingService(db)
    svc.delete_assignment(organization_id, assignment_id)


# =============================================================================
# Shift Schedules
# =============================================================================


@router.get(
    "/schedules", response_model=ShiftScheduleListResponse, dependencies=HR_ACCESS
)
def list_schedules(
    organization_id: UUID = Depends(require_organization_id),
    department_id: UUID | None = None,
    employee_id: UUID | None = None,
    schedule_month: str | None = Query(None, pattern=r"^\d{4}-\d{2}$"),
    status: ScheduleStatus | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db_with_org),
):
    """List shift schedules."""
    svc = SchedulingService(db)
    result = svc.list_schedules(
        org_id=organization_id,
        department_id=department_id,
        employee_id=employee_id,
        schedule_month=schedule_month,
        status=status,
        from_date=from_date,
        to_date=to_date,
        pagination=PaginationParams(offset=offset, limit=limit),
    )
    return ShiftScheduleListResponse(
        items=[ShiftScheduleRead.model_validate(s) for s in result.items],
        total=result.total,
        offset=offset,
        limit=limit,
    )


@router.post(
    "/schedules/generate", response_model=GenerateScheduleResult, dependencies=HR_ACCESS
)
def generate_schedules(
    payload: ScheduleGenerateRequest,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Generate monthly schedules for a department."""
    try:
        generator = ScheduleGenerator(db)
        result = generator.generate_monthly_schedule(
            org_id=organization_id,
            department_id=payload.department_id,
            year_month=payload.year_month,
        )
        return GenerateScheduleResult(**result)
    except Exception as e:
        handle_scheduling_error(e)


@router.post("/schedules/publish", dependencies=HR_ACCESS)
def publish_schedules(
    payload: SchedulePublishRequest,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Publish draft schedules for a department."""
    generator = ScheduleGenerator(db)
    count = generator.publish_schedule(
        org_id=organization_id,
        department_id=payload.department_id,
        year_month=payload.year_month,
    )
    return {
        "year_month": payload.year_month,
        "department_id": str(payload.department_id),
        "schedules_published": count,
    }


@router.delete("/schedules/month", dependencies=HR_ACCESS)
def delete_month_schedules(
    department_id: UUID,
    year_month: str = Query(..., pattern=r"^\d{4}-\d{2}$"),
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Delete all draft schedules for a month (for regeneration)."""
    generator = ScheduleGenerator(db)
    count = generator.delete_month_schedules(
        org_id=organization_id,
        department_id=department_id,
        year_month=year_month,
    )
    return {
        "year_month": year_month,
        "department_id": str(department_id),
        "schedules_deleted": count,
    }


@router.get(
    "/schedules/{schedule_id}", response_model=ShiftScheduleRead, dependencies=HR_ACCESS
)
def get_schedule(
    schedule_id: UUID,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Get a shift schedule by ID."""
    svc = SchedulingService(db)
    return ShiftScheduleRead.model_validate(
        svc.get_schedule(organization_id, schedule_id)
    )


@router.patch(
    "/schedules/{schedule_id}", response_model=ShiftScheduleRead, dependencies=HR_ACCESS
)
def update_schedule(
    schedule_id: UUID,
    payload: ShiftScheduleUpdate,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Update a shift schedule entry (DRAFT only)."""
    svc = SchedulingService(db)
    update_data = payload.model_dump(exclude_unset=True)
    schedule = svc.update_schedule(organization_id, schedule_id, **update_data)
    return ShiftScheduleRead.model_validate(schedule)


@router.delete(
    "/schedules/{schedule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=HR_ACCESS,
)
def delete_schedule(
    schedule_id: UUID,
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Delete a shift schedule entry (DRAFT only)."""
    svc = SchedulingService(db)
    svc.delete_schedule(organization_id, schedule_id)


# =============================================================================
# Weekly Scheduler Workspace
# =============================================================================


@router.post("/work-schedules", response_model=WorkScheduleRead)
def get_or_create_work_schedule(
    payload: WorkScheduleCreateRequest,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    actor_employee_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Create or load a weekly schedule workspace for an authorized department."""
    try:
        schedule = ScheduleWorkspaceService(db).get_or_create_week(
            organization_id,
            department_id=payload.department_id,
            period_start=payload.period_start,
            actor_person_id=_auth_person_id(auth),
            actor_employee_id=actor_employee_id,
            can_view_all=_auth_can_manage_all_schedules(auth),
        )
        return WorkScheduleRead.model_validate(schedule)
    except Exception as e:
        handle_scheduling_error(e)


@router.get("/work-schedules/{schedule_id}", response_model=WorkScheduleRead)
def get_work_schedule(
    schedule_id: UUID,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    actor_employee_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Get one weekly schedule workspace after department-scope enforcement."""
    try:
        schedule = _assert_schedule_access(
            db,
            organization_id,
            schedule_id,
            actor_employee_id=actor_employee_id,
            can_view_all=_auth_can_manage_all_schedules(auth),
        )
        return WorkScheduleRead.model_validate(schedule)
    except Exception as e:
        handle_scheduling_error(e)


@router.get(
    "/work-schedules/{schedule_id}/assignments", response_model=list[ShiftScheduleRead]
)
def list_work_schedule_assignments(
    schedule_id: UUID,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    actor_employee_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """List assignments in one weekly schedule after department-scope enforcement."""
    try:
        _assert_schedule_access(
            db,
            organization_id,
            schedule_id,
            actor_employee_id=actor_employee_id,
            can_view_all=_auth_can_manage_all_schedules(auth),
        )
        return [
            ShiftScheduleRead.model_validate(item)
            for item in ScheduleWorkspaceService(db).list_assignments(
                organization_id, schedule_id
            )
        ]
    except Exception as e:
        handle_scheduling_error(e)


@router.get(
    "/departments/{department_id}/scheduler-employees",
    response_model=list[SchedulerEmployeeRead],
)
def scheduler_employees(
    department_id: UUID,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    actor_employee_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """List schedulable employees for a department the actor may manage."""
    try:
        employees = SchedulerAccessService(db).employees_for_department(
            organization_id,
            department_id,
            actor_employee_id=actor_employee_id,
            can_view_all=_auth_can_manage_all_schedules(auth),
        )
        return [
            SchedulerEmployeeRead(
                employee_id=employee.employee_id,
                employee_code=employee.employee_code,
                full_name=employee.full_name,
                department_id=employee.department_id,
            )
            for employee in employees
        ]
    except Exception as e:
        handle_scheduling_error(e)


@router.post(
    "/work-schedules/{schedule_id}/assignments",
    response_model=ScheduleAssignmentResponse,
)
def assign_work_schedule_shift(
    schedule_id: UUID,
    payload: ScheduleAssignmentRequest,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    actor_employee_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Assign or move an employee shift in a draft weekly schedule."""
    try:
        assignment, result = ScheduleWorkspaceService(db).assign_shift(
            organization_id,
            schedule_id=schedule_id,
            employee_id=payload.employee_id,
            shift_date=payload.shift_date,
            shift_type_id=payload.shift_type_id,
            actor_person_id=_auth_person_id(auth),
            actor_employee_id=actor_employee_id,
            expected_version=payload.expected_version,
            can_view_all=_auth_can_manage_all_schedules(auth),
        )
        schedule = _assert_schedule_access(
            db,
            organization_id,
            schedule_id,
            actor_employee_id=actor_employee_id,
            can_view_all=_auth_can_manage_all_schedules(auth),
        )
        return ScheduleAssignmentResponse(
            assignment=ShiftScheduleRead.model_validate(assignment),
            evaluation=_rule_result_read(result),
            schedule_version=schedule.version,
        )
    except Exception as e:
        handle_scheduling_error(e)


@router.delete(
    "/work-schedules/{schedule_id}/assignments/{assignment_id}",
    response_model=RuleEvaluationRead,
)
def remove_work_schedule_assignment(
    schedule_id: UUID,
    assignment_id: UUID,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    actor_employee_id: UUID = Depends(require_current_employee_id),
    expected_version: int | None = None,
    db: Session = Depends(get_db_with_org),
):
    """Remove an assignment from a draft weekly schedule."""
    try:
        result = ScheduleWorkspaceService(db).remove_assignment(
            organization_id,
            schedule_id=schedule_id,
            assignment_id=assignment_id,
            actor_person_id=_auth_person_id(auth),
            actor_employee_id=actor_employee_id,
            expected_version=expected_version,
            can_view_all=_auth_can_manage_all_schedules(auth),
        )
        return _rule_result_read(result)
    except Exception as e:
        handle_scheduling_error(e)


@router.get(
    "/work-schedules/{schedule_id}/evaluation", response_model=RuleEvaluationRead
)
def evaluate_work_schedule(
    schedule_id: UUID,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    actor_employee_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Evaluate current schedule rules after department-scope enforcement."""
    try:
        _assert_schedule_access(
            db,
            organization_id,
            schedule_id,
            actor_employee_id=actor_employee_id,
            can_view_all=_auth_can_manage_all_schedules(auth),
        )
        return _rule_result_read(
            ScheduleWorkspaceService(db).evaluation(organization_id, schedule_id)
        )
    except Exception as e:
        handle_scheduling_error(e)


@router.post("/work-schedules/{schedule_id}/submit", response_model=RuleEvaluationRead)
def submit_work_schedule(
    schedule_id: UUID,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    actor_employee_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Submit a draft schedule for approval after department-scope enforcement."""
    try:
        _assert_schedule_access(
            db,
            organization_id,
            schedule_id,
            actor_employee_id=actor_employee_id,
            can_view_all=_auth_can_manage_all_schedules(auth),
        )
        return _rule_result_read(
            ScheduleWorkspaceService(db).submit(
                organization_id, schedule_id, _auth_person_id(auth)
            )
        )
    except Exception as e:
        handle_scheduling_error(e)


@router.post("/work-schedules/{schedule_id}/amend", response_model=WorkScheduleRead)
def amend_work_schedule(
    schedule_id: UUID,
    payload: ScheduleAmendmentRequest,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    actor_employee_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Create or return a controlled draft revision from a published schedule."""
    try:
        schedule = ScheduleWorkspaceService(db).create_amendment(
            organization_id,
            schedule_id,
            actor_person_id=_auth_person_id(auth),
            actor_employee_id=actor_employee_id,
            can_view_all=_auth_can_manage_all_schedules(auth),
            reason=payload.reason,
        )
        return WorkScheduleRead.model_validate(schedule)
    except Exception as e:
        handle_scheduling_error(e)


@router.post(
    "/work-schedules/{schedule_id}/approve", status_code=status.HTTP_204_NO_CONTENT
)
def approve_work_schedule(
    schedule_id: UUID,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Approve a submitted schedule with explicit HR schedule authority."""
    if not _auth_can_approve_schedules(auth):
        raise HTTPException(
            status_code=403, detail="Schedule approval permission required"
        )
    try:
        ScheduleWorkspaceService(db).approve(
            organization_id, schedule_id, _auth_person_id(auth)
        )
    except Exception as e:
        handle_scheduling_error(e)


@router.post(
    "/work-schedules/{schedule_id}/reject", status_code=status.HTTP_204_NO_CONTENT
)
def reject_work_schedule(
    schedule_id: UUID,
    payload: ScheduleRejectRequest,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Reject a submitted schedule with explicit HR schedule authority."""
    if not _auth_can_approve_schedules(auth):
        raise HTTPException(
            status_code=403, detail="Schedule approval permission required"
        )
    try:
        ScheduleWorkspaceService(db).reject(
            organization_id, schedule_id, _auth_person_id(auth), payload.reason
        )
    except Exception as e:
        handle_scheduling_error(e)


@router.post(
    "/work-schedules/{schedule_id}/publish", response_model=SchedulePublishResponse
)
def publish_work_schedule(
    schedule_id: UUID,
    auth: dict = Depends(require_tenant_auth),
    organization_id: UUID = Depends(require_organization_id),
    db: Session = Depends(get_db_with_org),
):
    """Publish an approved schedule and notify affected employees once."""
    if not _auth_can_approve_schedules(auth):
        raise HTTPException(
            status_code=403, detail="Schedule publish permission required"
        )
    try:
        count = ScheduleWorkspaceService(db).publish(
            organization_id, schedule_id, _auth_person_id(auth)
        )
        return SchedulePublishResponse(notifications_sent=count)
    except Exception as e:
        handle_scheduling_error(e)


# =============================================================================
# Swap Requests
# =============================================================================


@router.get("/swaps", response_model=SwapRequestListResponse, dependencies=HR_ACCESS)
def list_swap_requests(
    organization_id: UUID = Depends(require_organization_id),
    status: SwapRequestStatus | None = None,
    requester_id: UUID | None = None,
    target_employee_id: UUID | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db_with_org),
):
    """List swap requests."""
    svc = SwapService(db)
    result = svc.list_swap_requests(
        org_id=organization_id,
        status=status,
        requester_id=requester_id,
        target_employee_id=target_employee_id,
        pagination=PaginationParams(offset=offset, limit=limit),
    )
    return SwapRequestListResponse(
        items=[SwapRequestRead.model_validate(r) for r in result.items],
        total=result.total,
        offset=offset,
        limit=limit,
    )


@router.post(
    "/swaps", response_model=SwapRequestRead, status_code=status.HTTP_201_CREATED
)
def create_swap_request(
    payload: SwapRequestCreate,
    organization_id: UUID = Depends(require_organization_id),
    requester_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Create a swap request."""
    try:
        svc = SwapService(db)
        request = svc.create_swap_request(
            org_id=organization_id,
            requester_id=requester_id,
            requester_schedule_id=payload.requester_schedule_id,
            target_schedule_id=payload.target_schedule_id,
            reason=payload.reason,
        )
        return SwapRequestRead.model_validate(request)
    except Exception as e:
        handle_scheduling_error(e)


@router.get("/swaps/my-requests", response_model=SwapRequestListResponse)
def get_my_swap_requests(
    organization_id: UUID = Depends(require_organization_id),
    employee_id: UUID = Depends(require_current_employee_id),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db_with_org),
):
    """Get swap requests created by the current employee."""
    svc = SwapService(db)
    result = svc.get_my_requests(
        org_id=organization_id,
        employee_id=employee_id,
        pagination=PaginationParams(offset=offset, limit=limit),
    )
    return SwapRequestListResponse(
        items=[SwapRequestRead.model_validate(r) for r in result.items],
        total=result.total,
        offset=offset,
        limit=limit,
    )


@router.get("/swaps/pending-acceptance", response_model=SwapRequestListResponse)
def get_pending_acceptance(
    organization_id: UUID = Depends(require_organization_id),
    employee_id: UUID = Depends(require_current_employee_id),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    db: Session = Depends(get_db_with_org),
):
    """Get swap requests waiting for the current employee's acceptance."""
    svc = SwapService(db)
    result = svc.get_pending_acceptance(
        org_id=organization_id,
        employee_id=employee_id,
        pagination=PaginationParams(offset=offset, limit=limit),
    )
    return SwapRequestListResponse(
        items=[SwapRequestRead.model_validate(r) for r in result.items],
        total=result.total,
        offset=offset,
        limit=limit,
    )


@router.get("/swaps/{request_id}", response_model=SwapRequestRead)
def get_swap_request(
    request_id: UUID,
    organization_id: UUID = Depends(require_organization_id),
    web_auth: WebAuthContext = Depends(require_web_auth),
    auth: dict = Depends(require_tenant_auth),
    db: Session = Depends(get_db_with_org),
):
    """Get a swap request: HR managers, or the two people in it."""
    svc = SwapService(db)
    swap = svc.get_swap_request(organization_id, request_id)
    if not web_auth.has_module_access("people"):
        person_id = auth.get("person_id")
        me = (
            db.scalar(
                select(Employee.employee_id).where(
                    Employee.organization_id == organization_id,
                    Employee.person_id == UUID(str(person_id)),
                )
            )
            if person_id
            else None
        )
        if me is None or me not in (swap.requester_id, swap.target_employee_id):
            raise HTTPException(status_code=404, detail="Swap request not found")
    return SwapRequestRead.model_validate(swap)


@router.post("/swaps/{request_id}/accept", response_model=SwapRequestRead)
def accept_swap_request(
    request_id: UUID,
    organization_id: UUID = Depends(require_organization_id),
    employee_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Target employee accepts the swap request."""
    try:
        svc = SwapService(db)
        request = svc.accept_swap_request(
            org_id=organization_id,
            request_id=request_id,
            accepting_employee_id=employee_id,
        )
        return SwapRequestRead.model_validate(request)
    except Exception as e:
        handle_scheduling_error(e)


@router.post("/swaps/{request_id}/decline", response_model=SwapRequestRead)
def decline_swap_request(
    request_id: UUID,
    payload: SwapRequestDecline,
    organization_id: UUID = Depends(require_organization_id),
    employee_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Target employee declines the swap request."""
    try:
        svc = SwapService(db)
        request = svc.decline_swap_request(
            org_id=organization_id,
            request_id=request_id,
            declining_employee_id=employee_id,
            reason=payload.reason,
        )
        return SwapRequestRead.model_validate(request)
    except Exception as e:
        handle_scheduling_error(e)


@router.post("/swaps/{request_id}/approve", response_model=SwapRequestRead)
def approve_swap_request(
    request_id: UUID,
    payload: SwapRequestReview,
    organization_id: UUID = Depends(require_organization_id),
    manager_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Manager approves the swap request."""
    try:
        svc = SwapService(db)
        request = svc.approve_swap_request(
            org_id=organization_id,
            request_id=request_id,
            manager_id=manager_id,
            notes=payload.notes,
        )
        return SwapRequestRead.model_validate(request)
    except Exception as e:
        handle_scheduling_error(e)


@router.post("/swaps/{request_id}/reject", response_model=SwapRequestRead)
def reject_swap_request(
    request_id: UUID,
    payload: SwapRequestReview,
    organization_id: UUID = Depends(require_organization_id),
    manager_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Manager rejects the swap request."""
    try:
        svc = SwapService(db)
        request = svc.reject_swap_request(
            org_id=organization_id,
            request_id=request_id,
            manager_id=manager_id,
            notes=payload.notes,
        )
        return SwapRequestRead.model_validate(request)
    except Exception as e:
        handle_scheduling_error(e)


@router.post("/swaps/{request_id}/cancel", response_model=SwapRequestRead)
def cancel_swap_request(
    request_id: UUID,
    organization_id: UUID = Depends(require_organization_id),
    requester_id: UUID = Depends(require_current_employee_id),
    db: Session = Depends(get_db_with_org),
):
    """Requester cancels the swap request."""
    try:
        svc = SwapService(db)
        request = svc.cancel_swap_request(
            org_id=organization_id,
            request_id=request_id,
            requester_id=requester_id,
        )
        return SwapRequestRead.model_validate(request)
    except Exception as e:
        handle_scheduling_error(e)
