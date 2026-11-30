#!/usr/bin/env bash
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
# One script for the whole demo. Run from anywhere; needs AWS credentials for the
# demo account exported in the shell.
#
#   ./demo.sh deploy        cdk deploy (asks you to approve IAM changes), refresh k8s/outputs.json
#   ./demo.sh build [what]  build + push images: rebalancer | demo | all (default)
#   ./demo.sh apply         install Karpenter, apply every Kubernetes manifest
#   ./demo.sh start         start the az-rebalancer (it checks every 30 s)
#   ./demo.sh stop          stop it and delete its capacity grabbers (app pods stay put)
#   ./demo.sh logs          follow the az-rebalancer's decisions
#   ./demo.sh status        pods per AZ, nodes, capacity grabbers, recent decisions
#   ./demo.sh scale N       scale the demo app to N replicas
#   ./demo.sh failover      fail over the Aurora writer to the other AZ
#   ./demo.sh ui            kubectl proxy + open the demo page
#   ./demo.sh destroy       delete everything: Kubernetes objects, Karpenter's nodes, the stack
set -euo pipefail
cd "$(dirname "$0")"

STACK=AzAffinityStack
OUTPUTS=k8s/outputs.json
NS_APP=demo
NS_RB=demo           # the az-rebalancer runs in the app's own namespace
KARPENTER_VERSION=1.14.0

out() { jq -r ".${STACK}.$1" "$OUTPUTS"; }

need_aws() {
  aws sts get-caller-identity --query Arn --output text >/dev/null 2>&1 \
    || { echo "No working AWS credentials in this shell." >&2; exit 1; }
}

region() { [ -f "$OUTPUTS" ] && out Region || echo "${DEMO_REGION:-us-east-1}"; }

# Pin every aws/cdk call to the stack's region. A stray AWS_REGION in the shell
# (e.g. us-west-2) would otherwise make `cdk deploy` build a second, brand-new
# copy of the whole stack in that region.
export AWS_REGION="$(region)" AWS_DEFAULT_REGION="$(region)" CDK_DEFAULT_REGION="$(region)"

refresh_outputs() {
  aws cloudformation describe-stacks --stack-name "$STACK" --region "$(region)" \
    --query 'Stacks[0].Outputs' --output json \
  | jq "{${STACK}: (map({(.OutputKey): .OutputValue}) | add)}" > "$OUTPUTS"
  ./k8s/render.sh --check
}

kubeconfig() {
  aws eks update-kubeconfig --name "$(out ClusterName)" --region "$(region)" >/dev/null
}

cmd_logs() {
  kubectl -n "$NS_RB" logs deploy/az-rebalancer -f --tail=50
}

# The IAM role that gets cluster-admin kubectl access: the one in this shell.
# assumed-role/<Role>/<session> -> the role ARN that EKS access entries accept.
operator_role() {
  echo "${OPERATOR_ROLE_ARN:-$(aws sts get-caller-identity --query Arn --output text \
    | sed -E 's#^arn:aws:sts::([0-9]+):assumed-role/([^/]+)/.*#arn:aws:iam::\1:role/\2#')}"
}

# Who may reach the EKS API endpoint: your current public IP unless
# OPERATOR_CIDR is set (comma-separate several). Redeploy if your IP changes.
operator_cidr() {
  echo "${OPERATOR_CIDR:-$(curl -fsS https://checkip.amazonaws.com | tr -d '[:space:]')/32}"
}

cdk_cmd() {  # cdk <command> with the two required context values
  local role cidr; role=$(operator_role); cidr=$(operator_cidr)
  echo "operatorRoleArn: $role"
  echo "operatorCidr:    $cidr"
  ( cd cdk && source ../.venv/bin/activate && cdk "$@" --context operatorRoleArn="$role" --context operatorCidr="$cidr" )
}

cmd_deploy() {
  need_aws
  cdk_cmd deploy
  refresh_outputs
}

