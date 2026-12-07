"""Generate synthetic, filled CMS-1500 (02/12) claim forms with exact ground truth.

    python data_gen/make_cms1500.py            # 50 forms -> data/raw/cms1500/, labels -> data/labeled/cms1500/

The blank form is NOT in this repo. Download it from CMS first (public, US government form):
    https://www.cms.gov/medicare/cms-forms/cms-forms/downloads/cms1500.pdf  ->  data/templates/cms1500_blank.pdf
CMS publishes it with a large "SAMPLE" watermark; this script removes the two grey watermark text
objects (nothing else) and keeps page 1 as data/templates/cms1500_clean.pdf.

Every value written on the form is invented with Faker and fixed code lists: no real patients,
providers or claims. ICD-10 and CPT/HCPCS codes are real code values (public code sets) chosen at random.

One form layout means "unseen layout" cannot drive the dev / held-out split as it does for
invoices. Instead each form gets a PRINT PROFILE, the way claims differ in practice (typed,
printed by billing software, misaligned printer). Held-out uses two profiles never seen in dev.
"""
from __future__ import annotations

import argparse
import ctypes
import io
import json
import random
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_raw
from faker import Faker
from PIL import Image, ImageFilter
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.schema.cms1500 import Cms1500Claim, ServiceLine  # noqa: E402

TEMPLATES = ROOT / "data" / "templates"
BLANK = TEMPLATES / "cms1500_blank.pdf"
CLEAN = TEMPLATES / "cms1500_clean.pdf"
CMS_URL = "https://www.cms.gov/medicare/cms-forms/cms-forms/downloads/cms1500.pdf"
RAW = ROOT / "data" / "raw" / "cms1500"
LABELED = ROOT / "data" / "labeled" / "cms1500"
SPLITS = ROOT / "data" / "splits" / "cms1500.json"

PAGE_W, PAGE_H = 684, 864           # points (9.5 x 12 in)
PROFILES = ["typed", "software", "bold", "offset", "compact"]
DEV_PROFILES = {"typed", "software", "bold"}
PER_PROFILE = 10
DEGRADE_RATE = 0.3
TODAY = date(2026, 11, 20)          # fixed so the data set is reproducible

ICD10 = ["E11.9", "I10", "J06.9", "M54.50", "Z00.00", "R51.9", "K21.9", "F41.1", "J45.909", "N39.0",
         "E78.5", "M25.561", "R10.9", "L30.9", "H10.9", "B34.9", "Z23", "R05.9", "E66.9", "G43.909",
         "M79.18", "S93.401A", "R50.9", "Z13.6", "E55.9", "D64.9", "K58.9", "F32.A", "R73.03", "Z79.4"]
# code -> typical charge in USD (synthetic price list)
PROCEDURES = {"99213": 120.0, "99214": 175.0, "99203": 165.0, "99204": 250.0, "99395": 210.0,
              "36415": 15.0, "85025": 28.0, "80053": 45.0, "93000": 60.0, "71046": 95.0,
              "90471": 30.0, "90686": 42.0, "81002": 12.0, "87880": 35.0, "97110": 65.0,
              "G0439": 180.0, "J1100": 18.0, "99406": 25.0, "83036": 22.0, "G0008": 30.0}
MULTI_UNIT = {"97110": (2, 4), "J1100": (1, 3)}
EM_CODES = {"99213", "99214", "99203", "99204", "99395"}
POS = ["11", "11", "11", "22", "02"]   # office (most common), outpatient hospital, telehealth
ORG_SUFFIX = ["MEDICAL GROUP", "FAMILY PRACTICE", "HEALTH CLINIC", "PHYSICIANS LLC", "PRIMARY CARE"]


