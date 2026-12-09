"""CDK app entry point. Run from infra/:

    uv run npx aws-cdk@2.1149.0 synth      # template only, no AWS calls (CI runs this)
    uv run npx aws-cdk@2.1149.0 diff       # compare with what is deployed (read-only)
    uv run npx aws-cdk@2.1149.0 deploy     # create / update everything (asks before IAM changes)
    uv run npx aws-cdk@2.1149.0 destroy    # delete everything, including the bucket's contents

Needs build/lambda.zip (scripts/build_lambda.sh). The Bedrock model id comes from the environment
or .env (BEDROCK_MODEL_ID), never from code. Account and region come from your AWS CLI profile at
deploy time; synth works without any credentials.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import aws_cdk as cdk
from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
from idp_stack import REPO_ROOT, IdpStack  # noqa: E402

load_dotenv(REPO_ROOT / ".env")
model = os.environ.get("BEDROCK_MODEL_ID")
if not model:
    sys.exit("BEDROCK_MODEL_ID is not set (see .env.example)")
lambda_zip = REPO_ROOT / "build" / "lambda.zip"
if not lambda_zip.exists():
    sys.exit("build/lambda.zip is missing: run scripts/build_lambda.sh first")

app = cdk.App()
IdpStack(
    app, "IdpStack",
    model_profile_id=model,
    lambda_zip=lambda_zip,
    env=cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
                        region=os.environ.get("AWS_REGION") or os.environ.get("CDK_DEFAULT_REGION") or "us-east-1"),
    description="Intelligent document processing pipeline (project=idp)",
)
app.synth()
