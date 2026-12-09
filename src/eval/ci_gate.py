"""CI eval gate: score all approaches on the committed CI subset and fail on any quality regression.

    python -m src.eval.ci_gate                     # what GitHub Actions runs
    python -m src.eval.ci_gate --update-baseline   # after a deliberate, reviewed improvement

Runs against data/ci/ (built by scripts/make_ci_subset.py): cached Textract, Haiku and image-check
outputs for 12 dev invoices and 12 dev CMS-1500 claims (claims: JSON only, no PDFs). No AWS calls: if a code change needs a model output that is not cached
(for example a new prompt version), the document counts as missing and the gate fails, telling you
to rerun the eval locally and rebuild the subset.

Everything is cached, so results are deterministic and the gate uses no tolerance. It fails when:
- any document is missing (needs an uncached model call),
- any agent auto-files a document that is not fully correct (an absolute rule, not a baseline),
- any gated metric is lower than in data/ci/baseline.json,
- any document that was fully correct in the baseline is no longer fully correct.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CI_DIR = REPO_ROOT / "data" / "ci"
os.environ["IDP_DATA_DIR"] = str(CI_DIR)  # before any src import reads settings

import argparse  # noqa: E402
import json  # noqa: E402
import tempfile  # noqa: E402

from src.config import doc_types  # noqa: E402
from src.config.doc_types import DOC_TYPE_NAMES  # noqa: E402
from src.config.settings import DATA_DIR  # noqa: E402

BASELINE = CI_DIR / "baseline.json"
BASE_APPROACHES = ["textract", "haiku"]  # plus each type's deployed agent (DocType.eval_agent_approach)
METRICS = ["field_accuracy", "line_accuracy", "fully_correct_rate"]
AGENT_METRICS = ["auto_file_rate", "auto_field_accuracy"]


def _is_agent(key: str) -> bool:
    return key.rsplit("/", 1)[-1].startswith("agent")


def measure() -> dict:
    """Metrics per '<doc_type>/<approach>' for every document type that has a CI subset."""
    from src.eval.run_eval import run

    assert DATA_DIR == CI_DIR, f"gate must run on {CI_DIR}, got {DATA_DIR}"
    types = [t for t in DOC_TYPE_NAMES if (CI_DIR / "splits" / f"{t}.json").exists()]
    assert types, "no CI subset found in data/ci/splits/"
    out = {}
    with tempfile.TemporaryDirectory() as tmp:  # never overwrite results/ (the reported numbers)
        for t in types:
            for a in BASE_APPROACHES + [doc_types.get(t).eval_agent_approach]:
                s = run(a, "dev", doc_type=t, allow_llm=False, results_dir=Path(tmp))
                docs = json.loads((Path(tmp) / f"{a}_dev.json").read_text())["docs"]
                m = {k: s.get(k) for k in METRICS + (AGENT_METRICS + ["wrong_docs_auto_filed"]
                                                      if _is_agent(a) else [])}
                m["docs"], m["missing"] = s.get("docs", 0), s["missing"]
                m["fully_correct_docs"] = sorted(d["doc_id"] for d in docs if d["fully_correct"])
                out[f"{t}/{a}"] = m
    return out


def compare(current: dict, baseline: dict) -> list[str]:
    problems = []
    for a, cur in current.items():
        if a not in baseline:
            problems.append(f"{a}: no entry in data/ci/baseline.json (add one with --update-baseline)")
            continue
        base = baseline[a]
        if cur["missing"]:
            problems.append(f"{a}: {cur['missing']} docs have no cached output. If you changed a prompt "
                            f"or model, rerun the eval locally and then scripts/make_ci_subset.py")
        if cur.get("wrong_docs_auto_filed"):
            problems.append(f"{a}: auto-filed {cur['wrong_docs_auto_filed']} documents that are not fully correct")
        for k in METRICS + AGENT_METRICS:
            if k in base and base[k] is not None and (cur.get(k) is None or cur[k] < base[k]):
                problems.append(f"{a}: {k} dropped {base[k]:.4f} -> {cur.get(k)}")
        lost = sorted(set(base.get("fully_correct_docs", [])) - set(cur["fully_correct_docs"]))
        if lost:
            problems.append(f"{a}: no longer fully correct: {', '.join(lost)}")
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--update-baseline", action="store_true")
    args = ap.parse_args()
    current = measure()
    for a, m in current.items():
        extra = (f"  auto-filed {m['auto_file_rate']:.1%}, wrong auto-filed {m['wrong_docs_auto_filed']}"
                 if _is_agent(a) else "")
        print(f"{a:<18} docs {m['docs']:>2}  field {m['field_accuracy']:.1%}  line {m['line_accuracy']:.1%}  "
              f"fully correct {m['fully_correct_rate']:.1%}{extra}")
    if args.update_baseline:
        BASELINE.write_text(json.dumps(current, indent=2) + "\n")
        print(f"baseline written to {BASELINE.relative_to(REPO_ROOT)}")
        return 0
    problems = compare(current, json.loads(BASELINE.read_text()))
    if problems:
        print("\nEVAL GATE FAILED")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("\nEval gate passed: no regression against data/ci/baseline.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
