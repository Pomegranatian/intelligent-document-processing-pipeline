"""Run an approach over the labeled set using ONLY cached Textract output (never calls AWS).

    python -m src.eval.run_eval --approach textract --split dev
    python -m src.eval.run_eval --approach textract --split all --by template

Writes per-doc details to results/<approach>_<split>.json.
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from pathlib import Path

from src.config.settings import DATA_DIR, REPO_ROOT
from src.eval.score import aggregate, score_invoice
from src.extract.textract_baseline import textract_to_invoice
from src.extract.textract_client import load_cached
from src.schema.invoice import Invoice

APPROACHES = {"textract": lambda resp: textract_to_invoice(resp)}


def p95(xs: list[float]) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))]


def run(approach: str, split: str, doc_type: str = "invoice", by: str | None = None) -> dict:
    splits = json.loads((DATA_DIR / "splits" / f"{doc_type}.json").read_text())
    ids = [d for d, meta in splits.items() if split == "all" or meta["split"] == split]
    scores, missing, costs, latencies, details = [], [], [], [], []
    groups: dict[str, list] = defaultdict(list)
    for doc_id in sorted(ids):
        resp = load_cached(doc_type, doc_id)
        if resp is None:
            missing.append(doc_id)
            continue
        truth = Invoice.model_validate_json((DATA_DIR / "labeled" / doc_type / f"{doc_id}.json").read_text())
        pred = APPROACHES[approach](resp)
        s = score_invoice(doc_id, pred, truth)
        scores.append(s)
        meta = resp.get("_idp_meta", {})
        costs.append(meta.get("est_cost_usd", 0.0))
        latencies.append(meta.get("latency_s", 0.0))
        if by:
            key = str(splits[doc_id][by])
            groups[key].append(s)
        details.append({
            "doc_id": doc_id, **splits[doc_id], "field_accuracy": s.field_accuracy,
            "line_accuracy": s.line_accuracy, "fully_correct": s.fully_correct, "errors": s.errors,
            "prediction": pred.model_dump(),
        })
    summary = aggregate(scores)
    summary.update({
        "approach": approach, "split": split, "missing_cache": len(missing),
        "cost_per_doc_usd": statistics.mean(costs) if costs else None,
        "p95_latency_s": p95(latencies),
    })
    if by:
        summary[f"by_{by}"] = {k: aggregate(v) for k, v in sorted(groups.items())}
    out = REPO_ROOT / "results" / f"{approach}_{split}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "docs": details}, indent=2) + "\n")
    if missing:
        print(f"WARNING: {len(missing)} docs have no cached Textract output (e.g. {missing[:3]})")
    return summary


def _fmt(x) -> str:
    return "-" if x is None else f"{x:.1%}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--approach", default="textract", choices=list(APPROACHES))
    ap.add_argument("--split", default="dev", choices=["dev", "heldout", "all"])
    ap.add_argument("--by", choices=["template", "degraded", "currency"])
    args = ap.parse_args()
    s = run(args.approach, args.split, by=args.by)
    if not s.get("docs"):
        print("No scored docs.")
        return
    print(f"\n{s['approach']} on {s['split']} ({s['docs']} docs)")
    print(f"  field accuracy     {_fmt(s['field_accuracy'])}")
    print(f"  line accuracy      {_fmt(s['line_accuracy'])}")
    print(f"  fully correct      {_fmt(s['fully_correct_rate'])}")
    print(f"  cost/doc (USD)     {s['cost_per_doc_usd']:.4f}")
    print(f"  p95 latency (s)    {s['p95_latency_s']:.2f}  (Textract call only)")
    print("  per field: " + ", ".join(f"{k} {_fmt(v)}" for k, v in s["per_field"].items()))
    if args.by:
        print(f"\n  by {args.by}:")
        for k, g in s[f"by_{args.by}"].items():
            print(f"    {k:<12} n={g['docs']:<3} field {_fmt(g['field_accuracy'])}  line {_fmt(g['line_accuracy'])}  full {_fmt(g['fully_correct_rate'])}")


if __name__ == "__main__":
    main()
