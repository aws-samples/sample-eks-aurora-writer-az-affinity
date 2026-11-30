# Pods follow the RDS writer, without risking availability

Pods in a
multi-AZ EKS cluster **prefer** the AZ of the current Aurora writer, and follow it
gradually when it moves. Nothing here can leave a real pod unschedulable, stall a
rollout, or breach a PodDisruptionBudget. Being in the wrong AZ for a while is
allowed.

```
                 az-rebalancer (one long-running pod, a pass every 30 s)
                 │
   1. read  ─────┼──▶ RDS API: which AZ is the writer in?  (two reads must agree)
                 │
   2. patch ─────┼──▶ deployment/web-app  spec.template...preferredDuringScheduling
                 │      values: ["us-east-1b"]      ← soft preference, the only edit
                 │      └─▶ rolling update, surge-first (maxSurge 1, maxUnavailable 0)
                 │
   3. move  ─────┴──▶ once rolled out, pods still in the wrong AZ, one at a time:
                        create a capacity grabber (Job: pause pod, REQUIRED writer AZ,
                          same size as one app pod, negative priority; Kubernetes
                          deletes it after 10 min regardless)
                        Running?       → delete it, evict one stray (PDB) into the room,
                                         wait for the replacement to be Ready, pause 20 s,
                                         next
                        still Pending? → leave it for the next pass (Karpenter adding a node)

   Karpenter (unchanged): a Pending pod's preference is treated as required first,
   so new nodes come up in the writer AZ, and elsewhere if that AZ has no capacity.
```

The capacity grabber is the only pod with a hard AZ rule, and it serves nothing. A real pod
is only evicted after capacity in the writer AZ has been shown to exist. If the
rebalancer stops, pods stay where they are and keep serving.

## What's here

CDK creates only AWS resources. Every Kubernetes object is YAML in `k8s/`, which
`./demo.sh apply` applies for you (or you apply it by hand).

| Path | What it is |
|---|---|
| `rebalancer/rebalancer.py` | The az-rebalancer (stdlib + boto3): a loop, one pass every 30 s |
| `rebalancer/test_rebalancer.py` | Unit tests: `cd rebalancer && python -m unittest -v` |
| `rebalancer/Dockerfile` | Its image |
| `cdk/az_affinity/stack.py` | The one stack, and all its outputs |
| `cdk/az_affinity/foundation.py` | VPC, EKS 1.36, 2-node nodegroup, Karpenter's AWS side |
| `cdk/az_affinity/database.py` | Aurora cluster, writer + reader, one instance per AZ |
| `cdk/az_affinity/rebalancer.py` | The rebalancer's ECR repo and Pod Identity role (`rds:Describe*` only) |
| `cdk/az_affinity/demo.py` | The demo app's ECR repo and Pod Identity role |
| `k8s/cluster/az-rebalancer.yaml` | Installed once per cluster: the capacity-grabber PriorityClass and a read-only node ClusterRole |
| `k8s/demo/30-az-rebalancer.yaml` | The demo app's own az-rebalancer: ServiceAccount, namespaced RBAC, the 1-replica Deployment |
| `k8s/karpenter/` | Karpenter values, EC2NodeClass, NodePools |
| `k8s/demo/` | Demo app Deployment (opted in), Service, PDB, RBAC |
| `k8s/render.sh` | Fills `${Placeholder}` tokens from CDK's outputs, prints to stdout |
| `demo/` | Flask demo page and Dockerfile |

## Prerequisites

- An AWS account that is **not production**: tearing down deletes the Aurora
  cluster and its data. Export its credentials in your shell.
- The AWS CLI v2 and `jq`
- Python 3.10+, Node.js 22 or 24, and the AWS CDK CLI
- `kubectl` (1.36-compatible), `helm` 3 and Docker

