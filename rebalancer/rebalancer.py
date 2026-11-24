# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""az-rebalancer: keep opted-in Deployments in the RDS writer's Availability Zone.

Runs as a single long-lived pod in the application's own namespace, following
that application's database. Every INTERVAL_SECONDS it does one pass:

  1. Read the writer's AZ from the RDS API (two reads that must agree).
  2. For each Deployment labelled az-rebalancer/enabled=true in its namespace:
     a. If its soft zone preference names another AZ, patch it. That starts a
        surge-first rolling update; nothing else happens until it completes.
     b. Otherwise, move its pods that run outside the writer AZ, one at a time:
        capacity grabber -> Running -> delete it -> evict one pod into the room
        -> wait for the replacement to be Ready -> pause -> next.

A capacity grabber is a Job running one pause pod, sized like an app pod and
REQUIRED to run in the writer AZ, at negative priority. It is the only pod with
a hard zone rule and it serves nothing. While it is Pending, Karpenter is adding
a node; nothing is evicted. Kubernetes deletes it after GRABBER_TTL_SECONDS
whatever happens to this process.

Safety: app pods only ever get a preferred zone; evictions go through the
Eviction API (the PDB decides); one pod at a time; the writer AZ is re-checked
while waiting and before every eviction. If this stops, pods stay where they are.

