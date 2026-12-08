"""Score a predicted CMS-1500 claim against ground truth.

Same rules as the invoice scorer (src/eval/score.py), adapted to claims:
- Fields: the six single-value fields plus the diagnosis code list as one field (all codes, in
  order, dot included: E11.9 is right, E119 is not).
- Service lines: a true line matches a predicted line when date, place of service, procedure
  code, modifiers, diagnosis pointer, charge and units all match.
  line_accuracy = matched / max(#true, #predicted).
- Fully correct = every field right and every service line matched, nothing extra.
"""
from __future__ import annotations

from src.eval.score import DocScore, norm_text
from src.schema.cms1500 import SCALAR_FIELDS, Cms1500Claim, ServiceLine

NUMERIC = {"total_charge", "charge", "units"}
LINE_FIELDS = ["date_of_service", "place_of_service", "procedure_code", "modifiers", "diagnosis_pointer",
               "charge", "units"]


def _match(name: str, pred, truth) -> bool:
    if isinstance(truth, list) or isinstance(pred, list):
        return [norm_text(str(x)) for x in pred or []] == [norm_text(str(x)) for x in truth or []]
    if pred is None or truth is None:
        return pred is None and truth is None
    if name in NUMERIC:
        return abs(float(pred) - float(truth)) < 0.005
    return norm_text(str(pred)) == norm_text(str(truth))


def line_matches(pred: ServiceLine, truth: ServiceLine) -> bool:
    return all(_match(f, getattr(pred, f), getattr(truth, f)) for f in LINE_FIELDS)


def score_claim(doc_id: str, pred: Cms1500Claim, truth: Cms1500Claim) -> DocScore:
    fields, errors = {}, []
    for f in SCALAR_FIELDS + ["diagnosis_codes"]:
        ok = _match(f, getattr(pred, f), getattr(truth, f))
        fields[f] = ok
        if not ok:
            errors.append(f"{f}: predicted {getattr(pred, f)!r}, expected {getattr(truth, f)!r}")
    unused = list(pred.service_lines)
    matched = 0
    for t in truth.service_lines:
        hit = next((p for p in unused if line_matches(p, t)), None)
        if hit is not None:
            unused.remove(hit)
            matched += 1
        else:
            errors.append(f"service line missing/wrong: {t.model_dump()}")
    return DocScore(doc_id, fields, matched, len(truth.service_lines), len(pred.service_lines), errors)