From the repo root (`demo.sh` expects the virtual environment at `.venv`):

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r cdk/requirements.txt
npm install -g aws-cdk
```

> **Not used CDK in this account and Region before?** Bootstrap it once, or
> `./demo.sh deploy` fails:
>
> ```bash
> (cd cdk && cdk bootstrap)
> ```

## Quick start: `./demo.sh` does everything

You don't need any of the manual steps further down. Run these four commands from
the repo root, in order:

```bash
./demo.sh deploy
./demo.sh build
./demo.sh apply
./demo.sh ui
```

| Command | What it does |
|---|---|
| `./demo.sh deploy` | Reads your IAM role from `aws sts get-caller-identity` and gives it cluster-admin access to EKS (`operatorRoleArn`). Looks up your public IP with `checkip.amazonaws.com` and makes it the only address the EKS API accepts (`operatorCidr`, as a `/32`). Runs `cdk deploy`, which asks you to approve the IAM changes, then writes the stack outputs to `k8s/outputs.json` and checks that every placeholder in `k8s/` resolves. Set `OPERATOR_ROLE_ARN` or `OPERATOR_CIDR` to override either value. If your IP changes, run it again. |
| `./demo.sh build` | Logs Docker in to ECR. Tags each image with a hash of its source directory, builds it for `linux/amd64` and pushes it. An image whose tag is already in ECR is skipped, so running it again after no change does nothing. `./demo.sh build demo` or `./demo.sh build rebalancer` builds just one. |
| `./demo.sh apply` | Updates your kubeconfig and looks up the Aurora writer's current AZ. Checks that the images for the current source are in ECR. Then applies, in order: the namespace and the az-rebalancer's cluster-wide pieces; Karpenter `1.14.0` with Helm, waiting until it's ready; the EC2NodeClass and NodePools; and the demo app with its own az-rebalancer. Waits for the rollout to finish. Safe to run again. |
| `./demo.sh ui` | Starts `kubectl proxy` and opens the demo page. Ctrl-C stops it. |

Then, to watch it work:

| Command | What it does |
|---|---|
| `./demo.sh failover` | Fails the Aurora writer over to the other AZ. |
| `./demo.sh scale 40` | Scales the demo app to 40 replicas, more than the writer AZ's nodes hold. |
| `./demo.sh logs` | Follows the az-rebalancer's decisions. |
| `./demo.sh status` | Prints the writer and preferred AZ, pods per AZ, nodes, capacity grabbers and recent decisions. |
| `./demo.sh stop` / `start` | Stops the az-rebalancer and deletes its capacity grabbers, or starts it again. Pods stay where they are while it's stopped. |
| `./demo.sh destroy` | Deletes everything after you confirm: the Kubernetes objects, Karpenter and the nodes it launched, then the stack (`cdk destroy`). |

## Manual deploy, step by step

Only if you'd rather run each step yourself, or want to see what `demo.sh` does.
Each step is one `demo.sh` command. Run everything from the repo root unless a
step says otherwise.

### 1. Deploy the AWS resources (`./demo.sh deploy`)

`operatorRoleArn` is the IAM role that gets cluster-admin `kubectl` access. Use the
`iam::…:role/Name` form, not an `sts::…:assumed-role/…` session ARN.

`operatorCidr` is required too: the EKS API endpoint accepts connections only from
these CIDRs (comma-separated; `0.0.0.0/0` is refused). If your IP changes, deploy
again with the new one, or `kubectl` will time out.

```bash
cd cdk
cdk deploy --context operatorRoleArn=arn:aws:iam::<acct>:role/<role> \
  --context operatorCidr=$(curl -s https://checkip.amazonaws.com)/32 \
  --outputs-file ../k8s/outputs.json
cd .. && ./k8s/render.sh --check        # every placeholder resolves? applies nothing
```

Optional context values: `clusterName` (`az-affinity-demo`), `kubernetesVersion`
(`1.36`), `engine` (`aurora-mysql` or `aurora-postgresql`) and `engineVersion`.

### 2. Build and push the two images (`./demo.sh build`)

CDK creates the ECR repositories, not the images. The build commands, with your
account filled in, are stack outputs. ECR tags are immutable, so pick a new tag
for every build (`demo.sh` uses a hash of the source):

```bash
export DemoImageTag=v1 RebalancerImageTag=v1
TAG=$RebalancerImageTag; eval "$(jq -r '.AzAffinityStack.RebalancerBuildAndPushCommand' k8s/outputs.json)"
TAG=$DemoImageTag;       eval "$(jq -r '.AzAffinityStack.BuildAndPushCommand' k8s/outputs.json)"
```

`--platform linux/amd64` (already in those commands) matters on Apple Silicon:
the NodePools are amd64.

### 3. Apply the Kubernetes half (`./demo.sh apply`)

The manifests need three values at apply time: the writer's current AZ, and the
two image tags from step 2 (still exported).

```bash
aws eks update-kubeconfig --name az-affinity-demo --region <region>

DB=$(jq -r '.AzAffinityStack.DbClusterIdentifier' k8s/outputs.json)
WRITER=$(aws rds describe-db-clusters --db-cluster-identifier "$DB" \
  --query 'DBClusters[0].DBClusterMembers[?IsClusterWriter].DBInstanceIdentifier' --output text)
export WriterAz=$(aws rds describe-db-instances --db-instance-identifier "$WRITER" \
  --query 'DBInstances[0].AvailabilityZone' --output text)

# The namespace, and the az-rebalancer's cluster-wide pieces (once per cluster).
./k8s/render.sh k8s/demo/00-namespace.yaml k8s/cluster | kubectl apply -f -

# Karpenter: controller, then the resources it reconciles.
./k8s/render.sh k8s/karpenter/values.yaml \
  | helm upgrade --install karpenter oci://public.ecr.aws/karpenter/karpenter \
      --version 1.14.0 --namespace kube-system --wait -f -
./k8s/render.sh k8s/karpenter/10-ec2nodeclass.yaml \
    k8s/karpenter/20-nodepool.yaml k8s/karpenter/21-nodepool-small.yaml | kubectl apply -f -

# The demo app and its own az-rebalancer.
./k8s/render.sh k8s/demo | kubectl apply -f -
```

### 4. Open the demo page (`./demo.sh ui`)

The demo has no public endpoint (ClusterIP only). Reach it through the API server:

```bash
kubectl proxy &
open http://localhost:8001/api/v1/namespaces/demo/services/web-app:80/proxy/
```

The page shows the writer's AZ, the AZ the Deployment prefers, this pod's own
preference and where it runs, pods per AZ, same-AZ vs cross-AZ query latency, nodes,
the PDB, **the rebalancer's capacity grabbers**, its status and its recent decisions
(read from its log). Controls: fail over Aurora, and scale the Deployment. A "How it
works" card at the top highlights which step the system is in right now.

## Day-to-day

`./demo.sh logs`, `status`, `stop` and `start` wrap these:

```bash
# Follow every decision (one JSON line each; routine status lines only when they change)
kubectl -n demo logs deploy/az-rebalancer -f

# Capacity grabbers: Pending = waiting for capacity in the writer AZ; Running = about to be used
kubectl -n demo get pods -l az-rebalancer/capacity-grabber=true -o wide

# Pause / resume the rebalancer (pods stay where they are while it's stopped)
kubectl -n demo scale deploy/az-rebalancer --replicas=0   # or 1
```

## Opting a workload in

1. Label the **Deployment** `az-rebalancer/enabled: "true"`.
2. Give its pod template a soft zone preference (any starting AZ), resource
   requests, a PDB, `maxSurge: 1` / `maxUnavailable: 0`, and the no-op
   `topologySpreadConstraints` on `topology.kubernetes.io/region`. That last one
   switches off the scheduler's default zone spreading, which otherwise pulls
   replacements back to the old AZ. See `k8s/demo/20-deployment.yaml`.
3. Give its namespace an az-rebalancer: copy `k8s/demo/30-az-rebalancer.yaml`,
   change `namespace: demo` (and the ClusterRoleBinding's name) to the app's
   namespace, and set `DB_CLUSTER_ID` to **that app's** database. Add a Pod
   Identity association for `<namespace>/az-rebalancer` with `rds:Describe*` on
   that database, as `cdk/az_affinity/rebalancer.py` does for `demo`.

Several apps in one namespace that follow the same database share that
namespace's az-rebalancer: label each Deployment and it handles them all, each with
its own capacity grabbers. Apps that follow different databases go in their own
namespaces, each with its own az-rebalancer.

Requirements: at least 2 replicas (the rebalancer never evicts below that), a
`matchLabels`-only selector, a name of at most 63 characters, and clean shutdown on
SIGTERM.

To opt out, remove the label. The preference stays as it last was, and nothing
moves the pods again.

## Demo-grade choices

- Encryption at rest uses AWS managed keys (Aurora, Secrets Manager, ECR,
  CloudWatch Logs) and SSE-SQS for the queue. Use customer managed KMS keys
  where your data classification or compliance framework requires them.
- The database secret is not rotated, and deletion protection is off so
  `cdk destroy` removes everything. Turn on both for any non-demo use.
- Single NAT gateway. 7-day backups, `RemovalPolicy.DESTROY`. ECR repos are
  `empty_on_delete`.
- Aurora Serverless v2 with scale-to-zero (0–2 ACU, auto-pauses after 5 min
  idle), so a demo left running costs storage, not instance hours. Both members
  pause and resume together (the reader is promotion tier 1), and a failover
  still moves the writer to the other AZ. Nothing holds a connection while
  idle: pod health checks don't touch the database, and the page only probes it
  while a browser has it open. Expect ~15 s on the first page load after a
  pause. The rebalancer is unaffected (it only uses the RDS API, which
  works while the database is paused). Scale-to-zero needs Aurora MySQL ≥ 3.08 or
  PostgreSQL ≥ 13.15; the pinned defaults qualify.
- `MAX_REPLICAS` (100) on the demo is the only provisioning ceiling: the
  NodePools have no `limits:` on purpose.
- `k8s/karpenter/21-nodepool-small.yaml` narrows to `t3.small`/`t3.medium` so
  scale-out is visible. It is safe only because the unrestricted `default` pool
  sits below it by `weight`.
- Re-applying `k8s/demo/20-deployment.yaml` resets replicas to 10. Its zone
  preference is rendered from the writer's current AZ (`${WriterAz}`, looked up by
  `./demo.sh apply`), so re-applying doesn't move pods to a stale AZ.

## Teardown

`./demo.sh destroy` does all of this. By hand, delete the Kubernetes objects first,
so Karpenter's EC2 instances aren't left running:

```bash
# render.sh needs these set, but a delete doesn't use their values.
export WriterAz=unused DemoImageTag=unused RebalancerImageTag=unused
./k8s/render.sh k8s/demo | kubectl delete -f -
./k8s/render.sh k8s/cluster | kubectl delete -f -
./k8s/render.sh k8s/karpenter/10-ec2nodeclass.yaml \
    k8s/karpenter/20-nodepool.yaml k8s/karpenter/21-nodepool-small.yaml | kubectl delete -f -
helm uninstall karpenter -n kube-system
cd cdk && cdk destroy --context operatorRoleArn=<arn> --context operatorCidr=<cidr>
```

## Troubleshooting

| Symptom | Cause |
|---|---|
| `ModuleNotFoundError: No module named 'aws_cdk'` | The venv isn't activated |
| Rebalancer logs `pass_failed` with `AccessDenied` from RDS | Pod Identity association missing, or the ServiceAccount isn't `demo/az-rebalancer` |
| Rebalancer logs `HTTP 403` | RBAC missing in that app namespace (step 3 of "Opting a workload in") |
| Rebalancer logs `writer_az_unsettled` | Mid-failover; the next pass (30 s) retries |
| Rebalancer logs `skip_not_settled` repeatedly | The Deployment isn't fully rolled out and Ready; check `kubectl rollout status` |
| A capacity grabber stays Pending | No capacity in the writer AZ (ICE), or nothing the app could run on. `kubectl -n demo describe pod <capacity grabber>` and Karpenter's logs. Nothing is evicted meanwhile |
| Rebalancer logs `evict_blocked_by_pdb` | The PDB allows no disruption right now; retried next pass |
| Pods `exec format error` | Image built without `--platform linux/amd64` |

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
