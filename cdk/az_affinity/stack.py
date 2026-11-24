# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""AzAffinityStack: every AWS resource this system needs, in one stack.

Four constructs, one stack:

    Foundation   VPC, EKS, Karpenter's AWS side
    Database     Aurora writer + reader, one per AZ
    Rebalancer     az-rebalancer's ECR repository and Pod Identity role
    Demo         the demo app's ECR repository and Pod Identity role

It creates **no Kubernetes objects** -- those are YAML in `k8s/`, applied by
hand.

Why one stack and not four
--------------------------
This was four stacks. Everything here deploys and is torn down together, and
splitting it bought nothing while costing:

  * ~8 CloudFormation Exports plus matching `Fn::ImportValue`s, generated purely
    to pass a VPC, a cluster, a security group id and a secret ARN across a
    boundary that had no reason to exist. An Export is also sticky -- you cannot
    change a value another stack imports without a two-pass deploy.
  * Four `--outputs-file` sections for `k8s/render.sh` to flatten, which is
    where the "two stacks exporting the same name" ambiguity came from.
  * Four rollback boundaries, so a failure part-way left a half-built system
    that `cdk deploy` had to be re-run to finish.
  * `add_dependency` calls encoding an order the reference graph already knew.

One stack is 83 resources, well inside CloudFormation's 500 limit, and the
constructs keep the same file-per-concern layout the stacks had.

Where the outputs are
---------------------
All of them are here, not in the constructs, and that is load-bearing rather
than tidy. **An output's name IS its `${Placeholder}` in `k8s/`** -- there is no
mapping table (see `k8s/render.sh`). A `CfnOutput` created inside a construct has
its logical id prefixed and hashed by the construct path:

    CfnOutput(self, "ClusterName")  inside Foundation  ->  FoundationClusterNameE536C939

