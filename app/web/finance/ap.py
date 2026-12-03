"""
AP (Accounts Payable) Web Routes.

HTML template routes for Suppliers, Invoices, Payments, Purchase Orders,
Goods Receipts, Payment Batches, and AP Aging.

Permission mapping (see scripts/seed_rbac.py for definitions):
  - Suppliers:   ap:suppliers:{read,create,update,delete}
  - Invoices:    ap:invoices:{read,create,update,submit,approve,reject,post,void}
  - Payments:    ap:payments:{read,create,update,delete,post,void,approve:tier1/2/3}
  - POs:         ap:purchase_orders:{read,create,update,delete,submit,approve,void}
  - GRN:         ap:goods_receipts:{read,create,update,approve}
  - Batches:     ap:payment_batches:{read,create,update,approve,process,export}
  - Aging:       ap:aging:read
"""

import logging

from fastapi import APIRouter, Depends, File, Query, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)
from sqlalchemy.orm import Session

from app.services.finance.ap.invoice_bulk import get_ap_invoice_bulk_service
from app.schemas.finance.ap_invoice_data_export import APInvoiceDataExportRequest
from app.services.finance.ap.web import ap_web_service
from app.services.finance.rpt.async_exports import (
    INLINE_INVOICE_EXPORT_ROW_THRESHOLD,
    get_completed_export_for_download,
    get_export_status,
    queue_background_export,
)
from app.templates import templates
from app.web.deps import (
    get_db_for_org,
    WebAuthContext,
    base_context,
    require_any_web_permission,
    require_web_permission,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ap", tags=["ap-web"])


# ═══════════════════════════════════════════════════════════════════
# AP Landing
# ═══════════════════════════════════════════════════════════════════


@router.get("", response_class=HTMLResponse)
def ap_landing(
    request: Request,
    auth: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "ap:suppliers:read",
                "ap:invoices:read",
                "ap:payments:read",
                "ap:purchase_orders:read",
                "ap:goods_receipts:read",
                "ap:payment_batches:read",
                "ap:aging:read",
            ]
        )
    ),
):
    """Accounts Payable landing page."""
    context = base_context(request, auth, "Accounts Payable", "ap")
    return templates.TemplateResponse(request, "finance/ap/index.html", context)


# ═══════════════════════════════════════════════════════════════════
# Suppliers
# ═══════════════════════════════════════════════════════════════════


@router.get("/suppliers", response_class=HTMLResponse)
def list_suppliers(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:read")),
    search: str | None = None,
    status: str | None = None,
    overdue: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    sort: str | None = None,
    sort_dir: str | None = None,
    db: Session = Depends(get_db_for_org),
):
    """Suppliers list page."""
    return ap_web_service.list_suppliers_response(
        request,
        auth,
        db,
        search,
        status,
        overdue,
        page,
        limit,
        sort,
        sort_dir,
    )


@router.get("/suppliers/search")
def supplier_search(
    q: str = Query(..., min_length=1),
    limit: int = Query(default=8, ge=1, le=20),
    auth: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "ap:suppliers:read",
                "ap:payments:read",
                "ap:payments:create",
                "ap:payments:update",
                "ap:purchase_orders:read",
                "ap:purchase_orders:create",
                "ap:purchase_orders:update",
            ]
        )
    ),
    db: Session = Depends(get_db_for_org),
):
    """Search active suppliers for typeahead/autocomplete."""
    payload = ap_web_service.supplier_typeahead(
        db=db,
        organization_id=str(auth.organization_id),
        query=q,
        limit=limit,
    )
    return JSONResponse(payload)


@router.get("/people/search")
def people_search(
    q: str = Query(..., min_length=1),
    limit: int = Query(default=25, ge=1, le=100),
    auth: WebAuthContext = Depends(
        require_any_web_permission(["ap:invoices:read", "ap:suppliers:read"])
    ),
    db: Session = Depends(get_db_for_org),
):
    """Search people by name/email for comment @mentions."""
    org_id = auth.organization_id
    if org_id is None:
        return JSONResponse({"items": []}, status_code=401)

    payload = ap_web_service.people_search(
        db=db,
        organization_id=str(org_id),
        query=q,
        limit=limit,
    )
    return JSONResponse(payload)


@router.get("/suppliers/new", response_class=HTMLResponse)
def new_supplier_form(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:create")),
    db: Session = Depends(get_db_for_org),
):
    """New supplier form page."""
    return ap_web_service.supplier_new_form_response(request, auth, db)


