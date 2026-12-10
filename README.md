# Intelligent Document Processing Pipeline

[![tests and eval gate](https://github.com/Pomegranatian/intelligent-document-processing-pipeline/actions/workflows/eval.yml/badge.svg)](https://github.com/Pomegranatian/intelligent-document-processing-pipeline/actions/workflows/eval.yml)

> **TL;DR**
> - **What:** an AWS pipeline (S3, Lambda, Textract, Claude Haiku 4.5 on Bedrock, DynamoDB) that extracts structured fields from invoices and CMS-1500 medical claims; a small validation agent auto-files confident results and sends the rest to a human review queue.
> - **For:** teams that process invoices or medical claims and want only checked, confident extractions filed without a person, with every number measured on labeled data.
> - **Result (held-out, never used for tuning):** invoices 93.2% fully correct with Haiku and 97.7% auto-filed by the agent, 1 of them wrong (0 wrong of 43 after post-hoc guards); claims 40% fully correct (8 of 20) with the agent, 9 of 20 auto-filed, of which 1 was wrong.

**Status (2026-12-10):** invoices and CMS-1500 claims both run end to end on AWS, and the whole system is defined in CDK (one command to deploy, one to remove; round trip tested). The eval numbers below come from cached Textract output (all three approaches, dev and held-out, held-out run once). Document types are config-driven. Haiku 4.5 was also compared with Kimi K3.1 and Amazon Nova Pro on dev, plus one post-hoc Kimi run on the held-out claims; Haiku stays the default ([Comparing other models](#comparing-other-models-dev-plus-one-held-out-claims-run)).

**Invoices (held-out: 44 synthetic documents, 2 layouts never used for tuning):**
- Fully correct: **70.5%** with Textract alone, **93.2%** with Textract + Claude Haiku 4.5.
- Agent: **97.7% auto-filed** on held-out, **1 wrong** (an invented value). After two post-hoc guards: **0 wrong of 43** auto-filed.
- **$0.016** and **6.3 s p95** per document in the eval; one document through the deployed pipeline: 8.6 s, $0.019.

**CMS-1500 claims (held-out: 20 synthetic forms, 2 print styles never used for tuning):**
- Fully correct: **0%** with Textract Queries alone (by design: Queries can't read table rows), **30%** (6 of 20) with Textract + Haiku, **40%** (8 of 20) with the agent.
- Agent: **9 of 20 auto-filed, 8 of those 9 fully correct** (98.4% field accuracy on the 9). The other 11 went to review, all with a real error.
- **1 wrong auto-file:** an OCR misread printed in the right box, so every check passed. It is the most useful failure here; see [the held-out failure analysis](#held-out-failure-analysis).
- **$0.027** and **11.5 s p95** per claim in the eval.

Every number comes from a run on labeled data; dev and held-out are reported separately.

## Architecture

Invoices and CMS-1500 claims both run through this path in the cloud. Claims use Textract Queries (AnalyzeDocument) instead of AnalyzeExpense.

```mermaid
flowchart TD
    U["Upload PDF to S3<br/>customer_id/doc_type/doc_id.pdf"] --> L["Lambda"]
    L --> T["Textract<br/>AnalyzeExpense or Queries"]
    T --> H["Bedrock: Claude Haiku<br/>structuring"]
    H --> V{"Validation agent<br/>checks, scoped corrections<br/>max 2 attempts, cost cap"}
    V -- "confident" --> D[("DynamoDB")]
    V -- "not confident" --> R["Human review queue<br/>audit-logged edits"]
    R --> D
    L -. "error after idempotent retry" .-> Q["SQS dead-letter queue"]
```

### Document types are configuration

Each document type is one entry in `src/config/doc_types.py`: its schema, Textract method, frozen structuring prompt, validators, agent, scorer and auto-file threshold. The eval harness, CI gate, Lambda and review app look the type up there; none of them import invoice code directly, and a unit test fails if one starts to. The S3 key (`<customer_id>/<doc_type>/<doc_id>.pdf`) selects the type in the cloud, and the review app's type picker lists the registry. CMS-1500 claims were added this way: one entry plus their own schema, prompt, validators, agent, scorer and labeled set.

The refactor was checked by running the code before and after it on every approach and both splits from cached outputs: all 8 runs gave identical results for every document.

## Approaches compared

1. Textract only (baseline)
2. Textract + Claude Haiku structuring
3. Full agent (validation, re-extract, routing)

**Key to the labels in the tables:**
- **dev / held-out:** dev is used for tuning; held-out is never used for tuning and each frozen version is run on it once.
- **prompt v2** (invoices, code name `inv-v2`) and **cms-v1 / cms-v2** (claims): versions of the Haiku structuring prompt. `inv-v2` and `cms-v2` are frozen and give the reported numbers.
- **Agent v1 / v2** (invoices): v1 penalizes every scanned page (threshold 0.99); v2 adds a blind image cross-check on scans (threshold 0.80). **cms-agent-v1** is the claims agent.
- **vision-v2:** the image cross-check with an added row-pairing check (measured on dev only).
- **+ guards:** two code guards added to the invoice agent after its held-out run: corrections may only change the fields named by the failed checks, and every value must be printed on the page.
- **post-hoc:** changed after seeing held-out results, so not an unbiased estimate; the matching "before" row is the honest held-out number.
- **Fully correct:** every field and every line item or service line right.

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

Threshold rule (fixed before looking at held-out): the lowest confidence threshold that auto-files no wrong document on the dev set.

Baseline measured 2026-11-29, Haiku 2026-12-02. 90 invoices show USD or no currency; 20 are in EUR (`1.234,56 €`), GBP, INR (`Rs. 1,23,456.78`) and JPY (no decimals). Field accuracy covers vendor, date, invoice number, currency, subtotal, tax, total. Currency is scored as shown on the document (None when amounts have no symbol or code). Latency is per document: the Textract call, plus the Haiku call for the Haiku rows. Cost: Textract at $0.01/page plus Haiku tokens at $1 / $5 per million input / output tokens (about 2,900 in and 380 out per invoice for the structuring call).
Caveat: the baseline's date parser knows the 6 date formats the generator uses, so its date accuracy (100%) is optimistic.

<details>
<summary><b>How the invoice Haiku prompt was developed</b> (dev only)</summary>

**How the Haiku prompt was developed:** v1 was written before seeing any Haiku output and run on dev only. On dev it scored 56.1% fully correct, mainly because it answered USD on 26 invoices that show no currency, and it still paired descriptions with the wrong row on tilted scans. v2 fixed both using dev errors only: a stricter currency rule, and page text whose y positions are corrected for tilt (a projection-profile estimate of the page slope, since Textract's own line polygons underestimated it about 4x). v2 was then frozen and run once on held-out. One disclosure: the single smoke-test call before the dev runs used a held-out invoice (`inv_minimal_01`) and showed the same USD default, which the dev run then confirmed on 26 dev invoices.

</details>

**Why held-out improves more than dev:** the baseline's held-out failures are mostly interpretation problems (vendor name only in a footer, the invoice number labeled "Reference:"), which an LLM reading the page text fixes. Dev has more OCR damage on scanned copies, which the LLM cannot repair because it never sees the image.

<details>
<summary><b>What Haiku gets wrong on invoices</b> (both splits, 110 docs)</summary>

**What Haiku gets wrong (both splits, 110 docs):**
- **Defaults to USD on bare amounts (4 docs):** still happens on a few invoices that print no currency, despite the prompt rule. The baseline never does this.
- **Changes a number while copying it (1 doc):** `1,08,358.42` (Indian grouping) came back as `1083584.42`. The line items then no longer add up to the subtotal, so a sum check catches it.
- **OCR damage it cannot repair (3 docs):** "ITB" for "1TB", "Dodson and Vance" for "Larson, Dodson and Vance", and a lost umlaut.
- **Heavily tilted scans (2 docs):** one or two rows still mismatched after tilt correction.

These are the targets for the validation agent: a sum check, and a rule that a currency is only allowed if a currency symbol or code appears in the page text.

</details>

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

<details>
<summary><b>Where Textract only fails on invoices</b> (all 110 docs)</summary>

**Where Textract only fails (all 110 docs):**
- **Vendor name missing (10 docs):** Textract returns no `VENDOR_NAME` when the name is white text on a colored band or appears only in a footer.
- **Row misalignment on scanned copies (7 docs):** on tilted scans, descriptions shift one row against their numbers. The totals still add up, so a sum check alone won't catch it.
- **Unusual labels (5 docs):** "Reference:" is not recognized as the invoice number.
- **OCR character errors:** for example, "1TB" read as "ITB", "Larson, Dodson and Vance" cut to "Dodson and Vance", and the umlaut dropped from "Möchlichen" on a scan.
- **Scanned vs. clean:** line accuracy is 82.6% on scanned copies vs. 100% on clean ones. Totals are 100% correct on both.
- **Currencies are not a failure source:** Textract identified the currency on all 20 non-USD invoices, and every subtotal, tax and total parsed correctly. Per-currency samples are small (4 docs each), so treat this as a sanity check, not a benchmark.

</details>

### CMS-1500 claims (50 synthetic forms, 1 form layout, 5 print styles; dev = 3 styles / 30 forms, held-out = 2 unseen styles / 20 forms)

| Approach | Split | Field acc. | Line acc. | Fully correct | Cost/claim | p95 latency |
|---|---|---|---|---|---|---|
| Textract Queries only | dev | 74.3% | 0.0% | 0.0% | $0.015 | 6.08 s |
| Textract Queries only | **held-out** | 69.3% | 0.0% | 0.0% | $0.015 | 5.77 s |
| Textract + Haiku 4.5 (prompt cms-v1) | dev | 94.8% | 73.2% | 33.3% | $0.0225 | 8.80 s |
| Textract + Haiku 4.5 (prompt cms-v2) | dev | 94.3% | 95.8% | 50.0% | $0.0227 | 8.87 s |
| Textract + Haiku 4.5 (prompt cms-v2) | **held-out** | 92.1% | 86.9% | 30.0% (6 of 20) | $0.0224 | 8.70 s |
| Agent (cms-agent-v1) | dev | 94.8% | 99.2% | 60.0% | $0.0268 | 11.45 s |
| Agent (cms-agent-v1) | **held-out** | **92.9%** | **90.7%** | **40.0% (8 of 20)** | $0.0274 | 11.48 s |

**Routing, threshold chosen on dev (0.80, the same as invoices), applied once to held-out:**

| Split | Auto-filed | Fully correct among auto-filed | Field acc. among auto-filed | Wrong claims auto-filed | Review queue (of which actually wrong) |
|---|---|---|---|---|---|
| dev | 17 of 30 (56.7%) | 17 of 17 | 100% | 0 | 13 claims (12) |
| **held-out** | **9 of 20 (45%)** | **8 of 9** | **98.4%** | **1** | 11 claims (11) |

On dev, every threshold from 0.50 to 0.95 routed the same way; 0.80 was picked to match invoices. Prompt cms-v2, the agent, its checks and the threshold were committed before the held-out run, and held-out was run once.

Field accuracy covers patient name, date of birth, insured ID, total charge, billing provider name, billing NPI, and the diagnosis code list as one field (all codes, in order, with the decimal point restored). A service line counts as correct only if all 7 of its values match (date, place of service, procedure code, modifiers, diagnosis pointer, charge, units). Cost: AnalyzeDocument with 15 Queries at $0.015/page, plus Haiku at about 5,200 input and 460 output tokens per claim, plus correction calls ($0.006 to $0.010 each) on the claims that fail a check.

**Why Textract alone gets no service line right:** a synchronous Queries call allows 15 questions per page, and each question returns one short answer, so the baseline can ask about service line 1 only and never about place of service or modifiers. The questions were designed on 3 dev forms. Even for the fields it does ask about, the billing NPI is almost never answered (0 of 30 on dev): the form prints a large red "NPI" label in the same box, and one rewording made Textract answer with a diagnosis code at 88-97% confidence instead, so the original wording was kept.

<details>
<summary><b>How the claims Haiku prompt was developed</b> (dev only)</summary>

**How the Haiku prompt was developed (dev only):** Haiku gets the query answers as hints plus the page text grouped into rows, with each word's x position in points and y corrected for tilt. cms-v1 got 73.2% of dev service lines right. 25 of its 47 wrong values were diagnosis pointer letters ("AB", "BCD") filed as modifiers, because the two columns sit next to each other. cms-v2 states the column positions and that pointer letters are never modifiers, which raised dev line accuracy to 95.8%. It did not stop Haiku from repeating a diagnosis code that a query answer had invented for an empty box, or from taking the box 32 facility name as the billing provider, even though the prompt says both plainly. Those were left to the agent's checks rather than tuning the prompt further on 30 forms.

</details>

#### The validation agent for claims

Same design as invoices: checks, then Haiku chooses `submit_corrected_claim` or `escalate_to_human` (max 2 attempts, $0.05 cost cap), corrections may only change the fields named by the failed checks, every value must be printed on the page, and confidence is 0 if a check still fails, otherwise Textract's mean word confidence. There is no image cross-check for claims.

**Checks** (`src/agent/validators_cms1500.py`): required fields; ICD-10, CPT/HCPCS, modifier and place-of-service formats; NPI check digit (Luhn over `80840` + NPI); diagnosis pointers only use filled letters; line charges add up to the total; dates valid and the patient born before every service; no diagnosis code listed twice; every value printed on the page. These are structural checks only and say nothing about whether a code is clinically right.

**Position checks**, added because on dev Haiku's wrong values were usually printed on the page, just in the wrong box, which "is it on the page" cannot see. They use Textract's word positions on the fixed form layout:
- the billing provider name must be printed inside box 33 (not box 32 or 31);
- each service line's place of service, modifiers and pointer must match what is printed in those columns of the same box 24 row;
- the codes printed in box 21 must be exactly the extracted codes.

On dev, all the checks together flag all 15 claims Haiku got wrong and 1 of 15 it got right (a scan where the OCR misread the birth date, so review is correct anyway). On held-out they flag 13 of the 14 wrong claims and none of the 6 correct ones. The position checks did raise false alarms on held-out, all on claims that were wrong for another reason, so no correct claim was sent to review because of them: the shifted and compact print styles moved a billing name to x 404 pt (the box 33 check allows 405), put pointer letters a point below their row (see the near miss below), and once merged two box 21 codes into one OCR word. Their tolerances were set on dev styles only.

**What the correction step did:** it fixed 3 dev claims and 2 held-out claims (missed box 21 codes, pointer letters in the modifier column, wrong place of service). It escalated most others (13 of 16 on dev, 10 of 13 on held-out). Some escalations are right (an NPI split around the printed "NPI" label is not recoverable from the text), but 9 of the 13 dev escalations could have been fixed from the page: the model second-guessed position-based check messages, for example deciding a repeated code was "on the form itself". Escalating costs review time, not accuracy, so this was left as it is for v1.

#### Held-out failure analysis

**The wrong auto-file (`cms_offset_08`).** The held-out "offset" style prints every value 3 to 7 points off its box, the way a misaligned printer does. Here the billing provider name was printed up into the top line of box 33, where the blank form has the phone number's printed brackets, and Textract read the line as `JOHNSON PHYSICIANS' ( LLC )` (true value `JOHNSON PHYSICIANS LLC`). Haiku copied that text faithfully. Every check passed, because the value really is printed on the page and really is in box 33, and the OCR word confidence was 0.987, above the 0.80 threshold. Text-based checks cannot tell an OCR misread from the truth when the misread is the only reading there is. What would catch it: the blind image reading that the invoice agent uses on scans (a second reader that does not see the OCR text), or a name-format rule (stray quotes and brackets in a provider name). Neither is built for claims yet, and adding either now would be a post-hoc change, reported as a new row.

**A near miss (`cms_offset_04`).** This claim went to review only because of a bug. The OCR dropped the comma from the patient name (`SCHROEDER ASHLEY J` for `SCHROEDER, ASHLEY J`), which no check catches. Separately, the code that groups OCR words into rows split two service lines when the pointer letters sat a point lower than the rest of the row, so the column check reported the pointers as missing. On the first correction attempt Haiku followed that false message and blanked two correct pointers; a later check then flagged the blank pointers too, and the claim went to review. Without the bug, this claim would have been a second wrong auto-file. The row-grouping bug is not fixed in the numbers above.

**Where the rest fail (11 claims in review, all with a real error; some claims have more than one):**
- **Pointer letters filed as modifiers (2 claims, 5 lines):** caught by the modifier format and column checks; the correction step escalated both.
- **Charges shifted between columns (2 claims):** offset printing put a line charge's digits in the wrong place (616.00 for 66.00, 24.00 for 247.00). Caught by the line-sum check.
- **Diagnosis codes (4 claims):** codes in box 21's second row missed (2), a code repeated from a query answer for an empty box (1), dots not restored (1). Caught by the box 21, duplicate and ICD-10 format checks.
- **Billing NPI (3 claims):** a wrong digit or the wrong number entirely, where the printed "NPI" label overlaps the digits. Caught by the check digit, but the OCR text does not contain the right number to fix it from.
- **Box 32 name taken as the billing provider (1 claim):** caught by the box 33 position check.
- **Patient name comma dropped by OCR (1 claim):** the near miss above.

**By print style (agent, held-out):** compact 60% fully correct, offset 20%. Scanned-looking forms: 3 of 9 fully correct, vs 5 of 11 clean ones.

## Comparing other models (dev, plus one held-out claims run)

Haiku 4.5 compared with Kimi K3.1 (`us.moonshotai.kimi-k3.1`, US cross-region profile) and Amazon Nova Pro (`amazon.nova-pro-v1:0`, in-region) on the dev sets (2026-12-10): same frozen prompts, same agent and checks (image check included; both models accept images), cached Textract output, so only the model calls are new. No per-model prompt tuning. The Haiku column is the frozen dev result from the tables above. Kimi was then run once on the held-out claims (below); Nova Pro was not run on held-out. Full pipeline (invoices: agent v2, claims: agent):

| | Haiku 4.5 | Kimi K3.1 | Nova Pro |
|---|---|---|---|
| **Invoices, 66 dev** | | | |
| Field / line accuracy | 99.6% / 98.1% | 99.6% / 100% | 98.9% / 97.7% |
| Fully correct | 95.5% | 97.0% | 90.9% |
| Auto-filed | 92.4% (61) | 98.5% (65) | 75.8% (50) |
| Wrong auto-filed | 0 of 61 | 1 of 65 | 2 of 50 |
| Cost per invoice (incl. Textract) | $0.0164 | $0.0371 | $0.0145 |
| Median / p95 latency | 1.9 / 7.4 s | 2.3 / 10.2 s | 3.5 / 9.9 s |
| **Claims, 30 dev** | | | |
| Field / service-line accuracy | 94.8% / 99.2% | 97.6% / 100% | 96.2% / 53.8% |
| Fully correct | 60.0% | 83.3% | 36.7% |
| Auto-filed | 56.7% (17) | 76.7% (23) | 36.7% (11) |
| Wrong auto-filed | 0 of 17 | 0 of 23 | 1 of 11 |
| Cost per claim (incl. Textract) | $0.0268 | $0.0801 | $0.0270 |
| Median / p95 latency | 3.4 / 11.5 s | 13.7 / 31.3 s | 4.5 / 17.2 s |
| Per-document $0.05 cost cap fired | 0 | 6 | 0 |

- **Model-call spend for the comparison:** Kimi $3.74, Nova Pro $0.66 (96 dev documents each). No crashes and no malformed outputs from either model (every call returned a tool answer).
- **Kimi** was the most accurate, mainly on claims (83.3% fully correct vs 60.0%), but cost about 2.3x Haiku per invoice and 3x per claim, and claims took a median 13.7 s because Kimi writes about 2,200 output tokens per claim, mostly hidden reasoning. Its 5 wrong claims were all the billing NPI, and the checks sent all 5 to review. The $0.05 cost cap (set with Haiku prices) stopped corrections on 6 claims; 4 of those were wrong and 2 were correct claims flagged by a check.
- **Nova Pro** cost about the same as Haiku but got only 53.8% of claim service lines right and needed a correction attempt on 25 of 30 claims.
- **Date order:** Kimi (`inv_banded_c04`) and Nova (`inv_banded_c04`, `inv_classic_c04`) auto-filed invoices with day and month swapped. The value-on-page check cannot catch this because the same digits are printed. Haiku read both correctly. This is the one error type that got past the checks for the other models.
- **Haiku was the only model with 0 wrong auto-filed documents** (0 of 78 auto-filed across the 96 dev documents). It stays the default model.
- **Small samples:** 66 invoices and 30 claims, one run each. Kimi runs without temperature 0, so a rerun can differ.
- **Latency** is local wall time per document from separate runs (Haiku's from its original dev runs), so it includes network variation; compare it loosely.
- The Nova run surfaced a bug that Haiku never triggered on dev: when the image reader marked the whole line-item list as unclear (`inv_typewriter_15`), the review flag held schema objects instead of plain data, so saving the eval results failed. Fixed; it did not change any routing decision.

- **Cost is computed from the tokens Bedrock reports, at the price of the exact route called** (`src/config/model_prices.py`, with date and source): uncached input, cache reads, cache writes and output are priced separately. Reasoning tokens are billed as output.
- **Kimi's prompt caching is automatic on Bedrock:** most of its input comes back as cache reads or cache writes rather than normal input, so its cost depends on what was sent shortly before. This project did not enable prompt caching for Haiku or Nova, so their input is all normal input.
- **Kimi does not accept a temperature setting** through Converse, so its calls run without `temperature: 0` and its answers can vary between runs. Haiku and Nova run at temperature 0.

**Held-out claims, Kimi K3.1 (post-hoc, run once):** the 20 held-out claims, same frozen prompt (`cms-v2`), agent (`cms-agent-v1`), threshold (0.80) and cached Textract output as the Haiku held-out run. Run after the dev comparison above, so it is labeled post-hoc; the Haiku column is the original held-out run. Held-out invoices were not run for Kimi: the Haiku held-out invoice row used the first image check (vision-v1), and the current code runs only vision-v2, so the two would not be the same system.

| 20 held-out claims | Haiku 4.5 | Kimi K3.1 (post-hoc) |
|---|---|---|
| Field / service-line accuracy | 92.9% / 90.7% | 95.0% / 98.8% |
| Fully correct | 8 of 20 | 12 of 20 |
| Fully correct, offset print style | 2 of 10 | 6 of 10 |
| Fully correct, compact print style | 6 of 10 | 6 of 10 |
| Auto-filed | 9 | 12 |
| Wrong auto-filed | 1 of 9 | 1 of 12 |
| Sent to review (of which actually correct) | 11 (0) | 8 (1) |
| Per-document $0.05 cost cap fired | 0 | 8 |
| Cost per claim (incl. Textract) | $0.0274 | $0.0824 |
| Median / p95 latency | 3.8 / 11.5 s | 17.5 / 45.8 s |

- Model-call spend: $1.35. No crashes and no malformed outputs.
- Kimi's gain is almost all on the offset print style (6 of 10 fully correct vs 2 of 10); on the compact style both got 6 of 10.
- Both models auto-filed the same wrong claim, `cms_offset_08`, whose billing name Textract merged with the phone number's parentheses (see the claims failure analysis above). The error is in the OCR text, so a stronger model did not avoid it.
- The $0.05 cost cap, set with Haiku prices, fired on all 8 claims Kimi sent to review, so Kimi made no correction attempts: its held-out result is its structuring call plus the checks.
- 20 claims and one run, and Kimi runs without temperature 0: one claim moves a percentage by 5 points, so a gap of 4 fully correct claims is suggestive, not conclusive.

## Limitations

- **Synthetic data only.** Every invoice and claim was generated for this project; no real document has been tested.
- **One CMS-1500 form layout** (the 02/12 form) in 5 print styles. The claims position checks rely on that fixed layout.
- **Small held-out sets:** 44 invoices and 20 claims. One claim moves a claims percentage by 5 points, one invoice by about 2.3.
- **Unknown performance on real documents:** real scans, handwriting, stamps, multi-page documents and other invoice layouts may fail in ways these sets never show.
- **Confidence is effectively binary.** Any failed check sets it to 0; otherwise it is Textract's mean word confidence, which is high on these documents. On claims dev, every threshold from 0.50 to 0.95 routed the same way, so the threshold mostly separates "all checks passed" from "a check failed" and cannot rank how likely a passing document is to be wrong.
- **Open issues listed above:** no image cross-check for claims, the unfixed claims row-grouping bug, and row shifts on strongly tilted invoice scans.
- **Claims row grouping (unfixed):** text lines are grouped into rows by comparing each line with the row's first item, so a value printed slightly lower can start a new row. It caused the held-out `cms_offset_04` false alarm. On the 30 dev claims it moves no service-line value (0 of 101 lines) and explains none of the 13 claims sent to review; the offset print style, where it shows up, is held-out only.
- **One known false alarm on dev claims:** `cms_software_05` was sent to review although its extraction is correct. The value-on-page check reads Textract's raw line order; on this one dev claim the date-of-birth boxes sit at slightly different heights, so Textract returned the month after the day and year and the check flagged a correct date. The failure is in the safe direction (a correct claim goes to review, not a wrong auto-file). The fix would be to run the date checks on the row-grouped text; I did not apply it, to keep the evaluated system frozen. Service-line dates are checked against the same text, though all 30 dev claims passed that check.

## Reproduce the evals

The full evals read cached Textract output, which is not in this repo (only the CI subset in `data/ci/`, 12 dev invoices and 12 dev claims, is committed). **Rerunning them from scratch needs new Textract calls, which cost money:** about $0.01 per invoice and $0.015 per claim, so about $1.10 for the 110 invoices and $0.75 for the 50 claims at current prices, plus a few cents of Haiku calls for any output not cached. Textract's output for the same file can vary between calls, so a fresh run may differ slightly from the tables.

```bash
python -m data_gen.make_invoices                        # 110 invoice PDFs + labels (free, seed 42)
python data_gen/make_cms1500.py                         # 50 claim PDFs + labels (free; needs the blank form, see Data)
python -m scripts.textract_bulk --doc-type invoice      # dry run: lists what would be sent to Textract
python -m scripts.textract_bulk --doc-type invoice --yes    # calls Textract once per uncached document (costs money)
python -m scripts.textract_bulk --doc-type cms1500 --yes

# Score from the caches (Bedrock is called only with --allow-llm-calls, for outputs not cached yet)
python -m src.eval.run_eval --doc-type invoice --approach textract --split heldout
python -m src.eval.run_eval --doc-type invoice --approach haiku --split heldout --allow-llm-calls
python -m src.eval.run_eval --doc-type invoice --approach agent_v2 --split heldout --allow-llm-calls
python -m src.eval.run_eval --doc-type cms1500 --approach agent --split heldout --by template --allow-llm-calls
python -m src.eval.ci_gate                              # the CI gate on data/ci/, free and offline
```

Held-out was run once for each frozen version. Reruns reproduce results; don't tune on them.

Approaches: `textract`, `haiku`, `agent` (invoice v1 / cms-agent-v1), `agent_v2` (invoices). Splits: `dev`, `heldout`, `all`. Per-document results go to `results/<doc_type>/<approach>_<split>.json`. The other models' runs are in `results/models/<model>/<doc_type>/` (see `results/models/README.md`).

## Running on AWS

Everything below is one CDK stack (`infra/idp_stack.py`, Python): CDK generates the CloudFormation template AWS uses to create the resources.

```
s3://<generated bucket>/<customer_id>/<doc_type>/<doc_id>.pdf   (upload)
   -> S3 event (only keys ending in .pdf)
   -> Lambda idp-process-document (Python 3.12, 1 GB, 120 s timeout, 1 async retry, events expire after 1 h)
        Textract (AnalyzeExpense for invoices, AnalyzeDocument with Queries for claims)
          -> raw output saved as <doc_id>.textract.json next to the upload
        Haiku structuring -> checks -> scoped corrections -> blind image check on scans -> route
   -> DynamoDB idp-documents (partition key customer_id, sort key doc_id): status auto_filed | needs_review
      | failed, extracted fields, failed checks, disputed fields with both readings, cost, latency, versions, trace
   -> failures after the retry: SQS dead-letter queue idp-failed-documents (event + error, kept 14 days)

Review app (Streamlit, local, your own AWS credentials)
   -> needs_review documents: page image, disputed fields, failed checks, editable fields, live re-check
   -> approve / reject: one DynamoDB transaction updates the document AND writes an audit entry
      to idp-audit (who, when, AWS identity, before, after, changed fields, note)
```

- **Least privilege:** the Lambda's role can read `.pdf` and read/write `.textract.json` in one bucket, call `AnalyzeExpense` and `AnalyzeDocument`, invoke one Haiku inference profile, get/put/update items in one table, and send messages to one queue. Nothing else, and it cannot read or write the audit table. The statements are in `infra/idp_stack.py`; CloudFormation names the role `IdpStack-FunctionRole...`.
- **Idempotency:** a document is identified by customer, doc id and the S3 ETag (content hash). A repeated event for a finished document is skipped before any paid call, and the DynamoDB write is conditional.
- **Data separation:** the customer id is the first part of every S3 key and the DynamoDB partition key.
- **Bucket:** public access blocked, default encryption (SSE-S3), TLS-only bucket policy. Everything in the stack is tagged `project=idp`. Logs are kept 14 days.

**First end-to-end run (2026-12-03):** a scanned invoice (`inv_classic_15`) uploaded to S3 was processed in 8.6 s (Lambda duration; 148 MB memory used) for $0.0187 (Textract $0.010, Haiku structuring $0.0055, image check $0.0033). It was saved as `needs_review` with the disputed field `vendor_name`: OCR "Dodson and Vance", image "Larson, Dodson and Vance" (correct). The record also had 5 of 6 line descriptions on the wrong rows (the tilted-scan problem; the local run of the same file had 2), so Textract's output for the same file varies between calls. Routing was right here only because the vendor dispute sent the document to review: at the time, the image check compared descriptions in order but not which numbers they were paired with. The row-pairing check (vision-v2) was added after this run; strongly tilted scans remain a blind spot (see Known limit above).

### Failure handling and human review

- **Bounded retries.** Each attempt is counted on the document's record before any paid call. Lambda retries a failed run once; Textract output saved by the first attempt is reused on the retry, so Textract is paid for once. After 2 attempts the document goes to human review without further paid calls, so re-deliveries cannot loop.
- **Failed documents are visible, not lost.** If an attempt crashes, the record is set to `failed` with the error type and message, and the review app lists it. Errors that cannot succeed on a retry (Textract rejecting the file as unsupported, corrupt or too large) stop there. Anything else (throttling, timeouts, bugs) is retried once and then sent to the SQS dead-letter queue with the original event and the error.
- **Human edits are never overwritten.** Every pipeline write to DynamoDB is conditional, so a late retry cannot replace a record a person has approved or rejected.
- **Audit log.** Approve and reject are one DynamoDB transaction: the document update and the audit entry both happen or neither does. The reviewer name is required; the AWS identity is recorded alongside it.
- **Metrics.** The Lambda writes one CloudWatch metric line per document (processed, auto-filed, needs review, failed, cost, latency, Textract reused, attempt cap reached), shown with Lambda errors and dead-letter queue depth on the `idp-pipeline` dashboard (`infra/dashboard.json`, deployed by the stack): totals for both document types, auto-file rate, cost per document and p95 Lambda run time per type, documents per 5 minutes by type and route, and failures. The p95 there is the whole Lambda run; the eval's p95 adds up the timed pipeline steps, so in the cloud dev run the dashboard's number was higher (invoices 12.7 s vs 6.4 s, claims 11.7 s vs 9.9 s); see Latency below for the cause and the fix. CloudWatch keeps metrics by name, so a long time range also counts earlier test documents; the default range is 3 hours.
- **Per-document cost cap.** The agent stops correcting once a document's Bedrock + Textract cost passes $0.05 and sends it to review.

**Cloud tests (2026-12-07):**

| Test | Before the fix | After the fix |
|---|---|---|
| Text file uploaded as `.pdf` | 2 Lambda runs, record stuck at `processing`, event in the dead-letter queue about 90 s later | 1 run, record `failed` with `UnsupportedDocumentException` 11 s after upload, no retry, nothing in the queue |
| Human review of `inv_classic_15` (vendor disputed) | | Reviewer corrected the vendor to "Larson, Dodson and Vance" (matches the label); record `human_approved`; audit entry `approve_with_edits`, changed fields `vendor_name`, before and after stored, same timestamp as the document update |

**First claim in the cloud (2026-12-09):** a dev claim (`cms_bold_05`, one service line) uploaded as `demo-customer/cms1500/day10_claim_check.pdf` was auto-filed 12 s after upload (handler 7.7 s), confidence 0.9884, $0.0215 (Textract Queries $0.015, Haiku $0.0065), no checks failed, versions cms-v2 / cms-agent-v1 / threshold 0.8 from the registry. Scored against its label: fully correct. One simple claim shows the wiring works; it is not a measurement.

**First claim reviewed (2026-12-09):** a second dev claim (`cms_bold_02`) went to `needs_review` 18 s after upload ($0.0294): Haiku took the box 32 facility `ERICKSON CLINIC` as the billing provider, the box 33 position check flagged it, and the correction step escalated. In the review app the reviewer changed the name to `GONZALES TIMOTHY MD` (matches the label; the claim is then fully correct) and approved it. The record became `human_approved`, and the audit entry `approve_with_edits` stores `changed_fields` `[billing_provider_name]`, before and after, the reviewer and the AWS identity, with the same timestamp as the document update. Getting there needed three review-app fixes for claims: lists (diagnosis codes, modifiers) are edited as comma-separated text, the audit view shows changed rows of any table, and the app's re-check now passes Textract's word positions, so position checks run on edited values (before, it said "all checks pass" with the wrong name still in the form).

The first version left failed documents stuck in `processing`, where no reviewer would ever see them; the table shows that run and the fixed one.

### Cloud dev run and latency

**Cloud dev run (2026-12-09):** all 96 dev documents (66 invoices, 30 claims; held-out not uploaded) went through the CDK stack in batches of 5 every 20 s, for $1.88 in total. Invoices: 61 auto-filed, 5 to review, 63 of 66 fully correct, $0.0164 per document. Claims: 18 auto-filed, 12 to review, 19 of 30 fully correct, $0.0265 per document. 0 wrong of 79 auto-filed in this 96-document cloud dev run; every document finished on its first attempt, with no Lambda errors or throttling and an empty dead-letter queue. Each document got a fresh Textract call, so the results differ slightly from the cached local dev run (claims: one more auto-filed, one more fully correct). A repeat upload of an already processed claim was skipped before any paid call.

**Latency (Lambda run time, from the Lambda's REPORT lines).** Measured at no more than 5 runs at once, and excluding the delay between the S3 upload and the Lambda start.

| Run | Documents | Median | p95 |
|---|---|---|---|
| Cloud dev run (2026-12-09) | 66 dev invoices | 4.5 s | 12.8 s |
| Cloud dev run (2026-12-09) | 30 dev claims | 8.6 s | 11.8 s |
| Cloud dev run (2026-12-09) | the 20 scanned dev invoices among the 66 | 8.8 s | 13.6 s |
| Post-hoc, after the fix below (2026-12-10) | the same 20 scanned dev invoices, re-uploaded under new names | 6.7 s | 8.1 s |

5 of the 97 runs in the dev run were cold starts, each adding about 0.6 s of startup; all the slow runs were warm. The invoice p95 came from scanned invoices: clean invoices ran in about 4 s. On scans the Lambda took a median 3.6 s (up to 8.3 s) longer than the pipeline's own timed steps. The logs put all of it just before the image-check call, where the page was rendered and saved as a PNG with `optimize=True` before the timer started. That option only changes the compression: the decoded pixels were identical on all 20 dev scans, with and without it. Locally it took 0.38 s per page against 0.07 s without; on the Lambda (1 GB, roughly half a CPU) it took seconds.

**Fix (post-hoc, after the dev run):** save the PNG without `optimize`, and start the image-check timer before the render so the timed steps cover it. The cached dev results did not change, and in the cloud re-run of the 20 scans routing was identical document for document (15 auto-filed, 5 to review), 17 of 20 were fully correct (as before), and the cost was the same ($0.374). The Lambda took a median 0.3 s longer than the timed steps afterwards. The fix touches only scanned invoices; clean invoices and claims were not re-run, so their numbers above are unchanged, and the invoice-wide p95 after the fix is not measured. Claims still spend about 0.9 s per document outside the timed steps (not investigated).

### Infrastructure as code (CDK)

**Round trip (2026-12-09):** the system was first built by hand (console and CLI) and then moved to CDK: the manual resources were deleted, `cdk deploy` created the stack in 85 s, a dev invoice (`inv_classic_02`) was auto-filed fully correct 11 s after upload ($0.0151, the same result as on the manual stack), `cdk destroy` removed it all, and `cdk deploy` rebuilt it. The first destroy left two log groups behind: CDK's helper functions (bucket notifications, bucket auto-empty) create them on first run, outside the stack. `scripts/cdk_destroy.sh` deletes those after `cdk destroy`.

- **No Docker:** the Lambda code is the prebuilt `build/lambda.zip` (`scripts/build_lambda.sh` downloads Linux wheels), not CDK bundling.
- **Clean removal:** every resource has `RemovalPolicy.DESTROY`, and the bucket empties itself on destroy, so nothing is left running or billing.
- **Deploy permissions:** the developer user can bootstrap CDK and assume CDK's roles, nothing more (`infra/cdk_permissions/`). CloudFormation deploys with a scoped policy (`idp-cfn-exec`: only `idp-*` / `IdpStack-*` resources) instead of CDK's default AdministratorAccess. Bootstrap uses the AWS-managed KMS key, so no customer key is created.
- **Checked in CI:** `cdk synth` runs on every push with no AWS credentials, so broken infrastructure code fails the build.

**Deploy it yourself** (Python venv from Setup below, Node.js for the CDK CLI; no Docker):

```bash
# 1. One time per account: deploy permissions. render.py fills in your account id (read-only call) and writes
#    build/idp-dev-cdk.json (inline policy for your deploy user) and build/idp-cfn-exec.json (create it as the
#    customer-managed policy idp-cfn-exec). Add both in the IAM console as an admin.
python infra/cdk_permissions/render.py

# 2. One time per account and region: CDK bootstrap (staging bucket and CDK roles). CloudFormation gets the
#    scoped idp-cfn-exec policy instead of AdministratorAccess; the AWS-managed key avoids creating a KMS key.
ACC=$(aws sts get-caller-identity --query Account --output text)
cd infra && npx aws-cdk@2.1149.0 bootstrap "aws://$ACC/us-east-1" \
  --cloudformation-execution-policies "arn:aws:iam::$ACC:policy/idp-cfn-exec" \
  --tags project=idp --bootstrap-kms-key-id AWS_MANAGED_KEY && cd ..

# 3. Build the Lambda package: Linux wheels downloaded by pip, zipped with the code (no Docker, no AWS calls)
./scripts/build_lambda.sh                    # -> build/lambda.zip

# 4. Deploy (creates or updates everything). Put the BucketName output in .env as IDP_BUCKET.
cd infra && npx aws-cdk@2.1149.0 deploy --outputs-file ../build/cdk-outputs.json && cd ..

# 5. Use it
aws s3 cp invoice.pdf s3://$IDP_BUCKET/demo-customer/invoice/invoice.pdf   # triggers the pipeline
streamlit run src/ui/app.py                  # local review app (upload, review queue, all documents, audit log)

# 6. Remove everything (all documents, records and audit entries are deleted; CDKToolkit is kept)
./scripts/cdk_destroy.sh
```

## Tests and the CI eval gate

GitHub Actions (`.github/workflows/eval.yml`) runs on every push and pull request: the unit tests, `cdk synth` (see above), and an eval gate (`src/eval/ci_gate.py`) that scores all three approaches on a committed subset of 12 dev invoices and 12 dev CMS-1500 claims (`data/ci/`, 7.2 MB) and fails the build on any quality regression.

- **No AWS in CI.** The subset includes the cached Textract, Haiku, correction and image-check outputs for those 24 documents, so the job has no AWS credentials and costs nothing. If a change needs a model output that is not cached (for example a new prompt version), those documents count as missing and the gate fails, asking for a local rerun.
- **What fails the build:** any metric lower than the committed baseline (`data/ci/baseline.json`), any document that used to be fully correct and no longer is, any missing document, and, regardless of the baseline, any document auto-filed that is not fully correct. Everything is cached, so results are deterministic and no tolerance is needed.
- **Dev documents only.** The invoices cover all 3 dev layouts, scans, every currency, and each agent path (clean auto-file, successful correction, failed correction, image-check dispute, row-pairing false alarm). The claims cover all 3 dev print styles and each claims agent path (clean auto-file, three successful corrections, escalations for the box 32 name, a repeated code, a bad NPI and missed codes, a correct scan flagged by an OCR misread, and two correction attempts). Held-out documents are never part of the gate.
- **No claim PDFs.** The filled claim forms contain the CMS form, which this repo does not redistribute, so the claims subset is the Textract JSON (with the unused polygon geometry removed to save space), labels and cached model outputs. The claims agent reads nothing else, and the subset reproduces the full dev run claim for claim on all three approaches.
- **Checked by breaking things on purpose:** lowering the auto-file threshold from 0.80 to 0.4 failed the gate (2 wrong documents auto-filed), and mapping Textract's vendor address into the vendor name failed it (fully correct 75% -> 0% for Textract only). For claims, turning off the box 33 position check and, separately, the repeated-code check each failed the gate (a wrong claim auto-filed). All runs used a scratch copy of the repo with no AWS credentials.

```bash
python -m src.eval.ci_gate                    # what CI runs
python scripts/make_ci_subset.py              # rebuild data/ci/ from the local caches (no AWS calls)
python -m src.eval.ci_gate --update-baseline  # only after a deliberate, reviewed improvement
```

## Data

All documents are synthetic, generated with reportlab and Faker. This repo contains no real PII or patient data.

**Invoices:** 110 generated PDFs in 5 layouts (`data_gen/make_invoices.py`).

**CMS-1500 claims:** 50 filled forms made by writing invented values onto the official blank form (`data_gen/make_cms1500.py`). The blank form is not in this repo; download it from CMS ([cms1500.pdf](https://www.cms.gov/medicare/cms-forms/cms-forms/downloads/cms1500.pdf)) and save it as `data/templates/cms1500_blank.pdf`. CMS publishes it with a large "SAMPLE" watermark; the generator removes the two watermark text objects and nothing else.
- **All claims are fictional.** Patients, insured IDs, providers, addresses and amounts are invented; any match with a real person, provider or NPI is coincidental.
- Diagnosis (ICD-10) and procedure (CPT/HCPCS) codes are real code values picked at random from short lists, so a claim's codes do not describe a real visit. Billing NPIs are random but pass the NPI check digit, so the validator has something real to check.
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

## License

MIT, see [LICENSE](LICENSE). The blank CMS-1500 form is not included (see Data).
