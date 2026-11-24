# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Demo app for az-rebalancer.

Serves one page that shows, live:
  * four AZs side by side -- the Aurora writer's (ground truth), the one declared
    in the Deployment's pod template, the one this pod is carrying in its own
    spec, and the one it is actually running in. Every difference between them
    is a distinct, diagnosable state, explained under the tiles.
  * same-AZ vs cross-AZ query latency, measured from this pod
  * cluster state: nodes, the Deployment, pods (and each pod's own zone
    preference), Service endpoints, the PDB's current disruption budget, and
    az-rebalancer's status, capacity grabbers and recent decisions

The declared AZ is read out of the Deployment's
`spec.template.spec.affinity.nodeAffinity`, which is the field kube-scheduler
actually reads. There is no ConfigMap and no second copy of the value anywhere,
deliberately: a shadow copy could disagree with the field that decides placement,
and then this page would confidently display the wrong answer.

...and two controls: Aurora failover, and scaling the Deployment. Both only
*request* a change through the normal AWS/Kubernetes APIs with the narrow
permissions in k8s/demo/10-rbac.yaml.

Everything is read-only except those three, all of which only *request* a change
through the normal AWS/Kubernetes APIs with the narrow permissions in
k8s/demo/10-rbac.yaml. None of them bypasses the rebalancer's own safety checks.

