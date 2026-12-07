"""Fill in the IAM policy template with this account's values. Prints JSON; writes nothing to AWS.

    python scripts/render_policy.py > build/lambda-permissions.json

The account id is read with `aws sts get-caller-identity` (free, read-only) so it never has to be
committed to the public repo.
"""
import json
import os
import subprocess
import sys
from pathlib import Path
from string import Template

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

profile_id = os.environ["BEDROCK_MODEL_ID"]                      # us.anthropic.claude-haiku-4-5-...
values = {
    "ACCOUNT_ID": subprocess.check_output(
        ["aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text"], text=True).strip(),
    "REGION": os.environ.get("AWS_REGION", "us-east-1"),
    "BUCKET": os.environ["IDP_BUCKET"],
    "TABLE": os.environ.get("IDP_TABLE", "idp-documents"),
    "FUNCTION": os.environ.get("IDP_FUNCTION", "idp-process-document"),
    "DLQ": os.environ.get("IDP_DLQ", "idp-failed-documents"),
    "MODEL_PROFILE_ID": profile_id,
    "FOUNDATION_MODEL_ID": profile_id.split(".", 1)[1],             # anthropic.claude-haiku-4-5-...
}
text = Template((ROOT / "infra" / "manual" / "lambda-permissions.template.json").read_text()).substitute(values)
json.loads(text)  # fail loudly if the result is not valid JSON
sys.stdout.write(text)
