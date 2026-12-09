"""The whole IDP pipeline as one CDK stack (CDK = Python code that generates the CloudFormation
template AWS uses to create the resources).

Same resources and settings as the manual deployment (infra/manual/, scripts/teardown.sh):
- S3 bucket for uploads (public access blocked, SSE-S3, TLS only), name chosen by CloudFormation
- DynamoDB tables idp-documents and idp-audit (on-demand)
- Lambda idp-process-document (Python 3.12, 1 GB, 120 s) from the prebuilt build/lambda.zip
  (scripts/build_lambda.sh; no Docker needed), triggered by *.pdf uploads
- 1 async retry, events older than 1 h dropped, failures sent to the SQS queue idp-failed-documents
- least-privilege role: the same statements as infra/manual/lambda-permissions.template.json
- log group with 14-day retention, CloudWatch dashboard idp-pipeline
Everything is tagged project=idp and is deleted by `cdk destroy` (RemovalPolicy.DESTROY, and the
bucket empties itself first), so one command removes the whole system.
"""
from __future__ import annotations

import json
from pathlib import Path

from aws_cdk import (
    CfnOutput, Duration, RemovalPolicy, Stack, Tags,
    aws_cloudwatch as cloudwatch,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_lambda_destinations as destinations,
    aws_logs as logs,
    aws_s3 as s3,
    aws_s3_notifications as s3n,
    aws_sqs as sqs,
)
from constructs import Construct

REPO_ROOT = Path(__file__).resolve().parents[1]
FUNCTION_NAME = "idp-process-document"
BEDROCK_REGIONS = ["us-east-1", "us-east-2", "us-west-2"]  # where the US inference profile can route


class IdpStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, model_profile_id: str, lambda_zip: Path,
                 **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        Tags.of(self).add("project", "idp")

        bucket = s3.Bucket(
            self, "Documents",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,  # `cdk destroy` empties the bucket, then deletes it
        )
        documents = dynamodb.Table(
            self, "DocumentsTable", table_name="idp-documents",
            partition_key=dynamodb.Attribute(name="customer_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="doc_id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )
        audit = dynamodb.Table(  # written only by the review app (your own credentials), never by the Lambda
            self, "AuditTable", table_name="idp-audit",
            partition_key=dynamodb.Attribute(name="customer_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="audit_id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )
        dlq = sqs.Queue(
            self, "FailedDocuments", queue_name="idp-failed-documents",
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
        )
        log_group = logs.LogGroup(
            self, "FunctionLogs", log_group_name=f"/aws/lambda/{FUNCTION_NAME}",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY,
        )

        role = iam.Role(self, "FunctionRole", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
                        description="idp-process-document: least privilege (see infra/idp_stack.py)")
        foundation_model_id = model_profile_id.split(".", 1)[1]  # us.anthropic.x -> anthropic.x
        for sid, actions, resources in [
            ("WriteOwnLogs", ["logs:CreateLogStream", "logs:PutLogEvents"], [log_group.log_group_arn]),
            ("ReadUploadedPdfs", ["s3:GetObject"], [bucket.arn_for_objects("*.pdf")]),
            ("WriteAndReuseTextractOutputNextToUpload", ["s3:PutObject", "s3:GetObject"],
             [bucket.arn_for_objects("*.textract.json")]),
            ("TextractExpenseAndQueries", ["textract:AnalyzeExpense", "textract:AnalyzeDocument"], ["*"]),
            ("HaikuViaUsInferenceProfile", ["bedrock:InvokeModel"],
             [f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/{model_profile_id}"]
             + [f"arn:aws:bedrock:{r}::foundation-model/{foundation_model_id}" for r in BEDROCK_REGIONS]),
            ("OwnTableOnly", ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"], [documents.table_arn]),
        ]:  # sqs:SendMessage on the queue is added by the on_failure destination below
            role.add_to_policy(iam.PolicyStatement(sid=sid, actions=actions, resources=resources))

        fn = lambda_.Function(
            self, "ProcessDocument", function_name=FUNCTION_NAME,
            runtime=lambda_.Runtime.PYTHON_3_12,
            architecture=lambda_.Architecture.X86_64,
            handler="src.pipeline.lambda_handler.handler",
            code=lambda_.Code.from_asset(str(lambda_zip)),  # prebuilt by scripts/build_lambda.sh
            memory_size=1024,
            timeout=Duration.seconds(120),
            role=role,
            log_group=log_group,
            environment={"IDP_TABLE": documents.table_name, "BEDROCK_MODEL_ID": model_profile_id,
                         "IDP_DATA_DIR": "/tmp/idp"},
            retry_attempts=1,
            max_event_age=Duration.hours(1),
            on_failure=destinations.SqsDestination(dlq),
        )
        bucket.add_event_notification(s3.EventType.OBJECT_CREATED, s3n.LambdaDestination(fn),
                                      s3.NotificationKeyFilter(suffix=".pdf"))

        dashboard_body = (REPO_ROOT / "infra" / "manual" / "dashboard.json").read_text()
        json.loads(dashboard_body)  # fail at synth time, not deploy time, if the file is broken
        cloudwatch.CfnDashboard(self, "Dashboard", dashboard_name="idp-pipeline", dashboard_body=dashboard_body)

        CfnOutput(self, "BucketName", value=bucket.bucket_name, description="put this in .env as IDP_BUCKET")
        CfnOutput(self, "DocumentsTableName", value=documents.table_name)
        CfnOutput(self, "AuditTableName", value=audit.table_name)
        CfnOutput(self, "FunctionName", value=fn.function_name)
        CfnOutput(self, "DeadLetterQueueUrl", value=dlq.queue_url)