Reachable only through `kubectl proxy` (ClusterIP Service, private EKS endpoint),
so every URL the page fetches is relative -- it has to work under the API
server's `/api/v1/namespaces/demo/services/web-app:80/proxy/` prefix.
"""
import json
import os
import ssl
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from threading import Lock

import boto3
from flask import Flask, Response, jsonify, request

app = Flask(__name__)

REGION = os.environ.get("REGION") or os.environ.get("AWS_REGION") or "us-east-1"
DB_ENGINE = os.environ.get("DB_ENGINE", "aurora-mysql")
DB_CLUSTER_IDENTIFIER = os.environ["DB_CLUSTER_IDENTIFIER"]
DB_SECRET_ARN = os.environ["DB_SECRET_ARN"]
DB_WRITER_ENDPOINT = os.environ["DB_WRITER_ENDPOINT"]
DB_READER_ENDPOINT = os.environ.get("DB_READER_ENDPOINT", "")
DB_PORT = int(os.environ.get("DB_PORT", "3306"))
DB_NAME = os.environ.get("DB_NAME", "demo")

POD_NAME = os.environ.get("POD_NAME", "unknown")
NODE_NAME = os.environ.get("NODE_NAME", "")
NAMESPACE = os.environ.get("POD_NAMESPACE", "demo")
DEPLOYMENT_NAME = os.environ.get("DEPLOYMENT_NAME", "web-app")
SERVICE_NAME = os.environ.get("SERVICE_NAME", "web-app")
PDB_NAME = os.environ.get("PDB_NAME", "web-app")
APP_LABEL = os.environ.get("APP_LABEL", "web-app")

REBALANCER_NAMESPACE = os.environ.get("REBALANCER_NAMESPACE", "demo")
REBALANCER_APP_LABEL = "app=az-rebalancer"
GRABBER_SELECTOR = "az-rebalancer/capacity-grabber=true"

# Scaling bounds. The floor is 1, not 0: scaling to zero would delete the pod
# serving this page. The ceiling keeps a demo click from provisioning a fleet.
MIN_REPLICAS = int(os.environ.get("MIN_REPLICAS", "1"))
MAX_REPLICAS = int(os.environ.get("MAX_REPLICAS", "100"))

ZONE_LABEL = "topology.kubernetes.io/zone"
INSTANCE_TYPE_LABEL = "node.kubernetes.io/instance-type"
NODEPOOL_LABEL = "karpenter.sh/nodepool"

# The in-cluster API server, over HTTPS only, verified against the CA that
# Kubernetes mounts into every pod.
K8S_HOST = "https://kubernetes.default.svc"
K8S_SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
K8S_CA_PATH = os.path.join(K8S_SA_DIR, "ca.crt")

PROBE_QUERIES = 5
PROBE_TIMEOUT_SECONDS = 3

_rds = boto3.client("rds", region_name=REGION)
_secrets = boto3.client("secretsmanager", region_name=REGION)

_cache = {}
_cache_lock = Lock()


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def cached(key, ttl_seconds, producer):
    """Tiny TTL cache: the page polls every few seconds, AWS/K8s APIs do not."""
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
        if entry and now - entry[0] < ttl_seconds:
            return entry[1]
    value = producer()
    with _cache_lock:
        _cache[key] = (now, value)
    return value


def guarded(producer):
    """Run a section, turning failure into data so the page always renders."""
    try:
        return producer(), None
    except Exception as error:  # noqa: BLE001 - surfaced in the UI on purpose
        return None, f"{type(error).__name__}: {error}"


def _k8s_url(path):
    """K8S_HOST + an API path. Never another scheme or host."""
    if not path.startswith("/"):
        raise ValueError(f"not an API path: {path!r}")
    return K8S_HOST + path


def k8s(method, path, body=None, content_type="application/json"):
    with open(os.path.join(K8S_SA_DIR, "token"), "r", encoding="utf-8") as handle:
        token = handle.read().strip()
    req = urllib.request.Request(
        _k8s_url(path),
        method=method,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
    )
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", content_type)
    context = ssl.create_default_context(cafile=K8S_CA_PATH)
    # https-only URL to the in-cluster API server, see _k8s_url().
    with urllib.request.urlopen(req, timeout=10, context=context) as response:  # nosec B310
        return json.loads(response.read().decode("utf-8"))


def k8s_text(path):
    """GET a non-JSON endpoint (pod logs)."""
    with open(os.path.join(K8S_SA_DIR, "token"), "r", encoding="utf-8") as handle:
        token = handle.read().strip()
    req = urllib.request.Request(_k8s_url(path))
    req.add_header("Authorization", "Bearer " + token)
    context = ssl.create_default_context(cafile=K8S_CA_PATH)
    # https-only URL to the in-cluster API server, see _k8s_url().
    with urllib.request.urlopen(req, timeout=10, context=context) as response:  # nosec B310
        return response.read().decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Aurora
# ---------------------------------------------------------------------------
def rds_state():
    """Writer/reader identities and AZs, straight from the RDS API."""

    def produce():
        cluster = _rds.describe_db_clusters(
            DBClusterIdentifier=DB_CLUSTER_IDENTIFIER
        )["DBClusters"][0]
        members = []
        for member in cluster.get("DBClusterMembers", []):
            identifier = member["DBInstanceIdentifier"]
            described = _rds.describe_db_instances(DBInstanceIdentifier=identifier)[
                "DBInstances"
            ][0]
            members.append(
                {
                    "instance": identifier,
                    "az": described.get("AvailabilityZone"),
                    "role": "writer" if member.get("IsClusterWriter") else "reader",
                    "status": described.get("DBInstanceStatus"),
                    "promotionTier": member.get("PromotionTier"),
                }
            )
        writer = next((m for m in members if m["role"] == "writer"), None)
        return {
            "status": cluster.get("Status"),
            "members": members,
            "writer": writer,
            "azByInstance": {m["instance"]: m["az"] for m in members},
        }

    return cached("rds", 5, produce)


def db_credentials():
    def produce():
        secret = json.loads(
            _secrets.get_secret_value(SecretId=DB_SECRET_ARN)["SecretString"]
        )
        return secret["username"], secret["password"]

    return cached("secret", 300, produce)


def _mysql_probe(host, user, password):
    import pymysql

    started = time.perf_counter()
    connection = pymysql.connect(
        host=host,
        port=DB_PORT,
        user=user,
        password=password,
        database=DB_NAME,
        connect_timeout=PROBE_TIMEOUT_SECONDS,
        read_timeout=PROBE_TIMEOUT_SECONDS,
        write_timeout=PROBE_TIMEOUT_SECONDS,
    )
    connect_ms = (time.perf_counter() - started) * 1000
    try:
        with connection.cursor() as cursor:
            server = None
            try:
                cursor.execute("SELECT @@aurora_server_id")
                server = cursor.fetchone()[0]
            except Exception:  # noqa: BLE001 - not an Aurora instance
                server = None
            samples = []
            for _ in range(PROBE_QUERIES):
                query_started = time.perf_counter()
                cursor.execute("SELECT 1")
                cursor.fetchone()
                samples.append((time.perf_counter() - query_started) * 1000)
        return connect_ms, samples, server
    finally:
        connection.close()


def _postgres_probe(host, user, password):
    import pg8000.native

    started = time.perf_counter()
    connection = pg8000.native.Connection(
        user=user,
        password=password,
        host=host,
        port=DB_PORT,
        database=DB_NAME,
        timeout=PROBE_TIMEOUT_SECONDS,
    )
    connect_ms = (time.perf_counter() - started) * 1000
    try:
        server = None
        try:
            server = connection.run("SELECT aurora_db_instance_identifier()")[0][0]
        except Exception:  # noqa: BLE001 - not an Aurora instance
            server = None
        samples = []
        for _ in range(PROBE_QUERIES):
            query_started = time.perf_counter()
            connection.run("SELECT 1")
            samples.append((time.perf_counter() - query_started) * 1000)
        return connect_ms, samples, server
    finally:
        connection.close()


def probe(host, label, az_by_instance):
    """Connect, run SELECT 1 a few times, and report where it landed."""
    user, password = db_credentials()
    probe_fn = _mysql_probe if DB_ENGINE == "aurora-mysql" else _postgres_probe
    connect_ms, samples, server = probe_fn(host, user, password)
    return {
        "label": label,
        "endpoint": host,
        "connectMs": round(connect_ms, 2),
        "queryMedianMs": round(statistics.median(samples), 3),
        "queryMinMs": round(min(samples), 3),
        "samples": len(samples),
        "serverInstance": server,
        "serverAz": az_by_instance.get(server) if server else None,
    }


# ---------------------------------------------------------------------------
# Kubernetes reads
# ---------------------------------------------------------------------------
_QUANTITY_SUFFIX = {
    "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40,
    "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "m": 10**-3,
}


def quantity(value):
    """Kubernetes resource quantity ("250m", "1", "128Mi", "1.5Gi") -> float."""
    if value is None:
        return 0.0
    value = str(value)
    for suffix in sorted(_QUANTITY_SUFFIX, key=len, reverse=True):
        if value.endswith(suffix):
            return float(value[: -len(suffix)]) * _QUANTITY_SUFFIX[suffix]
    return float(value)


def _pod_requests(spec):
    """Effective requests the scheduler counts: max(sum of containers, largest
    init container), plus pod overhead -- the same figure `kubectl describe
    node` shows under "Allocated resources"."""
    totals = {}
    for resource in ("cpu", "memory"):
        main = sum(quantity(((c.get("resources") or {}).get("requests") or {}).get(resource))
                   for c in spec.get("containers", []))
        init = max([quantity(((c.get("resources") or {}).get("requests") or {}).get(resource))
                    for c in spec.get("initContainers", [])] or [0])
        overhead = quantity((spec.get("overhead") or {}).get(resource))
        totals[resource] = max(main, init) + overhead
    return totals


def nodes():
    def produce():
        items = k8s("GET", "/api/v1/nodes").get("items", [])
        # Every non-finished pod in the cluster, to add up what each node has
        # handed out. Needs cluster-wide pod list (k8s/demo/10-rbac.yaml).
        query = urllib.parse.urlencode(
            {"fieldSelector": "status.phase!=Succeeded,status.phase!=Failed"}
        )
        used = {}
        for pod in k8s("GET", f"/api/v1/pods?{query}").get("items", []):
            node = pod.get("spec", {}).get("nodeName")
            if not node:
                continue
            requests = _pod_requests(pod["spec"])
            entry = used.setdefault(node, {"cpu": 0.0, "memory": 0.0, "pods": 0})
            entry["cpu"] += requests["cpu"]
            entry["memory"] += requests["memory"]
            entry["pods"] += 1
        result = []
        for item in items:
            labels = item.get("metadata", {}).get("labels", {})
            conditions = item.get("status", {}).get("conditions", [])
            ready = next(
                (c["status"] for c in conditions if c.get("type") == "Ready"), "Unknown"
            )
            allocatable = item.get("status", {}).get("allocatable", {})
            usage = used.get(item["metadata"]["name"], {"cpu": 0.0, "memory": 0.0, "pods": 0})
            result.append(
                {
                    "name": item["metadata"]["name"],
                    "az": labels.get(ZONE_LABEL),
                    "instanceType": labels.get(INSTANCE_TYPE_LABEL),
                    "provisionedBy": (
                        f"karpenter/{labels[NODEPOOL_LABEL]}"
                        if NODEPOOL_LABEL in labels
                        else "managed node group"
                    ),
                    "ready": ready == "True",
                    "createdAt": item["metadata"].get("creationTimestamp"),
                    "allocatable": {
                        "cpuMillis": round(quantity(allocatable.get("cpu")) * 1000),
                        "memoryMiB": round(quantity(allocatable.get("memory")) / 2**20),
                        "pods": int(quantity(allocatable.get("pods"))),
                    },
                    "requested": {
                        "cpuMillis": round(usage["cpu"] * 1000),
                        "memoryMiB": round(usage["memory"] / 2**20),
                        "pods": usage["pods"],
                    },
                }
            )
        return sorted(result, key=lambda n: (n["az"] or "", n["name"]))

    return cached("nodes", 5, produce)


def _zone_preferences(pod_spec):
    """Every zone term in a pod spec's soft node affinity.

    Takes a *pod spec*, so it works unchanged on a live pod's `.spec` and on a
    Deployment's `.spec.template.spec` -- which is the point: they are the same
    schema, and the template is where the value is authored.
    """
    terms = (
        pod_spec.get("affinity", {})
        .get("nodeAffinity", {})
        .get("preferredDuringSchedulingIgnoredDuringExecution", [])
    )
    zones = []
    for term in terms:
        for expression in term.get("preference", {}).get("matchExpressions", []):
            if expression.get("key") == ZONE_LABEL:
                zones.append(
                    {
                        "weight": term.get("weight"),
                        "operator": expression.get("operator"),
                        "values": expression.get("values", []),
                    }
                )
    return zones


def pods_by_az(pod_list, node_list, writer_az, preferred_az):
    """How the fleet is spread across AZs, as one row per AZ.

    The four tiles answer "where is *this* pod"; this answers the same question
    for every replica, which is the only view in which a soft preference is
    legible. A single pod in the wrong AZ tells you nothing -- 88/12 tells you the
    preferred AZ ran out of room, and 50/50 tells you the preference is not
    working at all.

    Derived here rather than in the browser so the zero rows are correct. An AZ
    with no pods in it must still appear: "us-east-1b: 0" is the successful state
    and rendering it as a missing row would make success look like missing data.
    So the rows are seeded from the AZs that *exist* (every node's zone, plus the
    writer's and the declared one even if neither currently has a node) rather
    than from the AZs the pods happen to be in.

    Pods with no node (Pending) are their own row, not attributed to any AZ: a
    Pending pod has no zone, and dropping it would hide the one state worth
    watching. Briefly non-zero is normal while Karpenter launches a node; staying
    non-zero is a fault. The row appears only when it is non-empty.
    """
    rows = {}
    for az in sorted(
        {node["az"] for node in node_list if node["az"]}
        | {az for az in (writer_az, preferred_az) if az}
    ):
        rows[az] = {"az": az, "pods": 0, "running": 0, "nodes": 0}

    for node in node_list:
        if node["az"]:
            rows.setdefault(
                node["az"], {"az": node["az"], "pods": 0, "running": 0, "nodes": 0}
            )["nodes"] += 1

    unscheduled = {"az": None, "pods": 0, "running": 0, "nodes": 0}
    for pod in pod_list:
        if pod["az"]:
            row = rows.setdefault(
                pod["az"], {"az": pod["az"], "pods": 0, "running": 0, "nodes": 0}
            )
        else:
            row = unscheduled
        row["pods"] += 1
        if pod["phase"] == "Running":
            row["running"] += 1

    result = [rows[az] for az in sorted(rows)]
    if unscheduled["pods"]:
        result.append(unscheduled)

    total = sum(row["pods"] for row in result)
    for row in result:
        row["share"] = round(100.0 * row["pods"] / total, 1) if total else 0.0
        row["isWriterAz"] = row["az"] is not None and row["az"] == writer_az
        row["isPreferredAz"] = row["az"] is not None and row["az"] == preferred_az
    return result


def _declared_az(pod_spec):
    """The single AZ a pod spec prefers, or None if it declares no preference."""
    for zone in _zone_preferences(pod_spec):
        if zone["values"]:
            return zone["values"][0]
    return None


def pods(node_az_by_name):
    def produce():
        query = urllib.parse.urlencode({"labelSelector": f"app={APP_LABEL}"})
        items = k8s(
            "GET", f"/api/v1/namespaces/{NAMESPACE}/pods?{query}"
        ).get("items", [])
        result = []
        for item in items:
            spec = item.get("spec", {})
            node_name = spec.get("nodeName")
            result.append(
                {
                    "name": item["metadata"]["name"],
                    "phase": item.get("status", {}).get("phase"),
                    "node": node_name,
                    "az": node_az_by_name.get(node_name),
                    "createdAt": item["metadata"].get("creationTimestamp"),
                    "preferredZones": _zone_preferences(spec),
                    "declaredAz": _declared_az(spec),
                    "isSelf": item["metadata"]["name"] == POD_NAME,
                }
            )
        return sorted(result, key=lambda p: p["name"])

    return cached("pods", 3, produce)


def deployment():
    def produce():
        # A name-scoped GET, deliberately: it is what lets the RBAC rule in
        # k8s/rbac.yaml pin `resourceNames: ["web-app"]` (resourceNames cannot
        # restrict a collection `list`).
        item = k8s(
            "GET", f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/{DEPLOYMENT_NAME}"
        )
        status = item.get("status", {})
        spec = item.get("spec", {})
        return {
            "name": item["metadata"]["name"],
            # THE field. Not a copy of it -- this GET returns the object the
            # scheduler's input is authored in, so what the page shows and what
            # decides placement cannot drift apart.
            "declaredAz": _declared_az(spec.get("template", {}).get("spec", {})),
            "desiredReplicas": spec.get("replicas"),
            "readyReplicas": status.get("readyReplicas", 0),
            "availableReplicas": status.get("availableReplicas", 0),
            "updatedReplicas": status.get("updatedReplicas", 0),
            "observedGeneration": status.get("observedGeneration"),
            "generation": item["metadata"].get("generation"),
        }

    return cached("deployment", 3, produce)


def endpoints():
    def produce():
        query = urllib.parse.urlencode(
            {"labelSelector": f"kubernetes.io/service-name={SERVICE_NAME}"}
        )
        slices = k8s(
            "GET",
            f"/apis/discovery.k8s.io/v1/namespaces/{NAMESPACE}/endpointslices?{query}",
        ).get("items", [])
        result = []
        for slice_ in slices:
            for endpoint in slice_.get("endpoints", []):
                result.append(
                    {
                        "addresses": endpoint.get("addresses", []),
                        "zone": endpoint.get("zone"),
                        "ready": endpoint.get("conditions", {}).get("ready"),
                        "targetPod": (endpoint.get("targetRef") or {}).get("name"),
                    }
                )
        return sorted(result, key=lambda e: (e["zone"] or "", e["targetPod"] or ""))

    return cached("endpoints", 3, produce)


# Decisions worth showing on the page, and how to say each one in a few words.
_DECISION_TEXT = {
    "started": lambda d: "Controller started.",
    "writer_az": lambda d: f"Writer AZ is {d.get('az')}.",
    "writer_az_unsettled": lambda d: "Writer AZ readings disagree (failover in progress); waiting for them to settle.",
    "patch_preference": lambda d: f"{d.get('deployment')}: zone preference updated from {d.get('old')} to {d.get('new')}; rolling update started.",
    "skip_not_settled": lambda d: f"{d.get('deployment')}: rolling update in progress; relocation deferred.",
    "create_grabber": lambda d: f"{d.get('deployment')}: {d.get('strays')} pod(s) outside {d.get('az')}; capacity grabber created.",
    "grabber_waiting": lambda d: f"{d.get('deployment')}: capacity grabber pending while Karpenter provisions a node.",
    "evict": lambda d: f"{d.get('deployment')}: relocated {d.get('pod')} from {d.get('from_zone')} to {d.get('to_zone')}.",
    "evict_blocked_by_pdb": lambda d: f"{d.get('deployment')}: eviction declined by the PodDisruptionBudget; will retry.",
    "replacement_landed_outside_writer_az": lambda d: f"{d.get('deployment')}: replacement scheduled in {', '.join(d.get('zones') or [])}; relocation paused.",
    "replacement_not_ready_yet": lambda d: f"{d.get('deployment')}: replacement not yet Ready; continuing on the next pass.",
    "writer_moved_mid_run": lambda d: f"Writer moved from {d.get('was')} to {d.get('now')} during a pass; restarting with the new AZ.",
    "pass_failed": lambda d: f"Reconcile pass failed: {d.get('error')}",
}


def rebalancer_status():
    """The az-rebalancer pod, and its recent decisions read from its log."""

    def produce():
        query = urllib.parse.urlencode({"labelSelector": REBALANCER_APP_LABEL})
        items = k8s("GET", f"/api/v1/namespaces/{REBALANCER_NAMESPACE}/pods?{query}").get("items", [])
        live = [p for p in items if not p["metadata"].get("deletionTimestamp")]
        if not live:
            return {"pod": None, "ready": False, "restarts": 0, "decisions": []}
        pod = sorted(live, key=lambda p: p["metadata"].get("creationTimestamp", ""))[-1]
        statuses = pod.get("status", {}).get("containerStatuses") or [{}]
        decisions = []
        if pod.get("status", {}).get("phase") == "Running":
            raw = k8s_text(
                f"/api/v1/namespaces/{REBALANCER_NAMESPACE}/pods/{pod['metadata']['name']}/log?"
                + urllib.parse.urlencode({"tailLines": 300, "timestamps": "true"})
            )
            for line in raw.splitlines():
                stamp, _, text = line.partition(" ")
                try:
                    entry = json.loads(text)
                except ValueError:
                    continue
                say = _DECISION_TEXT.get(entry.get("event"))
                if say:
                    decisions.append({"at": stamp[:19].replace("T", " "),
                                      "event": entry["event"], "text": say(entry)})
        return {
            "pod": pod["metadata"]["name"],
            "ready": bool(statuses[0].get("ready")),
            "restarts": statuses[0].get("restartCount", 0),
            "decisions": decisions[-15:][::-1],     # newest first
        }

    return cached("rebalancer", 5, produce)


def capacity_grabbers(node_az_by_name):
    """az-rebalancer's capacity grabbers. Pending = Karpenter is (still) trying
    to get a node in the writer AZ; Running = capacity is there and the next pass
    will evict one stray pod into it."""

    def produce():
        query = urllib.parse.urlencode({"labelSelector": GRABBER_SELECTOR})
        items = k8s(
            "GET", f"/api/v1/namespaces/{REBALANCER_NAMESPACE}/pods?{query}"
        ).get("items", [])
        result = []
        for item in items:
            labels = item["metadata"].get("labels") or {}
            node = item.get("spec", {}).get("nodeName")
            result.append(
                {
                    "name": item["metadata"]["name"],
                    "forDeployment": labels.get("az-rebalancer/deployment"),
                    "targetAz": labels.get("az-rebalancer/zone"),
                    "phase": item.get("status", {}).get("phase"),
                    "node": node,
                    "az": node_az_by_name.get(node),
                    "createdAt": item["metadata"].get("creationTimestamp"),
                }
            )
        return sorted(result, key=lambda p: p["createdAt"] or "")

    return cached("grabbers", 3, produce)


def disruption_budget():
    def produce():
        item = k8s(
            "GET",
            f"/apis/policy/v1/namespaces/{NAMESPACE}/poddisruptionbudgets/{PDB_NAME}",
        )
        status = item.get("status", {})
        return {
            "name": item["metadata"]["name"],
            "minAvailable": item.get("spec", {}).get("minAvailable"),
            "maxUnavailable": item.get("spec", {}).get("maxUnavailable"),
            "currentHealthy": status.get("currentHealthy"),
            "desiredHealthy": status.get("desiredHealthy"),
            "disruptionsAllowed": status.get("disruptionsAllowed"),
        }

    return cached("pdb", 3, produce)


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------
@app.get("/healthz")
def healthz():
    return jsonify({"ok": True, "pod": POD_NAME})


@app.get("/api/state")
def state():
    node_list, node_error = guarded(nodes)
    node_az_by_name = {n["name"]: n["az"] for n in (node_list or [])}
    pod_list, pod_error = guarded(lambda: pods(node_az_by_name))
    aurora, aurora_error = guarded(rds_state)
    deployment_state, deployment_error = guarded(deployment)
    endpoint_list, endpoint_error = guarded(endpoints)
    pdb, pdb_error = guarded(disruption_budget)
    rebalancer, rebalancer_error = guarded(rebalancer_status)
    grabbers, grabbers_error = guarded(lambda: capacity_grabbers(node_az_by_name))

    pod_az = node_az_by_name.get(NODE_NAME)
    declared_az = (deployment_state or {}).get("declaredAz")
    self_pod = next((p for p in (pod_list or []) if p["isSelf"]), None)
    self_declared_az = (self_pod or {}).get("declaredAz")
    writer_az = (aurora or {}).get("writer", {}).get("az") if aurora else None
    az_by_instance = (aurora or {}).get("azByInstance", {}) if aurora else {}

    latency = []
    latency_errors = []
    for label, host in (
        ("writer endpoint", DB_WRITER_ENDPOINT),
        ("reader endpoint", DB_READER_ENDPOINT),
    ):
        if not host:
            continue
        measured, error = guarded(lambda h=host, l=label: probe(h, l, az_by_instance))
        if measured:
            measured["sameAzAsPod"] = (
                None
                if not (measured["serverAz"] and pod_az)
                else measured["serverAz"] == pod_az
            )
            latency.append(measured)
        else:
            latency_errors.append({"label": label, "error": error})

    return jsonify(
        {
            "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "self": {
                "pod": POD_NAME,
                "node": NODE_NAME,
                "az": pod_az,
                # What THIS pod is carrying in its own spec. A pod spec is a
                # snapshot: it is set when the pod is created and never
                # re-evaluated, so this trailing the Deployment's declared AZ
                # means the pod predates the last patch and is waiting to be
                # rolled.
                "declaredAz": self_declared_az,
                "namespace": NAMESPACE,
            },
            "aurora": aurora,
            "writerAz": writer_az,
            # The Deployment's pod template -- the field kube-scheduler reads.
            "preferredAz": declared_az,
            "preferredAzSource": (
                f"deployment/{DEPLOYMENT_NAME} spec.template.spec.affinity"
                ".nodeAffinity.preferredDuringSchedulingIgnoredDuringExecution"
            ),
            # A mismatch here is az-rebalancer's lag, expected for up to one
            # pass (~30 s) after a failover. Mismatched for longer means
            # the rebalancer is failing -- check its logs.
            "preferredAzInSyncWithWriter": (
                None
                if not (declared_az and writer_az)
                else declared_az == writer_az
            ),
            # This pod's spec vs the template: false means a rollout is pending
            # or in flight.
            "podMatchesDeclaredAz": (
                None
                if not (self_declared_az and declared_az)
                else self_declared_az == declared_az
            ),
            # This pod's spec vs where it actually runs: false means its
            # preference could not be honored (no room at the time); the
            # rebalancer moves it once a capacity grabber proves capacity exists.
            "podHonoursOwnPreference": (
                None
                if not (self_declared_az and pod_az)
                else self_declared_az == pod_az
            ),
            "podColocatedWithWriter": (
                None if not (pod_az and writer_az) else pod_az == writer_az
            ),
            "latency": latency,
            "deployment": deployment_state,
            "pods": pod_list or [],
            # The aggregate the four tiles cannot show: a soft preference is only
            # legible across the whole fleet. Computed server-side so that AZs
            # holding zero pods are still rows -- see pods_by_az.
            "podsByAz": pods_by_az(
                pod_list or [], node_list or [], writer_az, declared_az
            ),
            "nodes": node_list or [],
            "endpoints": endpoint_list or [],
            "pdb": pdb,
            "rebalancer": rebalancer,
            "grabbers": grabbers or [],
            "replicaBounds": {"min": MIN_REPLICAS, "max": MAX_REPLICAS},
            "errors": {
                key: value
                for key, value in {
                    "nodes": node_error,
                    "pods": pod_error,
                    "aurora": aurora_error,
                    "deployment": deployment_error,
                    "endpoints": endpoint_error,
                    "pdb": pdb_error,
                    "rebalancer": rebalancer_error,
                    "grabbers": grabbers_error,
                    "latency": latency_errors or None,
                }.items()
                if value
            },
        }
    )


@app.post("/failover")
def failover():
    """Ask Aurora to fail over. This is the event az-rebalancer reacts to."""
    try:
        response = _rds.failover_db_cluster(DBClusterIdentifier=DB_CLUSTER_IDENTIFIER)
    except Exception as error:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"{type(error).__name__}: {error}"}), 502
    with _cache_lock:
        _cache.pop("rds", None)
    return jsonify(
        {
            "ok": True,
            "message": (
                "Failover requested. Once Aurora completes it, the writer AZ will change and the "
                "az-rebalancer will update the Deployment's zone preference within about 30 "
                "seconds, which starts the rolling update."
            ),
            "clusterStatus": response["DBCluster"].get("Status"),
        }
    )


@app.post("/scale")
def scale():
    """Patch spec.replicas on the Deployment -- the same call kubectl makes.

    New pods created by a scale-up inherit the Deployment's pod template,
    affinity included, so they carry the current preferred AZ with no rollout and
    nothing to re-evaluate.

    No elevated path: this uses the ServiceAccount's `patch` permission, scoped
    by name to this one Deployment, and touches nothing else. (Note that a
    Deployment scale-down deletes pods through the ReplicaSet controller rather
    than the eviction API, so a PDB does not gate it -- for this endpoint or for
    `kubectl scale`. The PDB is what bounds az-rebalancer's evictions, and the
    page shows its live disruption budget.)
    """
    payload = request.get_json(silent=True) or {}
    try:
        replicas = int(payload["replicas"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"ok": False, "error": "body must be {\"replicas\": <int>}"}), 400
    if not MIN_REPLICAS <= replicas <= MAX_REPLICAS:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": (
                        f"replicas must be between {MIN_REPLICAS} and "
                        f"{MAX_REPLICAS}"
                    ),
                }
            ),
            400,
        )
    try:
        updated = k8s(
            "PATCH",
            f"/apis/apps/v1/namespaces/{NAMESPACE}/deployments/{DEPLOYMENT_NAME}",
            body={"spec": {"replicas": replicas}},
            content_type="application/merge-patch+json",
        )
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", "replace")
        return jsonify({"ok": False, "error": f"HTTP {error.code}: {detail}"}), 502
    except Exception as error:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"{type(error).__name__}: {error}"}), 502
    with _cache_lock:
        _cache.pop("deployment", None)
        _cache.pop("pods", None)
    return jsonify(
        {
            "ok": True,
            "message": f"Deployment scaled to {replicas} replicas.",
            "desiredReplicas": updated.get("spec", {}).get("replicas"),
        }
    )


@app.get("/")
def index():
    return Response(PAGE, mimetype="text/html")


# ---------------------------------------------------------------------------
# the page
# ---------------------------------------------------------------------------
# Colors are the validated dark steps of the reference palette: categorical
# slots 1-2 for the two latency series, the fixed status palette for state.
PAGE = r"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AZ affinity demo</title>
<style>
  :root {
    color-scheme: dark;
    --page:           #0d0d0d;
    --surface-1:      #1a1a19;
    --text-primary:   #ffffff;
    --text-secondary: #c3c2b7;
    --muted:          #898781;
    --gridline:       #2c2c2a;
    --baseline:       #383835;
    --border:         rgba(255,255,255,0.10);
    --series-1:       #3987e5;
    --series-2:       #d95926;
    --good:           #0ca30c;
    --warning:        #fab219;
    --critical:       #d03b3b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; padding: 24px;
    background: var(--page); color: var(--text-primary);
    font: 14px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  h1 { font-size: 20px; margin: 0 0 2px; }
  h2 { font-size: 13px; text-transform: uppercase; letter-spacing: .08em;
       color: var(--text-secondary); margin: 0 0 12px; font-weight: 600; }
  a { color: var(--series-1); }
  header { display: flex; justify-content: space-between; align-items: baseline;
           gap: 16px; flex-wrap: wrap; margin-bottom: 20px; }
  .sub { color: var(--muted); font-size: 13px; }
  .card { background: var(--surface-1); border: 1px solid var(--border);
          border-radius: 10px; padding: 16px 18px; margin-bottom: 16px; }
  .grid { display: grid; gap: 16px; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); }
  .tile .label { color: var(--text-secondary); font-size: 12px;
                 text-transform: uppercase; letter-spacing: .06em; }
  .tile .value { font-size: 26px; margin-top: 6px; }
  .tile .note { color: var(--muted); font-size: 12px; margin-top: 4px; }
  .status { display: inline-flex; align-items: center; gap: 7px; font-size: 14px; }
  .status .dot { width: 9px; height: 9px; border-radius: 50%; flex: none; }
  .good .dot { background: var(--good); }
  .warning .dot { background: var(--warning); }
  .critical .dot { background: var(--critical); }
  .unknown .dot { background: var(--muted); }
  .good { color: var(--good); } .warning { color: var(--warning); }
  .critical { color: var(--critical); } .unknown { color: var(--muted); }
  table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
  th, td { text-align: left; padding: 7px 10px 7px 0; border-bottom: 1px solid var(--gridline); }
  th { color: var(--muted); font-weight: 600; font-size: 12px;
       text-transform: uppercase; letter-spacing: .05em; }
  tr:last-child td { border-bottom: none; }
  td.num { text-align: right; padding-right: 14px; }
  .bar-row { display: grid; grid-template-columns: 150px 1fr 92px; align-items: center;
             gap: 12px; margin-bottom: 10px; }
  .bar-track { background: var(--gridline); border-radius: 3px; height: 22px; position: relative; }
  .bar { height: 22px; border-radius: 0 4px 4px 0; min-width: 3px;
         box-shadow: 0 0 0 2px var(--surface-1); }
  .bar.s1 { background: var(--series-1); } .bar.s2 { background: var(--series-2); }
  /* Unscheduled pods. A state, not a series -- so it takes the reserved warning
     colour and is always labelled "unscheduled" in the row, never colour alone. */
  .bar.pending { background: var(--warning); }
  .bar-value { font-variant-numeric: tabular-nums; color: var(--text-primary); }
  .swatch { width: 10px; height: 10px; border-radius: 2px; display: inline-block; }
  .legend { display: flex; gap: 18px; color: var(--text-secondary); font-size: 13px;
            margin-bottom: 14px; flex-wrap: wrap; }
  .legend span { display: inline-flex; align-items: center; gap: 7px; }
  .axis { color: var(--muted); font-size: 11px; border-top: 1px solid var(--baseline);
          padding-top: 4px; margin-left: 162px; display: flex; justify-content: space-between; }
  button { font: inherit; color: var(--text-primary); background: #262625;
           border: 1px solid var(--border); border-radius: 7px; padding: 8px 14px;
           cursor: pointer; }
  button:hover { border-color: var(--text-secondary); }
  button:disabled { opacity: .5; cursor: default; }
  input[type=number] { font: inherit; color: var(--text-primary); background: #101010;
    border: 1px solid var(--border); border-radius: 7px; padding: 8px 10px; width: 84px; }
  .controls { display: flex; gap: 22px; flex-wrap: wrap; align-items: flex-end; }
  .control-block { display: flex; flex-direction: column; gap: 7px; }
  .row { display: flex; gap: 9px; align-items: center; }
  #log { margin-top: 14px; color: var(--text-secondary); font-size: 13px; min-height: 20px; }
  .self { color: var(--series-1); }
  details { margin-top: 12px; } summary { cursor: pointer; color: var(--text-secondary); }
  .err { color: var(--critical); font-size: 13px; white-space: pre-wrap; }
  #tooltip { position: fixed; pointer-events: none; opacity: 0; transition: opacity .1s;
    background: #262625; border: 1px solid var(--border); border-radius: 7px;
    padding: 8px 10px; font-size: 12px; max-width: 280px; z-index: 10; }
  code { background: #101010; padding: 1px 5px; border-radius: 4px; font-size: 12px; }
  .flow { display: flex; flex-wrap: wrap; align-items: stretch; gap: 6px; margin: 4px 0 12px; }
  .step { flex: 1 1 150px; border: 1px solid var(--border); border-radius: 8px;
    padding: 10px 12px; font-size: 13px; color: var(--text-secondary); }
  .step b { display: block; color: var(--text-primary, #eeede6); margin-bottom: 4px; font-size: 13px; }
  .step.active { border-color: var(--series-1); box-shadow: 0 0 0 1px var(--series-1);
    background: rgba(57,135,229,0.10); }
  .step.active b::after { content: "  \25C0 now"; color: var(--series-1); font-weight: 600; }
  .arrow { align-self: center; color: var(--muted); font-size: 18px; }
  #now { font-size: 14px; margin-top: 4px; }
  .azmap { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 12px; margin: 6px 0 14px; }
  .azcol { border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; font-size: 13px; }
  .azcol.writer { border-color: var(--series-1); }
  .azcol h3 { margin: 0 0 8px; font-size: 14px; }
  .azcol .row2 { display: flex; justify-content: space-between; gap: 8px; padding: 3px 0;
    border-top: 1px solid var(--border); color: var(--text-secondary); }
  .azcol .row2 b { color: var(--text-primary, #eeede6); font-weight: 600; }
  .badge { font-size: 11px; padding: 1px 6px; border-radius: 9px; margin-left: 6px;
    border: 1px solid var(--series-1); color: var(--series-1); }
  .arch th, .arch td { vertical-align: top; }
</style>
</head>
<body>
<header>
  <div>
    <h1>RDS writer AZ affinity</h1>
    <div class="sub">Application pods follow the Aurora writer&rsquo;s Availability Zone on a
      best-effort basis. They are never given a hard zone constraint, so placement can never
      prevent them from being scheduled.</div>
  </div>
  <div class="sub" id="updated">loading&hellip;</div>
</header>

<div class="grid" id="tiles"></div>

<details style="margin:-8px 0 22px"><summary>Reading the four tiles</summary>
<div class="sub" style="margin-top:8px">
  The four tiles above form a causal chain. A difference between the writer AZ and the
  declared AZ reflects the <code>az-rebalancer</code>&rsquo;s reaction time, normally under a
  minute; a longer gap indicates it is not running correctly. A difference between the
  declared AZ and this pod&rsquo;s own spec means a rolling update is in progress, because a
  pod&rsquo;s spec is fixed when it is created. A difference between this pod&rsquo;s spec and
  the zone it runs in means no capacity was available in the preferred zone when it was
  scheduled; the <code>az-rebalancer</code> relocates such pods once the rolling update
  completes.
</div></details>

<div class="card" style="padding:12px 18px"><div id="now" style="margin:0"></div></div>

<div class="card">
  <h2>Availability Zones (live)</h2>
  <div class="azmap" id="azmap" style="margin-bottom:0"></div>
  <div class="sub" id="azmap-pending" style="margin-top:8px"></div>
</div>

<div class="card">
  <h2>Controls</h2>
  <div class="controls">
    <div class="control-block">
      <label class="sub" for="failover">Aurora failover</label>
      <button id="failover">Fail over the writer</button>
    </div>
    <div class="control-block">
      <label class="sub" for="replicas">Deployment replicas</label>
      <div class="row">
        <input type="number" id="replicas" min="1" max="10" step="1">
        <button id="scale">Scale</button>
      </div>
    </div>
    <div class="control-block">
      <span class="sub">Disruption budget</span>
      <div id="pdb" class="sub"></div>
    </div>
  </div>
  <div id="log"></div>
</div>

<div class="card">
  <h2>Pods per AZ (<span id="dist-summary"></span>)</h2>
  <div id="dist-bars"></div>
  <div class="axis"><span>0 pods</span><span id="dist-axis-max"></span></div>
  <div class="sub" style="margin-top:12px">
    An uneven split is expected rather than a fault. Because the preference is soft, pods
    are placed outside the preferred zone whenever it lacks capacity, typically during a
    scale-up or the rolling update after a failover, and the <code>az-rebalancer</code> then
    relocates them one at a time. An <span class="warning">unscheduled</span> row indicates
    pending application pods. A brief entry is normal while Karpenter provisions a node,
    which takes around a minute; a persistent one indicates a problem.
  </div>
  <details>
    <summary>Table view</summary>
    <table id="dist-table"></table>
  </details>
</div>

<div class="card">
  <h2>What the az-rebalancer is doing</h2>
  <div class="controls" style="align-items:flex-start">
    <div class="control-block">
      <span class="sub">Status</span>
      <div id="rebalancer" class="sub"></div>
    </div>
    <div class="control-block" style="flex:1">
      <span class="sub">Right now</span>
      <div id="rebalancer-now"></div>
    </div>
  </div>
  <div class="sub" style="margin-top:12px">
    The <code>az-rebalancer</code> is a single long-running controller that reconciles every
    30 seconds. After a failover it first updates the Deployment&rsquo;s zone preference, which
    triggers a rolling update, and takes no further action until that update completes. It
    then relocates pods running outside the writer AZ one at a time. Each move requires a
    capacity grabber to be running in the writer AZ and the PodDisruptionBudget to permit an
    eviction; the next move waits until the replacement is Ready, followed by a 20-second
    warm-up interval. If either condition is not met, no pod is moved.
  </div>
  <h2 style="margin-top:18px">Capacity grabbers (<span id="grabber-summary"></span>)</h2>
  <div class="sub">
    A capacity grabber is a <code>pause</code> pod sized like one application pod, required to
    run in the writer AZ and given negative priority so that it never displaces a real
    workload. When capacity is available it starts within seconds and is deleted immediately
    to make room for the move, so this table is usually empty. A grabber that remains
    <em>Pending</em> indicates that Karpenter is provisioning a node in that zone; no pod is
    evicted in the meantime. Kubernetes deletes any grabber ten minutes after creation,
    regardless of its state.
  </div>
  <table id="grabbers"></table>
  <h2 style="margin-top:18px">Recent decisions</h2>
  <div class="sub">Taken from the <code>az-rebalancer</code>&rsquo;s log, most recent first. Routine
    status messages are recorded only when they change.</div>
  <table id="decisions"></table>
</div>

<div class="card">
  <h2>How it works</h2>
  <div class="sub" style="margin-bottom:10px">
    The application prefers to run in the same Availability Zone as the Aurora writer, which
    keeps database round trips local and avoids cross-AZ data transfer charges. When the
    writer fails over, the workload follows it in five stages. The current stage is
    highlighted.
  </div>
  <div class="flow">
    <div class="step" data-step="writer"><b>1. Writer failover</b>
      Aurora promotes the reader in the other Availability Zone. The application keeps
      serving throughout; only its placement is now sub-optimal.</div>
    <div class="arrow">&rarr;</div>
    <div class="step" data-step="patch"><b>2. Preference update</b>
      The <code>az-rebalancer</code> polls the RDS API every 30 seconds. When it detects a new
      writer AZ, it updates the soft node-affinity preference in the application&rsquo;s pod
      template.</div>
    <div class="arrow">&rarr;</div>
    <div class="step" data-step="rollout"><b>3. Rolling update</b>
      Changing the pod template triggers a surge-first rolling update. Replacement pods are
      scheduled in the writer AZ where capacity allows and elsewhere where it does not; a pod
      that cannot be placed prompts Karpenter to provision a node in the writer AZ.</div>
    <div class="arrow">&rarr;</div>
    <div class="step" data-step="move"><b>4. Capacity-gated rebalancing</b>
      Pods still outside the writer AZ are then relocated one at a time. A capacity grabber
      reserves a slot in the writer AZ, prompting Karpenter to add a node if needed. The slot
      is released, the pod is evicted, and its replacement is scheduled into the freed
      capacity. Each move waits for the previous replacement to be Ready, plus a 20-second
      warm-up interval.</div>
    <div class="arrow">&rarr;</div>
    <div class="step" data-step="settled"><b>5. Steady state</b>
      All pods run in the writer AZ. The <code>az-rebalancer</code> continues to poll and acts
      again after the next failover, or if a scale-up places pods in another zone.</div>
  </div>
  <div class="sub">
    <strong>Availability guarantees.</strong> Application pods carry a preferred zone, never a
    required one, so they can always be scheduled. No more than one pod is disrupted at a
    time, every eviction is checked against the PodDisruptionBudget, and no pod is evicted
    until capacity for its replacement has been confirmed. If Karpenter cannot obtain
    capacity in the writer AZ, pods remain where they are and continue to serve.
  </div>
</div>

<div class="card">
  <h2>Architecture</h2>
  <div class="sub" style="margin-bottom:10px">How the components fit together. The live
    per-zone view is at the top of the page.</div>
  <div class="flow">
    <div class="step"><b>Amazon Aurora</b>
      A writer and a reader instance in separate Availability Zones. The RDS API identifies
      the current writer, and therefore the zone the application should run in.</div>
    <div class="arrow">&rarr;</div>
    <div class="step"><b>az-rebalancer</b>
      A single in-cluster controller that reconciles every 30 seconds. It reads the
      writer&rsquo;s AZ from the RDS API, using EKS Pod Identity with describe-only
      permissions, and acts solely through the Kubernetes API.</div>
    <div class="arrow">&rarr;</div>
    <div class="step"><b>Application Deployment</b>
      Carries a soft zone preference, the only field the <code>az-rebalancer</code> modifies.
      Updating it triggers a rolling update; pods the <code>az-rebalancer</code> evicts are
      recreated by the Deployment&rsquo;s ReplicaSet.</div>
    <div class="arrow">&rarr;</div>
    <div class="step"><b>Scheduler and Karpenter</b>
      The Kubernetes scheduler places each new pod, favouring the writer AZ. When a pod
      cannot be placed, Karpenter provisions a node: in the preferred zone where capacity
      allows, and in another zone otherwise.</div>
  </div>

  <table class="arch">
    <tr><th>Component</th><th>Implementation</th><th>Role</th></tr>
    <tr><td>Amazon Aurora</td><td>Writer and reader, one instance per AZ</td>
      <td>The data tier the application should be close to. A failover moves the writer to
      the other zone.</td></tr>
    <tr><td>Application (<code>web-app</code>)</td><td>A standard Deployment, opted in with the
      label <code>az-rebalancer/enabled=true</code></td>
      <td>Expresses a preferred, never required, zone. Uses surge-first rolling updates
      (<code>maxSurge: 1</code>, <code>maxUnavailable: 0</code>) and a PodDisruptionBudget.
      A neutral region-level topology spread constraint disables the scheduler&rsquo;s default
      zone spreading, which would otherwise counteract the preference.</td></tr>
    <tr><td><code>az-rebalancer</code></td><td>A single-replica Deployment with the
      <code>Recreate</code> strategy and a liveness-checked control loop</td>
      <td>Keeps the zone preference aligned with the writer and, once a rolling update
      completes, relocates any pods that were placed elsewhere.</td></tr>
    <tr><td>Capacity grabber</td><td>A Kubernetes Job running one <code>pause</code> container,
      sized like an application pod, required to run in the writer AZ, at priority &minus;100
      and unable to preempt</td>
      <td>Confirms capacity, or causes Karpenter to provision it, before any pod is evicted.
      It is deleted to hand its slot to the replacement pod, and Kubernetes removes it after
      ten minutes regardless.</td></tr>
    <tr><td>Karpenter</td><td>Two NodePools covering every AZ, with no resource limits</td>
      <td>Provisions nodes for pods that cannot be scheduled. It treats a preferred zone as
      required when choosing where to launch, and relaxes it when that zone has no
      capacity.</td></tr>
    <tr><td>Managed node group</td><td>Two fixed nodes, one per AZ</td>
      <td>Hosts Karpenter, the <code>az-rebalancer</code> and system components. Application
      pods may also use its spare capacity.</td></tr>
  </table>

  <details>
    <summary>Design rationale</summary>
    <ul class="sub">
      <li><strong>Preferences, not requirements.</strong> A required zone constraint could leave
        pods unschedulable if the writer&rsquo;s zone were full or unavailable. A preference always
        allows scheduling, at the cost of temporarily running in the wrong zone.</li>
      <li><strong>Karpenter responds only to pending pods.</strong> Because a preference never
        leaves a pod pending, it cannot by itself prompt Karpenter to add capacity in the
        writer&rsquo;s zone. The capacity grabber is the only pod designed to wait for capacity,
        and it serves no traffic.</li>
      <li><strong>Capacity is confirmed before every eviction.</strong> Each eviction is preceded
        by its own capacity grabber and checked against the PodDisruptionBudget, so at most one
        pod is unavailable at a time, and only when its replacement has somewhere to run.</li>
      <li><strong>Default topology spreading is neutralised.</strong> Without a constraint of its
        own, a pod inherits the scheduler&rsquo;s default zone spreading. Once most replicas are in
        the writer&rsquo;s zone, that score offsets the preference and replacements drift back. A
        single region-level constraint replaces the defaults without spreading anything.</li>
      <li><strong>A long-running controller.</strong> Polling every 30 seconds keeps reaction
        time under a minute, and because the controller is already running it never depends
        on scheduling a new pod at the moment the cluster is short of capacity.</li>
      <li><strong>Nothing in the pod-creation path.</strong> There is no admission webhook, custom
        scheduler or node labelling. If the <code>az-rebalancer</code> stops, pods stay where
        they are and continue to serve.</li>
    </ul>
  </details>
</div>

<div class="card">
  <h2>Query latency from this pod</h2>
  <div class="legend">
    <span><i class="swatch" style="background:var(--series-1)"></i> writer endpoint</span>
    <span><i class="swatch" style="background:var(--series-2)"></i> reader endpoint</span>
  </div>
  <div id="bars"></div>
  <div class="axis"><span>0 ms</span><span id="axis-max"></span></div>
  <details>
    <summary>Table view</summary>
    <table id="latency-table"></table>
  </details>
</div>

<div class="card">
  <h2>Pods (<span id="pod-summary"></span>)</h2>
  <table id="pods"></table>
</div>

<div class="card">
  <h2>Nodes</h2>
  <table id="nodes"></table>
</div>

<div class="card">
  <h2>Service endpoints &amp; Aurora members</h2>
  <div class="grid" style="align-items:start">
    <table id="endpoints"></table>
    <table id="members"></table>
  </div>
</div>

<div class="card" id="errors-card" style="display:none">
  <h2>Errors</h2>
  <div class="err" id="errors"></div>
</div>

<div id="tooltip"></div>

<script>
const tooltip = document.getElementById('tooltip');
function showTip(event, html) {
  tooltip.innerHTML = html;
  tooltip.style.opacity = 1;
  tooltip.style.left = Math.min(event.clientX + 14, window.innerWidth - 300) + 'px';
  tooltip.style.top = (event.clientY + 16) + 'px';
}
function hideTip() { tooltip.style.opacity = 0; }

// Every value from /api/state is escaped before it touches innerHTML. Text that
// goes into a data-tip attribute is escaped twice (tip()): the browser decodes
// the attribute once when it is read back, and showTip() puts it into innerHTML.
const esc = (value) => String(value ?? '—').replace(/[&<>"']/g, (c) =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const tip = (value) => esc(esc(value));

// What an empty capacity-grabbers table means. Grabbers are short-lived -- a
// pass creates one, uses it within seconds when room exists, and deletes it --
// so "none" says nothing about whether pods still need moving. That comes from
// where the pods actually are.
function noGrabbersText(data) {
  const strays = (data.pods || []).filter((p) =>
    p.phase === 'Running' && p.az && data.writerAz && p.az !== data.writerAz).length;
  if (!data.writerAz) return 'None at present.';
  if (!strays) return `None at present. Every running pod is already in the writer AZ (${data.writerAz}).`;
  return `None at present. ${strays} pod(s) are outside the writer AZ; once any rolling update ` +
         'has completed, the az-rebalancer creates a grabber to confirm capacity or prompt Karpenter to add it.';
}

// Which step of "How it works" the system is in right now, and one sentence
// saying what is happening. Worked out from the same data the rest of the page
// shows, so it can't disagree with it.
function currentStep(data) {
  const pods = data.pods || [];
  const writer = data.writerAz, declared = data.preferredAz;
  const dep = data.deployment || {};
  const grabbers = data.grabbers || [];
  const running = pods.filter((p) => p.phase === 'Running');
  const pending = pods.filter((p) => !p.az).length;
  const strays = running.filter((p) => p.az && writer && p.az !== writer).length;
  const oldTemplate = pods.filter((p) => p.declaredAz && declared && p.declaredAz !== declared).length;
  const desired = dep.desiredReplicas;
  // A rollout is a template change still being applied; a scale-out or slow start
  // is every pod on the current template but not all Ready yet. The rebalancer
  // waits in both cases, but they read very differently on the page.
  const toReplace = desired == null ? oldTemplate
    : Math.max(oldTemplate, desired - (dep.updatedReplicas ?? 0));
  const rolling = toReplace > 0;
  const notReady = desired == null ? 0 : Math.max(0, desired - (dep.readyReplicas ?? 0));
  const waiting = grabbers.filter((g) => g.phase === 'Pending').length;
  const pend = pending ? ` ${pending} pod(s) are pending while Karpenter provisions a node.` : '';

  if (!writer) return {step: null, text: 'Waiting for the Aurora writer AZ.'};
  if (declared && declared !== writer)
    return {step: 'patch', text: `The writer is now in ${writer}, but the application still prefers ` +
      `${declared}. The az-rebalancer will update the preference within about 30 seconds, ` +
      'which starts a rolling update.'};
  if (rolling)
    return {step: 'rollout', text: `Rolling update in progress: ${toReplace} pod(s) still carry the ` +
      'previous preference and are being replaced one at a time. The az-rebalancer waits for ' +
      `the update to complete before relocating any pods.${pend}`};
  if (notReady)
    return {step: 'rollout', text: `Waiting for replicas: ${notReady} of ${desired} not Ready yet (a scale-out, or pods starting up). ` +
      'The az-rebalancer waits until every replica is Ready before relocating any pods.' +
      `${strays ? ` ${strays} running pod(s) are outside ${writer} and will be moved after that.` : ''}${pend}`};
  if (strays && waiting)
    return {step: 'move', text: `${strays} pod(s) are running outside ${writer}. A capacity grabber is ` +
      `waiting for Karpenter to provision a node there; no pod is evicted until it is placed.${pend}`};
  if (strays)
    return {step: 'move', text: `${strays} pod(s) are running outside ${writer}. The az-rebalancer is ` +
      `relocating them one at a time, each once capacity in ${writer} has been confirmed.${pend}`};
  return {step: 'settled', text: `Steady state: every running pod is in the writer AZ (${writer}).${pend}`};
}

function renderFlow(data) {
  const now = currentStep(data);
  document.querySelectorAll('.step').forEach((el) =>
    el.classList.toggle('active', el.dataset.step === now.step));
  document.getElementById('now').innerHTML = `<strong>Current stage:</strong> ${esc(now.text)}`;
}

// "40 s" / "3 min" since an ISO or "YYYY-MM-DD HH:MM:SS" (UTC) timestamp.
function ago(stamp) {
  if (!stamp) return '—';
  const t = Date.parse(stamp.includes('T') ? stamp : stamp.replace(' ', 'T') + 'Z');
  if (isNaN(t)) return stamp;
  const s = Math.max(0, Math.round((Date.now() - t) / 1000));
  return s < 90 ? `${s} s` : `${Math.round(s / 60)} min`;
}

// One line: what the rebalancer is busy with at this moment. Live capacity
// grabbers say the most; otherwise the latest logged decision and its age.
function rebalancerNow(data) {
  const rb = data.rebalancer || {};
  if (!rb.pod) return 'Not running. Pods remain where they are until it is restarted.';
  const grabbers = data.grabbers || [];
  const pending = grabbers.find((g) => g.phase === 'Pending');
  const running = grabbers.find((g) => g.phase === 'Running');
  if (pending) return `Waiting for capacity: a grabber has been pending for ${ago(pending.createdAt)} ` +
    `while Karpenter provisions a node in ${pending.targetAz}. No pod is evicted in the meantime.`;
  if (running) return `Capacity confirmed in ${running.targetAz}; releasing it and relocating one pod.`;
  const last = (rb.decisions || [])[0];
  if (!last) return 'Idle: nothing to do.';
  return `${last.text} (${ago(last.at)} ago)`;
}

// The live AZ map: per AZ, the Aurora instance(s), nodes, app pods, grabbers.
function renderAzMap(data) {
  const zones = new Set();
  const members = (data.aurora && data.aurora.members) || [];
  members.forEach((m) => m.az && zones.add(m.az));
  (data.nodes || []).forEach((n) => n.az && zones.add(n.az));
  const html = [...zones].sort().map((az) => {
    const dbs = members.filter((m) => m.az === az)
      .map((m) => `${esc(m.instance)} (${esc(m.role)})`).join('<br>') || '—';
    const nodes = (data.nodes || []).filter((n) => n.az === az);
    const karp = nodes.filter((n) => (n.provisionedBy || '').startsWith('karpenter')).length;
    const pods = (data.pods || []).filter((p) => p.az === az && p.phase === 'Running').length;
    const grab = (data.grabbers || []).filter((g) => g.targetAz === az);
    const isWriter = az === data.writerAz;
    return `<div class="azcol ${isWriter ? 'writer' : ''}">
      <h3>${esc(az)}${isWriter ? '<span class="badge">writer AZ</span>' : ''}</h3>
      <div class="row2"><span>Aurora</span><b>${dbs}</b></div>
      <div class="row2"><span>Nodes</span><b>${nodes.length}
        (${nodes.length - karp} managed, ${karp} Karpenter)</b></div>
      <div class="row2"><span>web-app pods</span><b>${pods}</b></div>
      <div class="row2"><span>Capacity grabbers</span><b>${grab.length
        ? grab.map((g) => esc(g.phase)).join(', ') : 'none'}</b></div>
    </div>`;
  }).join('');
  document.getElementById('azmap').innerHTML = html || '<div class="sub">loading&hellip;</div>';
  const pendingPods = (data.pods || []).filter((p) => !p.az).length;
  document.getElementById('azmap-pending').innerHTML = pendingPods
    ? `<span class="warning">${pendingPods} web-app pod(s) pending</span>, not yet placed in any zone ` +
      '(normally while Karpenter provisions a node).'
    : '';
}

function statusChip(state, text) {
  return `<span class="status ${state}"><span class="dot"></span>${esc(text)}</span>`;
}

function tile(label, value, note) {
  return `<div class="card tile"><div class="label">${label}</div>
    <div class="value">${value}</div><div class="note">${note ?? ''}</div></div>`;
}

function render(data) {
  document.getElementById('updated').textContent =
    'pod ' + data.self.pod + ' · updated ' + data.generatedAt;

  // One chip per link in the chain. `null` means a value was unavailable, which
  // is a third state and not the same as "matches".
  const chip = (match, ok, bad) => match === true ? statusChip('good', ok)
    : match === false ? statusChip('warning', bad)
    : statusChip('unknown', 'unknown');

  renderFlow(data);
  renderAzMap(data);
  document.getElementById('tiles').innerHTML = [
    tile('Aurora writer AZ', esc(data.writerAz),
         'ground truth &middot; instance ' +
         esc(data.aurora && data.aurora.writer && data.aurora.writer.instance)),
    tile('Declared AZ (Deployment)', esc(data.preferredAz),
         chip(data.preferredAzInSyncWithWriter,
              'aligned with the writer', 'behind the writer — update pending')),
    tile('This pod&rsquo;s declared AZ', esc(data.self.declaredAz),
         chip(data.podMatchesDeclaredAz,
              'matches the template', 'previous template — awaiting replacement')),
    tile('This pod&rsquo;s actual AZ', esc(data.self.az),
         chip(data.podHonoursOwnPreference,
              'preference honored', 'placed elsewhere — pending relocation')),
  ].join('');

  // Pods per AZ. Deliberately ONE series colour for every AZ row: the measure is
  // a pod count, and giving each AZ its own hue would both collide with the
  // latency card below (where series-1 already means "writer endpoint") and
  // repaint every bar on failover. Identity lives in the row label and the
  // direct value label instead. `unscheduled` is the exception -- a state, not an
  // AZ -- and it gets the reserved warning colour *and* the word.
  const dist = data.podsByAz || [];
  const distTotal = dist.reduce((sum, row) => sum + row.pods, 0);
  const distMax = Math.max(1, ...dist.map((row) => row.pods));
  const populated = dist.filter((row) => row.az && row.pods > 0).length;
  document.getElementById('dist-summary').textContent =
    distTotal + (distTotal === 1 ? ' pod in ' : ' pods in ') + populated +
    (populated === 1 ? ' AZ' : ' AZs');
  document.getElementById('dist-axis-max').textContent = distMax + ' pods';
  document.getElementById('dist-bars').innerHTML = dist.map((row) => {
    const notes = [row.isWriterAz ? 'writer' : null,
                   row.isPreferredAz ? 'preferred' : null].filter(Boolean);
    // 0 gets no bar at all rather than the 3px minimum: "none here" and "a few
    // here" must not look the same.
    const width = row.pods === 0 ? 0 : Math.max(2, (row.pods / distMax) * 100);
    return `<div class="bar-row">
      <div class="sub">${row.az ? esc(row.az) : '<span class="warning">unscheduled</span>'}
        <br><span style="color:var(--muted)">${notes.join(' &middot; ') ||
          (row.az ? esc(row.nodes) + ' node' + (row.nodes === 1 ? '' : 's') : 'no node yet')}</span></div>
      <div class="bar-track"><div class="bar ${row.az ? 's1' : 'pending'}"
        style="width:${Number(width) || 0}%" data-tip="${row.az ? tip(row.az) : 'unscheduled'} —
        ${tip(row.pods)} pod${row.pods === 1 ? '' : 's'} (${tip(row.share)}% of ${distTotal})<br>
        ${tip(row.running)} Running${row.az ? ' · ' + tip(row.nodes) + ' node(s) in this AZ' : ''}
        ${row.isWriterAz ? '<br>holds the Aurora writer' : ''}
        ${row.isPreferredAz ? '<br>the AZ the Deployment declares' : ''}"></div></div>
      <div class="bar-value">${esc(row.pods)} <span class="sub">${esc(row.share)}%</span></div>
    </div>`;
  }).join('') || '<div class="sub">no pods</div>';

  document.getElementById('dist-table').innerHTML =
    `<tr><th>AZ</th><th class="num">pods</th><th class="num">share</th>
     <th class="num">running</th><th class="num">nodes</th><th>role</th></tr>` +
    (dist.length
      ? dist.map((row) => `<tr><td>${row.az ? esc(row.az) : 'unscheduled'}</td>
          <td class="num">${esc(row.pods)}</td><td class="num">${esc(row.share)}%</td>
          <td class="num">${esc(row.running)}</td><td class="num">${row.az ? esc(row.nodes) : '—'}</td>
          <td>${[row.isWriterAz ? 'Aurora writer' : null,
                 row.isPreferredAz ? 'declared in the template' : null]
                .filter(Boolean).join(', ') || '—'}</td></tr>`).join('')
      : `<tr><td colspan="6" class="sub">no pods</td></tr>`);

  const latency = data.latency || [];
  const max = Math.max(0.1, ...latency.map((l) => l.queryMedianMs));
  document.getElementById('axis-max').textContent = max.toFixed(2) + ' ms';
  document.getElementById('bars').innerHTML = latency.map((l, index) => {
    const width = Math.max(2, (l.queryMedianMs / max) * 100);
    const where = l.sameAzAsPod === true ? 'same AZ as this pod'
      : l.sameAzAsPod === false ? 'cross-AZ from this pod' : 'AZ unknown';
    return `<div class="bar-row">
      <div class="sub">${esc(l.label)}<br><span style="color:var(--muted)">${esc(l.serverAz)}</span></div>
      <div class="bar-track"><div class="bar s${index + 1}" style="width:${Number(width) || 0}%"
        data-tip="${tip(l.label)} → ${tip(l.serverInstance)} (${tip(l.serverAz)})<br>
        median ${tip(l.queryMedianMs)} ms · min ${tip(l.queryMinMs)} ms<br>
        connect ${tip(l.connectMs)} ms · ${where}"></div></div>
      <div class="bar-value">${esc(l.queryMedianMs)} ms</div>
    </div>`;
  }).join('') || '<div class="sub">no latency samples</div>';

  document.querySelectorAll('.bar[data-tip]').forEach((bar) => {
    bar.onmousemove = (event) => showTip(event, bar.dataset.tip);
    bar.onmouseleave = hideTip;
  });

  document.getElementById('latency-table').innerHTML =
    `<tr><th>target</th><th>server</th><th>AZ</th><th class="num">connect ms</th>
     <th class="num">median ms</th><th class="num">min ms</th><th>vs pod</th></tr>` +
    latency.map((l) => `<tr><td>${esc(l.label)}</td><td>${esc(l.serverInstance)}</td>
      <td>${esc(l.serverAz)}</td><td class="num">${esc(l.connectMs)}</td>
      <td class="num">${esc(l.queryMedianMs)}</td><td class="num">${esc(l.queryMinMs)}</td>
      <td>${l.sameAzAsPod === true ? 'same AZ' : l.sameAzAsPod === false ? 'cross-AZ' : '—'}</td>
      </tr>`).join('');

  const deployment = data.deployment || {};
  document.getElementById('pod-summary').textContent =
    (deployment.readyReplicas ?? 0) + ' ready / ' + (deployment.desiredReplicas ?? '?') + ' desired';

  const input = document.getElementById('replicas');
  if (document.activeElement !== input && deployment.desiredReplicas != null) {
    input.value = deployment.desiredReplicas;
  }
  if (data.replicaBounds) {
    input.min = data.replicaBounds.min; input.max = data.replicaBounds.max;
  }

  const pdb = data.pdb;
  document.getElementById('pdb').innerHTML = pdb
    ? `${esc(pdb.currentHealthy)}/${esc(pdb.desiredHealthy)} healthy ·
       ${esc(pdb.disruptionsAllowed)} eviction(s) allowed now
       ${pdb.minAvailable != null ? '· minAvailable ' + esc(pdb.minAvailable) : ''}
       ${pdb.maxUnavailable != null ? '· maxUnavailable ' + esc(pdb.maxUnavailable) : ''}`
    : '—';

  const rb = data.rebalancer || {};
  document.getElementById('rebalancer').innerHTML = rb.pod
    ? `${rb.ready ? statusChip('good', 'running') : statusChip('warning', 'not ready')}
       <br>${esc(rb.pod)}${rb.restarts ? ' · ' + esc(rb.restarts) + ' restart(s)' : ''}`
    : statusChip('critical', 'not running');
  document.getElementById('rebalancer-now').textContent = rebalancerNow(data);

  const grabbers = data.grabbers || [];
  document.getElementById('grabber-summary').textContent =
    grabbers.length ? `${grabbers.length}` : 'none';
  const grabberState = {Running: 'good', Pending: 'warning'};
  document.getElementById('grabbers').innerHTML =
    `<tr><th>capacity grabber</th><th>for</th><th>target AZ</th><th>phase</th><th>node</th><th>age</th></tr>` +
    (grabbers.length
      ? grabbers.map((p) => `<tr><td>${esc(p.name)}</td><td>${esc(p.forDeployment)}</td>
          <td>${esc(p.targetAz)}</td>
          <td>${statusChip(grabberState[p.phase] || 'unknown', p.phase || '—')}</td>
          <td>${esc(p.node || '—')}${p.az ? ' (' + esc(p.az) + ')' : ''}</td>
          <td>${esc(ago(p.createdAt))}</td></tr>`).join('')
      : `<tr><td colspan="6" class="sub">${esc(noGrabbersText(data))}</td></tr>`);
  const decisions = rb.decisions || [];
  document.getElementById('decisions').innerHTML =
    `<tr><th>time (UTC)</th><th>decision</th></tr>` +
    (decisions.length
      ? decisions.map((d) => `<tr><td>${esc(d.at)}</td><td>${esc(d.text)}</td></tr>`).join('')
      : `<tr><td colspan="2" class="sub">nothing logged yet</td></tr>`);

  document.getElementById('pods').innerHTML =
    `<tr><th>pod</th><th>phase</th><th>node</th><th>running in</th>
      <th>prefers (own spec)</th></tr>` +
    (data.pods || []).map((pod) => {
      const prefers = (pod.preferredZones || [])
        .map((z) => `weight ${esc(z.weight)} → ${(z.values || []).map(esc).join(', ')}`).join('<br>') || '—';
      // Compared against the pod's OWN declared AZ, not the Deployment's. A pod
      // satisfying its own preference is correctly placed even if the template has
      // since moved on -- that gap is a pending rollout, not a misplacement.
      const aligned = (pod.az && pod.declaredAz)
        ? (pod.az === pod.declaredAz ? 'good' : 'warning') : 'unknown';
      const stale = pod.declaredAz && data.preferredAz
        && pod.declaredAz !== data.preferredAz;
      return `<tr><td class="${pod.isSelf ? 'self' : ''}">${esc(pod.name)}${pod.isSelf ? ' (this pod)' : ''}</td>
        <td>${esc(pod.phase)}</td><td>${esc(pod.node)}</td>
        <td>${statusChip(aligned, pod.az ?? '—')}</td>
        <td>${prefers}${stale ? ' <span class="warning">(older template)</span>' : ''}</td></tr>`;
    }).join('');

  // Requested vs allocatable, as the scheduler sees it: a node is "full" when
  // any one of the three runs out, which on small instances is often pods.
  const resourceCell = (used, total, unit) => {
    if (!total) return '—';
    const pct = Math.round(100 * used / total);
    const kind = pct >= 90 ? 'critical' : pct >= 70 ? 'warning' : 'good';
    return `${statusChip(kind, pct + '%')}<br><span class="sub">${esc(used)}${unit} / ${esc(total)}${unit}
      · ${esc(Math.max(total - used, 0))}${unit} free</span>`;
  };
  document.getElementById('nodes').innerHTML =
    `<tr><th>node</th><th>AZ</th><th>instance type</th><th>provisioned by</th>
      <th>CPU requested</th><th>memory requested</th><th>pods</th><th>ready</th></tr>` +
    (data.nodes || []).map((node) => {
      const a = node.allocatable || {}, r = node.requested || {};
      return `<tr><td>${esc(node.name)}</td><td>${esc(node.az)}</td>
      <td>${esc(node.instanceType)}</td><td>${esc(node.provisionedBy)}</td>
      <td>${resourceCell(r.cpuMillis, a.cpuMillis, 'm')}</td>
      <td>${resourceCell(r.memoryMiB, a.memoryMiB, 'Mi')}</td>
      <td>${resourceCell(r.pods, a.pods, '')}</td>
      <td>${node.ready ? statusChip('good', 'Ready') : statusChip('critical', 'NotReady')}</td></tr>`;
    }).join('');

  document.getElementById('endpoints').innerHTML =
    `<tr><th>endpoint</th><th>zone</th><th>ready</th></tr>` +
    (data.endpoints || []).map((endpoint) => `<tr><td>${esc(endpoint.addresses.join(', '))}
      <br><span class="sub">${esc(endpoint.targetPod)}</span></td>
      <td>${esc(endpoint.zone)}</td>
      <td>${endpoint.ready ? statusChip('good', 'ready') : statusChip('warning', 'not ready')}</td></tr>`).join('');

  const members = (data.aurora && data.aurora.members) || [];
  document.getElementById('members').innerHTML =
    `<tr><th>Aurora instance</th><th>role</th><th>AZ</th><th>status</th></tr>` +
    members.map((member) => `<tr><td>${esc(member.instance)}</td>
      <td>${esc(member.role)}</td><td>${esc(member.az)}</td>
      <td>${esc(member.status)}</td></tr>`).join('');

  const errors = data.errors || {};
  const keys = Object.keys(errors);
  document.getElementById('errors-card').style.display = keys.length ? 'block' : 'none';
  document.getElementById('errors').textContent =
    keys.map((key) => key + ': ' + JSON.stringify(errors[key])).join('\n');
}

function log(message, kind) {
  const element = document.getElementById('log');
  element.className = kind === 'error' ? 'err' : '';
  element.textContent = message;
}

async function refresh() {
  try {
    const response = await fetch('api/state', {cache: 'no-store'});
    if (!response.ok) throw new Error('HTTP ' + response.status);
    render(await response.json());
  } catch (error) {
    log('could not read state: ' + error.message, 'error');
  }
}

async function post(path, body, button) {
  button.disabled = true;
  try {
    const response = await fetch(path, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body || {}),
    });
    const result = await response.json();
    log(result.ok ? result.message : ('failed: ' + result.error),
        result.ok ? 'info' : 'error');
  } catch (error) {
    log('request failed: ' + error.message, 'error');
  } finally {
    button.disabled = false;
    refresh();
  }
}

document.getElementById('failover').onclick = (event) => {
  if (!confirm('Fail over the Aurora writer to the other AZ?')) return;
  post('failover', {}, event.target);
};
document.getElementById('scale').onclick = (event) =>
  post('scale', {replicas: Number(document.getElementById('replicas').value)}, event.target);

refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""
