"""Approach 3: the validation agent.

    extract (Textract + Haiku v2)
      -> run validators
      -> failures?  ask Haiku to DECIDE: submit a corrected invoice, or escalate to a human
         (it sees the exact failure messages and the page text; max 2 attempts; per-doc cost cap)
      -> v2 only: if the PDF is a scan (no text layer), a blind second reading of the page IMAGE;
         fields where the two readings disagree go to a human (field-level review)
      -> confidence score, then route: auto_file if confidence >= threshold, else human review
         (with the failed checks / disputed fields attached)

v1 (frozen, threshold 0.99): confidence = OCR word confidence x 0.9 if the page looks tilted.
    Safe, but sends almost every scan to a human.
v2: confidence = 0.5 when the image reading disputes a field, otherwise OCR word confidence.

The only agentic step is the correction call: the model chooses between two tools based on
whether the page actually supports a fix. Everything else is fixed pipeline logic.
Every decision is written to data/agent_runs/<versions>/<doc_id>.json.
"""
from __future__ import annotations

import hashlib
import json
import re
import statistics
import time
from dataclasses import dataclass, field

from src.agent.validators_invoice import Failure, page_text_from_textract, validate_invoice
from src.config.settings import BEDROCK_MODEL_ID, DATA_DIR
from src.config.model_prices import cost_usd, inference_config
from src.extract.bedrock_structure import (
    PROMPT_VERSION, TOOL_SPEC, _client, _to_invoice,
    build_user_text, page_slope, structure_invoice,
)
from src.schema.invoice import Invoice

AGENT_VERSION = "agent-v2"      # correction step: v2 = scoped corrections + value-on-page check; shared by v1/v2 routing
MAX_ATTEMPTS = 2
MAX_COST_PER_DOC_USD = 0.05      # Textract + all Haiku calls; above this, stop and send to review
TILT_SCANNED = 0.005             # |page slope| above this means the page looks scanned/tilted
SCAN_PENALTY = 0.9               # confidence multiplier for scanned-looking pages
AUTO_FILE_THRESHOLD = 0.99       # v1, chosen on dev: lowest t with zero wrong docs auto-filed (README)
AUTO_FILE_THRESHOLD_V2 = 0.80    # v2, chosen on dev with the same rule as v1 (0.80-0.92 identical on dev)
DISPUTED_CONFIDENCE = 0.5        # v2: confidence when the image reading disputes a field

AGENT_CACHE = DATA_DIR / "agent_cache"

CORRECTION_SYSTEM = """You review an invoice extraction that failed automatic validation checks.

You get the OCR output of the page (Textract fields, table rows, and tilt-corrected page text), the previous extraction, and the exact checks that failed. Decide what to do:
- If the page text supports a correction, call submit_corrected_invoice with the COMPLETE corrected invoice (all fields, all line items), changing only what the page supports.
- If the page does not contain enough information to fix it (a value is missing or garbled in the OCR text, or the numbers on the page themselves disagree), call escalate_to_human with a short reason.

Only change the fields involved in the failed checks; leave every other field exactly as it was (changes to other fields are discarded). Never change a value just to make a check pass. Every value must be printed on the page; never fill in a quantity or unit price that the page does not print. A wrong currency should become null if no currency symbol or code is printed. Copy numbers digit by digit from the page text; read 1,08,358.42 as 108358.42."""

ESCALATE_SPEC = {
    "toolSpec": {
        "name": "escalate_to_human",
        "description": "Send this invoice to a human reviewer because the page does not support a fix.",
        "inputSchema": {"json": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
            "required": ["reason"],
        }},
    }
}
SUBMIT_SPEC = {"toolSpec": {**TOOL_SPEC["toolSpec"], "name": "submit_corrected_invoice",
                            "description": "Submit the complete corrected invoice."}}


@dataclass
class AgentResult:
    invoice: Invoice
    route: str                    # "auto_file" or "review"
    confidence: float
    failures: list[dict]
    attempts: int
    escalated: bool
    review_fields: list[dict]     # v2: fields a human should confirm (with both readings)
    cost_usd: float
    latency_s: float
    trace: list[dict] = field(default_factory=list)

    @property
    def document(self) -> Invoice:
        """Type-neutral name used by the pipeline and eval (every doc type's agent returns `.document`)."""
        return self.invoice


