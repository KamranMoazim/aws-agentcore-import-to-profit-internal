"""Day 10: landed cost, recomputed whenever a shipment's costs change.

- truemargin-landed-cost runs on "Costs Accrued" (day 9's departure estimate), "Freight Billed"
  (the forwarder's bills) and "Entry Summary Filed" (the broker's 7501, day 8). Each run spreads
  every cost over the shipment's lines by its own rule and keeps a new version only if the inputs
  changed. Free time accrued at close-out is recomputed by the freight accrual itself (day 9).
- truemargin-landed-cost-api shows a shipment's landed cost (any version, every share of every
  line), recomputes on request, and gives a SKU's cost per unit across versions.

Neither function announces anything: a landed cost is a view of costs already on the books.
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_lambda as lambda_
from constructs import Construct

from db.freight_repo import EVENT_SOURCE
from lambdas.landed_cost.handler import TAKES


class LandedCost(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function],
                 api: apigw.HttpApi) -> None:
        super().__init__(scope, cid)
        self.run_fn = fn("LandedCost", "landed_cost", timeout_s=60)
        self.api_fn = fn("LandedCostApi", "landed_cost_api", timeout_s=30)

        self.rule = events.Rule(
            self, "RecostOnCostChange", rule_name="truemargin-landed-cost",
            description="A shipment's costs changed: spread them over its lines again",
            event_pattern=events.EventPattern(source=[EVENT_SOURCE], detail_type=list(TAKES)),
            targets=[targets.LambdaFunction(self.run_fn, retry_attempts=2)])

        landed = integ.HttpLambdaIntegration("LandedCostIntegration", self.api_fn)
        api.add_routes(path="/shipments/{shipmentRef}/landed-cost",
                       methods=[apigw.HttpMethod.GET, apigw.HttpMethod.POST], integration=landed)
        api.add_routes(path="/skus/{sku}/landed-cost", methods=[apigw.HttpMethod.GET], integration=landed)

    @property
    def functions(self) -> list[lambda_.Function]:
        return [self.run_fn, self.api_fn]
