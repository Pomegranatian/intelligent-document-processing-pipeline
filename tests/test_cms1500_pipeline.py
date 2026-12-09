"""Claims: baseline parsers, validators (incl. NPI check digit and position checks), scorer, scoped merge."""
from datetime import date

from src.agent.loop_cms1500 import allowed_fields, scoped_merge
from src.agent.validators_cms1500 import (
    Failure, check_billing_box, check_box21, check_line_columns, npi_is_valid, validate_claim,
)
from src.eval.score_cms1500 import score_claim
from src.extract.cms1500_baseline import icd10_with_dot, parse_form_date, parse_form_money
from src.schema.cms1500 import Cms1500Claim, ServiceLine

W, H = 684, 864


def line_block(text, x_pt, y_pt, w_pt=20.0, h_pt=8.0):
    return {"BlockType": "LINE", "Text": text, "Geometry": {"BoundingBox": {
        "Left": (x_pt - w_pt / 2) / W, "Top": (y_pt - h_pt / 2) / H, "Width": w_pt / W, "Height": h_pt / H}}}


def claim(**kw):
    base = dict(patient_name="DOE, JANE A", patient_dob="1980-05-01", insured_id="ABC123",
                diagnosis_codes=["E11.9"], total_charge=100.0, billing_provider_name="SMITH JOHN MD",
                billing_provider_npi="1234567893",
                service_lines=[ServiceLine(date_of_service="2026-10-01", place_of_service="11",
                                           procedure_code="99213", diagnosis_pointer="A", charge=100.0, units=1)])
    return Cms1500Claim(**(base | kw))


def test_parsers():
    assert parse_form_date("08 20 1941") == "1941-08-20"
    assert parse_form_date("10 04 26") == "2026-10-04"
    assert parse_form_date("13 01 2020") is None
    assert parse_form_money("$ 300 99") == 300.99
    assert parse_form_money("$ 346") == 346.0
    assert icd10_with_dot("E119") == "E11.9" and icd10_with_dot("Z23") == "Z23"
    assert icd10_with_dot("S93401A") == "S93.401A" and icd10_with_dot("A") is None


def test_npi_check_digit():
    assert npi_is_valid("1234567893")        # CMS example
    assert not npi_is_valid("1234567890")
    assert not npi_is_valid("123456789")


def test_validate_clean_and_broken():
    assert validate_claim(claim(), today=date(2026, 12, 8)) == []
    bad = claim(diagnosis_codes=["E11.9", "E11.9"], billing_provider_npi="1234567890", total_charge=90.0)
    checks = {f.check for f in validate_claim(bad, today=date(2026, 12, 8))}
    assert {"duplicate_diagnosis", "npi_check", "lines_sum_total"} <= checks


def test_billing_box_position():
    resp = {"Blocks": [line_block("REYNOLDS OFFICE", 265, 749, 60), line_block("SMITH JOHN MD", 470, 749, 60)]}
    assert check_billing_box(claim(), resp) == []
    assert check_billing_box(claim(billing_provider_name="REYNOLDS OFFICE"), resp)[0].check == "billing_box"


def test_line_columns_and_box21():
    resp = {"Blocks": [
        line_block("21. DIAGNOSIS OR NATURE OF ILLNESS", 190, 498, 200), line_block("A.", 68, 513, 8),
        line_block("E119", 88, 513), line_block("E.", 68, 525, 8), line_block("R509", 86, 522),
        line_block("24. A.", 71, 545, 20),
        line_block("11", 197, 581, 8), line_block("99213", 252, 581), line_block("AB", 382, 581, 10),
    ]}
    good = claim(diagnosis_codes=["E11.9", "R50.9"],
                 service_lines=[ServiceLine(date_of_service="2026-10-01", place_of_service="11",
                                            procedure_code="99213", diagnosis_pointer="AB", charge=100.0, units=1)])
    assert check_line_columns(good, resp) == [] and check_box21(good, resp) == []
    pointer_as_modifier = good.model_copy(update={"service_lines": [good.service_lines[0].model_copy(
        update={"modifiers": ["AB"], "diagnosis_pointer": "A"})]})
    assert len(check_line_columns(pointer_as_modifier, resp)) == 2
    assert check_box21(claim(diagnosis_codes=["E11.9"]), resp)[0].check == "box21_codes"


def test_scorer():
    s = score_claim("x", claim(), claim())
    assert s.fully_correct and s.field_accuracy == 1.0
    s = score_claim("x", claim(diagnosis_codes=["E119"]), claim())
    assert not s.fields["diagnosis_codes"] and s.line_accuracy == 1.0


def test_scoped_merge_keeps_other_fields():
    prev = claim(billing_provider_name="REYNOLDS OFFICE")
    proposed = claim(billing_provider_name="SMITH JOHN MD", patient_name="SOMEONE ELSE")
    allowed = allowed_fields([Failure("billing_box", "billing_provider_name", "")])
    merged, discarded = scoped_merge(prev, proposed, allowed)
    assert merged.billing_provider_name == "SMITH JOHN MD" and merged.patient_name == "DOE, JANE A"
    assert discarded and discarded[0].startswith("patient_name")


def test_analyze_cached_uses_frozen_queries(monkeypatch):
    from pathlib import Path

    from src.extract import textract_client
    from src.extract.cms1500_queries import CMS1500_QUERIES, QUERIES_VERSION

    seen = {}
    monkeypatch.setattr(textract_client, "analyze_queries_cached",
                        lambda f, t, q, v, allow_call: seen.update(q=q, v=v, allow=allow_call) or {})
    textract_client.analyze_cached(Path("x.pdf"), "cms1500", allow_call=False)
    assert seen == {"q": CMS1500_QUERIES, "v": QUERIES_VERSION, "allow": False}
