"""Approach 2: Claude Haiku (via Amazon Bedrock) turns Textract output into the Invoice schema.

Haiku never sees the image. It gets three views of Textract's output:
  1. Textract's labeled summary fields (type, label, value, confidence)
  2. Textract's table rows, including the raw row text
  3. Every line of page text with its position on the page
and must answer by calling the `record_invoice` tool, so the output is always JSON
in our schema (validated again with Pydantic).

Every call is cached and logged to data/llm_cache/<doc_type>/<prompt_version>/<doc_id>.json
(input text, raw output, tokens, latency, cost). Re-scoring never calls Bedrock again unless
the prompt version or model changes.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import boto3
from botocore.config import Config
from pydantic import ValidationError

from src.config.settings import AWS_REGION, BEDROCK_MODEL_ID, DATA_DIR
from src.config.model_prices import cost_usd, inference_config
from src.schema.invoice import Invoice, LineItem

PROMPT_VERSION = "inv-v2"  # v2: tilt-corrected page text, stricter currency rule (from dev errors)

# Prices per model and route: src/config/model_prices.py (cost = reported tokens x that price).

LLM_CACHE = DATA_DIR / "llm_cache"

SYSTEM_PROMPT = """You convert OCR output from a single-page invoice into structured data.

You receive what Amazon Textract extracted: its labeled summary fields, its table rows, and every line of page text with its position (y = distance from top, x = distance from left, both 0-1). Textract's labels are hints, not truth: it sometimes misses a field, labels the wrong text, or attaches a description to the wrong table row. Use the page text to check and correct it.