def _correction_call(doc_id: str, attempt: int, user_text: str, current: Invoice,
                     failures: list[Failure], allow_call: bool) -> dict:
    payload = json.dumps({"inv": current.model_dump(exclude={"confidence"}),
                          "fails": [f.to_dict() for f in failures]}, sort_keys=True)
    key = hashlib.sha256(payload.encode()).hexdigest()[:12]
    model_slug = re.sub(r"[^A-Za-z0-9._-]", "_", BEDROCK_MODEL_ID)
    path = AGENT_CACHE / f"{AGENT_VERSION}__{PROMPT_VERSION}__{model_slug}" / f"{doc_id}__a{attempt}__{key}.json"
    if path.exists():
        return json.loads(path.read_text())
    if not allow_call:
        raise RuntimeError(f"No cached agent correction for {doc_id} attempt {attempt} and allow_call=False")
    message = (
        f"{user_text}\n\n## Previous extraction\n"
        f"{json.dumps(current.model_dump(exclude={'confidence'}), indent=1, ensure_ascii=False)}\n\n"
        "## Failed checks\n" + "\n".join(f"- [{f.check}] {f.message}" for f in failures)
    )
    start = time.perf_counter()
    resp = _client().converse(
        modelId=BEDROCK_MODEL_ID,
        system=[{"text": CORRECTION_SYSTEM}],
        messages=[{"role": "user", "content": [{"text": message}]}],
        toolConfig={"tools": [SUBMIT_SPEC, ESCALATE_SPEC], "toolChoice": {"any": {}}},
        inferenceConfig=inference_config(BEDROCK_MODEL_ID, 4000),
    )
    latency = time.perf_counter() - start
    usage = resp.get("usage", {})
    tool = next((c["toolUse"] for c in resp["output"]["message"]["content"] if "toolUse" in c), None)
    record = {
        "doc_id": doc_id, "attempt": attempt, "agent_version": AGENT_VERSION,
        "failures_in": [f.to_dict() for f in failures],
        "action": tool["name"] if tool else None,
        "tool_input": tool["input"] if tool else None,
        "input_tokens": usage.get("inputTokens", 0), "cache_read_input_tokens": usage.get("cacheReadInputTokens", 0),
        "cache_write_input_tokens": usage.get("cacheWriteInputTokens", 0), "output_tokens": usage.get("outputTokens", 0),
        "latency_s": round(latency, 3),
        "cost_usd": cost_usd(BEDROCK_MODEL_ID, usage.get("inputTokens", 0), usage.get("outputTokens", 0),
                             usage.get("cacheReadInputTokens", 0), usage.get("cacheWriteInputTokens", 0)),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")
    print(f"[agent] {doc_id} attempt {attempt}: {record['action']} ({record['cost_usd']:.5f} USD)")
    return record


# Which fields a correction may change, per failed check. Anything else it changes is discarded.
FIELDS_FOR_CHECK = {
    "date": {"invoice_date"},
    "subtotal_tax_total": {"subtotal", "tax", "total"},
    "lines_sum_subtotal": {"line_items", "subtotal"},
    "line_math": {"line_items"},
    "currency_marker": {"currency"},
}
CORRECTABLE = ["vendor_name", "invoice_date", "invoice_number", "currency", "subtotal", "tax", "total", "line_items"]


def allowed_fields(failures: list[Failure]) -> set[str]:
    allowed: set[str] = set()
    for f in failures:
        # "required" and "not_on_page" name the field directly (line_items[3] -> line_items)
        allowed |= FIELDS_FOR_CHECK.get(f.check, {f.field.split("[")[0]})
    return allowed


def scoped_merge(previous: Invoice, corrected: Invoice, allowed: set[str]) -> tuple[Invoice, list[str]]:
    """Take from the correction only the fields the failed checks allow; keep everything else.

    Also: a correction may not invent a line-item column (quantity / unit_price) that the previous
    extraction had empty on every line, because that column is not printed on the page.
    Returns the merged invoice and a list of changes that were discarded (logged in the trace).
    """
    prev, new = previous.model_dump(exclude={"confidence"}), corrected.model_dump(exclude={"confidence"})
    merged, discarded = dict(prev), []
    for f in CORRECTABLE:
        if new[f] == prev[f]:
            continue
        if f not in allowed:
            discarded.append(f"{f}: kept {prev[f]!r}, discarded {new[f]!r}"[:200])
            continue
        merged[f] = new[f]
    if "line_items" in allowed and prev["line_items"]:
        for col in ("quantity", "unit_price"):
            if all(li[col] is None for li in prev["line_items"]) and any(li[col] is not None for li in merged["line_items"]):
                merged["line_items"] = [{**li, col: None} for li in merged["line_items"]]
                discarded.append(f"line_items.{col}: column is not printed; discarded invented values")
    return Invoice(**merged), discarded


def confidence_score(textract_response: dict, failures: list[Failure]) -> tuple[float, dict]:
    """0 if any check fails. Otherwise mean Textract word confidence (0-1), times SCAN_PENALTY if tilted."""
    doc = textract_response["ExpenseDocuments"][0]
    words = [b["Confidence"] for b in doc.get("Blocks", []) if b.get("BlockType") == "WORD"]
    lines = [b for b in doc.get("Blocks", []) if b.get("BlockType") == "LINE"]
    ocr = statistics.mean(words) / 100 if words else 0.0
    slope = page_slope(lines)
    scanned = abs(slope) > TILT_SCANNED
    conf = 0.0 if failures else ocr * (SCAN_PENALTY if scanned else 1.0)
    return round(conf, 4), {"ocr_mean_word_conf": round(ocr, 4), "page_slope": slope, "scanned_looking": scanned}


def process_invoice(doc_id: str, textract_response: dict, *, allow_call: bool = False,
                    version: str = "v1", threshold: float | None = None) -> AgentResult:
    if threshold is None:
        threshold = AUTO_FILE_THRESHOLD if version == "v1" else AUTO_FILE_THRESHOLD_V2
    meta = textract_response.get("_idp_meta", {})
    cost = meta.get("est_cost_usd", 0.0)
    latency = meta.get("latency_s", 0.0)
    trace = [{"step": "textract", "cost_usd": cost, "latency_s": latency}]

    inv, rec = structure_invoice(doc_id, textract_response, allow_call=allow_call)
    cost += rec["cost_usd"]
    latency += rec["latency_s"]
    trace.append({"step": "structure", "prompt_version": PROMPT_VERSION, "cost_usd": rec["cost_usd"],
                  "latency_s": rec["latency_s"], "output": inv.model_dump(exclude={"confidence"})})

    page_text = page_text_from_textract(textract_response)
    failures = validate_invoice(inv, page_text)
    trace.append({"step": "validate", "failures": [f.to_dict() for f in failures]})

    attempts, escalated = 0, False
    user_text = build_user_text(textract_response) if failures else ""
    while failures and attempts < MAX_ATTEMPTS:
        if cost >= MAX_COST_PER_DOC_USD:
            trace.append({"step": "cost_cap", "cost_usd": cost, "decision": "stop, send to review"})
            break
        attempts += 1
        r = _correction_call(doc_id, attempts, user_text, inv, failures, allow_call)
        cost += r["cost_usd"]
        latency += r["latency_s"]
        step = {"step": "correct", "attempt": attempts, "action": r["action"], "cost_usd": r["cost_usd"],
                "latency_s": r["latency_s"]}
        if r["action"] == "escalate_to_human":
            escalated = True
            step["reason"] = (r["tool_input"] or {}).get("reason")
            trace.append(step)
            break
        if r["action"] == "submit_corrected_invoice" and r["tool_input"]:
            try:
                proposed = _to_invoice(r["tool_input"])
                allowed = allowed_fields(failures)
                inv, discarded = scoped_merge(inv, proposed, allowed)
                step["allowed_fields"] = sorted(allowed)
                step["discarded_changes"] = discarded
            except Exception as e:  # malformed correction: keep the previous extraction
                step["parse_error"] = str(e)[:200]
        failures = validate_invoice(inv, page_text)
        step["failures_after"] = [f.to_dict() for f in failures]
        step["output"] = inv.model_dump(exclude={"confidence"})
        trace.append(step)

    conf, signals = confidence_score(textract_response, failures)
    review_fields: list[dict] = []
    if version == "v2":
        from pathlib import Path

        from src.agent.vision_check import compare, read_image
        from src.extract.pdf_utils import has_text_layer

        pdf_path = Path(meta.get("source_file") or DATA_DIR / "raw" / "invoice" / f"{doc_id}.pdf")
        if not pdf_path.exists():
            pdf_path = DATA_DIR / "raw" / "invoice" / f"{doc_id}.pdf"
        scanned = not has_text_layer(pdf_path)
        signals["scanned"] = scanned
        conf = 0.0 if failures else signals["ocr_mean_word_conf"]  # v2 drops the blanket scan penalty
        if scanned and not failures and not escalated:
            v = read_image(doc_id, pdf_path, allow_call=allow_call)
            cost += v["cost_usd"]
            latency += v["latency_s"]
            review_fields = compare(inv, v["reading"])
            trace.append({"step": "image_check", "cost_usd": v["cost_usd"], "latency_s": v["latency_s"],
                          "disputed_fields": review_fields})
            if review_fields:
                conf = min(conf, DISPUTED_CONFIDENCE)
    if escalated:
        conf = 0.0
    route = "auto_file" if conf >= threshold else "review"
    inv = inv.model_copy(update={"confidence": conf})
    trace.append({"step": "route", "version": version, "confidence": conf, "signals": signals,
                  "threshold": threshold, "route": route, "failures": [f.to_dict() for f in failures],
                  "review_fields": review_fields, "total_cost_usd": round(cost, 6)})
    return AgentResult(inv, route, conf, [f.to_dict() for f in failures], attempts, escalated,
                       review_fields, round(cost, 6), round(latency, 3), trace)
