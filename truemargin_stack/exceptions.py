"""Day 21: the exception inbox people work from.

    Cognito user pool (groups buyer, ops, ap_clerk, controller; nobody signs themselves up)
    Ops API: HTTP API with a Cognito JWT authorizer on every route -> exceptions_api Lambda
    Web inbox: static files in a private bucket behind CloudFront (origin access control)
    Aging: an hourly schedule in New York business hours -> exception_aging Lambda
           -> CloudWatch metrics TrueMargin/Exceptions, an alarm on breached SLAs -> SNS topic

The first API (day 1) stays IAM-signed for machines. People get their own API with their own
authorizer, so a stolen user token can never call the PO or shipment endpoints, and a role check
in a Lambda never has to tell a machine from a person.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_authorizers as authz
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cloudfront_origins as origins
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as subs
from constructs import Construct

from lambdas.exception_aging.handler import NAMESPACE
from truemargin.exceptions.taxonomy import ROLES

WEB_DIR = Path(__file__).resolve().parents[1] / "web" / "inbox"
# 13:00-22:00 UTC on weekdays covers 9:00-17:00 New York in both summer (UTC-4) and winter (UTC-5).
AGING_SCHEDULE = {"minute": "0", "hour": "13-22", "week_day": "MON-FRI"}


class ExceptionInbox(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function],
                 alarm_email: str | None = None) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)

        # ---- people ------------------------------------------------------------------------
        self.users = cognito.UserPool(
            self, "People",
            user_pool_name="truemargin-people",
            self_sign_up_enabled=False,                       # the controller adds people
            sign_in_aliases=cognito.SignInAliases(email=True),
            password_policy=cognito.PasswordPolicy(min_length=12),
            mfa=cognito.Mfa.REQUIRED,
            mfa_second_factor=cognito.MfaSecondFactor(otp=True, sms=False),
            account_recovery=cognito.AccountRecovery.EMAIL_ONLY,
            removal_policy=RemovalPolicy.RETAIN,
        )
        for role in ROLES:
            cognito.CfnUserPoolGroup(self, f"Group{role.title().replace('_', '')}",
                                     user_pool_id=self.users.user_pool_id, group_name=role,
                                     description=f"TrueMargin {role.replace('_', ' ')}")
        self.domain = self.users.add_domain("Domain", cognito_domain=cognito.CognitoDomainOptions(
            domain_prefix=f"truemargin-{stack.account}"))

        # ---- the web inbox ---------------------------------------------------------------------
        self.site = s3.Bucket(
            self, "Site",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=False,
        )
        headers = cloudfront.ResponseHeadersPolicy(
            self, "Headers",
            security_headers_behavior=cloudfront.ResponseSecurityHeadersBehavior(
                content_security_policy=cloudfront.ResponseHeadersContentSecurityPolicy(
                    content_security_policy="default-src 'self'; connect-src 'self' https://*.amazonaws.com "
                                            "https://*.amazoncognito.com; img-src 'self' data: blob:; "
                                            "frame-ancestors 'none'; object-src 'none'",
                    override=True),
                frame_options=cloudfront.ResponseHeadersFrameOptions(
                    frame_option=cloudfront.HeadersFrameOption.DENY, override=True),
                strict_transport_security=cloudfront.ResponseHeadersStrictTransportSecurity(
                    access_control_max_age=Duration.days(365), include_subdomains=True, override=True),
                content_type_options=cloudfront.ResponseHeadersContentTypeOptions(override=True),
                referrer_policy=cloudfront.ResponseHeadersReferrerPolicy(
                    referrer_policy=cloudfront.HeadersReferrerPolicy.NO_REFERRER, override=True)))
        self.cdn = cloudfront.Distribution(
            self, "Cdn",
            comment="TrueMargin exception inbox",
            default_root_object="index.html",
            price_class=cloudfront.PriceClass.PRICE_CLASS_100,
            default_behavior=cloudfront.BehaviorOptions(
                origin=origins.S3BucketOrigin.with_origin_access_control(self.site),
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                response_headers_policy=headers,
                cache_policy=cloudfront.CachePolicy.CACHING_OPTIMIZED),
        )
        site_url = f"https://{self.cdn.distribution_domain_name}"

        self.client = self.users.add_client(
            "Inbox",
            user_pool_client_name="truemargin-inbox",
            generate_secret=False,                              # a browser app: code flow with PKCE
            auth_flows=cognito.AuthFlow(user_srp=True),
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(authorization_code_grant=True),
                scopes=[cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE],
                callback_urls=[f"{site_url}/"], logout_urls=[f"{site_url}/"]),
            access_token_validity=Duration.hours(1),
            id_token_validity=Duration.hours(1),
            refresh_token_validity=Duration.hours(12),
            prevent_user_existence_errors=True,
        )

        # ---- the API -------------------------------------------------------------------------
        self.api_fn = fn("ExceptionsApi", "exceptions_api", timeout_s=30)
        self.api = apigw.HttpApi(
            self, "Api", api_name="truemargin-ops-api",
            default_authorizer=authz.HttpUserPoolAuthorizer("People", self.users,
                                                            user_pool_clients=[self.client]),
            cors_preflight=apigw.CorsPreflightOptions(
                allow_origins=[site_url], allow_methods=[apigw.CorsHttpMethod.GET, apigw.CorsHttpMethod.POST],
                allow_headers=["authorization", "content-type"], max_age=Duration.hours(1)),
        )
        api_int = integ.HttpLambdaIntegration("ExceptionsIntegration", self.api_fn)
        for path, method in (("/me", "GET"), ("/exception-types", "GET"), ("/exceptions", "GET"),
                             ("/exceptions/{id}", "GET"), ("/exceptions/{id}/events", "POST")):
            self.api.add_routes(path=path, methods=[apigw.HttpMethod(method)], integration=api_int)

        s3deploy.BucketDeployment(
            self, "Web",
            destination_bucket=self.site,
            sources=[s3deploy.Source.asset(str(WEB_DIR)),
                     s3deploy.Source.json_data("config.json", {
                         "apiUrl": self.api.api_endpoint,
                         "authDomain": self.domain.base_url(),
                         "clientId": self.client.user_pool_client_id,
                         "redirectUri": f"{site_url}/",
                     })],
            distribution=self.cdn,
            distribution_paths=["/index.html", "/config.json", "/app.js", "/app.css"],
            memory_limit=256,
        )

        # ---- aging -------------------------------------------------------------------------------
        self.aging_fn = fn("ExceptionAging", "exception_aging", timeout_s=120,
                           env={"METRIC_NAMESPACE": NAMESPACE})
        self.aging_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"], resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": NAMESPACE}}))
        events.Rule(self, "AgingSchedule", rule_name="truemargin-exception-aging",
                    schedule=events.Schedule.cron(**AGING_SCHEDULE),
                    targets=[targets.LambdaFunction(self.aging_fn, retry_attempts=0)])

        self.escalations = sns.Topic(self, "Escalations", topic_name="truemargin-exception-escalations",
                                     enforce_ssl=True)
        if alarm_email:
            self.escalations.add_subscription(subs.EmailSubscription(alarm_email))
        breached = cw.Alarm(
            self, "Breached",
            alarm_name="truemargin-exceptions-past-sla",
            alarm_description="An exception is past its SLA. The controller owns it until its owner acts.",
            metric=cw.Metric(namespace=NAMESPACE, metric_name="Breached", statistic="Maximum",
                             period=Duration.hours(1)),
            threshold=0, comparison_operator=cw.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,   # no data outside business hours
        )
        breached.add_alarm_action(cw_actions.SnsAction(self.escalations))

        CfnOutput(stack, "InboxUrl", value=site_url)
        CfnOutput(stack, "OpsApiUrl", value=self.api.api_endpoint)
        CfnOutput(stack, "UserPoolId", value=self.users.user_pool_id)
