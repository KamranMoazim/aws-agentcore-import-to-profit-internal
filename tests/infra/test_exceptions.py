"""Day 21 infrastructure: people sign in through Cognito, the inbox is private behind CloudFront,
the API checks a JWT on every route, and aging runs only in business hours."""
from aws_cdk.assertions import Match

from tests.infra.test_stacks import _role_actions, resources, templates

DATA_API = {"rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement", "rds-data:BeginTransaction",
            "rds-data:CommitTransaction", "rds-data:RollbackTransaction",
            "secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret", "kms:Decrypt"}


def app():
    return templates()[1]


def _ops_api_id(tpl):
    return next(k for k, r in tpl.to_json()["Resources"].items()
                if r["Type"] == "AWS::ApiGatewayV2::Api" and r["Properties"]["Name"] == "truemargin-ops-api")


def test_people_are_added_by_the_controller_and_need_a_second_factor():
    app().has_resource_properties("AWS::Cognito::UserPool", {
        "UserPoolName": "truemargin-people",
        "AdminCreateUserConfig": {"AllowAdminCreateUserOnly": True},
        "MfaConfiguration": "ON",
        "EnabledMfas": ["SOFTWARE_TOKEN_MFA"],
        "Policies": {"PasswordPolicy": Match.object_like({"MinimumLength": 12})},
    })


def test_one_group_per_role():
    groups = sorted(g["GroupName"] for g in resources(app(), "AWS::Cognito::UserPoolGroup"))
    assert groups == ["ap_clerk", "buyer", "controller", "ops"]


def test_the_browser_client_has_no_secret_and_uses_the_code_flow():
    app().has_resource_properties("AWS::Cognito::UserPoolClient", {
        "ClientName": "truemargin-inbox", "GenerateSecret": False,
        "AllowedOAuthFlows": ["code"], "AllowedOAuthFlowsUserPoolClient": True,
        "PreventUserExistenceErrors": "ENABLED",
    })


def test_every_ops_route_checks_a_cognito_jwt():
    tpl = app()
    api = _ops_api_id(tpl)
    routes = [r for r in resources(tpl, "AWS::ApiGatewayV2::Route") if r["ApiId"] == {"Ref": api}]
    assert sorted(r["RouteKey"] for r in routes) == [
        "GET /exception-types", "GET /exceptions", "GET /exceptions/{id}",
        "GET /exceptions/{id}/approval", "GET /exceptions/{id}/decisions",  # days 24 and 22
        "GET /exceptions/{id}/letters", "GET /me", "POST /exceptions/{id}/approval",  # days 25 and 24
        "POST /exceptions/{id}/events", "POST /exceptions/{id}/letters", "POST /exceptions/{id}/triage",
        "POST /letters/{id}/reject", "POST /letters/{id}/send"]  # day 25
    assert all(r["AuthorizationType"] == "JWT" for r in routes)
    tpl.has_resource_properties("AWS::ApiGatewayV2::Authorizer", {
        "ApiId": {"Ref": api}, "AuthorizerType": "JWT",
        "IdentitySource": ["$request.header.Authorization"]})


def test_cors_allows_only_the_inbox_site():
    tpl = app()
    api = tpl.to_json()["Resources"][_ops_api_id(tpl)]["Properties"]
    origins = api["CorsConfiguration"]["AllowOrigins"]
    assert len(origins) == 1 and "Fn::Join" in origins[0]
    assert api["CorsConfiguration"]["AllowMethods"] == ["GET", "POST"]


def test_the_site_bucket_is_private_and_read_by_cloudfront_only():
    tpl = app()
    tpl.has_resource_properties("AWS::CloudFront::OriginAccessControl", {
        "OriginAccessControlConfig": Match.object_like({"OriginAccessControlOriginType": "s3",
                                                        "SigningBehavior": "always"})})
    tpl.has_resource_properties("AWS::CloudFront::Distribution", {"DistributionConfig": Match.object_like({
        "DefaultRootObject": "index.html",
        "DefaultCacheBehavior": Match.object_like({"ViewerProtocolPolicy": "redirect-to-https"})})})
    statements = [s for bp in resources(tpl, "AWS::S3::BucketPolicy") for s in bp["PolicyDocument"]["Statement"]
                  if s.get("Principal") == {"Service": "cloudfront.amazonaws.com"}]
    assert statements and all(s["Action"] == "s3:GetObject" for s in statements)


def test_the_page_cannot_be_framed_or_load_scripts_from_elsewhere():
    pol = resources(app(), "AWS::CloudFront::ResponseHeadersPolicy")[0]["ResponseHeadersPolicyConfig"]
    sec = pol["SecurityHeadersConfig"]
    assert sec["FrameOptions"]["FrameOption"] == "DENY"
    csp = sec["ContentSecurityPolicy"]["ContentSecurityPolicy"]
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp


def test_the_web_app_gets_its_config_at_deploy():
    app().has_resource_properties("Custom::CDKBucketDeployment", {
        "DistributionPaths": Match.array_with(["/config.json"])})


def test_aging_runs_hourly_on_weekdays_in_new_york_office_hours():
    app().has_resource_properties("AWS::Events::Rule", {
        "Name": "truemargin-exception-aging", "ScheduleExpression": "cron(0 13-22 ? * MON-FRI *)"})


def test_the_api_reaches_the_database_and_nothing_else():
    assert _role_actions(app(), "truemargin-exceptions-api") == DATA_API


def test_aging_may_write_metrics_only_to_its_namespace():
    assert _role_actions(app(), "truemargin-exception-aging") == DATA_API | {"cloudwatch:PutMetricData"}
    tpl = app().to_json()
    fn = next(r for r in tpl["Resources"].values() if r["Type"] == "AWS::Lambda::Function"
              and r["Properties"].get("FunctionName") == "truemargin-exception-aging")
    role = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    stmts = [st for r in tpl["Resources"].values()
             if r["Type"] == "AWS::IAM::Policy" and {"Ref": role} in r["Properties"]["Roles"]
             for st in r["Properties"]["PolicyDocument"]["Statement"] if st["Action"] == "cloudwatch:PutMetricData"]
    assert len(stmts) == 1
    assert stmts[0]["Condition"] == {"StringEquals": {"cloudwatch:namespace": "TrueMargin/Exceptions"}}


def test_a_breached_sla_alarms_to_the_escalation_topic():
    app().has_resource_properties("AWS::CloudWatch::Alarm", {
        "AlarmName": "truemargin-exceptions-past-sla", "MetricName": "Breached",
        "Namespace": "TrueMargin/Exceptions", "Threshold": 0, "TreatMissingData": "notBreaching",
        "AlarmActions": [{"Ref": Match.string_like_regexp("Escalations")}]})
