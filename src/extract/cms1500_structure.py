"""Approach 2 for claims: Claude Haiku (Bedrock) turns Textract output into the claim schema.

Input to the model: the page text with each line's position in form points (tilt-corrected, the
same projection-profile estimate as invoices), a short map of where the boxes are on the 02/12
form, and Textract's query answers as hints. The model answers through a forced tool call.
Every call is cached in data/llm_cache/cms1500/<prompt_version>__<model>/<doc_id>.json.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from pydantic import ValidationError

from src.config.settings import BEDROCK_MODEL_ID, DATA_DIR
from src.config.model_prices import cost_usd, inference_config
from src.extract.bedrock_structure import _center, _client, page_slope
from src.extract.textract_client import query_answers
from src.schema.cms1500 import Cms1500Claim, ServiceLine

# cms-v1: first version (dev run: field 94.8%, line 73.2%, fully correct 33.3%).
# cms-v2 (tuned on dev only, from the cms-v1 dev errors): 24E pointer letters were read as
# modifiers (25 of 46 errors); box 21 codes in the E-H row were missed and query hints filled
# empty slots with repeats; box 32 facility taken as the billing provider.
PROMPT_VERSION = "cms-v2"
LLM_CACHE = DATA_DIR / "llm_cache"
PAGE_W, PAGE_H = 684, 864  # the form in points; positions below use the same units
ROW_TOLERANCE_PT = 4.0     # text lines this close in y are printed as one row

SYSTEM_PROMPT = """You convert OCR output from one CMS-1500 (02/12) health insurance claim form into structured data.
Record the claim by calling the record_claim tool exactly once.

Where things are on the form (x, y in points from the top-left of a 684 x 864 page; scans can be shifted or tilted a few points):
- Box 1a insured's ID: top right, y about 150, x 411-629.
- Box 2 patient's name: y about 175, x 60-266. Box 3 birth date: same row, x 266-345, printed MM DD YYYY.
- Box 21 diagnosis codes: y about 505-540, letters A-L in rows of four: A B C D (y about 513), E F G H (about 525), I J K L (about 537). Columns x about 75, 170, 264, 357.
  A code is printed just right of its letter label (x about 85-110, 178-205, 270-300, 365-390) and can sit a few points above or below the label's row, so OCR may put it on its own page-text row (for example "y 522: 86:R509 | 181:R059" holds codes E and F). Assign each code to the slot by its x column and nearest letter row. Read all twelve slots.
- Box 24 service lines: up to 6 rows. Data row n sits at y about 584 + 24 x (n - 1); the shaded strip just above each row is empty.
  Columns: 24A From date x 60-122 (MM DD YY), To date x 122-187, 24B place of service x 187-210, 24C EMG x 210-232,
  24D procedure code x 232-284 and modifiers x 284-370 (up to four 2-character modifiers, usually 2 digits or a letter and a digit such as 25, 59, GT; most lines have none),
  24E diagnosis pointer x 370-411 (one to four letters A-L such as A, AB, BCD: these letters are the pointer, never modifiers),
  24F charges x 411-475 (dollars, then cents in their own column: "286 99" is 286.99), 24G units x 475-504, 24J rendering NPI x 540-629.
- Box 28 total charge: y about 728, x 412-491, dollars and cents columns like 24F.
- Box 31 is the signing physician, box 32 the service facility: neither is the billing provider.
- Box 33 billing provider: x 412-629, y about 745-775. Its FIRST line is the billing provider name. Text at x below 412 in that band (box 32 facility, box 31 signer) is never the billing provider. Box 33a (bottom of box 33, after "a.", y about 788) holds the 10-digit billing NPI; the form prints a large "NPI" label in that box, so OCR may split or merge the digits with that label.

