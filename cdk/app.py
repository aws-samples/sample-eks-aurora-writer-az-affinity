#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""CDK app for dynamic AZ-preference scheduling for RDS writer locality.

Deploys every AWS resource in one stack: VPC, EKS, Karpenter's AWS-side
prerequisites, Aurora, and the ECR repos and Pod Identity roles for the
az-rebalancer and the demo app.

It deploys **no Kubernetes objects**. Those are YAML in ../k8s/,
applied by hand after this completes. Deploy with `--outputs-file` so
`../k8s/render.sh` can fill them in:

    cdk deploy --context operatorRoleArn=arn:aws:iam::123456789012:role/Admin \
      --context operatorCidr=$(curl -s https://checkip.amazonaws.com)/32 \
      --outputs-file ../k8s/outputs.json

`operatorRoleArn` and `operatorCidr` are the only context values that must be
supplied externally.
Everything else has a default, listed below. See ../README.md.
"""
import os

import aws_cdk as cdk

from az_affinity import nag
from az_affinity.stack import AzAffinityStack

app = cdk.App()

operator_role_arn = app.node.try_get_context("operatorRoleArn")
if not operator_role_arn:
    raise SystemExit(
        "Missing required context 'operatorRoleArn'. This is the IAM role/user ARN "
        "that gets cluster-admin kubectl access (normally the identity you deploy "
        "with). Pass it with:\n"
        "  cdk deploy --context operatorRoleArn=arn:aws:iam::<acct>:role/<role>"
    )

# Required, and never defaulted to 0.0.0.0/0: the EKS API endpoint is public (you
# run kubectl from outside the VPC), so it accepts connections only from these
# CIDRs. Comma-separate several. IAM and RBAC still decide what a caller can do.
operator_cidrs = [
    cidr.strip()
    for cidr in (app.node.try_get_context("operatorCidr") or "").split(",")
    if cidr.strip()
]
if not operator_cidrs or "0.0.0.0/0" in operator_cidrs:
    raise SystemExit(
        "Missing required context 'operatorCidr': the source CIDR(s) allowed to reach "
        "the EKS API endpoint (0.0.0.0/0 is refused). Usually your own IP:\n"
        "  cdk deploy --context operatorCidr=$(curl -s https://checkip.amazonaws.com)/32 ..."
    )

# The stack must be environment-specific: the AvailabilityZoneA/B outputs that
# fill in the NodePool's zone requirement and the Deployment's seed need concrete
# AZ names, which are only resolvable for a stack with a concrete account/region.
env = cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region=os.environ.get("CDK_DEFAULT_REGION"),
)

stack = AzAffinityStack(
    app,
    "AzAffinityStack",
    env=env,
    description=(
        "VPC, EKS 1.36, Karpenter AWS-side prerequisites, Aurora (writer + reader, "
        "one per AZ), and ECR repos + IAM roles for az-rebalancer and the demo app"
    ),
    operator_role_arn=operator_role_arn,
    cluster_name=app.node.try_get_context("clusterName") or "az-affinity-demo",
    kubernetes_version=app.node.try_get_context("kubernetesVersion") or "1.36",
    operator_cidrs=operator_cidrs,
    engine=app.node.try_get_context("engine") or "aurora-mysql",
    engine_version=app.node.try_get_context("engineVersion"),
)

# cdk-nag AwsSolutions checks on every synth; reviewed exceptions in nag.py.
nag.apply(stack)

app.synth()
