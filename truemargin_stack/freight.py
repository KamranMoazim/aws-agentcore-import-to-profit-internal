"""Day 9: freight quoted, accrued when the box is loaded, and checked against the forwarder's bill.

- truemargin-freight-accrual runs on day 6's "ContainerLoaded" (accrue freight at the quote and
  duty at day 8's estimate, announce "Loaded On Board" and "Costs Accrued" for the books) and on
  "ContainerClosedOut" (keep demurrage and detention from the terminal's dates as accrued cost).
- truemargin-freight-api stores the forwarder's quotes (who stored one is the signed caller),
  estimates a shipment from them and shows what it has cost so far.
- The forwarder's invoice comes in through the day 2 document pipeline; when it checks out,
  doc-normalize announces "Freight Billed" for the books (day 17).
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import Stack
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from constructs import Construct

from db.freight_repo import COSTS_ACCRUED, EVENT_SOURCE, FREIGHT_BILLED, LOADED_ON_BOARD
from lambdas.freight_accrual.handler import CLOSED_OUT, LOADED
from truemargin_stack.tracking import EVENT_SOURCE as LOGISTICS_SOURCE


class Freight(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function], api: apigw.HttpApi,
                 normalize: lambda_.Function) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        default_bus = f"arn:aws:events:{stack.region}:{stack.account}:event-bus/default"

        self.accrual_fn = fn("FreightAccrual", "freight_accrual", timeout_s=60)
        self.api_fn = fn("FreightApi", "freight_api", timeout_s=30)

        self.rule = events.Rule(
            self, "AccrueOnLoadAndCloseOut", rule_name="truemargin-freight-accrual",
            description="Loaded: accrue the shipment's freight and duty. Empty back: keep its demurrage and detention",
            event_pattern=events.EventPattern(source=[LOGISTICS_SOURCE], detail_type=[LOADED, CLOSED_OUT]),
            targets=[targets.LambdaFunction(self.accrual_fn, retry_attempts=2)])

        # The accrual announces exactly two things; the normalizer may add the forwarder's bill.
        self.accrual_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["events:PutEvents"], resources=[default_bus],
            conditions={"StringEquals": {"events:source": EVENT_SOURCE,
                                         "events:detail-type": [LOADED_ON_BOARD, COSTS_ACCRUED]}}))
        normalize.add_to_role_policy(iam.PolicyStatement(
            actions=["events:PutEvents"], resources=[default_bus],
            conditions={"StringEquals": {"events:source": EVENT_SOURCE, "events:detail-type": FREIGHT_BILLED}}))

        freight = integ.HttpLambdaIntegration("FreightIntegration", self.api_fn)
        api.add_routes(path="/freight-quotes/{quoteRef}", methods=[apigw.HttpMethod.PUT], integration=freight)
        api.add_routes(path="/shipments/{shipmentRef}/freight-estimate", methods=[apigw.HttpMethod.POST],
                       integration=freight)
        api.add_routes(path="/shipments/{shipmentRef}/costs", methods=[apigw.HttpMethod.GET], integration=freight)

    @property
    def functions(self) -> list[lambda_.Function]:
        return [self.accrual_fn, self.api_fn]
