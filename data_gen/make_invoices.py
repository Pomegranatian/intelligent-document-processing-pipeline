"""Generate synthetic single-page invoices with exact ground truth.

Two batches:
- original: 5 layouts ("templates") x 18 docs = 90 invoices, USD or no currency shown.
- currency: 5 layouts x 4 docs = 20 invoices in EUR (1.234,56 EUR), GBP, INR (Indian
  digit grouping 1,23,456.78) and JPY (no decimals). Ids look like inv_grid_c03.
About 25% of each batch gets a scanned look (rasterized, rotated, blurred, noisy, JPEG).

Split is by template: dev = classic, banded, typewriter; heldout = grid, minimal.
So held-out numbers measure performance on layouts never seen during tuning.

Outputs (deterministic for a given --seed):
    data/raw/invoice/<doc_id>.pdf         the document (gitignored, regenerable)
    data/labeled/invoice/<doc_id>.json    ground truth matching src/schema/invoice.py
    data/splits/invoice.json              doc_id -> template, degraded, split

Run:  python -m data_gen.make_invoices                    # both batches
      python -m data_gen.make_invoices --batch currency   # only the currency batch

Note: before 2026-11-29 the scan noise was not seeded, so the 28 degraded PDFs of the
original batch that Textract processed cannot be reproduced byte-for-byte. Their labels
and the cached Textract output are the record. Noise is deterministic from now on.
"""
from __future__ import annotations

import argparse
import io
import json
import random
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import pypdfium2 as pdfium
from faker import Faker
from PIL import Image, ImageFilter
from reportlab.lib import colors
from reportlab.lib.pagesizes import letter
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

from src.schema.invoice import Invoice, LineItem

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw" / "invoice"
LABELED = ROOT / "data" / "labeled" / "invoice"
SPLITS = ROOT / "data" / "splits" / "invoice.json"

TEMPLATES = ["classic", "banded", "typewriter", "grid", "minimal"]
DEV_TEMPLATES = {"classic", "banded", "typewriter"}
PER_TEMPLATE = 18
DEGRADE_RATE = 0.25

CURRENCIES = ["EUR", "GBP", "INR", "JPY"]
CURRENCY_PER_TEMPLATE = 4
CURRENCY_LOCALE = {"EUR": "de_DE", "GBP": "en_GB", "INR": "en_IN", "JPY": "en_US"}
CURRENCY_SCALE = {"USD": 1, "EUR": 1, "GBP": 1, "INR": 80, "JPY": 150}  # rough price level
CURRENCY_DECIMALS = {"JPY": 0}
CURRENCY_SYMBOL_FMT = {"EUR": "{} €", "GBP": "£{}", "INR": "Rs. {}", "JPY": "¥{}"}


