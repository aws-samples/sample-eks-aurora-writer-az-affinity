# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Foundation: VPC, EKS cluster, and Karpenter's AWS-side prerequisites.

The cluster and Karpenter's AWS side.

This creates **no Kubernetes objects**. Karpenter's controller Helm release, its
`EC2NodeClass` and its `NodePool` are readable YAML in `k8s/karpenter/`, applied
by hand -- which is what lets the single most safety-critical line in the system
(the NodePool's two-AZ zone requirement) be read in a file rather than
reconstructed from a synthesized template.

What stays here is everything Karpenter needs to exist *before* the controller
starts: the controller's IAM role, the node role and instance profile, the node
access entry, and the SQS interruption queue with its EventBridge rules. It also
resolves the private subnet ids the EC2NodeClass pins by id.

Outputs are declared in `stack.py`, not here -- a `CfnOutput` inside a construct
gets its logical id prefixed and hashed (`FoundationClusterNameE536C939`), and an
output's name IS its `${Placeholder}` in `k8s/`. See the note in `stack.py`.
"""
from typing import List

from aws_cdk import Duration, RemovalPolicy
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_eks as eks
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sqs as sqs
from aws_cdk.lambda_layer_kubectl_v36 import KubectlV36Layer
from constructs import Construct

from .base import StackScoped


class Foundation(StackScoped):
    """VPC + EKS + Karpenter.

    Demo-grade, deliberately: a single NAT gateway (not HA) and a 2-node managed
    node group to host the Karpenter controller / CoreDNS / az-rebalancer.
    Karpenter provisions everything else.

    The prerequisite the whole soft-preference design depends
    on -- that Karpenter may provision in *both* AZs -- is not enforced here. It
    is the zone requirement in k8s/karpenter/20-nodepool.yaml, and this
    construct's contribution to it is the two AZ names it exposes.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        cluster_name: str,
        operator_role_arn: str,
        kubernetes_version: str = "1.36",
        operator_cidrs: List[str],
    ) -> None:
        super().__init__(scope, construct_id)

        self.cluster_name = cluster_name

        # ------------------------------------------------------------------
        # VPC -- 2 AZs, public + private subnets, single NAT.
        # DEMO-GRADE: one NAT gateway is a single point of failure for egress.
        # Production would use one per AZ (nat_gateways=2). Flagged, not assumed.
        # ------------------------------------------------------------------
        self.vpc = ec2.Vpc(
            self,
            "Vpc",
            ip_addresses=ec2.IpAddresses.cidr("10.0.0.0/16"),
            max_azs=2,
            nat_gateways=1,
            subnet_configuration=[
                ec2.SubnetConfiguration(
                    name="public",
                    subnet_type=ec2.SubnetType.PUBLIC,
                    cidr_mask=24,
                    # Only the NAT gateway lives here, and it has its own Elastic IP.
                    map_public_ip_on_launch=False,
                ),
                ec2.SubnetConfiguration(
                    name="private",
                    subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS,
                    cidr_mask=20,
                ),
            ],
        )

        # VPC flow logs to CloudWatch Logs, kept one week and deleted with the
        # stack (demo-grade, like the rest).
        self.vpc.add_flow_log(
            "FlowLog",
            destination=ec2.FlowLogDestination.to_cloud_watch_logs(
                logs.LogGroup(
                    self,
                    "VpcFlowLogs",
                    retention=logs.RetentionDays.ONE_WEEK,
                    removal_policy=RemovalPolicy.DESTROY,
                )
            ),
        )

        # The two concrete AZ names everything else keys off: the NodePool's
        # zone requirement, and the deploy-time seed value for the Deployment's
        # preferred-AZ nodeAffinity (`${AvailabilityZoneA}`), which
        # az-rebalancer then owns.
        self.availability_zones_in_use: List[str] = self.vpc.availability_zones[:2]

        # The private subnet in each of those AZs, in the SAME order, so
        # `${PrivateSubnetIdA}` is always the subnet in `${AvailabilityZoneA}`.
        #
        # These are outputs rather than a discovery tag because a tag whose value
        # is the cluster name is NOT unique: a leftover VPC from an earlier deploy
        # of the same-named cluster carries identical tags, and Karpenter then
        # resolves subnets from the dead VPC while the security group is pinned by
        # id to the live one. EC2 rejects that pairing outright --
        # `InvalidParameter: Security group ... and subnet ... belong to different
        # networks` -- so every launch fails and pods stay Pending indefinitely.
        # Observed, not hypothetical. Ids are unambiguous by construction.
        private_subnets_by_az = {
            subnet.availability_zone: subnet.subnet_id
            for subnet in self.vpc.private_subnets
        }
        self.private_subnet_ids_in_use: List[str] = [
            private_subnets_by_az[az] for az in self.availability_zones_in_use
        ]

        # ------------------------------------------------------------------
        # EKS cluster -- public API endpoint, no public route to the demo.
        # ------------------------------------------------------------------
        self.cluster = eks.Cluster(
            self,
            "Cluster",
            cluster_name=cluster_name,
            version=eks.KubernetesVersion.of(kubernetes_version),
            kubectl_layer=KubectlV36Layer(self, "KubectlLayer"),
            vpc=self.vpc,
            vpc_subnets=[
                ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS)
            ],
            # Public, because YOU apply every manifest in `k8s/` by hand from
            # outside the VPC, but only from `operator_cidrs` -- there is no
            # open-to-the-internet default. Nodes reach it privately.
            #
            # This does NOT give the demo a public endpoint. The demo's Service is
            # ClusterIP and there is no Ingress/LoadBalancer/NodePort anywhere in
            # `k8s/`, so the only route to the app is the
            # API server's `/services/web-app:80/proxy` subresource -- reachable
            # only from those CIDRs, with IAM credentials that an access entry
            # maps to a Kubernetes identity, then only as far as RBAC allows.
            endpoint_access=eks.EndpointAccess.PUBLIC_AND_PRIVATE.only_from(*operator_cidrs),
            # API, not API_AND_CONFIG_MAP: with the ConfigMap mode enabled the L2
            # emits an `aws-auth` ConfigMap for the default nodegroup's role as a
            # Custom::AWSCDK-EKS-KubernetesResource -- a Kubernetes object, which
            # this stack deliberately never creates. Access entries do
            # the same job (the nodegroup gets one, and so do the operator and
            # Karpenter's nodes) with no in-cluster object to
            # reconcile.
            authentication_mode=eks.AuthenticationMode.API,
            cluster_logging=[
                eks.ClusterLoggingTypes.API,
                eks.ClusterLoggingTypes.AUDIT,
                eks.ClusterLoggingTypes.AUTHENTICATOR,
                eks.ClusterLoggingTypes.CONTROLLER_MANAGER,
                eks.ClusterLoggingTypes.SCHEDULER,
            ],
            # No default nodegroup: `default_capacity=2` would create one, but
            # the L2 exposes no way to set its AMI type and defaults to
            # `AL2_x86_64`, which EKS rejects outright on 1.33+ ("AMI Type
            # AL2_x86_64 is only supported for kubernetes versions 1.32 or
            # earlier"). Amazon Linux 2 is end-of-life. So the nodegroup is
            # declared below instead, where the AMI type can be named.
            default_capacity=0,
        )

        # The construct's control-plane security group allows all egress by
        # default. It's only an additional group: EKS also attaches its own
        # cluster security group, which carries control-plane-to-node traffic.
        # So this one only needs HTTPS inside the VPC.
        control_plane_sg = self.cluster.node.find_child("ControlPlaneSecurityGroup")
        control_plane_sg.node.default_child.add_property_override(
            "SecurityGroupEgress",
            [
                {
                    "CidrIp": self.vpc.vpc_cidr_block,
                    "IpProtocol": "tcp",
                    "FromPort": 443,
                    "ToPort": 443,
                    "Description": "EKS control plane HTTPS within the VPC",
                }
            ],
        )

        nodegroup = self._add_static_capacity()
        self._add_pod_identity_agent(nodegroup)

        # Whoever runs `cdk deploy` has working kubectl
        # the moment the cluster exists -- no separate manual IAM/RBAC step.
        self.cluster.grant_access(
            "OperatorClusterAdmin",
            operator_role_arn,
            [
                eks.AccessPolicy.from_access_policy_name(
                    "AmazonEKSClusterAdminPolicy",
                    access_scope_type=eks.AccessScopeType.CLUSTER,
                )
            ],
        )

        self._add_karpenter()

    # ----------------------------------------------------------------------
    def _add_static_capacity(self) -> eks.Nodegroup:
        """The two nodes that exist before Karpenter does.

        Karpenter cannot provision the nodes its own controller runs on, so this
        is the floor: cluster-critical add-ons only (Karpenter itself, CoreDNS,
        kube-proxy, the az-rebalancer). Everything else is Karpenter's.

        Deliberately untainted. A taint here would force the demo's pods onto
        Karpenter-provisioned capacity exclusively, so a provisioning failure
        would leave them Pending -- and the design's first priority is that nothing
        in this system can make a pod unschedulable. Two nodes, one per AZ, means
        they also honour the AZ preference like any other node.
        """
        return self.cluster.add_nodegroup_capacity(
            "DefaultCapacity",
            # Explicit, and it has to be: CDK's default is `AL2_X86_64`, which
            # EKS rejects on 1.33+ because Amazon Linux 2 is end-of-life. AL2023
            # is the current standard x86 AMI. It must stay x86 to match the
            # NodePool's `kubernetes.io/arch: ["amd64"]` and the
            # `--platform linux/amd64` image build, so the whole cluster is one
            # architecture.
            ami_type=eks.NodegroupAmiType.AL2023_X86_64_STANDARD,
            instance_types=[
                ec2.InstanceType.of(ec2.InstanceClass.M5, ec2.InstanceSize.LARGE)
            ],
            # One per AZ. EKS balances a managed nodegroup across the subnets it
            # is given, and the cluster's selection is the two private subnets.
            desired_size=2,
            min_size=2,
            max_size=2,
            # No access entry is created here on purpose: EKS maps a *managed*
            # nodegroup's role to the node identity itself. Karpenter's nodes are
            # self-managed, which is why those do need the explicit `EC2_LINUX`
            # entry in `_add_karpenter`.
        )

    # ----------------------------------------------------------------------
    def _add_pod_identity_agent(self, nodegroup: eks.Nodegroup) -> None:
        """How every pod in this system gets AWS credentials.

        This addon is what makes `AWS::EKS::PodIdentityAssociation` work, and it
        is deliberately chosen over IRSA. IRSA would require an IAM OIDC
        identity provider, which CDK can only create as
        `Custom::AWSCDKOpenIdConnectProvider` -- a Lambda-backed custom resource
        (plus its function and execution role) that fetches the issuer's TLS
        thumbprint at deploy time. Beyond the three extra resources, that custom
        resource is a rollback trap: when an unrelated resource fails,
        CloudFormation cancels the provider's in-flight create while the Lambda
        may already have created the IAM provider, leaving CloudFormation with
        no physical ID. Rollback then deletes with an empty ARN, fails with
        `ValidationError: Invalid ARN: Could not be parsed!`, strands the stack
        in ROLLBACK_FAILED and orphans a real OIDC provider in the account.

        No `addon_version`: unlike a CDK-side constant (see database.py, where
        leaving the version to CDK pinned a dead Aurora 5.7), an omitted addon
        version is resolved by EKS *at deploy time* to the current default for
        this Kubernetes version. Pinning it here would only go stale.
        """
        addon = eks.CfnAddon(
            self,
            "PodIdentityAgent",
            addon_name="eks-pod-identity-agent",
            cluster_name=self.cluster.cluster_name,
            # The agent is a DaemonSet. An addon whose pods cannot be scheduled
            # settles into DEGRADED, and CloudFormation reports that as a failed
            # create -- so this must not race the nodegroup it needs to land on.
            resolve_conflicts="OVERWRITE",
        )
        addon.node.add_dependency(nodegroup)

    def _add_pod_identity(
        self, construct_id: str, *, namespace: str, service_account: str, role: iam.Role
    ) -> eks.CfnPodIdentityAssociation:
        """Bind one IAM role to one ServiceAccount, on the AWS side.

        This is the whole reason no manifest in `k8s/` carries an
        `eks.amazonaws.com/role-arn` annotation: the namespace/name pair is
        named here instead, so renaming the ServiceAccount in a Helm value or a
        YAML file breaks the credential rather than widening it -- the same
        property IRSA's `:sub` condition gave, without the generated JSON.
        """
        return eks.CfnPodIdentityAssociation(
            self,
            construct_id,
            # `self.cluster.cluster_name` (a Ref token), not the plain
            # `self.cluster_name` string: the token is what makes CloudFormation
            # order this after the cluster exists.
            cluster_name=self.cluster.cluster_name,
            namespace=namespace,
            service_account=service_account,
            role_arn=role.role_arn,
        )

    # ----------------------------------------------------------------------
    # Karpenter
    # ----------------------------------------------------------------------
    def _add_karpenter(self) -> None:
        """Karpenter's AWS side only.

        There is deliberately no `karpenter_version` here: the chart version
        belongs to the `helm install` command in k8s/README.md, where whoever
        runs it can see it. A version pinned in Python that nothing in Python
        installs is a value with no owner.
        """
        cluster = self.cluster

        # --- node IAM role + instance profile -----------------------------
        self.karpenter_node_role = iam.Role(
            self,
            "KarpenterNodeRole",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            description="IAM role for Karpenter-launched nodes",
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "AmazonEKSWorkerNodePolicy"
                ),
                iam.ManagedPolicy.from_aws_managed_policy_name("AmazonEKS_CNI_Policy"),
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "AmazonEC2ContainerRegistryReadOnly"
                ),
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "AmazonSSMManagedInstanceCore"
                ),
            ],
        )
        node_role = self.karpenter_node_role
        # This id can match the `${KarpenterNodeInstanceProfile}` placeholder
        # exactly, because the CfnOutput of that name is a child of the *stack*
        # and this is a child of this construct. When each of these was its own
        # stack they collided and one had to be renamed.
        node_instance_profile = iam.InstanceProfile(
            self,
            "KarpenterNodeInstanceProfile",
            role=node_role,
            # Fixed, because k8s/karpenter/10-ec2nodeclass.yaml references it by
            # name. This is the one resource name that cannot be generated.
            instance_profile_name=f"{self.cluster_name}-karpenter-node",
        )

        # Karpenter-launched nodes need to be able to join the cluster.
        # The L2 AccessEntry does not expose kubernetesGroups, and EC2_LINUX
        # entries take no access policies, so the L1 is the right level here.
        eks.CfnAccessEntry(
            self,
            "KarpenterNodeAccessEntry",
            cluster_name=cluster.cluster_name,
            principal_arn=node_role.role_arn,
            type="EC2_LINUX",
        )

        # --- spot/health interruption handling ----------------------------
        interruption_queue = sqs.Queue(
            self,
            "KarpenterInterruptionQueue",
            queue_name=f"{self.cluster_name}-karpenter-interruption",
            retention_period=Duration.minutes(5),
            enforce_ssl=True,
            encryption=sqs.QueueEncryption.SQS_MANAGED,
        )
        interruption_rules = {
            "ScheduledChange": events.EventPattern(
                source=["aws.health"], detail_type=["AWS Health Event"]
            ),
            "SpotInterruption": events.EventPattern(
                source=["aws.ec2"],
                detail_type=["EC2 Spot Instance Interruption Warning"],
            ),
            "RebalanceRecommendation": events.EventPattern(
                source=["aws.ec2"],
                detail_type=["EC2 Instance Rebalance Recommendation"],
            ),
            "InstanceStateChange": events.EventPattern(
                source=["aws.ec2"],
                detail_type=["EC2 Instance State-change Notification"],
            ),
        }
        for name, pattern in interruption_rules.items():
            events.Rule(
                self,
                f"Karpenter{name}Rule",
                event_pattern=pattern,
                targets=[targets.SqsQueue(interruption_queue)],
            )

        # --- controller role + Pod Identity binding ------------------------
        # A plain iam.Role, not cluster.add_service_account(): that helper also
        # creates the Kubernetes ServiceAccount, which belongs in
        # k8s/karpenter/values.yaml. The Pod Identity association pins
        # kube-system/karpenter, so renaming the SA in the Helm values breaks the
        # credential rather than widening it.
        controller_role = self._add_karpenter_controller_role()
        for statement in self._karpenter_controller_statements(
            node_role, node_instance_profile, interruption_queue
        ):
            controller_role.add_to_policy(statement)

        # No `karpenter.sh/discovery` subnet tags. k8s/karpenter/10-ec2nodeclass.yaml
        # selects subnets by id via `${PrivateSubnetIdA/B}` -- see the comment on
        # `private_subnet_ids_in_use` above for the failure that forced the change.
        # The file is still static, readable YAML; it resolves two more
        # placeholders, which is exactly what render.sh is for.

        # Nothing below this point is created by CDK. The controller chart, the
        # EC2NodeClass and the NodePool are applied from k8s/karpenter/.
        self.karpenter_controller_role = controller_role
        self.karpenter_node_instance_profile = node_instance_profile
        self.karpenter_interruption_queue = interruption_queue

    def _add_karpenter_controller_role(self) -> iam.Role:
        """The Karpenter controller's IAM role, reached via Pod Identity.

        `with_session_tags()` is what adds `sts:TagSession` alongside
        `sts:AssumeRole`; the Pod Identity service needs both, and without the
        second the pod gets an AccessDenied at credential-fetch time rather than
        anything that points back here.

        Nothing in the trust policy names the ServiceAccount -- that binding is
        the association created below, not a condition key. This is why the
        whole role is 6 lines where IRSA needed a deferred `CfnJson`.
        """
        role = iam.Role(
            self,
            "KarpenterControllerRole",
            description=(
                "Karpenter controller role, bound to kube-system/karpenter by "
                "an EKS Pod Identity association"
            ),
            assumed_by=iam.ServicePrincipal(
                "pods.eks.amazonaws.com"
            ).with_session_tags(),
        )
        self._add_pod_identity(
            "KarpenterControllerPodIdentity",
            namespace="kube-system",
            # Must match `serviceAccount.name` in k8s/karpenter/values.yaml.
            service_account="karpenter",
            role=role,
        )
        return role

    def _karpenter_controller_statements(
        self,
        node_role: iam.Role,
        node_instance_profile: iam.InstanceProfile,
        interruption_queue: sqs.Queue,
    ) -> List[iam.PolicyStatement]:
        """Karpenter controller permissions, following the upstream v1 policy.

        Everything Karpenter creates, tags or deletes must carry this cluster's
        ownership tag (`kubernetes.io/cluster/<name>: owned`) and a
        `karpenter.sh/nodepool` tag, and every ARN is scoped to this account
        and region. Read-only describes are region-scoped by condition (they
        support no resource-level ARNs).
        """
        cluster_tag = f"kubernetes.io/cluster/{self.cluster_name}"
        region_condition = {"StringEquals": {"aws:RequestedRegion": self.region}}
        ec2_arn = f"arn:{self.partition}:ec2:{self.region}:{self.account}"
        instances = f"{ec2_arn}:instance/*"
        launch_templates = f"{ec2_arn}:launch-template/*"
        created = [
            f"{ec2_arn}:fleet/*",
            instances,
            f"{ec2_arn}:volume/*",
            f"{ec2_arn}:network-interface/*",
            launch_templates,
            f"{ec2_arn}:spot-instances-request/*",
        ]
        owned_request = {
            f"aws:RequestTag/{cluster_tag}": "owned",
            "aws:RequestTag/eks:eks-cluster-name": self.cluster_name,
        }

        return [
            # Pre-existing resources a launch has to reference. None of them is
            # created or changed by these actions, so none carries a cluster tag.
            iam.PolicyStatement(
                sid="KarpenterEC2InstanceAccessActions",
                actions=["ec2:RunInstances", "ec2:CreateFleet"],
                resources=[
                    f"arn:{self.partition}:ec2:{self.region}::image/*",
                    f"arn:{self.partition}:ec2:{self.region}::snapshot/*",
                    f"arn:{self.partition}:ec2:{self.region}:{self.account}:security-group/*",
                    f"arn:{self.partition}:ec2:{self.region}:{self.account}:subnet/*",
                    f"arn:{self.partition}:ec2:{self.region}:{self.account}:capacity-reservation/*",
                ],
            ),
            # Launching from a launch template only if Karpenter created it for
            # this cluster.
            iam.PolicyStatement(
                sid="KarpenterEC2LaunchTemplateAccessActions",
                actions=["ec2:RunInstances", "ec2:CreateFleet"],
                resources=[launch_templates],
                conditions={
                    "StringEquals": {f"aws:ResourceTag/{cluster_tag}": "owned"},
                    "StringLike": {"aws:ResourceTag/karpenter.sh/nodepool": "*"},
                },
            ),
            # Creating instances, fleets, volumes, ENIs and launch templates only
            # when the request tags them as owned by THIS cluster and a NodePool.
            iam.PolicyStatement(
                sid="KarpenterEC2InstanceActionsWithTags",
                actions=["ec2:RunInstances", "ec2:CreateFleet", "ec2:CreateLaunchTemplate"],
                resources=created,
                conditions={
                    "StringEquals": owned_request,
                    "StringLike": {"aws:RequestTag/karpenter.sh/nodepool": "*"},
                },
            ),
            # Tagging at creation time, as part of the three calls above only.
            iam.PolicyStatement(
                sid="KarpenterResourceCreationTagging",
                actions=["ec2:CreateTags"],
                resources=created,
                conditions={
                    "StringEquals": {
                        **owned_request,
                        "ec2:CreateAction": [
                            "RunInstances",
                            "CreateFleet",
                            "CreateLaunchTemplate",
                        ],
                    },
                    "StringLike": {"aws:RequestTag/karpenter.sh/nodepool": "*"},
                },
            ),
            # Later tagging of this cluster's instances, limited to the three tag
            # keys Karpenter sets after launch.
            iam.PolicyStatement(
                sid="KarpenterResourceTagging",
                actions=["ec2:CreateTags"],
                resources=[instances],
                conditions={
                    "StringEquals": {f"aws:ResourceTag/{cluster_tag}": "owned"},
                    "StringLike": {"aws:ResourceTag/karpenter.sh/nodepool": "*"},
                    "StringEqualsIfExists": {
                        "aws:RequestTag/eks:eks-cluster-name": self.cluster_name
                    },
                    "ForAllValues:StringEquals": {
                        "aws:TagKeys": ["eks:eks-cluster-name", "karpenter.sh/nodeclaim", "Name"]
                    },
                },
            ),
            iam.PolicyStatement(
                sid="KarpenterScopedDeletion",
                actions=["ec2:TerminateInstances", "ec2:DeleteLaunchTemplate"],
                resources=[instances, launch_templates],
                conditions={
                    "StringEquals": {f"aws:ResourceTag/{cluster_tag}": "owned"},
                    "StringLike": {"aws:ResourceTag/karpenter.sh/nodepool": "*"},
                },
            ),
            # Describes have no resource-level permissions; region-scoped is the
            # tightest available. This is what makes ICE handling work: the
            # controller re-reads offerings and retries in the other AZ.
            iam.PolicyStatement(
                sid="KarpenterRegionalReads",
                actions=[
                    "ec2:DescribeAvailabilityZones",
                    "ec2:DescribeImages",
                    "ec2:DescribeInstances",
                    "ec2:DescribeInstanceTypeOfferings",
                    "ec2:DescribeInstanceTypes",
                    "ec2:DescribeLaunchTemplates",
                    "ec2:DescribeLaunchTemplateVersions",
                    "ec2:DescribeSecurityGroups",
                    "ec2:DescribeSpotPriceHistory",
                    "ec2:DescribeSubnets",
                    "ec2:DescribeCapacityReservations",
                ],
                resources=["*"],
                conditions=region_condition,
            ),
            iam.PolicyStatement(
                sid="KarpenterSsmAmiReads",
                actions=["ssm:GetParameter", "ssm:GetParameters"],
                resources=[f"arn:{self.partition}:ssm:{self.region}::parameter/aws/service/*"],
            ),
            iam.PolicyStatement(
                sid="KarpenterPricingReads",
                actions=["pricing:GetProducts"],
                resources=["*"],
            ),
            iam.PolicyStatement(
                sid="KarpenterInterruptionQueue",
                actions=[
                    "sqs:DeleteMessage",
                    "sqs:GetQueueUrl",
                    "sqs:GetQueueAttributes",
                    "sqs:ReceiveMessage",
                ],
                resources=[interruption_queue.queue_arn],
            ),
            iam.PolicyStatement(
                sid="KarpenterPassNodeRole",
                actions=["iam:PassRole"],
                resources=[node_role.role_arn],
                conditions={
                    "StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}
                },
            ),
            iam.PolicyStatement(
                sid="KarpenterReadInstanceProfile",
                actions=["iam:GetInstanceProfile"],
                resources=[node_instance_profile.instance_profile_arn],
            ),
            iam.PolicyStatement(
                sid="KarpenterApiServerDiscovery",
                actions=["eks:DescribeCluster"],
                resources=[
                    f"arn:{self.partition}:eks:{self.region}:{self.account}:cluster/{self.cluster_name}"
                ],
            ),
        ]