# --------------------------------------------------------------------------- template
def ensure_clean_template() -> Path:
    """data/templates/cms1500_clean.pdf: page 1 of the CMS sample with the watermark removed."""
    if CLEAN.exists():
        return CLEAN
    if not BLANK.exists():
        sys.exit(f"Blank form missing. Download it from\n  {CMS_URL}\nand save it as {BLANK}")
    src = pdfium.PdfDocument(str(BLANK))
    out = pdfium.PdfDocument.new()
    out.import_pages(src, [0])
    page = out[0]
    removed = 0
    for i in reversed(range(pdfium_raw.FPDFPage_CountObjects(page))):
        obj = pdfium_raw.FPDFPage_GetObject(page, i)
        rgba = [ctypes.c_uint() for _ in range(4)]
        pdfium_raw.FPDFPageObj_GetFillColor(obj, *[ctypes.byref(c) for c in rgba])
        grey = tuple(c.value for c in rgba)[:3] == (189, 189, 189)
        if pdfium_raw.FPDFPageObj_GetType(obj) == pdfium_raw.FPDF_PAGEOBJ_TEXT and grey:
            pdfium_raw.FPDFPage_RemoveObject(page, obj)
            pdfium_raw.FPDFPageObj_Destroy(obj)
            removed += 1
    if removed != 2:
        sys.exit(f"expected 2 watermark objects, found {removed}: is this the 02/12 CMS sample?")
    pdfium_raw.FPDFPage_GenerateContent(page)
    out.save(str(CLEAN))
    return CLEAN


# --------------------------------------------------------------------------- data
def npi_check_digit(first9: str) -> str:
    """NPI check digit: Luhn over '80840' + the first 9 digits."""
    digits = [int(c) for c in "80840" + first9]
    total = 0
    for i, d in enumerate(reversed(digits)):  # the check digit would sit to the right, so double index 0, 2, ...
        if i % 2 == 0:
            d *= 2
            d = d - 9 if d > 9 else d
        total += d
    return str((10 - total % 10) % 10)


def make_npi(rng: random.Random) -> str:
    first9 = rng.choice("12") + "".join(rng.choice("0123456789") for _ in range(8))
    return first9 + npi_check_digit(first9)


def _insured_id(rng: random.Random) -> str:
    if rng.random() < 0.5:  # Medicare Beneficiary Identifier shape (synthetic)
        L = "ACDEFGHJKMNPQRTUVWXY"
        a = "0123456789" + L
        return "".join([rng.choice("123456789"), rng.choice(L), rng.choice(a), rng.choice("0123456789"),
                        rng.choice(L), rng.choice(a), rng.choice("0123456789"), rng.choice(L), rng.choice(L),
                        rng.choice("0123456789"), rng.choice("0123456789")])
    prefix = "".join(rng.choice("ABCDEFGHJKLMNPRSTUVWXYZ") for _ in range(rng.choice([1, 3])))
    return prefix + "".join(rng.choice("0123456789") for _ in range(9))


def _person(fake: Faker, rng: random.Random) -> str:
    mi = f" {rng.choice('ABCDEFGHJKLMNPRSTW')}" if rng.random() < 0.6 else ""
    return f"{fake.last_name().upper()}, {fake.first_name().upper()}{mi}"


@dataclass
class Claim:
    doc_id: str
    profile: str
    plan: str
    patient: str
    dob: date
    sex: str
    insured_id: str
    street: str
    city: str
    state: str
    zip: str
    account: str
    diagnoses: list[str]
    lines: list[dict]
    provider: str
    provider_street: str
    provider_city: str
    provider_phone: str
    npi: str
    tax_id: str
    signer: str
    sign_date: date
    facility: list[str] = field(default_factory=list)

    @property
    def total(self) -> float:
        return round(sum(li["charge"] for li in self.lines), 2)

    def truth(self) -> Cms1500Claim:
        return Cms1500Claim(
            patient_name=self.patient, patient_dob=self.dob.isoformat(), insured_id=self.insured_id,
            diagnosis_codes=list(self.diagnoses),
            service_lines=[ServiceLine(date_of_service=li["dos"].isoformat(), place_of_service=li["pos"],
                                       procedure_code=li["code"], modifiers=li["mods"],
                                       diagnosis_pointer=li["pointer"], charge=li["charge"], units=li["units"])
                           for li in self.lines],
            total_charge=self.total, billing_provider_name=self.provider, billing_provider_npi=self.npi)


