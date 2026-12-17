"""Module 4: the books.

Day 16 adds the ledger API (manual journal entries, reversals, the trial balance) on the same
IAM-authorized HTTP API as the PO and shipment routes. The ledger itself is tables and triggers
in Aurora, created by the migration custom resource, so the stack only adds the Lambda.
"""
from __future__ import annotations

from typing import Callable

from aws_cdk import CustomResource
from aws_cdk import aws_apigatewayv2 as apigw
from aws_cdk import aws_apigatewayv2_integrations as integ
from aws_cdk import aws_lambda as lambda_
from constructs import Construct


class Books(Construct):
    def __init__(self, scope: Construct, cid: str, *, fn: Callable[..., lambda_.Function],
                 api: apigw.HttpApi, schema: CustomResource) -> None:
        super().__init__(scope, cid)
        self.api_fn = fn("LedgerApi", "ledger_api", timeout_s=30)
        self.api_fn.node.add_dependency(schema)
        ledger_int = integ.HttpLambdaIntegration("LedgerIntegration", self.api_fn)
        api.add_routes(path="/journal-entries", methods=[apigw.HttpMethod.POST], integration=ledger_int)
        api.add_routes(path="/journal-entries/{entryId}", methods=[apigw.HttpMethod.GET], integration=ledger_int)
        api.add_routes(path="/journal-entries/{entryId}/reversals", methods=[apigw.HttpMethod.POST],
                       integration=ledger_int)
        api.add_routes(path="/trial-balance", methods=[apigw.HttpMethod.GET], integration=ledger_int)
