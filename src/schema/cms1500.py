"""Target structure for a CMS-1500 (02/12) professional medical claim.

Only the fields the pipeline extracts and validates. All values in this project are synthetic.
Conventions for ground truth (the scorer and the structuring prompt follow the same ones):
- Dates are ISO yyyy-mm-dd (the form prints MM DD YY or MM DD YYYY).
- ICD-10 codes are stored WITH the dot (E11.9). Box 21 prints them without it (E119), as the
  NUCC instructions require, so extraction has to restore it.
- Names are stored as printed: "LAST, FIRST M".
"""
from __future__ import annotations

from pydantic import BaseModel, Field


class ServiceLine(BaseModel):
    date_of_service: str | None = None        # 24A "From" date, ISO
    place_of_service: str | None = None       # 24B, 2 digits, e.g. "11" (office)
    procedure_code: str | None = None         # 24D CPT (5 digits) or HCPCS Level II (letter + 4 digits)
    modifiers: list[str] = Field(default_factory=list)   # 24D, up to 4 two-character modifiers
    diagnosis_pointer: str | None = None      # 24E, letters A-L pointing into box 21, e.g. "AB"
    charge: float | None = None               # 24F
    units: float | None = None                # 24G


class Cms1500Claim(BaseModel):
    patient_name: str | None = None           # box 2
    patient_dob: str | None = None            # box 3, ISO
    insured_id: str | None = None             # box 1a
    diagnosis_codes: list[str] = Field(default_factory=list)  # box 21 A-L, in order
    service_lines: list[ServiceLine] = Field(default_factory=list)  # box 24, up to 6
    total_charge: float | None = None         # box 28
    billing_provider_name: str | None = None  # box 33, first line
    billing_provider_npi: str | None = None   # box 33a, 10 digits
    confidence: float = 0.0                   # agent-assigned, 0..1


# Single-value fields, scored one by one (lists are scored separately).
SCALAR_FIELDS = ["patient_name", "patient_dob", "insured_id", "total_charge",
                 "billing_provider_name", "billing_provider_npi"]