def make_claim(doc_id: str, profile: str, rng: random.Random, fake: Faker) -> Claim:
    dob = TODAY - timedelta(days=rng.randint(2 * 365, 89 * 365))
    diagnoses = rng.sample(ICD10, rng.choices([1, 2, 3, 4, 6, 8], weights=[3, 4, 4, 3, 2, 1])[0])
    letters = "ABCDEFGHIJKL"[:len(diagnoses)]
    visit = TODAY - timedelta(days=rng.randint(5, 90))
    n_lines = rng.choices([1, 2, 3, 4, 5, 6], weights=[3, 4, 4, 3, 2, 2])[0]
    codes = rng.sample(sorted(PROCEDURES), n_lines)
    has_em = any(c in EM_CODES for c in codes)
    lines = []
    for code in codes:
        units = rng.randint(*MULTI_UNIT[code]) if code in MULTI_UNIT else 1
        unit_price = round(PROCEDURES[code] * rng.uniform(0.85, 1.25), 0)
        if rng.random() < 0.3:  # most fee schedules use whole dollars, some do not
            unit_price += rng.choice([0.25, 0.5, 0.75, 0.99])
        mods = []
        if code in EM_CODES and len(codes) > 1 and rng.random() < 0.6:
            mods.append("25")
        if code not in EM_CODES and has_em and rng.random() < 0.15:
            mods.append("59")
        if code == "97110" and rng.random() < 0.5:
            mods.append("GP")
        pointer = "".join(sorted(rng.sample(letters, min(len(letters), rng.choice([1, 1, 2, 3])))))
        dos = visit if rng.random() < 0.85 else visit + timedelta(days=rng.randint(1, 4))
        lines.append({"dos": dos, "pos": rng.choice(POS), "code": code, "mods": mods, "pointer": pointer,
                      "charge": round(unit_price * units, 2), "units": float(units)})
    if rng.random() < 0.5:
        provider = f"{fake.last_name().upper()} {rng.choice(ORG_SUFFIX)}"
    else:
        provider = f"{fake.last_name().upper()} {fake.first_name().upper()} MD"
    return Claim(
        doc_id=doc_id, profile=profile, plan=rng.choice(["medicare", "medicaid", "group", "other"]),
        patient=_person(fake, rng), dob=dob, sex=rng.choice("MF"), insured_id=_insured_id(rng),
        street=fake.street_address().upper(), city=fake.city().upper(), state=fake.state_abbr(),
        zip=fake.zipcode(), account=f"{rng.randint(10000, 99999)}-{rng.randint(10, 99)}",
        diagnoses=diagnoses, lines=lines, provider=provider,
        provider_street=fake.street_address().upper(),
        provider_city=f"{fake.city().upper()} {fake.state_abbr()} {fake.zipcode()}",
        provider_phone=f"{rng.randint(201, 989)} {rng.randint(200, 999)}-{rng.randint(1000, 9999)}",
        npi=make_npi(rng), tax_id=f"{rng.randint(10, 99)}{rng.randint(1000000, 9999999)}",
        signer=f"{fake.first_name().upper()} {fake.last_name().upper()} MD",
        sign_date=TODAY - timedelta(days=rng.randint(0, 4)),
        facility=[f"{fake.last_name().upper()} {rng.choice(['CLINIC', 'MEDICAL CENTER', 'OFFICE'])}",
                  fake.street_address().upper(), f"{fake.city().upper()} {fake.state_abbr()} {fake.zipcode()}"],
    )


# --------------------------------------------------------------------------- drawing
# Positions in points, measured on the clean template: x from the left, y = text baseline from the TOP.
BOX1_X = {"medicare": 63, "medicaid": 112.5, "group": 279, "other": 379}
DIAG_X = [76, 170, 264, 357]
DIAG_Y = [513, 525, 537]
LINE_Y0, LINE_STEP = 584.5, 24