See ../README.md.
"""
import json
import logging
import os
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ZONE_KEY = "topology.kubernetes.io/zone"
PREFERRED = "preferredDuringSchedulingIgnoredDuringExecution"
REQUIRED = "requiredDuringSchedulingIgnoredDuringExecution"
OPT_IN = "az-rebalancer/enabled=true"

GRABBER_LABEL = "az-rebalancer/capacity-grabber"
GRABBER_NS_LABEL = "az-rebalancer/namespace"
GRABBER_DEPLOY_LABEL = "az-rebalancer/deployment"
GRABBER_ZONE_LABEL = "az-rebalancer/zone"
JOB_NAME_LABEL = "batch.kubernetes.io/job-name"

log = logging.getLogger("az-rebalancer")


def emit(event, **fields):
    """One JSON line per action -- the demo page reads these."""
    log.info(json.dumps({"event": event, **fields}, sort_keys=True))


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        num = lambda key, default: float(env.get(key, default))  # noqa: E731
        self.db_cluster_id = env.get("DB_CLUSTER_ID", "")
        self.db_instance_id = env.get("DB_INSTANCE_ID", "")
        if not (self.db_cluster_id or self.db_instance_id):
            raise ValueError("set DB_CLUSTER_ID (Aurora) or DB_INSTANCE_ID (Multi-AZ RDS)")
        # Its own namespace: the app's. Capacity grabbers are created there too.
        self.namespace = env.get("POD_NAMESPACE", "")
        if not self.namespace:
            raise ValueError("POD_NAMESPACE must be set (downward API)")
        self.grabber_priority_class = env.get("GRABBER_PRIORITY_CLASS", "az-rebalancer-capacity-grabber")
        self.grabber_image = env.get("GRABBER_IMAGE", "registry.k8s.io/pause:3.10")
        self.min_replicas = int(num("MIN_REPLICAS", 2))
        self.interval_seconds = num("INTERVAL_SECONDS", 30)          # between passes
        self.settle_seconds = num("SETTLE_SECONDS", 5)               # gap between the two writer reads
        self.writer_check_seconds = num("WRITER_CHECK_SECONDS", 30)  # re-read while waiting
        self.grabber_wait_seconds = num("GRABBER_WAIT_SECONDS", 60)  # then leave it for the next pass
        self.grabber_ttl_seconds = int(num("GRABBER_TTL_SECONDS", 600))
        self.replacement_timeout_seconds = num("REPLACEMENT_TIMEOUT_SECONDS", 300)
        self.pause_between_evictions_seconds = num("PAUSE_BETWEEN_EVICTIONS_SECONDS", 20)
        self.poll_seconds = num("POLL_SECONDS", 5)
        # /tmp is the pod's own emptyDir (the root filesystem is read-only), not
        # a shared directory; the liveness probe reads the file's mtime.
        self.heartbeat_file = env.get("HEARTBEAT_FILE", "/tmp/heartbeat")  # nosec B108


# ---------------------------------------------------------------------------
# Kubernetes API: in-cluster, stdlib only
# ---------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body[:300]}")
        self.status = status


class Kube:
    SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"

    def __init__(self):
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        self.base = f"https://{host}:{port}"
        self.ctx = ssl.create_default_context(cafile=f"{self.SA_DIR}/ca.crt")

    def request(self, method, path, body=None, content_type="application/json"):
        with open(f"{self.SA_DIR}/token") as fh:   # re-read: projected tokens rotate
            token = fh.read().strip()
        if not path.startswith("/"):
            raise ValueError(f"not an API path: {path!r}")
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                     "Content-Type": content_type})
        try:
            # self.base is always https://<in-cluster API server>; path is checked above.
            with urllib.request.urlopen(req, context=self.ctx, timeout=15) as resp:  # nosec B310
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as err:
            raise ApiError(err.code, err.read().decode(errors="replace")) from None

    def _list(self, path, selector):
        return self.request("GET", f"{path}?{urllib.parse.urlencode({'labelSelector': selector})}")["items"]

    def _delete(self, path, body):
        try:
            self.request("DELETE", path, body)
        except ApiError as err:
            if err.status != 404:
                raise

    def list_deployments(self, ns, selector):
        return self._list(f"/apis/apps/v1/namespaces/{ns}/deployments", selector)

    def get_deployment(self, ns, name):
        return self.request("GET", f"/apis/apps/v1/namespaces/{ns}/deployments/{name}")

    def patch_deployment(self, ns, name, patch):
        return self.request("PATCH", f"/apis/apps/v1/namespaces/{ns}/deployments/{name}",
                            patch, "application/merge-patch+json")

    def list_pods(self, ns, selector):
        return self._list(f"/api/v1/namespaces/{ns}/pods", selector)

    def delete_pod(self, ns, name):
        self._delete(f"/api/v1/namespaces/{ns}/pods/{name}", {"gracePeriodSeconds": 0})

    def evict_pod(self, ns, name):
        self.request("POST", f"/api/v1/namespaces/{ns}/pods/{name}/eviction", {
            "apiVersion": "policy/v1", "kind": "Eviction",
            "metadata": {"name": name, "namespace": ns}})

    def list_jobs(self, ns, selector):
        return self._list(f"/apis/batch/v1/namespaces/{ns}/jobs", selector)

    def create_job(self, ns, job):
        return self.request("POST", f"/apis/batch/v1/namespaces/{ns}/jobs", job)

    def delete_job(self, ns, name):
        self._delete(f"/apis/batch/v1/namespaces/{ns}/jobs/{name}",
                     {"propagationPolicy": "Background", "gracePeriodSeconds": 0})

    def node_zones(self):
        nodes = self.request("GET", "/api/v1/nodes")["items"]
        return {n["metadata"]["name"]: n["metadata"].get("labels", {}).get(ZONE_KEY) for n in nodes}


# ---------------------------------------------------------------------------
# RDS: which AZ is the writer in?
# ---------------------------------------------------------------------------
def make_writer_az_reader(cfg, rds=None):
    if rds is None:
        import boto3  # only in the real image; tests inject a fake
        # Explicit region: older botocore reads only AWS_DEFAULT_REGION.
        rds = boto3.client("rds", region_name=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"))

    def instance_az(instance_id):
        return rds.describe_db_instances(DBInstanceIdentifier=instance_id)["DBInstances"][0].get("AvailabilityZone")

    def read():
        if not cfg.db_cluster_id:                       # Multi-AZ RDS instance
            return instance_az(cfg.db_instance_id)
        members = rds.describe_db_clusters(DBClusterIdentifier=cfg.db_cluster_id)["DBClusters"][0]["DBClusterMembers"]
        writers = [m["DBInstanceIdentifier"] for m in members if m["IsClusterWriter"]]
        return instance_az(writers[0]) if len(writers) == 1 else None

    return read


def settled_writer_az(read, settle_seconds, sleep=time.sleep):
    """Two reads that agree, or None. Just after a failover the API can still
    name the old writer; acting on that would roll every app for nothing."""
    first = read()
    sleep(settle_seconds)
    second = read()
    if first and first == second:
        return first
    emit("writer_az_unsettled", first=first, second=second)
    return None


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------
def _zone_term(term):
    exprs = term.get("preference", {}).get("matchExpressions", [])
    return len(exprs) == 1 and exprs[0].get("key") == ZONE_KEY and exprs[0].get("operator") == "In"


def _preferred_terms(deployment):
    affinity = deployment["spec"]["template"]["spec"].get("affinity") or {}
    return list((affinity.get("nodeAffinity") or {}).get(PREFERRED, []))


def current_preferred_zone(deployment):
    for term in _preferred_terms(deployment):
        if _zone_term(term):
            values = term["preference"]["matchExpressions"][0].get("values", [])
            return values[0] if len(values) == 1 else None
    return None


def preference_patch(deployment, az):
    """Merge patch setting the soft zone preference to `az` (other preferred
    terms kept), or None if it already says `az`. Never adds a required rule."""
    if current_preferred_zone(deployment) == az:
        return None
    terms = [t for t in _preferred_terms(deployment) if not _zone_term(t)]
    terms.append({"weight": 100, "preference": {"matchExpressions": [
        {"key": ZONE_KEY, "operator": "In", "values": [az]}]}})
    return {"spec": {"template": {"spec": {"affinity": {"nodeAffinity": {PREFERRED: terms}}}}}}


def is_settled(deployment):
    """Fully rolled out, every replica Ready and available, nothing terminating."""
    want = deployment["spec"].get("replicas", 1)
    status = deployment.get("status", {})
    return (status.get("observedGeneration", 0) >= deployment["metadata"].get("generation", 0)
            and all(status.get(k, 0) == want for k in
                    ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")))


def is_ready(pod):
    status = pod.get("status", {})
    return (not pod["metadata"].get("deletionTimestamp") and status.get("phase") == "Running"
            and any(c.get("type") == "Ready" and c.get("status") == "True"
                    for c in status.get("conditions", [])))


def stray_pods(pods, node_zones, az):
    """Ready pods on a node outside `az`, oldest first."""
    strays = [p for p in pods if is_ready(p) and node_zones.get(p["spec"].get("nodeName")) not in (None, az)]
    return sorted(strays, key=lambda p: p["metadata"].get("creationTimestamp", ""))


def job_finished(job):
    return any(c.get("type") in ("Complete", "Failed") and c.get("status") == "True"
               for c in job.get("status", {}).get("conditions", []))


def grabber_job(deployment, az, cfg):
    """A Job running one pause pod that needs exactly the room one app pod needs,
    on a node the app could use, in `az`.

    One pause container per app container, copying its requests (no quantity
    arithmetic). The app's nodeSelector, tolerations and required node affinity
    are copied too: a grabber that ignored them could find room on nodes the
    app can't run on. activeDeadlineSeconds + ttlSecondsAfterFinished make
    Kubernetes delete it on its own."""
    ns, name = deployment["metadata"]["namespace"], deployment["metadata"]["name"]
    tmpl = deployment["spec"]["template"]["spec"]

    zone = {"key": ZONE_KEY, "operator": "In", "values": [az]}
    app_terms = (((tmpl.get("affinity") or {}).get("nodeAffinity") or {}).get(REQUIRED) or {}).get("nodeSelectorTerms")
    terms = ([{**t, "matchExpressions": [*t.get("matchExpressions", []), zone]} for t in app_terms]
             if app_terms else [{"matchExpressions": [zone]}])

    containers = [{
        "name": f"pause-{i}",
        "image": cfg.grabber_image,
        "resources": {"requests": (c.get("resources") or {}).get("requests") or {}},
        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                            "capabilities": {"drop": ["ALL"]}},
    } for i, c in enumerate(tmpl["containers"])]

    spec = {
        "priorityClassName": cfg.grabber_priority_class,
        "terminationGracePeriodSeconds": 0,
        "automountServiceAccountToken": False,
        "restartPolicy": "Never",
        "securityContext": {"runAsNonRoot": True, "runAsUser": 65535,
                            "seccompProfile": {"type": "RuntimeDefault"}},
        "affinity": {"nodeAffinity": {REQUIRED: {"nodeSelectorTerms": terms}}},
        "containers": containers,
    }
    for key in ("nodeSelector", "tolerations"):
        if tmpl.get(key):
            spec[key] = tmpl[key]

    labels = {GRABBER_LABEL: "true", GRABBER_NS_LABEL: ns, GRABBER_DEPLOY_LABEL: name, GRABBER_ZONE_LABEL: az}
    return {
        "apiVersion": "batch/v1", "kind": "Job",
        "metadata": {"generateName": f"capacity-grabber-{name[:30]}-", "labels": labels},
        "spec": {"activeDeadlineSeconds": cfg.grabber_ttl_seconds, "ttlSecondsAfterFinished": 60,
                 "backoffLimit": 0, "template": {"metadata": {"labels": labels}, "spec": spec}},
    }


# ---------------------------------------------------------------------------
# One pass
# ---------------------------------------------------------------------------
class Rebalancer:
    def __init__(self, cfg, kube, read_writer_az, sleep=time.sleep):
        self.cfg, self.kube, self.read_writer_az, self.sleep = cfg, kube, read_writer_az, sleep
        self.az = None
        self.writer_moved = False

    def run(self):
        self.az = settled_writer_az(self.read_writer_az, self.cfg.settle_seconds, self.sleep)
        if not self.az:
            return
        self.node_zones = self.kube.node_zones()
        for d in self.kube.list_deployments(self.cfg.namespace, OPT_IN):
            if self.writer_moved:
                return            # the next pass starts over with the new AZ
            self.reconcile(d)

    def reconcile(self, d):
        ns, name, az = d["metadata"]["namespace"], d["metadata"]["name"], self.az
        grabbers = [g for g in self.kube.list_jobs(self.cfg.namespace,
                                                   f"{GRABBER_LABEL}=true,{GRABBER_NS_LABEL}={ns},{GRABBER_DEPLOY_LABEL}={name}")
                    if not job_finished(g) and not g["metadata"].get("deletionTimestamp")]

        # a. Point the preference at the writer AZ. The rolling update does the rest.
        patch = preference_patch(d, az)
        if patch:
            emit("patch_preference", namespace=ns, deployment=name, old=current_preferred_zone(d), new=az)
            self.kube.patch_deployment(ns, name, patch)
            return self.drop(grabbers)

        # b. Move strays -- only from a quiet, fully Ready Deployment.
        selector = ",".join(f"{k}={v}" for k, v in sorted(d["spec"]["selector"].get("matchLabels", {}).items()))
        if (not is_settled(d) or d["spec"].get("replicas", 1) < self.cfg.min_replicas
                or not selector or d["spec"]["selector"].get("matchExpressions") or len(name) > 63):
            return self.drop(grabbers)

        grabber = next((g for g in grabbers if g["metadata"]["labels"].get(GRABBER_ZONE_LABEL) == az), None)
        self.drop([g for g in grabbers if g is not grabber])   # old AZ, duplicates

        while True:
            strays = stray_pods(self.kube.list_pods(ns, selector), self.node_zones, az)
            if not strays:
                return self.drop([grabber] if grabber else [])
            if grabber is None:
                grabber = self.kube.create_job(self.cfg.namespace, grabber_job(d, az, self.cfg))
                emit("create_grabber", namespace=ns, deployment=name, az=az, strays=len(strays))
            grabber_name = grabber["metadata"]["name"]

            # Wait for room. Still Pending -> Karpenter is adding a node; keep the
            # grabber for the next pass and evict nothing.
            if not self.wait_until(self.cfg.grabber_wait_seconds, lambda: self.grabber_running(grabber_name)):
                if self.writer_moved:
                    self.drop([grabber])
                return
            if not self.writer_unchanged():
                return self.drop([grabber])

            # Free the room -- it only exists once the grabber's pod is really
            # gone -- then evict one stray straight into it.
            self.drop([grabber])
            grabber = None
            gone = f"{JOB_NAME_LABEL}={grabber_name}"
            if not self.wait_until(30, lambda: not self.kube.list_pods(self.cfg.namespace, gone), poll=1):
                return

            victim = strays[0]
            before = {p["metadata"]["name"] for p in self.kube.list_pods(ns, selector)}
            try:
                self.kube.evict_pod(ns, victim["metadata"]["name"])
            except ApiError as err:
                if err.status != 429:
                    raise
                return emit("evict_blocked_by_pdb", namespace=ns, deployment=name, pod=victim["metadata"]["name"])
            emit("evict", namespace=ns, deployment=name, pod=victim["metadata"]["name"],
                 from_zone=self.node_zones.get(victim["spec"]["nodeName"]), to_zone=az)

            # Wait until the victim is gone and the Deployment is fully Ready again.
            def settled_again():
                names = {p["metadata"]["name"] for p in self.kube.list_pods(ns, selector)}
                return victim["metadata"]["name"] not in names and is_settled(self.kube.get_deployment(ns, name))
            if not self.wait_until(self.cfg.replacement_timeout_seconds, settled_again):
                if not self.writer_moved:
                    emit("replacement_not_ready_yet", namespace=ns, deployment=name)
                return

            # If the scheduler put the replacement elsewhere anyway, stop rather than churn.
            landed = self.zones_of_new_pods(ns, selector, before)
            if landed and az not in landed:
                return emit("replacement_landed_outside_writer_az", namespace=ns, deployment=name,
                            zones=sorted(z or "?" for z in landed))

            # Warm-up pause before the next move (skipped after the last one).
            if stray_pods(self.kube.list_pods(ns, selector), self.node_zones, az):
                self.wait_until(self.cfg.pause_between_evictions_seconds, lambda: False)
                if self.writer_moved:
                    return

    # --- helpers ---
    def grabber_running(self, job_name):
        pods = self.kube.list_pods(self.cfg.namespace, f"{JOB_NAME_LABEL}={job_name}")
        pod = next((p for p in pods if not p["metadata"].get("deletionTimestamp")), None)
        if not pod or pod.get("status", {}).get("phase") != "Running":
            return False
        return self.zone_of(pod["spec"].get("nodeName")) == self.az

    def zone_of(self, node):
        if node not in self.node_zones:            # a node Karpenter just added
            self.node_zones = self.kube.node_zones()
        return self.node_zones.get(node)

    def zones_of_new_pods(self, ns, selector, before):
        return {self.zone_of(p["spec"].get("nodeName"))
                for p in self.kube.list_pods(ns, selector) if p["metadata"]["name"] not in before}

    def drop(self, grabbers):
        """Delete grabber Jobs, and their pods at once (grace 0) so the room frees now."""
        for g in grabbers:
            name = g["metadata"]["name"]
            self.kube.delete_job(self.cfg.namespace, name)
            for p in self.kube.list_pods(self.cfg.namespace, f"{JOB_NAME_LABEL}={name}"):
                self.kube.delete_pod(self.cfg.namespace, p["metadata"]["name"])

    def writer_unchanged(self):
        current = self.read_writer_az()
        if current and current != self.az:
            if not self.writer_moved:
                emit("writer_moved_mid_run", was=self.az, now=current)
            self.writer_moved = True
        return not self.writer_moved

    def wait_until(self, timeout, check, poll=None):
        """Poll `check` until true (True) or `timeout` passes (False), re-reading
        the writer AZ every WRITER_CHECK_SECONDS; a move ends the wait (False)."""
        poll = self.cfg.poll_seconds if poll is None else poll
        waited = since_check = 0.0
        while not check():
            if waited >= timeout:
                return False
            self.sleep(poll)
            waited += poll
            since_check += poll
            if since_check >= self.cfg.writer_check_seconds:
                since_check = 0.0
                if not self.writer_unchanged():
                    return False
        return True


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------
def touch(path):
    try:
        with open(path, "w") as fh:
            fh.write(str(time.time()))
    except OSError:
        pass  # the liveness probe catches a loop that can't beat


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    cfg = Config()
    kube, read_writer_az = Kube(), make_writer_az_reader(cfg)

    def sleep(seconds):
        touch(cfg.heartbeat_file)   # every wait proves the loop is alive
        time.sleep(seconds)

    emit("started", interval_seconds=cfg.interval_seconds)
    while True:
        touch(cfg.heartbeat_file)
        try:
            Rebalancer(cfg, kube, read_writer_az, sleep=sleep).run()
        except Exception as err:  # noqa: BLE001 -- one bad pass must not end the loop
            emit("pass_failed", error=f"{type(err).__name__}: {err}")
        sleep(cfg.interval_seconds)


if __name__ == "__main__":
    main()
