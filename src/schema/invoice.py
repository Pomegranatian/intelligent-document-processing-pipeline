"""Target schema for invoices. Ground truth, the baseline mapper and the LLM all produce this shape."""
from __future__ import annotations

from pydantic import BaseModel, Field


class LineItem(BaseModel):
    description: str
    quantity: float | None = None
    unit_price: float | None = None
    amount: float | None = None


class Invoice(BaseModel):
    vendor_name: str | None = None
    invoice_date: str | None = None  # ISO yyyy-mm-dd
    invoice_number: str | None = None
    currency: str | None = None  # ISO 4217 code as shown on the document; None if no currency is shown
    subtotal: float | None = None
    tax: float | None = None
    total: float | None = None
    line_items: list[LineItem] = Field(default_factory=list)
    # Agent-assigned, 0..1. Not part of ground truth; defaults to 0 for approaches without an agent.
    confidence: float = 0.0


SCALAR_FIELDS = ["vendor_name", "invoice_date", "invoice_number", "currency", "subtotal", "tax", "total"]
