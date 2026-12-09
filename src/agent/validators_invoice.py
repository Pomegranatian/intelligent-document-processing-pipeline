"""Deterministic checks on an extracted Invoice. These are the agent's tools for spotting errors.

Each check returns Failure objects with a specific message that can be shown to the LLM
("line items sum to 1,234.00 but subtotal is 1,243.00") and to a human reviewer.
Checks are structural: they catch inconsistent or unsupported values, not every wrong value.
A description paired with the wrong row, for example, passes every check.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date

from src.eval.score import norm_text
from src.extract.textract_baseline import parse_money
from src.schema.invoice import Invoice

# Regexes for currency markers that may appear in page text.
CURRENCY_MARKERS = {
    "USD": r"(?<![A-Za-z])\$|\bUSD\b|\bUS\$",
    "CAD": r"\bC\$|\bCA\$|\bCAD\b",
    "AUD": r"\bA\$|\bAU\$|\bAUD\b",
    "EUR": r"€|\bEUR\b",
    "GBP": r"£|\bGBP\b",
    "INR": r"₹|\bRs\.?(?=\s*\d)|\bINR\b",
    "JPY": r"¥|\bJPY\b",
}


@dataclass
class Failure:
    check: str
    field: str
    message: str

    def to_dict(self) -> dict:
        return asdict(self)


def currencies_on_page(page_text: str) -> set[str]:
    found = {code for code, pat in CURRENCY_MARKERS.items() if re.search(pat, page_text)}
    if found & {"CAD", "AUD"}:  # "C$" also matches the bare "$" pattern's neighbor rules; prefer the specific one
        found.discard("USD")
    return found


def _money(v: float) -> str:
    return f"{v:,.2f}"


def _tolerance(inv: Invoice) -> float:
    """0.01 for cent currencies; ~half a unit when amounts are whole numbers (e.g. JPY)."""
    amounts = [li.amount for li in inv.line_items if li.amount is not None]
    whole = inv.currency == "JPY" or (amounts and all(float(a).is_integer() for a in amounts)
                                      and all(li.unit_price is None or float(li.unit_price).is_integer()
                                              for li in inv.line_items))
    return 0.51 if whole else 0.011


def validate_invoice(inv: Invoice, page_text: str, today: date | None = None,
                     response: dict | None = None) -> list[Failure]:
    """`response` is accepted for the shared interface; invoice checks only need the page text."""
    today = today or date.today()
    fails: list[Failure] = []
    tol = _tolerance(inv)

    # Required fields
    if not (inv.vendor_name or "").strip():
        fails.append(Failure("required", "vendor_name", "vendor_name is missing"))
    if not (inv.invoice_number or "").strip():
        fails.append(Failure("required", "invoice_number", "invoice_number is missing"))
    if inv.total is None:
        fails.append(Failure("required", "total", "total is missing"))
    if not inv.line_items:
        fails.append(Failure("required", "line_items", "no line items were extracted"))

    # Date
    if not inv.invoice_date:
        fails.append(Failure("date", "invoice_date", "invoice_date is missing"))
    else:
        try:
            d = date.fromisoformat(inv.invoice_date)
            if d > today:
                fails.append(Failure("date", "invoice_date", f"invoice_date {d} is in the future"))
        except ValueError:
            fails.append(Failure("date", "invoice_date", f"invoice_date {inv.invoice_date!r} is not YYYY-MM-DD"))

    # Arithmetic
    if inv.subtotal is not None and inv.tax is not None and inv.total is not None:
        if abs(inv.subtotal + inv.tax - inv.total) > tol:
            fails.append(Failure(
                "subtotal_tax_total", "total",
                f"subtotal {_money(inv.subtotal)} + tax {_money(inv.tax)} = {_money(inv.subtotal + inv.tax)}, "
                f"but total is {_money(inv.total)}"))
    amounts = [li.amount for li in inv.line_items]
    if inv.subtotal is not None and inv.line_items and all(a is not None for a in amounts):
        s = sum(amounts)
        if abs(s - inv.subtotal) > tol:
            fails.append(Failure(
                "lines_sum_subtotal", "line_items",
                f"line item amounts sum to {_money(s)}, but subtotal is {_money(inv.subtotal)} "
                f"(difference {_money(s - inv.subtotal)})"))
    for i, li in enumerate(inv.line_items, start=1):
        if li.quantity is not None and li.unit_price is not None and li.amount is not None:
            if abs(li.quantity * li.unit_price - li.amount) > tol:
                fails.append(Failure(
                    "line_math", f"line_items[{i}]",
                    f"line {i} ({li.description!r}): quantity {li.quantity:g} x unit_price {_money(li.unit_price)} "
                    f"= {_money(li.quantity * li.unit_price)}, but amount is {_money(li.amount)}"))

    # Currency must be supported by the page, and a printed currency must not be dropped
    on_page = currencies_on_page(page_text)
    if inv.currency and inv.currency not in on_page:
        fails.append(Failure(
            "currency_marker", "currency",
            f"currency is {inv.currency!r}, but no {inv.currency} symbol or code appears on the page "
            f"(markers found: {sorted(on_page) or 'none'})"))
    if not inv.currency and on_page:
        fails.append(Failure(
            "currency_marker", "currency",
            f"currency is null, but the page shows currency markers for {sorted(on_page)}"))

    fails.extend(check_values_on_page(inv, page_text))
    return fails


def _page_numbers(page_text: str) -> list[float]:
    nums = []
    for tok in re.findall(r"\d[\d.,]*\d|\d", page_text):
        v = parse_money(tok)
        if v is not None:
            nums.append(v)
    return nums


def check_values_on_page(inv: Invoice, page_text: str) -> list[Failure]:
    """Hallucination guard: every extracted value must be printed somewhere on the page.

    Numbers match in any format (1.234,56 == 1,234.56). Text matches after normalization
    (case, spacing). This cannot prove a value is in the right place, but it blocks values
    the model made up, such as a quantity on a layout that prints no quantity column.
    """
    fails: list[Failure] = []
    nums = _page_numbers(page_text)
    page = norm_text(page_text.replace("\n", " ")) or ""

    def on_page(v: float) -> bool:
        return any(abs(v - x) < 0.005 for x in nums)

    for f in ("subtotal", "tax", "total"):
        v = getattr(inv, f)
        if v is not None and not on_page(v):
            fails.append(Failure("not_on_page", f, f"{f} {_money(v)} does not appear on the page"))
    for f in ("vendor_name", "invoice_number"):
        v = norm_text(getattr(inv, f))
        if v and v not in page:
            fails.append(Failure("not_on_page", f, f"{f} {getattr(inv, f)!r} does not appear on the page"))
    for i, li in enumerate(inv.line_items, start=1):
        d = norm_text(li.description)
        if d and d not in page:
            fails.append(Failure("not_on_page", f"line_items[{i}]",
                                 f"line {i} description {li.description!r} does not appear on the page"))
        for col in ("quantity", "unit_price", "amount"):
            v = getattr(li, col)
            if v is not None and not on_page(v):
                fails.append(Failure("not_on_page", f"line_items[{i}]",
                                     f"line {i} {col} {v:g} does not appear on the page"))
    return fails


def page_text_from_textract(response: dict) -> str:
    doc = response["ExpenseDocuments"][0]
    return "\n".join(b["Text"] for b in doc.get("Blocks", []) if b.get("BlockType") == "LINE")
