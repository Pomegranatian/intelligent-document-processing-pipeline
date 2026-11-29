"""Approach 1: map Textract AnalyzeExpense output straight into the Invoice schema (no LLM).

Deterministic rules only: pick Textract's typed fields, parse money and dates.
This is the bar the LLM and agent approaches have to beat.
"""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime

from src.schema.invoice import Invoice, LineItem

DATE_FORMATS = [
    "%Y-%m-%d", "%b %d, %Y", "%B %d, %Y", "%m/%d/%Y", "%d %B %Y", "%d %b %Y", "%d.%m.%Y", "%m-%d-%Y",
]


def parse_money(s: str | None) -> float | None:
    """Parse amounts in US, European and Indian formats.

    Generic rule: the last '.' or ',' is the decimal separator only if 1-2 digits follow it;
    every other '.' or ',' is a thousands separator. So 1.234,56 -> 1234.56,
    1,23,456.78 -> 123456.78, 123,457 -> 123457.
    """
    if not s:
        return None
    neg = s.strip().startswith("(") or bool(re.search(r"-\s*\d", s))
    num = re.sub(r"[^0-9.,]", "", s).strip(".,")
    if not re.search(r"\d", num):
        return None
    last = max(num.rfind("."), num.rfind(","))
    if last != -1 and 1 <= len(num) - last - 1 <= 2:
        num = re.sub(r"[.,]", "", num[:last]) + "." + num[last + 1:]
    else:
        num = re.sub(r"[.,]", "", num)
    try:
        v = float(num)
    except ValueError:
        return None
    return -v if neg else v


def _currency(summary_fields: list[dict]) -> str | None:
    """Most common currency code Textract attached to any summary field, else None."""
    codes = [f["Currency"]["Code"] for f in summary_fields if f.get("Currency", {}).get("Code")]
    return Counter(codes).most_common(1)[0][0] if codes else None


def parse_date(s: str | None) -> str | None:
    if not s:
        return None
    s = re.sub(r"\s+", " ", s.strip().rstrip("."))
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _best_fields(summary_fields: list[dict]) -> dict[str, str]:
    """Textract type -> value text, keeping the highest-confidence value when a type repeats."""
    best: dict[str, tuple[float, str]] = {}
    for f in summary_fields:
        ftype = f.get("Type", {}).get("Text")
        value = f.get("ValueDetection", {})
        text, conf = value.get("Text"), value.get("Confidence", 0.0)
        if ftype and text and (ftype not in best or conf > best[ftype][0]):
            best[ftype] = (conf, text)
    return {k: v[1] for k, v in best.items()}


def textract_to_invoice(response: dict) -> Invoice:
    docs = response.get("ExpenseDocuments", [])
    if not docs:
        return Invoice()
    doc = docs[0]
    f = _best_fields(doc.get("SummaryFields", []))
    lines = []
    for group in doc.get("LineItemGroups", []):
        for item in group.get("LineItems", []):
            cells = {
                e.get("Type", {}).get("Text"): e.get("ValueDetection", {}).get("Text")
                for e in item.get("LineItemExpenseFields", [])
            }
            lines.append(LineItem(
                description=(cells.get("ITEM") or "").strip(),
                quantity=parse_money(cells.get("QUANTITY")),
                unit_price=parse_money(cells.get("UNIT_PRICE")),
                amount=parse_money(cells.get("PRICE")),
            ))
    return Invoice(
        vendor_name=f.get("VENDOR_NAME"),
        invoice_date=parse_date(f.get("INVOICE_RECEIPT_DATE")),
        invoice_number=f.get("INVOICE_RECEIPT_ID"),
        currency=_currency(doc.get("SummaryFields", [])),
        subtotal=parse_money(f.get("SUBTOTAL")),
        tax=parse_money(f.get("TAX")),
        total=parse_money(f.get("TOTAL") or f.get("AMOUNT_DUE")),
        line_items=lines,
    )
