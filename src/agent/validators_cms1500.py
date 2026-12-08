"""Validation checks for CMS-1500 claims (the agent's tools for this document type).

Structural checks only: they say a value is well-formed and consistent, never that a code is
clinically or contractually correct.
- required fields: patient name, DOB, insured ID, >= 1 diagnosis, >= 1 service line, total, NPI
- ICD-10 codes well-formed (letter, digit, alphanumeric, optional dot + up to 4 more), none listed twice
- procedure codes: 5-digit CPT or HCPCS Level II (letter + 4 digits); modifiers 2 characters
- diagnosis pointers only use letters that have a code in box 21
- billing NPI: 10 digits and the NPI check digit (Luhn over 80840 + NPI)
- service line charges add up to the total charge (0.01)
- dates parse, are not in the future, and the patient is born before every date of service
- every extracted value is printed on the page (hallucination guard, same idea as invoices)
- the billing provider name is printed inside box 33, not box 32/31 (needs Textract positions)
- each service line's place of service, modifiers and pointer match that row's columns (positions)
- the codes printed in box 21 are exactly the extracted diagnosis codes (positions)
"""
from __future__ import annotations

import re
from datetime import date

from src.agent.validators_invoice import Failure
from src.schema.cms1500 import Cms1500Claim

ICD10 = re.compile(r"^[A-Z][0-9][0-9A-Z](\.[0-9A-Z]{1,4})?$")
PROCEDURE = re.compile(r"^(\d{5}|[A-Z]\d{4})$")
MODIFIER = re.compile(r"^[0-9A-Z]{2}$")
POS = re.compile(r"^\d{2}$")
TOLERANCE = 0.01


