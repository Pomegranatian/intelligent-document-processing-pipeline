"""Second, independent reading of a scanned invoice: Haiku looks at the page IMAGE.

Why: on scans, Textract sometimes misreads text with high confidence ("Dodson and Vance" for
"Larson, Dodson and Vance"), and the text-only Haiku step repeats the misread because it only
sees Textract's text. Arithmetic checks cannot catch a misread name.

Design choices (to avoid the vision read over-reaching):
- Blind: the model never sees the OCR-based answer, so it cannot simply agree with it.
- Whole page: it reads the full invoice for context, not a cropped field.
- It does not decide anything. Code compares the two readings field by field. Agreement confirms
  a field; disagreement sends only that field to a human, showing both readings. The image
  reading never silently replaces a value.
- Totals are not compared: the arithmetic checks already verify them.
- Row pairing IS compared (v2): on tilted scans OCR can attach a description to the wrong row's
  numbers, which passes every arithmetic check. The image reading reports each row's description
  together with the amount printed on that row; if the OCR extraction puts a different amount
  next to the same description, that row is flagged.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from src.config.settings import BEDROCK_MODEL_ID, DATA_DIR
from src.config.model_prices import cost_usd, inference_config
from src.eval.score import norm_text
from src.extract.bedrock_structure import _client
from src.extract.pdf_utils import render_png
from src.schema.invoice import Invoice

VISION_VERSION = "vision-v2"  # v2: reads each row's amount to check description/number pairing
VISION_CACHE = DATA_DIR / "agent_cache" / "vision"

VISION_PROMPT = """This is a scanned invoice. Read the following exactly as printed on the page, letter by letter, including accents and punctuation:
- vendor_name: the business that issued the invoice (the seller), not the bill-to customer
- invoice_number: the identifier of this invoice
- invoice_date: the issue date, as YYYY-MM-DD
- line_items: every line item row, top to bottom, with its description and the amount printed on that same row (the line total, usually the rightmost money column) as a plain number. Read the number format: 1.234,56 is 1234.56; 1,23,456.78 is 123456.78
If something is not legible, give your best reading and list the field name in unclear_fields. Do not add words that are not printed. Call record_reading once."""

READING_SPEC = {
    "toolSpec": {
        "name": "record_reading",
        "description": "Record what is printed on the invoice image.",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "vendor_name": {"type": ["string", "null"]},
                "invoice_number": {"type": ["string", "null"]},
                "invoice_date": {"type": ["string", "null"]},
                "line_items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"description": {"type": "string"}, "amount": {"type": ["number", "null"]}},
                        "required": ["description", "amount"],
                    },
                },
                "unclear_fields": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["vendor_name", "invoice_number", "invoice_date", "line_items", "unclear_fields"],
        }},
    }
}


def read_image(doc_id: str, pdf_path: Path, *, allow_call: bool = False) -> dict:
    model_slug = re.sub(r"[^A-Za-z0-9._-]", "_", BEDROCK_MODEL_ID)
    path = VISION_CACHE / f"{VISION_VERSION}__{model_slug}" / f"{doc_id}.json"
    if path.exists():
        return json.loads(path.read_text())
    if not allow_call:
        raise RuntimeError(f"No cached image reading for {doc_id} and allow_call=False")
    start = time.perf_counter()  # includes rendering the page, so timed steps add up to the Lambda run
    png = render_png(pdf_path)
    resp = _client().converse(
        modelId=BEDROCK_MODEL_ID,
        messages=[{"role": "user", "content": [
            {"image": {"format": "png", "source": {"bytes": png}}},
            {"text": VISION_PROMPT},
        ]}],
        toolConfig={"tools": [READING_SPEC], "toolChoice": {"tool": {"name": "record_reading"}}},
        inferenceConfig=inference_config(BEDROCK_MODEL_ID, 2000),
    )
    latency = time.perf_counter() - start
    usage = resp.get("usage", {})
    reading = next((c["toolUse"]["input"] for c in resp["output"]["message"]["content"] if "toolUse" in c), None)
    record = {
        "doc_id": doc_id, "vision_version": VISION_VERSION, "model_id": BEDROCK_MODEL_ID,
        "reading": reading,
        "input_tokens": usage.get("inputTokens", 0), "cache_read_input_tokens": usage.get("cacheReadInputTokens", 0),
        "cache_write_input_tokens": usage.get("cacheWriteInputTokens", 0), "output_tokens": usage.get("outputTokens", 0),
        "latency_s": round(latency, 3),
        "cost_usd": cost_usd(BEDROCK_MODEL_ID, usage.get("inputTokens", 0), usage.get("outputTokens", 0),
                             usage.get("cacheReadInputTokens", 0), usage.get("cacheWriteInputTokens", 0)),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    print(f"[vision] {doc_id}: {record['input_tokens']} in / {record['output_tokens']} out, "
          f"{latency:.2f}s, ${record['cost_usd']:.5f}")
    return record


def _same_date_digits(a: str | None, b: str | None) -> bool:
    """Same year and the same {month, day} pair, in either order."""
    try:
        ya, ma, da = (a or "").split("-")
        yb, mb, db = (b or "").split("-")
    except ValueError:
        return False
    return ya == yb and sorted([ma, da]) == sorted([mb, db])


def _pairing_flags(inv: Invoice, img_rows: list[dict]) -> list[dict]:
    """Rows where the image shows a different amount next to the same description."""
    flags, unused = [], list(range(len(img_rows)))
    for i, li in enumerate(inv.line_items, start=1):
        key = norm_text(li.description)
        j = next((k for k in unused if norm_text(img_rows[k].get("description")) == key), None)
        if j is None:
            continue  # description mismatch is reported separately
        unused.remove(j)
        img_amount = img_rows[j].get("amount")
        if li.amount is None or img_amount is None:
            continue
        if abs(float(li.amount) - float(img_amount)) > 0.005:
            flags.append({"field": f"line_items[{i}].amount",
                          "ocr_value": f"{li.description}: {li.amount:,.2f}",
                          "image_value": f"{img_rows[j].get('description')}: {float(img_amount):,.2f}"})
    return flags


def compare(inv: Invoice, reading: dict) -> list[dict]:
    """Fields where the OCR-based extraction and the blind image reading disagree."""
    flags = []
    for f in ("vendor_name", "invoice_number", "invoice_date"):
        ocr, img = getattr(inv, f), (reading or {}).get(f)
        if f == "invoice_date" and _same_date_digits(ocr, img):
            continue  # e.g. 06.09.2026 read day-first vs month-first: a format question, not a misread
        if norm_text(ocr) != norm_text(img):
            flags.append({"field": f, "ocr_value": ocr, "image_value": img})
    img_rows = (reading or {}).get("line_items")
    if img_rows is None:  # vision-v1 cache format: descriptions only
        img_rows = [{"description": d, "amount": None} for d in (reading or {}).get("line_descriptions") or []]
    ocr_desc = [li.description for li in inv.line_items]
    img_desc = [r.get("description") for r in img_rows]
    if len(ocr_desc) != len(img_desc):
        flags.append({"field": "line_items", "ocr_value": f"{len(ocr_desc)} lines",
                      "image_value": f"{len(img_desc)} lines"})
    else:
        for i, (a, b) in enumerate(zip(ocr_desc, img_desc), start=1):
            if norm_text(a) != norm_text(b):
                flags.append({"field": f"line_items[{i}].description", "ocr_value": a, "image_value": b})
    flags.extend(_pairing_flags(inv, img_rows))
    for f in (reading or {}).get("unclear_fields") or []:
        if not any(x["field"].startswith(f) for x in flags):
            flags.append({"field": f, "ocr_value": _plain(getattr(inv, f, None)) if hasattr(inv, f) else None,
                          "image_value": "(marked unclear by the image reader)"})
    return flags


def _plain(value):
    """Flags are saved as JSON (eval results, DynamoDB, the review app): turn schema objects into dicts.
    Needed when the image reader marks a whole list field such as line_items as unclear."""
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value.model_dump() if hasattr(value, "model_dump") else value
