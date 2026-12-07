"""Run Textract once over every labeled document that is not cached yet.

Dry run by default: prints how many pages would be sent and the estimated cost.
Only calls AWS with --yes.

    python -m scripts.textract_bulk                 # dry run
    python -m scripts.textract_bulk --limit 5 --yes # first 5 uncached docs
    python -m scripts.textract_bulk --yes           # everything uncached
"""
from __future__ import annotations

import argparse
import json

from functools import partial

from src.config.settings import DATA_DIR
from src.extract.cms1500_queries import CMS1500_QUERIES, QUERIES_VERSION
from src.extract.textract_client import (ANALYZE_EXPENSE_USD_PER_PAGE, ANALYZE_QUERIES_USD_PER_PAGE,
                                         analyze_expense_cached, analyze_queries_cached, load_cached)

# (call, price per page, is the cached response current?) per document type.
# TODO Day 10: read this from src/config/doc_types.py once cms1500 is registered.
METHODS = {
    "invoice": (analyze_expense_cached, ANALYZE_EXPENSE_USD_PER_PAGE, lambda r: True),
    "cms1500": (partial(analyze_queries_cached, queries=CMS1500_QUERIES, queries_version=QUERIES_VERSION),
                ANALYZE_QUERIES_USD_PER_PAGE,
                lambda r: r.get("_idp_meta", {}).get("queries_version") == QUERIES_VERSION),
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--doc-type", default="invoice")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--yes", action="store_true", help="Actually call Textract (costs money)")
    args = ap.parse_args()

    splits = json.loads((DATA_DIR / "splits" / f"{args.doc_type}.json").read_text())
    call, price, current = METHODS[args.doc_type]
    todo = [d for d in sorted(splits) if (r := load_cached(args.doc_type, d)) is None or not current(r)]
    if args.limit:
        todo = todo[: args.limit]
    print(f"{len(splits)} labeled docs, {len(todo)} to send (1 page each), "
          f"est. ${len(todo) * price:.2f} at list price")
    if not args.yes:
        print("Dry run. Re-run with --yes to call Textract.")
        return

    total_cost, failures = 0.0, []
    for k, doc_id in enumerate(todo, 1):
        try:
            resp = call(DATA_DIR / "raw" / args.doc_type / f"{doc_id}.pdf", args.doc_type, allow_call=True)
            total_cost += resp["_idp_meta"]["est_cost_usd"]
        except Exception as e:  # report and keep going; nothing is cached for a failed doc
            failures.append((doc_id, f"{type(e).__name__}: {e}"))
            print(f"[{k}/{len(todo)}] FAILED {doc_id}: {e}")
    print(f"\nDone. {len(todo) - len(failures)} cached, {len(failures)} failed, est. ${total_cost:.2f}")
    for doc_id, err in failures:
        print(f"  {doc_id}: {err}")


if __name__ == "__main__":
    main()
