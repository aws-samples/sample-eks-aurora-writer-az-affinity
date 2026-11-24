# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Database: Aurora cluster (writer + one reader), private, EKS-only access.

Database half of the stack. Outputs are declared in
`stack.py` -- see the note there.
"""
from typing import List, Optional

from aws_cdk import Duration, RemovalPolicy
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_rds as rds
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

from .base import StackScoped

_MYSQL = "aurora-mysql"
_POSTGRES = "aurora-postgresql"

# Pinned, explicitly, because the alternative is broken. `DatabaseClusterEngine
# .AURORA_MYSQL` reads like "let RDS pick the current default" but is not: it
# hard-codes major version 5.7 and parameter group family `aurora-mysql5.7`.
# Aurora MySQL 2 (5.7-compatible) is end-of-life, so `default.aurora-mysql5.7` no
# longer exists in any region and the DBCluster fails to create with a 404 on the
# parameter group -- after the ~15 minutes the EKS cluster ahead of it took.
# Verified against this region on 2026-08-21: no 5.7 version is offered at all,
# and 8.0.mysql_aurora.3.10.3 is what `describe-db-engine-versions --default-only`
# returns. The same applies to `AURORA_POSTGRESQL`, which pins nothing and
# therefore drifts silently with whatever RDS defaults to.
#
# So: two constants, both MySQL 8.0 / PostgreSQL 17 era, overridable per deploy
# with `--context engineVersion=...`. Re-check them with
#   aws rds describe-db-engine-versions --engine aurora-mysql --default-only
_DEFAULT_MYSQL_VERSION = rds.AuroraMysqlEngineVersion.VER_3_10_3      # MySQL 8.0
_DEFAULT_POSTGRES_VERSION = rds.AuroraPostgresEngineVersion.VER_17_7


class Database(StackScoped):
    """Aurora cluster whose writer AZ is the signal the rest of the system tracks.

    Two Serverless v2 instances across the VPC's two AZs, so a failover always
    moves the writer to the other AZ -- which is the event az-rebalancer reacts
    to. Instance identifiers are fixed (not generated) so the rebalancer's and the
    demo's IAM policies can be scoped to exact ARNs.
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        vpc: ec2.IVpc,
        cluster_security_group_id: str,
        name_prefix: str = "az-affinity-demo",
        engine: str = _MYSQL,
        engine_version: Optional[str] = None,
    ) -> None:
        super().__init__(scope, construct_id)

        if engine not in (_MYSQL, _POSTGRES):
            raise ValueError(
                f"Unsupported engine {engine!r}; expected {_MYSQL!r} or {_POSTGRES!r}"
            )

        self.engine_family = engine
        self.port = 3306 if engine == _MYSQL else 5432
        self.database_name = "demo"
        db_identifier = f"{name_prefix}-db"

        cluster_engine = self._build_engine(engine, engine_version)

        # Inbound only from the EKS cluster security group. Both the managed node
        # group and Karpenter-launched nodes use that SG, so this covers every
        # pod without opening the database to the VPC at large.
        self.db_security_group = ec2.SecurityGroup(
            self,
            "AuroraSecurityGroup",
            vpc=vpc,
            description="Aurora access from the EKS cluster security group only",
            allow_all_outbound=False,
        )
        self.db_security_group.add_ingress_rule(
            # Imported by id rather than passed as an object because this SG is
            # created by EKS, not by CDK -- the L2 only exposes its id.
            peer=ec2.SecurityGroup.from_security_group_id(
                self, "EksClusterSecurityGroup", cluster_security_group_id
            ),
            connection=ec2.Port.tcp(self.port),
            description="EKS pods to Aurora",
        )

        self.db_cluster = rds.DatabaseCluster(
            self,
            "Aurora",
            cluster_identifier=db_identifier,
            engine=cluster_engine,
            vpc=vpc,
            vpc_subnets=ec2.SubnetSelection(
                subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS
            ),
            security_groups=[self.db_security_group],
            # Aurora places cluster members across the subnet group's AZs itself;
            # with a 2-AZ subnet group and 2 instances that is one per AZ. There
            # is no per-instance AZ pin in the Aurora API.
            writer=rds.ClusterInstance.serverless_v2(
                "Instance1",
                instance_identifier=f"{db_identifier}-instance-1",
                publicly_accessible=False,
                auto_minor_version_upgrade=True,
                enable_performance_insights=True,
            ),
            readers=[
                rds.ClusterInstance.serverless_v2(
                    "Instance2",
                    instance_identifier=f"{db_identifier}-instance-2",
                    # Tier 0/1: first failover candidate, and scales/pauses
                    # together with the writer rather than independently.
                    scale_with_writer=True,
                    publicly_accessible=False,
                auto_minor_version_upgrade=True,
                enable_performance_insights=True,
                )
            ],
            # Serverless v2 with scale-to-zero: 0 ACU means both instances
            # auto-pause after the idle window and resume (~15 s) on the next
            # connection. Nothing in the demo holds a connection open -- the
            # pods' health checks don't touch the DB and the page only probes
            # it while a browser has it open -- so an idle demo costs storage
            # only. Needs Aurora MySQL >= 3.08 / PostgreSQL >= 13.15; both
            # defaults above qualify.
            serverless_v2_min_capacity=0,
            serverless_v2_max_capacity=2,
            serverless_v2_auto_pause_duration=Duration.minutes(5),
            # CDK generates the Secrets Manager secret; no password is written
            # anywhere in this repo.
            credentials=rds.Credentials.from_generated_secret(
                "demoadmin", secret_name=f"{db_identifier}/credentials"
            ),
            default_database_name=self.database_name,
            storage_encrypted=True,
            # IAM database authentication is available alongside the password.
            # The demo itself still connects with the generated secret.
            iam_authentication=True,
            # Enhanced monitoring: CDK creates the monitoring role for us.
            monitoring_interval=Duration.seconds(60),
            backup=rds.BackupProps(retention=Duration.days(7)),
            # 7 days is Performance Insights' free retention tier.
            enable_performance_insights=True,
            # DEMO-GRADE: DESTROY on stack deletion. Nothing
            # here is tuned for production durability (out of scope for a demo).
            removal_policy=RemovalPolicy.DESTROY,
        )

        self.db_secret: secretsmanager.ISecret = self.db_cluster.secret
        # A fixed, readable logical ID instead of CDK's generated
        # `...AuroraSecret<hash>`. Secret scanners read "Secret" next to a long
        # hex string as a leaked credential, even though it's only a name.
        self.db_cluster.node.find_child("Secret").node.default_child.override_logical_id(
            "DatabaseCredentials"
        )

        self.instance_arns: List[str] = [
            f"arn:{self.partition}:rds:{self.region}:{self.account}:db:{db_identifier}-instance-1",
            f"arn:{self.partition}:rds:{self.region}:{self.account}:db:{db_identifier}-instance-2",
        ]

    @staticmethod
    def _build_engine(engine: str, engine_version: Optional[str]):
        """Always a concretely-versioned engine -- never CDK's unversioned default.

        See `_DEFAULT_MYSQL_VERSION` above for why: the unversioned constants are
        either pinned to a dead version or pinned to nothing at all.
        """
        if engine == _MYSQL:
            if engine_version:
                # The major version drives the parameter group family, and it is
                # not always "8.0": Aurora MySQL 8.4 versions look like
                # `8.4.mysql_aurora.8.4.7` and need family `aurora-mysql8.4`.
                # CDK's `of()` defaults the major to 8.0, which would silently
                # pair an 8.4 engine with an 8.0 family, so derive it instead.
                major = ".".join(engine_version.split(".")[:2])
                version = rds.AuroraMysqlEngineVersion.of(engine_version, major)
            else:
                version = _DEFAULT_MYSQL_VERSION
            return rds.DatabaseClusterEngine.aurora_mysql(version=version)

        if engine_version:
            version = rds.AuroraPostgresEngineVersion.of(
                engine_version, engine_version.split(".")[0]
            )
        else:
            version = _DEFAULT_POSTGRES_VERSION
        return rds.DatabaseClusterEngine.aurora_postgres(version=version)