@router.get("/suppliers/export")
async def export_all_suppliers(
    request: Request,
    search: str = "",
    status: str = "",
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:read")),
    db: Session = Depends(get_db_for_org),
):
    """Export all suppliers matching filters to CSV."""
    return await ap_web_service.export_all_suppliers_response(auth, db, search, status)


@router.get("/suppliers/{supplier_id}", response_class=HTMLResponse)
def view_supplier(
    request: Request,
    supplier_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:read")),
    db: Session = Depends(get_db_for_org),
):
    """Supplier detail page."""
    return ap_web_service.supplier_detail_response(request, auth, db, supplier_id)


@router.get("/suppliers/{supplier_id}/edit", response_class=HTMLResponse)
def edit_supplier_form(
    request: Request,
    supplier_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:update")),
    db: Session = Depends(get_db_for_org),
):
    """Edit supplier form page."""
    return ap_web_service.supplier_edit_form_response(request, auth, db, supplier_id)


@router.post("/suppliers/new")
async def create_supplier(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:create")),
    db: Session = Depends(get_db_for_org),
):
    """Handle supplier form submission."""
    return await ap_web_service.create_supplier_response(request, auth, db)


@router.post("/suppliers/{supplier_id}/edit")
async def update_supplier(
    request: Request,
    supplier_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:update")),
    db: Session = Depends(get_db_for_org),
):
    """Handle supplier update form submission."""
    return await ap_web_service.update_supplier_response(request, auth, db, supplier_id)


@router.post("/suppliers/{supplier_id}/delete")
def delete_supplier(
    request: Request,
    supplier_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:delete")),
    db: Session = Depends(get_db_for_org),
):
    """Delete a supplier."""
    return ap_web_service.delete_supplier_response(request, auth, db, supplier_id)


# ═══════════════════════════════════════════════════════════════════
# Bulk Actions - Suppliers
# ═══════════════════════════════════════════════════════════════════


@router.post("/suppliers/bulk-delete")
async def bulk_delete_suppliers(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:delete")),
    db: Session = Depends(get_db_for_org),
):
    """Bulk delete suppliers."""
    return await ap_web_service.bulk_delete_suppliers_response(request, auth, db)


@router.post("/suppliers/bulk-export")
async def bulk_export_suppliers(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:read")),
    db: Session = Depends(get_db_for_org),
):
    """Export selected suppliers to CSV."""
    return await ap_web_service.bulk_export_suppliers_response(request, auth, db)


@router.post("/suppliers/bulk-activate")
async def bulk_activate_suppliers(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:update")),
    db: Session = Depends(get_db_for_org),
):
    """Bulk activate suppliers."""
    return await ap_web_service.bulk_activate_suppliers_response(request, auth, db)


@router.post("/suppliers/bulk-deactivate")
async def bulk_deactivate_suppliers(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:update")),
    db: Session = Depends(get_db_for_org),
):
    """Bulk deactivate suppliers."""
    return await ap_web_service.bulk_deactivate_suppliers_response(request, auth, db)


# ═══════════════════════════════════════════════════════════════════
# Invoices
# ═══════════════════════════════════════════════════════════════════


@router.get("/invoices", response_class=HTMLResponse)
def list_invoices(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:read")),
    search: str | None = None,
    supplier_id: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    sort: str | None = None,
    sort_dir: str | None = None,
    db: Session = Depends(get_db_for_org),
):
    """AP invoices list page."""
    return ap_web_service.list_invoices_response(
        request=request,
        auth=auth,
        search=search,
        supplier_id=supplier_id,
        status=status,
        start_date=start_date,
        end_date=end_date,
        page=page,
        limit=limit,
        db=db,
        sort=sort,
        sort_dir=sort_dir,
    )


@router.get("/invoices/new", response_class=HTMLResponse)
def new_invoice_form(
    request: Request,
    supplier_id: str | None = None,
    po_id: str | None = None,
    duplicate_from: str | None = Query(None),
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:create")),
    db: Session = Depends(get_db_for_org),
):
    """New AP invoice form page."""
    return ap_web_service.invoice_new_form_response(
        request, auth, supplier_id, po_id, db, duplicate_from=duplicate_from
    )


