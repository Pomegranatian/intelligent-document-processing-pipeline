"""Fill in the two CDK permission templates with this account's values. Prints to build/; no AWS writes.

    python infra/cdk_permissions/render.py

- build/idp-dev-cdk.json   inline policy for the idp-dev user: run `cdk bootstrap`, assume the cdk-* roles
- build/idp-cfn-exec.json  customer-managed policy that CloudFormation uses when deploying IdpStack,
                           passed to `cdk bootstrap --cloudformation-execution-policies` instead of the
                           default AdministratorAccess
The account id comes from `aws sts get-caller-identity` (free, read-only) and is never committed.
"""
import json
import os
import subprocess
from pathlib import Path
from string import Template

ROOT = Path(__file__).resolve().parents[2]
values = {
    "ACCOUNT_ID": subprocess.check_output(
        ["aws", "sts", "get-caller-identity", "--query", "Account", "--output", "text"], text=True).strip(),
    "REGION": os.environ.get("AWS_REGION", "us-east-1"),
}
(ROOT / "build").mkdir(exist_ok=True)
for name in ("idp-dev-cdk", "idp-cfn-exec"):
    text = Template((Path(__file__).parent / f"{name}.template.json").read_text()).substitute(values)
    json.loads(text)
    (ROOT / "build" / f"{name}.json").write_text(text)
    print(f"wrote build/{name}.json")
