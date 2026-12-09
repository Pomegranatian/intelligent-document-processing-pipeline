#!/usr/bin/env bash
# Remove the whole CDK-built system (IdpStack) with one command.
#   1. `cdk destroy` deletes every resource in the stack; the bucket is emptied first (auto-delete).
#      This permanently deletes all uploaded documents, Textract outputs, records and audit entries.
#   2. Deletes the log groups of CDK's own helper functions (/aws/lambda/IdpStack-*). Lambda creates
#      those on first run, outside the stack, so `cdk destroy` cannot see them.
# The CDK bootstrap stack (CDKToolkit) is kept; it is shared by all CDK apps in this account/region.
set -euo pipefail
cd "$(dirname "$0")/../infra"
REGION="${AWS_REGION:-us-east-1}"
CDK_VERSION="2.1149.0"

PATH="$PWD/../.venv/bin:$PATH" npx --yes "aws-cdk@$CDK_VERSION" destroy "$@"

if aws cloudformation describe-stacks --stack-name IdpStack --region "$REGION" >/dev/null 2>&1; then
  echo "IdpStack still exists (destroy cancelled or failed); helper log groups left in place."
  exit 1
fi
for g in $(aws logs describe-log-groups --log-group-name-prefix /aws/lambda/IdpStack- --region "$REGION" \
             --query 'logGroups[].logGroupName' --output text); do
  aws logs delete-log-group --log-group-name "$g" --region "$REGION" && echo "deleted leftover log group $g"
done
echo "IdpStack removed. Check the AWS console (filter by tag project=idp): only CDKToolkit should remain."
