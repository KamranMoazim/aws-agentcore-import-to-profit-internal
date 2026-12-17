#!/usr/bin/env python3
import os

import aws_cdk as cdk

from truemargin_stack.app_stack import AppStack
from truemargin_stack.data_stack import DataStack

app = cdk.App()
env = cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
                      region=os.environ.get("CDK_DEFAULT_REGION") or "us-east-1")

data = DataStack(app, "TrueMarginData", env=env)
AppStack(app, "TrueMarginApp", data=data, env=env)

cdk.Tags.of(app).add("project", "truemargin")
app.synth()
