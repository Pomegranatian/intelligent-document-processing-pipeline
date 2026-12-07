import json
from pathlib import Path

import pytest

from src.eval.score import score_invoice
from src.extract.textract_baseline import parse_date, parse_money, textract_to_invoice
from src.schema.invoice import Invoice, LineItem

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("s,expected", [
    ("$1,600.99", 1600.99), ("USD 12,994.68", 12994.68), ("473.37", 473.37), ("7.5", 7.5),
    ("(10.00)", -10.0), ("", None), (None, None), ("N/A", None),
    ("1.234,56 €", 1234.56), ("EUR 9.603,22", 9603.22), ("£2,396.59", 2396.59),
    ("Rs. 1,23,456.78", 123456.78), ("Rs. 5", 5.0), ("¥123,457", 123457.0), ("JPY 608", 608.0),
])
def test_parse_money(s, expected):
    assert parse_money(s) == expected


@pytest.mark.parametrize("s,expected", [
    ("2026-10-15", "2026-10-15"), ("Oct 15, 2026", "2026-10-15"), ("October 15, 2026", "2026-10-15"),
    ("10/15/2026", "2026-10-15"), ("15 October 2026", "2026-10-15"), ("15.10.2026", "2026-10-15"),
    ("garbage", None),
])
def test_parse_date(s, expected):
    assert parse_date(s) == expected


def _truth():
    return Invoice(vendor_name="Acme, Inc.", invoice_date="2026-01-02", invoice_number="INV-1",
                   subtotal=10.0, tax=0.5, total=10.5,
                   line_items=[LineItem(description="Widget", quantity=2, unit_price=5.0, amount=10.0)])


def test_perfect_score_and_normalization():
    pred = _truth().model_copy(update={"vendor_name": "  ACME,   Inc "})
    s = score_invoice("d", pred, _truth())
    assert s.fully_correct and s.field_accuracy == 1.0 and s.line_accuracy == 1.0


def test_wrong_total_and_extra_line():
    pred = _truth().model_copy(update={
        "total": 11.0,
        "line_items": [*_truth().line_items, LineItem(description="Extra", amount=1.0)],
    })
    s = score_invoice("d", pred, _truth())
    assert not s.fields["total"] and not s.fully_correct
    assert s.line_accuracy == 0.5  # 1 matched / max(1 true, 2 predicted)


def test_baseline_on_cached_sample():
    """Uses the Day 1 cached response if present (gitignored, so skipped in CI)."""
    path = ROOT / "data" / "textract_cache" / "invoice" / "sample_0001.json"
    if not path.exists():
        pytest.skip("sample cache not present")
    inv = textract_to_invoice(json.loads(path.read_text()))
    assert inv.vendor_name == "Northwind Analytics LLC"
    assert inv.invoice_number == "INV-10421" and inv.invoice_date == "2026-10-15"
    assert (inv.subtotal, inv.tax, inv.total) == (1600.99, 112.07, 1713.06)
    assert len(inv.line_items) == 3 and inv.line_items[0].amount == 1200.0


def test_generator_number_formats_roundtrip():
    """Every format the generator writes must parse back to the same value."""
    from data_gen.make_invoices import format_number
    for cur in ["USD", "EUR", "GBP", "INR", "JPY", None]:
        for v in [0.0, 5.0, 999.99, 1234.56, 123456.78, 10809739.99]:
            v = round(v) if cur == "JPY" else v
            assert parse_money(format_number(v, cur)) == v, (cur, v, format_number(v, cur))


def test_page_slope_recovers_synthetic_tilt():
    from src.extract.bedrock_structure import page_slope

    def line(x, y):
        return {"Geometry": {"BoundingBox": {"Left": x - 0.01, "Width": 0.02, "Top": y - 0.005, "Height": 0.01}}}

    true_slope = -0.03
    rows = [0.30 + 0.022 * r for r in range(6)]
    lines = [line(x, y + true_slope * x) for y in rows for x in (0.1, 0.57, 0.7, 0.85)]
    assert abs(page_slope(lines) - true_slope) < 0.002
    straight = [line(x, y) for y in rows for x in (0.1, 0.57, 0.7, 0.85)]
    assert page_slope(straight) == 0.0


