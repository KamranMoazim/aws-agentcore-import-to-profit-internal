#!/usr/bin/env python3
import os

import aws_cdk as cdk

from truemargin_stack.app_stack import AppStack
from truemargin_stack.data_stack import DataStack
from truemargin_stack.evals import EvalsStack
from truemargin_stack.evidence import EvidenceStack
from truemargin_stack.payments import PaymentsStack

app = cdk.App()
env = cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
                      region=os.environ.get("CDK_DEFAULT_REGION") or "us-east-1")

data = DataStack(app, "TrueMarginData", env=env)
appstack = AppStack(app, "TrueMarginApp", data=data, env=env)
PaymentsStack(app, "TrueMarginPayments", data=data, env=env).add_stack_dependency(appstack)  # day 26
EvalsStack(app, "TrueMarginEvals", env=env)  # day 27
EvidenceStack(app, "TrueMarginEvidence", data=data, env=env)  # day 30

cdk.Tags.of(app).add("project", "truemargin")
app.synth()
