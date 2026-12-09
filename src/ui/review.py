"""Review-queue logic, kept separate from the Streamlit page so it can be tested without AWS.

A human decision is written as ONE DynamoDB transaction across two tables:
  1. update the document record (only if it is still `needs_review`, so two reviewers cannot both
     decide, and a pipeline retry cannot be overwritten), and
  2. insert an append-only audit item: who, when, action, the fields before and after, and which
     fields changed.
Either both writes happen or neither does, so there is never an edit without an audit entry.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from decimal import Decimal

from boto3.dynamodb.types import TypeSerializer

_ser = TypeSerializer()


def to_plain(obj):
    """DynamoDB Decimals -> floats/ints for display and comparison."""
    return json.loads(json.dumps(obj, default=lambda d: float(d) if isinstance(d, Decimal) else str(d)))


def to_dynamo(obj):
    return json.loads(json.dumps(obj, default=str), parse_float=Decimal)


NOT_COMPARED = {"confidence"}  # set by the pipeline, not a field a reviewer edits


def changed_fields(before: dict, after: dict) -> list[str]:
    """Fields a reviewer changed, for any document type. Tables of rows are compared row by row
    (`line_items[2]`); if the number of rows changed, the whole table is reported."""
    keys = [k for k in dict.fromkeys([*before, *after]) if k not in NOT_COMPARED]
    out = []
    for k in keys:
        b, a = before.get(k), after.get(k)
        rows = isinstance(b, list) and isinstance(a, list) and all(isinstance(r, dict) for r in b + a)
        if rows and len(b) == len(a):
            out += [f"{k}[{i}]" for i, (x, y) in enumerate(zip(b, a), start=1) if x != y]
        elif b != a and not (b in (None, []) and a in (None, [])):
            out.append(k)
    return out


def decision_transaction(*, table: str, audit_table: str, customer_id: str, doc_id: str,
                         action: str, before: dict, after: dict, reviewer: str, aws_identity: str,
                         note: str = "", now: str | None = None) -> list[dict]:
    """The TransactItems for one human decision (action: 'approve' or 'reject')."""
    if action not in ("approve", "reject"):
        raise ValueError(action)
    if not reviewer.strip():
        raise ValueError("reviewer name is required for the audit log")
    now = now or datetime.now(timezone.utc).isoformat()
    changes = changed_fields(before, after) if action == "approve" else []
    status = "human_approved" if action == "approve" else "rejected"
    audit = {
        "customer_id": customer_id,
        "audit_id": f"{now}#{doc_id}",
        "doc_id": doc_id,
        "action": "approve_with_edits" if changes else action,
        "reviewer": reviewer.strip(),
        "aws_identity": aws_identity,
        "at": now,
        "changed_fields": changes,
        "before": before,
        "after": after if action == "approve" else before,
        "note": note,
    }
    return [
        {"Update": {
            "TableName": table,
            "Key": {"customer_id": {"S": customer_id}, "doc_id": {"S": doc_id}},
            "UpdateExpression": "SET #s = :s, extracted = :x, reviewed_by = :r, reviewed_at = :t",
            "ConditionExpression": "#s = :q",
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": {
                ":s": _ser.serialize(status), ":q": _ser.serialize("needs_review"),
                ":x": _ser.serialize(to_dynamo(after if action == "approve" else before)),
                ":r": _ser.serialize(reviewer.strip()), ":t": _ser.serialize(now),
            },
        }},
        {"Put": {
            "TableName": audit_table,
            "Item": {k: _ser.serialize(v) for k, v in to_dynamo(audit).items()},
            "ConditionExpression": "attribute_not_exists(audit_id)",
        }},
    ]


# ---- table editing helpers (Streamlit's table editor cannot edit list cells, e.g. claim modifiers)

def is_blank(v) -> bool:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return True
    if isinstance(v, (list, tuple)):
        return len(v) == 0
    return str(v).strip() == ""


def split_list(text) -> list[str]:
    """'25, 59' -> ['25', '59']; blank -> []."""
    return [] if is_blank(text) else [p.strip() for p in str(text).split(",") if p.strip()]


def rows_for_editor(rows: list[dict], list_cols: list[str]) -> list[dict]:
    """List cells become comma-separated text so the editor can change them."""
    return [{k: (", ".join(v) if k in list_cols and isinstance(v, list) else v) for k, v in r.items()} for r in rows]


def rows_from_editor(records: list[dict], list_cols: list[str]) -> list[dict]:
    """Editor rows back to schema rows: blanks -> None (or [] for list columns); empty rows dropped."""
    out = []
    for r in records:
        if all(is_blank(v) for v in r.values()):
            continue
        out.append({k: (split_list(v) if k in list_cols else (None if is_blank(v) else v)) for k, v in r.items()})
    return out


def pick(doc: dict, key: str):
    """Value of a changed_fields entry: 'total' -> doc['total'], 'service_lines[2]' -> 2nd row."""
    if key.endswith("]") and "[" in key:
        name, idx = key[:-1].split("[")
        rows = doc.get(name) or []
        i = int(idx) - 1
        return rows[i] if 0 <= i < len(rows) else None
    return doc.get(key)