Rules:
- Copy values exactly as printed. Never invent a value: use null (or an empty list) when the page does not show it.
- patient_name exactly as printed, usually "LAST, FIRST M".
- Dates as YYYY-MM-DD. Two-digit years in box 24 are 20YY.
- diagnosis_codes: the codes printed in box 21 in letter order A, B, C, ... (all of A-L that are filled). Take them from the page text only: a query hint for an empty slot is not a code, a lone letter is a slot label, and a code printed once is listed once. Box 21 prints ICD-10 codes WITHOUT the decimal point; put it back after the third character (E119 -> E11.9, S93401A -> S93.401A, Z23 stays Z23).
- service_lines: one entry per filled row of box 24, top to bottom. Use the y positions to keep each row's values together.
- billing_provider_npi: exactly 10 digits or null.
- The Textract query answers given below are hints from a separate reader. They are often right for single boxes but can be wrong, merged with neighboring text, or answered for empty boxes. Trust the page text and positions over them."""

TOOL_SPEC = {"toolSpec": {
    "name": "record_claim",
    "description": "Record the structured fields of one CMS-1500 claim.",
    "inputSchema": {"json": {
        "type": "object",
        "properties": {
            "patient_name": {"type": ["string", "null"]},
            "patient_dob": {"type": ["string", "null"], "description": "YYYY-MM-DD"},
            "insured_id": {"type": ["string", "null"]},
            "diagnosis_codes": {"type": "array", "items": {"type": "string"}},
            "service_lines": {"type": "array", "items": {"type": "object", "properties": {
                "date_of_service": {"type": ["string", "null"], "description": "24A From, YYYY-MM-DD"},
                "place_of_service": {"type": ["string", "null"]},
                "procedure_code": {"type": ["string", "null"]},
                "modifiers": {"type": "array", "items": {"type": "string"}},
                "diagnosis_pointer": {"type": ["string", "null"]},
                "charge": {"type": ["number", "null"]},
                "units": {"type": ["number", "null"]},
            }, "required": ["date_of_service", "place_of_service", "procedure_code", "modifiers",
                            "diagnosis_pointer", "charge", "units"]}},
            "total_charge": {"type": ["number", "null"]},
            "billing_provider_name": {"type": ["string", "null"]},
            "billing_provider_npi": {"type": ["string", "null"]},
        },
        "required": ["patient_name", "patient_dob", "insured_id", "diagnosis_codes", "service_lines",
                     "total_charge", "billing_provider_name", "billing_provider_npi"],
    }},
}}


def build_user_text(response: dict) -> str:
    out = ["## Textract query answers (hints; alias | answer | confidence %)"]
    for alias, ans in query_answers(response).items():
        out.append(f"- {alias} | {ans[0]!r} | {ans[1]:.0f}" if ans else f"- {alias} | (no answer)")
    rows, slope = page_rows(response)
    out.append(f"\n## Page text by row, top to bottom (y in points, corrected for page tilt, slope {slope:+.4f}; "
               f"each item is x:text, left to right)")
    for y, items in rows:
        out.append(f"y {y:.0f}: " + " | ".join(f"{x:.0f}:{t}" for x, t in items))
    return "\n".join(out)


def page_rows(response: dict) -> tuple[list[tuple[float, list[tuple[float, str]]]], float]:
    """Textract LINE blocks grouped into rows: [(y, [(x, text), ...left to right]), ...] in points,
    y corrected for page tilt. Also returns the tilt slope."""
    lines = [b for b in response.get("Blocks", []) if b.get("BlockType") == "LINE"]
    slope = page_slope(lines)
    items = sorted(((y - slope * x) * PAGE_H, x * PAGE_W, b["Text"]) for b in lines for x, y in [_center(b)])
    rows, row = [], []
    for item in items + [(float("inf"), 0.0, "")]:
        if row and item[0] - row[0][0] > ROW_TOLERANCE_PT:
            rows.append((sum(r[0] for r in row) / len(row), [(x, t) for _, x, t in sorted(row, key=lambda r: r[1])]))
            row = []
        row.append(item)
    return rows, slope


def _to_claim(data: dict) -> Cms1500Claim:
    lines = [ServiceLine(**{k: v for k, v in (li or {}).items() if k in ServiceLine.model_fields}
                         | {"modifiers": [m for m in (li or {}).get("modifiers") or [] if m]})
             for li in data.get("service_lines") or []]
    data = {k: v for k, v in data.items() if k in Cms1500Claim.model_fields and k != "service_lines"}
    data["diagnosis_codes"] = [c for c in data.get("diagnosis_codes") or [] if c]
    return Cms1500Claim(**data, service_lines=lines)


def _cache_path(doc_id: str) -> Path:
    model_slug = re.sub(r"[^A-Za-z0-9._-]", "_", BEDROCK_MODEL_ID)
    return LLM_CACHE / "cms1500" / f"{PROMPT_VERSION}__{model_slug}" / f"{doc_id}.json"


def structure_claim(doc_id: str, textract_response: dict, *, allow_call: bool = False) -> tuple[Cms1500Claim, dict]:
    """Return (claim, log record). Uses the cache; calls Bedrock only if allow_call=True."""
    path = _cache_path(doc_id)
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
            toolConfig={"tools": [TOOL_SPEC], "toolChoice": {"tool": {"name": "record_claim"}}},
            inferenceConfig=inference_config(BEDROCK_MODEL_ID, 4000),
        )
        latency = time.perf_counter() - start
        usage = resp.get("usage", {})
        tool_input = next((c["toolUse"]["input"] for c in resp["output"]["message"]["content"] if "toolUse" in c), None)
        record = {
            "doc_id": doc_id, "model_id": BEDROCK_MODEL_ID, "prompt_version": PROMPT_VERSION,
            "input_text": user_text, "output": tool_input, "stop_reason": resp.get("stopReason"),
            "input_tokens": usage.get("inputTokens", 0), "cache_read_input_tokens": usage.get("cacheReadInputTokens", 0),
        "cache_write_input_tokens": usage.get("cacheWriteInputTokens", 0), "output_tokens": usage.get("outputTokens", 0),
            "latency_s": round(latency, 3),
            "cost_usd": cost_usd(BEDROCK_MODEL_ID, usage.get("inputTokens", 0), usage.get("outputTokens", 0),
                             usage.get("cacheReadInputTokens", 0), usage.get("cacheWriteInputTokens", 0)),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
        print(f"[haiku] {doc_id}: {record['input_tokens']} in / {record['output_tokens']} out, "
              f"{latency:.2f}s, ${record['cost_usd']:.5f}")
    try:
        claim = _to_claim(record["output"] or {})
        record["parse_error"] = None
    except (ValidationError, TypeError) as e:
        claim = Cms1500Claim()
        record["parse_error"] = str(e)[:300]
    return claim, record
