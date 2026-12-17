"""Day 30: the monthly evidence pack, in a stack of its own (the app stack is near CloudFormation's
500-resource limit, and evidence should outlive any redeploy of the app).

  Evidence bucket (S3)       Object Lock in COMPLIANCE mode with a default retention (7 years by
                             default), versioned, encrypted with its own KMS key, TLS only, and a
                             bucket policy that denies every delete and every way around the lock
                             to every principal. Nobody, the account root included, can delete or
                             overwrite a pack before its retention ends.
  Pack writer (Lambda)       on the 1st of each month: checks the decision log's hash chain,
                             runs the month-end checklist, builds the pack, writes it once
  Schedule (EventBridge)     cron(0 7 1 * ? *), 07:00 UTC on the 1st

Context:
  -c evidence_retention_days=N   default 2557 (7 years). A trial deploy in a sandbox account should
                                 pass 1: COMPLIANCE retention cannot be shortened or removed, and
                                 the bucket cannot be deleted while it holds a locked object.
"""
from __future__ import annotations

from aws_cdk import Duration, RemovalPolicy, Stack
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from constructs import Construct

from truemargin_stack.agent_switch import APP_NAME, ENV_NAME, PROFILE_NAME
from truemargin_stack.app_stack import grant_data_api
from truemargin_stack.bundle import lambda_code
from truemargin_stack.data_stack import DB_NAME, DataStack

SHARED = ("truemargin", "db", "config", "policies", "evals")
RETENTION_DAYS = 2557            # 7 years: past CBP's 5 (19 CFR 163.4) and the IRS's usual 3 to 7 [confirm]
PREFIX = "packs/"
SCHEDULE = "cron(0 7 1 * ? *)"
# Every way to remove, shorten or step around the lock. Denied to everyone, in the bucket policy.
NO_ONE_MAY = ("s3:DeleteObject", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention",
              "s3:PutObjectRetention", "s3:PutBucketObjectLockConfiguration", "s3:PutLifecycleConfiguration",
              "s3:DeleteBucket")


class EvidenceStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, data: DataStack, **kwargs) -> None:
        super().__init__(scope, cid, **kwargs)
        days = int(self.node.try_get_context("evidence_retention_days") or RETENTION_DAYS)

        self.key = kms.Key(self, "EvidenceKey", alias="alias/truemargin-evidence", enable_key_rotation=True,
                           description="Day 30: the monthly evidence packs", removal_policy=RemovalPolicy.RETAIN)
        self.bucket = s3.Bucket(
            self, "EvidenceBucket", object_lock_enabled=True,
            object_lock_default_retention=s3.ObjectLockRetention.compliance(Duration.days(days)),
            versioned=True, encryption=s3.BucketEncryption.KMS, encryption_key=self.key, bucket_key_enabled=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL, enforce_ssl=True, minimum_tls_version=1.2,
            object_ownership=s3.ObjectOwnership.BUCKET_OWNER_ENFORCED, removal_policy=RemovalPolicy.RETAIN)
        self.bucket.add_to_resource_policy(iam.PolicyStatement(
            sid="NoDeleteForAnyone", effect=iam.Effect.DENY, principals=[iam.AnyPrincipal()],
            actions=list(NO_ONE_MAY), resources=[self.bucket.bucket_arn, self.bucket.arn_for_objects("*")]))

        self.fn = lambda_.Function(
            self, "EvidencePack", function_name="truemargin-evidence-pack", runtime=lambda_.Runtime.PYTHON_3_13,
            architecture=lambda_.Architecture.ARM_64, handler="handler.handler",
            code=lambda_code("evidence_pack", SHARED), timeout=Duration.minutes(5), memory_size=512,
            description="Day 30: check the decision log, run the month-end checklist, write the evidence pack once",
            environment={"CLUSTER_ARN": data.cluster.cluster_arn, "SECRET_ARN": data.secret.secret_arn,
                         "DB_NAME": DB_NAME, "EVIDENCE_BUCKET": self.bucket.bucket_name,
                         "SWITCH_APP": APP_NAME, "SWITCH_ENV": ENV_NAME, "SWITCH_PROFILE": PROFILE_NAME},
            log_group=logs.LogGroup(self, "EvidencePackLogs", retention=logs.RetentionDays.ONE_MONTH,
                                    removal_policy=RemovalPolicy.DESTROY))
        grant_data_api(self.fn, data)
        objects = self.bucket.arn_for_objects(f"{PREFIX}*")
        self.fn.add_to_role_policy(iam.PolicyStatement(actions=["s3:PutObject", "s3:GetObject"], resources=[objects]))
        # Without ListBucket, HeadObject on a missing key is a 403, not a 404: the write-once check needs it.
        self.fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:ListBucket"], resources=[self.bucket.bucket_arn],
            conditions={"StringLike": {"s3:prefix": [f"{PREFIX}*"]}}))
        self.fn.add_to_role_policy(iam.PolicyStatement(
            actions=["kms:GenerateDataKey", "kms:Decrypt"], resources=[self.key.key_arn]))
        app = f"arn:aws:appconfig:{self.region}:{self.account}:application/*"
        self.fn.add_to_role_policy(iam.PolicyStatement(actions=["appconfig:ListApplications"], resources=["*"]))
        self.fn.add_to_role_policy(iam.PolicyStatement(
            actions=["appconfig:ListEnvironments", "appconfig:ListConfigurationProfiles", "appconfig:ListDeployments",
                     "appconfig:GetHostedConfigurationVersion"],
            resources=[app, f"{app}/environment/*", f"{app}/configurationprofile/*",
                       f"{app}/configurationprofile/*/hostedconfigurationversion/*"]))

        events.Rule(self, "Monthly", rule_name="truemargin-evidence-monthly",
                    description="Day 30: last month's evidence pack, on the 1st",
                    schedule=events.Schedule.expression(SCHEDULE),
                    targets=[targets.LambdaFunction(self.fn, retry_attempts=2)])
