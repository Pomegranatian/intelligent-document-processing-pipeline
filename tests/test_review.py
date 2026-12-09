import pytest

from src.ui.review import changed_fields, decision_transaction

BEFORE = {"vendor_name": "Dodson and Vance", "invoice_number": "A-1", "invoice_date": "2025-07-21",
          "currency": None, "subtotal": 10.0, "tax": 0.0, "total": 10.0,
          "line_items": [{"description": "Lamp", "quantity": None, "unit_price": None, "amount": 10.0}]}


def test_changed_fields():
    after = {**BEFORE, "vendor_name": "Larson, Dodson and Vance"}
    assert changed_fields(BEFORE, after) == ["vendor_name"]
    after2 = {**BEFORE, "line_items": [{**BEFORE["line_items"][0], "amount": 11.0}]}
    assert changed_fields(BEFORE, after2) == ["line_items[1]"]


def test_decision_is_one_conditional_transaction_with_audit():
    after = {**BEFORE, "vendor_name": "Larson, Dodson and Vance"}
    items = decision_transaction(table="docs", audit_table="audit", customer_id="c", doc_id="d",
                                 action="approve", before=BEFORE, after=after, reviewer="Siddhi",
                                 aws_identity="arn:aws:iam::0:user/idp-dev", now="2026-12-07T00:00:00Z")
    update, put = items
    assert update["Update"]["ConditionExpression"] == "#s = :q"          # only if still needs_review
    assert update["Update"]["ExpressionAttributeValues"][":s"] == {"S": "human_approved"}
    audit = put["Put"]["Item"]
    assert audit["action"] == {"S": "approve_with_edits"}
    assert audit["reviewer"] == {"S": "Siddhi"}
    assert audit["changed_fields"] == {"L": [{"S": "vendor_name"}]}
    assert put["Put"]["ConditionExpression"] == "attribute_not_exists(audit_id)"  # append-only


def test_reviewer_required_and_reject_keeps_values():
    with pytest.raises(ValueError):
        decision_transaction(table="t", audit_table="a", customer_id="c", doc_id="d", action="approve",
                             before=BEFORE, after=BEFORE, reviewer="  ", aws_identity="x")
    items = decision_transaction(table="t", audit_table="a", customer_id="c", doc_id="d", action="reject",
                                 before=BEFORE, after={**BEFORE, "total": 99.0}, reviewer="S", aws_identity="x")
    assert items[0]["Update"]["ExpressionAttributeValues"][":s"] == {"S": "rejected"}
    assert items[1]["Put"]["Item"]["changed_fields"] == {"L": []}


def test_table_editor_round_trip_with_list_cells():
    from src.ui.review import pick, rows_for_editor, rows_from_editor, split_list

    rows = [{"procedure_code": "99214", "modifiers": ["25"], "charge": 161.0},
            {"procedure_code": "90686", "modifiers": [], "charge": 46.0}]
    shown = rows_for_editor(rows, ["modifiers"])
    assert shown[0]["modifiers"] == "25" and shown[1]["modifiers"] == ""
    edited = shown + [{"procedure_code": None, "modifiers": "", "charge": float("nan")}]  # empty row added
    edited[1]["modifiers"] = "59, GT"
    back = rows_from_editor(edited, ["modifiers"])
    assert back == [rows[0], {"procedure_code": "90686", "modifiers": ["59", "GT"], "charge": 46.0}]
    assert split_list(" E11.9, ,I10 ") == ["E11.9", "I10"]
    doc = {"total": 5, "service_lines": rows}
    assert pick(doc, "total") == 5 and pick(doc, "service_lines[2]") == rows[1] and pick(doc, "service_lines[9]") is None