@router.get("/credit-notes", response_class=HTMLResponse)
def list_supplier_credit_notes(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:read")),
    search: str | None = None,
    supplier_id: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    sort: str | None = None,
    sort_dir: str | None = None,
    db: Session = Depends(get_db_for_org),
):
    """Supplier credit notes list page (AP credit notes / purchase returns)."""
    return ap_web_service.list_credit_notes_response(
        request=request,
        auth=auth,
        search=search,
        supplier_id=supplier_id,
        status=status,
        start_date=start_date,
        end_date=end_date,
        page=page,
        limit=limit,
        db=db,
        sort=sort,
        sort_dir=sort_dir,
    )


@router.get("/credit-notes/new", response_class=HTMLResponse)
def new_supplier_credit_note_form(
    request: Request,
    supplier_id: str | None = None,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:create")),
    db: Session = Depends(get_db_for_org),
):
    """New supplier credit note form (reuses the AP invoice form)."""
    return ap_web_service.credit_note_new_form_response(request, auth, supplier_id, db)


@router.post("/invoices/new")
async def create_invoice(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:create")),
    db: Session = Depends(get_db_for_org),
):
    """Handle AP invoice form submission."""
    return await ap_web_service.create_invoice_response(request, auth, db)


@router.get("/invoices/export")
async def export_all_ap_invoices(
    request: Request,
    search: str = "",
    status: str = "",
    supplier_id: str = "",
    start_date: str = "",
    end_date: str = "",
    format: str = "xlsx",
    invoice_type: str = "",
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:read")),
    db: Session = Depends(get_db_for_org),
):
    """Export all AP invoices matching filters."""
    return await ap_web_service.export_all_invoices_response(
        auth,
        db,
        search,
        status,
        start_date,
        end_date,
        supplier_id,
        format,
        invoice_type,
    )


@router.post("/invoices/bank-upload-export", include_in_schema=False)
@router.post("/invoices/data-upload-export")
def export_ap_invoice_data_upload(
    payload: APInvoiceDataExportRequest,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:read")),
    db: Session = Depends(get_db_for_org),
) -> Response:
    """Download a data spreadsheet for filtered or selected invoices."""
    return ap_web_service.export_invoice_data_upload_response(auth, db, payload)


@router.post("/invoices/export")
async def queue_ap_invoices_export(
    search: str = "",
    status: str = "",
    supplier_id: str = "",
    start_date: str = "",
    end_date: str = "",
    format: str = "xlsx",
    invoice_type: str = "",
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:read")),
    db: Session = Depends(get_db_for_org),
) -> Response:
    """Export small filtered sets inline; queue larger AP invoice sets."""
    invoice_service = get_ap_invoice_bulk_service(
        db, auth.organization_id, auth.user_id
    )
    filters = {"supplier_id": supplier_id, "invoice_type": invoice_type}
    if (
        invoice_service.count_export_rows(search, status, start_date, end_date, filters)
        <= INLINE_INVOICE_EXPORT_ROW_THRESHOLD
    ):
        return await invoice_service.export_all(
            search, status, start_date, end_date, filters, format=format
        )

    instance = queue_background_export(
        db,
        auth.organization_id,
        auth.user_id,
        report_code="AP_INVOICES",
        parameters={
            "search": search,
            "status": status,
            "supplier_id": supplier_id,
            "start_date": start_date,
            "end_date": end_date,
            "invoice_type": invoice_type,
        },
        output_format=format,
    )
    return JSONResponse(
        {
            "message": (
                "AP Invoices export is processing. "
                "You will be notified when it is ready."
            ),
            "instance_id": str(instance.instance_id),
            "status_url": (
                f"/finance/ap/invoices/exports/{instance.instance_id}/status"
            ),
        },
        status_code=202,
    )


