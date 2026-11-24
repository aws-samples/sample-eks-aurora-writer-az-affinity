# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Unit tests for rebalancer.py. Stdlib only:  python -m unittest -v  (from rebalancer/)."""
import copy
import itertools
import unittest

import rebalancer as r

AZ_A, AZ_B = "us-east-1a", "us-east-1b"
ZONES = {"na1": AZ_A, "nb1": AZ_B}


def deployment(name="web", ns="app", zone=AZ_A, replicas=3, settled=True, extra_terms=()):
    terms = [*extra_terms]
    if zone:
        terms.append({"weight": 100, "preference": {"matchExpressions": [
            {"key": r.ZONE_KEY, "operator": "In", "values": [zone]}]}})
    return {
        "metadata": {"name": name, "namespace": ns, "generation": 2},
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app": name}},
            "template": {"spec": {
                "affinity": {"nodeAffinity": {r.PREFERRED: terms}},
                "containers": [{"name": "web", "resources": {"requests": {"cpu": "250m", "memory": "256Mi"}}}],
            }},
        },
        "status": {"observedGeneration": 2, "replicas": replicas, "readyReplicas": replicas,
                   "availableReplicas": replicas,
                   "updatedReplicas": replicas if settled else replicas - 1},
    }


def pod(name, node, created="2026-01-01T00:00:00Z", ready=True, app="web"):
    return {"metadata": {"name": name, "creationTimestamp": created, "labels": {"app": app}},
            "spec": {"nodeName": node},
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True" if ready else "False"}]}}


def grabber(name="grabber-x", az=AZ_B, deploy="web", ns="app"):
    return {"metadata": {"name": name, "labels": {r.GRABBER_LABEL: "true", r.GRABBER_NS_LABEL: ns,
                                                  r.GRABBER_DEPLOY_LABEL: deploy, r.GRABBER_ZONE_LABEL: az}},
            "status": {}}


def grabber_pod(node="nb1", phase="Running"):
    return {"metadata": {"name": "grabber-pod"}, "spec": {"nodeName": node}, "status": {"phase": phase}}


class FakeKube:
    """Just enough cluster: one or more Deployments, their pods, nodes, and grabbers.

    An eviction removes the pod and adds its replacement on nb1 (writer AZ B),
    i.e. into the room the grabber freed. Set `room=False` to keep new grabbers
    Pending (no capacity)."""

    def __init__(self, deployments, pods, zones=ZONES, grabbers=(), grabber_pods=None, room=True):
        self.deployments, self.pods, self.zones = deployments, pods, dict(zones)
        self.grabbers, self.grabber_pods = list(grabbers), dict(grabber_pods or {})
        self.room, self.calls, self.evict_status = room, [], None
        self.counter = itertools.count()

    def node_zones(self):
        return dict(self.zones)

    def list_deployments(self, ns, selector):
        return [copy.deepcopy(d) for d in self.deployments if d["metadata"]["namespace"] == ns]

    def get_deployment(self, ns, name):
        return copy.deepcopy(next(d for d in self.deployments if d["metadata"]["name"] == name))

    def patch_deployment(self, ns, name, patch):
        self.calls.append(("patch", name, patch))

    def list_pods(self, ns, selector):
        if selector.startswith(r.JOB_NAME_LABEL):
            p = self.grabber_pods.get(selector.split("=", 1)[1])
            return [copy.deepcopy(p)] if p else []
        app = dict(kv.split("=") for kv in selector.split(","))["app"]
        return [copy.deepcopy(p) for p in self.pods if p["metadata"]["labels"]["app"] == app]

    def list_jobs(self, ns, selector):
        want = dict(kv.split("=") for kv in selector.split(","))
        return [copy.deepcopy(g) for g in self.grabbers
                if all(g["metadata"]["labels"].get(k) == v for k, v in want.items())]

    def create_job(self, ns, body):
        name = f"grabber-{next(self.counter)}"
        self.calls.append(("create", name, body))
        self.grabbers.append({"metadata": {"name": name, "labels": body["metadata"]["labels"]}, "status": {}})
        self.grabber_pods[name] = grabber_pod() if self.room else grabber_pod(node=None, phase="Pending")
        return {"metadata": {"name": name, "labels": body["metadata"]["labels"]}}

    def delete_job(self, ns, name):
        self.calls.append(("delete", name))
        self.grabbers = [g for g in self.grabbers if g["metadata"]["name"] != name]

    def delete_pod(self, ns, name):
        for job, p in list(self.grabber_pods.items()):
            if p and p["metadata"]["name"] == name:
                self.grabber_pods[job] = None

    def evict_pod(self, ns, name):
        self.calls.append(("evict", name))
        if self.evict_status:
            raise r.ApiError(self.evict_status, "blocked")
        victim = next(p for p in self.pods if p["metadata"]["name"] == name)
        self.pods = [p for p in self.pods if p is not victim]
        self.pods.append(pod(f"{name}-new", "nb1", app=victim["metadata"]["labels"]["app"]))


def cfg(**overrides):
    env = {"DB_CLUSTER_ID": "db", "POD_NAMESPACE": "app", "SETTLE_SECONDS": "0", "GRABBER_WAIT_SECONDS": "0",
           "REPLACEMENT_TIMEOUT_SECONDS": "0", "PAUSE_BETWEEN_EVICTIONS_SECONDS": "0"}
    env.update(overrides)
    return r.Config(env)


def run(kube, writer=AZ_B, sleep=lambda s: None, **overrides):
    read = writer if callable(writer) else (lambda: writer)
    r.Rebalancer(cfg(**overrides), kube, read, sleep=sleep).run()
    return [c[0] for c in kube.calls]


def strays(n):
    return [pod(f"p{i}", "na1", created=f"2026-01-0{i}T00:00:00Z") for i in range(1, n + 1)]


class WriterAz(unittest.TestCase):
    def test_reads_must_agree(self):
        answers = iter([AZ_A, AZ_B])
        self.assertIsNone(r.settled_writer_az(lambda: next(answers), 0, sleep=lambda s: None))
        self.assertEqual(r.settled_writer_az(lambda: AZ_A, 0, sleep=lambda s: None), AZ_A)

    def test_aurora_reader(self):
        class Rds:
            def describe_db_clusters(self, **kw):
                return {"DBClusters": [{"DBClusterMembers": [
                    {"DBInstanceIdentifier": "i1", "IsClusterWriter": False},
                    {"DBInstanceIdentifier": "i2", "IsClusterWriter": True}]}]}

            def describe_db_instances(self, DBInstanceIdentifier):
                return {"DBInstances": [{"AvailabilityZone": {"i1": AZ_A, "i2": AZ_B}[DBInstanceIdentifier]}]}

        self.assertEqual(r.make_writer_az_reader(cfg(), Rds())(), AZ_B)

    def test_unsettled_does_nothing(self):
        kube = FakeKube([deployment()], strays(1))
        answers = iter([AZ_A, AZ_B])
        self.assertEqual(run(kube, writer=lambda: next(answers)), [])


class Preference(unittest.TestCase):
    def test_no_patch_when_correct(self):
        self.assertIsNone(r.preference_patch(deployment(zone=AZ_B), AZ_B))

    def test_patch_keeps_other_terms_and_never_adds_required(self):
        other = {"weight": 10, "preference": {"matchExpressions": [
            {"key": "node.kubernetes.io/instance-type", "operator": "In", "values": ["m5.large"]}]}}
        patch = r.preference_patch(deployment(zone=AZ_A, extra_terms=[other]), AZ_B)
        node_affinity = patch["spec"]["template"]["spec"]["affinity"]["nodeAffinity"]
        self.assertEqual(node_affinity[r.PREFERRED][0], other)
        self.assertEqual(node_affinity[r.PREFERRED][1]["preference"]["matchExpressions"][0]["values"], [AZ_B])
        self.assertNotIn(r.REQUIRED, node_affinity)

    def test_patch_then_nothing_else_this_pass(self):
        kube = FakeKube([deployment(zone=AZ_A)], strays(1))
        self.assertEqual(run(kube), ["patch"])


class Moving(unittest.TestCase):
    def test_moves_every_stray_when_room_exists(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(3))
        self.assertEqual(run(kube), ["create", "delete", "evict"] * 3)   # a fresh grabber per move
        self.assertEqual([c[1] for c in kube.calls if c[0] == "evict"], ["p1", "p2", "p3"])

    def test_no_room_means_no_eviction_and_grabber_kept(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(2), room=False)
        self.assertEqual(run(kube), ["create"])
        self.assertEqual(len(kube.grabbers), 1)

    def test_pending_grabber_is_reused_next_pass(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(1), grabbers=[grabber()],
                        grabber_pods={"grabber-x": grabber_pod(node=None, phase="Pending")})
        self.assertEqual(run(kube), [])

    def test_grabber_for_old_az_is_replaced(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(1), grabbers=[grabber(az=AZ_A)])
        self.assertEqual(run(kube)[:2], ["delete", "create"])

    def test_no_strays_removes_leftover_grabber(self):
        kube = FakeKube([deployment(zone=AZ_B)], [pod("p1", "nb1")], grabbers=[grabber()])
        self.assertEqual(run(kube), ["delete"])

    def test_waits_while_rolling_out(self):
        kube = FakeKube([deployment(zone=AZ_B, settled=False)], strays(1), grabbers=[grabber()])
        self.assertEqual(run(kube), ["delete"])

    def test_min_replicas_and_unready_pods(self):
        self.assertEqual(run(FakeKube([deployment(zone=AZ_B, replicas=1)], strays(1))), [])
        self.assertEqual(run(FakeKube([deployment(zone=AZ_B)], [pod("p1", "na1", ready=False)])), [])

    def test_pdb_refusal_stops(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(3))
        kube.evict_status = 429
        self.assertEqual(run(kube), ["create", "delete", "evict"])

    def test_never_evicts_before_grabber_pod_is_gone(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(1))
        kube.delete_pod = lambda ns, name: None          # garbage collector is slow
        self.assertNotIn("evict", run(kube))

    def test_waits_for_replacement_before_next_move(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(2))
        evict = kube.evict_pod

        def evict_then_unready(ns, name):
            evict(ns, name)
            kube.deployments[0]["status"]["readyReplicas"] = 2

        kube.evict_pod = evict_then_unready
        self.assertEqual(run(kube, REPLACEMENT_TIMEOUT_SECONDS="10").count("evict"), 1)

    def test_stops_if_replacement_lands_outside_writer_az(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(3))
        evict = kube.evict_pod

        def evict_back_to_old_az(ns, name):
            evict(ns, name)
            kube.pods[-1]["spec"]["nodeName"] = "na1"

        kube.evict_pod = evict_back_to_old_az
        self.assertEqual(run(kube).count("evict"), 1)

    def test_pauses_between_moves_only(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(3))
        slept = []
        run(kube, sleep=slept.append, PAUSE_BETWEEN_EVICTIONS_SECONDS="20")
        self.assertEqual(sum(slept), 40)                  # two pauses for three moves

    def test_multiple_apps_each_moved(self):
        deps = [deployment(name="a", zone=AZ_B), deployment(name="b", zone=AZ_B)]
        pods = [pod("a1", "na1", app="a"), pod("b1", "na1", app="b")]
        kube = FakeKube(deps, pods)
        run(kube)
        self.assertEqual([c[1] for c in kube.calls if c[0] == "evict"], ["a1", "b1"])
        labels = [c[2]["metadata"]["labels"][r.GRABBER_DEPLOY_LABEL] for c in kube.calls if c[0] == "create"]
        self.assertEqual(labels, ["a", "b"])              # each app gets its own grabber


class WriterMoves(unittest.TestCase):
    def test_checked_before_each_eviction(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(3))
        reads = iter([AZ_B, AZ_B, AZ_B, AZ_A])            # settle x2, 1st check, 2nd check
        self.assertEqual(run(kube, writer=lambda: next(reads)).count("evict"), 1)
        self.assertEqual(kube.grabbers, [])               # old-AZ grabber removed

    def test_noticed_during_a_long_replacement_wait(self):
        kube = FakeKube([deployment(zone=AZ_B)], strays(2))
        evict = kube.evict_pod

        def evict_then_slow(ns, name):
            evict(ns, name)
            kube.deployments[0]["status"]["readyReplicas"] = 2

        kube.evict_pod = evict_then_slow
        reads = iter([AZ_B, AZ_B, AZ_B] + [AZ_A] * 50)
        slept = []
        run(kube, writer=lambda: next(reads), sleep=slept.append,
            REPLACEMENT_TIMEOUT_SECONDS="300", WRITER_CHECK_SECONDS="30")
        self.assertEqual(sum(slept), 30)                  # stopped at the first check, not after 300 s


class Grabber(unittest.TestCase):
    def test_shape(self):
        job = r.grabber_job(deployment(zone=AZ_B), AZ_B, cfg())
        self.assertEqual(job["kind"], "Job")
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 600)
        self.assertEqual(job["spec"]["ttlSecondsAfterFinished"], 60)
        spec = job["spec"]["template"]["spec"]
        self.assertEqual(spec["priorityClassName"], "az-rebalancer-capacity-grabber")
        self.assertEqual(spec["containers"][0]["resources"]["requests"], {"cpu": "250m", "memory": "256Mi"})
        terms = spec["affinity"]["nodeAffinity"][r.REQUIRED]["nodeSelectorTerms"]
        self.assertEqual(terms[0]["matchExpressions"][-1]["values"], [AZ_B])

    def test_copies_tolerations_node_selector_and_required_affinity(self):
        d = deployment(zone=AZ_B)
        tmpl = d["spec"]["template"]["spec"]
        tmpl["affinity"]["nodeAffinity"][r.REQUIRED] = {"nodeSelectorTerms": [
            {"matchExpressions": [{"key": "kubernetes.io/arch", "operator": "In", "values": ["amd64"]}]}]}
        tmpl["tolerations"] = [{"key": "dedicated", "operator": "Exists"}]
        tmpl["nodeSelector"] = {"pool": "db-clients"}
        spec = r.grabber_job(d, AZ_B, cfg())["spec"]["template"]["spec"]
        exprs = spec["affinity"]["nodeAffinity"][r.REQUIRED]["nodeSelectorTerms"][0]["matchExpressions"]
        self.assertEqual([e["key"] for e in exprs], ["kubernetes.io/arch", r.ZONE_KEY])
        self.assertEqual(spec["tolerations"], [{"key": "dedicated", "operator": "Exists"}])
        self.assertEqual(spec["nodeSelector"], {"pool": "db-clients"})


if __name__ == "__main__":
    unittest.main()
