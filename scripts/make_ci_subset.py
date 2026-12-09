"""Copy a small, fixed set of dev invoices and claims and every cached model output they need into data/ci/.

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

# Claims: every dev print style and each agent path. No PDFs are copied (the filled forms contain the
# CMS form, which this repo does not redistribute); the claims agent only needs the Textract JSON.
CI_CLAIMS = [
    "cms_bold_05", "cms_software_03", "cms_typed_02",             # clean auto-file, one per style
    "cms_bold_01", "cms_bold_03", "cms_typed_07",                 # correction succeeds: box 21 codes, pointer/modifier, POS (scan)
    "cms_bold_02", "cms_bold_06", "cms_typed_06",                 # escalated: box 32 name, repeated code, NPI check digit
    "cms_software_09",                                            # escalated: missed codes (pointer + box 21 checks)
    "cms_software_05",                                            # correct but flagged (OCR misread on a scan) -> review
    "cms_typed_09",                                               # two correction attempts, then escalated (scan)
]

# Per type: documents, whether to copy PDFs, and the cached outputs of the frozen versions.
CI_SETS = {
    "invoice": (CI_DOCS, True, ["llm_cache/invoice/inv-v2__*/{doc}.json",
                                "agent_cache/agent-v2__inv-v2__*/{doc}__*.json",
                                "agent_cache/vision/vision-v2__*/{doc}.json"]),
    "cms1500": (CI_CLAIMS, False, ["llm_cache/cms1500/cms-v2__*/{doc}.json",
                                   "agent_cache/cms-agent-v1__cms-v2__*/{doc}__*.json"]),
}


def _scrub(obj):
    """Drop local absolute paths (they would leak the home directory and break on CI)."""
    if isinstance(obj, dict):
        return {k: _scrub(v) for k, v in obj.items() if k != "source_file"}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def _slim(obj):
    """Drop Textract's Polygon geometry (no code reads it; BoundingBox stays) to keep data/ci small."""
    for b in obj.get("Blocks", []):
        b.get("Geometry", {}).pop("Polygon", None)
    return obj


def _copy_json(src: Path, dst: Path, slim: bool = False) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    data = _scrub(json.loads(src.read_text()))
    text = (json.dumps(_slim(data), separators=(",", ":"), default=str) if slim
            else json.dumps(data, indent=1, default=str))
    assert "/Users/" not in text, f"local path left in {src}"
    dst.write_text(text + "\n")


def main() -> None:
    baseline = (DST / "baseline.json").read_bytes() if (DST / "baseline.json").exists() else None
    if DST.exists():
        shutil.rmtree(DST)
    (DST / "splits").mkdir(parents=True)
    if baseline is not None:  # the gate's baseline is reviewed by hand; a rebuild keeps it
        (DST / "baseline.json").write_bytes(baseline)
    count = 0
    for doc_type, (docs, copy_pdf, patterns) in CI_SETS.items():
        splits = json.loads((SRC / "splits" / f"{doc_type}.json").read_text())
        assert all(splits[d]["split"] == "dev" for d in docs), "CI subset must be dev documents only"
        (DST / "splits" / f"{doc_type}.json").write_text(json.dumps({d: splits[d] for d in docs}, indent=2) + "\n")
        for doc in docs:
            if copy_pdf:
                (DST / "raw" / doc_type).mkdir(parents=True, exist_ok=True)
                shutil.copy(SRC / "raw" / doc_type / f"{doc}.pdf", DST / "raw" / doc_type / f"{doc}.pdf")
                count += 1
            (DST / "labeled" / doc_type).mkdir(parents=True, exist_ok=True)
            shutil.copy(SRC / "labeled" / doc_type / f"{doc}.json", DST / "labeled" / doc_type / f"{doc}.json")
            _copy_json(SRC / "textract_cache" / doc_type / f"{doc}.json",
                       DST / "textract_cache" / doc_type / f"{doc}.json", slim=not copy_pdf)
            count += 2
            for pattern in patterns:  # cached model outputs for the current (frozen) versions only
                for f in SRC.glob(pattern.format(doc=doc)):
                    _copy_json(f, DST / f.relative_to(SRC))
                    count += 1
    assert not list((DST / "raw").glob("cms1500/*")), "claim PDFs must not be copied"
    size = sum(f.stat().st_size for f in DST.rglob("*") if f.is_file())
    n = sum(len(v[0]) for v in CI_SETS.values())
    print(f"wrote {count} files for {n} docs to {DST.relative_to(ROOT)} ({size / 1e6:.1f} MB)")

if __name__ == "__main__":
    main()
