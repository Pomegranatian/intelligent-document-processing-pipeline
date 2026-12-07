"""Textract wrapper with a disk cache.

Textract is the only real cost in this project, so every call goes through
`analyze_expense_cached`: it returns the saved JSON if this document was
already processed and only calls AWS on a cache miss.

Usage (one document):
    python -m src.extract.textract_client data/raw/invoice/sample_0001.pdf
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import boto3

from src.config.settings import AWS_REGION, CACHE_DIR

from botocore.config import Config

# List price per page (first 1M pages), checked 2026-11-29 on https://aws.amazon.com/textract/pricing/.
# Used only for per-document cost logging. Free tier (new accounts, first 3 months): 100 pages/month.
ANALYZE_EXPENSE_USD_PER_PAGE = 0.01

_CLIENT = None


def _client():
    """One shared Textract client. 'adaptive' retries back off automatically on ThrottlingException."""
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = boto3.client(
            "textract", region_name=AWS_REGION, config=Config(retries={"mode": "adaptive", "max_attempts": 8})
        )
    return _CLIENT


def _cache_path(doc_type: str, doc_id: str) -> Path:
    return CACHE_DIR / doc_type / f"{doc_id}.json"


def load_cached(doc_type: str, doc_id: str) -> dict | None:
    path = _cache_path(doc_type, doc_id)
    if path.exists():
        return json.loads(path.read_text())
    return None


def analyze_cached(file_path: Path, doc_type: str, *, allow_call: bool = False) -> dict:
    """Textract output for one file, using the Textract method configured for its document type."""
    from src.config.doc_types import get

    method = get(doc_type).textract_method
    if method == "analyze_expense":
        return analyze_expense_cached(file_path, doc_type, allow_call=allow_call)
    raise NotImplementedError(f"Textract method {method!r} for {doc_type} is not built yet")


def analyze_expense_cached(file_path: Path, doc_type: str = "invoice", *, allow_call: bool = False) -> dict:
    """Return the AnalyzeExpense response for one file, using the cache when possible.

    `allow_call` must be True to hit AWS; this stops eval code from spending money by accident.
    """
    doc_id = file_path.stem
    cached = load_cached(doc_type, doc_id)
    if cached is not None:
        print(f"[cache hit] {doc_type}/{doc_id}")
        return cached
    if not allow_call:
        raise RuntimeError(f"No cached Textract output for {doc_type}/{doc_id} and allow_call=False")

    client = _client()
    start = time.perf_counter()
    # Synchronous call with raw bytes: single-page PDF/PNG/JPEG up to 5 MB, no S3 needed.
    response = client.analyze_expense(Document={"Bytes": file_path.read_bytes()})
    latency_s = time.perf_counter() - start

    pages = response.get("DocumentMetadata", {}).get("Pages", 1)
    response["_idp_meta"] = {
        "doc_id": doc_id,
        "source_file": str(file_path),
        "latency_s": round(latency_s, 3),
        "pages": pages,
        "est_cost_usd": round(pages * ANALYZE_EXPENSE_USD_PER_PAGE, 4),
    }
    path = _cache_path(doc_type, doc_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(response, indent=2, default=str))
    print(f"[textract] {doc_type}/{doc_id}: {pages} page(s), {latency_s:.2f}s, saved to {path}")
    return response


def summarize(response: dict) -> None:
    """Print the parts of an AnalyzeExpense response we care about."""
    for doc in response.get("ExpenseDocuments", []):
        print("\nSummaryFields:")
        for f in doc.get("SummaryFields", []):
            ftype = f.get("Type", {}).get("Text")
            label = f.get("LabelDetection", {}).get("Text")
            value = f.get("ValueDetection", {}).get("Text")
            conf = f.get("ValueDetection", {}).get("Confidence", 0)
            print(f"  {ftype:<20} label={label!r:<25} value={value!r} ({conf:.1f}%)")
        for g, group in enumerate(doc.get("LineItemGroups", [])):
            print(f"\nLineItemGroup {g}:")
            for i, item in enumerate(group.get("LineItems", [])):
                cells = {
                    e.get("Type", {}).get("Text"): e.get("ValueDetection", {}).get("Text")
                    for e in item.get("LineItemExpenseFields", [])
                }
                print(f"  line {i}: {cells}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("file", type=Path)
    parser.add_argument("--doc-type", default="invoice")
    parser.add_argument("--call", action="store_true", help="Allow a real (paid) Textract call on cache miss")
    args = parser.parse_args()
    summarize(analyze_expense_cached(args.file, args.doc_type, allow_call=args.call))
