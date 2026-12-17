"""Data stack: the database and its key. Nothing here runs unless someone queries it.

- VPC with isolated subnets only: no NAT gateway, no internet route. Aurora lives here.
- Aurora PostgreSQL Serverless v2, minimum 0 ACU: it pauses after 10 idle minutes and
  costs only storage while paused. The first query after a pause waits ~15 s to resume.
- Data API on, so Lambdas reach the database over HTTPS with IAM and stay out of the VPC.
- One customer managed KMS key for storage and the master secret.
- Day 5: a second secret for truemargin_reader, the database role that can only SELECT. The
  migration custom resource gives the role this password; the reviewer agent's tools use it.
"""
from __future__ import annotations

from aws_cdk import Duration, RemovalPolicy, Stack
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_kms as kms
from aws_cdk import aws_rds as rds
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

DB_NAME = "truemargin"


class DataStack(Stack):
    def __init__(self, scope: Construct, cid: str, **kwargs) -> None:
        super().__init__(scope, cid, **kwargs)

        self.key = kms.Key(self, "DataKey", alias="alias/truemargin-data", enable_key_rotation=True,
                           removal_policy=RemovalPolicy.RETAIN)

        self.vpc = ec2.Vpc(
            self, "Vpc", max_azs=2, nat_gateways=0,
            subnet_configuration=[ec2.SubnetConfiguration(
                name="db", subnet_type=ec2.SubnetType.PRIVATE_ISOLATED, cidr_mask=24)],
        )

        self.cluster = rds.DatabaseCluster(
            self, "Aurora",
            engine=rds.DatabaseClusterEngine.aurora_postgres(version=rds.AuroraPostgresEngineVersion.VER_16_6),
            writer=rds.ClusterInstance.serverless_v2("writer"),
            serverless_v2_min_capacity=0,
            serverless_v2_max_capacity=4,
            serverless_v2_auto_pause_duration=Duration.minutes(10),
            enable_data_api=True,
            default_database_name=DB_NAME,
            credentials=rds.Credentials.from_generated_secret("truemargin_admin", encryption_key=self.key),
            storage_encrypted=True,
            storage_encryption_key=self.key,
            vpc=self.vpc,
            vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_ISOLATED),
            backup=rds.BackupProps(retention=Duration.days(7)),
            deletion_protection=False,
            removal_policy=RemovalPolicy.SNAPSHOT,
            iam_authentication=True,
        )
        self.secret = self.cluster.secret

        # Letters and digits only: db/roles.py puts it into ALTER ROLE, which takes no parameters.
        self.reader_secret = secretsmanager.Secret(
            self, "ReaderSecret", secret_name="truemargin/db/reader", encryption_key=self.key,
            description="truemargin_reader: SELECT only, used by the reviewer agent's tools",
            generate_secret_string=secretsmanager.SecretStringGenerator(
                secret_string_template='{"username": "truemargin_reader"}', generate_string_key="password",
                exclude_punctuation=True, include_space=False, password_length=32),
            removal_policy=RemovalPolicy.DESTROY)