# ECR tags are immutable, so each image's tag is a hash of its source directory:
# the same source always gives the same tag, and any change gives a new one.
# build and apply both derive it, so there is nothing to store or pass around.
image_tag() {
  find "$1" -type f ! -name .DS_Store ! -path '*/__pycache__/*' -print0 | LC_ALL=C sort -z \
    | xargs -0 shasum -a 256 | shasum -a 256 | cut -c1-12
}

image_exists() {  # repo-uri tag
  aws ecr describe-images --region "$(region)" --repository-name "${1#*/}" \
    --image-ids imageTag="$2" >/dev/null 2>&1
}

build_one() {  # dir output-name
  local repo tag
  repo=$(out "$2"); tag=$(image_tag "$1")
  if [ "$repo" = null ]; then echo "No $2 output -- run ./demo.sh deploy first." >&2; exit 1; fi
  if image_exists "$repo" "$tag"; then echo "$1: $repo:$tag already pushed"; return; fi
  # linux/amd64: the NodePools are amd64, and Apple Silicon builds arm64 by default.
  docker build --platform linux/amd64 -t "$repo:$tag" "$1" && docker push "$repo:$tag"
}

cmd_build() {
  need_aws
  [ -f "$OUTPUTS" ] || refresh_outputs
  local what="${1:-all}" registry
  registry=$(out DemoRepositoryUri); registry="${registry%%/*}"
  aws ecr get-login-password --region "$(region)" | docker login --username AWS --password-stdin "$registry"
  if [ "$what" = all ] || [ "$what" = rebalancer ]; then build_one rebalancer RebalancerRepositoryUri; fi
  if [ "$what" = all ] || [ "$what" = demo ]; then build_one demo DemoRepositoryUri; fi
}

writer_az() {
  local w
  w=$(aws rds describe-db-clusters --db-cluster-identifier "$(out DbClusterIdentifier)" --region "$(region)" \
      --query 'DBClusters[0].DBClusterMembers[?IsClusterWriter].DBInstanceIdentifier' --output text)
  aws rds describe-db-instances --db-instance-identifier "$w" --region "$(region)" \
      --query 'DBInstances[0].AvailabilityZone' --output text
}

cmd_apply() {
  need_aws; kubeconfig
  # The Deployment's zone preference is rendered from the writer's AZ right now,
  # so re-applying never drags the fleet to a stale AZ.
  export WriterAz; WriterAz=$(writer_az)
  echo "writer AZ: $WriterAz"
  export DemoImageTag RebalancerImageTag
  DemoImageTag=$(image_tag demo); RebalancerImageTag=$(image_tag rebalancer)
  image_exists "$(out DemoRepositoryUri)" "$DemoImageTag" &&
    image_exists "$(out RebalancerRepositoryUri)" "$RebalancerImageTag" ||
    { echo "Images for the current source aren't in ECR -- run ./demo.sh build first." >&2; exit 1; }
  ./k8s/render.sh k8s/demo/00-namespace.yaml k8s/cluster | kubectl apply -f -
  # Karpenter's controller and CRDs first: the EC2NodeClass and NodePools below
  # can't be applied until the CRDs exist. upgrade --install is safe to rerun.
  ./k8s/render.sh k8s/karpenter/values.yaml \
    | helm upgrade --install karpenter oci://public.ecr.aws/karpenter/karpenter \
        --version "$KARPENTER_VERSION" --namespace kube-system --wait -f -
  ./k8s/render.sh k8s/karpenter/10-ec2nodeclass.yaml \
      k8s/karpenter/20-nodepool.yaml k8s/karpenter/21-nodepool-small.yaml | kubectl apply -f -
  ./k8s/render.sh k8s/demo | kubectl apply -f -
  # A new image means a new tag, which changes the pod template and rolls the
  # Deployment by itself; unchanged source changes nothing.
  kubectl -n "$NS_APP" rollout status deploy/web-app --timeout=15m
}

cmd_start() {
  kubectl -n "$NS_RB" scale deploy/az-rebalancer --replicas=1
  kubectl -n "$NS_RB" rollout status deploy/az-rebalancer --timeout=2m
}

cmd_stop() {
  kubectl -n "$NS_RB" scale deploy/az-rebalancer --replicas=0
  kubectl -n "$NS_RB" delete jobs -l az-rebalancer/capacity-grabber=true --ignore-not-found
}

