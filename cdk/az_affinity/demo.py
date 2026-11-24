# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Demo: the AWS half of the demo app -- an ECR repository and an IAM role.

The demo page, minus everything Kubernetes. The
ServiceAccount, RBAC, Deployment, Service and PDB are readable YAML in
`k8s/demo/`, applied by hand. This creates **no Kubernetes
objects**, which is why it uses a plain `iam.Role` rather than
`eks.ServiceAccount` -- the latter is a convenience wrapper that also creates the
Kubernetes ServiceAccount for you, and that object belongs in `k8s/demo/`.

CDK deliberately does not build or push the container image either -- that is a
manual `docker build && docker push`, documented in the README. Until the tag
exists the pods sit in ImagePullBackOff and then start on their own once it does.
`cdk deploy` succeeds either way.

Outputs are declared in `stack.py` -- see the note there.
"""
from typing import List

from aws_cdk import RemovalPolicy
from aws_cdk import aws_ecr as ecr
from aws_cdk import aws_eks as eks
from aws_cdk import aws_iam as iam
from aws_cdk import aws_rds as rds
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

from .base import StackScoped


class Demo(StackScoped):
    """Everything the demo page needs from AWS, and nothing it does not.

    The app's two write paths -- Aurora failover and scaling the Deployment --
    are each narrowed to one resource. The failover grant is here; the scale
    grant is Kubernetes RBAC, in `k8s/demo/10-rbac.yaml`. Every other permission
    on both sides is a read.
    """

    # Must agree with k8s/demo/00-namespace.yaml and 10-rbac.yaml: this pair is
    # baked into the Pod Identity association below, so renaming either in the
    # manifests without changing it here breaks the credential rather than
    # widening it.
    namespace = "demo"
    service_account_name = "web-app"
    deployment_name = "web-app"

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        cluster: eks.ICluster,
        db_cluster: rds.IDatabaseCluster,
        db_instance_arns: List[str],
        db_secret: secretsmanager.ISecret,
        name_prefix: str = "az-affinity-demo",
    ) -> None:
        super().__init__(scope, construct_id)

        self.repository = ecr.Repository(
            self,
            "WebAppRepository",
            # A literal name (not cluster.cluster_name, which is a token) so the
            # build/push command in the stack's outputs is a plain string.
            repository_name=f"{name_prefix}-web-app",
            image_scan_on_push=True,
            # DEMO-GRADE: throwing the stack away should not leave an orphaned
            # repository behind.
            removal_policy=RemovalPolicy.DESTROY,
            empty_on_delete=True,
            # Every build gets its own tag (./demo.sh derives it from the source),
            # so a tag always means the same image.
            image_tag_mutability=ecr.TagMutability.IMMUTABLE,
        )

        self.service_account_role = self._add_service_account_role(
            cluster=cluster,
            db_cluster=db_cluster,
            db_instance_arns=db_instance_arns,
            db_secret=db_secret,
        )

    # ------------------------------------------------------------------
    def _add_service_account_role(
        self,
        *,
        cluster: eks.ICluster,
        db_cluster: rds.IDatabaseCluster,
        db_instance_arns: List[str],
        db_secret: secretsmanager.ISecret,
    ) -> iam.Role:
        """Pod Identity for the demo pods: read RDS, fail over one cluster.

        Written out rather than delegated to `eks.ServiceAccount` so that no
        Kubernetes object is created here. The ServiceAccount itself is in
        `k8s/demo/10-rbac.yaml`, and it carries **no** role ARN annotation --
        under Pod Identity the role-to-ServiceAccount binding is the association
        below, on the AWS side, so the manifest needs no placeholder at all.

        `with_session_tags()` supplies the `sts:TagSession` that Pod Identity
        requires next to `sts:AssumeRole`; omitting it surfaces as an
        AccessDenied when the pod fetches credentials.
        """
        role = iam.Role(
            self,
            "WebAppServiceAccountRole",
            description=(
                f"Role for {self.namespace}/{self.service_account_name} "
                "(the AZ-affinity demo page), bound by EKS Pod Identity"
            ),
            assumed_by=iam.ServicePrincipal(
                "pods.eks.amazonaws.com"
            ).with_session_tags(),
        )
        eks.CfnPodIdentityAssociation(
            self,
            "WebAppPodIdentity",
            # The Ref token, not the plain cluster-name string: it is what orders
            # this association after the cluster itself.
            cluster_name=cluster.cluster_name,
            namespace=self.namespace,
            service_account=self.service_account_name,
            role_arn=role.role_arn,
        )

        role.add_to_policy(
            iam.PolicyStatement(
                sid="DescribeThisDatabase",
                actions=["rds:DescribeDBClusters", "rds:DescribeDBInstances"],
                resources=[db_cluster.cluster_arn, *db_instance_arns],
            )
        )
        # The failover control. Scoped to this one cluster ARN: the demo cannot
        # fail over anything else in the account.
        role.add_to_policy(
            iam.PolicyStatement(
                sid="FailoverThisDatabase",
                actions=["rds:FailoverDBCluster"],
                resources=[db_cluster.cluster_arn],
            )
        )
        # Read the generated credentials so the page can run its latency probes.
        # Scoped to this one secret; no kms grant is needed because the secret
        # uses the AWS-managed key.
        role.add_to_policy(
            iam.PolicyStatement(
                sid="ReadThisDatabaseSecret",
                actions=["secretsmanager:GetSecretValue"],
                resources=[db_secret.secret_arn],
            )
        )
        return role
