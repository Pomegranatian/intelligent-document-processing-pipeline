"""Approach 3 for claims: the validation agent (same design as the invoice agent in loop.py).

    extract (Textract Queries + Haiku cms-v2)
      -> run validators (format, NPI check digit, sums, dates, value-on-page, box 33 position)
      -> failures?  ask Haiku to DECIDE: submit a corrected claim, or escalate to a human
         (it sees the exact failure messages and the page text; max 2 attempts; per-doc cost cap)
      -> confidence = 0 if any check still fails, else mean Textract word confidence
      -> route: auto_file if confidence >= threshold, else human review with the failures attached

Guards (same rules as invoices): a correction may only change the fields named by the failed
checks (scoped merge), and every value must be printed on the page (re-validated after each
correction). No image cross-check for claims yet.
Every Bedrock call is cached in data/agent_cache/<agent>__<prompt>__<model>/.
"""
from __future__ import annotations

import hashlib
import json
import re
import statistics
import time

from src.agent.loop import ESCALATE_SPEC, MAX_ATTEMPTS, MAX_COST_PER_DOC_USD, AgentResult
from src.agent.validators_cms1500 import Failure, page_text_from_textract, validate_claim
from src.config.settings import BEDROCK_MODEL_ID, DATA_DIR
from src.config.model_prices import cost_usd, inference_config
from src.extract.bedrock_structure import _client
from src.extract.cms1500_structure import (
    PROMPT_VERSION, SYSTEM_PROMPT, TOOL_SPEC, _to_claim, build_user_text, structure_claim,
)
from src.schema.cms1500 import Cms1500Claim

AGENT_VERSION = "cms-agent-v1"
AUTO_FILE_THRESHOLD = 0.80  # chosen on dev (cms-agent-v1): 0.50-0.95 all auto-file 17/30 with 0 wrong; same value as invoices v2
AGENT_CACHE = DATA_DIR / "agent_cache"

FORM_MAP = SYSTEM_PROMPT.split("Where things are on the form", 1)[1]
CORRECTION_SYSTEM = f"""You review the extraction of one CMS-1500 (02/12) claim form that failed automatic validation checks.

You get the OCR output of the page (Textract query answers as hints, and tilt-corrected page text by row with x positions), the previous extraction, and the exact checks that failed. Decide what to do:
- If the page text supports a correction, call submit_corrected_claim with the COMPLETE corrected claim (all fields, all service lines), changing only what the page supports.
- If the page does not contain enough information to fix it (a value is missing or garbled in the OCR text, or the numbers printed on the form themselves disagree), call escalate_to_human with a short reason.

Only change the fields involved in the failed checks; changes to other fields are discarded. Never change a value just to make a check pass: every value must be printed on the page. A billing NPI that is not 10 digits with a valid check digit on the page should become null rather than be guessed.

Where things are on the form{FORM_MAP}"""

SUBMIT_SPEC = {"toolSpec": {**TOOL_SPEC["toolSpec"], "name": "submit_corrected_claim",
                            "description": "Submit the complete corrected claim."}}

# Which fields a correction may change, per failed check. "required" and "not_on_page" name the
# field directly (service_lines[2] -> service_lines).
FIELDS_FOR_CHECK = {
    "icd10_format": {"diagnosis_codes"},
    "duplicate_diagnosis": {"diagnosis_codes"},
    "procedure_format": {"service_lines"},
    "modifier_format": {"service_lines"},
    "pos_format": {"service_lines"},
    "pointer": {"service_lines", "diagnosis_codes"},   # a pointer can fail because a code was missed
    "npi_check": {"billing_provider_npi"},
    "dob_before_service": {"patient_dob", "service_lines"},
    "lines_sum_total": {"service_lines", "total_charge"},
    "billing_box": {"billing_provider_name"},
    "box21_codes": {"diagnosis_codes"},
    "line_columns": {"service_lines"},
}
CORRECTABLE = ["patient_name", "patient_dob", "insured_id", "diagnosis_codes", "service_lines",
               "total_charge", "billing_provider_name", "billing_provider_npi"]


def allowed_fields(failures: list[Failure]) -> set[str]:
    allowed: set[str] = set()
    for f in failures:
        allowed |= FIELDS_FOR_CHECK.get(f.check, {f.field.split("[")[0]})
    return allowed


