"""
INV (Inventory) Web Routes for Operations Module.

HTML template routes for Items and Inventory Transactions.
"""

import logging

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.finance.ap.invoice_inventory_receipt_approval import (
    InvoiceInventoryReceiptApproval,
    InvoiceInventoryReceiptApprovalStatus,
)
from app.services.finance.ap.web import ap_web_service
from app.services.inventory.material_request_web import MaterialRequestWebService
from app.services.inventory.import_web import inventory_import_web_service
from app.services.inventory.return_web import InventoryReturnWebService
from app.services.inventory.web import inv_web_service
from app.services.operations.inv_web import operations_inv_web_service
from app.templates import templates
from app.web.deps import (
    get_db_for_org,
    WebAuthContext,
    base_context,
    require_any_web_permission,
    require_inventory_access,
    require_web_permission,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/inventory", tags=["inventory-web"])


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def inventory_index(
    request: Request,
    reorder_status: str | None = Query(default=None),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Inventory landing page."""
    context = base_context(request, auth, "Inventory", "inventory", db=db)
    context["show_reorder_dashboard"] = False
    if auth.has_permission("inventory:dashboard") and auth.has_permission(
        "inventory:stock:read"
    ):
        context.update(
            inv_web_service.dashboard_context(
                db,
                str(auth.organization_id),
                reorder_status=reorder_status,
            )
        )
    if auth.has_permission("inventory:receipt_approvals:read"):
        context["pending_receipt_approval_count"] = (
            db.scalar(
                select(func.count())
                .select_from(InvoiceInventoryReceiptApproval)
                .where(
                    InvoiceInventoryReceiptApproval.organization_id
                    == auth.organization_id,
                    InvoiceInventoryReceiptApproval.status
                    == InvoiceInventoryReceiptApprovalStatus.PENDING,
                )
            )
            or 0
        )
    return templates.TemplateResponse(request, "inventory/index.html", context)


@router.get("/quick-entry", response_class=HTMLResponse)
@router.get("/quick-entry/", response_class=HTMLResponse)
def inventory_quick_entry(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Inventory quick entry landing page."""
    context = base_context(request, auth, "Quick Entry", "quick-entry", db=db)
    return templates.TemplateResponse(request, "inventory/quick_entry.html", context)


@router.get("/import", response_class=HTMLResponse)
def inventory_import_dashboard(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
):
    """Inventory import dashboard page."""
    return inventory_import_web_service.dashboard_response(request, auth)


@router.get("/receipt-approvals", response_class=HTMLResponse)
def list_receipt_approvals(
    request: Request,
    status: str | None = "PENDING",
    auth: WebAuthContext = Depends(
        require_web_permission("inventory:receipt_approvals:read")
    ),
    db: Session = Depends(get_db_for_org),
):
    """Store receipt approval queue."""
    return ap_web_service.receipt_approvals_response(request, auth, db, status)


@router.get("/receipt-approvals/{approval_id}", response_class=HTMLResponse)
def view_receipt_approval(
    request: Request,
    approval_id: str,
    auth: WebAuthContext = Depends(
        require_web_permission("inventory:receipt_approvals:read")
    ),
    db: Session = Depends(get_db_for_org),
):
    """Store receipt approval detail."""
    return ap_web_service.receipt_approval_detail_response(
        request, auth, db, approval_id
    )


@router.post("/receipt-approvals/{approval_id}/approve")
async def approve_receipt_approval(
    request: Request,
    approval_id: str,
    auth: WebAuthContext = Depends(
        require_web_permission("inventory:receipt_approvals:approve")
    ),
    db: Session = Depends(get_db_for_org),
):
    """Approve a pending AP invoice stock receipt."""
    return await ap_web_service.approve_receipt_approval_response(
        request, auth, db, approval_id
    )


@router.post("/receipt-approvals/{approval_id}/reject")
async def reject_receipt_approval(
    request: Request,
    approval_id: str,
    auth: WebAuthContext = Depends(
        require_web_permission("inventory:receipt_approvals:reject")
    ),
    db: Session = Depends(get_db_for_org),
):
    """Reject a pending AP invoice stock receipt."""
    return await ap_web_service.reject_receipt_approval_response(
        request, auth, db, approval_id
    )


@router.get("/import/{entity_type}", response_class=HTMLResponse)
def inventory_import_form(
    request: Request,
    entity_type: str,
    auth: WebAuthContext = Depends(require_inventory_access),
):
    """Inventory import form for a supported entity type."""
    return inventory_import_web_service.import_form_response(request, auth, entity_type)


@router.post("/import/{entity_type}/preview", response_class=JSONResponse)
async def inventory_import_preview(
    request: Request,
    entity_type: str,
    file: UploadFile = File(...),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Preview inventory import with validation and column mapping."""
    return await inventory_import_web_service.preview_response(
        request=request,
        auth=auth,
        db=db,
        entity_type=entity_type,
        file=file,
    )


@router.post("/import/{entity_type}", response_class=JSONResponse)
async def inventory_execute_import(
    request: Request,
    entity_type: str,
    file: UploadFile = File(...),
    skip_duplicates: str | None = Form(default=None),
    dry_run: str | None = Form(default=None),
    column_mapping: str | None = Form(default=None),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Execute inventory import operation."""
    return await inventory_import_web_service.execute_response(
        request=request,
        auth=auth,
        db=db,
        entity_type=entity_type,
        file=file,
        skip_duplicates=skip_duplicates,
        dry_run=dry_run,
        column_mapping=column_mapping,
    )


@router.get("/items", response_class=HTMLResponse)
def list_items(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    search: str | None = None,
    category: str | None = None,
    status: str | None = None,
    item_type: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    db: Session = Depends(get_db_for_org),
):
    """Items list page."""
    return inv_web_service.list_items_response(
        request, auth, search, category, status, item_type, page, limit, db
    )


@router.get("/items/new", response_class=HTMLResponse)
def new_item_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New inventory item form page."""
    return inv_web_service.item_new_form_response(request, auth, db)


@router.post("/items/new")
def create_item(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    item_code: str = Form(...),
    item_name: str = Form(...),
    category_id: str = Form(...),
    item_type: str = Form(default="INVENTORY"),
    base_uom: str = Form(default="EACH"),
    purchase_uom: str | None = Form(default=None),
    sales_uom: str | None = Form(default=None),
    costing_method: str = Form(default="WEIGHTED_AVERAGE"),
    currency_code: str | None = Form(default=None),
    standard_cost: str | None = Form(default=None),
    list_price: str | None = Form(default=None),
    reorder_point: str | None = Form(default=None),
    reorder_quantity: str | None = Form(default=None),
    minimum_stock: str | None = Form(default=None),
    maximum_stock: str | None = Form(default=None),
    lead_time_days: str | None = Form(default=None),
    description: str | None = Form(default=None),
    track_inventory: str | None = Form(default=None),
    track_lots: str | None = Form(default=None),
    track_serial_numbers: str | None = Form(default=None),
    is_purchaseable: str | None = Form(default=None),
    is_saleable: str | None = Form(default=None),
    db: Session = Depends(get_db_for_org),
):
    """Create a new inventory item."""
    # HTML checkboxes send nothing when unchecked, so we check for presence
    return inv_web_service.create_item_response(
        request,
        auth,
        item_code,
        item_name,
        category_id,
        item_type,
        base_uom,
        purchase_uom,
        sales_uom,
        costing_method,
        currency_code,
        standard_cost,
        list_price,
        reorder_point,
        reorder_quantity,
        minimum_stock,
        maximum_stock,
        lead_time_days,
        description,
        track_inventory is not None,
        track_lots is not None,
        track_serial_numbers is not None,
        is_purchaseable is not None,
        is_saleable is not None,
        db,
    )


@router.get("/items/export")
async def export_all_items(
    request: Request,
    search: str = "",
    status: str = "",
    category: str = "",
    item_type: str = "",
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Export all items matching filters to CSV."""
    from app.services.inventory.bulk import get_item_bulk_service

    service = get_item_bulk_service(db, auth.organization_id, auth.user_id)
    extra = {"category_id": category, "item_type": item_type}
    return await service.export_all(search=search, status=status, extra_filters=extra)


@router.get("/items/{item_id}", response_class=HTMLResponse)
def view_item(
    request: Request,
    item_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Item detail page."""
    return inv_web_service.item_detail_response(request, auth, db, item_id)


@router.get("/items/{item_id}/edit", response_class=HTMLResponse)
def edit_item_form(
    request: Request,
    item_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Edit inventory item form page."""
    return inv_web_service.item_edit_form_response(request, auth, db, item_id)


@router.post("/items/{item_id}/edit")
async def update_item(
    request: Request,
    item_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Update an inventory item."""
    form = await request.form()
    item_code = form.get("item_code")
    item_name = form.get("item_name")
    category_id = form.get("category_id")
    item_type = form.get("item_type") or "INVENTORY"
    base_uom = form.get("base_uom") or "EACH"
    purchase_uom = form.get("purchase_uom")
    sales_uom = form.get("sales_uom")
    costing_method = form.get("costing_method") or "WEIGHTED_AVERAGE"
    currency_code = form.get("currency_code")
    standard_cost = form.get("standard_cost")
    list_price = form.get("list_price")
    reorder_point = form.get("reorder_point")
    reorder_quantity = form.get("reorder_quantity")
    minimum_stock = form.get("minimum_stock")
    maximum_stock = form.get("maximum_stock")
    lead_time_days = form.get("lead_time_days")
    description = form.get("description")

    # HTML checkboxes send nothing when unchecked, so we check for presence.
    track_inventory = form.get("track_inventory") is not None
    track_lots = form.get("track_lots") is not None
    track_serial_numbers = form.get("track_serial_numbers") is not None
    is_purchaseable = form.get("is_purchaseable") is not None
    is_saleable = form.get("is_saleable") is not None

    return inv_web_service.update_item_response(
        request,
        auth,
        item_id,
        item_code,
        item_name,
        category_id,
        item_type,
        base_uom,
        purchase_uom,
        sales_uom,
        costing_method,
        currency_code,
        standard_cost,
        list_price,
        reorder_point,
        reorder_quantity,
        minimum_stock,
        maximum_stock,
        lead_time_days,
        description,
        track_inventory,
        track_lots,
        track_serial_numbers,
        is_purchaseable,
        is_saleable,
        db,
    )


# ═══════════════════════════════════════════════════════════════════
# Bulk Actions - Items
# ═══════════════════════════════════════════════════════════════════


@router.post("/items/bulk-delete")
async def bulk_delete_items(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Bulk delete items (if no transactions)."""
    from app.schemas.bulk_actions import BulkActionRequest
    from app.services.inventory.bulk import get_item_bulk_service

    body = await request.json()
    req = BulkActionRequest(**body)
    service = get_item_bulk_service(db, auth.organization_id, auth.user_id)
    return await service.bulk_delete(req.ids)


@router.post("/items/bulk-export")
async def bulk_export_items(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Export selected items to CSV."""
    from app.schemas.bulk_actions import BulkExportRequest
    from app.services.inventory.bulk import get_item_bulk_service

    body = await request.json()
    req = BulkExportRequest(**body)
    service = get_item_bulk_service(db, auth.organization_id, auth.user_id)
    return await service.bulk_export(req.ids, req.format)


@router.post("/items/bulk-activate")
async def bulk_activate_items(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Bulk activate items."""
    from app.schemas.bulk_actions import BulkActionRequest
    from app.services.inventory.bulk import get_item_bulk_service

    body = await request.json()
    req = BulkActionRequest(**body)
    service = get_item_bulk_service(db, auth.organization_id, auth.user_id)
    return await service.bulk_activate(req.ids)


@router.post("/items/bulk-deactivate")
async def bulk_deactivate_items(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Bulk deactivate items."""
    from app.schemas.bulk_actions import BulkActionRequest
    from app.services.inventory.bulk import get_item_bulk_service

    body = await request.json()
    req = BulkActionRequest(**body)
    service = get_item_bulk_service(db, auth.organization_id, auth.user_id)
    return await service.bulk_deactivate(req.ids)


@router.get("/transactions", response_class=HTMLResponse)
def list_transactions(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    search: str | None = None,
    transaction_type: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
    limit: int = Query(default=50, ge=1, le=200),
):
    """Inventory transactions list page."""
    return inv_web_service.list_transactions_response(
        request,
        auth,
        search,
        transaction_type,
        page,
        db,
        limit=limit,
    )


# ============================================================================
# Item Categories
# ============================================================================


@router.get("/categories", response_class=HTMLResponse)
def list_categories(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    search: str | None = None,
    status: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    db: Session = Depends(get_db_for_org),
):
    """Item categories list page."""
    return inv_web_service.list_categories_response(
        request, auth, search, status, page, limit, db
    )


@router.get("/categories/new", response_class=HTMLResponse)
def new_category_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New item category form page."""
    return inv_web_service.category_form_response(request, auth, db)


@router.post("/categories/new")
def create_category(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    category_code: str = Form(...),
    category_name: str = Form(...),
    inventory_account_id: str = Form(...),
    cogs_account_id: str = Form(...),
    revenue_account_id: str = Form(...),
    inventory_adjustment_account_id: str = Form(...),
    reorder_point: str | None = Form(default=None),
    minimum_stock: str | None = Form(default=None),
    description: str | None = Form(default=None),
    parent_category_id: str | None = Form(default=None),
    purchase_variance_account_id: str | None = Form(default=None),
    db: Session = Depends(get_db_for_org),
):
    """Create a new item category."""
    return inv_web_service.create_category_response(
        request,
        auth,
        category_code,
        category_name,
        inventory_account_id,
        cogs_account_id,
        revenue_account_id,
        inventory_adjustment_account_id,
        reorder_point,
        minimum_stock,
        description,
        parent_category_id,
        purchase_variance_account_id,
        db,
    )


@router.get("/categories/{category_id}/edit", response_class=HTMLResponse)
def edit_category_form(
    request: Request,
    category_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Edit item category form page."""
    return inv_web_service.category_edit_form_response(request, auth, db, category_id)


@router.post("/categories/{category_id}/edit")
def update_category(
    request: Request,
    category_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    category_code: str = Form(...),
    category_name: str = Form(...),
    inventory_account_id: str = Form(...),
    cogs_account_id: str = Form(...),
    revenue_account_id: str = Form(...),
    inventory_adjustment_account_id: str = Form(...),
    reorder_point: str | None = Form(default=None),
    minimum_stock: str | None = Form(default=None),
    description: str | None = Form(default=None),
    parent_category_id: str | None = Form(default=None),
    purchase_variance_account_id: str | None = Form(default=None),
    db: Session = Depends(get_db_for_org),
):
    """Update an item category."""
    return inv_web_service.update_category_response(
        request,
        auth,
        category_id,
        category_code,
        category_name,
        inventory_account_id,
        cogs_account_id,
        revenue_account_id,
        inventory_adjustment_account_id,
        reorder_point,
        minimum_stock,
        description,
        parent_category_id,
        purchase_variance_account_id,
        db,
    )


@router.post("/categories/{category_id}/toggle")
def toggle_category_status(
    request: Request,
    category_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Toggle category active/inactive status."""
    return inv_web_service.toggle_category_status_response(
        request, auth, category_id, db
    )


# ============================================================================
# Warehouses
# ============================================================================


@router.get("/warehouses", response_class=HTMLResponse)
def list_warehouses(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    search: str | None = None,
    status: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    db: Session = Depends(get_db_for_org),
):
    """Warehouses list page."""
    return inv_web_service.list_warehouses_response(
        request, auth, search, status, page, limit, db
    )


@router.get("/warehouses/new", response_class=HTMLResponse)
def new_warehouse_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New warehouse form page."""
    return inv_web_service.warehouse_form_response(request, auth, db)


@router.post("/warehouses/new")
def create_warehouse(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    warehouse_code: str = Form(...),
    warehouse_name: str = Form(...),
    description: str | None = Form(default=None),
    contact_name: str | None = Form(default=None),
    contact_phone: str | None = Form(default=None),
    contact_email: str | None = Form(default=None),
    address_line1: str | None = Form(default=None),
    address_line2: str | None = Form(default=None),
    address_city: str | None = Form(default=None),
    address_state: str | None = Form(default=None),
    address_postal_code: str | None = Form(default=None),
    address_country: str | None = Form(default=None),
    is_receiving: str | None = Form(default=None),
    is_shipping: str | None = Form(default=None),
    is_consignment: str | None = Form(default=None),
    is_transit: str | None = Form(default=None),
    db: Session = Depends(get_db_for_org),
):
    """Create a new warehouse."""
    return inv_web_service.create_warehouse_response(
        request,
        auth,
        warehouse_code,
        warehouse_name,
        description,
        contact_name,
        contact_phone,
        contact_email,
        address_line1,
        address_line2,
        address_city,
        address_state,
        address_postal_code,
        address_country,
        is_receiving is not None,
        is_shipping is not None,
        is_consignment is not None,
        is_transit is not None,
        db,
    )


@router.get("/warehouses/{warehouse_id}", response_class=HTMLResponse)
def view_warehouse(
    request: Request,
    warehouse_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Warehouse detail page."""
    return inv_web_service.warehouse_detail_response(request, auth, db, warehouse_id)


@router.get("/warehouses/{warehouse_id}/edit", response_class=HTMLResponse)
def edit_warehouse_form(
    request: Request,
    warehouse_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Edit warehouse form page."""
    return inv_web_service.warehouse_edit_form_response(request, auth, db, warehouse_id)


@router.post("/warehouses/{warehouse_id}/edit")
def update_warehouse(
    request: Request,
    warehouse_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    warehouse_code: str = Form(...),
    warehouse_name: str = Form(...),
    description: str | None = Form(default=None),
    contact_name: str | None = Form(default=None),
    contact_phone: str | None = Form(default=None),
    contact_email: str | None = Form(default=None),
    address_line1: str | None = Form(default=None),
    address_line2: str | None = Form(default=None),
    address_city: str | None = Form(default=None),
    address_state: str | None = Form(default=None),
    address_postal_code: str | None = Form(default=None),
    address_country: str | None = Form(default=None),
    is_receiving: str | None = Form(default=None),
    is_shipping: str | None = Form(default=None),
    is_consignment: str | None = Form(default=None),
    is_transit: str | None = Form(default=None),
    db: Session = Depends(get_db_for_org),
):
    """Update a warehouse."""
    return inv_web_service.update_warehouse_response(
        request,
        auth,
        warehouse_id,
        warehouse_code,
        warehouse_name,
        description,
        contact_name,
        contact_phone,
        contact_email,
        address_line1,
        address_line2,
        address_city,
        address_state,
        address_postal_code,
        address_country,
        is_receiving is not None,
        is_shipping is not None,
        is_consignment is not None,
        is_transit is not None,
        db,
    )


@router.post("/warehouses/{warehouse_id}/toggle")
def toggle_warehouse_status(
    request: Request,
    warehouse_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Toggle warehouse active/inactive status."""
    return inv_web_service.toggle_warehouse_status_response(
        request, auth, warehouse_id, db
    )


# ============================================================================
# Inventory Transactions (Manual Entry)
# ============================================================================


@router.get("/transactions/receipt/new", response_class=HTMLResponse)
def new_receipt_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New inventory receipt form page."""
    return inv_web_service.transaction_form_response(request, auth, "RECEIPT", db)


@router.post("/transactions/receipt/new")
def create_receipt_transaction(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    item_id: str = Form(...),
    warehouse_id: str = Form(...),
    quantity: str = Form(...),
    unit_cost: str = Form(...),
    transaction_date: str = Form(...),
    reference: str | None = Form(default=None),
    notes: str | None = Form(default=None),
    lot_number: str | None = Form(default=None),
    lot_service_start_date: str | None = Form(default=None),
    lot_service_end_date: str | None = Form(default=None),
    lot_provider_reference: str | None = Form(default=None),
    lot_document_reference: str | None = Form(default=None),
    serial_numbers: str | None = Form(default=None),
    serial_auto_generate: str | None = Form(default=None),
    serial_prefix: str | None = Form(default=None),
    db: Session = Depends(get_db_for_org),
):
    """Create a manual inventory receipt."""
    return inv_web_service.create_transaction_response(
        request,
        auth,
        "RECEIPT",
        item_id,
        warehouse_id,
        quantity,
        unit_cost,
        transaction_date,
        reference,
        notes,
        lot_number,
        db,
        serial_numbers=serial_numbers,
        serial_auto_generate=serial_auto_generate is not None,
        serial_prefix=serial_prefix,
        lot_service_start_date=lot_service_start_date,
        lot_service_end_date=lot_service_end_date,
        lot_provider_reference=lot_provider_reference,
        lot_document_reference=lot_document_reference,
    )


@router.get("/returns/new", response_class=HTMLResponse)
def new_inventory_return_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New return-to-store form page."""
    return operations_inv_web_service.new_inventory_return_form_response(
        request=request,
        auth=auth,
        db=db,
    )


@router.get("/returns", response_class=HTMLResponse)
def inventory_return_list(
    request: Request,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=100),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Inventory returned-items list page."""
    return operations_inv_web_service.inventory_return_list_response(
        request=request,
        auth=auth,
        db=db,
        page=page,
        limit=limit,
    )


@router.post("/returns/new")
async def create_inventory_return(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Create a return-to-store record."""
    form_data = await request.form()
    return operations_inv_web_service.create_inventory_return_response(
        request=request,
        form_data=form_data,
        auth=auth,
        db=db,
    )


@router.get("/attachments/{attachment_id}/download")
def download_inventory_attachment(
    attachment_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Download an inventory attachment file."""
    return operations_inv_web_service.download_attachment_response(
        attachment_id=attachment_id,
        auth=auth,
        db=db,
    )


@router.post("/attachments/{attachment_id}/delete")
def delete_inventory_attachment(
    attachment_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Delete an inventory attachment file."""
    return operations_inv_web_service.delete_attachment_response(
        attachment_id=attachment_id,
        auth=auth,
        db=db,
    )


@router.get("/returns/material-requests/search")
def inventory_return_material_request_search(
    q: str = Query(..., min_length=1),
    limit: int = Query(default=8, ge=1, le=20),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Search issued material requests for return linkage."""
    return InventoryReturnWebService.material_request_typeahead(
        db=db,
        organization_id=str(auth.organization_id),
        query=q,
        limit=limit,
    )


@router.get("/returns/items/search")
def inventory_return_item_search(
    q: str = Query(..., min_length=1),
    limit: int = Query(default=8, ge=1, le=20),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Search inventory items for return selection."""
    return InventoryReturnWebService.item_typeahead(
        db=db,
        organization_id=str(auth.organization_id),
        query=q,
        limit=limit,
    )


@router.get("/returns/{return_id}", response_class=HTMLResponse)
def inventory_return_detail(
    request: Request,
    return_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Inventory return detail page."""
    return operations_inv_web_service.inventory_return_detail_response(
        request=request,
        return_id=return_id,
        auth=auth,
        db=db,
    )


@router.get("/transactions/issue/new", response_class=HTMLResponse)
def new_issue_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New inventory issue form page."""
    return inv_web_service.transaction_form_response(request, auth, "ISSUE", db)


@router.post("/transactions/issue/new")
def create_issue_transaction(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    item_id: str = Form(...),
    warehouse_id: str = Form(...),
    quantity: str = Form(...),
    unit_cost: str = Form(...),
    transaction_date: str = Form(...),
    reference: str | None = Form(default=None),
    notes: str | None = Form(default=None),
    lot_number: str | None = Form(default=None),
    serial_numbers: str | None = Form(default=None),
    db: Session = Depends(get_db_for_org),
):
    """Create a manual inventory issue."""
    return inv_web_service.create_transaction_response(
        request,
        auth,
        "ISSUE",
        item_id,
        warehouse_id,
        quantity,
        unit_cost,
        transaction_date,
        reference,
        notes,
        lot_number,
        db,
        serial_numbers=serial_numbers,
    )


@router.get("/transactions/transfer/new", response_class=HTMLResponse)
def new_transfer_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New inventory transfer form page."""
    return inv_web_service.transaction_form_response(request, auth, "TRANSFER", db)


@router.post("/transactions/transfer/new")
def create_transfer_transaction(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    item_id: str = Form(...),
    from_warehouse_id: str = Form(...),
    to_warehouse_id: str = Form(...),
    quantity: str = Form(...),
    transaction_date: str = Form(...),
    reference: str | None = Form(default=None),
    notes: str | None = Form(default=None),
    lot_number: str | None = Form(default=None),
    serial_numbers: str | None = Form(default=None),
    db: Session = Depends(get_db_for_org),
):
    """Create an inventory transfer."""
    return inv_web_service.create_transfer_response(
        request,
        auth,
        item_id,
        from_warehouse_id,
        to_warehouse_id,
        quantity,
        transaction_date,
        reference,
        notes,
        lot_number,
        db,
        serial_numbers=serial_numbers,
    )


@router.get("/transactions/adjustment/new", response_class=HTMLResponse)
def new_adjustment_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New inventory adjustment form page."""
    return inv_web_service.transaction_form_response(request, auth, "ADJUSTMENT", db)


@router.post("/transactions/adjustment/new")
def create_adjustment_transaction(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    item_id: str = Form(...),
    warehouse_id: str = Form(...),
    quantity: str = Form(...),
    unit_cost: str = Form(...),
    transaction_date: str = Form(...),
    adjustment_type: str = Form(...),
    reason: str = Form(...),
    reference: str | None = Form(default=None),
    db: Session = Depends(get_db_for_org),
):
    """Create an inventory adjustment."""
    return inv_web_service.create_adjustment_response(
        request,
        auth,
        item_id,
        warehouse_id,
        quantity,
        unit_cost,
        transaction_date,
        adjustment_type,
        reason,
        reference,
        db,
    )


# ============================================================================
# Material Requests
# ============================================================================


@router.get("/material-requests", response_class=HTMLResponse)
def material_request_list(
    request: Request,
    status: str | None = None,
    request_type: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    project_id: str | None = None,
    page: int = 1,
    limit: int = 50,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Material request list page."""
    return operations_inv_web_service.material_request_list_response(
        request=request,
        auth=auth,
        db=db,
        status=status,
        request_type=request_type,
        start_date=start_date,
        end_date=end_date,
        project_id=project_id,
        page=page,
        limit=limit,
    )


@router.get("/material-requests/new", response_class=HTMLResponse)
def new_material_request_form(
    request: Request,
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "inv:material_requests:create",
                "inventory:material_requests:create",
            ]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New material request form."""
    return operations_inv_web_service.new_material_request_form_response(
        request=request,
        auth=auth,
        db=db,
    )


@router.get("/material-requests/requested-by/search")
def material_request_requested_by_search(
    q: str = Query(..., min_length=1),
    limit: int = Query(default=8, ge=1, le=20),
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "inv:material_requests:create",
                "inventory:material_requests:create",
            ]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Search active employees for material request requested-by typeahead."""
    payload = MaterialRequestWebService.requested_by_typeahead(
        db=db,
        organization_id=str(auth.organization_id),
        query=q,
        limit=limit,
    )
    return JSONResponse(payload)


@router.post("/material-requests/new", response_class=HTMLResponse)
async def create_material_request(
    request: Request,
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "inv:material_requests:create",
                "inventory:material_requests:create",
            ]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Create new material request."""
    form = getattr(request.state, "csrf_form", None)
    if form is None:
        form = await request.form()
    return operations_inv_web_service.create_material_request_response(
        request=request,
        form_data=form,
        auth=auth,
        db=db,
    )


@router.get("/material-requests/reports/summary", response_class=HTMLResponse)
def material_request_report(
    request: Request,
    start_date: str | None = None,
    end_date: str | None = None,
    group_by: str = Query(default="status", pattern="^(status|type)$"),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Material request summary report page."""
    return operations_inv_web_service.material_request_report_response(
        request=request,
        auth=auth,
        db=db,
        start_date=start_date,
        end_date=end_date,
        group_by=group_by,
    )


@router.get("/material-requests/{request_id}", response_class=HTMLResponse)
def material_request_detail(
    request: Request,
    request_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Material request detail page."""
    return operations_inv_web_service.material_request_detail_response(
        request=request,
        request_id=request_id,
        auth=auth,
        db=db,
    )


@router.get("/material-requests/{request_id}/edit", response_class=HTMLResponse)
def edit_material_request_form(
    request: Request,
    request_id: str,
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "inv:material_requests:create",
                "inventory:material_requests:create",
            ]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Edit material request form."""
    return operations_inv_web_service.edit_material_request_form_response(
        request=request,
        request_id=request_id,
        auth=auth,
        db=db,
    )


@router.post("/material-requests/{request_id}/edit", response_class=HTMLResponse)
async def update_material_request(
    request: Request,
    request_id: str,
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "inv:material_requests:create",
                "inventory:material_requests:create",
            ]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Update material request."""
    form = getattr(request.state, "csrf_form", None)
    if form is None:
        form = await request.form()
    return operations_inv_web_service.update_material_request_response(
        request=request,
        request_id=request_id,
        form_data=form,
        auth=auth,
        db=db,
    )


@router.post("/material-requests/{request_id}/submit", response_class=HTMLResponse)
def submit_material_request(
    request: Request,
    request_id: str,
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "inv:material_requests:submit",
                "inventory:material_requests:submit",
            ]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Submit material request."""
    return operations_inv_web_service.submit_material_request_response(
        request_id=request_id,
        auth=auth,
        db=db,
    )


@router.post("/material-requests/{request_id}/approve", response_class=HTMLResponse)
def approve_material_request(
    request: Request,
    request_id: str,
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "inv:material_requests:approve",
                "inventory:material_requests:approve",
            ]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Approve material request and auto-deduct stock."""
    return operations_inv_web_service.approve_material_request_response(
        request_id=request_id,
        auth=auth,
        db=db,
    )


@router.post("/material-requests/{request_id}/issue-lines", response_class=HTMLResponse)
def issue_material_request_lines(
    request: Request,
    request_id: str,
    line_ids: list[str] = Form([]),
    issue_qty: list[str] = Form([]),
    issued_before: list[str] = Form([]),
    out_of_stock: list[str] = Form([]),
    serial_numbers: list[str] = Form([]),
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            ["inv:material_requests:approve", "inventory:material_requests:approve"]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Issue the edited quantities, leaving marked lines outstanding."""
    return operations_inv_web_service.issue_material_request_lines_response(
        request_id=request_id,
        auth=auth,
        db=db,
        line_ids=line_ids,
        issue_qty=issue_qty,
        issued_before=issued_before,
        out_of_stock=out_of_stock,
        serial_numbers=serial_numbers,
    )


@router.post(
    "/material-requests/{request_id}/items/{line_id}/remove",
    response_class=HTMLResponse,
)
def remove_out_of_stock_material_request_item(
    request: Request,
    request_id: str,
    line_id: str,
    issued_before: str = Form(...),
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            ["inv:material_requests:approve", "inventory:material_requests:approve"]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Remove the unissued remainder of a zero-stock request item."""
    return (
        operations_inv_web_service.remove_out_of_stock_material_request_item_response(
            request_id=request_id,
            line_id=line_id,
            issued_before=issued_before,
            auth=auth,
            db=db,
        )
    )


@router.post("/material-requests/{request_id}/cancel", response_class=HTMLResponse)
def cancel_material_request(
    request: Request,
    request_id: str,
    cancel_reason: str = Form(...),
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "inv:material_requests:submit",
                "inventory:material_requests:submit",
                "inv:material_requests:approve",
                "inventory:material_requests:approve",
            ]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Cancel material request."""
    return operations_inv_web_service.cancel_material_request_response(
        request_id=request_id,
        auth=auth,
        db=db,
        cancel_reason=cancel_reason,
    )


@router.post("/material-requests/{request_id}/delete", response_class=HTMLResponse)
def delete_material_request(
    request: Request,
    request_id: str,
    _perm: WebAuthContext = Depends(
        require_any_web_permission(
            [
                "inv:material_requests:delete",
                "inventory:material_requests:delete",
            ]
        )
    ),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Delete material request."""
    return operations_inv_web_service.delete_material_request_response(
        request_id=request_id,
        auth=auth,
        db=db,
    )


# ============================================================================
# Transaction Detail & Reverse
# ============================================================================


@router.get("/transactions/{transaction_id}", response_class=HTMLResponse)
def transaction_detail(
    request: Request,
    transaction_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Inventory transaction detail page."""
    return operations_inv_web_service.transaction_detail_response(
        request=request,
        transaction_id=transaction_id,
        auth=auth,
        db=db,
    )


@router.post("/transactions/{transaction_id}/reverse", response_class=HTMLResponse)
def reverse_transaction(
    request: Request,
    transaction_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Reverse an inventory transaction."""
    return operations_inv_web_service.reverse_transaction_response(
        transaction_id=transaction_id,
        auth=auth,
        db=db,
    )


# ============================================================================
# Inventory Counts
# ============================================================================


@router.get("/counts", response_class=HTMLResponse)
def list_counts(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    status: str | None = None,
    search: str | None = None,
    warehouse: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=10, le=500),
    sort: str | None = Query(default="count_date"),
    sort_dir: str | None = Query(default="desc"),
    db: Session = Depends(get_db_for_org),
):
    """Inventory counts list page."""
    return operations_inv_web_service.list_counts_response(
        request=request,
        auth=auth,
        db=db,
        status=status,
        search=search,
        warehouse=warehouse,
        page=page,
        limit=limit,
        sort=sort,
        sort_dir=sort_dir,
    )


@router.get("/counts/new", response_class=HTMLResponse)
def new_count_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New inventory count form."""
    return operations_inv_web_service.new_count_form_response(
        request=request,
        auth=auth,
        db=db,
    )


@router.post("/counts/new", response_class=HTMLResponse)
async def create_count(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Create new inventory count."""
    return await operations_inv_web_service.create_count_response(
        request=request,
        auth=auth,
        db=db,
    )


@router.get("/counts/{count_id}", response_class=HTMLResponse)
def count_detail(
    request: Request,
    count_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Inventory count detail page."""
    return operations_inv_web_service.count_detail_response(
        request=request,
        count_id=count_id,
        auth=auth,
        db=db,
    )


@router.get("/counts/{count_id}/export")
def export_count(
    count_id: str,
    format: str = Query(default="csv", pattern="^(csv|pdf)$"),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Export a posted inventory count as CSV or PDF."""
    if format == "pdf":
        return operations_inv_web_service.export_count_pdf_response(
            count_id=count_id,
            auth=auth,
            db=db,
        )
    return operations_inv_web_service.export_count_csv_response(
        count_id=count_id,
        auth=auth,
        db=db,
    )


@router.post("/counts/{count_id}/start", response_class=HTMLResponse)
def start_count(
    request: Request,
    count_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Start an inventory count."""
    return operations_inv_web_service.start_count_response(
        count_id=count_id,
        auth=auth,
        db=db,
    )


@router.post("/counts/{count_id}/complete", response_class=HTMLResponse)
def complete_count(
    request: Request,
    count_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Complete an inventory count."""
    return operations_inv_web_service.complete_count_response(
        count_id=count_id,
        auth=auth,
        db=db,
    )


@router.post("/counts/{count_id}/post", response_class=HTMLResponse)
def post_count(
    request: Request,
    count_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Post inventory count adjustments."""
    return operations_inv_web_service.post_count_response(
        count_id=count_id,
        auth=auth,
        db=db,
    )


@router.post("/counts/{count_id}/lines/{line_id}/record", response_class=HTMLResponse)
async def record_count_line(
    request: Request,
    count_id: str,
    line_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Record counted quantity for a count line."""
    return await operations_inv_web_service.record_count_line_response(
        request=request,
        count_id=count_id,
        line_id=line_id,
        auth=auth,
        db=db,
    )


@router.post("/counts/{count_id}/bulk-record", response_class=HTMLResponse)
async def bulk_record_count_lines(
    request: Request,
    count_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Record counted quantities for multiple selected count lines."""
    return await operations_inv_web_service.bulk_record_count_lines_response(
        request=request,
        count_id=count_id,
        auth=auth,
        db=db,
    )


# ============================================================================
# Bill of Materials
# ============================================================================


@router.get("/boms", response_class=HTMLResponse)
def list_boms(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    search: str | None = None,
    bom_type: str | None = None,
    status: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
):
    """Bill of Materials list page."""
    return operations_inv_web_service.list_boms_response(
        request=request,
        auth=auth,
        db=db,
        search=search,
        bom_type=bom_type,
        status=status,
        page=page,
    )


@router.get("/boms/new", response_class=HTMLResponse)
def new_bom_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New BOM form."""
    return operations_inv_web_service.new_bom_form_response(
        request=request,
        auth=auth,
        db=db,
    )


@router.post("/boms/new", response_class=HTMLResponse)
async def create_bom(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Create new BOM."""
    return await operations_inv_web_service.create_bom_response(
        request=request,
        auth=auth,
        db=db,
    )


@router.get("/boms/{bom_id}", response_class=HTMLResponse)
def bom_detail(
    request: Request,
    bom_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """BOM detail page."""
    return operations_inv_web_service.bom_detail_response(
        request=request,
        bom_id=bom_id,
        auth=auth,
        db=db,
    )


# ============================================================================
# Price Lists
# ============================================================================


@router.get("/price-lists", response_class=HTMLResponse)
def list_price_lists(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    search: str | None = None,
    price_list_type: str | None = None,
    list_type: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
):
    """Price lists page."""
    return operations_inv_web_service.list_price_lists_response(
        request=request,
        auth=auth,
        db=db,
        search=search,
        price_list_type=price_list_type or list_type,
        page=page,
    )


@router.get("/price-lists/new", response_class=HTMLResponse)
def new_price_list_form(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """New price list form."""
    return operations_inv_web_service.new_price_list_form_response(
        request=request,
        auth=auth,
        db=db,
    )


@router.post("/price-lists/new", response_class=HTMLResponse)
async def create_price_list(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Create new price list."""
    return await operations_inv_web_service.create_price_list_response(
        request=request,
        auth=auth,
        db=db,
    )


# ============================================================================
# Lots & Serial Numbers
# ============================================================================


@router.get("/serials", response_class=HTMLResponse)
def list_serials(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    search: str | None = None,
    status: str | None = None,
    warehouse: str | None = None,
    item: str | None = None,
    lot: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
):
    """Serial numbers list page."""
    return operations_inv_web_service.list_serials_response(
        request=request,
        auth=auth,
        db=db,
        search=search,
        status=status,
        warehouse=warehouse,
        item=item,
        lot=lot,
        page=page,
    )


@router.post("/serials/missing/add")
async def add_missing_serials(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Add serial records for stock already on hand."""
    form = getattr(request.state, "csrf_form", None)
    if form is None or isinstance(form, str) or not hasattr(form, "get"):
        form = await request.form()
    return operations_inv_web_service.add_missing_serials_response(
        request=request,
        auth=auth,
        db=db,
        item_id=str(form.get("item_id") or ""),
        warehouse_id=str(form.get("warehouse_id") or ""),
        serial_numbers=str(form.get("serial_numbers") or ""),
    )


@router.get("/serials/{serial_id}", response_class=HTMLResponse)
def serial_detail(
    request: Request,
    serial_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Serial number detail page."""
    return operations_inv_web_service.serial_detail_response(
        request=request,
        serial_id=serial_id,
        auth=auth,
        db=db,
    )


@router.get("/lots", response_class=HTMLResponse)
def list_lots(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    search: str | None = None,
    status: str | None = None,
    warehouse: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
):
    """Lots and serial numbers list page."""
    return operations_inv_web_service.list_lots_response(
        request=request,
        auth=auth,
        db=db,
        search=search,
        status=status,
        warehouse=warehouse,
        page=page,
    )


@router.get("/lots/{lot_id}", response_class=HTMLResponse)
def lot_detail(
    request: Request,
    lot_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Lot detail page."""
    return operations_inv_web_service.lot_detail_response(
        request=request,
        lot_id=lot_id,
        auth=auth,
        db=db,
    )


@router.post("/lots/{lot_id}/toggle-quarantine", response_class=HTMLResponse)
def toggle_lot_quarantine(
    request: Request,
    lot_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Toggle lot quarantine status."""
    return operations_inv_web_service.toggle_lot_quarantine_response(
        lot_id=lot_id,
        auth=auth,
        db=db,
    )


# ============================================================================
# Inventory Reports
# ============================================================================


@router.get("/reports", response_class=HTMLResponse)
def inventory_reports_hub(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Inventory reports hub page."""
    return operations_inv_web_service.inventory_reports_hub_response(
        request=request,
        auth=auth,
    )


@router.get("/reports/stock-on-hand", response_class=HTMLResponse)
def stock_on_hand_report(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    warehouse: str | None = None,
    category: str | None = None,
    show_zero: str | None = None,
    format: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
):
    """Stock on hand report."""
    return operations_inv_web_service.stock_on_hand_report_response(
        request=request,
        auth=auth,
        db=db,
        warehouse=warehouse,
        category=category,
        show_zero=show_zero,
        format=format,
        page=page,
    )


@router.get("/reports/low-stock", response_class=HTMLResponse)
def low_stock_report(
    request: Request,
    include_below_minimum: bool = Query(default=True),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Low-stock and reorder-alert report."""
    return operations_inv_web_service.low_stock_report_response(
        request=request,
        auth=auth,
        db=db,
        include_below_minimum=include_below_minimum,
    )


@router.get("/reports/serial-stock", response_class=HTMLResponse)
def serial_stock_report(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    warehouse: str | None = None,
    item: str | None = None,
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
):
    """Serial stock by warehouse report."""
    return operations_inv_web_service.serial_stock_report_response(
        request=request,
        auth=auth,
        db=db,
        warehouse=warehouse,
        item=item,
        search=search,
        page=page,
    )


@router.get("/reports/valuation", response_class=HTMLResponse)
def inventory_valuation_report(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Inventory valuation report."""
    return operations_inv_web_service.inventory_valuation_report_response(
        request=request,
        auth=auth,
        db=db,
    )


@router.get("/reports/valuation/export")
def export_inventory_valuation_report(
    format: str = Query(default="csv", pattern="^(csv|pdf)$"),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Export inventory valuation summary rows as CSV or PDF."""
    if format == "pdf":
        return operations_inv_web_service.export_inventory_valuation_pdf_response(
            auth=auth,
            db=db,
        )
    return operations_inv_web_service.export_inventory_valuation_csv_response(
        auth=auth,
        db=db,
    )


@router.get("/reports/valuation/wac-breakdown", response_class=HTMLResponse)
def inventory_valuation_wac_breakdown_report(
    request: Request,
    item_id: str,
    warehouse_id: str,
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Inventory valuation WAC breakdown report."""
    return operations_inv_web_service.wac_breakdown_report_response(
        request=request,
        auth=auth,
        db=db,
        item_id=item_id,
        warehouse_id=warehouse_id,
    )


@router.get("/reports/valuation/wac-breakdown/export")
def export_inventory_valuation_wac_breakdown(
    item_id: str | None = None,
    warehouse_id: str | None = None,
    format: str = Query(default="csv", pattern="^(csv|pdf)$"),
    auth: WebAuthContext = Depends(require_inventory_access),
    db: Session = Depends(get_db_for_org),
):
    """Export WAC breakdown rows as CSV or PDF."""
    if format == "pdf":
        return operations_inv_web_service.export_wac_breakdown_pdf_response(
            auth=auth,
            db=db,
            item_id=item_id,
            warehouse_id=warehouse_id,
        )
    return operations_inv_web_service.export_wac_breakdown_csv_response(
        auth=auth,
        db=db,
        item_id=item_id,
        warehouse_id=warehouse_id,
    )


@router.get("/reports/fifo-layers", response_class=HTMLResponse)
def fifo_layers_report(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    warehouse: str | None = None,
    item: str | None = None,
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
):
    """FIFO layers report."""
    return operations_inv_web_service.fifo_layers_report_response(
        request=request,
        auth=auth,
        db=db,
        warehouse=warehouse,
        item=item,
        search=search,
        page=page,
    )


@router.get("/reports/aging", response_class=HTMLResponse)
def stock_aging_report(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    warehouse: str | None = None,
    item: str | None = None,
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
):
    """Stock aging report."""
    return operations_inv_web_service.stock_aging_report_response(
        request=request,
        auth=auth,
        db=db,
        warehouse=warehouse,
        item=item,
        search=search,
        page=page,
    )


@router.get("/reports/movement", response_class=HTMLResponse)
def stock_movement_report(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    warehouse: str | None = None,
    item: str | None = None,
    transaction_type: str | None = None,
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
):
    """Stock movement report."""
    return operations_inv_web_service.stock_movement_report_response(
        request=request,
        auth=auth,
        db=db,
        warehouse=warehouse,
        item=item,
        transaction_type=transaction_type,
        search=search,
        page=page,
    )


@router.get("/reports/movement/export")
def export_stock_movement_report(
    format: str = Query(default="pdf", pattern="^pdf$"),
    auth: WebAuthContext = Depends(require_inventory_access),
    warehouse: str | None = None,
    item: str | None = None,
    transaction_type: str | None = None,
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=500),
    db: Session = Depends(get_db_for_org),
):
    """Export stock movement report as PDF."""
    if format != "pdf":
        raise HTTPException(status_code=400, detail="Unsupported export format")
    return operations_inv_web_service.export_stock_movement_pdf_response(
        auth=auth,
        db=db,
        warehouse=warehouse,
        item=item,
        transaction_type=transaction_type,
        search=search,
        page=page,
        limit=limit,
    )


@router.get("/reports/yearly-movement", response_class=HTMLResponse)
def yearly_stock_movement_report(
    request: Request,
    auth: WebAuthContext = Depends(require_inventory_access),
    year: str | None = None,
    month: str | None = None,
    warehouse: str | None = None,
    item: str | None = None,
    search: str | None = None,
    page: int = Query(default=1, ge=1),
    db: Session = Depends(get_db_for_org),
):
    """Yearly stock movement summary report."""
    return operations_inv_web_service.yearly_stock_movement_report_response(
        request=request,
        auth=auth,
        db=db,
        year=year,
        month=month,
        warehouse=warehouse,
        item=item,
        search=search,
        page=page,
    )


@router.get("/reports/yearly-movement/export")
def export_yearly_stock_movement_report(
    format: str = Query(default="csv", pattern="^(csv|pdf)$"),
    auth: WebAuthContext = Depends(require_inventory_access),
    year: str | None = None,
    month: str | None = None,
    warehouse: str | None = None,
    item: str | None = None,
    search: str | None = None,
    db: Session = Depends(get_db_for_org),
):
    """Export yearly stock movement summary as CSV or PDF."""
    if format == "pdf":
        return operations_inv_web_service.export_yearly_stock_movement_pdf_response(
            auth=auth,
            db=db,
            year=year,
            month=month,
            warehouse=warehouse,
            item=item,
            search=search,
        )
    return operations_inv_web_service.export_yearly_stock_movement_csv_response(
        auth=auth,
        db=db,
        year=year,
        month=month,
        warehouse=warehouse,
        item=item,
        search=search,
    )