@router.get("/invoices/exports/{instance_id}/download")
def download_ap_invoices_export(
    instance_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:read")),
    db: Session = Depends(get_db_for_org),
) -> Response:
    """Download a completed queued AP Invoices export."""
    body, filename, media_type, content_length = get_completed_export_for_download(
        db,
        auth.organization_id,
        auth.user_id,
        instance_id,
        report_code="AP_INVOICES",
    )
    if hasattr(body, "__fspath__"):
        return FileResponse(
            body,
            filename=filename,
            media_type=media_type,
            headers={
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    return StreamingResponse(body, media_type=media_type, headers=headers)


@router.get("/invoices/exports/{instance_id}/status")
def status_ap_invoices_export(
    instance_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:read")),
    db: Session = Depends(get_db_for_org),
) -> JSONResponse:
    """Poll the status of a queued AP Invoices export."""
    return JSONResponse(
        get_export_status(
            db,
            auth.organization_id,
            auth.user_id,
            instance_id,
            report_code="AP_INVOICES",
        )
    )


@router.get("/invoices/{invoice_id}", response_class=HTMLResponse)
def view_invoice(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:read")),
    db: Session = Depends(get_db_for_org),
):
    """AP invoice detail page."""
    return ap_web_service.invoice_detail_response(request, auth, db, invoice_id)


@router.get("/invoices/{invoice_id}/edit", response_class=HTMLResponse)
def edit_invoice_form(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:update")),
    db: Session = Depends(get_db_for_org),
):
    """Edit AP invoice form page."""
    return ap_web_service.invoice_edit_form_response(request, auth, db, invoice_id)


@router.post("/invoices/{invoice_id}/edit")
async def update_invoice(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:update")),
    db: Session = Depends(get_db_for_org),
):
    """Handle AP invoice update form submission."""
    return await ap_web_service.update_invoice_response(request, auth, db, invoice_id)


@router.post("/invoices/{invoice_id}/submit")
def submit_invoice(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:submit")),
    db: Session = Depends(get_db_for_org),
):
    """Submit AP invoice for approval."""
    return ap_web_service.submit_invoice_response(request, auth, db, invoice_id)


@router.post("/invoices/{invoice_id}/approve")
def approve_invoice(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:approve")),
    db: Session = Depends(get_db_for_org),
):
    """Approve AP invoice."""
    return ap_web_service.approve_invoice_response(request, auth, db, invoice_id)


@router.get("/invoices/{invoice_id}/reject", response_class=HTMLResponse)
def reject_invoice_form(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:reject")),
    db: Session = Depends(get_db_for_org),
):
    """AP invoice rejection form page."""
    return ap_web_service.reject_invoice_form_response(request, auth, db, invoice_id)


@router.post("/invoices/{invoice_id}/reject")
async def reject_invoice(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:reject")),
    db: Session = Depends(get_db_for_org),
):
    """Reject AP invoice."""
    return await ap_web_service.reject_invoice_response(request, auth, db, invoice_id)


@router.post("/invoices/{invoice_id}/post")
def post_invoice(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:post")),
    db: Session = Depends(get_db_for_org),
):
    """Post AP invoice to general ledger."""
    return ap_web_service.post_invoice_response(request, auth, db, invoice_id)


@router.post("/invoices/{invoice_id}/void")
def void_invoice(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:void")),
    db: Session = Depends(get_db_for_org),
):
    """Void an AP invoice."""
    return ap_web_service.void_invoice_response(request, auth, db, invoice_id)


@router.post("/invoices/{invoice_id}/comments")
async def add_invoice_comment(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:read")),
    db: Session = Depends(get_db_for_org),
):
    """Append an internal comment to an AP invoice."""
    return await ap_web_service.add_invoice_comment_response(
        request, auth, db, invoice_id
    )


@router.post("/invoices/{invoice_id}/delete")
def delete_invoice(
    request: Request,
    invoice_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:update")),
    db: Session = Depends(get_db_for_org),
):
    """Delete an AP invoice."""
    return ap_web_service.delete_invoice_response(request, auth, db, invoice_id)


# ═══════════════════════════════════════════════════════════════════
# Bulk Actions - Invoices
# ═══════════════════════════════════════════════════════════════════


@router.post("/invoices/bulk-delete")
async def bulk_delete_invoices(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:update")),
    db: Session = Depends(get_db_for_org),
):
    """Bulk delete AP invoices (only DRAFT status)."""
    return await ap_web_service.bulk_delete_invoices_response(request, auth, db)


@router.post("/invoices/bulk-export")
async def bulk_export_invoices(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:read")),
    db: Session = Depends(get_db_for_org),
):
    """Export selected AP invoices."""
    return await ap_web_service.bulk_export_invoices_response(request, auth, db)


@router.post("/invoices/bulk-approve")
async def bulk_approve_invoices(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:approve")),
    db: Session = Depends(get_db_for_org),
):
    """Bulk approve AP invoices (from SUBMITTED status)."""
    return await ap_web_service.bulk_approve_invoices_response(request, auth, db)


@router.post("/invoices/bulk-post")
async def bulk_post_invoices(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:post")),
    db: Session = Depends(get_db_for_org),
):
    """Bulk post AP invoices to General Ledger (from APPROVED status)."""
    return await ap_web_service.bulk_post_invoices_response(request, auth, db)


# ═══════════════════════════════════════════════════════════════════
# Payments
# ═══════════════════════════════════════════════════════════════════


@router.get("/payments", response_class=HTMLResponse)
def list_payments(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:read")),
    search: str | None = None,
    supplier_id: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    sort: str | None = None,
    sort_dir: str | None = None,
    db: Session = Depends(get_db_for_org),
):
    """AP payments list page."""
    return ap_web_service.list_payments_response(
        request=request,
        auth=auth,
        search=search,
        supplier_id=supplier_id,
        status=status,
        start_date=start_date,
        end_date=end_date,
        page=page,
        limit=limit,
        db=db,
        sort=sort,
        sort_dir=sort_dir,
    )


@router.get("/payments/new", response_class=HTMLResponse)
def new_payment_form(
    request: Request,
    invoice_id: str | None = Query(None),
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:create")),
    db: Session = Depends(get_db_for_org),
):
    """New AP payment form page."""
    return ap_web_service.payment_new_form_response(
        request, auth, db, invoice_id=invoice_id
    )


@router.get("/payments/export")
async def export_all_ap_payments(
    request: Request,
    search: str = "",
    status: str = "",
    supplier_id: str = "",
    start_date: str = "",
    end_date: str = "",
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:read")),
    db: Session = Depends(get_db_for_org),
):
    """Export all AP payments matching filters to CSV."""
    return await ap_web_service.export_all_payments_response(
        auth, db, search, status, start_date, end_date, supplier_id
    )


@router.post("/payments/export")
def queue_ap_payments_export(
    search: str = "",
    status: str = "",
    supplier_id: str = "",
    start_date: str = "",
    end_date: str = "",
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:read")),
    db: Session = Depends(get_db_for_org),
) -> JSONResponse:
    """Queue all AP payments matching filters for CSV export."""
    instance = queue_background_export(
        db,
        auth.organization_id,
        auth.user_id,
        report_code="AP_PAYMENTS",
        parameters={
            "search": search,
            "status": status,
            "supplier_id": supplier_id,
            "start_date": start_date,
            "end_date": end_date,
        },
        output_format="CSV",
    )
    return JSONResponse(
        {
            "message": (
                "AP Payments export is processing. "
                "You will be notified when it is ready."
            ),
            "instance_id": str(instance.instance_id),
            "status_url": (
                f"/finance/ap/payments/exports/{instance.instance_id}/status"
            ),
        },
        status_code=202,
    )


@router.get("/payments/exports/{instance_id}/download")
def download_ap_payments_export(
    instance_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:read")),
    db: Session = Depends(get_db_for_org),
) -> Response:
    """Download a completed queued AP Payments export."""
    body, filename, media_type, content_length = get_completed_export_for_download(
        db,
        auth.organization_id,
        auth.user_id,
        instance_id,
        report_code="AP_PAYMENTS",
    )
    if hasattr(body, "__fspath__"):
        return FileResponse(body, filename=filename, media_type=media_type)
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    return StreamingResponse(body, media_type=media_type, headers=headers)


@router.get("/payments/exports/{instance_id}/status")
def status_ap_payments_export(
    instance_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:read")),
    db: Session = Depends(get_db_for_org),
) -> JSONResponse:
    """Poll the status of a queued AP Payments export."""
    return JSONResponse(
        get_export_status(
            db,
            auth.organization_id,
            auth.user_id,
            instance_id,
            report_code="AP_PAYMENTS",
        )
    )


@router.get("/payments/{payment_id}", response_class=HTMLResponse)
def view_payment(
    request: Request,
    payment_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:read")),
    db: Session = Depends(get_db_for_org),
):
    """AP payment detail page."""
    return ap_web_service.payment_detail_response(request, auth, db, payment_id)


@router.post("/payments/new")
async def create_payment(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:create")),
    db: Session = Depends(get_db_for_org),
):
    """Handle AP payment form submission."""
    return await ap_web_service.create_payment_response(request, auth, db)


@router.get("/payments/{payment_id}/edit", response_class=HTMLResponse)
def edit_payment_form(
    request: Request,
    payment_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:update")),
    db: Session = Depends(get_db_for_org),
):
    """Edit AP payment form page."""
    return ap_web_service.payment_edit_form_response(request, auth, db, payment_id)


@router.post("/payments/{payment_id}/edit")
async def update_payment(
    request: Request,
    payment_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:update")),
    db: Session = Depends(get_db_for_org),
):
    """Handle AP payment update form submission."""
    return await ap_web_service.update_payment_response(request, auth, db, payment_id)


@router.post("/payments/{payment_id}/approve")
def approve_payment(
    request: Request,
    payment_id: str,
    auth: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "ap:payments:approve:tier1",
                "ap:payments:approve:tier2",
                "ap:payments:approve:tier3",
            ]
        )
    ),
    db: Session = Depends(get_db_for_org),
):
    """Approve AP payment."""
    return ap_web_service.approve_payment_response(request, auth, db, payment_id)


