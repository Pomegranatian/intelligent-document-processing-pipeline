"""Handler wiring tests with fake S3 / DynamoDB / pipeline. No AWS calls."""
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_PDF = ROOT / "data" / "ci" / "raw" / "invoice" / "inv_banded_02.pdf"  # committed, so CI runs these


class FakeS3:
    def __init__(self, src: Path):
        self.src, self.puts, self.objects = src, [], {}

    def download_file(self, bucket, key, dest):
        shutil.copy(self.src, dest)

    def put_object(self, **kw):
        self.puts.append(kw["Key"])
        self.objects[kw["Key"]] = kw["Body"]

    def get_object(self, Bucket, Key):
        from botocore.exceptions import ClientError
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "GetObject")
        import io
        return {"Body": io.BytesIO(self.objects[Key])}


class FakeTable:
    def __init__(self):
        self.items = {}

    def get_item(self, Key):
        item = self.items.get((Key["customer_id"], Key["doc_id"]))
        return {"Item": item} if item else {}

    def put_item(self, Item, **kw):
        self.items[(Item["customer_id"], Item["doc_id"])] = Item

    def update_item(self, Key, ExpressionAttributeValues, ConditionExpression=None, **kw):
        item = self.items.setdefault((Key["customer_id"], Key["doc_id"]), dict(Key))
        v = ExpressionAttributeValues
        if ConditionExpression == "#s = :p" and item.get("status") != v[":p"]:
            from botocore.exceptions import ClientError
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        item["status"] = v[":s"]
        for attr, name in ((":a", "attempts"), (":e", "etag"), (":err", "error")):
            if attr in v:
                item[name] = v[attr]


def use_agent(fn):
    """Swap the invoice agent in the registry (the fixture restores the original afterwards)."""
    from src.config import doc_types
    doc_types._LOADED["invoice"] = replace(doc_types.get("invoice"), agent=fn)


def _current_agent():
    from src.config import doc_types
    return doc_types.get("invoice").agent


@pytest.fixture
def handler(monkeypatch, tmp_path):
    monkeypatch.setenv("IDP_DATA_DIR", str(tmp_path))
    from src.pipeline import lambda_handler as h

    calls = {"textract": 0}

    def fake_textract(path, doc_type, allow_call):
        calls["textract"] += 1
        return {"_idp_meta": {"est_cost_usd": 0.01, "latency_s": 1.0}, "ExpenseDocuments": []}

    def fake_agent(doc_id, tx, allow_call, version):
        from src.schema.invoice import Invoice
        return SimpleNamespace(route="auto_file", confidence=0.99, document=Invoice(total=10.5),
                               failures=[], review_fields=[], escalated=False, attempts=0,
                               cost_usd=0.015, latency_s=4.2, trace=[{"step": "x"}])

    monkeypatch.setattr(h, "analyze_cached", fake_textract)
    from src.config import doc_types
    monkeypatch.setitem(doc_types._LOADED, "invoice", replace(doc_types.get("invoice"), agent=fake_agent))
    return h, calls


def test_parse_key():
    from src.pipeline.lambda_handler import parse_key
    assert parse_key("acme/invoice/inv-001.pdf") == ("acme", "invoice", "inv-001")
    for bad in ["inv.pdf", "acme/invoice/inv-001.textract.json", "acme//x.pdf", "a/b/c/d.pdf"]:
        with pytest.raises(ValueError):
            parse_key(bad)


def test_process_writes_record_and_skips_duplicates(handler):
    h, calls = handler
    s3, table = FakeS3(SAMPLE_PDF), FakeTable()
    out = h.process_object("bkt", "acme/invoice/inv-001.pdf", "etag1", s3_client=s3, table=table)
    assert out["status"] == "auto_filed"
    item = table.items[("acme", "inv-001")]
    assert item["etag"] == "etag1" and item["extracted"]["total"] == h.Decimal("10.5")
    assert s3.puts == ["acme/invoice/inv-001.textract.json"]
    # Same object delivered again: skipped before any paid call
    again = h.process_object("bkt", "acme/invoice/inv-001.pdf", "etag1", s3_client=s3, table=table)
    assert again["status"] == "duplicate_skipped" and calls["textract"] == 1
    # New content under the same key (different ETag) is processed again
    h.process_object("bkt", "acme/invoice/inv-001.pdf", "etag2", s3_client=s3, table=table)
    assert calls["textract"] == 2


def test_unsupported_type_is_skipped(handler):
    h, calls = handler
    out = h.process_object("bkt", "acme/w2/form.pdf", "e", s3_client=FakeS3(Path("x")), table=FakeTable())
    assert out["status"] == "skipped_unsupported_type" and calls["textract"] == 0


