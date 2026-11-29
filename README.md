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
| Textract only | held-out | 96.4% | 95.4% | 70.5% | $0.010 | 2.75 s |
| Textract + Haiku | | TBD | | | | |
| Full agent | | TBD | | | | |

Measured 2026-11-29. 90 invoices show USD or no currency; 20 are in EUR (`1.234,56 €`), GBP, INR (`Rs. 1,23,456.78`) and JPY (no decimals). Field accuracy covers vendor, date, invoice number, currency, subtotal, tax, total. Currency is scored as shown on the document (None when amounts have no symbol or code). Latency is the Textract call only.
Caveat: the baseline's date parser knows the 6 date formats the generator uses, so its date accuracy (100%) is optimistic.

**Where Textract-only fails (all 110 docs):**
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