cmd_status() {
  echo "== writer AZ / preferred AZ"
  echo "writer:    $(writer_az)"
  echo "preferred: $(kubectl -n "$NS_APP" get deploy web-app -o jsonpath='{.spec.template.spec.affinity.nodeAffinity.preferredDuringSchedulingIgnoredDuringExecution[0].preference.matchExpressions[0].values[0]}')"
  echo; echo "== web-app pods per AZ"
  kubectl get nodes -L topology.kubernetes.io/zone --no-headers | awk '{print $1, $NF}' > /tmp/demo-node-az
  kubectl -n "$NS_APP" get pods -l app=web-app -o jsonpath='{range .items[*]}{.spec.nodeName}{"\n"}{end}' \
    | awk 'NR==FNR{z[$1]=$2; next} {print ($1 in z ? z[$1] : "Pending")}' /tmp/demo-node-az - | sort | uniq -c
  echo; echo "== nodes"
  kubectl get nodes -L topology.kubernetes.io/zone,karpenter.sh/nodepool,node.kubernetes.io/instance-type
  echo; echo "== capacity grabbers"
  kubectl -n "$NS_RB" get pods -l az-rebalancer/capacity-grabber=true -o wide 2>/dev/null || true
  echo; echo "== recent decisions"
  kubectl -n "$NS_RB" logs deploy/az-rebalancer --tail=10 2>/dev/null || echo "(az-rebalancer not running)"
}

cmd_scale() {
  [ -n "${1:-}" ] || { echo "usage: ./demo.sh scale N" >&2; exit 1; }
  kubectl -n "$NS_APP" scale deploy/web-app --replicas="$1"
}

cmd_failover() {
  need_aws
  aws rds failover-db-cluster --db-cluster-identifier "$(out DbClusterIdentifier)" --region "$(region)" \
    --query 'DBCluster.Status' --output text
}

cmd_ui() {
  local url="http://localhost:8001/api/v1/namespaces/${NS_APP}/services/web-app:80/proxy/"
  echo "$url"
  ( sleep 2; open "$url" 2>/dev/null || true ) &
  kubectl proxy
}

cmd_destroy() {
  need_aws; kubeconfig
  echo "This deletes the demo, Karpenter and its nodes, then the whole stack: the"
  echo "EKS cluster, the Aurora cluster and its data, and the ECR images."
  read -r -p "Type 'destroy' to continue: " answer
  [ "$answer" = destroy ] || { echo "Nothing deleted."; exit 1; }
  # render.sh needs these set, but a delete doesn't use their values.
  export WriterAz=unused DemoImageTag=unused RebalancerImageTag=unused
  ./k8s/render.sh k8s/demo | kubectl delete --ignore-not-found -f -
  ./k8s/render.sh k8s/cluster | kubectl delete --ignore-not-found -f -
  # Deleting the NodePools makes Karpenter terminate its nodes. Wait for that
  # before removing Karpenter, or its EC2 instances are left running.
  ./k8s/render.sh k8s/karpenter/10-ec2nodeclass.yaml \
      k8s/karpenter/20-nodepool.yaml k8s/karpenter/21-nodepool-small.yaml \
    | kubectl delete --ignore-not-found --wait -f -
  kubectl wait --for=delete node -l karpenter.sh/nodepool --timeout=15m 2>/dev/null || true
  helm uninstall karpenter -n kube-system --wait 2>/dev/null || true
  cdk_cmd destroy --force
}

case "${1:-}" in
  deploy)      cmd_deploy ;;
  build)       cmd_build "${2:-all}" ;;
  apply)       cmd_apply ;;
  start)       cmd_start ;;
  stop)        cmd_stop ;;
  logs)        cmd_logs ;;
  status)      cmd_status ;;
  scale)       cmd_scale "${2:-}" ;;
  failover)    cmd_failover ;;
  ui)          cmd_ui ;;
  destroy)     cmd_destroy ;;
  *) awk 'NR>1 && /Copyright|SPDX/ {next} NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 1 ;;
esac
