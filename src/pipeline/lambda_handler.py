"""AWS Lambda entry point: S3 upload -> Textract -> Haiku -> validation agent -> DynamoDB.

Upload layout (the S3 key decides customer and document type):
    s3://<bucket>/<customer_id>/<doc_type>/<doc_id>.pdf        e.g. demo-customer/invoice/inv-001.pdf
The handler also writes the raw Textract output next to it as <doc_id>.textract.json; the S3
trigger only fires for keys ending in .pdf, so that write cannot re-trigger the function.

Idempotency: S3 can deliver the same event more than once, and Lambda retries failed async
invocations. A document is identified by (customer_id, doc_id) plus the object's ETag (a hash of
its content). If DynamoDB already holds a finished record with the same ETag (including one a
human has already reviewed), the event is skipped before any paid call; the final write is
conditional, so two concurrent deliveries cannot both write and a retry can never overwrite a
human's edit.

Retries are cheap and bounded:
- Textract's output is saved to S3 with the ETag before the LLM steps run. A retry of the same
  content reuses it instead of paying for Textract again.
- Each attempt is counted on the DynamoDB record. After MAX_ATTEMPTS the document goes to human
  review without any further paid call (so S3 re-deliveries or manual re-drives cannot loop).
- If an attempt crashes, the record is marked status=failed with the error, so the review app can
  show it. Errors that can never succeed on a retry (Textract rejecting the file as unsupported,
  corrupt or too large) stop there. Any other error is re-raised: Lambda retries once, then sends
  the event and the error to the SQS dead-letter queue (on-failure destination).

Metrics: one CloudWatch Embedded Metric Format (EMF) line per document. CloudWatch turns these
log lines into metrics (namespace IDP) without any extra API call or permission.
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

from src.config import doc_types  # noqa: E402
from src.config.settings import AWS_REGION, BEDROCK_MODEL_ID, DATA_DIR, IDP_TABLE  # noqa: E402
from src.extract.textract_client import analyze_cached  # noqa: E402

SUPPORTED_DOC_TYPES = set(doc_types.DOC_TYPE_NAMES)  # the S3 key's <doc_type> segment picks the config
FINAL_STATUSES = {"auto_filed", "needs_review", "human_approved", "rejected"}
MAX_ATTEMPTS = 2
# Textract errors where retrying the same bytes cannot help: the file itself is the problem.
PERMANENT_ERRORS = {"UnsupportedDocumentException", "BadDocumentException", "DocumentTooLargeException"}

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

    key_attrs = {"customer_id": customer_id, "doc_id": doc_id}
    existing = table.get_item(Key=key_attrs).get("Item")
    permanently_failed = bool(existing) and existing.get("status") == "failed" and \
        bool(existing.get("error", {}).get("permanent"))
    if existing and existing.get("etag") == etag and (existing.get("status") in FINAL_STATUSES
                                                       or permanently_failed):
        _log("duplicate_skipped", key=key, etag=etag)
        return {"key": key, "status": "duplicate_skipped"}

    same_content = bool(existing) and existing.get("etag") == etag
    attempt = (int(existing.get("attempts", 0)) if same_content else 0) + 1
    now = datetime.now(timezone.utc).isoformat()
    if attempt > MAX_ATTEMPTS:
        table.update_item(
            Key=key_attrs,
            UpdateExpression="SET #s = :s, attempts = :a, failed_checks = :f, updated_at = :t",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":s": "needs_review", ":a": attempt, ":t": now, ":f": [{
                "check": "processing_failed", "field": "document",
                "message": f"automatic processing failed {MAX_ATTEMPTS} times; needs manual entry"}]},
        )
        _log("attempt_cap_reached", key=key, attempts=attempt)
        _emit_metrics(doc_type, needs_review=1, attempt_cap=1)
        return {"key": key, "status": "needs_review"}
    table.update_item(  # mark in progress and count the attempt before any paid call
        Key=key_attrs,
        UpdateExpression="SET #s = :s, etag = :e, s3_key = :k, doc_type = :d, attempts = :a, updated_at = :t",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "processing", ":e": etag, ":k": key, ":d": doc_type,
                                   ":a": attempt, ":t": now},
    )

    try:
        return _run_attempt(bucket, key, etag, customer_id, doc_type, doc_id, attempt, s3_client, table)
    except Exception as e:
        code = e.response["Error"]["Code"] if isinstance(e, ClientError) else type(e).__name__
        permanent = code in PERMANENT_ERRORS
        _record_failure(table, key_attrs, code, str(e), permanent, attempt)
        _log("failed", key=key, error_type=code, error=str(e)[:500], permanent=permanent, attempt=attempt)
        _emit_metrics(doc_type, failed=1)
        if permanent:
            return {"key": key, "status": "failed", "error_type": code}
        raise


def _record_failure(table, key_attrs: dict, code: str, message: str, permanent: bool, attempt: int) -> None:
    """Mark the in-progress record as failed so it is visible; never touch a finished record."""
    try:
        table.update_item(
            Key=key_attrs,
            UpdateExpression="SET #s = :s, #e = :err, updated_at = :t",
            ConditionExpression="#s = :p",
            ExpressionAttributeNames={"#s": "status", "#e": "error"},
            ExpressionAttributeValues={
                ":s": "failed", ":p": "processing", ":t": datetime.now(timezone.utc).isoformat(),
                ":err": {"type": code, "message": message[:1000], "permanent": permanent,
                         "attempt": attempt}},
        )
    except ClientError as e:  # do not hide the original error behind a bookkeeping error
        _log("record_failure_failed", error=e.response["Error"]["Code"])


def _run_attempt(bucket, key, etag, customer_id, doc_type, doc_id, attempt, s3_client, table) -> dict:
    """One processing attempt: Textract (or its saved output) -> Haiku -> agent -> DynamoDB."""
    # Local file name includes customer and content hash so the per-container cache can never mix
    # up two customers' documents or two versions of the same document.
    local_id = f"{customer_id}__{doc_id}__{etag[:12] or 'noetag'}"
    local = DATA_DIR / "raw" / doc_type / f"{local_id}.pdf"
    local.parent.mkdir(parents=True, exist_ok=True)
    s3_client.download_file(bucket, key, str(local))

    start = time.perf_counter()
    textract_key = f"{customer_id}/{doc_type}/{doc_id}.textract.json"
    dt = doc_types.get(doc_type)
    textract = _load_saved_textract(s3_client, bucket, textract_key, etag, dt.textract_queries_version)
    textract_reused = textract is not None
    if textract_reused:
        textract.setdefault("_idp_meta", {})["source_file"] = str(local)
        cached = DATA_DIR / "textract_cache" / doc_type / f"{local_id}.json"  # so the pipeline reads it
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_text(json.dumps(textract, default=str))
        _log("textract_reused", key=key, etag=etag)
    else:
        textract = analyze_cached(local, doc_type, allow_call=True)
        textract["_idp_meta"]["etag"] = etag
        s3_client.put_object(Bucket=bucket, Key=textract_key, ContentType="application/json",
                             Body=json.dumps(textract, default=str).encode())
    result = dt.agent(local_id, textract, allow_call=True, version="v2")
    status = "auto_filed" if result.route == "auto_file" else "needs_review"

    item = {
        "customer_id": customer_id,
        "doc_id": doc_id,
        "doc_type": doc_type,
        "etag": etag,
        "s3_key": key,
        "status": status,
        "confidence": result.confidence,
        "extracted": result.document.model_dump(),
        "failed_checks": result.failures,
        "review_fields": result.review_fields,
        "escalated": result.escalated,
        "correction_attempts": result.attempts,
        "attempts": attempt,
        "textract_reused": textract_reused,
        "cost_usd": result.cost_usd,
        "pipeline_latency_s": result.latency_s,
        "handler_latency_s": round(time.perf_counter() - start, 3),
        "versions": {"prompt": dt.prompt_version, "agent": dt.agent_version, "model": BEDROCK_MODEL_ID,
                     "auto_file_threshold": dt.auto_file_threshold},
        "trace": result.trace,
        "processed_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        table.put_item(  # never overwrite a finished or human-reviewed record of the same content
            Item=_to_dynamo(item),
            ConditionExpression="attribute_not_exists(doc_id) OR etag <> :e OR NOT #s IN (:a, :r, :h, :x)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":e": etag, ":a": "auto_filed", ":r": "needs_review",
                                       ":h": "human_approved", ":x": "rejected"},
        )
    except ClientError as e:
        if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
            _log("duplicate_lost_race", key=key, etag=etag)
            return {"key": key, "status": "duplicate_skipped"}
        raise
    _log("processed", key=key, customer_id=customer_id, doc_id=doc_id, status=status,
         confidence=result.confidence, cost_usd=result.cost_usd, latency_s=item["handler_latency_s"],
         failed_checks=[f["check"] for f in result.failures],
         review_fields=[f["field"] for f in result.review_fields], attempt=attempt,
         textract_reused=textract_reused)
    _emit_metrics(doc_type, processed=1, auto_filed=int(status == "auto_filed"),
                  needs_review=int(status == "needs_review"), cost_usd=result.cost_usd,
                  latency_s=item["handler_latency_s"], textract_reused=int(textract_reused))
    return {"key": key, "status": status, "confidence": result.confidence}


def _load_saved_textract(s3_client, bucket: str, key: str, etag: str,
                         queries_version: str | None = None) -> dict | None:
    """Textract output saved by an earlier attempt for the same content, if any."""
    try:
        body = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
    except ClientError as e:  # missing object shows up as AccessDenied without s3:ListBucket
        if e.response["Error"]["Code"] in ("NoSuchKey", "AccessDenied", "404", "403"):
            return None
        raise
    data = json.loads(body)
    meta = data.get("_idp_meta", {})
    if meta.get("etag") != etag or meta.get("queries_version") != queries_version:
        return None  # other content, or made with other Textract Queries: pay for a fresh call
    return data


def _emit_metrics(doc_type: str, processed: int = 0, auto_filed: int = 0, needs_review: int = 0,
                  cost_usd: float = 0.0, latency_s: float | None = None, textract_reused: int = 0,
                  attempt_cap: int = 0, failed: int = 0) -> None:
    """One CloudWatch Embedded Metric Format line: CloudWatch extracts metrics from the log."""
    names = [("DocumentsProcessed", "Count"), ("AutoFiled", "Count"), ("NeedsReview", "Count"),
             ("CostUSD", "None"), ("TextractReused", "Count"), ("AttemptCapReached", "Count"),
             ("Failed", "Count")]
    values = {"DocumentsProcessed": processed, "AutoFiled": auto_filed, "NeedsReview": needs_review,
              "CostUSD": cost_usd, "TextractReused": textract_reused, "AttemptCapReached": attempt_cap, "Failed": failed}
    if latency_s is not None:
        names.append(("LatencySeconds", "Seconds"))
        values["LatencySeconds"] = latency_s
    print(json.dumps({
        "_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
            "Namespace": "IDP", "Dimensions": [["DocType"]],
            "Metrics": [{"Name": n, "Unit": u} for n, u in names]}]},
        "DocType": doc_type, **values,
    }))


def handler(event, context):
    results = []
    for record in event.get("Records", []):
        bucket = record["s3"]["bucket"]["name"]
        key = urllib.parse.unquote_plus(record["s3"]["object"]["key"])
        etag = record["s3"]["object"].get("eTag", "")
        results.append(process_object(bucket, key, etag))
    return {"results": results}