def _indian_grouping(int_part: str) -> str:
    """1234567 -> 12,34,567 (last 3 digits, then groups of 2)."""
    if len(int_part) <= 3:
        return int_part
    head, tail = int_part[:-3], int_part[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join([*groups, tail])


def format_number(v: float, currency: str | None) -> str:
    if currency == "JPY":
        return f"{v:,.0f}"
    if currency == "EUR":
        return f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    if currency == "INR":
        int_part, frac = f"{v:.2f}".split(".")
        return f"{_indian_grouping(int_part)}.{frac}"
    return f"{v:,.2f}"

PRODUCTS = [
    "Consulting hours", "Cloud hosting (monthly)", "Support plan", "Software license", "Data migration",
    "Onboarding workshop", "Laptop stand", "USB-C dock", "Wireless keyboard", "27in monitor",
    "Printer toner cartridge", "Office chair", "Network switch 24-port", "Security audit", "Logo design",
    "Copywriting", "SEO report", "Server maintenance", "Backup storage 1TB", "Training session",
    "Shipping and handling", "Installation labor", "Annual domain renewal", "SSL certificate",
    "Custom API integration", "Database tuning", "Project management", "Paper (case of 10 reams)",
    "Desk lamp", "HDMI cable 2m", "Mobile app QA testing", "Market research survey",
]
SERVICES = [
    "Monthly retainer", "Strategy session", "Website redesign phase 1", "Bookkeeping, October",
    "Legal review of contract", "Photography, half day", "Video editing", "Brand guidelines",
    "Quarterly tax filing", "Event coordination", "Translation (EN to ES)", "UX research interviews",
]
DATE_FORMATS = ["%Y-%m-%d", "%b %d, %Y", "%B %d, %Y", "%m/%d/%Y", "%d %B %Y", "%d.%m.%Y"]


@dataclass
class Doc:
    doc_id: str
    template: str
    vendor_name: str
    vendor_address: list[str]
    customer_name: str
    customer_address: list[str]
    invoice_number: str
    invoice_date: date
    date_str: str
    lines: list[LineItem]
    subtotal: float
    tax_rate: float
    tax: float
    total: float
    money_style: str  # original batch: dollar | usd | plain; currency batch: symbol | code
    currency: str | None = None  # what the document shows; None when amounts are plain numbers

    def money(self, v: float) -> str:
        if self.money_style == "dollar":
            return f"${v:,.2f}"
        if self.money_style == "usd":
            return f"USD {v:,.2f}"
        if self.money_style == "plain":
            return f"{v:,.2f}"
        num = format_number(v, self.currency)
        if self.money_style == "code":
            return f"{self.currency} {num}"
        return CURRENCY_SYMBOL_FMT[self.currency].format(num)

    def qty(self, q: float | None) -> str:
        return "" if q is None else (f"{q:g}")

    def truth(self) -> Invoice:
        return Invoice(
            vendor_name=self.vendor_name,
            invoice_date=self.invoice_date.isoformat(),
            invoice_number=self.invoice_number,
            currency=self.currency,
            subtotal=self.subtotal,
            tax=self.tax,
            total=self.total,
            line_items=self.lines,
        )


def _address(fake: Faker) -> list[str]:
    return [fake.street_address(), f"{fake.city()}, {fake.state_abbr()} {fake.zipcode()}"]


def _invoice_number(rng: random.Random, d: date) -> str:
    style = rng.randrange(4)
    if style == 0:
        return f"INV-{rng.randint(10000, 99999)}"
    if style == 1:
        return str(rng.randint(100000, 999999))
    if style == 2:
        return f"A-{d.year}-{rng.randint(1, 9999):04d}"
    return f"{rng.choice('BCDKMRST')}{rng.randint(100, 999)}-{rng.choice(['US', 'NE', 'WX', 'QA'])}"


def _intl_address(fake: Faker) -> list[str]:
    parts = [p.strip() for p in fake.address().split("\n") if p.strip()]
    return [parts[0], parts[-1]] if len(parts) > 1 else parts


def make_doc(template: str, i: int, rng: random.Random, fake: Faker, currency: str | None = None) -> Doc:
    """currency=None builds an original-batch doc (USD shown or no currency shown).

    The order of rng draws for the original batch must not change: the cached Textract
    output belongs to documents built from exactly this sequence.
    """
    scale = CURRENCY_SCALE.get(currency or "USD", 1)
    dec = CURRENCY_DECIMALS.get(currency or "USD", 2)
    d = date(2025, 1, 1) + timedelta(days=rng.randint(0, 690))  # up to late Nov 2026, never future
    if template == "minimal":
        lines = [
            LineItem(description=rng.choice(SERVICES), amount=round(scale * rng.uniform(150, 4500), dec))
            for _ in range(rng.randint(1, 5))
        ]
    else:
        n = rng.randint(1, 10 if template == "typewriter" else 8)
        lines = []
        for _ in range(n):
            q = rng.choice([1, 1, 1, 2, 2, 3, 4, 5, 10, 12, 7.5, 2.5])
            p = round(scale * rng.choice([rng.uniform(4, 60), rng.uniform(60, 400), rng.uniform(400, 2500)]), dec)
            lines.append(LineItem(description=rng.choice(PRODUCTS), quantity=float(q), unit_price=p, amount=round(q * p, dec)))
    subtotal = round(sum(li.amount for li in lines), dec)
    tax_rate = rng.choice([0.0, 0.05, 0.06, 0.0625, 0.07, 0.08, 0.0875, 0.1])
    tax = round(subtotal * tax_rate, dec)
    total = round(subtotal + tax, dec)
    address = _address if currency is None else _intl_address
    doc = Doc(
        doc_id=f"inv_{template}_{i:02d}" if currency is None else f"inv_{template}_c{i:02d}",
        template=template,
        vendor_name=fake.company(),
        vendor_address=address(fake),
        customer_name=fake.company(),
        customer_address=address(fake),
        invoice_number=_invoice_number(rng, d),
        invoice_date=d,
        date_str=d.strftime(rng.choice(DATE_FORMATS)),
        lines=lines,
        subtotal=subtotal,
        tax_rate=tax_rate,
        tax=tax,
        total=total,
        money_style=(
            ("plain" if template == "typewriter" else rng.choice(["dollar", "dollar", "plain", "usd"]))
            if currency is None
            else ("code" if template == "typewriter" else rng.choice(["symbol", "symbol", "code"]))
        ),
    )
    if currency is None:
        doc.currency = None if doc.money_style == "plain" else "USD"
    else:
        doc.currency = currency
    return doc


def _fit(text: str, font: str, size: float, width: float) -> str:
    while stringWidth(text, font, size) > width and len(text) > 3:
        text = text[:-1]
    return text


def _pct(rate: float) -> str:
    return f"{rate * 100:g}%"


# ---------------------------------------------------------------- templates
def draw_classic(c: canvas.Canvas, d: Doc) -> None:
    c.setFont("Helvetica-Bold", 18)
    c.drawString(54, 730, d.vendor_name)
    c.setFont("Helvetica", 9)
    for k, line in enumerate(d.vendor_address):
        c.drawString(54, 714 - 12 * k, line)
    c.setFont("Helvetica-Bold", 16)
    c.drawRightString(558, 730, "INVOICE")
    c.setFont("Helvetica", 10)
    c.drawRightString(558, 712, f"Invoice #: {d.invoice_number}")
    c.drawRightString(558, 698, f"Invoice Date: {d.date_str}")
    c.setFont("Helvetica-Bold", 10)
    c.drawString(54, 660, "Bill To:")
    c.setFont("Helvetica", 10)
    for k, line in enumerate([d.customer_name, *d.customer_address]):
        c.drawString(54, 646 - 13 * k, line)
    y = 580
    c.setFont("Helvetica-Bold", 10)
    c.drawString(54, y, "Description")
    c.drawRightString(360, y, "Qty")
    c.drawRightString(460, y, "Unit Price")
    c.drawRightString(558, y, "Amount")
    c.line(54, y - 5, 558, y - 5)
    c.setFont("Helvetica", 10)
    for li in d.lines:
        y -= 18
        c.drawString(54, y, _fit(li.description, "Helvetica", 10, 260))
        c.drawRightString(360, y, d.qty(li.quantity))
        c.drawRightString(460, y, d.money(li.unit_price))
        c.drawRightString(558, y, d.money(li.amount))
    y -= 36
    for label, val, bold in [("Subtotal", d.subtotal, False), (f"Tax ({_pct(d.tax_rate)})", d.tax, False), ("Total", d.total, True)]:
        c.setFont("Helvetica-Bold" if bold else "Helvetica", 10)
        c.drawString(400, y, label)
        c.drawRightString(558, y, d.money(val))
        y -= 16


def draw_banded(c: canvas.Canvas, d: Doc, rng: random.Random) -> None:
    band = colors.HexColor(rng.choice(["#1f4e79", "#2e7d32", "#6a1b9a", "#b23c17", "#37474f"]))
    c.setFillColor(band)
    c.rect(0, 700, 612, 92, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 20)
    c.drawString(40, 748, d.vendor_name)
    c.setFont("Helvetica", 9)
    c.drawString(40, 732, "  |  ".join(d.vendor_address))
    c.setFont("Helvetica-Bold", 24)
    c.drawRightString(572, 740, "Invoice")
    c.setFillColor(colors.black)
    c.setFont("Helvetica", 10)
    c.drawString(40, 670, "Billed To")
    c.setFont("Helvetica-Bold", 10)
    c.drawString(40, 656, d.customer_name)
    c.setFont("Helvetica", 10)
    c.drawRightString(572, 670, f"Invoice Number: {d.invoice_number}")
    c.drawRightString(572, 656, f"Date: {d.date_str}")
    y = 610
    c.setFillColor(colors.HexColor("#e0e0e0"))
    c.rect(40, y - 6, 532, 20, fill=1, stroke=0)
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(46, y, "Item")
    c.drawRightString(370, y, "Quantity")
    c.drawRightString(460, y, "Rate")
    c.drawRightString(566, y, "Line Total")
    c.setFont("Helvetica", 10)
    for k, li in enumerate(d.lines):
        y -= 22
        if k % 2:
            c.setFillColor(colors.HexColor("#f5f5f5"))
            c.rect(40, y - 6, 532, 20, fill=1, stroke=0)
            c.setFillColor(colors.black)
        c.drawString(46, y, _fit(li.description, "Helvetica", 10, 260))
        c.drawRightString(370, y, d.qty(li.quantity))
        c.drawRightString(460, y, d.money(li.unit_price))
        c.drawRightString(566, y, d.money(li.amount))
    y -= 40
    for label, val in [("Sub Total", d.subtotal), (f"Sales Tax ({_pct(d.tax_rate)})", d.tax)]:
        c.drawString(390, y, label)
        c.drawRightString(566, y, d.money(val))
        y -= 16
    c.setFillColor(band)
    c.rect(384, y - 8, 188, 22, fill=1, stroke=0)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(390, y, "Total Due")
    c.drawRightString(566, y, d.money(d.total))
    c.setFillColor(colors.black)


def draw_typewriter(c: canvas.Canvas, d: Doc) -> None:
    c.setFont("Courier-Bold", 13)
    c.drawCentredString(306, 740, d.vendor_name.upper())
    c.setFont("Courier", 10)
    for k, line in enumerate(d.vendor_address):
        c.drawCentredString(306, 724 - 12 * k, line.upper())
    c.drawString(54, 676, f"BILL NO. {d.invoice_number}")
    c.drawRightString(558, 676, f"DATE: {d.date_str}")
    c.drawString(54, 660, f"SOLD TO: {d.customer_name.upper()}")
    # Keep the PRICE column clear of the TOTAL column when amounts are long (e.g. INR 19,38,366.96).
    # For every original-batch doc this stays at 470, so those PDFs render exactly as before.
    widest_total = max(stringWidth(d.money(li.amount), "Courier", 10) for li in d.lines)
    price_x = min(470, 558 - widest_total - 8)
    y = 628
    c.drawString(54, y, "-" * 84)
    y -= 14
    c.drawRightString(84, y, "QTY")
    c.drawString(100, y, "DESCRIPTION")
    c.drawRightString(price_x, y, "PRICE")
    c.drawRightString(558, y, "TOTAL")
    y -= 8
    c.drawString(54, y, "-" * 84)
    for li in d.lines:
        y -= 16
        c.drawRightString(84, y, d.qty(li.quantity))
        c.drawString(100, y, _fit(li.description.upper(), "Courier", 10, price_x - 180))
        c.drawRightString(price_x, y, d.money(li.unit_price))
        c.drawRightString(558, y, d.money(li.amount))
    y -= 12
    c.drawString(54, y, "-" * 84)
    y -= 20
    for label, val in [("NET AMOUNT", d.subtotal), (f"TAX {_pct(d.tax_rate)}", d.tax), ("AMOUNT DUE", d.total)]:
        c.drawString(360, y, label)
        c.drawRightString(558, y, d.money(val))
        y -= 15


def draw_grid(c: canvas.Canvas, d: Doc) -> None:
    c.setFont("Times-Bold", 16)
    c.drawRightString(558, 740, d.vendor_name)
    c.setFont("Times-Roman", 10)
    for k, line in enumerate(d.vendor_address):
        c.drawRightString(558, 726 - 12 * k, line)
    c.rect(54, 666, 230, 80, stroke=1, fill=0)
    c.setFont("Times-Roman", 11)
    c.drawString(62, 728, f"Reference: {d.invoice_number}")
    c.drawString(62, 712, f"Issued: {d.date_str}")
    c.drawString(62, 696, f"Customer: {_fit(d.customer_name, 'Times-Roman', 11, 160)}")
    c.setFont("Times-Bold", 20)
    c.drawCentredString(306, 630, "INVOICE")
    xs = [54, 80, 330, 380, 470, 558]
    top = 600
    rows = len(d.lines) + 1
    ys = [top - 20 * r for r in range(rows + 1)]
    c.grid(xs, ys)
    c.setFont("Times-Bold", 11)
    for x, h in zip(xs, ["#", "Description", "Qty", "Unit Cost", "Amount"]):
        c.drawString(x + 4, top - 14, h)
    c.setFont("Times-Roman", 11)
    for r, li in enumerate(d.lines, start=1):
        yy = top - 20 * r - 14
        c.drawString(58, yy, str(r))
        c.drawString(84, yy, _fit(li.description, "Times-Roman", 11, 240))
        c.drawRightString(376, yy, d.qty(li.quantity))
        c.drawRightString(466, yy, d.money(li.unit_price))
        c.drawRightString(554, yy, d.money(li.amount))
    t_top = ys[-1] - 20
    c.grid([380, 470, 558], [t_top - 20 * r for r in range(4)])
    for r, (label, val) in enumerate([("Subtotal", d.subtotal), (f"Tax {_pct(d.tax_rate)}", d.tax), ("Balance Due", d.total)]):
        yy = t_top - 20 * r - 14
        c.setFont("Times-Bold" if r == 2 else "Times-Roman", 11)
        c.drawString(384, yy, label)
        c.drawRightString(554, yy, d.money(val))


def draw_minimal(c: canvas.Canvas, d: Doc) -> None:
    c.setFont("Helvetica", 28)
    c.drawString(54, 716, "Invoice")
    c.setFont("Helvetica", 10)
    c.drawString(54, 690, f"Invoice No: {d.invoice_number}")
    c.drawString(54, 676, f"Date: {d.date_str}")
    c.setFont("Helvetica", 9)
    c.drawString(330, 704, "Billed to")
    c.setFont("Helvetica", 10)
    for k, line in enumerate([d.customer_name, *d.customer_address]):
        c.drawString(330, 690 - 13 * k, line)
    y = 610
    c.setFont("Helvetica", 9)
    c.drawString(54, y, "Description")
    c.drawRightString(558, y, "Amount")
    c.setLineWidth(0.4)
    c.line(54, y - 6, 558, y - 6)
    c.setFont("Helvetica", 10)
    for li in d.lines:
        y -= 24
        c.drawString(54, y, li.description)
        c.drawRightString(558, y, d.money(li.amount))
        c.line(54, y - 8, 558, y - 8)
    y -= 36
    for label, val in [("Subtotal", d.subtotal), (f"Tax ({_pct(d.tax_rate)})", d.tax), ("Total", d.total)]:
        c.drawString(420, y, label)
        c.drawRightString(558, y, d.money(val))
        y -= 16
    c.line(54, 130, 558, 130)
    c.setFont("Helvetica-Bold", 11)
    c.drawString(54, 110, d.vendor_name)
    c.setFont("Helvetica", 9)
    c.drawString(54, 96, ", ".join(d.vendor_address))
    c.drawString(54, 82, "Payment due within 30 days. Thank you for your business.")


def render(d: Doc, path: Path, rng: random.Random) -> None:
    c = canvas.Canvas(str(path), pagesize=letter)
    c.setTitle(d.doc_id)
    if d.template == "classic":
        draw_classic(c, d)
    elif d.template == "banded":
        draw_banded(c, d, rng)
    elif d.template == "typewriter":
        draw_typewriter(c, d)
    elif d.template == "grid":
        draw_grid(c, d)
    else:
        draw_minimal(c, d)
    c.save()


def degrade(path: Path, rng: random.Random, doc_id: str) -> None:
    """Make the PDF look scanned: rasterize, rotate a little, blur, add noise, JPEG artifacts."""
    pdf = pdfium.PdfDocument(str(path))
    img = pdf[0].render(scale=150 / 72).to_pil().convert("L")
    pdf.close()
    img = img.rotate(rng.uniform(-3, 3), resample=Image.BICUBIC, fillcolor=255)
    img = img.filter(ImageFilter.GaussianBlur(rng.uniform(0.5, 1.1)))
    rng.uniform(20, 45)  # kept so the main rng sequence (and the original batch) is unchanged
    # Noise comes from its own rng seeded by doc_id, so it is reproducible and independent.
    noise = Image.frombytes("L", img.size, random.Random(f"noise-{doc_id}").randbytes(img.size[0] * img.size[1]))
    img = Image.blend(img, noise, rng.uniform(0.06, 0.14))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=rng.randint(35, 60))
    buf.seek(0)
    Image.open(buf).save(path, "PDF", resolution=150.0)


