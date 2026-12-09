"""Local review app (Streamlit). Run:  streamlit run src/ui/app.py

Uses your own AWS credentials (~/.aws, the idp-dev user). Nothing here is exposed publicly.
Tabs: upload a document, review the queue, see all documents, read the audit log.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import get_origin

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import boto3  # noqa: E402
import pandas as pd  # noqa: E402
import pypdfium2 as pdfium  # noqa: E402
import streamlit as st  # noqa: E402
from boto3.dynamodb.conditions import Key  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from src.config import doc_types  # noqa: E402
from src.config.settings import AWS_REGION, IDP_BUCKET, IDP_CUSTOMER_ID, IDP_TABLE  # noqa: E402
from src.ui.review import (decision_transaction, pick, rows_for_editor, rows_from_editor,  # noqa: E402
                           split_list, to_plain)

AUDIT_TABLE = "idp-audit"
DOC_TYPES = {t.name: t.label for t in doc_types.all_types()}  # from the registry

st.set_page_config(page_title="IDP review", layout="wide")


@st.cache_resource
def aws():
    session = boto3.session.Session(region_name=AWS_REGION)
    return {
        "s3": session.client("s3"),
        "ddb": session.client("dynamodb"),
        "table": session.resource("dynamodb").Table(IDP_TABLE),
        "audit": session.resource("dynamodb").Table(AUDIT_TABLE),
        "identity": session.client("sts").get_caller_identity()["Arn"],
    }


def docs_for(customer: str) -> list[dict]:
    items, kw = [], {"KeyConditionExpression": Key("customer_id").eq(customer)}
    while True:
        page = aws()["table"].query(**kw)
        items += [to_plain(i) for i in page["Items"]]
        if "LastEvaluatedKey" not in page:
            return items
        kw["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def page_image(s3_key: str):
    body = aws()["s3"].get_object(Bucket=IDP_BUCKET, Key=s3_key)["Body"].read()
    pdf = pdfium.PdfDocument(body)
    try:
        return pdf[0].render(scale=1.4).to_pil()
    finally:
        pdf.close()


def saved_textract(item: dict) -> dict | None:
    key = item["s3_key"][:-4] + ".textract.json"
    try:
        return json.loads(aws()["s3"].get_object(Bucket=IDP_BUCKET, Key=key)["Body"].read())
    except ClientError:
        return None


# ---------------------------------------------------------------- sidebar
st.sidebar.title("IDP pipeline")
customer = st.sidebar.text_input("Customer id", IDP_CUSTOMER_ID)
doc_type = st.sidebar.selectbox("Document type", list(DOC_TYPES), format_func=DOC_TYPES.get)
dt = doc_types.get(doc_type)
reviewer = st.sidebar.text_input("Your name (recorded in the audit log)")
st.sidebar.caption(f"AWS identity: {aws()['identity'].split(':')[-1]}")
st.sidebar.caption(f"Bucket {IDP_BUCKET} · table {IDP_TABLE} · {AWS_REGION}")

upload_tab, queue_tab, all_tab, audit_tab = st.tabs(["Upload", "Review queue", "All documents", "Audit log"])

# ---------------------------------------------------------------- upload
with upload_tab:
    st.subheader("Upload a document")
    st.caption("Uploading starts the cloud pipeline: Textract, Haiku, checks, image cross-check, routing "
               "(about $0.02 per document).")
    f = st.file_uploader("PDF", type=["pdf"])
    if f and st.button("Upload and process", type="primary"):
        doc_id = re.sub(r"[^A-Za-z0-9._-]", "-", Path(f.name).stem)
        key = f"{customer}/{doc_type}/{doc_id}.pdf"
        aws()["s3"].put_object(Bucket=IDP_BUCKET, Key=key, Body=f.getvalue(), ContentType="application/pdf")
        st.write(f"Uploaded to `s3://{IDP_BUCKET}/{key}`. Waiting for the pipeline...")
        item = None
        with st.spinner("Processing"):
            for _ in range(40):
                got = aws()["table"].get_item(Key={"customer_id": customer, "doc_id": doc_id}).get("Item")
                if got and got.get("status") not in (None, "processing"):
                    item = to_plain(got)
                    break
                time.sleep(3)
        if item is None:
            st.warning("No result after 2 minutes. Check the Lambda logs or the dead-letter queue.")
        elif item["status"] == "failed":
            err = item.get("error", {})
            st.error(f"Processing failed: **{err.get('type')}**: {err.get('message')}")
        else:
            st.success(f"Status: **{item['status']}** · confidence {item.get('confidence')} · "
                       f"cost ${item.get('cost_usd', 0):.4f} · {item.get('handler_latency_s')} s")
            st.json({k: item[k] for k in ("extracted", "failed_checks", "review_fields") if k in item})

# ---------------------------------------------------------------- review queue
with queue_tab:
    queue = [d for d in docs_for(customer) if d.get("status") == "needs_review" and d.get("doc_type", "invoice") == doc_type]
    st.subheader(f"Review queue ({len(queue)})")
    failed = [d for d in docs_for(customer) if d.get("status") == "failed" and d.get("doc_type", "invoice") == doc_type]
    if failed:
        with st.expander(f"Failed processing ({len(failed)}): could not be extracted, re-upload or enter by hand"):
            for d in failed:
                err = d.get("error", {})
                retry = "will not be retried" if err.get("permanent") else "retried; see dead-letter queue"
                st.error(f"`{d['doc_id']}` · **{err.get('type')}**: {err.get('message')} ({retry})")
    if not queue:
        st.info("Nothing to review.")
    else:
        pick_id = st.selectbox("Document", [d["doc_id"] for d in queue])
        item = next(d for d in queue if d["doc_id"] == pick_id)
        left, right = st.columns([1, 1])
        with left:
            st.image(page_image(item["s3_key"]), caption=item["s3_key"], use_container_width=True)
        with right:
            st.markdown("**Why it is here**")
            for r in item.get("review_fields", []):
                st.warning(f"`{r['field']}` · OCR: **{r.get('ocr_value')}** · image: **{r.get('image_value')}**")
            for c in item.get("failed_checks", []):
                st.error(f"[{c['check']}] {c['message']}")
            if item.get("escalated"):
                st.error("The agent escalated this document instead of correcting it.")

            before = item.get("extracted") or {}
            st.markdown("**Fields** (edit, then approve)")
            edited = {}
            for fld in dt.scalar_fields:
                val = before.get(fld)
                text = st.text_input(fld, "" if val is None else str(val), key=f"{pick_id}-{fld}")
                edited[fld] = None if text.strip() == "" else text.strip()
            for fld in dt.list_fields:  # e.g. diagnosis codes, in order
                text = st.text_input(f"{fld} (comma-separated, in order)", ", ".join(before.get(fld) or []),
                                     key=f"{pick_id}-{fld}")
                edited[fld] = split_list(text)
            for fld in dt.number_fields:
                if edited[fld] is not None:
                    try:
                        edited[fld] = float(edited[fld].replace(",", ""))
                    except ValueError:
                        st.error(f"{fld} must be a number")
            row_model = dt.schema.model_fields[dt.table_field].annotation.__args__[0]
            list_cols = [c for c, f in row_model.model_fields.items() if get_origin(f.annotation) is list]
            lines = pd.DataFrame(rows_for_editor(before.get(dt.table_field) or [], list_cols), columns=dt.table_columns)
            if list_cols:
                st.caption(f"{', '.join(list_cols)}: comma-separated")
            lines = st.data_editor(lines, num_rows="dynamic", key=f"{pick_id}-lines", use_container_width=True)
            edited[dt.table_field] = rows_from_editor(lines.to_dict("records"), list_cols)

            try:
                after_inv = dt.build({**edited, "confidence": 1.0})
            except ValidationError as e:  # e.g. a row without a description, a non-number amount
                st.error("Fix these before approving: " + "; ".join(
                    f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()))
                st.stop()
            tx = saved_textract(item)
            if tx:
                problems = dt.validate(after_inv, dt.page_text(tx), response=tx)  # incl. position checks
                if problems:
                    st.markdown("**Checks on your edited values** (you can still approve)")
                    for p in problems:
                        st.caption(f"⚠ [{p.check}] {p.message}")
                else:
                    st.caption("All checks pass on the edited values.")
            note = st.text_input("Note for the audit log (optional)", key=f"{pick_id}-note")
            after = after_inv.model_dump()
            c1, c2 = st.columns(2)
            for col, action, label in ((c1, "approve", "Approve and file"), (c2, "reject", "Reject")):
                if col.button(label, key=f"{pick_id}-{action}", type="primary" if action == "approve" else "secondary"):
                    try:
                        items = decision_transaction(
                            table=IDP_TABLE, audit_table=AUDIT_TABLE, customer_id=customer, doc_id=pick_id,
                            action=action, before=before, after=after, reviewer=reviewer,
                            aws_identity=aws()["identity"], note=note)
                        aws()["ddb"].transact_write_items(TransactItems=items)
                        st.success(f"{label}: saved, with an audit entry.")
                        st.rerun()
                    except ValueError as e:
                        st.error(str(e))
                    except ClientError as e:
                        if e.response["Error"]["Code"] == "TransactionCanceledException":
                            st.error("Someone already decided this document (or it changed). Reload.")
                        else:
                            raise

# ---------------------------------------------------------------- all documents
with all_tab:
    docs = docs_for(customer)
    st.subheader(f"All documents ({len(docs)})")
    if docs:
        df = pd.DataFrame([{
            "doc_id": d["doc_id"], "type": d.get("doc_type"), "status": d.get("status"),
            "confidence": d.get("confidence"), "cost_usd": d.get("cost_usd"),
            "latency_s": d.get("handler_latency_s"), "attempts": d.get("attempts"),
            "processed_at": d.get("processed_at"), "reviewed_by": d.get("reviewed_by"),
            "error": (d.get("error") or {}).get("type"),
        } for d in docs])
        c = df["status"].value_counts()
        m1, m2, m3, m5, m4 = st.columns(5)
        m1.metric("Auto-filed", int(c.get("auto_filed", 0)))
        m2.metric("Needs review", int(c.get("needs_review", 0)))
        m3.metric("Human approved", int(c.get("human_approved", 0)))
        m5.metric("Failed", int(c.get("failed", 0)))
        m4.metric("Avg cost / doc", f"${df['cost_usd'].dropna().mean():.4f}" if df["cost_usd"].notna().any() else "-")
        st.dataframe(df, use_container_width=True, hide_index=True)

# ---------------------------------------------------------------- audit log
with audit_tab:
    st.subheader("Audit log of human decisions")
    try:
        entries = [to_plain(e) for e in aws()["audit"].query(
            KeyConditionExpression=Key("customer_id").eq(customer), ScanIndexForward=False)["Items"]]
    except ClientError as e:
        entries = []
        st.warning(f"Audit table not available: {e.response['Error']['Code']}")
    for e in entries:
        with st.expander(f"{e['at']} · {e['doc_id']} · {e['action']} by {e['reviewer']}"):
            st.write(f"AWS identity: `{e['aws_identity']}`  ·  changed: {e['changed_fields'] or 'nothing'}")
            if e.get("note"):
                st.write(f"Note: {e['note']}")
            b, a = st.columns(2)
            b.markdown("**Before**")
            b.json({k: pick(e["before"], k) for k in e["changed_fields"]} or e["before"])
            a.markdown("**After**")
            a.json({k: pick(e["after"], k) for k in e["changed_fields"]} or e["after"])
