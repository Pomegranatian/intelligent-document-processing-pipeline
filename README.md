# Intelligent Document Processing Pipeline

An AWS pipeline that extracts structured fields from invoices and CMS-1500 medical claims. A small validation agent checks the results and either files them automatically or sends them to a human review queue.

**Status:** invoices work end to end on AWS (week 1). CMS-1500 claims, config-driven document types and infrastructure as code (CDK) are next.

**Headline numbers (invoices, held-out set of 44 synthetic documents in 2 layouts never used for tuning):**
- Fully correct documents: **70.5%** with Textract alone, **93.2%** with Textract + Claude Haiku 4.5 structuring.
- The validation agent auto-filed **97.7%** of held-out documents and sent the rest to human review. Run once as frozen, it auto-filed 1 document with an invented value; two guards added after that finding (labeled post-hoc below) auto-file the same share with 0 wrong.
- About **$0.016 per document** (Textract $0.010 + Haiku) and **6.3 s p95 latency** per document in the eval; one document through the deployed AWS pipeline took 8.6 s and $0.019.
- Every number comes from a run on labeled data. The tables below give dev and held-out results separately.

## Architecture

Invoices are built as shown; CMS-1500 claims will use the same path with Textract Queries.

```
Upload (S3) -> Lambda -> Textract -> Bedrock (Claude Haiku) structuring
   -> Validation agent (sum checks, format checks, targeted re-extract, max 2 retries)
   -> confident? yes -> DynamoDB
                 no  -> human review queue (audit-logged edits) -> DynamoDB
   failures -> idempotent retry -> SQS dead-letter queue
```

### Document types are configuration

Each document type is one entry in `src/config/doc_types.py`: its schema, Textract method, frozen structuring prompt, validators, agent, scorer and auto-file threshold. The eval harness, CI gate, Lambda and review app look the type up there; none of them import invoice code directly, and a unit test fails if one starts to. The S3 key (`<customer_id>/<doc_type>/<doc_id>.pdf`) selects the type in the cloud, and the review app's type picker lists the registry. Adding CMS-1500 claims means adding an entry plus its schema, prompt, validators and labeled set.

The refactor was checked by running the code before and after it on every approach and both splits from cached outputs: all 8 runs gave identical results for every document.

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
| v2 + guards + row-pairing check (vision-v2) | dev | 92.4% | 100% | 0 | 5 docs (3) |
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

**Row-pairing check (vision-v2):** the image reading also reports the amount printed on each row, and a row is disputed when OCR pairs the same description with a different amount. On the 17 correct dev scans, shifting every description down one row in the extraction (the tilted-scan failure) was caught 15 of 15 times (1 scan excluded: all its descriptions are identical, so a shift changes nothing). Cost: 2 false alarms on 17 correct scans, both on the borderless typewriter layout, where the image reader itself paired descriptions with the next row's amount. Kept anyway, because without it a scan whose only error is shifted rows is auto-filed with wrong data.

**Known limit (tilted scans):** on a strongly tilted page (`inv_classic_15`, about 3 degrees) the image reader shifts the rows the same way OCR does, so the two readings agree on the wrong pairing and the pairing check cannot see it. In the cloud run that document still went to review, but only because the two readings disagreed on the number of rows. The real fix is to straighten (deskew) the scan before either reader sees it.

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

## Running on AWS (week 1: manual deployment; week 2 moves this to CDK)

```
s3://<bucket>/<customer_id>/<doc_type>/<doc_id>.pdf   (upload)
   -> S3 event (only keys ending in .pdf)
   -> Lambda idp-process-document (Python 3.12, 1 GB, 120 s timeout, 1 async retry, events expire after 1 h)
        Textract AnalyzeExpense -> raw output saved as <doc_id>.textract.json next to the upload
        Haiku structuring -> checks -> scoped corrections -> blind image check on scans -> route
   -> DynamoDB idp-documents (partition key customer_id, sort key doc_id): status auto_filed | needs_review
      | failed, extracted fields, failed checks, disputed fields with both readings, cost, latency, versions, trace
   -> failures after the retry: SQS dead-letter queue idp-failed-documents (event + error, kept 14 days)

Review app (Streamlit, local, your own AWS credentials)
   -> needs_review documents: page image, disputed fields, failed checks, editable fields, live re-check
   -> approve / reject: one DynamoDB transaction updates the document AND writes an audit entry
      to idp-audit (who, when, AWS identity, before, after, changed fields, note)
```

