"""Request for a read-only AP invoice bank upload export."""

from uuid import UUID

from pydantic import BaseModel


class APInvoiceBankExportRequest(BaseModel):
    bank_account_id: UUID
    ids: list[UUID] | None = None
    search: str = ""
    status: str = ""
    supplier_id: str = ""
    start_date: str = ""
    end_date: str = ""
