"""Day 26: supplier payments, in a stack of their own.

Separate stack, separate API, separate database login, separate secret for the bank: the path
to money shares nothing with the rest of the app that an agent could ever be given.

  Payment API (IAM auth)         people prepare, approve, cancel, confirm wires, change and
                                 verify bank details
  Payments workflow (Step Fns)   submit, wait, check, announce released payments, repeat
  Bank function                  the only reader of the Mercury token; queues ACH approval
                                 requests and prepares wire instructions
  tm_payments database login     the only credentials that can write the payment tables
"""
from __future__ import annotations

import json

from aws_cdk import CustomResource, Duration, RemovalPolicy, Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_authorizers as authz
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_secretsmanager as sm
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from aws_cdk import custom_resources as cr
from constructs import Construct

from truemargin_stack.app_stack import grant_data_api
from truemargin_stack.bundle import lambda_code
from truemargin_stack.data_stack import DB_NAME, DataStack

SHARED = ("truemargin", "db", "integrations")
CHECK_EVERY = Duration.hours(1)
MAX_CHECKS = 72                    # three days of hourly checks, then the controller is told
SANDBOX_URL = "https://api-sandbox.mercury.com/api/v1"
ROUTES = (
    ("POST", "/payment-runs"),
    ("GET", "/payment-runs/{runRef}"),
    ("POST", "/payment-runs/{runRef}/approve"),
    ("POST", "/payment-runs/{runRef}/cancel"),
    ("POST", "/payment-requests/{requestId}/wire-sent"),
    ("POST", "/payees/{payeeCode}/accounts"),
    ("POST", "/payees/{payeeCode}/accounts/{version}/verify"),
    ("POST", "/payees/{payeeCode}/accounts/{version}/reject"),
)