def _emit(d: Doc, rng: random.Random, raw_dir: Path, splits: dict) -> None:
    pdf_path = raw_dir / f"{d.doc_id}.pdf"
    render(d, pdf_path, rng)
    degraded = rng.random() < DEGRADE_RATE
    if degraded:
        degrade(pdf_path, rng, d.doc_id)
    truth = d.truth().model_dump(exclude={"confidence"})
    (LABELED / f"{d.doc_id}.json").write_text(json.dumps(truth, indent=2, ensure_ascii=False) + "\n")
    splits[d.doc_id] = {
        "template": d.template,
        "degraded": degraded,
        "currency": d.currency or "none",
        "split": "dev" if d.template in DEV_TEMPLATES else "heldout",
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--batch", choices=["all", "original", "currency"], default="all")
    ap.add_argument("--raw-dir", type=Path, default=RAW, help="Where PDFs go (labels always go to data/labeled)")
    args = ap.parse_args()

    args.raw_dir.mkdir(parents=True, exist_ok=True)
    LABELED.mkdir(parents=True, exist_ok=True)
    SPLITS.parent.mkdir(parents=True, exist_ok=True)
    splits = json.loads(SPLITS.read_text()) if SPLITS.exists() else {}

    if args.batch in ("all", "original"):
        rng = random.Random(args.seed)
        fake = Faker("en_US")
        Faker.seed(args.seed)
        for template in TEMPLATES:
            for i in range(1, PER_TEMPLATE + 1):
                _emit(make_doc(template, i, rng, fake), rng, args.raw_dir, splits)

    if args.batch in ("all", "currency"):
        rng = random.Random(args.seed + 1000)
        fakers = {}
        for code, locale in CURRENCY_LOCALE.items():
            fakers[code] = Faker(locale)
            fakers[code].seed_instance(args.seed + 1000 + CURRENCIES.index(code))
        for t, template in enumerate(TEMPLATES):
            for i in range(1, CURRENCY_PER_TEMPLATE + 1):
                cur = CURRENCIES[(t + i) % len(CURRENCIES)]
                _emit(make_doc(template, i, rng, fakers[cur], currency=cur), rng, args.raw_dir, splits)

    SPLITS.write_text(json.dumps(dict(sorted(splits.items())), indent=2) + "\n")
    n_dev = sum(s["split"] == "dev" for s in splits.values())
    n_deg = sum(s["degraded"] for s in splits.values())
    n_cur = sum(s["currency"] not in ("USD", "none") for s in splits.values())
    print(f"splits file: {len(splits)} invoices ({n_dev} dev / {len(splits) - n_dev} heldout, "
          f"{n_deg} degraded, {n_cur} non-USD)")


if __name__ == "__main__":
    main()
