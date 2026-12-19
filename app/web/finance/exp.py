"""
Expense Web Routes.

HTML template routes for expense management.
"""

import logging
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.services.expense.dashboard_web import expense_dashboard_service
from app.services.expense.web import expense_claims_web_service
from app.services.finance.exp.expense import expense_service
from app.services.finance.exp.web import expense_web_service
from app.templates import templates
from app.web.deps import (
    WebAuthContext,
    base_context,
    get_db_for_org,
    require_expense_access,
    require_any_web_permission,
    require_web_permission,
)
from app.web.finance.exp_limits import router as limits_router

logger = logging.getLogger(__name__)

# Permission dependencies for action-specific routes
_require_claim_approve = require_any_web_permission(
    [
        "expense:claims:approve:tier1",
        "expense:claims:approve:tier2",
        "expense:claims:approve:tier3",
    ]
)
_require_claim_reject = require_web_permission("expense:claims:reject")
_claim_submit_permission = require_web_permission("expense:claims:submit")
_claim_delete_permission = require_web_permission("expense:claims:delete")


def _require_claim_submit(
    auth: WebAuthContext = Depends(_claim_submit_permission),
) -> WebAuthContext:
    if auth.is_technician:
        raise HTTPException(
            status_code=403,
            detail="Expense pages are unavailable for the Technician role",
        )
    return auth


def _require_claim_delete(
    auth: WebAuthContext = Depends(_claim_delete_permission),
) -> WebAuthContext:
    if auth.is_technician:
        raise HTTPException(
            status_code=403,
            detail="Expense pages are unavailable for the Technician role",
        )
    return auth


_require_claim_post = require_web_permission("expense:claims:post")
_require_claim_reimburse = require_web_permission("expense:claims:reimburse")
_require_category_manage = require_web_permission("expense:categories:manage")
_require_advance_disburse = require_web_permission("expense:advances:disburse")
_require_advance_settle = require_web_permission("expense:advances:settle")
_require_report_export = require_web_permission("expense:reports:export")

router = APIRouter(prefix="/expense", tags=["expense-web"])

# Include limits sub-router
router.include_router(limits_router)


def _safe_return_to(request: Request, fallback: str = "/expense") -> str:
    candidate = request.query_params.get("return_to") or request.query_params.get(
        "next"
    )
    if not candidate:
        candidate = request.headers.get("referer") or request.headers.get("referrer")
    if not candidate:
        return fallback
    parsed = urlparse(candidate)
    if parsed.scheme or parsed.netloc:
        if request.url.hostname and parsed.hostname != request.url.hostname:
            return fallback
        path = parsed.path or ""
        if parsed.query:
            path = f"{path}?{parsed.query}"
        return path or fallback
    return candidate if candidate.startswith("/") else fallback


# =============================================================================
# Dashboard
# =============================================================================


