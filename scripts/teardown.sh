#!/usr/bin/env bash
# Remove every AWS resource created by the old MANUAL deployment (infra/manual/).
# The system is now built with CDK: use scripts/cdk_destroy.sh instead. Kept for reference only.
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
DLQ="${IDP_DLQ:-idp-failed-documents}"
AUDIT="${IDP_AUDIT_TABLE:-idp-audit}"
DASHBOARD="${IDP_DASHBOARD:-idp-pipeline}"

echo "This will permanently delete, in $REGION:"
echo "  S3 bucket        $BUCKET (and every object in it)"
echo "  DynamoDB table   $TABLE"
echo "  Lambda function  $FUNCTION and its log group /aws/lambda/$FUNCTION"
echo "  IAM role         $ROLE (and its inline policy)"
echo "  SQS queue        $DLQ (dead-letter queue, with any failed events in it)"
echo "  DynamoDB table   $AUDIT (audit log of human decisions)"
echo "  Dashboard        $DASHBOARD"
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
Q_URL=$(aws sqs get-queue-url --queue-name "$DLQ" --region "$REGION" --query QueueUrl --output text 2>/dev/null) \
  && aws sqs delete-queue --queue-url "$Q_URL" --region "$REGION" && echo "deleted queue"
aws dynamodb delete-table --table-name "$AUDIT" --region "$REGION" >/dev/null && echo "deleted audit table"
aws cloudwatch delete-dashboards --dashboard-names "$DASHBOARD" --region "$REGION" && echo "deleted dashboard"
echo "Teardown finished. Check the AWS console (filter by tag project=idp) for anything left."