def test_image_check_compare():
    from src.agent.vision_check import compare

    inv = Invoice(vendor_name="Dodson and Vance", invoice_number="INV-1", invoice_date="2026-09-06",
                  line_items=[LineItem(description="Desk lamp", amount=1.0)])
    agree = {"vendor_name": "DODSON AND VANCE", "invoice_number": "INV-1", "invoice_date": "2026-06-09",
             "line_items": [{"description": "Desk lamp", "amount": 1.0}], "unclear_fields": []}
    assert compare(inv, agree) == []  # case differences and day/month order are not disputes
    dispute = dict(agree, vendor_name="Larson, Dodson and Vance",
                   line_items=[{"description": "Desk lamp", "amount": 1.0}, {"description": "Extra", "amount": 2.0}])
    fields = [f["field"] for f in compare(inv, dispute)]
    assert fields == ["vendor_name", "line_items"]


def test_scoped_merge_blocks_out_of_scope_and_invented_columns():
    from src.agent.loop import allowed_fields, scoped_merge
    from src.agent.validators_invoice import Failure

    prev = Invoice(vendor_name="Acme", currency="USD", subtotal=10.0, tax=0.0, total=10.0,
                   line_items=[LineItem(description="Fee", amount=10.0)])
    proposed = Invoice(vendor_name="Acme Corp", currency=None, subtotal=10.0, tax=0.0, total=10.0,
                       line_items=[LineItem(description="Fee", quantity=1, unit_price=10.0, amount=10.0)])
    allowed = allowed_fields([Failure("currency_marker", "currency", "no USD marker")])
    merged, discarded = scoped_merge(prev, proposed, allowed)
    assert merged.currency is None                     # the requested fix is applied
    assert merged.vendor_name == "Acme"                # out-of-scope change discarded
    assert merged.line_items[0].quantity is None       # invented quantity discarded
    assert len(discarded) == 2


def test_values_on_page_guard():
    from src.agent.validators_invoice import check_values_on_page

    page = "Acme LLC\nInvoice # INV-7\nWidget 2 $5.00 $10.00\nSubtotal $10.00\nTax $0.50\nTotal $10.50"
    ok = Invoice(vendor_name="Acme LLC", invoice_number="INV-7", subtotal=10.0, tax=0.5, total=10.5,
                 line_items=[LineItem(description="Widget", quantity=2, unit_price=5.0, amount=10.0)])
    assert check_values_on_page(ok, page) == []
    made_up = ok.model_copy(update={"total": 11.5, "vendor_name": "Acme Holdings"})
    assert {f.field for f in check_values_on_page(made_up, page)} == {"total", "vendor_name"}


def test_image_check_catches_shifted_rows():
    from src.agent.vision_check import compare

    image = {"vendor_name": "Acme", "invoice_number": "1", "invoice_date": "2026-01-01", "unclear_fields": [],
             "line_items": [{"description": "Copywriting", "amount": 1879.45},
                            {"description": "Market research survey", "amount": 565.39}]}
    shifted = Invoice(vendor_name="Acme", invoice_number="1", invoice_date="2026-01-01", line_items=[
        LineItem(description="Copywriting", amount=565.39),            # description paired with the next row
        LineItem(description="Market research survey", amount=1879.45)])
    assert [f["field"] for f in compare(shifted, image)] == ["line_items[1].amount", "line_items[2].amount"]
    right = shifted.model_copy(update={"line_items": [
        LineItem(description="Copywriting", amount=1879.45), LineItem(description="Market research survey", amount=565.39)]})
    assert compare(right, image) == []
