"""App stack, day 1: document inbox, schema migrations, and the PO API."""
from __future__ import annotations

from aws_cdk import CustomResource, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_authorizers as authz
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import custom_resources as cr
from constructs import Construct

from db import migrate
from truemargin_stack.bundle import lambda_code
from truemargin_stack.data_stack import DB_NAME, DataStack


class AppStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, data: DataStack, **kwargs) -> None:
        super().__init__(scope, cid, **kwargs)
        cluster, secret = data.cluster, data.secret

        # Supplier, forwarder and broker documents land here (SES inbound on day 2).
        self.inbox = s3.Bucket(
            self, "Inbox",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            versioned=True,
            event_bridge_enabled=True,
            removal_policy=RemovalPolicy.RETAIN,
            lifecycle_rules=[s3.LifecycleRule(noncurrent_version_expiration=Duration.days(90))],
        )

        db_env = {"CLUSTER_ARN": cluster.cluster_arn, "SECRET_ARN": secret.secret_arn, "DB_NAME": DB_NAME}

        def fn(name: str, handler_dir: str, timeout_s: int, memory: int = 256) -> lambda_.Function:
            f = lambda_.Function(
                self, name,
                function_name=f"truemargin-{handler_dir.replace('_', '-')}",
                runtime=lambda_.Runtime.PYTHON_3_13,
                architecture=lambda_.Architecture.ARM_64,
                handler="handler.handler",
                code=lambda_code(handler_dir),
                timeout=Duration.seconds(timeout_s),
                memory_size=memory,
                environment=db_env,
                log_group=logs.LogGroup(self, f"{name}Logs", retention=logs.RetentionDays.ONE_WEEK,
                                        removal_policy=RemovalPolicy.DESTROY),
            )
            grant_data_api(f, data)
            return f

        # Schema migrations, applied at deploy through the Data API.
        migrator = fn("Migrator", "migrate", timeout_s=600)
        provider = cr.Provider(self, "MigrationProvider", on_event_handler=migrator,
                               log_group=logs.LogGroup(self, "MigrationProviderLogs",
                                                       retention=logs.RetentionDays.ONE_WEEK,
                                                       removal_policy=RemovalPolicy.DESTROY))
        self.schema = CustomResource(self, "Schema", service_token=provider.service_token,
                                     properties={"Checksum": migrate.checksum_all()})

        # PO API: IAM-signed requests only (the back-office UI with Cognito comes on day 24).
        po_fn = fn("PoApi", "po_api", timeout_s=30)
        po_fn.node.add_dependency(self.schema)
        self.api = apigw.HttpApi(self, "Api", api_name="truemargin-api",
                                 default_authorizer=authz.HttpIamAuthorizer())
        po_int = integ.HttpLambdaIntegration("PoIntegration", po_fn)
        self.api.add_routes(path="/purchase-orders", methods=[apigw.HttpMethod.POST], integration=po_int)
        self.api.add_routes(path="/purchase-orders/{poNumber}", methods=[apigw.HttpMethod.GET], integration=po_int)


def grant_data_api(fn: lambda_.Function, data: DataStack) -> None:
    """Data API access written as identity policies in this stack.

    cluster.grant_data_api_access() would also edit the KMS key policy in the data stack to
    name this role, which makes the two stacks depend on each other. The key policy already
    lets account IAM policies grant use of the key, so the grant lives here instead, scoped
    to Secrets Manager calls.
    """
    fn.add_to_role_policy(iam.PolicyStatement(
        actions=["rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement",
                 "rds-data:BeginTransaction", "rds-data:CommitTransaction",
                 "rds-data:RollbackTransaction"],
        resources=[data.cluster.cluster_arn]))
    fn.add_to_role_policy(iam.PolicyStatement(
        actions=["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
        resources=[data.secret.secret_arn]))
    fn.add_to_role_policy(iam.PolicyStatement(
        actions=["kms:Decrypt"], resources=[data.key.key_arn],
        conditions={"StringEquals": {"kms:ViaService": f"secretsmanager.{Stack.of(fn).region}.amazonaws.com"}}))
