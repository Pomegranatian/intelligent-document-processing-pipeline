"""Run an approach over the labeled set using cached Textract output.

    python -m src.eval.run_eval --approach textract --split dev
    python -m src.eval.run_eval --approach haiku --split dev                    # cached Haiku output only
    python -m src.eval.run_eval --approach haiku --split dev --allow-llm-calls  # may call Bedrock (costs money)

Never calls Textract. Calls Bedrock only with --allow-llm-calls.
Cost and latency per doc = Textract call + (for haiku) the Bedrock call.
Writes per-doc details to results/<approach>_<split>.json.
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

from src.config.settings import DATA_DIR, REPO_ROOT
from src.eval.score import aggregate, score_invoice
from src.extract.bedrock_structure import structure_invoice
from src.extract.textract_baseline import textract_to_invoice
from src.extract.textract_client import load_cached
from src.schema.invoice import Invoice


def _textract(doc_id: str, resp: dict, allow_llm: bool):
    return textract_to_invoice(resp), {"cost_usd": 0.0, "latency_s": 0.0}


def _haiku(doc_id: str, resp: dict, allow_llm: bool):
    inv, rec = structure_invoice(doc_id, resp, allow_call=allow_llm)
    return inv, {"cost_usd": rec["cost_usd"], "latency_s": rec["latency_s"],
                 "input_tokens": rec["input_tokens"], "output_tokens": rec["output_tokens"],
                 "parse_error": rec.get("parse_error")}


APPROACHES = {"textract": _textract, "haiku": _haiku}


def p95(xs: list[float]) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(0.95 * (len(xs) - 1))))]


def run(approach: str, split: str, doc_type: str = "invoice", by: str | None = None,
        allow_llm: bool = False, workers: int = 4) -> dict:
    splits = json.loads((DATA_DIR / "splits" / f"{doc_type}.json").read_text())
    ids = sorted(d for d, meta in splits.items() if split == "all" or meta["split"] == split)
    fn = APPROACHES[approach]

    def one(doc_id):
        resp = load_cached(doc_type, doc_id)
        if resp is None:
            return doc_id, None, None, "no Textract cache"
        try:
            pred, extra = fn(doc_id, resp, allow_llm)
        except RuntimeError as e:  # e.g. no cached LLM output and calls not allowed
            return doc_id, None, None, str(e)
        return doc_id, resp, (pred, extra), None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(one, ids))

    scores, missing, costs, latencies, details = [], [], [], [], []
    groups: dict[str, list] = defaultdict(list)
    for doc_id, resp, result, err in outcomes:
        if err:
            missing.append((doc_id, err))
            continue
        pred, extra = result
        truth = Invoice.model_validate_json((DATA_DIR / "labeled" / doc_type / f"{doc_id}.json").read_text())
        s = score_invoice(doc_id, pred, truth)
        scores.append(s)
        meta = resp.get("_idp_meta", {})
        costs.append(meta.get("est_cost_usd", 0.0) + extra["cost_usd"])
        latencies.append(meta.get("latency_s", 0.0) + extra["latency_s"])
        if by:
            groups[str(splits[doc_id][by])].append(s)
        details.append({
            "doc_id": doc_id, **splits[doc_id], "field_accuracy": s.field_accuracy,
            "line_accuracy": s.line_accuracy, "fully_correct": s.fully_correct, "errors": s.errors,
            "prediction": pred.model_dump(), "call": extra,
        })
    summary = aggregate(scores)
    summary.update({
        "approach": approach, "split": split, "missing": len(missing),
        "cost_per_doc_usd": statistics.mean(costs) if costs else None,
        "p95_latency_s": p95(latencies),
    })
    if approach == "haiku" and details:
        summary["llm_cost_total_usd"] = round(sum(d["call"]["cost_usd"] for d in details), 4)
        summary["llm_parse_errors"] = sum(1 for d in details if d["call"].get("parse_error"))
    if by:
        summary[f"by_{by}"] = {k: aggregate(v) for k, v in sorted(groups.items())}
    out = REPO_ROOT / "results" / f"{approach}_{split}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "docs": details}, indent=2) + "\n")
    if missing:
        print(f"WARNING: {len(missing)} docs skipped, e.g. {missing[0][0]}: {missing[0][1]}")
    return summary


def _fmt(x) -> str:
    return "-" if x is None else f"{x:.1%}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--approach", default="textract", choices=list(APPROACHES))
    ap.add_argument("--split", default="dev", choices=["dev", "heldout", "all"])
    ap.add_argument("--by", choices=["template", "degraded", "currency"])
    ap.add_argument("--allow-llm-calls", action="store_true", help="Call Bedrock for uncached docs (costs money)")
    args = ap.parse_args()
    s = run(args.approach, args.split, by=args.by, allow_llm=args.allow_llm_calls)
    if not s.get("docs"):
        print("No scored docs.")
        return
    print(f"\n{s['approach']} on {s['split']} ({s['docs']} docs)")
    print(f"  field accuracy     {_fmt(s['field_accuracy'])}")
    print(f"  line accuracy      {_fmt(s['line_accuracy'])}")
    print(f"  fully correct      {_fmt(s['fully_correct_rate'])}")
    print(f"  cost/doc (USD)     {s['cost_per_doc_usd']:.4f}")
    print(f"  p95 latency (s)    {s['p95_latency_s']:.2f}  (Textract call" + (" + Haiku call)" if s["approach"] == "haiku" else " only)"))
    if "llm_cost_total_usd" in s:
        print(f"  Haiku cost total   ${s['llm_cost_total_usd']:.4f}   parse errors: {s['llm_parse_errors']}")
    print("  per field: " + ", ".join(f"{k} {_fmt(v)}" for k, v in s["per_field"].items()))
    if args.by:
        print(f"\n  by {args.by}:")
        for k, g in s[f"by_{args.by}"].items():
            print(f"    {k:<12} n={g['docs']:<3} field {_fmt(g['field_accuracy'])}  line {_fmt(g['line_accuracy'])}  full {_fmt(g['fully_correct_rate'])}")


if __name__ == "__main__":
    main()
