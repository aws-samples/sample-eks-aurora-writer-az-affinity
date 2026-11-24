# `k8s/` — every Kubernetes object in this system

CDK provisions the AWS side. Everything Kubernetes lives here, as YAML you apply
by hand.

That split is deliberate. The behaviour of this system *is* its Kubernetes
configuration — the weight-100 soft preference, the all-AZs NodePool
requirement, `maxUnavailable: 0`, the capacity grabber PriorityClass. Embedded in CDK
as Python dicts those become invisible: unreadable in review, undiffable, and
inspectable only by synthesizing CloudFormation and un-escaping a JSON string.
Here they can be read, commented, and pointed at.

## Rendering

**Nothing here is applied for you.** There is no deploy script, no wrapper, no
automation that talks to the cluster. You run the `kubectl apply` and `helm
install` commands below yourself. `render.sh` is a text substitution and nothing
else — it never contacts the cluster and runs no `kubectl`, `helm`, or `aws`.

Several manifests need a value that only exists after `cdk deploy` —
cluster name and endpoint, DB endpoints, the AZ names, the private subnet ids,
the node instance profile, the interruption queue, the image URI — so they carry a
`${Placeholder}` token. **A placeholder's name is exactly its CloudFormation
output name**, so there is no mapping table to drift: `${ClusterName}` means "the
stack output called `ClusterName`".

```bash
cdk deploy --outputs-file k8s/outputs.json         # once, after any deploy

./k8s/render.sh --check                # do all placeholders resolve? writes nothing
./k8s/render.sh k8s/demo/20-deployment.yaml        # read one, substituted
./k8s/render.sh k8s/demo | kubectl apply -f -
```

**`render.sh` writes to stdout.** It takes files or directories and streams the
substituted YAML; you pipe it into `kubectl apply -f -` or `helm -f -`. There is no
`k8s/rendered/` and no second copy of any manifest on disk — one set of files, and
the substituted text only ever exists inside a pipe.

It does not substitute in place either, which would be worse than either option: it
destroys the token, so a file could be rendered exactly once and would then contain
one account's endpoints and resource names — no redeploy, no second region, nothing to
commit that isn't account-specific.

If a token has no matching output, `render.sh` exits non-zero naming the file and
the token, and — because it is a pipe — `kubectl` gets nothing and applies nothing.
A missing `CfnOutput` fails here with a clear message rather than as a confusing
`kubectl` error later. Files with no placeholders pass through byte-for-byte.

Reading `k8s/*.yaml` directly is the normal way to review this system; the tokens
are the point. Only `kubectl` needs them resolved, and that is what the pipe is for.

## Apply order

```bash
# 1. The namespace, and the az-rebalancer's cluster-wide pieces (once per cluster)
./k8s/render.sh k8s/demo/00-namespace.yaml k8s/cluster | kubectl apply -f -

# 2. Karpenter -- controller first, then the CRs it reconciles
./k8s/render.sh k8s/karpenter/values.yaml \
  | helm install karpenter oci://public.ecr.aws/karpenter/karpenter \
      --version 1.14.0 --namespace kube-system -f -
./k8s/render.sh k8s/karpenter/10-ec2nodeclass.yaml \
    k8s/karpenter/20-nodepool.yaml k8s/karpenter/21-nodepool-small.yaml \
  | kubectl apply -f -

# 3. The demo app and its own az-rebalancer -- both images pushed to ECR first
./k8s/render.sh k8s/demo | kubectl apply -f -
```

The only order that matters: **the namespace and cluster-wide pieces first** (a
Role can't be created in a namespace that doesn't exist, and the rebalancer binds
to the shared ClusterRole), and **Karpenter's controller before its CRs**.

## Files

| Path | Notes |
|---|---|
| `karpenter/values.yaml` | Helm values for the controller |
| `karpenter/10-ec2nodeclass.yaml` | Subnets pinned by id, one per AZ |
| `karpenter/20-nodepool.yaml` | **All AZs, no `limits:`, no instance narrowing.** The fallback pool. Read its header before editing |
| `karpenter/21-nodepool-small.yaml` | `t3.small`/`t3.medium`, `weight: 100`, falls through to `default` on ICE |
| `demo/00-namespace.yaml` | PSA `restricted` enforced |
| `demo/10-rbac.yaml` | Demo page's read access (including the rebalancer's pod and log), and the replica stepper's `patch` |
| `demo/20-deployment.yaml` | Opted in by label. Soft zone preference, surge-first rollout, PDB, `preStop` |
| `demo/30-az-rebalancer.yaml` | The demo app's own az-rebalancer: ServiceAccount, a Role limited to `demo` (patch Deployments, evict pods, create/delete capacity-grabber Jobs and their pods), a binding to the node ClusterRole, and the 1-replica `Recreate` Deployment with a heartbeat liveness probe. Copy it into another app's namespace, with that app's `DB_CLUSTER_ID` |
| `cluster/az-rebalancer.yaml` | Once per cluster: the capacity-grabber PriorityClass (`-100`, `preemptionPolicy: Never`) and the read-only node ClusterRole |

## What the rebalancer changes, and nothing else

- **One field per opted-in Deployment:** the `values` of its
  `preferredDuringSchedulingIgnoredDuringExecution` zone term. Other preferred
  terms are kept. It never adds a `required` rule to a Deployment.
- **Capacity grabbers, in the app's namespace.** Created, left alone while Pending, deleted
  when Running (to free the room) or no longer needed.
- **Evictions of the app's pods**, through the Eviction API, so a PDB can refuse.
  One at a time: each eviction has its own capacity grabber first, and the next waits for
  the previous replacement to be Ready, plus a 20 s pause. Only from a
  Deployment that is fully rolled out and Ready, with at least 2 replicas.

`demo/20-deployment.yaml` takes its zone value from `${WriterAz}`, the writer's AZ
at apply time, which `./demo.sh apply` looks up (or pass `WriterAz=<az>` to
`render.sh`). There is deliberately no fixed default: re-applying a stale AZ would
move the whole fleet to the wrong AZ until the next rebalancer run. To see which AZ
a workload prefers right now, read the live object:

```bash
kubectl -n demo get deploy web-app \
  -o jsonpath='{.spec.template.spec.affinity.nodeAffinity.preferredDuringSchedulingIgnoredDuringExecution[0].preference.matchExpressions[0].values}'
```
