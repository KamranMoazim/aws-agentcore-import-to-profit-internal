"""Day 1 infrastructure, checked on the synthesized CloudFormation."""
from functools import lru_cache

import aws_cdk as cdk
from aws_cdk.assertions import Match, Template

from truemargin_stack.app_stack import AppStack
from truemargin_stack.data_stack import DataStack


@lru_cache(maxsize=1)
def templates():
    app = cdk.App()
    env = cdk.Environment(account="111122223333", region="us-east-1")
    data = DataStack(app, "TrueMarginData", env=env)
    appstack = AppStack(app, "TrueMarginApp", data=data, env=env)
    return Template.from_stack(data), Template.from_stack(appstack)


def resources(tpl, kind):
    return [r["Properties"] for r in tpl.to_json()["Resources"].values() if r["Type"] == kind]


def test_no_nat_gateway_and_no_internet_route():
    data, app = templates()
    data.resource_count_is("AWS::EC2::NatGateway", 0)
    data.resource_count_is("AWS::EC2::InternetGateway", 0)
    for subnet in resources(data, "AWS::EC2::Subnet"):
        assert subnet["MapPublicIpOnLaunch"] is False


def test_aurora_scales_to_zero_and_has_the_data_api():
    data, _ = templates()
    data.has_resource_properties("AWS::RDS::DBCluster", {
        "Engine": "aurora-postgresql",
        "ServerlessV2ScalingConfiguration": {"MinCapacity": 0, "MaxCapacity": 4, "SecondsUntilAutoPause": 600},
        "EnableHttpEndpoint": True,
        "StorageEncrypted": True,
        "KmsKeyId": Match.any_value(),
    })
    data.has_resource_properties("AWS::RDS::DBInstance", {"DBInstanceClass": "db.serverless"})


def test_key_rotates_and_secret_is_encrypted_with_it():
    data, _ = templates()
    data.has_resource_properties("AWS::KMS::Key", {"EnableKeyRotation": True})
    data.has_resource_properties("AWS::SecretsManager::Secret", {"KmsKeyId": Match.any_value()})


def test_lambdas_are_arm64_python313_and_outside_the_vpc():
    _, app = templates()
    fns = [f for f in resources(app, "AWS::Lambda::Function") if f.get("FunctionName", "").startswith("truemargin-")]
    assert {f["FunctionName"] for f in fns} == {
        "truemargin-migrate", "truemargin-po-api", "truemargin-doc-intake", "truemargin-doc-extract-start",
        "truemargin-doc-extract-check", "truemargin-doc-extract-failed", "truemargin-doc-normalize",
        "truemargin-doc-crosscheck", "truemargin-shipment-api", "truemargin-item-match", "truemargin-item-api",
        "truemargin-doc-flags", "truemargin-reviewer-tools",
        "truemargin-ledger-api", "truemargin-cin7-poll", "truemargin-receiving-api",
        "truemargin-posting", "truemargin-exceptions-api", "truemargin-exception-aging",
        "truemargin-container-flow", "truemargin-t49-webhook", "truemargin-t49-poll", "truemargin-tracking-api",
        "truemargin-fx-rates", "truemargin-fx-revalue",
        "truemargin-match-on-receipt", "truemargin-match-api",
        "truemargin-delay-impact", "truemargin-delay-api",
        "truemargin-sales", "truemargin-qbo-sync",
        "truemargin-triage-read", "truemargin-triage-propose", "truemargin-triage-worker", "truemargin-triage-api",
        "truemargin-duty-estimate", "truemargin-hts-sync", "truemargin-duty-api",
        "truemargin-sales",
        "truemargin-debit-note", "truemargin-debit-note-api",
        "truemargin-freight-accrual", "truemargin-freight-api",
        "truemargin-landed-cost", "truemargin-landed-cost-api",
        "truemargin-wac", "truemargin-wac-api",
        "truemargin-stock-recon", "truemargin-stock-recon-api",
        "truemargin-triage-resolve",
        "truemargin-approval-flow",
        "truemargin-approvals-api",
        "truemargin-ops-kpis"}  # day 25's functions sit in its nested stack (tests/infra/test_comms.py)
    for f in fns:
        assert f["Runtime"] == "python3.13"
        assert f["Architectures"] == ["arm64"]
        assert "VpcConfig" not in f