- **Least privilege:** the Lambda's role can read `.pdf` and read/write `.textract.json` in one bucket, call `AnalyzeExpense`, invoke one Haiku inference profile, get/put/update items in one table, and send messages to one queue. Nothing else, and it cannot read or write the audit table. See `infra/manual/lambda-permissions.template.json`; the account id is filled in at deploy time and never committed.
- **Idempotency:** a document is identified by customer, doc id and the S3 ETag (content hash). A repeated event for a finished document is skipped before any paid call, and the DynamoDB write is conditional.
- **Data separation:** the customer id is the first part of every S3 key and the DynamoDB partition key.
- **Bucket:** public access blocked, default encryption (SSE-S3), tagged `project=idp`. Logs are kept 14 days.

**First end-to-end run (2026-12-03):** a scanned invoice (`inv_classic_15`) uploaded to S3 was processed in 8.6 s (Lambda duration; 148 MB memory used) for $0.0187 (Textract $0.010, Haiku structuring $0.0055, image check $0.0033). It was saved as `needs_review` with the disputed field `vendor_name`: OCR "Dodson and Vance", image "Larson, Dodson and Vance" (correct). The record also had 5 of 6 line descriptions on the wrong rows (the tilted-scan problem; the local run of the same file had 2), so Textract's output for the same file varies between calls. Routing was right here only because the vendor dispute sent the document to review: row shifts on tilted scans are still a blind spot, since the image check compares descriptions in order but not which numbers they are paired with.

### Failure handling and human review (Day 6)

- **Bounded retries.** Each attempt is counted on the document's record before any paid call. Lambda retries a failed run once; Textract output saved by the first attempt is reused on the retry, so Textract is paid for once. After 2 attempts the document goes to human review without further paid calls, so re-deliveries cannot loop.
- **Failed documents are visible, not lost.** If an attempt crashes, the record is set to `failed` with the error type and message, and the review app lists it. Errors that cannot succeed on a retry (Textract rejecting the file as unsupported, corrupt or too large) stop there. Anything else (throttling, timeouts, bugs) is retried once and then sent to the SQS dead-letter queue with the original event and the error.
- **Human edits are never overwritten.** Every pipeline write to DynamoDB is conditional, so a late retry cannot replace a record a person has approved or rejected.
- **Audit log.** Approve and reject are one DynamoDB transaction: the document update and the audit entry both happen or neither does. The reviewer name is required; the AWS identity is recorded alongside it.
- **Metrics.** The Lambda writes one CloudWatch metric line per document (processed, auto-filed, needs review, failed, cost, latency, Textract reused, attempt cap reached), shown with Lambda errors and dead-letter queue depth on the `idp-pipeline` dashboard (`infra/manual/dashboard.json`).
- **Per-document cost cap.** The agent stops correcting once a document's Bedrock + Textract cost passes $0.05 and sends it to review.

**Cloud tests (2026-12-07):**

| Test | Before the fix | After the fix |
|---|---|---|
| Text file uploaded as `.pdf` | 2 Lambda runs, record stuck at `processing`, event in the dead-letter queue about 90 s later | 1 run, record `failed` with `UnsupportedDocumentException` 11 s after upload, no retry, nothing in the queue |
| Human review of `inv_classic_15` (vendor disputed) | | Reviewer corrected the vendor to "Larson, Dodson and Vance" (matches the label); record `human_approved`; audit entry `approve_with_edits`, changed fields `vendor_name`, before and after stored, same timestamp as the document update |

The first version left failed documents stuck in `processing`, where no reviewer would ever see them; the table shows that run and the fixed one.

