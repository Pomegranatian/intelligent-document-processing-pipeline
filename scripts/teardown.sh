#!/usr/bin/env bash
# Remove every AWS resource created by the manual (week 1) deployment.
# Week 2 replaces this with `cdk destroy`.
# It lists what it will delete and asks for confirmation. Deleting the bucket deletes all uploaded
# documents and Textract outputs in it; this cannot be undone.
set -uo pipefail
cd "$(dirname "$0")/.."
set -a; [ -f .env ] && . ./.env; set +a

REGION="${AWS_REGION:-us-east-1}"
BUCKET="${IDP_BUCKET:?IDP_BUCKET not set in .env}"
TABLE="${IDP_TABLE:-idp-documents}"
FUNCTION="${IDP_FUNCTION:-idp-process-document}"
ROLE="${IDP_ROLE:-idp-process-document-role}"

echo "This will permanently delete, in $REGION:"
echo "  S3 bucket        $BUCKET (and every object in it)"
echo "  DynamoDB table   $TABLE"
echo "  Lambda function  $FUNCTION and its log group /aws/lambda/$FUNCTION"
echo "  IAM role         $ROLE (and its inline policy)"
read -r -p "Type 'delete' to continue: " answer
[ "$answer" = "delete" ] || { echo "Aborted."; exit 1; }

aws s3api put-bucket-notification-configuration --bucket "$BUCKET" \
  --notification-configuration '{}' --region "$REGION" 2>/dev/null && echo "removed S3 trigger"
aws lambda delete-function --function-name "$FUNCTION" --region "$REGION" && echo "deleted Lambda"
aws logs delete-log-group --log-group-name "/aws/lambda/$FUNCTION" --region "$REGION" 2>/dev/null && echo "deleted log group"
aws iam delete-role-policy --role-name "$ROLE" --policy-name idp-lambda-permissions && echo "deleted role policy"
aws iam delete-role --role-name "$ROLE" && echo "deleted role"
aws dynamodb delete-table --table-name "$TABLE" --region "$REGION" >/dev/null && echo "deleted table"
aws s3 rb "s3://$BUCKET" --force --region "$REGION" && echo "deleted bucket"
echo "Teardown finished. Check the AWS console (filter by tag project=idp) for anything left."