def _role_actions(app, fn_name):
    tpl = app.to_json()
    fn = next(r for r in tpl["Resources"].values()
              if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("FunctionName") == fn_name)
    role = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    actions = set()
    for r in tpl["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role} in r["Properties"]["Roles"]:
            for st in r["Properties"]["PolicyDocument"]["Statement"]:
                acts = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
                actions.update(acts)
    return actions


def test_po_api_can_use_the_data_api_and_nothing_else():
    _, app = templates()
    assert _role_actions(app, "truemargin-po-api") == {
        "rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement", "rds-data:BeginTransaction",
        "rds-data:CommitTransaction", "rds-data:RollbackTransaction",
        "secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret", "kms:Decrypt",
    }


def test_kms_decrypt_only_through_secrets_manager():
    _, app = templates()
    stmts = [st for r in app.to_json()["Resources"].values() if r["Type"] == "AWS::IAM::Policy"
             for st in r["Properties"]["PolicyDocument"]["Statement"] if st["Action"] == "kms:Decrypt"]
    assert stmts and all("kms:ViaService" in st["Condition"]["StringEquals"] for st in stmts)


# Terminal49 can't sign an AWS request; its webhook is checked by HMAC in the handler (ADR 0006).
SIGNED_BY_SENDER = {"POST /webhooks/terminal49"}


def test_every_route_needs_iam_auth():
    _, app = templates()
    api_id = next(k for k, r in app.to_json()["Resources"].items()
                  if r["Type"] == "AWS::ApiGatewayV2::Api" and r["Properties"]["Name"] == "truemargin-api")
    routes = [r for r in resources(app, "AWS::ApiGatewayV2::Route") if r["ApiId"] == {"Ref": api_id}]
    assert sorted(r["RouteKey"] for r in routes) == sorted([
        "GET /purchase-orders/{poNumber}", "GET /shipments/{shipmentRef}", "POST /purchase-orders", "POST /shipments",
        "GET /item-matches", "POST /item-matches", "POST /sku-mappings", "POST /sku-mappings/rejections",
        "POST /sku-mappings/retire",
        "POST /journal-entries", "GET /journal-entries/{entryId}", "POST /journal-entries/{entryId}/reversals",
        "GET /trial-balance",
        "GET /receiving/{shipmentRef}",
        "POST /webhooks/terminal49", "PUT /shipments/{shipmentRef}/bills", "POST /shipments/{shipmentRef}/containers",
        "GET /shipments/{shipmentRef}/tracking",
        "GET /matches/{poNumber}", "POST /matches/{poNumber}",
        "GET /shipments/{shipmentRef}/delays", "POST /delay-impacts/{impactId}/review",
        "GET /shipments/{shipmentRef}/duty", "POST /shipments/{shipmentRef}/duty-estimates", "PUT /skus/{sku}/hts",
        "GET /debit-notes/{noteNumber}", "POST /debit-notes/{noteNumber}/decision",
        "GET /suppliers/{supplierCode}/credit",
        "PUT /freight-quotes/{quoteRef}", "POST /shipments/{shipmentRef}/freight-estimate",
        "GET /shipments/{shipmentRef}/costs",
        "GET /shipments/{shipmentRef}/landed-cost", "POST /shipments/{shipmentRef}/landed-cost",
        "GET /skus/{sku}/landed-cost",
        "GET /inventory/{sku}/cost",
        "GET /inventory/reconciliation/{date}", "GET /inventory/{sku}/reorder"])
    assert all(r["AuthorizationType"] == "AWS_IAM" for r in routes if r["RouteKey"] not in SIGNED_BY_SENDER)
    assert all(r.get("AuthorizationType", "NONE") == "NONE" for r in routes if r["RouteKey"] in SIGNED_BY_SENDER)


def test_migrations_rerun_when_a_file_changes():
    from db import migrate
    _, app = templates()
    app.has_resource_properties("AWS::CloudFormation::CustomResource", {"Checksum": migrate.checksum_all()})


def test_inbox_bucket_is_private_versioned_and_tls_only():
    _, app = templates()
    app.has_resource_properties("AWS::S3::Bucket", {
        "PublicAccessBlockConfiguration": {"BlockPublicAcls": True, "BlockPublicPolicy": True,
                                           "IgnorePublicAcls": True, "RestrictPublicBuckets": True},
        "VersioningConfiguration": {"Status": "Enabled"},
    })
    # CDK turns EventBridge notifications on through its bucket-notifications custom resource.
    app.has_resource_properties("Custom::S3BucketNotifications", {
        "NotificationConfiguration": {"EventBridgeConfiguration": {}}})
    for bp in resources(app, "AWS::S3::BucketPolicy"):
        policy = bp["PolicyDocument"]["Statement"]
        assert any(s["Effect"] == "Deny" and s["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
                   for s in policy)


def test_logs_are_kept_one_week():
    _, app = templates()
    for lg in resources(app, "AWS::Logs::LogGroup"):
        assert lg["RetentionInDays"] == 7