which would silently break every placeholder. Declared as children of the stack
they keep their names exactly. The upside of being forced into it: all 19
placeholder outputs are visible in one block, next to each other, which is the
easiest place to check them against `k8s/`.
"""
from typing import List, Optional

from aws_cdk import CfnOutput, Stack
from constructs import Construct

from .database import Database
from .demo import Demo
from .foundation import Foundation
from .rebalancer import Rebalancer


class AzAffinityStack(Stack):
    """VPC + EKS + Karpenter + Aurora + az-rebalancer's and the demo's AWS side."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        operator_role_arn: str,
        cluster_name: str = "az-affinity-demo",
        kubernetes_version: str = "1.36",
        operator_cidrs: List[str],
        engine: str = "aurora-mysql",
        engine_version: Optional[str] = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        foundation = Foundation(
            self,
            "Foundation",
            cluster_name=cluster_name,
            operator_role_arn=operator_role_arn,
            kubernetes_version=kubernetes_version,
            operator_cidrs=operator_cidrs,
        )

        database = Database(
            self,
            "Database",
            vpc=foundation.vpc,
            cluster_security_group_id=foundation.cluster.cluster_security_group_id,
            name_prefix=cluster_name,
            engine=engine,
            engine_version=engine_version,
        )

        rebalancer = Rebalancer(
            self,
            "Rebalancer",
            cluster=foundation.cluster,
            db_cluster=database.db_cluster,
            db_instance_arns=database.instance_arns,
            name_prefix=cluster_name,
        )

        demo = Demo(
            self,
            "Demo",
            cluster=foundation.cluster,
            db_cluster=database.db_cluster,
            db_instance_arns=database.instance_arns,
            db_secret=database.db_secret,
            name_prefix=cluster_name,
        )

        # No add_dependency between the four: every one of them references the
        # previous one's resources directly, and within a single stack
        # CloudFormation derives the order from those references. Ordering
        # declarations were only ever needed to sequence *stacks*.

        self._add_placeholder_outputs(foundation, database, rebalancer, demo)
        self._add_operator_outputs(foundation, rebalancer, demo)

    # ------------------------------------------------------------------
    def _add_placeholder_outputs(
        self,
        foundation: Foundation,
        database: Database,
        rebalancer: Rebalancer,
        demo: Demo,
    ) -> None:
        """The 19 outputs that `k8s/render.sh` substitutes into the manifests.

        Every name here appears verbatim as a `${Token}` somewhere in `k8s/`.
        Renaming one without renaming it there fails at render time with a
        message naming the file and the token -- which is the intended failure
        mode, not something to work around. `./k8s/render.sh --check` is the test.

        Was 20 under IRSA: the two ServiceAccount role ARNs were substituted into
        `eks.amazonaws.com/role-arn` annotations. EKS Pod Identity binds role to
        ServiceAccount on the AWS side, so no manifest names a role now and both
        moved to `_add_operator_outputs`.
        """
        # --- cluster ---
        CfnOutput(self, "ClusterName", value=foundation.cluster.cluster_name)
        CfnOutput(self, "ClusterEndpoint", value=foundation.cluster.cluster_endpoint)
        CfnOutput(
            self,
            "ClusterSecurityGroupId",
            value=foundation.cluster.cluster_security_group_id,
        )
        CfnOutput(self, "Region", value=self.region)

        # Two separate outputs rather than one comma-joined list: the NodePool
        # needs them as two YAML list items, and splitting a string in the
        # renderer would put parsing logic back into the bridge.
        CfnOutput(
            self, "AvailabilityZoneA", value=foundation.availability_zones_in_use[0]
        )
        CfnOutput(
            self, "AvailabilityZoneB", value=foundation.availability_zones_in_use[1]
        )

        # Paired with the two above, same order and for the same reason. The
        # EC2NodeClass pins subnets by id rather than by a `karpenter.sh/discovery`
        # tag, because that tag's value is the cluster name and a leftover VPC from
        # an earlier deploy of the same-named cluster matches it too -- Karpenter
        # then pairs a dead VPC's subnet with the live cluster's security group and
        # EC2 refuses every launch. See foundation.py.
        CfnOutput(
            self, "PrivateSubnetIdA", value=foundation.private_subnet_ids_in_use[0]
        )
        CfnOutput(
            self, "PrivateSubnetIdB", value=foundation.private_subnet_ids_in_use[1]
        )

        # --- Karpenter ---
        CfnOutput(
            self,
            "KarpenterNodeInstanceProfile",
            value=foundation.karpenter_node_instance_profile.instance_profile_name,
        )
        CfnOutput(
            self,
            "KarpenterInterruptionQueue",
            value=foundation.karpenter_interruption_queue.queue_name,
        )

        # --- database ---
        CfnOutput(self, "DbEngine", value=database.engine_family)
        CfnOutput(
            self, "DbClusterIdentifier", value=database.db_cluster.cluster_identifier
        )
        CfnOutput(
            self,
            "DbWriterEndpoint",
            value=database.db_cluster.cluster_endpoint.hostname,
        )
        CfnOutput(
            self,
            "DbReaderEndpoint",
            value=database.db_cluster.cluster_read_endpoint.hostname,
        )
        CfnOutput(self, "DbSecretArn", value=database.db_secret.secret_arn)
        CfnOutput(self, "DbPort", value=str(database.port))
        CfnOutput(self, "DbName", value=database.database_name)

        # --- az-rebalancer ---
        CfnOutput(self, "RebalancerRepositoryUri", value=rebalancer.repository.repository_uri)

        # --- demo app ---
        CfnOutput(self, "DemoRepositoryUri", value=demo.repository.repository_uri)

    # ------------------------------------------------------------------
    def _add_operator_outputs(
        self, foundation: Foundation, rebalancer: Rebalancer, demo: Demo
    ) -> None:
        """Outputs no manifest reads -- commands and identifiers for a human.

        Separated from the block above because these are free to be renamed:
        nothing in `k8s/` depends on them.
        """
        # The two Pod Identity roles. Here rather than above because no manifest
        # substitutes them any more -- they are for `aws iam get-role` when a pod
        # reports an AccessDenied.
        CfnOutput(
            self,
            "KarpenterControllerRoleArn",
            description="Role the kube-system/karpenter SA assumes via Pod Identity",
            value=foundation.karpenter_controller_role.role_arn,
        )
        CfnOutput(
            self,
            "RebalancerServiceAccountRoleArn",
            description="Role the demo/az-rebalancer SA assumes via Pod Identity",
            value=rebalancer.role.role_arn,
        )
        CfnOutput(
            self,
            "DemoServiceAccountRoleArn",
            description="Role the demo/web-app SA assumes via Pod Identity",
            value=demo.service_account_role.role_arn,
        )

        CfnOutput(
            self,
            "UpdateKubeconfigCommand",
            description="Run this first -- everything else needs a kubeconfig",
            value=(
                f"aws eks update-kubeconfig --name {foundation.cluster.cluster_name} "
                f"--region {self.region}"
            ),
        )
        CfnOutput(
            self,
            "BuildAndPushCommand",
            description="Run from the repo root with TAG set to a new value (tags are immutable); ./demo.sh build does this for you",
            value=(
                f"aws ecr get-login-password --region {self.region} | "
                f"docker login --username AWS --password-stdin "
                f"{self.account}.dkr.ecr.{self.region}.amazonaws.com && "
                f"docker build --platform linux/amd64 -t {demo.repository.repository_uri}:$TAG demo && "
                f"docker push {demo.repository.repository_uri}:$TAG"
            ),
        )
        CfnOutput(
            self,
            "DemoUrl",
            description="Start `kubectl proxy`, then open this (no LB, no ingress)",
            value=(
                "http://localhost:8001/api/v1/namespaces/"
                f"{demo.namespace}/services/{demo.deployment_name}:80/proxy/"
            ),
        )
        CfnOutput(
            self,
            "RebalancerBuildAndPushCommand",
            description="Run from the repo root with TAG set to a new value (tags are immutable); ./demo.sh build does this for you",
            value=(
                f"aws ecr get-login-password --region {self.region} | "
                f"docker login --username AWS --password-stdin "
                f"{self.account}.dkr.ecr.{self.region}.amazonaws.com && "
                f"docker build --platform linux/amd64 -t {rebalancer.repository.repository_uri}:$TAG rebalancer && "
                f"docker push {rebalancer.repository.repository_uri}:$TAG"
            ),
        )
        CfnOutput(self, "EcrRepositoryUri", value=demo.repository.repository_uri)
        CfnOutput(
            self, "KarpenterNodeRoleArn", value=foundation.karpenter_node_role.role_arn
        )
        CfnOutput(
            self,
            "RebalancerLogsCommand",
            description="Follow every decision the rebalancer makes",
            value=f"kubectl -n {rebalancer.namespace} logs deploy/{rebalancer.deployment_name} -f",
        )