Record the invoice by calling the record_invoice tool exactly once. Rules:
- vendor_name: the business that issued the invoice (the seller), never the bill-to / sold-to customer. It can appear in a header, a colored banner, or only in the footer.
- invoice_number: the identifier of this invoice document. Invoices label it in many ways. Do not use a customer account, PO or tax id.
- invoice_date: the date the invoice was issued, as YYYY-MM-DD. Day-first formats like 15.10.2026 or 15 October 2026 are common.
- currency: ISO 4217 code of a currency symbol or code that is actually printed next to the amounts. "$" means USD unless the document indicates another dollar (for example C$, CA$, A$, a Canadian or Australian address, GST/HST, ABN). "Rs." or "₹" means INR. "€" means EUR, "£" GBP, "¥" JPY. Many invoices print bare amounts like 1,234.56 with no symbol or code anywhere; then currency must be null. Do not infer a currency from the vendor's address, language or number format alone: null is the correct answer when no currency is printed.
- Amounts are plain numbers. Read the document's number format: 1.234,56 is 1234.56; 1,23,456.78 is 123456.78; 123,457 with no decimals is 123457.
- subtotal, tax, total: as printed. Use null for a value that is not on the document; never compute a missing value.
- line_items: one entry per table row, in order. description is the row's item text as printed. quantity and unit_price are null when the table has no such columns. On scanned pages Textract's table rows are often misaligned (a description attached to the row above or below). The page text y values are corrected for tilt, so build each row from the page text: a description and the numbers with nearly the same y form one row. quantity x unit_price should equal amount.
- Copy text exactly as printed. Do not guess values that are not on the page."""

TOOL_SPEC = {
    "toolSpec": {
        "name": "record_invoice",
        "description": "Record the structured fields of one invoice.",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {
                "vendor_name": {"type": ["string", "null"]},
                "invoice_number": {"type": ["string", "null"]},
                "invoice_date": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
                "currency": {"type": ["string", "null"], "description": "ISO 4217 code or null"},
                "subtotal": {"type": ["number", "null"]},
                "tax": {"type": ["number", "null"]},
                "total": {"type": ["number", "null"]},
                "line_items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "description": {"type": "string"},
                            "quantity": {"type": ["number", "null"]},
                            "unit_price": {"type": ["number", "null"]},
                            "amount": {"type": ["number", "null"]},
                        },
                        "required": ["description", "quantity", "unit_price", "amount"],
                    },
                },
            },
            "required": ["vendor_name", "invoice_number", "invoice_date", "currency",
                         "subtotal", "tax", "total", "line_items"],
        }},
    }
}

_CLIENT = None


def _client():
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = boto3.client(
            "bedrock-runtime", region_name=AWS_REGION,
            config=Config(retries={"mode": "adaptive", "max_attempts": 8}, read_timeout=120),
        )
    return _CLIENT


def build_user_text(response: dict) -> str:
    """Compact, readable view of a Textract AnalyzeExpense response (~1-3k tokens instead of ~40k)."""
    doc = response["ExpenseDocuments"][0]
    out = ["## Textract summary fields (type | label on page | value | confidence %)"]
    for f in doc.get("SummaryFields", []):
        ftype = f.get("Type", {}).get("Text")
        label = (f.get("LabelDetection") or {}).get("Text", "")
        value = (f.get("ValueDetection") or {}).get("Text", "")
        conf = (f.get("ValueDetection") or {}).get("Confidence", 0)
        cur = (f.get("Currency") or {}).get("Code")
        out.append(f"- {ftype} | {label!r} | {value!r} | {conf:.0f}" + (f" | currency={cur}" if cur else ""))
    out.append("\n## Textract table rows")
    n = 0
    for group in doc.get("LineItemGroups", []):
        for item in group.get("LineItems", []):
            n += 1
            cells = {e["Type"]["Text"]: (e.get("ValueDetection") or {}).get("Text", "")
                     for e in item.get("LineItemExpenseFields", [])}
            raw = cells.pop("EXPENSE_ROW", "")
            fields = " | ".join(f"{k}={v!r}" for k, v in cells.items() if k != "OTHER")
            out.append(f"row {n}: {fields} | raw row text: {raw!r}")
    if n == 0:
        out.append("(none)")
    lines = [b for b in doc.get("Blocks", []) if b.get("BlockType") == "LINE"]
    slope = page_slope(lines)
    out.append(f"\n## Page text, top to bottom (y, x, text). y is corrected for page tilt "
               f"(measured slope {slope:+.4f}), so text in the same table row has nearly the same y.")
    rows = []
    for b in lines:
        x, y = _center(b)
        rows.append((y - slope * x, x, b["Text"]))
    for y, x, text in sorted(rows):
        out.append(f"{y:.3f}, {x:.3f}: {text}")
    return "\n".join(out)


def _center(block: dict) -> tuple[float, float]:
    bb = block["Geometry"]["BoundingBox"]
    return bb["Left"] + bb["Width"] / 2, bb["Top"] + bb["Height"] / 2


def page_slope(lines: list[dict], max_slope: float = 0.08, step: float = 0.0005, tol: float = 0.0035) -> float:
    """Estimate page tilt (dy per unit x, page coordinates) with a projection-profile search.

    For each candidate slope, shift every text line's center by -slope * x and score how tightly
    lines line up into rows (pairs with |dy| < tol, weighted by 1 - |dy|/tol). The slope that lines up the most text
    wins; ties go to the slope closest to 0, so straight pages stay at ~0.
    On a scan tilted 2-3 degrees the right end of a table row sits a full row higher or lower
    than its left end, which is what makes OCR table rows shift.
    """
    pts = [_center(b) for b in lines]
    if len(pts) < 3:
        return 0.0
    best, best_score = 0.0, -1.0
    n_steps = int(round(max_slope / step))
    for k in sorted(range(-n_steps, n_steps + 1), key=abs):
        s = k * step
        ys = sorted(y - s * x for x, y in pts)
        score = 0.0
        j = 0
        for i in range(len(ys)):  # pairs within tol, weighted so tighter alignment scores higher
            while ys[i] - ys[j] >= tol:
                j += 1
            score += sum(1.0 - (ys[i] - ys[k]) / tol for k in range(j, i))
        if score > best_score:
            best, best_score = s, score
    return best


def _to_invoice(data: dict) -> Invoice:
    items = []
    for li in data.get("line_items") or []:
        li = dict(li)
        li["description"] = li.get("description") or ""
        items.append(LineItem(**{k: li.get(k) for k in ("description", "quantity", "unit_price", "amount")}))
    data = {k: v for k, v in data.items() if k != "line_items"}
    return Invoice(**data, line_items=items)


def _cache_path(doc_type: str, doc_id: str) -> Path:
    model_slug = re.sub(r"[^A-Za-z0-9._-]", "_", BEDROCK_MODEL_ID)
    return LLM_CACHE / doc_type / f"{PROMPT_VERSION}__{model_slug}" / f"{doc_id}.json"


def structure_invoice(doc_id: str, textract_response: dict, *, allow_call: bool = False,
                      doc_type: str = "invoice") -> tuple[Invoice, dict]:
    """Return (Invoice, log record). Uses the cache; calls Bedrock only if allow_call=True."""
    path = _cache_path(doc_type, doc_id)
    if path.exists():
        record = json.loads(path.read_text())
    else:
        if not allow_call:
            raise RuntimeError(f"No cached Haiku output for {doc_id} ({PROMPT_VERSION}) and allow_call=False")
        if not BEDROCK_MODEL_ID:
            raise RuntimeError("BEDROCK_MODEL_ID is not set (see .env.example)")
        user_text = build_user_text(textract_response)
        start = time.perf_counter()
        resp = _client().converse(
            modelId=BEDROCK_MODEL_ID,
            system=[{"text": SYSTEM_PROMPT}],
            messages=[{"role": "user", "content": [{"text": user_text}]}],
            toolConfig={"tools": [TOOL_SPEC], "toolChoice": {"tool": {"name": "record_invoice"}}},
            inferenceConfig=inference_config(BEDROCK_MODEL_ID, 4000),
        )
        latency = time.perf_counter() - start
        usage = resp.get("usage", {})
        tool_input = next(
            (c["toolUse"]["input"] for c in resp["output"]["message"]["content"] if "toolUse" in c), None
        )
        record = {
            "doc_id": doc_id,
            "model_id": BEDROCK_MODEL_ID,
            "prompt_version": PROMPT_VERSION,
            "input_text": user_text,
            "output": tool_input,
            "stop_reason": resp.get("stopReason"),
            "input_tokens": usage.get("inputTokens", 0), "cache_read_input_tokens": usage.get("cacheReadInputTokens", 0),
        "cache_write_input_tokens": usage.get("cacheWriteInputTokens", 0),
            "output_tokens": usage.get("outputTokens", 0),
            "latency_s": round(latency, 3),
            "cost_usd": cost_usd(BEDROCK_MODEL_ID, usage.get("inputTokens", 0), usage.get("outputTokens", 0),
                             usage.get("cacheReadInputTokens", 0), usage.get("cacheWriteInputTokens", 0)),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
        print(f"[haiku] {doc_id}: {record['input_tokens']} in / {record['output_tokens']} out, "
              f"{latency:.2f}s, ${record['cost_usd']:.5f}")
    try:
        inv = _to_invoice(record["output"] or {})
        record["parse_error"] = None
    except (ValidationError, TypeError) as e:
        inv = Invoice()
        record["parse_error"] = str(e)[:300]
    return inv, record


if __name__ == "__main__":
    import argparse

    from src.extract.textract_client import load_cached

    ap = argparse.ArgumentParser(description="Structure one cached invoice with Haiku")
    ap.add_argument("doc_id")
    ap.add_argument("--call", action="store_true", help="Allow a real (paid) Bedrock call on cache miss")
    ap.add_argument("--show-input", action="store_true")
    args = ap.parse_args()
    tx = load_cached("invoice", args.doc_id)
    if args.show_input:
        print(build_user_text(tx))
    inv, rec = structure_invoice(args.doc_id, tx, allow_call=args.call)
    print(inv.model_dump_json(indent=2))