def scoped_merge(previous: Cms1500Claim, corrected: Cms1500Claim, allowed: set[str]) -> tuple[Cms1500Claim, list[str]]:
    prev, new = previous.model_dump(exclude={"confidence"}), corrected.model_dump(exclude={"confidence"})
    merged, discarded = dict(prev), []
    for f in CORRECTABLE:
        if new[f] == prev[f]:
            continue
        if f not in allowed:
            discarded.append(f"{f}: kept {prev[f]!r}, discarded {new[f]!r}"[:200])
            continue
        merged[f] = new[f]
    return Cms1500Claim(**merged), discarded


def _correction_call(doc_id: str, attempt: int, user_text: str, current: Cms1500Claim,
                     failures: list[Failure], allow_call: bool) -> dict:
    payload = json.dumps({"claim": current.model_dump(exclude={"confidence"}),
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


def confidence_score(textract_response: dict, failures: list[Failure]) -> tuple[float, dict]:
    """0 if any check fails, else mean Textract word confidence (0-1)."""
    words = [b["Confidence"] for b in textract_response.get("Blocks", []) if b.get("BlockType") == "WORD"]
    ocr = statistics.mean(words) / 100 if words else 0.0
    return (0.0 if failures else round(ocr, 4)), {"ocr_mean_word_conf": round(ocr, 4)}


def process_claim(doc_id: str, textract_response: dict, *, allow_call: bool = False,
                  version: str = "v1", threshold: float | None = None) -> AgentResult:
    """`version` is accepted for the shared agent interface; claims have one routing version."""
    threshold = AUTO_FILE_THRESHOLD if threshold is None else threshold
    meta = textract_response.get("_idp_meta", {})
    cost, latency = meta.get("est_cost_usd", 0.0), meta.get("latency_s", 0.0)
    trace = [{"step": "textract", "cost_usd": cost, "latency_s": latency}]

    claim, rec = structure_claim(doc_id, textract_response, allow_call=allow_call)
    cost += rec["cost_usd"]
    latency += rec["latency_s"]
    trace.append({"step": "structure", "prompt_version": PROMPT_VERSION, "cost_usd": rec["cost_usd"],
                  "latency_s": rec["latency_s"], "output": claim.model_dump(exclude={"confidence"})})

    page_text = page_text_from_textract(textract_response)

    def check(c: Cms1500Claim) -> list[Failure]:
        return validate_claim(c, page_text, response=textract_response)

    failures = check(claim)
    trace.append({"step": "validate", "failures": [f.to_dict() for f in failures]})

    attempts, escalated = 0, False
    user_text = build_user_text(textract_response) if failures else ""
    while failures and attempts < MAX_ATTEMPTS:
        if cost >= MAX_COST_PER_DOC_USD:
            trace.append({"step": "cost_cap", "cost_usd": cost, "decision": "stop, send to review"})
            break
        attempts += 1
        r = _correction_call(doc_id, attempts, user_text, claim, failures, allow_call)
        cost += r["cost_usd"]
        latency += r["latency_s"]
        step = {"step": "correct", "attempt": attempts, "action": r["action"], "cost_usd": r["cost_usd"],
                "latency_s": r["latency_s"]}
        if r["action"] == "escalate_to_human":
            escalated = True
            step["reason"] = (r["tool_input"] or {}).get("reason")
            trace.append(step)
            break
        if r["action"] == "submit_corrected_claim" and r["tool_input"]:
            try:
                allowed = allowed_fields(failures)
                claim, discarded = scoped_merge(claim, _to_claim(r["tool_input"]), allowed)
                step["allowed_fields"] = sorted(allowed)
                step["discarded_changes"] = discarded
            except Exception as e:  # malformed correction: keep the previous extraction
                step["parse_error"] = str(e)[:200]
        failures = check(claim)
        step["failures_after"] = [f.to_dict() for f in failures]
        step["output"] = claim.model_dump(exclude={"confidence"})
        trace.append(step)

    conf, signals = confidence_score(textract_response, failures)
    if escalated:
        conf = 0.0
    route = "auto_file" if conf >= threshold else "review"
    claim = claim.model_copy(update={"confidence": conf})
    trace.append({"step": "route", "version": AGENT_VERSION, "confidence": conf, "signals": signals,
                  "threshold": threshold, "route": route, "failures": [f.to_dict() for f in failures],
                  "total_cost_usd": round(cost, 6)})
    return AgentResult(claim, route, conf, [f.to_dict() for f in failures], attempts, escalated,
                       [], round(cost, 6), round(latency, 3), trace)
