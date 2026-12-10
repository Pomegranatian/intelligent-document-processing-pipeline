import json

from src.agent.vision_check import compare
from src.schema.invoice import Invoice, LineItem


def test_unclear_line_items_flag_is_plain_json():
    # Found 2026-12-10 on a Nova Pro dev run (inv_typewriter_15): the image reader marked line_items
    # unclear and the flag held LineItem objects, so saving eval results failed.
    inv = Invoice(vendor_name="ACME", invoice_date=None, invoice_number="1", subtotal=10.0, tax=0.0, total=10.0,
                  line_items=[LineItem(description="X", quantity=1.0, unit_price=10.0, amount=10.0)], confidence=0.9)
    reading = {"vendor_name": "ACME", "invoice_number": "1", "subtotal": 10.0, "tax": 0.0, "total": 10.0,
               "line_items": [{"description": "X", "quantity": 1.0, "unit_price": 10.0, "amount": 10.0}],
               "unclear_fields": ["line_items"]}
    flags = compare(inv, reading)
    json.dumps(flags)
    li = [f for f in flags if f["field"] == "line_items"]
    assert li and li[0]["ocr_value"] == [{"description": "X", "quantity": 1.0, "unit_price": 10.0, "amount": 10.0}]
