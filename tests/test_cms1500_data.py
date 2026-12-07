"""The synthetic CMS-1500 labels must themselves satisfy the rules the validators will enforce."""
import json
import re
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "data_gen"))

from src.schema.cms1500 import Cms1500Claim  # noqa: E402

LABELS = sorted((ROOT / "data" / "labeled" / "cms1500").glob("*.json"))
ICD10 = re.compile(r"^[A-Z][0-9][0-9A-Z](\.[0-9A-Z]{1,4})?$")
PROCEDURE = re.compile(r"^(\d{5}|[A-Z]\d{4})$")


def test_npi_check_digit_matches_cms_example():
    from make_cms1500 import npi_check_digit
    assert npi_check_digit("123456789") == "3"  # CMS's published example NPI is 1234567893


def test_labels_follow_the_claim_rules():
    assert len(LABELS) == 50
    splits = json.loads((ROOT / "data" / "splits" / "cms1500.json").read_text())
    assert set(splits) == {p.stem for p in LABELS}
    for path in LABELS:
        c = Cms1500Claim.model_validate_json(path.read_text())
        assert 1 <= len(c.diagnosis_codes) <= 12 and all(ICD10.match(d) for d in c.diagnosis_codes)
        assert 1 <= len(c.service_lines) <= 6
        letters = "ABCDEFGHIJKL"[:len(c.diagnosis_codes)]
        dob = date.fromisoformat(c.patient_dob)
        for s in c.service_lines:
            assert PROCEDURE.match(s.procedure_code)
            assert s.diagnosis_pointer and set(s.diagnosis_pointer) <= set(letters)
            assert date.fromisoformat(s.date_of_service) > dob
        assert abs(sum(s.charge for s in c.service_lines) - c.total_charge) < 0.005
        assert re.fullmatch(r"\d{10}", c.billing_provider_npi)
