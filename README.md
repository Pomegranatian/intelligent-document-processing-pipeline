# Intelligent Document Processing Pipeline

An AWS pipeline that extracts structured fields from invoices and CMS-1500 medical claims. A small validation agent checks the results and either files them automatically or sends them to a human review queue.

**Status:** work in progress. Results tables will appear here once they are measured.

## Planned architecture

```
Upload (S3) -> Lambda -> Textract -> Bedrock (Claude Haiku) structuring
   -> Validation agent (sum checks, format checks, targeted re-extract, max 2 retries)
   -> confident? yes -> DynamoDB
                 no  -> human review queue (audit-logged edits) -> DynamoDB
   failures -> idempotent retry -> SQS dead-letter queue
```

## Approaches compared

1. Textract only (baseline)
2. Textract + Claude Haiku structuring
3. Full agent (validation, re-extract, routing)

### Invoices (110 synthetic, 5 layouts, 5 currencies; dev = 3 layouts / 66 docs, held-out = 2 unseen layouts / 44 docs)

| Approach | Split | Field acc. | Line acc. | Fully correct | Cost/doc | p95 latency |
|---|---|---|---|---|---|---|
| Textract only | dev | 98.7% | 94.1% | 84.8% | $0.010 | 2.75 s |
| Textract only | **held-out** | 96.4% | 95.4% | 70.5% | $0.010 | 2.75 s |
| Textract + Haiku 4.5 (prompt v2) | dev | 99.1% | 97.9% | 90.9% | $0.0149 | 5.16 s |
| Textract + Haiku 4.5 (prompt v2) | **held-out** | **99.4%** | **99.6%** | **93.2%** | $0.0146 | 4.97 s |
| Full agent | | TBD | | | | |

Baseline measured 2026-11-29, Haiku 2026-12-02. 90 invoices show USD or no currency; 20 are in EUR (`1.234,56 €`), GBP, INR (`Rs. 1,23,456.78`) and JPY (no decimals). Field accuracy covers vendor, date, invoice number, currency, subtotal, tax, total. Currency is scored as shown on the document (None when amounts have no symbol or code). Latency is per document: the Textract call, plus the Haiku call for the Haiku rows. Cost: Textract at $0.01/page plus Haiku tokens at $1 / $5 per million input / output tokens (about 2,500 in and 300 out per invoice).
Caveat: the baseline's date parser knows the 6 date formats the generator uses, so its date accuracy (100%) is optimistic.

**How the Haiku prompt was developed:** v1 was written before seeing any Haiku output and run on dev only. On dev it scored 56.1% fully correct, mainly because it answered USD on 26 invoices that show no currency, and it still paired descriptions with the wrong row on tilted scans. v2 fixed both using dev errors only: a stricter currency rule, and page text whose y positions are corrected for tilt (a projection-profile estimate of the page slope, since Textract's own line polygons underestimated it about 4x). v2 was then frozen and run once on held-out. One disclosure: the single smoke-test call before the dev runs used a held-out invoice (`inv_minimal_01`) and showed the same USD default, which the dev run then confirmed on 26 dev invoices.

**Why held-out improves more than dev:** the baseline's held-out failures are mostly interpretation problems (vendor name only in a footer, the invoice number labeled "Reference:"), which an LLM reading the page text fixes. Dev has more OCR damage on scanned copies, which the LLM cannot repair because it never sees the image.

**What Haiku gets wrong (both splits, 110 docs):**
- **Defaults to USD on bare amounts (4 docs):** still happens on a few invoices that print no currency, despite the prompt rule. The baseline never does this.
- **Changes a number while copying it (1 doc):** `1,08,358.42` (Indian grouping) came back as `1083584.42`. The line items then no longer add up to the subtotal, so a sum check catches it.
- **OCR damage it cannot repair (3 docs):** "ITB" for "1TB", "Dodson and Vance" for "Larson, Dodson and Vance", and a lost umlaut.
- **Heavily tilted scans (2 docs):** one or two rows still mismatched after tilt correction.

These are the targets for the validation agent: a sum check, and a rule that a currency is only allowed if a currency symbol or code appears in the page text.

**Where Textract only fails (all 110 docs):**
- **Vendor name missing (10 docs):** Textract returns no `VENDOR_NAME` when the name is white text on a colored band or appears only in a footer.
- **Row misalignment on scanned copies (7 docs):** on tilted scans, descriptions shift one row against their numbers. The totals still add up, so a sum check alone won't catch it.
- **Unusual labels (5 docs):** "Reference:" is not recognized as the invoice number.
- **OCR character errors:** for example, "1TB" read as "ITB", "Larson, Dodson and Vance" cut to "Dodson and Vance", and the umlaut dropped from "Möchlichen" on a scan.
- **Scanned vs. clean:** line accuracy is 82.6% on scanned copies vs. 100% on clean ones. Totals are 100% correct on both.
- **Currencies are not a failure source:** Textract identified the currency on all 20 non-USD invoices, and every subtotal, tax and total parsed correctly. Per-currency samples are small (4 docs each), so treat this as a sanity check, not a benchmark.

## Data

All documents are synthetic, generated with reportlab and Faker. This repo contains no real PII or patient data.

## Setup

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -r requirements.txt
cp .env.example .env
```

AWS credentials come from `~/.aws` (`aws configure`) and are never stored in this repo.
