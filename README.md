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
you apply by hand.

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

## Quick start: `./demo.sh`

Every step below is wrapped in one script. With the demo account's credentials exported:

```bash
./demo.sh deploy        # cdk deploy (you approve IAM changes) + refresh k8s/outputs.json
./demo.sh build         # build + push both images (or: build rebalancer | build demo)
./demo.sh apply         # apply every manifest, restart the demo app
./demo.sh ui            # kubectl proxy + open the page
./demo.sh status        # writer AZ, pods per AZ, nodes, capacity grabbers, recent decisions
./demo.sh scale 40      # push past what the writer-AZ nodes hold
./demo.sh failover      # move the Aurora writer
./demo.sh logs          # follow the az-rebalancer's decisions
./demo.sh stop | start  # stop / start the az-rebalancer
```

The sections below are what the script does, step by step.

## Prerequisites

- Python 3.10+, Node 22/24
- `kubectl` (1.36-compatible) and `helm` 3
- Docker
- Credentials for a **non-production** account. `cdk destroy` deletes the Aurora
  cluster and its data.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r cdk/requirements.txt
npm install -g aws-cdk
```

## 1. Deploy the AWS resources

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
(`1.36`), `engine` (`aurora-mysql` or `aurora-postgresql`), `engineVersion`,


## 2. Build and push the two images

CDK creates the ECR repositories, not the images. The ready-made commands, with
your account filled in, are stack outputs. Run them from the repo root:

```bash
eval "$(jq -r '.AzAffinityStack.RebalancerBuildAndPushCommand' k8s/outputs.json)"
eval "$(jq -r '.AzAffinityStack.BuildAndPushCommand' k8s/outputs.json)"   # demo app
```

`--platform linux/amd64` (already in those commands) matters on Apple Silicon:
the NodePools are amd64.

## 3. Apply the Kubernetes half

```bash
aws eks update-kubeconfig --name az-affinity-demo --region <region>

# The namespace, and the az-rebalancer's cluster-wide pieces (once per cluster).
./k8s/render.sh k8s/demo/00-namespace.yaml k8s/cluster | kubectl apply -f -

# Karpenter: controller, then the resources it reconciles.
./k8s/render.sh k8s/karpenter/values.yaml \
  | helm install karpenter oci://public.ecr.aws/karpenter/karpenter \
      --version 1.14.0 --namespace kube-system -f -
./k8s/render.sh k8s/karpenter/10-ec2nodeclass.yaml \
    k8s/karpenter/20-nodepool.yaml k8s/karpenter/21-nodepool-small.yaml | kubectl apply -f -

# The demo app and its own az-rebalancer.
./k8s/render.sh k8s/demo | kubectl apply -f -
```

## 4. Open the demo page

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
- Single NAT gateway. 1-day backups, `RemovalPolicy.DESTROY`. ECR repos are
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

Kubernetes first, so Karpenter's EC2 instances aren't orphaned:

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