@router.post("/payments/{payment_id}/post")
def post_payment(
    request: Request,
    payment_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:post")),
    db: Session = Depends(get_db_for_org),
):
    """Post AP payment to general ledger."""
    return ap_web_service.post_payment_response(request, auth, db, payment_id)


@router.post("/payments/{payment_id}/void")
def void_payment(
    request: Request,
    payment_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:void")),
    db: Session = Depends(get_db_for_org),
):
    """Void an AP payment."""
    return ap_web_service.void_payment_response(request, auth, db, payment_id)


@router.post("/payments/{payment_id}/delete")
def delete_payment(
    request: Request,
    payment_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:delete")),
    db: Session = Depends(get_db_for_org),
):
    """Delete an AP payment."""
    return ap_web_service.delete_payment_response(request, auth, db, payment_id)


# ═══════════════════════════════════════════════════════════════════
# Bulk Actions - Payments
# ═══════════════════════════════════════════════════════════════════


@router.post("/payments/bulk-delete")
async def bulk_delete_payments(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:delete")),
    db: Session = Depends(get_db_for_org),
):
    """Bulk delete AP payments (only DRAFT status)."""
    return await ap_web_service.bulk_delete_payments_response(request, auth, db)


@router.post("/payments/bulk-export")
async def bulk_export_payments(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:read")),
    db: Session = Depends(get_db_for_org),
):
    """Export selected AP payments to CSV."""
    return await ap_web_service.bulk_export_payments_response(request, auth, db)


