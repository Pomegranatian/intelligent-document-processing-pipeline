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
| Agent v2 + guards (checks, scoped corrections, image cross-check) | dev | 99.6% | 98.1% | 95.5% | $0.0162 | 6.78 s |
| Agent v2, before guards | **held-out** | **100.0%** | 97.3% | **95.5%** | $0.0158 | 6.34 s |
| Agent v2 + guards (post-hoc, see below) | held-out | 100.0% | 99.6% | 97.7% | $0.0158 | 6.34 s |

**Routing (auto-file vs human review), threshold chosen on dev, applied once to held-out:**

| Agent | Split | Auto-filed | Fully correct among auto-filed | Wrong docs auto-filed | Review queue (of which actually wrong) |
|---|---|---|---|---|---|
| v1: blanket scan penalty, t = 0.99 (+ guards) | dev | 66.7% | 100% | 0 | 22 docs (3) |
| v1, before guards | **held-out** | 65.9% | 96.6% | 1 | 15 docs (1) |
| v2: blind image cross-check on scans, t = 0.80 (+ guards) | dev | 95.5% | 100% | 0 | 3 docs (3) |
| v2, before guards | **held-out** | **97.7%** | **97.7%** | 1 | 1 doc (1) |
| v2 + guards (post-hoc) | held-out | 97.7% | 100% | 0 | 1 doc (1) |

Threshold rule (fixed before looking at held-out): the lowest confidence threshold with zero wrong documents auto-filed on dev.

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

### The validation agent

1. **Checks** (`src/agent/validators_invoice.py`): required fields, date, quantity x unit price = amount, lines sum to subtotal, subtotal + tax = total, and a currency only if its symbol or code is printed. On the ground truth all 110 invoices pass (no false alarms). On Haiku v2's dev output the checks flag 4 of 6 wrong invoices and 0 of 60 correct ones.
2. **Fix or escalate** (the agentic step): when a check fails, Haiku gets the failure messages and the page text and chooses a tool: `submit_corrected_invoice` or `escalate_to_human`. At most 2 attempts and a $0.05 per-document cost cap. On dev it corrected the 2 USD defaults and escalated the 2 sum failures; on one of those it blamed "inconsistent numbers on the page" when the error was its own retyped digit, so its stated reasons are not always right even when the action is.
3. **Scan cross-check** (v2): a PDF without a text layer is treated as a scan. Haiku then reads the page image blind (it never sees the OCR-based answer), and code compares the two readings field by field. Agreement confirms a field; disagreement sends only that field to a human with both readings. The image reading never overwrites a value. On the 20 dev scans it flagged all 3 OCR misreads ("Larson, Dodson and Vance", "MÖCHLICHEN", a missing line) with its own reading correct each time, and raised 1 false alarm (06.09.2026 read month-first), after which dates are only disputed when the digits differ. On held-out it caught "1TB" misread as "ITB".
4. **Confidence and routing**: 0 if a check still fails or the model escalated; 0.5 if the image reading disputes a field; otherwise Textract's mean word confidence.

**Why v2:** v1 had no way to tell a good scan from a bad one, so its only safe policy was to send nearly every scan to a person (on dev, 23 reviews to catch 4 errors). The blind second reading gives a per-field signal, so v2 sends only the disputed field.

**The held-out miss, and the guards added because of it:** on `inv_minimal_07` the correction step fixed the currency as asked, but also filled in quantity 1 and unit price = amount on every line, values that layout never prints. All checks passed (1 x price = amount), so it was auto-filed with made-up values. Two guards were added, both enforced in code:
- **Scoped corrections:** each failed check maps to the fields it allows a correction to change (a currency failure may change only `currency`). Any other change is discarded and logged, and a correction may not fill in a quantity or unit-price column that the page does not print.
- **Every value must be on the page:** a new check that every extracted number, the vendor name, the invoice number and each line description appear in the page text. No false alarms on clean invoices' ground truth; on Haiku's dev output it flags only the retyped digit (`1,083,584.42` is not on the page), and with that message the correction step then copied the number correctly.

The correction prompt also now says to leave other fields untouched. In the re-run the model did not attempt any out-of-scope change, so the code guard did not have to fire; replaying the original over-reaching correction through it discards the invented line-item values and gives a fully correct invoice. Because the problem was found on held-out, the "+ guards" held-out rows are post-hoc and not an unbiased estimate; the "before guards" rows are the honest held-out result. (The per-document files of the before-guards held-out run were accidentally overwritten; its numbers above were recorded from that run's output.)

**Cost of the agent:** Textract $0.010 + Haiku structuring ~$0.004 + corrections on ~5% of docs + image check ~$0.003 on scans only = about $0.016 per document. p95 latency 6.3-6.8 s.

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
