"""Try the CMS-1500 Textract Queries on a few DEV forms and print each answer next to the label.

Dry run by default (no AWS call). With --yes it calls AnalyzeDocument once per form
($0.015 per page) and caches the response, so later runs and the full set reuse it.

    python -m scripts.textract_queries_trial cms_typed_01 cms_software_02 cms_bold_03
    python -m scripts.textract_queries_trial cms_typed_01 cms_software_02 cms_bold_03 --yes
"""
from __future__ import annotations

import argparse
import json

from src.config.settings import DATA_DIR
from src.extract.cms1500_queries import CMS1500_QUERIES, QUERIES_VERSION
from src.extract.textract_client import (ANALYZE_QUERIES_USD_PER_PAGE, analyze_queries_cached, load_cached,
                                         query_answers)

DOC_TYPE = "cms1500"


def expected(label: dict) -> dict[str, str]:
    lines = label["service_lines"]
    dx = label["diagnosis_codes"]
    first = lines[0]
    out = {"PATIENT_NAME": label["patient_name"], "PATIENT_DOB": label["patient_dob"],
           "INSURED_ID": label["insured_id"]}
    out.update({f"DIAGNOSIS_{x}": dx[i] if i < len(dx) else "(none)" for i, x in enumerate("ABCD")})
    out.update({"TOTAL_CHARGE": f"{label['total_charge']:.2f}", "BILLING_PROVIDER_NAME": label["billing_provider_name"],
                "BILLING_PROVIDER_NPI": label["billing_provider_npi"], "LINE1_DATE": first["date_of_service"],
                "LINE1_PROCEDURE": first["procedure_code"], "LINE1_CHARGE": f"{first['charge']:.2f}",
                "LINE1_UNITS": f"{first['units']:g}", "LINE1_POINTER": first["diagnosis_pointer"]})
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("doc_ids", nargs="+")
    ap.add_argument("--yes", action="store_true", help="Call Textract for uncached forms (costs money)")
    args = ap.parse_args()
    splits = json.loads((DATA_DIR / "splits" / f"{DOC_TYPE}.json").read_text())
    for d in args.doc_ids:
        if splits[d]["split"] != "dev":
            raise SystemExit(f"{d} is held-out; design queries on dev forms only")
    todo = [d for d in args.doc_ids
            if (load_cached(DOC_TYPE, d) or {}).get("_idp_meta", {}).get("queries_version") != QUERIES_VERSION]
    print(f"{len(CMS1500_QUERIES)} queries ({QUERIES_VERSION}); {len(todo)} of {len(args.doc_ids)} forms need a call, "
          f"est. ${len(todo) * ANALYZE_QUERIES_USD_PER_PAGE:.3f}")
    if todo and not args.yes:
        print("Dry run. Re-run with --yes to call Textract.")
        return
    for d in args.doc_ids:
        resp = analyze_queries_cached(DATA_DIR / "raw" / DOC_TYPE / f"{d}.pdf", DOC_TYPE, CMS1500_QUERIES,
                                      QUERIES_VERSION, allow_call=True)
        answers = query_answers(resp)
        label = json.loads((DATA_DIR / "labeled" / DOC_TYPE / f"{d}.json").read_text())
        meta = splits[d]
        print(f"\n{d}  ({meta['template']}, {'scan' if meta['degraded'] else 'clean'}, "
              f"{meta['service_lines']} lines, {meta['diagnoses']} diagnoses)  {resp['_idp_meta']['latency_s']}s")
        for alias, want in expected(label).items():
            got = answers.get(alias)
            text, conf = got if got else ("(no answer)", 0)
            print(f"  {alias:<22} {text!r:<34} {conf:>5}   label: {want}")


if __name__ == "__main__":
    main()
