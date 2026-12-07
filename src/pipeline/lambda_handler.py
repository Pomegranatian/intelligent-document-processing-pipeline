"""AWS Lambda entry point: S3 upload -> Textract -> Haiku -> validation agent -> DynamoDB.

Upload layout (the S3 key decides customer and document type):
    s3://<bucket>/<customer_id>/<doc_type>/<doc_id>.pdf        e.g. demo-customer/invoice/inv-001.pdf
The handler also writes the raw Textract output next to it as <doc_id>.textract.json; the S3
trigger only fires for keys ending in .pdf, so that write cannot re-trigger the function.

Idempotency: S3 can deliver the same event more than once, and Lambda retries failed async
invocations. A document is identified by (customer_id, doc_id) plus the object's ETag (a hash of
its content). If DynamoDB already holds a finished record with the same ETag, the event is
skipped before any paid call; the final write is conditional, so two concurrent deliveries
cannot both write.
"""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal

os.environ.setdefault("IDP_DATA_DIR", "/tmp/idp")  # must be set before src.config.settings is imported

import boto3  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

from src.agent.loop import AGENT_VERSION, AUTO_FILE_THRESHOLD_V2, process_invoice  # noqa: E402
from src.config.settings import AWS_REGION, BEDROCK_MODEL_ID, DATA_DIR, IDP_TABLE  # noqa: E402
from src.extract.bedrock_structure import PROMPT_VERSION  # noqa: E402
from src.extract.textract_client import analyze_expense_cached  # noqa: E402

SUPPORTED_DOC_TYPES = {"invoice"}
FINAL_STATUSES = {"auto_filed", "needs_review"}

log = logging.getLogger()
log.setLevel(logging.INFO)

_S3 = None
_TABLE = None


def _s3():
    global _S3
    if _S3 is None:
        _S3 = boto3.client("s3", region_name=AWS_REGION)
    return _S3


def _table():
    global _TABLE
    if _TABLE is None:
        _TABLE = boto3.resource("dynamodb", region_name=AWS_REGION).Table(IDP_TABLE)
    return _TABLE


def parse_key(key: str) -> tuple[str, str, str]:
    """'<customer_id>/<doc_type>/<doc_id>.pdf' -> (customer_id, doc_type, doc_id)."""
    parts = key.split("/")
    if len(parts) != 3 or not parts[2].lower().endswith(".pdf") or not all(parts):
        raise ValueError(f"unexpected key {key!r}; expected <customer_id>/<doc_type>/<doc_id>.pdf")
    return parts[0], parts[1], parts[2][:-4]


def _to_dynamo(obj):
    """DynamoDB needs Decimal instead of float."""
    return json.loads(json.dumps(obj, default=str), parse_float=Decimal)


def _log(event: str, **fields) -> None:
    log.info(json.dumps({"event": event, **fields}, default=str))


def process_object(bucket: str, key: str, etag: str, *, s3_client=None, table=None) -> dict:
    s3_client = s3_client or _s3()
    table = table or _table()
    customer_id, doc_type, doc_id = parse_key(key)
    if doc_type not in SUPPORTED_DOC_TYPES:
        _log("skipped_unsupported_type", key=key, doc_type=doc_type)
        return {"key": key, "status": "skipped_unsupported_type"}

    existing = table.get_item(Key={"customer_id": customer_id, "doc_id": doc_id}).get("Item")
    if existing and existing.get("etag") == etag and existing.get("status") in FINAL_STATUSES:
        _log("duplicate_skipped", key=key, etag=etag)
        return {"key": key, "status": "duplicate_skipped"}

    # Local file name includes customer and content hash so the per-container cache can never mix
    # up two customers' documents or two versions of the same document.
    local_id = f"{customer_id}__{doc_id}__{etag[:12] or 'noetag'}"
    local = DATA_DIR / "raw" / doc_type / f"{local_id}.pdf"
    local.parent.mkdir(parents=True, exist_ok=True)
    s3_client.download_file(bucket, key, str(local))

    start = time.perf_counter()
    textract = analyze_expense_cached(local, doc_type, allow_call=True)
    s3_client.put_object(
        Bucket=bucket, Key=f"{customer_id}/{doc_type}/{doc_id}.textract.json",
        Body=json.dumps(textract, default=str).encode(), ContentType="application/json",
    )
    result = process_invoice(local_id, textract, allow_call=True, version="v2")
    status = "auto_filed" if result.route == "auto_file" else "needs_review"

    item = {
        "customer_id": customer_id,
        "doc_id": doc_id,
        "doc_type": doc_type,
        "etag": etag,
        "s3_key": key,
        "status": status,
        "confidence": result.confidence,
        "extracted": result.invoice.model_dump(),
        "failed_checks": result.failures,
        "review_fields": result.review_fields,
        "escalated": result.escalated,
        "correction_attempts": result.attempts,
        "cost_usd": result.cost_usd,
        "pipeline_latency_s": result.latency_s,
        "handler_latency_s": round(time.perf_counter() - start, 3),
        "versions": {"prompt": PROMPT_VERSION, "agent": AGENT_VERSION, "model": BEDROCK_MODEL_ID,
                     "auto_file_threshold": AUTO_FILE_THRESHOLD_V2},
        "trace": result.trace,
        "processed_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        table.put_item(
            Item=_to_dynamo(item),
            ConditionExpression="attribute_not_exists(doc_id) OR etag <> :e OR NOT #s IN (:a, :r)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":e": etag, ":a": "auto_filed", ":r": "needs_review"},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            _log("duplicate_lost_race", key=key, etag=etag)
            return {"key": key, "status": "duplicate_skipped"}
        raise
    _log("processed", key=key, customer_id=customer_id, doc_id=doc_id, status=status,
         confidence=result.confidence, cost_usd=result.cost_usd, latency_s=item["handler_latency_s"],
         failed_checks=[f["check"] for f in result.failures],
         review_fields=[f["field"] for f in result.review_fields])
    return {"key": key, "status": status, "confidence": result.confidence}


def handler(event, context):
    results = []
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
        etag = record["s3"]["object"].get("eTag", "")
        results.append(process_object(bucket, key, etag))
    return {"results": results}