def npi_is_valid(npi: str | None) -> bool:
    if not npi or not re.fullmatch(r"\d{10}", npi):
        return False
    total = 0
    for i, ch in enumerate(reversed("80840" + npi)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            d = d - 9 if d > 9 else d
        total += d
    return total % 10 == 0


def _date(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s) if s else None
    except ValueError:
        return None


def _compact(s: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", s.upper())


def check_values_on_page(c: Cms1500Claim, page_text: str) -> list[Failure]:
    """Every extracted value must be printed on the page (compared without spaces/punctuation,
    since the form splits values into columns: '300 99', '08 20 1941', 'E119')."""
    page = _compact(page_text)
    fails = []

    def need(field: str, printed: str | None, shown) -> None:
        if printed and _compact(printed) not in page:
            fails.append(Failure("not_on_page", field, f"{field} {shown!r} does not appear on the page"))

    def money(v: float | None) -> str | None:
        return None if v is None else f"{v:.2f}".replace(".", "")

    def mmdd(d: str | None, year_digits: int) -> str | None:
        x = _date(d)
        return None if x is None else x.strftime("%m%d") + str(x.year)[-year_digits:]

    need("patient_name", c.patient_name, c.patient_name)
    need("insured_id", c.insured_id, c.insured_id)
    need("billing_provider_name", c.billing_provider_name, c.billing_provider_name)
    need("billing_provider_npi", c.billing_provider_npi, c.billing_provider_npi)
    need("total_charge", money(c.total_charge), c.total_charge)
    if c.patient_dob and mmdd(c.patient_dob, 4) and _compact(mmdd(c.patient_dob, 4)) not in page:
        need("patient_dob", mmdd(c.patient_dob, 2), c.patient_dob)
    for i, code in enumerate(c.diagnosis_codes):
        need(f"diagnosis_codes[{i + 1}]", code.replace(".", ""), code)
    for i, s in enumerate(c.service_lines, start=1):
        f = f"service_lines[{i}]"
        need(f, s.procedure_code, s.procedure_code)
        need(f, money(s.charge), s.charge)
        for m in s.modifiers:
            need(f, m, m)
        if s.date_of_service and _compact(mmdd(s.date_of_service, 2) or "") not in page:
            need(f, mmdd(s.date_of_service, 4), s.date_of_service)
    return fails


def validate_claim(c: Cms1500Claim, page_text: str | None = None, today: date | None = None,
                   response: dict | None = None) -> list[Failure]:
    """All checks. With the Textract response, also the box 33 position check."""
    today = today or date.today()
    fails: list[Failure] = []
    for f in ("patient_name", "patient_dob", "insured_id", "total_charge", "billing_provider_npi"):
        if getattr(c, f) in (None, ""):
            fails.append(Failure("required", f, f"{f} is missing"))
    if not c.diagnosis_codes:
        fails.append(Failure("required", "diagnosis_codes", "no diagnosis code in box 21"))
    if not c.service_lines:
        fails.append(Failure("required", "service_lines", "no service line in box 24"))

    for i, code in enumerate(c.diagnosis_codes, start=1):
        if not ICD10.match(code or ""):
            fails.append(Failure("icd10_format", f"diagnosis_codes[{i}]", f"{code!r} is not a well-formed ICD-10 code"))
    seen = set()
    for i, code in enumerate(c.diagnosis_codes, start=1):
        if code in seen:
            fails.append(Failure("duplicate_diagnosis", f"diagnosis_codes[{i}]", f"{code!r} is listed twice in box 21"))
        seen.add(code)
    if c.billing_provider_npi and not npi_is_valid(c.billing_provider_npi):
        fails.append(Failure("npi_check", "billing_provider_npi",
                             f"NPI {c.billing_provider_npi!r} is not 10 digits with a valid check digit"))

    dob = _date(c.patient_dob)
    if c.patient_dob and dob is None:
        fails.append(Failure("date", "patient_dob", f"patient_dob {c.patient_dob!r} is not a valid date"))
    elif dob and dob > today:
        fails.append(Failure("date", "patient_dob", f"patient_dob {dob} is in the future"))
    letters = set("ABCDEFGHIJKL"[:len(c.diagnosis_codes)])
    for i, s in enumerate(c.service_lines, start=1):
        f = f"service_lines[{i}]"
        if not PROCEDURE.match(s.procedure_code or ""):
            fails.append(Failure("procedure_format", f, f"line {i} procedure code {s.procedure_code!r} is not CPT/HCPCS"))
        for m in s.modifiers:
            if not MODIFIER.match(m or ""):
                fails.append(Failure("modifier_format", f, f"line {i} modifier {m!r} is not 2 characters"))
        if s.place_of_service is not None and not POS.match(s.place_of_service):
            fails.append(Failure("pos_format", f, f"line {i} place of service {s.place_of_service!r} is not 2 digits"))
        if not s.diagnosis_pointer or not set(s.diagnosis_pointer) <= letters:
            fails.append(Failure("pointer", f, f"line {i} diagnosis pointer {s.diagnosis_pointer!r} does not point "
                                               f"at codes in box 21 (letters {''.join(sorted(letters)) or 'none'})"))
        if s.charge is None:
            fails.append(Failure("required", f, f"line {i} has no charge"))
        dos = _date(s.date_of_service)
        if dos is None:
            fails.append(Failure("date", f, f"line {i} date of service {s.date_of_service!r} is missing or invalid"))
        else:
            if dos > today:
                fails.append(Failure("date", f, f"line {i} date of service {dos} is in the future"))
            if dob and dob >= dos:
                fails.append(Failure("dob_before_service", f, f"patient born {dob}, not before line {i} service {dos}"))

    charges = [s.charge for s in c.service_lines]
    if c.total_charge is not None and charges and all(x is not None for x in charges):
        if abs(sum(charges) - c.total_charge) > TOLERANCE:
            fails.append(Failure("lines_sum_total", "total_charge",
                                 f"service line charges add up to {sum(charges):.2f}, total charge is {c.total_charge:.2f}"))
    if page_text is not None:
        fails += check_values_on_page(c, page_text)
    if response is not None:
        fails += check_billing_box(c, response) + check_line_columns(c, response) + check_box21(c, response)
    return fails


def page_text_from_textract(response: dict) -> str:
    """LINE blocks of an AnalyzeDocument response, in reading order."""
    return "\n".join(b["Text"] for b in response.get("Blocks", []) if b.get("BlockType") == "LINE")


BOX33_MIN_X_PT = 405.0  # box 33 starts at x 412 on the 684-pt form; a few points slack for shifted scans


def check_billing_box(c: Cms1500Claim, response: dict) -> list[Failure]:
    """The billing provider name must be printed inside box 33 (right half of the form's bottom band).
    Box 32 (service facility) and box 31 (signing physician) also hold names, so a name that is on
    the page but only left of box 33 is the wrong box. Uses Textract LINE positions."""
    name = _compact(c.billing_provider_name or "")
    if not name:
        return []
    xs = [b["Geometry"]["BoundingBox"]["Left"] * 684 for b in response.get("Blocks", [])
          if b.get("BlockType") == "LINE" and name in _compact(b["Text"])]
    if xs and max(xs) < BOX33_MIN_X_PT:
        return [Failure("billing_box", "billing_provider_name",
                        f"billing_provider_name {c.billing_provider_name!r} is printed left of box 33 "
                        f"(x {max(xs):.0f} pt; box 33 starts at about 412), so it is likely box 32 or 31")]
    return []


# Box 24 columns in points (x of a value's center), from the form; a few points slack for scans.
POS_X = (185.0, 214.0)
PROCEDURE_X = (230.0, 290.0)
MODIFIER_X = (284.0, 368.0)
POINTER_X = (368.0, 412.0)


def check_line_columns(c: Cms1500Claim, response: dict) -> list[Failure]:
    """Each service line's place of service, modifiers and diagnosis pointer must be what is printed
    in that column of the same box 24 row (the row is found by its procedure code). Catches values
    that are on the page but in the wrong column, e.g. pointer letters 'AB' read as a modifier."""
    from src.extract.cms1500_structure import page_rows

    rows, _ = page_rows(response)
    used: set[int] = set()
    fails = []
    for i, s in enumerate(c.service_lines, start=1):
        code = _compact(s.procedure_code or "")
        hit = next((k for k, (_, items) in enumerate(rows) if k not in used and any(
            PROCEDURE_X[0] <= x <= PROCEDURE_X[1] and _compact(t) == code for x, t in items)), None)
        if not code or hit is None:
            continue  # procedure code not found as its own item: other checks cover the line
        used.add(hit)
        items = rows[hit][1]

        def col(lo_hi):
            return [_compact(t) for x, t in items if lo_hi[0] <= x < lo_hi[1]]

        pos, mods, ptr = col(POS_X), [m for m in col(MODIFIER_X) if m != code], col(POINTER_X)
        printed = {"place of service": "".join(pos) or None, "modifiers": "".join(mods) or None,
                   "diagnosis pointer": "".join(ptr) or None}
        extracted = {"place of service": _compact(s.place_of_service or "") or None,
                     "modifiers": _compact("".join(s.modifiers)) or None,
                     "diagnosis pointer": _compact(s.diagnosis_pointer or "") or None}
        for name in printed:
            if printed[name] != extracted[name]:
                fails.append(Failure("line_columns", f"service_lines[{i}]",
                                     f"line {i} ({s.procedure_code}) {name} is {extracted[name]!r}, but the "
                                     f"{name} column of that row on the page shows {printed[name]!r}"))
    return fails


ICD10_PRINTED = re.compile(r"^[A-Z][0-9][0-9A-Z][0-9A-Z]{0,4}$")


def check_box21(c: Cms1500Claim, response: dict) -> list[Failure]:
    """The codes printed in box 21 (rows between the '21.' header and the '24. A.' header) must be
    exactly the extracted diagnosis codes, as a set. Catches missed codes (e.g. a whole E-H row)."""
    from src.extract.cms1500_structure import page_rows

    rows, _ = page_rows(response)
    top = next((k for k, (_, it) in enumerate(rows) if any(t.startswith("21.") for _, t in it)), None)
    bottom = next((k for k, (_, it) in enumerate(rows) if any(t.startswith("24.") for _, t in it)), None)
    if top is None or bottom is None or bottom <= top:
        return []  # headers not found (bad scan): other checks still apply
    printed = {_compact(t) for _, it in rows[top + 1:bottom] for x, t in it
               if x < 412 and ICD10_PRINTED.match(_compact(t)) and not t.strip().endswith(".")}
    extracted = {_compact(code) for code in c.diagnosis_codes}
    missing, extra = sorted(printed - extracted), sorted(extracted - printed)
    if missing or extra:
        return [Failure("box21_codes", "diagnosis_codes",
                        f"box 21 on the page shows codes {sorted(printed)} (without dots); extraction is "
                        f"missing {missing} and has {extra} that are not printed there")]
    return []
