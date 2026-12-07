"""Textract Queries for the CMS-1500 claim form (AnalyzeDocument with FeatureTypes=["QUERIES"]).

Textract allows at most 15 queries per page in a synchronous call (30 asynchronous; answers up
to 128 characters), per https://docs.aws.amazon.com/textract/latest/dg/limits-document.html.
One synchronous call per page keeps the cost at $0.015 per claim, so the set below is exactly 15.

Queries return one short answer each, so they cannot read a whole table: only service line 1 is
asked for. The Textract-only baseline misses lines 2-6 and diagnosis codes E-L; the LLM approach
reads them from the page text (LINE/WORD blocks come back with every call).

QUERIES_VERSION is part of the cache record: changing a query means new Textract calls.
"""
QUERIES_VERSION = "q-v3"

# q-v2 (tuned on 3 dev forms only: cms_typed_02, cms_software_10, cms_bold_06). Changes from q-v1:
# - box 21: one broad question returned only the first code, so ask for codes A-D one by one
#   (E-L do not fit in 15 queries; the Textract-only baseline misses them).
# - NPI: reworded; q-v1 got 0/3 because the form's large red "NPI" label overlaps the number.
# - dropped place of service (0/3) and the line 2-6 procedure questions (Textract does not
#   understand "line N": one form got J1100 for lines 2-6). Wrong answers are worse than none.
# - added line 1 charge, units and diagnosis pointer.
# q-v3 (FROZEN for reported numbers): q-v2 with the NPI question back to the q-v1 wording. The q-v2
# wording ("next to 'a.'") matched the "A." in box 21 and returned a diagnosis code at 88-97%
# confidence; both wordings got 0/3, and no answer is better than a confidently wrong one.
CMS1500_QUERIES = [
    {"Alias": "PATIENT_NAME", "Text": "What is the patient's name in box 2?"},
    {"Alias": "PATIENT_DOB", "Text": "What is the patient's birth date in box 3?"},
    {"Alias": "INSURED_ID", "Text": "What is the insured's ID number in box 1a?"},
    *[{"Alias": f"DIAGNOSIS_{x}", "Text": f"What is diagnosis code {x} in box 21?"} for x in "ABCD"],
    {"Alias": "TOTAL_CHARGE", "Text": "What is the total charge in box 28?"},
    {"Alias": "BILLING_PROVIDER_NAME", "Text": "What is the billing provider name in box 33?"},
    {"Alias": "BILLING_PROVIDER_NPI", "Text": "What is the billing provider NPI in box 33a?"},
    {"Alias": "LINE1_DATE", "Text": "What is the date of service in line 1 of box 24?"},
    {"Alias": "LINE1_PROCEDURE", "Text": "What is the CPT/HCPCS procedure code in line 1 of box 24?"},
    {"Alias": "LINE1_CHARGE", "Text": "What is the charge in line 1 of box 24F?"},
    {"Alias": "LINE1_UNITS", "Text": "What is the number of days or units in line 1 of box 24G?"},
    {"Alias": "LINE1_POINTER", "Text": "What is the diagnosis pointer in line 1 of box 24E?"},
]
assert len(CMS1500_QUERIES) <= 15, "synchronous AnalyzeDocument allows at most 15 queries per page"
