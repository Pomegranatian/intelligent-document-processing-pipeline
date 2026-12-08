"""Approach 1 for claims: Textract Query answers mapped straight into the claim schema (no LLM).

Only format conversions, no judgement: digits to ISO dates, "$ 300 99" to 300.99, a dot put back
into ICD-10 codes (always after the third character, the code set's rule). Anything the 15 queries
do not ask for (service lines 2-6, diagnosis codes E-L, place of service, modifiers) stays empty.
"""
from __future__ import annotations

import re

from src.extract.textract_client import query_answers
from src.schema.cms1500 import Cms1500Claim, ServiceLine

ICD10 = re.compile(r"^[A-Z][0-9][0-9A-Z]([0-9A-Z]{1,4})?$")


def _text(answers: dict, alias: str) -> str | None:
    a = answers.get(alias)
    return a[0].strip() if a and a[0].strip() else None


def parse_form_date(text: str | None) -> str | None:
    """'08 20 1941' / '08 27 26' / '08/27/2026' -> ISO. Two-digit years are 20YY (service dates)."""
    parts = re.findall(r"\d+", text or "")
    if len(parts) < 3:
        return None
    m, d, y = parts[0], parts[1], parts[2]
    if len(y) == 2:
        y = "20" + y
    if len(y) != 4 or not (1 <= int(m) <= 12 and 1 <= int(d) <= 31):
        return None
    return f"{y}-{int(m):02d}-{int(d):02d}"


def parse_form_money(text: str | None) -> float | None:
    """'$ 300 99' (dollar and cent columns) / '300.99' / '$ 346' -> float."""
    parts = re.findall(r"\d+", (text or "").replace(",", ""))
    if not parts:
        return None
    if len(parts) >= 2 and len(parts[-1]) == 2:
        return float(f"{''.join(parts[:-1])}.{parts[-1]}")
    return float("".join(parts))


def icd10_with_dot(text: str | None) -> str | None:
    code = re.sub(r"[^A-Z0-9]", "", (text or "").upper())
    if not ICD10.match(code):
        return None
    return code if len(code) == 3 else f"{code[:3]}.{code[3:]}"


def queries_to_claim(response: dict) -> Cms1500Claim:
    a = query_answers(response)
    npi = re.sub(r"\D", "", _text(a, "BILLING_PROVIDER_NPI") or "")
    diagnoses = [c for x in "ABCD" if (c := icd10_with_dot(_text(a, f"DIAGNOSIS_{x}")))]
    line1 = ServiceLine(
        date_of_service=parse_form_date(_text(a, "LINE1_DATE")),
        procedure_code=(re.sub(r"\s", "", _text(a, "LINE1_PROCEDURE") or "").upper() or None),
        diagnosis_pointer=(re.sub(r"[^A-L]", "", (_text(a, "LINE1_POINTER") or "").upper()) or None),
        charge=parse_form_money(_text(a, "LINE1_CHARGE")),
        units=parse_form_money(_text(a, "LINE1_UNITS")),
    )
    has_line = any(v not in (None, []) for v in line1.model_dump().values())
    return Cms1500Claim(
        patient_name=_text(a, "PATIENT_NAME"),
        patient_dob=parse_form_date(_text(a, "PATIENT_DOB")),
        insured_id=re.sub(r"\s", "", _text(a, "INSURED_ID") or "") or None,
        diagnosis_codes=diagnoses,
        service_lines=[line1] if has_line else [],
        total_charge=parse_form_money(_text(a, "TOTAL_CHARGE")),
        billing_provider_name=_text(a, "BILLING_PROVIDER_NAME"),
        billing_provider_npi=npi if len(npi) == 10 else None,
    )