@dataclass
class Style:
    font: str
    size: float
    dx: float = 0.0          # whole-overlay shift (printer misregistration)
    dy: float = 0.0
    jitter: float = 0.0      # per-field random offset
    year4_dos: bool = False  # 8-digit service dates (MM DD YYYY) instead of 6-digit


def style_for(profile: str, rng: random.Random) -> Style:
    if profile == "typed":
        return Style("Courier", 10)
    if profile == "software":
        return Style("Helvetica", 9)
    if profile == "bold":
        return Style("Courier-Bold", 10, jitter=1.0)
    if profile == "offset":  # whole print shifted, values touch or cross the box lines
        return Style("Courier", 10, dx=rng.uniform(3, 7), dy=rng.uniform(-5, 4))
    if profile == "compact":
        return Style("Helvetica", 8, year4_dos=True)
    raise ValueError(profile)


def draw_claim(c: canvas.Canvas, cl: Claim, st: Style, rng: random.Random) -> None:
    def put(x: float, y: float, text: str, right: bool = False, size: float | None = None) -> None:
        jx = rng.uniform(-st.jitter, st.jitter) if st.jitter else 0.0
        jy = rng.uniform(-st.jitter, st.jitter) if st.jitter else 0.0
        c.setFont(st.font, size or st.size)
        px, py = x + st.dx + jx, PAGE_H - (y + st.dy + jy)
        (c.drawRightString if right else c.drawString)(px, py, text)

    def money(x_right_dollars: float, x_cents: float, y: float, v: float) -> None:
        dollars, cents = f"{v:.2f}".split(".")
        put(x_right_dollars, y, dollars, right=True)
        put(x_cents, y, cents)

    put(BOX1_X[cl.plan], 154, "X")
    put(414, 154, cl.insured_id)                                   # 1a
    put(63, 177, cl.patient)                                       # 2
    put(275, 177, cl.dob.strftime("%m"))                           # 3 DOB
    put(299, 177, cl.dob.strftime("%d"))
    put(320, 177, cl.dob.strftime("%Y"))
    put(357 if cl.sex == "M" else 394, 176, "X")
    put(414, 177, cl.patient)                                      # 4 insured = patient
    put(63, 201, cl.street)                                        # 5
    put(292, 201, "X")                                             # 6 self
    put(414, 201, cl.street)                                       # 7
    put(63, 225, cl.city)
    put(241, 225, cl.state)
    put(414, 225, cl.city)
    put(590, 225, cl.state)
    put(63, 249, cl.zip)
    put(414, 249, cl.zip)
    put(90, 414, "SIGNATURE ON FILE")                              # 12
    put(450, 414, "SIGNATURE ON FILE")                             # 13
    put(365, 502, "0")                                             # 21 ICD indicator (ICD-10)
    for i, code in enumerate(cl.diagnoses):                        # 21 A-L, printed without the dot
        put(DIAG_X[i % 4], DIAG_Y[i // 4], code.replace(".", ""))
    for i, li in enumerate(cl.lines):                              # 24, one row per service line
        y = LINE_Y0 + LINE_STEP * i
        yy = li["dos"].strftime("%Y" if st.year4_dos else "%y")
        for x0 in (62, 125):                                       # From and To (same day)
            put(x0, y, li["dos"].strftime("%m"))
            put(x0 + 20, y, li["dos"].strftime("%d"))
            put(x0 + 40 - (4 if st.year4_dos else 0), y, yy)
        put(192, y, li["pos"])
        put(237, y, li["code"])
        for j, m in enumerate(li["mods"]):
            put(290 + 22 * j, y, m)
        put(378, y, li["pointer"])
        money(455, 459, y, li["charge"])
        put(480, y, f"{li['units']:g}")
        put(542, y, cl.npi)                                        # 24J rendering provider
    put(63, 729, cl.tax_id)                                        # 25
    put(192, 729, "X")                                             # EIN
    put(220, 729, cl.account)                                      # 26
    put(328.5, 729, "X")                                           # 27 accept assignment: yes
    money(470, 475, 729, cl.total)                                 # 28
    put(63, 777, cl.signer, size=st.size - 1)                      # 31
    put(190, 788, cl.sign_date.strftime("%m/%d/%Y"), size=st.size - 1)
    for k, text in enumerate(cl.facility):                         # 32
        put(220, 750 + 11 * k, text)
    put(533, 739, cl.provider_phone[:3])                           # 33 phone
    put(558, 739, cl.provider_phone[4:])
    put(415, 750, cl.provider)                                     # 33 name, address
    put(415, 761, cl.provider_street)
    put(415, 772, cl.provider_city)
    put(421, 789, cl.npi)                                          # 33a


def render(cl: Claim, path: Path, rng: random.Random, template: pdfium.PdfDocument) -> None:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(PAGE_W, PAGE_H))
    c.setFillColorRGB(0, 0, 0)
    draw_claim(c, cl, style_for(cl.profile, rng), rng)
    c.save()
    overlay = pdfium.PdfDocument(buf.getvalue())
    out = pdfium.PdfDocument.new()
    out.import_pages(template, [0])
    page = out[0]
    page.insert_obj(overlay.page_as_xobject(0, out).as_pageobject())
    page.gen_content()
    out.save(str(path))


def degrade(path: Path, rng: random.Random, doc_id: str) -> None:
    """Make the PDF look scanned (same treatment as the invoice scans)."""
    pdf = pdfium.PdfDocument(str(path))
    img = pdf[0].render(scale=150 / 72).to_pil().convert("L")
    pdf.close()
    img = img.rotate(rng.uniform(-2, 2), resample=Image.BICUBIC, fillcolor=255)
    img = img.filter(ImageFilter.GaussianBlur(rng.uniform(0.5, 1.0)))
    noise = Image.frombytes("L", img.size, random.Random(f"noise-{doc_id}").randbytes(img.size[0] * img.size[1]))
    img = Image.blend(img, noise, rng.uniform(0.05, 0.12))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=rng.randint(40, 65))
    out.seek(0)
    Image.open(out).save(path, "PDF", resolution=150.0)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=1500)
    ap.add_argument("--raw-dir", type=Path, default=RAW)
    args = ap.parse_args()
    template = pdfium.PdfDocument(str(ensure_clean_template()))
    rng = random.Random(args.seed)
    fake = Faker("en_US")
    Faker.seed(args.seed)
    args.raw_dir.mkdir(parents=True, exist_ok=True)
    LABELED.mkdir(parents=True, exist_ok=True)
    splits = {}
    for profile in PROFILES:
        for i in range(1, PER_PROFILE + 1):
            doc_id = f"cms_{profile}_{i:02d}"
            cl = make_claim(doc_id, profile, rng, fake)
            pdf_path = args.raw_dir / f"{doc_id}.pdf"
            render(cl, pdf_path, rng, template)
            degraded = rng.random() < DEGRADE_RATE
            if degraded:
                degrade(pdf_path, rng, doc_id)
            truth = cl.truth().model_dump(exclude={"confidence"})
            (LABELED / f"{doc_id}.json").write_text(json.dumps(truth, indent=2) + "\n")
            splits[doc_id] = {"template": profile, "degraded": degraded, "service_lines": len(cl.lines),
                              "diagnoses": len(cl.diagnoses),
                              "split": "dev" if profile in DEV_PROFILES else "heldout"}
    SPLITS.parent.mkdir(parents=True, exist_ok=True)
    SPLITS.write_text(json.dumps(splits, indent=2) + "\n")
    dev = sum(1 for s in splits.values() if s["split"] == "dev")
    print(f"wrote {len(splits)} claims to {args.raw_dir} ({dev} dev / {len(splits) - dev} held-out, "
          f"{sum(s['degraded'] for s in splits.values())} scanned-looking)")


if __name__ == "__main__":
    main()
