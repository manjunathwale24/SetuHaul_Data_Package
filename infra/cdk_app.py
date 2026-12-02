#!/usr/bin/env python3
"""CDK entrypoint for SetuHaul serverless AWS infrastructure."""

import os
import aws_cdk as cdk
from setuhaul_serverless_stack import SetuHaulServerlessStack

app = cdk.App()

SetuHaulServerlessStack(
    app,
    "SetuHaulServerlessStack",
    env=cdk.Environment(
        account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
        region=os.environ.get("CDK_DEFAULT_REGION", "ap-southeast-2"),
    ),
)

app.synth()