# ═══════════════════════════════════════════════════════════════════
# Payment Batches
# ═══════════════════════════════════════════════════════════════════


@router.get("/payment-batches", response_class=HTMLResponse)
def list_payment_batches(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:payment_batches:read")),
    status: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    db: Session = Depends(get_db_for_org),
):
    """Payment batches list page."""
    return ap_web_service.list_payment_batches_response(
        request=request, auth=auth, status=status, page=page, limit=limit, db=db
    )


@router.get("/payment-batches/new", response_class=HTMLResponse)
def new_payment_batch_form(
    request: Request,
    search: str | None = None,
    supplier_id: str | None = None,
    auth: WebAuthContext = Depends(require_web_permission("ap:payment_batches:create")),
    db: Session = Depends(get_db_for_org),
):
    """New payment batch form page."""
    return ap_web_service.payment_batch_new_form_response(
        request,
        auth,
        db,
        search=search,
        supplier_id=supplier_id,
    )


@router.post("/payment-batches/new")
async def create_payment_batch(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:payment_batches:create")),
    db: Session = Depends(get_db_for_org),
):
    """Handle payment batch form submission."""
    return await ap_web_service.create_payment_batch_response(request, auth, db)


@router.get("/payment-batches/{batch_id}/download-bank-file")
def download_batch_bank_file(
    request: Request,
    batch_id: str,
    bank_format: str = Query(default="zenith"),
    auth: WebAuthContext = Depends(require_web_permission("ap:payment_batches:read")),
    db: Session = Depends(get_db_for_org),
):
    """Download bank upload file for a payment batch."""
    return ap_web_service.download_batch_bank_file_response(
        request, auth, db, batch_id, bank_format=bank_format
    )


# ═══════════════════════════════════════════════════════════════════
# Purchase Orders
# ═══════════════════════════════════════════════════════════════════


@router.get("/purchase-orders", response_class=HTMLResponse)
def list_purchase_orders(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:purchase_orders:read")),
    search: str | None = None,
    supplier_id: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    db: Session = Depends(get_db_for_org),
):
    """Purchase orders list page."""
    return ap_web_service.list_purchase_orders_response(
        request=request,
        auth=auth,
        search=search,
        supplier_id=supplier_id,
        status=status,
        start_date=start_date,
        end_date=end_date,
        page=page,
        limit=limit,
        db=db,
    )


@router.get("/purchase-orders/new", response_class=HTMLResponse)
def new_purchase_order_form(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:purchase_orders:create")),
    db: Session = Depends(get_db_for_org),
):
    """New purchase order form page."""
    return ap_web_service.purchase_order_new_form_response(request, auth, db)