@router.get("", response_class=HTMLResponse)
@router.get("/dashboard", response_class=HTMLResponse)
def expense_dashboard(
    request: Request,
    period: str = Query("month", description="Period: month, quarter, year, or all"),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense module dashboard page."""
    return expense_dashboard_service.dashboard_response(request, auth, db, period)


# =============================================================================
# Expense List
# =============================================================================


@router.get("/list", response_class=HTMLResponse)
def expense_list(
    request: Request,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    search: str | None = None,
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense list page."""
    offset = (page - 1) * limit
    context = base_context(request, auth, "Expenses", "expense", db=db)
    context.update(
        expense_web_service.list_context(
            db,
            str(auth.organization_id),
            status=status,
            start_date=start_date,
            end_date=end_date,
            search=search,
            offset=offset,
            limit=limit,
            page=page,
        )
    )
    context["list_base_url"] = "/expense/list"
    return templates.TemplateResponse(request, "expense/list.html", context)


@router.get("/claims", response_class=HTMLResponse)
def expense_claims_dashboard(
    request: Request,
    period: str = Query("month", description="Period: month, quarter, year, or all"),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense claims dashboard with charts."""
    return expense_dashboard_service.claims_dashboard_response(
        request, auth, db, period
    )


@router.get("/claims/new")
def expense_claim_new_redirect(
    request: Request,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Redirect expense claim creation to self-service claims form.

    Verifies the user has an employee profile before redirecting.
    If not, renders a helpful message within the expense module layout.
    """
    employee = expense_claims_web_service.get_employee_for_person(
        db, auth.organization_id, auth.person_id
    )
    if employee:
        return RedirectResponse("/people/self/expenses", status_code=302)

    # No employee profile — show guidance within the expense module
    context = base_context(request, auth, "New Expense Claim", "expense", db=db)
    context["error"] = "Employee profile not found"
    context["error_detail"] = (
        "Expense claims are submitted through Self Service, which requires "
        "an employee profile linked to your account. Ask your HR administrator "
        "to create or link your employee record, then try again."
    )
    context["back_url"] = "/expense/claims"
    context["back_label"] = "Back to Claims"
    context["help_links"] = [
        {"label": "Go to Self Service", "url": "/people/self/attendance"},
        {"label": "Contact HR", "url": "/people/hr/employees"},
    ]
    return templates.TemplateResponse(
        request, "expense/employee_required.html", context
    )


@router.get("/claims/list", response_class=HTMLResponse)
def expense_claims_list(
    request: Request,
    view: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    search: str | None = None,
    employee_id: str | None = None,
    approver_id: str | None = None,
    category_id: str | None = None,
    page: int | None = Query(None, ge=1),
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense claims list page."""
    if page is not None:
        offset = (page - 1) * limit
    return expense_claims_web_service.claims_list_response(
        request=request,
        auth=auth,
        db=db,
        view=view,
        status=status,
        start_date=start_date,
        end_date=end_date,
        search=search,
        employee_id=employee_id,
        approver_id=approver_id,
        category_id=category_id,
        offset=offset,
        limit=limit,
    )


@router.get("/claims/export")
def expense_claims_export(
    view: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    search: str | None = None,
    employee_id: str | None = None,
    approver_id: str | None = None,
    category_id: str | None = None,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Export filtered expense claims as CSV."""
    return expense_claims_web_service.claims_export_response(
        auth=auth,
        db=db,
        view=view,
        status=status,
        start_date=start_date,
        end_date=end_date,
        search=search,
        employee_id=employee_id,
        approver_id=approver_id,
        category_id=category_id,
    )


@router.get("/claims/{claim_id}", response_class=HTMLResponse)
def expense_claim_detail(
    request: Request,
    claim_id: str,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense claim detail page."""
    return expense_claims_web_service.claim_detail_response(
        request=request,
        auth=auth,
        db=db,
        claim_id=claim_id,
    )


@router.get("/claims/{claim_id}/items/{item_id}", response_class=HTMLResponse)
def expense_claim_item_detail(
    request: Request,
    claim_id: str,
    item_id: str,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense claim item detail page."""
    return expense_claims_web_service.claim_item_detail_response(
        request=request,
        claim_id=claim_id,
        item_id=item_id,
        auth=auth,
        db=db,
    )


@router.get("/claims/{claim_id}/items/{item_id}/receipt")
def expense_claim_item_receipt(
    claim_id: str,
    item_id: str,
    index: int = Query(default=0, ge=0),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Open receipt content for a claim item in the browser."""
    return expense_claims_web_service.claim_receipt_response(
        claim_id=claim_id,
        item_id=item_id,
        index=index,
        auth=auth,
        db=db,
    )


@router.post("/claims/{claim_id}/submit")
def submit_expense_claim(
    claim_id: str,
    auth: WebAuthContext = Depends(_require_claim_submit),
    db: Session = Depends(get_db_for_org),
):
    """Submit an expense claim for approval."""
    response = expense_claims_web_service.submit_claim_response(
        claim_id=claim_id,
        auth=auth,
        db=db,
    )
    db.commit()
    return response


@router.post("/claims/{claim_id}/comments")
def add_expense_claim_comment(
    claim_id: str,
    content: str = Form(...),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Add a comment to an expense claim."""
    response = expense_claims_web_service.add_claim_comment_response(
        claim_id=claim_id,
        content=content,
        auth=auth,
        db=db,
    )
    db.commit()
    return response


@router.post("/claims/{claim_id}/approve")
async def approve_expense_claim(
    request: Request,
    claim_id: str,
    auth: WebAuthContext = Depends(_require_claim_approve),
    db: Session = Depends(get_db_for_org),
):
    """Approve an expense claim, optionally with per-item corrections."""
    form_data = await request.form()
    response = expense_claims_web_service.approve_claim_response(
        claim_id=claim_id,
        auth=auth,
        db=db,
        form_data=form_data,
    )
    db.commit()
    return response


@router.post("/claims/{claim_id}/reject")
def reject_expense_claim(
    claim_id: str,
    reason: str | None = Form(None),
    auth: WebAuthContext = Depends(_require_claim_reject),
    db: Session = Depends(get_db_for_org),
):
    """Reject an expense claim."""
    response = expense_claims_web_service.reject_claim_response(
        claim_id=claim_id,
        reason=reason,
        auth=auth,
        db=db,
    )
    db.commit()
    return response


@router.post("/claims/{claim_id}/withdraw-approval")
def withdraw_expense_claim_approval(
    claim_id: str,
    reason: str = Form(...),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Withdraw approval from an approved, financially untouched claim."""
    response = expense_claims_web_service.withdraw_approval_response(
        claim_id=claim_id,
        reason=reason,
        auth=auth,
        db=db,
    )
    db.commit()
    return response


@router.post("/claims/{claim_id}/cancel")
def cancel_expense_claim(
    claim_id: str,
    reason: str | None = Form(None),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Cancel an expense claim."""
    response = expense_claims_web_service.cancel_claim_response(
        claim_id=claim_id,
        reason=reason,
        auth=auth,
        db=db,
    )
    db.commit()
    return response


@router.post("/claims/{claim_id}/resubmit")
def resubmit_expense_claim(
    claim_id: str,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Resubmit a rejected expense claim."""
    response = expense_claims_web_service.resubmit_claim_response(
        claim_id=claim_id,
        auth=auth,
        db=db,
    )
    db.commit()
    return response


@router.post("/claims/{claim_id}/delete")
def delete_expense_claim(
    claim_id: str,
    auth: WebAuthContext = Depends(_require_claim_delete),
    db: Session = Depends(get_db_for_org),
):
    """Delete an expense claim (DRAFT only)."""
    response = expense_claims_web_service.delete_claim_response(
        claim_id=claim_id,
        auth=auth,
        db=db,
    )
    db.commit()
    return response


@router.get("/advances", response_class=HTMLResponse)
def expense_advances(
    request: Request,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Cash advances list page."""
    context = base_context(request, auth, "Cash Advances", "advances", db=db)
    context.update(
        expense_web_service.list_context(
            db,
            str(auth.organization_id),
            status=status,
            start_date=start_date,
            end_date=end_date,
        )
    )
    return templates.TemplateResponse(request, "expense/list.html", context)


@router.get("/cards", response_class=HTMLResponse)
def expense_cards(
    request: Request,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    search: str | None = None,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Corporate cards list page."""
    context = base_context(request, auth, "Corporate Cards", "cards", db=db)
    context.update(
        expense_web_service.list_context(
            db,
            str(auth.organization_id),
            status=status,
            start_date=start_date,
            end_date=end_date,
            search=search,
        )
    )
    context["list_base_url"] = "/expense/cards"
    return templates.TemplateResponse(request, "expense/list.html", context)


@router.get("/categories", response_class=HTMLResponse)
def expense_categories(
    request: Request,
    search: str | None = None,
    is_active: str | None = None,
    page: int = Query(default=1, ge=1),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense categories page."""
    return expense_claims_web_service.categories_list_response(
        request=request,
        auth=auth,
        db=db,
        search=search,
        is_active=is_active,
        page=page,
    )


@router.get("/categories/new", response_class=HTMLResponse)
def new_expense_category_form(
    request: Request,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """New expense category form."""
    return expense_claims_web_service.new_category_form_response(
        request=request,
        auth=auth,
        db=db,
    )


@router.post("/categories/new", response_class=HTMLResponse)
async def create_expense_category(
    request: Request,
    auth: WebAuthContext = Depends(_require_category_manage),
    db: Session = Depends(get_db_for_org),
):
    """Create new expense category."""
    response = await expense_claims_web_service.create_category_response(
        request=request,
        auth=auth,
        db=db,
    )
    db.commit()
    return response


@router.get("/categories/{category_id}/edit", response_class=HTMLResponse)
def edit_expense_category_form(
    request: Request,
    category_id: str,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Edit expense category form."""
    return expense_claims_web_service.edit_category_form_response(
        request=request,
        auth=auth,
        db=db,
        category_id=category_id,
    )


@router.post("/categories/{category_id}/edit", response_class=HTMLResponse)
async def update_expense_category(
    request: Request,
    category_id: str,
    auth: WebAuthContext = Depends(_require_category_manage),
    db: Session = Depends(get_db_for_org),
):
    """Update expense category."""
    response = await expense_claims_web_service.update_category_response(
        request=request,
        auth=auth,
        db=db,
        category_id=category_id,
    )
    db.commit()
    return response


@router.post("/categories/{category_id}/delete", response_class=HTMLResponse)
def delete_expense_category(
    request: Request,
    category_id: str,
    auth: WebAuthContext = Depends(_require_category_manage),
    db: Session = Depends(get_db_for_org),
):
    """Soft delete (deactivate) an expense category."""
    response = expense_claims_web_service.delete_category_response(
        category_id=category_id,
        auth=auth,
        db=db,
    )
    db.commit()
    return response


# =============================================================================
# New Expense
# =============================================================================


@router.get("/new", response_class=HTMLResponse)
def new_expense_form(
    request: Request,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """New expense form."""
    context = base_context(request, auth, "New Expense", "expenses", db=db)
    context.update(
        expense_web_service.form_context(
            db,
            str(auth.organization_id),
        )
    )
    context["return_to"] = _safe_return_to(request)
    return templates.TemplateResponse(request, "expense/form.html", context)


@router.post("/new", response_class=HTMLResponse)
def create_expense(
    request: Request,
    expense_date: str = Form(...),
    expense_account_id: str = Form(...),
    amount: str = Form(...),
    description: str = Form(...),
    payment_method: str = Form(...),
    payment_account_id: str | None = Form(None),
    tax_code_id: str | None = Form(None),
    tax_amount: str = Form("0"),
    currency_code: str | None = Form(None),
    payee: str | None = Form(None),
    receipt_reference: str | None = Form(None),
    notes: str | None = Form(None),
    project_id: str | None = Form(None),
    ticket_id: str | None = Form(None),
    task_id: str | None = Form(None),
    cost_center_id: str | None = Form(None),
    business_unit_id: str | None = Form(None),
    return_to: str | None = Form(None),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Create new expense."""
    try:
        expense = expense_web_service.create_expense_from_form(
            db=db,
            organization_id=auth.organization_id,
            user_id=auth.user_id,
            expense_date=expense_date,
            expense_account_id=expense_account_id,
            amount=amount,
            description=description,
            payment_method=payment_method,
            payment_account_id=payment_account_id,
            tax_code_id=tax_code_id,
            tax_amount=tax_amount,
            currency_code=currency_code,
            payee=payee,
            receipt_reference=receipt_reference,
            notes=notes,
            project_id=project_id,
            ticket_id=ticket_id,
            task_id=task_id,
            cost_center_id=cost_center_id,
            business_unit_id=business_unit_id,
        )
        return RedirectResponse(f"/expense/{expense.expense_id}", status_code=303)
    except Exception:
        logger.exception("Failed to create expense")
        context = base_context(request, auth, "New Expense", "expenses", db=db)
        context.update(expense_web_service.form_context(db, str(auth.organization_id)))
        context["return_to"] = return_to or _safe_return_to(request)
        context["error"] = (
            "Unable to create expense. Please check the details and try again."
        )
        context["form_data"] = {
            "expense_date": expense_date,
            "expense_account_id": expense_account_id,
            "amount": amount,
            "description": description,
            "payment_method": payment_method,
            "payment_account_id": payment_account_id,
            "tax_code_id": tax_code_id,
            "tax_amount": tax_amount,
            "currency_code": currency_code,
            "payee": payee,
            "receipt_reference": receipt_reference,
            "notes": notes,
            "project_id": project_id,
            "ticket_id": ticket_id,
            "task_id": task_id,
            "cost_center_id": cost_center_id,
            "business_unit_id": business_unit_id,
        }
        return templates.TemplateResponse(request, "expense/form.html", context)


# =============================================================================
# Expense Reports
# =============================================================================


@router.get("/reports", response_class=HTMLResponse)
def expense_reports_hub(
    request: Request,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense reports hub page."""
    context = base_context(request, auth, "Expense Reports", "reports", db=db)
    context["report_links"] = [
        {
            "title": "Summary",
            "description": "Track overall claim counts, totals, and status distribution.",
            "href": "/expense/reports/summary",
            "icon": "document-report",
        },
        {
            "title": "By Category",
            "description": "See spend patterns across expense categories and policy areas.",
            "href": "/expense/reports/by-category",
            "icon": "tag",
        },
        {
            "title": "By Employee",
            "description": "Compare claim activity and approved amounts by employee.",
            "href": "/expense/reports/by-employee",
            "icon": "user-group",
        },
        {
            "title": "Trends",
            "description": "Review monthly expense movement and average claim patterns.",
            "href": "/expense/reports/trends",
            "icon": "trending-up",
        },
        {
            "title": "My Approvals",
            "description": "Review your approval decisions and approval workload history.",
            "href": "/expense/reports/my-approvals",
            "icon": "clipboard-check",
        },
    ]
    return templates.TemplateResponse(request, "expense/reports/index.html", context)


# =============================================================================
# Expense Detail
# =============================================================================


@router.get("/{expense_id}", response_class=HTMLResponse)
def expense_detail(
    request: Request,
    expense_id: str,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense detail page."""
    context = base_context(request, auth, "Expense Detail", "expenses")
    context.update(
        expense_web_service.detail_context(
            db,
            str(auth.organization_id),
            expense_id,
        )
    )
    return templates.TemplateResponse(request, "expense/detail.html", context)


# =============================================================================
# Edit Expense
# =============================================================================


@router.get("/{expense_id}/edit", response_class=HTMLResponse)
def edit_expense_form(
    request: Request,
    expense_id: str,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Edit expense form."""
    context = base_context(request, auth, "Edit Expense", "expenses")
    context.update(
        expense_web_service.form_context(
            db,
            str(auth.organization_id),
            expense_id=expense_id,
        )
    )
    context["return_to"] = _safe_return_to(request, f"/expense/{expense_id}")
    return templates.TemplateResponse(request, "expense/form.html", context)


# =============================================================================
# Expense Actions
# =============================================================================


@router.post("/{expense_id}/submit", response_class=HTMLResponse)
def submit_expense(
    request: Request,
    expense_id: str,
    auth: WebAuthContext = Depends(_require_claim_submit),
    db: Session = Depends(get_db_for_org),
):
    """Submit expense for approval."""
    try:
        expense_service.submit(
            db, str(auth.organization_id), expense_id, str(auth.user_id)
        )
        return RedirectResponse(
            f"/expense/{expense_id}?success=submitted", status_code=303
        )
    except ValueError as e:
        logger.warning("Failed to submit expense %s: %s", expense_id, e)
    except Exception:
        logger.exception("Failed to submit expense %s", expense_id)
    return RedirectResponse(
        f"/expense/{expense_id}?error=submit_failed", status_code=303
    )


@router.post("/{expense_id}/approve", response_class=HTMLResponse)
def approve_expense(
    request: Request,
    expense_id: str,
    auth: WebAuthContext = Depends(_require_claim_approve),
    db: Session = Depends(get_db_for_org),
):
    """Approve expense."""
    try:
        expense_service.approve(
            db, str(auth.organization_id), expense_id, str(auth.user_id)
        )
        return RedirectResponse(
            f"/expense/{expense_id}?success=approved", status_code=303
        )
    except ValueError as e:
        logger.warning("Failed to approve expense %s: %s", expense_id, e)
    except Exception:
        logger.exception("Failed to approve expense %s", expense_id)
    return RedirectResponse(
        f"/expense/{expense_id}?error=approve_failed", status_code=303
    )


@router.post("/{expense_id}/reject", response_class=HTMLResponse)
def reject_expense(
    request: Request,
    expense_id: str,
    auth: WebAuthContext = Depends(_require_claim_reject),
    db: Session = Depends(get_db_for_org),
):
    """Reject expense."""
    try:
        expense_service.reject(
            db, str(auth.organization_id), expense_id, str(auth.user_id)
        )
        return RedirectResponse(
            f"/expense/{expense_id}?success=rejected", status_code=303
        )
    except ValueError as e:
        logger.warning("Failed to reject expense %s: %s", expense_id, e)
    except Exception:
        logger.exception("Failed to reject expense %s", expense_id)
    return RedirectResponse(
        f"/expense/{expense_id}?error=reject_failed", status_code=303
    )


@router.post("/{expense_id}/post", response_class=HTMLResponse)
def post_expense(
    request: Request,
    expense_id: str,
    fiscal_period_id: str = Form(...),
    auth: WebAuthContext = Depends(_require_claim_post),
    db: Session = Depends(get_db_for_org),
):
    """Post expense to GL."""
    try:
        expense_service.post(
            db,
            str(auth.organization_id),
            expense_id,
            str(auth.user_id),
            fiscal_period_id,
        )
        return RedirectResponse(
            f"/expense/{expense_id}?success=posted", status_code=303
        )
    except ValueError as e:
        logger.warning("Failed to post expense %s: %s", expense_id, e)
    except Exception:
        logger.exception("Failed to post expense %s", expense_id)
    return RedirectResponse(f"/expense/{expense_id}?error=post_failed", status_code=303)


@router.post("/{expense_id}/void", response_class=HTMLResponse)
def void_expense(
    request: Request,
    expense_id: str,
    auth: WebAuthContext = Depends(_require_claim_post),
    db: Session = Depends(get_db_for_org),
):
    """Void expense."""
    try:
        expense_service.void(
            db, expense_id, str(auth.user_id), organization_id=str(auth.organization_id)
        )
        return RedirectResponse(
            f"/expense/{expense_id}?success=voided", status_code=303
        )
    except ValueError as e:
        logger.warning("Failed to void expense %s: %s", expense_id, e)
    except Exception:
        logger.exception("Failed to void expense %s", expense_id)
    return RedirectResponse(f"/expense/{expense_id}?error=void_failed", status_code=303)


@router.get("/reports/summary", response_class=HTMLResponse)
def expense_summary_report(
    request: Request,
    start_date: str | None = None,
    end_date: str | None = None,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense summary report page."""
    return expense_claims_web_service.expense_summary_report_response(
        request=request,
        auth=auth,
        db=db,
        start_date=start_date,
        end_date=end_date,
    )


@router.get("/reports/summary/export")
def expense_summary_export(
    start_date: str | None = None,
    end_date: str | None = None,
    auth: WebAuthContext = Depends(_require_report_export),
    db: Session = Depends(get_db_for_org),
) -> Response:
    """Export the filtered expense summary report as CSV."""
    return expense_claims_web_service.expense_summary_export_response(
        auth=auth,
        db=db,
        start_date=start_date,
        end_date=end_date,
    )


@router.get("/reports/by-category", response_class=HTMLResponse)
def expense_by_category_report(
    request: Request,
    start_date: str | None = None,
    end_date: str | None = None,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense by category report page."""
    return expense_claims_web_service.expense_by_category_report_response(
        request=request,
        auth=auth,
        db=db,
        start_date=start_date,
        end_date=end_date,
    )


@router.get("/reports/by-category/export")
def expense_by_category_export(
    start_date: str | None = None,
    end_date: str | None = None,
    auth: WebAuthContext = Depends(_require_report_export),
    db: Session = Depends(get_db_for_org),
) -> Response:
    """Export the filtered expense by category report as CSV."""
    return expense_claims_web_service.expense_by_category_export_response(
        auth=auth,
        db=db,
        start_date=start_date,
        end_date=end_date,
    )


@router.get("/reports/by-employee", response_class=HTMLResponse)
def expense_by_employee_report(
    request: Request,
    start_date: str | None = None,
    end_date: str | None = None,
    department_id: str | None = None,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense by employee report page."""
    return expense_claims_web_service.expense_by_employee_report_response(
        request=request,
        auth=auth,
        db=db,
        start_date=start_date,
        end_date=end_date,
        department_id=department_id,
    )


@router.get("/reports/by-employee/export")
def expense_by_employee_export(
    start_date: str | None = None,
    end_date: str | None = None,
    department_id: str | None = None,
    auth: WebAuthContext = Depends(_require_report_export),
    db: Session = Depends(get_db_for_org),
) -> Response:
    """Export the filtered expense by employee report as CSV."""
    return expense_claims_web_service.expense_by_employee_export_response(
        auth=auth,
        db=db,
        start_date=start_date,
        end_date=end_date,
        department_id=department_id,
    )


@router.get("/reports/trends", response_class=HTMLResponse)
def expense_trends_report(
    request: Request,
    months: int = Query(default=12, ge=3, le=24),
    start_date: str | None = None,
    end_date: str | None = None,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Expense trends report page."""
    return expense_claims_web_service.expense_trends_report_response(
        request=request,
        auth=auth,
        db=db,
        months=months,
        start_date=start_date,
        end_date=end_date,
    )


@router.get("/reports/trends/export")
def expense_trends_export(
    months: int = Query(default=12, ge=3, le=24),
    start_date: str | None = None,
    end_date: str | None = None,
    auth: WebAuthContext = Depends(_require_report_export),
    db: Session = Depends(get_db_for_org),
) -> Response:
    """Export the selected expense trends report as CSV."""
    return expense_claims_web_service.expense_trends_export_response(
        auth=auth,
        db=db,
        months=months,
        start_date=start_date,
        end_date=end_date,
    )


@router.get("/reports/my-approvals", response_class=HTMLResponse)
def my_approvals_report(
    request: Request,
    start_date: str | None = None,
    end_date: str | None = None,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Approver decisions report for the logged-in user."""
    return expense_claims_web_service.my_approvals_report_response(
        request=request,
        auth=auth,
        db=db,
        start_date=start_date,
        end_date=end_date,
    )


# =============================================================================
# Cash Advance Management
# =============================================================================


@router.get("/advances/list", response_class=HTMLResponse)
def cash_advances_list(
    request: Request,
    status: str | None = None,
    page: int = Query(default=1, ge=1),
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Cash advances list page."""
    return expense_claims_web_service.cash_advances_list_response(
        request=request,
        auth=auth,
        db=db,
        status=status,
        page=page,
    )


@router.get("/advances/{advance_id}", response_class=HTMLResponse)
def cash_advance_detail(
    request: Request,
    advance_id: str,
    auth: WebAuthContext = Depends(require_expense_access),
    db: Session = Depends(get_db_for_org),
):
    """Cash advance detail page with disburse/settle actions."""
    return expense_claims_web_service.cash_advance_detail_response(
        request=request,
        auth=auth,
        db=db,
        advance_id=advance_id,
    )


@router.post("/advances/{advance_id}/disburse", response_class=HTMLResponse)
def disburse_cash_advance(
    request: Request,
    advance_id: str,
    bank_account_id: str = Form(...),
    payment_mode: str = Form("BANK_TRANSFER"),
    payment_reference: str | None = Form(None),
    auth: WebAuthContext = Depends(_require_advance_disburse),
    db: Session = Depends(get_db_for_org),
):
    """Disburse cash advance with GL posting."""
    response = expense_claims_web_service.disburse_cash_advance_response(
        advance_id=advance_id,
        bank_account_id=bank_account_id,
        payment_mode=payment_mode,
        payment_reference=payment_reference,
        auth=auth,
        db=db,
    )
    db.commit()
    return response


@router.post("/advances/{advance_id}/settle", response_class=HTMLResponse)
def settle_cash_advance(
    request: Request,
    advance_id: str,
    claim_id: str = Form(...),
    settlement_amount: str | None = Form(None),
    auth: WebAuthContext = Depends(_require_advance_settle),
    db: Session = Depends(get_db_for_org),
):
    """Settle cash advance against expense claim."""
    response = expense_claims_web_service.settle_cash_advance_response(
        advance_id=advance_id,
        claim_id=claim_id,
        settlement_amount=settlement_amount,
        auth=auth,
        db=db,
    )
    db.commit()
    return response
