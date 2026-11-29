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

Numbers: TBD (measured on a held-out split that is never used for tuning).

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