@router.get("/purchase-orders/{po_id}", response_class=HTMLResponse)
def view_purchase_order(
    request: Request,
    po_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:purchase_orders:read")),
    db: Session = Depends(get_db_for_org),
):
    """Purchase order detail page."""
    return ap_web_service.purchase_order_detail_response(request, auth, db, po_id)


@router.get("/purchase-orders/{po_id}/edit", response_class=HTMLResponse)
def edit_purchase_order_form(
    request: Request,
    po_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:purchase_orders:update")),
    db: Session = Depends(get_db_for_org),
):
    """Edit purchase order form page."""
    return ap_web_service.purchase_order_edit_form_response(request, auth, db, po_id)


@router.post("/purchase-orders/new")
async def create_purchase_order(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:purchase_orders:create")),
    db: Session = Depends(get_db_for_org),
):
    """Handle purchase order form submission."""
    return await ap_web_service.create_purchase_order_response(request, auth, db)


@router.post("/purchase-orders/{po_id}/edit")
async def update_purchase_order(
    request: Request,
    po_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:purchase_orders:update")),
    db: Session = Depends(get_db_for_org),
):
    """Handle purchase order edit form submission."""
    return await ap_web_service.update_purchase_order_response(request, auth, db, po_id)


@router.post("/purchase-orders/{po_id}/delete")
def delete_purchase_order(
    request: Request,
    po_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:purchase_orders:delete")),
    db: Session = Depends(get_db_for_org),
):
    """Handle purchase order deletion."""
    return ap_web_service.delete_purchase_order_response(request, auth, db, po_id)


@router.post("/purchase-orders/{po_id}/submit")
def submit_purchase_order(
    request: Request,
    po_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:purchase_orders:submit")),
    db: Session = Depends(get_db_for_org),
):
    """Submit purchase order for approval."""
    return ap_web_service.submit_purchase_order_response(request, auth, db, po_id)


@router.post("/purchase-orders/{po_id}/approve")
def approve_purchase_order(
    request: Request,
    po_id: str,
    auth: WebAuthContext = Depends(
        require_web_permission("ap:purchase_orders:approve")
    ),
    db: Session = Depends(get_db_for_org),
):
    """Approve purchase order."""
    return ap_web_service.approve_purchase_order_response(request, auth, db, po_id)


@router.post("/purchase-orders/{po_id}/cancel")
def cancel_purchase_order(
    request: Request,
    po_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:purchase_orders:void")),
    db: Session = Depends(get_db_for_org),
):
    """Cancel purchase order."""
    return ap_web_service.cancel_purchase_order_response(request, auth, db, po_id)


# ═══════════════════════════════════════════════════════════════════
# Goods Receipts
# ═══════════════════════════════════════════════════════════════════


@router.get("/goods-receipts", response_class=HTMLResponse)
def list_goods_receipts(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:goods_receipts:read")),
    search: str | None = None,
    supplier_id: str | None = None,
    po_id: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    db: Session = Depends(get_db_for_org),
):
    """Goods receipts list page."""
    return ap_web_service.list_goods_receipts_response(
        request=request,
        auth=auth,
        search=search,
        supplier_id=supplier_id,
        po_id=po_id,
        status=status,
        start_date=start_date,
        end_date=end_date,
        page=page,
        limit=limit,
        db=db,
    )


@router.get("/goods-receipts/new", response_class=HTMLResponse)
def new_goods_receipt_form(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:goods_receipts:create")),
    po_id: str | None = None,
    db: Session = Depends(get_db_for_org),
):
    """New goods receipt form page."""
    return ap_web_service.goods_receipt_new_form_response(request, auth, po_id, db)


@router.get("/goods-receipts/{receipt_id}", response_class=HTMLResponse)
def view_goods_receipt(
    request: Request,
    receipt_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:goods_receipts:read")),
    db: Session = Depends(get_db_for_org),
):
    """Goods receipt detail page."""
    return ap_web_service.goods_receipt_detail_response(request, auth, db, receipt_id)


@router.post("/goods-receipts/new")
async def create_goods_receipt(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:goods_receipts:create")),
    db: Session = Depends(get_db_for_org),
):
    """Handle goods receipt form submission."""
    return await ap_web_service.create_goods_receipt_response(request, auth, db)


@router.post("/goods-receipts/{receipt_id}/inspect")
def start_inspection(
    request: Request,
    receipt_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:goods_receipts:update")),
    db: Session = Depends(get_db_for_org),
):
    """Start inspection on goods receipt."""
    return ap_web_service.start_inspection_response(request, auth, db, receipt_id)


