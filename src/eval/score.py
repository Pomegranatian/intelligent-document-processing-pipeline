"""Score a predicted Invoice against ground truth.

Matching rules (normalized exact match):
- Text: casefold, collapse whitespace, strip surrounding punctuation. Internal punctuation counts.
- Numbers: equal to the cent (|a - b| < 0.005).
- Dates: ISO strings must be equal.
- None == None counts as correct (the field is genuinely absent).

Line items: each true line is matched to at most one predicted line, where
description, quantity, unit_price and amount must all match.
line_accuracy = matched / max(#true, #predicted), so extra or missing lines both cost.

A doc is "fully correct" when every scalar field is correct and every line matches.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from src.schema.invoice import SCALAR_FIELDS, Invoice, LineItem

NUMERIC = {"subtotal", "tax", "total", "quantity", "unit_price", "amount"}


def norm_text(s: str | None) -> str | None:
    if s is None:
        return None
    s = re.sub(r"\s+", " ", s.casefold()).strip()
    return s.strip(" .,:;#-") or None


def values_match(name: str, pred, truth) -> bool:
    if pred is None or truth is None:
        return pred is None and truth is None
    if name in NUMERIC:
        return abs(float(pred) - float(truth)) < 0.005
    return norm_text(str(pred)) == norm_text(str(truth))


def line_matches(pred: LineItem, truth: LineItem) -> bool:
    return all(values_match(f, getattr(pred, f), getattr(truth, f)) for f in ("description", "quantity", "unit_price", "amount"))


@dataclass
class DocScore:
    doc_id: str
    fields: dict[str, bool]
    lines_matched: int
    lines_true: int
    lines_pred: int
    errors: list[str] = field(default_factory=list)

    @property
    def field_accuracy(self) -> float:
        return sum(self.fields.values()) / len(self.fields)

    @property
    def line_accuracy(self) -> float:
        denom = max(self.lines_true, self.lines_pred)
        return 1.0 if denom == 0 else self.lines_matched / denom

    @property
    def fully_correct(self) -> bool:
        return all(self.fields.values()) and self.lines_matched == self.lines_true == self.lines_pred


def score_invoice(doc_id: str, pred: Invoice, truth: Invoice) -> DocScore:
    fields, errors = {}, []
    for f in SCALAR_FIELDS:
        ok = values_match(f, getattr(pred, f), getattr(truth, f))
        fields[f] = ok
        if not ok:
            errors.append(f"{f}: predicted {getattr(pred, f)!r}, expected {getattr(truth, f)!r}")
    unused = list(pred.line_items)
    matched = 0
    for t in truth.line_items:
        hit = next((p for p in unused if line_matches(p, t)), None)
        if hit is not None:
            unused.remove(hit)
            matched += 1
        else:
            errors.append(f"line missing/wrong: {t.model_dump()}")
    return DocScore(doc_id, fields, matched, len(truth.line_items), len(pred.line_items), errors)


def aggregate(scores: list[DocScore]) -> dict:
    n = len(scores)
    if n == 0:
        return {"docs": 0}
    per_field = {f: sum(s.fields[f] for s in scores) / n for f in scores[0].fields}  # any doc type
    return {
        "docs": n,
        "field_accuracy": sum(s.field_accuracy for s in scores) / n,
        "line_accuracy": sum(s.line_accuracy for s in scores) / n,
        "fully_correct_rate": sum(s.fully_correct for s in scores) / n,
        "per_field": per_field,
    }