class PaymentsStack(Stack):
    def __init__(self, scope: Construct, cid: str, *, data: DataStack, **kwargs) -> None:
        super().__init__(scope, cid, **kwargs)
        cluster = data.cluster
        mercury_url = self.node.try_get_context("mercury_base_url") or SANDBOX_URL

        # ---- secrets ---------------------------------------------------------------------------
        # The database login for the payment tables. Letters and digits only: the deploy sets it
        # with ALTER ROLE, which takes no bind parameters.
        self.db_secret = sm.Secret(
            self, "PaymentsDbSecret", secret_name="truemargin/payments-db", encryption_key=data.key,
            description="tm_payments login for the payment tables (Data API)",
            generate_secret_string=sm.SecretStringGenerator(
                secret_string_template=json.dumps({"username": "tm_payments"}), generate_string_key="password",
                exclude_punctuation=True, password_length=40))
        # The Mercury token: a custom token with the RequestSendMoney scope only. Replace the
        # generated placeholder with the sandbox token and account id before going live.
        self.mercury_secret = sm.Secret(
            self, "MercuryToken", secret_name="truemargin/mercury", encryption_key=data.key,
            description="Mercury API token (RequestSendMoney scope only) and account id",
            generate_secret_string=sm.SecretStringGenerator(
                secret_string_template=json.dumps({"accountId": "00000000-0000-0000-0000-000000000000"}),
                generate_string_key="token", exclude_punctuation=True))

        db_env = {"CLUSTER_ARN": cluster.cluster_arn, "SECRET_ARN": self.db_secret.secret_arn, "DB_NAME": DB_NAME}

        def fn(cid: str, handler_dir: str, name: str, timeout_s: int, env: dict, handler: str = "handler.handler"):
            return lambda_.Function(
                self, cid, function_name=f"truemargin-{name}", runtime=lambda_.Runtime.PYTHON_3_13,
                architecture=lambda_.Architecture.ARM_64, handler=handler,
                code=lambda_code(handler_dir, SHARED), timeout=Duration.seconds(timeout_s), memory_size=256,
                environment=env,
                log_group=logs.LogGroup(self, f"{cid}Logs", retention=logs.RetentionDays.ONE_WEEK,
                                        removal_policy=RemovalPolicy.DESTROY))

        def payments_db(f: lambda_.Function) -> None:
            f.add_to_role_policy(iam.PolicyStatement(
                actions=["rds-data:ExecuteStatement", "rds-data:BatchExecuteStatement", "rds-data:BeginTransaction",
                         "rds-data:CommitTransaction", "rds-data:RollbackTransaction"],
                resources=[cluster.cluster_arn]))
            read_secret(f, self.db_secret)

        def read_secret(f: lambda_.Function, secret: sm.Secret) -> None:
            f.add_to_role_policy(iam.PolicyStatement(
                actions=["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
                resources=[secret.secret_arn]))
            f.add_to_role_policy(iam.PolicyStatement(
                actions=["kms:Decrypt"], resources=[data.key.key_arn],
                conditions={"StringEquals": {"kms:ViaService": f"secretsmanager.{self.region}.amazonaws.com"}}))

        # ---- the tm_payments login --------------------------------------------------------------
        self.db_user_fn = fn("PaymentsDbUser", "payments_db_user", "payments-db-user", 60,
                             {"CLUSTER_ARN": cluster.cluster_arn, "SECRET_ARN": data.secret.secret_arn,
                              "DB_NAME": DB_NAME, "PAYMENTS_SECRET_ARN": self.db_secret.secret_arn})
        grant_data_api(self.db_user_fn, data)
        read_secret(self.db_user_fn, self.db_secret)
        provider = cr.Provider(self, "PaymentsDbUserProvider", on_event_handler=self.db_user_fn,
                               log_group=logs.LogGroup(self, "PaymentsDbUserProviderLogs",
                                                       retention=logs.RetentionDays.ONE_WEEK,
                                                       removal_policy=RemovalPolicy.DESTROY))
        self.db_user = CustomResource(self, "PaymentsDbLogin", service_token=provider.service_token,
                                      properties={"SecretArn": self.db_secret.secret_arn})

        # ---- the bank function ----------------------------------------------------------------
        self.bank_fn = fn("PaymentBank", "payment_mercury", "payment-bank", 120,
                          {**db_env, "MERCURY_SECRET_ARN": self.mercury_secret.secret_arn,
                           "MERCURY_BASE_URL": mercury_url})
        payments_db(self.bank_fn)
        read_secret(self.bank_fn, self.mercury_secret)
        self.bank_fn.node.add_dependency(self.db_user)

        # ---- workflow ---------------------------------------------------------------------------
        def bank_task(name: str, action: str, **kw) -> tasks.LambdaInvoke:
            payload = {"action": action, "runRef": sfn.JsonPath.string_at("$.runRef")}
            if action == "check":
                payload["attempts"] = sfn.JsonPath.number_at("$.check.attempts")
            return tasks.LambdaInvoke(self, name, lambda_function=self.bank_fn, payload_response_only=True,
                                      retry_on_service_exceptions=True,
                                      payload=sfn.TaskInput.from_object(payload), **kw)

        submit = bank_task("SubmitToBank", "submit", result_path="$.submit")
        first = sfn.Pass(self, "StartChecks", parameters={"attempts": 0}, result_path="$.check")
        check = bank_task("CheckBank", "check", result_path="$.check")
        bus = events.EventBus.from_event_bus_name(self, "DefaultBus", "default")
        put = tasks.EventBridgePutEvents(self, "AnnouncePayment", entries=[tasks.EventBridgePutEventsEntry(
            detail=sfn.TaskInput.from_json_path_at("$.detail"), detail_type=sfn.JsonPath.string_at("$.detail_type"),
            source=sfn.JsonPath.string_at("$.source"),
            event_bus=bus)])
        announce = sfn.Map(self, "AnnounceReleased", items_path="$.check.released", max_concurrency=1,
                           result_path=sfn.JsonPath.DISCARD)
        announce.item_processor(put)
        wait = sfn.Wait(self, "WaitForRelease", time=sfn.WaitTime.duration(CHECK_EVERY))
        done = sfn.Succeed(self, "Done")
        stale = bank_task("MarkStale", "stale", result_path="$.stale")
        failed = sfn.Fail(self, "SubmitFailed", error="SubmitFailed",
                          cause="Submitting to the bank failed; nothing was released. Read the run's history.")
        submit.add_catch(failed, errors=["States.ALL"], result_path="$.error")
        finished = sfn.Choice(self, "AllSettled?")
        finished.when(sfn.Condition.number_equals("$.check.open", 0), done)
        finished.when(sfn.Condition.number_greater_than_equals("$.check.attempts", MAX_CHECKS), stale.next(done))
        finished.otherwise(wait.next(check))
        check.next(announce)
        definition = submit.next(first).next(check)
        announce.next(finished)

        self.state_machine = sfn.StateMachine(
            self, "Workflow", state_machine_name="truemargin-payments",
            definition_body=sfn.DefinitionBody.from_chainable(definition),
            timeout=Duration.days(7), tracing_enabled=True,
            logs=sfn.LogOptions(destination=logs.LogGroup(self, "WorkflowLogs", retention=logs.RetentionDays.ONE_WEEK,
                                                          removal_policy=RemovalPolicy.DESTROY),
                                level=sfn.LogLevel.ERROR))

        # ---- the people's API -------------------------------------------------------------------
        self.api_fn = fn("PaymentApi", "payment_api", "payment-api", 30,
                         {**db_env, "PAYMENTS_STATE_MACHINE_ARN": self.state_machine.state_machine_arn})
        payments_db(self.api_fn)
        self.api_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["states:StartExecution"], resources=[self.state_machine.state_machine_arn]))
        self.api_fn.node.add_dependency(self.db_user)
        self.api = apigw.HttpApi(self, "PaymentsApi", api_name="truemargin-payments-api",
                                 default_authorizer=authz.HttpIamAuthorizer())
        api_int = integ.HttpLambdaIntegration("PaymentIntegration", self.api_fn)
        for method, path in ROUTES:
            self.api.add_routes(path=path, methods=[apigw.HttpMethod(method)], integration=api_int)
