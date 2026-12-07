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
from datetime import datetime, timezone
from decimal import Decimal

from boto3.dynamodb.types import TypeSerializer

from src.schema.invoice import SCALAR_FIELDS

_ser = TypeSerializer()


def to_plain(obj):
    """DynamoDB Decimals -> floats/ints for display and comparison."""
    return json.loads(json.dumps(obj, default=lambda d: float(d) if isinstance(d, Decimal) else str(d)))


def to_dynamo(obj):
    return json.loads(json.dumps(obj, default=str), parse_float=Decimal)


def changed_fields(before: dict, after: dict) -> list[str]:
    out = [f for f in SCALAR_FIELDS if before.get(f) != after.get(f)]
    b_lines, a_lines = before.get("line_items") or [], after.get("line_items") or []
    if len(b_lines) != len(a_lines):
        out.append("line_items")
    else:
        out += [f"line_items[{i}]" for i, (x, y) in enumerate(zip(b_lines, a_lines), start=1) if x != y]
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