def test_retry_reuses_saved_textract_and_attempts_are_capped(handler):
    h, calls = handler
    s3, table = FakeS3(SAMPLE_PDF), FakeTable()
    boom = {"n": 0}
    real_agent = _current_agent()

    def crashing_agent(*a, **k):
        boom["n"] += 1
        raise RuntimeError("Bedrock throttled")

    use_agent(crashing_agent)
    with pytest.raises(RuntimeError):
        h.process_object("bkt", "acme/invoice/inv-9.pdf", "e9", s3_client=s3, table=table)
    assert calls["textract"] == 1 and table.items[("acme", "inv-9")]["status"] == "failed"
    # Lambda's retry: Textract output is reused from S3, not paid for again
    use_agent(real_agent)
    out = h.process_object("bkt", "acme/invoice/inv-9.pdf", "e9", s3_client=s3, table=table)
    assert out["status"] == "auto_filed" and calls["textract"] == 1
    assert table.items[("acme", "inv-9")]["textract_reused"] is True
    # A document that keeps failing stops after MAX_ATTEMPTS and goes to review without paid calls
    use_agent(crashing_agent)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            h.process_object("bkt", "acme/invoice/inv-10.pdf", "e10", s3_client=s3, table=table)
    out = h.process_object("bkt", "acme/invoice/inv-10.pdf", "e10", s3_client=s3, table=table)
    assert out["status"] == "needs_review" and boom["n"] == 3


def _textract_error(code):
    from botocore.exceptions import ClientError
    return ClientError({"Error": {"Code": code, "Message": "Request has unsupported document format"}},
                       "AnalyzeExpense")


def test_permanent_textract_error_is_recorded_and_not_retried(handler):
    h, calls = handler
    s3, table = FakeS3(SAMPLE_PDF), FakeTable()

    def rejecting_textract(*a, **k):
        calls["textract"] += 1
        raise _textract_error("UnsupportedDocumentException")

    h.analyze_cached = rejecting_textract
    out = h.process_object("bkt", "acme/invoice/junk.pdf", "ej", s3_client=s3, table=table)
    assert out == {"key": "acme/invoice/junk.pdf", "status": "failed",
                   "error_type": "UnsupportedDocumentException"}  # returned, not raised: no Lambda retry
    item = table.items[("acme", "junk")]
    assert item["status"] == "failed" and item["error"]["permanent"] is True
    assert "unsupported document format" in item["error"]["message"]
    # The same bytes delivered again are skipped without calling Textract
    again = h.process_object("bkt", "acme/invoice/junk.pdf", "ej", s3_client=s3, table=table)
    assert again["status"] == "duplicate_skipped" and calls["textract"] == 1
    # A fixed file uploaded under the same name (new ETag) is processed normally
    h.analyze_cached = lambda *a, **k: {"_idp_meta": {}, "ExpenseDocuments": []}
    fixed = h.process_object("bkt", "acme/invoice/junk.pdf", "ej2", s3_client=s3, table=table)
    assert fixed["status"] == "auto_filed"


def test_transient_error_is_recorded_then_reraised(handler):
    h, calls = handler
    s3, table = FakeS3(SAMPLE_PDF), FakeTable()

    def throttled(*a, **k):
        raise _textract_error("ProvisionedThroughputExceededException")

    h.analyze_cached = throttled
    with pytest.raises(Exception):  # re-raised so Lambda retries and then uses the dead-letter queue
        h.process_object("bkt", "acme/invoice/t1.pdf", "et", s3_client=s3, table=table)
    item = table.items[("acme", "t1")]
    assert item["status"] == "failed" and item["error"]["permanent"] is False
    assert item["error"]["type"] == "ProvisionedThroughputExceededException"
    # Not a duplicate: the retry runs again (and is still counted toward the attempt cap)
    with pytest.raises(Exception):
        h.process_object("bkt", "acme/invoice/t1.pdf", "et", s3_client=s3, table=table)
    assert table.items[("acme", "t1")]["attempts"] == 2


def test_failure_never_overwrites_a_finished_record():
    from src.pipeline.lambda_handler import _record_failure
    table = FakeTable()
    table.items[("acme", "d")] = {"customer_id": "acme", "doc_id": "d", "status": "human_approved"}
    _record_failure(table, {"customer_id": "acme", "doc_id": "d"}, "X", "boom", False, 1)
    assert table.items[("acme", "d")]["status"] == "human_approved"


def test_claim_reuses_textract_only_for_the_frozen_queries(handler, monkeypatch):
    """cms1500 keys are processed; a saved Textract output is reused only if made with the current queries."""
    import json

    from src.config import doc_types
    from src.schema.cms1500 import Cms1500Claim

    h, calls = handler
    dt = doc_types.get("cms1500")

    def fake_claim_agent(doc_id, tx, allow_call, version):
        return SimpleNamespace(route="review", confidence=0.0, document=Cms1500Claim(), failures=[],
                               review_fields=[], escalated=False, attempts=0, cost_usd=0.02,
                               latency_s=5.0, trace=[])

    monkeypatch.setitem(doc_types._LOADED, "cms1500", replace(dt, agent=fake_claim_agent))
    s3, table = FakeS3(SAMPLE_PDF), FakeTable()
    saved = "acme/cms1500/claim-1.textract.json"
    s3.objects[saved] = json.dumps({"_idp_meta": {"etag": "c1", "queries_version": "q-old"}}).encode()
    out = h.process_object("bkt", "acme/cms1500/claim-1.pdf", "c1", s3_client=s3, table=table)
    assert out["status"] == "needs_review" and calls["textract"] == 1  # old queries: paid for a fresh call
    assert table.items[("acme", "claim-1")]["textract_reused"] is False

    s3.objects[saved] = json.dumps({"_idp_meta": {"etag": "c2", "queries_version": dt.textract_queries_version}}).encode()
    h.process_object("bkt", "acme/cms1500/claim-1.pdf", "c2", s3_client=s3, table=table)
    assert calls["textract"] == 1 and table.items[("acme", "claim-1")]["textract_reused"] is True
