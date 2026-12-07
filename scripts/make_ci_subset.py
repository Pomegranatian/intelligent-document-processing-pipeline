"""Copy a small, fixed set of dev invoices and every cached model output they need into data/ci/.

    python scripts/make_ci_subset.py

data/ci/ is a self-contained data directory (same layout as data/), committed to git, so the
GitHub Actions eval gate can run all three approaches with IDP_DATA_DIR=data/ci and no AWS access.
Only dev documents are used: the held-out split is never part of a gate that people tune against.
Local absolute paths are removed from the copied JSON. No AWS calls.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data"
DST = ROOT / "data" / "ci"

# Chosen to cover each dev layout, scans, all currencies, and each agent path:
# clean auto-file, correction that succeeds, correction that fails (review), image-check dispute,
# row-pairing false alarm, and a disputed vendor on a scan.
CI_DOCS = [
    "inv_banded_02", "inv_banded_07", "inv_banded_c02",           # clean, scan, JPY
    "inv_classic_02", "inv_classic_07", "inv_classic_15",         # clean, failed correction, vendor + row dispute
    "inv_classic_c02", "inv_classic_c04",                         # INR with successful correction, EUR scan
    "inv_typewriter_02", "inv_typewriter_05",                     # pairing false alarm, successful correction
    "inv_typewriter_c02", "inv_typewriter_c03",                   # EUR scan vendor dispute, GBP scan
]


def _scrub(obj):
    """Drop local absolute paths (they would leak the home directory and break on CI)."""
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items() if k != "source_file"}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def _copy_json(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(_scrub(json.loads(src.read_text())), indent=1, default=str)
    assert "/Users/" not in text, f"local path left in {src}"
    dst.write_text(text + "\n")


def main() -> None:
    if DST.exists():
        shutil.rmtree(DST)
    splits = json.loads((SRC / "splits" / "invoice.json").read_text())
    assert all(splits[d]["split"] == "dev" for d in CI_DOCS), "CI subset must be dev documents only"
    (DST / "splits").mkdir(parents=True)
    (DST / "splits" / "invoice.json").write_text(json.dumps({d: splits[d] for d in CI_DOCS}, indent=2) + "\n")

    count = 0
    for doc in CI_DOCS:
        (DST / "raw" / "invoice").mkdir(parents=True, exist_ok=True)
        shutil.copy(SRC / "raw" / "invoice" / f"{doc}.pdf", DST / "raw" / "invoice" / f"{doc}.pdf")
        (DST / "labeled" / "invoice").mkdir(parents=True, exist_ok=True)
        shutil.copy(SRC / "labeled" / "invoice" / f"{doc}.json", DST / "labeled" / "invoice" / f"{doc}.json")
        _copy_json(SRC / "textract_cache" / "invoice" / f"{doc}.json",
                   DST / "textract_cache" / "invoice" / f"{doc}.json")
        count += 3
        # Cached model outputs for the current (frozen) versions only.
        for pattern in (f"llm_cache/invoice/inv-v2__*/{doc}.json",
                        f"agent_cache/agent-v2__inv-v2__*/{doc}__*.json",
                        f"agent_cache/vision/vision-v2__*/{doc}.json"):
            for f in SRC.glob(pattern):
                _copy_json(f, DST / f.relative_to(SRC))
                count += 1
    size = sum(f.stat().st_size for f in DST.rglob("*") if f.is_file())
    print(f"wrote {count} files for {len(CI_DOCS)} docs to {DST.relative_to(ROOT)} ({size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