@router.post("/goods-receipts/{receipt_id}/accept")
def accept_all(
    request: Request,
    receipt_id: str,
    auth: WebAuthContext = Depends(require_web_permission("ap:goods_receipts:approve")),
    db: Session = Depends(get_db_for_org),
):
    """Accept all items on goods receipt."""
    return ap_web_service.accept_all_response(request, auth, db, receipt_id)


# ═══════════════════════════════════════════════════════════════════
# AP Aging Report
# ═══════════════════════════════════════════════════════════════════


@router.get("/aging", response_class=HTMLResponse)
def aging_report(
    request: Request,
    auth: WebAuthContext = Depends(require_web_permission("ap:aging:read")),
    as_of_date: str | None = None,
    supplier_id: str | None = None,
    db: Session = Depends(get_db_for_org),
):
    """AP aging report page."""
    return ap_web_service.aging_report_response(
        request, auth, as_of_date, supplier_id, db
    )


# ═══════════════════════════════════════════════════════════════════
# Attachments (require read access on the parent entity type)
# ═══════════════════════════════════════════════════════════════════


@router.post("/invoices/{invoice_id}/attachments")
async def upload_invoice_attachment(
    request: Request,
    invoice_id: str,
    file: UploadFile = File(...),
    description: str | None = None,
    auth: WebAuthContext = Depends(require_web_permission("ap:invoices:update")),
    db: Session = Depends(get_db_for_org),
):
    """Upload an attachment for a supplier invoice."""
    return await ap_web_service.upload_invoice_attachment_response(
        request,
        invoice_id,
        file,
        description,
        auth,
        db,
    )


@router.post("/purchase-orders/{po_id}/attachments")
async def upload_po_attachment(
    po_id: str,
    file: UploadFile = File(...),
    description: str | None = None,
    auth: WebAuthContext = Depends(require_web_permission("ap:purchase_orders:update")),
    db: Session = Depends(get_db_for_org),
):
    """Upload an attachment for a purchase order."""
    return await ap_web_service.upload_po_attachment_response(
        po_id,
        file,
        description,
        auth,
        db,
    )


@router.post("/goods-receipts/{receipt_id}/attachments")
async def upload_goods_receipt_attachment(
    receipt_id: str,
    file: UploadFile = File(...),
    description: str | None = None,
    auth: WebAuthContext = Depends(require_web_permission("ap:goods_receipts:update")),
    db: Session = Depends(get_db_for_org),
):
    """Upload an attachment for a goods receipt."""
    return await ap_web_service.upload_goods_receipt_attachment_response(
        receipt_id,
        file,
        description,
        auth,
        db,
    )


@router.post("/payments/{payment_id}/attachments")
async def upload_payment_attachment(
    payment_id: str,
    file: UploadFile = File(...),
    description: str | None = None,
    auth: WebAuthContext = Depends(require_web_permission("ap:payments:update")),
    db: Session = Depends(get_db_for_org),
):
    """Upload an attachment for a supplier payment."""
    return await ap_web_service.upload_payment_attachment_response(
        payment_id,
        file,
        description,
        auth,
        db,
    )


@router.post("/suppliers/{supplier_id}/attachments")
async def upload_supplier_attachment(
    supplier_id: str,
    file: UploadFile = File(...),
    description: str | None = None,
    auth: WebAuthContext = Depends(require_web_permission("ap:suppliers:update")),
    db: Session = Depends(get_db_for_org),
):
    """Upload an attachment for a supplier."""
    return await ap_web_service.upload_supplier_attachment_response(
        supplier_id,
        file,
        description,
        auth,
        db,
    )


@router.get("/attachments/{attachment_id}/download")
def download_attachment(
    attachment_id: str,
    auth: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "ap:invoices:read",
                "ap:suppliers:read",
                "ap:payments:read",
                "ap:purchase_orders:read",
                "ap:goods_receipts:read",
            ]
        )
    ),
    db: Session = Depends(get_db_for_org),
):
    """Download an attachment file."""
    return ap_web_service.download_attachment_response(attachment_id, auth, db)


@router.post("/attachments/{attachment_id}/delete")
def delete_attachment(
    attachment_id: str,
    auth: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "ap:invoices:update",
                "ap:suppliers:update",
                "ap:payments:update",
                "ap:purchase_orders:update",
                "ap:goods_receipts:update",
            ]
        )
    ),
    db: Session = Depends(get_db_for_org),
):
    """Delete an attachment."""
    return ap_web_service.delete_attachment_response(attachment_id, auth, db)
