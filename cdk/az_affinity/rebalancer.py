# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Rebalancer: the AWS half of the az-rebalancer.

An ECR repository for its image, and an IAM role bound by EKS Pod Identity to
`demo/az-rebalancer` (it runs in the application's namespace). Its Deployment, RBAC and the capacity grabber
PriorityClass are YAML in `k8s/demo/30-az-rebalancer.yaml` and `k8s/cluster/`, applied by hand -- this creates
no Kubernetes objects.

The role can do exactly one thing: read which AZ the writer instance is in.
Everything the rebalancer changes is inside the cluster, under Kubernetes RBAC.

Outputs are declared in `stack.py` (output names are placeholders in `k8s/`).
"""
from typing import List

from aws_cdk import RemovalPolicy
from aws_cdk import aws_ecr as ecr
from aws_cdk import aws_eks as eks
from aws_cdk import aws_iam as iam
from aws_cdk import aws_rds as rds
from constructs import Construct

from .base import StackScoped


class Rebalancer(StackScoped):
    # Must agree with k8s/demo/30-az-rebalancer.yaml: the Pod Identity association below
    # binds the role to this exact pair, so a rename breaks the credential
    # rather than widening it.
    namespace = "demo"
    service_account_name = "az-rebalancer"
    deployment_name = "az-rebalancer"

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        cluster: eks.ICluster,
        db_cluster: rds.IDatabaseCluster,
        db_instance_arns: List[str],
        name_prefix: str = "az-affinity-demo",
    ) -> None:
        super().__init__(scope, construct_id)

        self.repository = ecr.Repository(
            self,
            "Repository",
            repository_name=f"{name_prefix}-az-rebalancer",
            image_scan_on_push=True,
            # DEMO-GRADE: tearing the stack down should not orphan the repository.
            removal_policy=RemovalPolicy.DESTROY,
            empty_on_delete=True,
            # Every build gets its own tag (./demo.sh derives it from the source),
            # so a tag always means the same image.
            image_tag_mutability=ecr.TagMutability.IMMUTABLE,
        )

        self.role = iam.Role(
            self,
            "ServiceAccountRole",
            description=(
                f"Role for {self.namespace}/{self.service_account_name} "
                "(reads the RDS writer's AZ), bound by EKS Pod Identity"
            ),
            # with_session_tags() adds the sts:TagSession Pod Identity requires.
            assumed_by=iam.ServicePrincipal("pods.eks.amazonaws.com").with_session_tags(),
        )
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="DescribeThisDatabase",
                actions=["rds:DescribeDBClusters", "rds:DescribeDBInstances"],
                resources=[db_cluster.cluster_arn, *db_instance_arns],
            )
        )
        eks.CfnPodIdentityAssociation(
            self,
            "PodIdentity",
            cluster_name=cluster.cluster_name,
            namespace=self.namespace,
            service_account=self.service_account_name,
            role_arn=self.role.role_arn,
        )
