"""Request for a read-only AP invoice data export."""

from uuid import UUID

from pydantic import BaseModel


class APInvoiceDataExportRequest(BaseModel):
    ids: list[UUID] | None = None
    search: str = ""
    status: str = ""
    supplier_id: str = ""
    start_date: str = ""
    end_date: str = ""
