"""Make ONE simple synthetic invoice for the Day 1 Textract smoke test.

The full multi-template generator (make_invoices.py) comes on Day 2.
"""
from pathlib import Path

from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

OUT = Path(__file__).resolve().parents[1] / "data" / "raw" / "invoice" / "sample_0001.pdf"

LINES = [("Consulting hours", 10, 120.00), ("Cloud hosting (monthly)", 1, 249.99), ("Support plan", 2, 75.50)]
TAX_RATE = 0.07


def main() -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(OUT), pagesize=letter)
    c.setFont("Helvetica-Bold", 18)
    c.drawString(72, 720, "Northwind Analytics LLC")
    c.setFont("Helvetica", 10)
    c.drawString(72, 704, "410 Example Ave, Springfield, IL 62701")
    c.setFont("Helvetica-Bold", 14)
    c.drawString(400, 720, "INVOICE")
    c.setFont("Helvetica", 10)
    c.drawString(400, 704, "Invoice #: INV-10421")
    c.drawString(400, 690, "Invoice Date: 2026-10-15")
    c.drawString(72, 660, "Bill To: Contoso Retail Inc.")

    y = 620
    c.setFont("Helvetica-Bold", 10)
    for x, h in [(72, "Description"), (320, "Qty"), (380, "Unit Price"), (480, "Amount")]:
        c.drawString(x, y, h)
    c.setFont("Helvetica", 10)
    subtotal = 0.0
    for desc, qty, price in LINES:
        y -= 18
        amount = round(qty * price, 2)
        subtotal += amount
        c.drawString(72, y, desc)
        c.drawString(320, y, str(qty))
        c.drawString(380, y, f"${price:,.2f}")
        c.drawString(480, y, f"${amount:,.2f}")
    subtotal = round(subtotal, 2)
    tax = round(subtotal * TAX_RATE, 2)
    total = round(subtotal + tax, 2)
    y -= 36
    for label, val in [("Subtotal", subtotal), ("Tax (7%)", tax), ("Total", total)]:
        c.drawString(380, y, label)
        c.drawString(480, y, f"${val:,.2f}")
        y -= 16
    c.save()
    print(f"wrote {OUT}  subtotal={subtotal} tax={tax} total={total}")


if __name__ == "__main__":
    main()