```bash
./scripts/build_lambda.sh                    # build/lambda.zip (Linux wheels, no AWS calls)
aws s3 cp invoice.pdf s3://$IDP_BUCKET/demo-customer/invoice/invoice.pdf   # triggers the pipeline
streamlit run src/ui/app.py                  # local review app (upload, review queue, all documents, audit log)
./scripts/teardown.sh                        # deletes every resource above (asks for confirmation)
```

## Tests and the CI eval gate

GitHub Actions (`.github/workflows/eval.yml`) runs on every push and pull request: the unit tests, then an eval gate (`src/eval/ci_gate.py`) that scores all three approaches on a committed subset of 12 dev invoices (`data/ci/`, 3 MB) and fails the build on any quality regression.

- **No AWS in CI.** The subset includes the cached Textract, Haiku and image-check outputs for those 12 documents, so the job has no AWS credentials and costs nothing. If a change needs a model output that is not cached (for example a new prompt version), those documents count as missing and the gate fails, asking for a local rerun.
- **What fails the build:** any metric lower than the committed baseline (`data/ci/baseline.json`), any document that used to be fully correct and no longer is, any missing document, and, regardless of the baseline, any document auto-filed that is not fully correct. Everything is cached, so results are deterministic and no tolerance is needed.
- **Dev documents only.** The subset covers all 3 dev layouts, scans, every currency, and each agent path (clean auto-file, successful correction, failed correction, image-check dispute, row-pairing false alarm). Held-out documents are never part of the gate.
- **Checked by breaking things on purpose:** lowering the auto-file threshold from 0.80 to 0.4 failed the gate (2 wrong documents auto-filed), and mapping Textract's vendor address into the vendor name failed it (fully correct 75% -> 0% for Textract only). Both runs used a scratch copy of the repo with no AWS credentials.

```bash
python -m src.eval.ci_gate                    # what CI runs
python scripts/make_ci_subset.py              # rebuild data/ci/ from the local caches (no AWS calls)
python -m src.eval.ci_gate --update-baseline  # only after a deliberate, reviewed improvement
```

## Data

All documents are synthetic, generated with reportlab and Faker. This repo contains no real PII or patient data.

**Invoices:** 110 generated PDFs in 5 layouts (`data_gen/make_invoices.py`).

**CMS-1500 claims:** 50 filled forms made by writing invented values onto the official blank form (`data_gen/make_cms1500.py`). The blank form is not in this repo; download it from CMS ([cms1500.pdf](https://www.cms.gov/medicare/cms-forms/cms-forms/downloads/cms1500.pdf)) and save it as `data/templates/cms1500_blank.pdf`. CMS publishes it with a large "SAMPLE" watermark; the generator removes the two watermark text objects and nothing else.
- Patients, insured IDs, providers, addresses and amounts are invented. Diagnosis (ICD-10) and procedure (CPT/HCPCS) codes are real code values picked at random from short lists, so a claim's codes do not describe a real visit. Billing NPIs are random but pass the NPI check digit, so the validator has something real to check.
- Ground truth is exact because it is written before the form is drawn: patient name, date of birth, insured ID, up to 8 diagnosis codes, 1 to 6 service lines (date, place of service, procedure code, modifiers, diagnosis pointer, charge, units), total charge, billing provider name and NPI.
- Diagnosis codes are printed without the decimal point, as the form's instructions require (`E119`), and labeled with it (`E11.9`), so extraction has to restore it.
- **Split by print style, since there is only one form layout:** dev = typed (Courier), billing-software (Helvetica) and bold with small per-field jitter, 30 forms; held-out = a misaligned printer (every value shifted 3 to 7 points, often onto the box lines) and a small font with 8-digit service dates, 20 forms. 20 of the 50 are rasterized, tilted and noised to look scanned.

## Setup

```bash
uv venv --python 3.12
source .venv/bin/activate
uv pip install -r requirements.txt
cp .env.example .env
```

AWS credentials come from `~/.aws` (`aws configure`) and are never stored in this repo.
