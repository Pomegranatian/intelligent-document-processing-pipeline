"""Handler wiring tests with fake S3 / DynamoDB / pipeline. No AWS calls."""
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


class FakeS3:
    def __init__(self, src: Path):
        self.src, self.puts = src, []

    def download_file(self, bucket, key, dest):
        shutil.copy(self.src, dest)

    def put_object(self, **kw):
        self.puts.append(kw["Key"])


class FakeTable:
    def __init__(self):
        self.items = {}

    def get_item(self, Key):
        item = self.items.get((Key["customer_id"], Key["doc_id"]))
        return {"Item": item} if item else {}

    def put_item(self, Item, **kw):
        self.items[(Item["customer_id"], Item["doc_id"])] = Item


@pytest.fixture
def handler(monkeypatch, tmp_path):
    monkeypatch.setenv("IDP_DATA_DIR", str(tmp_path))
    from src.pipeline import lambda_handler as h

    calls = {"textract": 0}

    def fake_textract(path, doc_type, allow_call):
        calls["textract"] += 1
        return {"_idp_meta": {"est_cost_usd": 0.01, "latency_s": 1.0}}

    def fake_agent(doc_id, tx, allow_call, version):
        from src.schema.invoice import Invoice
        return SimpleNamespace(route="auto_file", confidence=0.99, invoice=Invoice(total=10.5),
                               failures=[], review_fields=[], escalated=False, attempts=0,
                               cost_usd=0.015, latency_s=4.2, trace=[{"step": "x"}])

    monkeypatch.setattr(h, "analyze_expense_cached", fake_textract)
    monkeypatch.setattr(h, "process_invoice", fake_agent)
    return h, calls


def test_parse_key():
    from src.pipeline.lambda_handler import parse_key
    assert parse_key("acme/invoice/inv-001.pdf") == ("acme", "invoice", "inv-001")
    for bad in ["inv.pdf", "acme/invoice/inv-001.textract.json", "acme//x.pdf", "a/b/c/d.pdf"]:
        with pytest.raises(ValueError):
            parse_key(bad)


def test_process_writes_record_and_skips_duplicates(handler):
    h, calls = handler
    s3, table = FakeS3(ROOT / "data" / "raw" / "invoice" / "sample_0001.pdf"), FakeTable()
    if not s3.src.exists():
        pytest.skip("sample pdf not present")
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
