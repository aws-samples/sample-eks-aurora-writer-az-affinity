# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0

"""Smoke test for the demo page's data endpoint. Stdlib + Flask:
    DB_CLUSTER_IDENTIFIER=x DB_SECRET_ARN=x DB_WRITER_ENDPOINT=x AWS_REGION=us-east-1 \
      python -m unittest -v      (from demo/)

Runs the whole /api/state handler against fake Kubernetes and RDS responses, so
a missing name or a dropped field fails here rather than on the live page."""
import os
import unittest

for k, v in {"DB_CLUSTER_IDENTIFIER": "x", "DB_SECRET_ARN": "x",
             "DB_WRITER_ENDPOINT": "x", "AWS_REGION": "us-east-1"}.items():
    os.environ.setdefault(k, v)

import app as m  # noqa: E402


def fake_k8s(method, path, body=None, content_type=None):
    if "/nodes" in path:
        return {"items": [{"metadata": {"name": "n1", "labels": {"topology.kubernetes.io/zone": "us-east-1a"}},
                           "status": {"conditions": [{"type": "Ready", "status": "True"}],
                                      "allocatable": {"cpu": "2", "memory": "4Gi", "pods": "29"}}}]}
    if "/deployments/" in path:
        return {"metadata": {"name": "web-app", "generation": 1},
                "spec": {"replicas": 2, "template": {"spec": {}}}, "status": {}}
    if "poddisruptionbudgets" in path:
        return {"metadata": {"name": "web-app"}, "spec": {}, "status": {}}
    if "capacity-grabber" in path:
        return {"items": [{"metadata": {"name": "capacity-grabber-web-app-abc",
                                        "labels": {"az-rebalancer/deployment": "web-app",
                                                   "az-rebalancer/zone": "us-east-1a"},
                                        "creationTimestamp": "t"},
                           "spec": {"nodeName": "n1"}, "status": {"phase": "Pending"}}]}
    if "app%3Daz-rebalancer" in path:
        return {"items": [{"metadata": {"name": "az-rebalancer-1", "creationTimestamp": "t"},
                           "status": {"phase": "Running",
                                      "containerStatuses": [{"ready": True, "restartCount": 0}]}}]}
    return {"items": []}


class State(unittest.TestCase):
    def setUp(self):
        m._cache.clear()
        m.k8s = fake_k8s
        m.k8s_text = lambda path: '2026-01-01T00:00:00Z {"event": "writer_az", "az": "us-east-1a"}'
        m.rds_state = lambda: {"writer": {"az": "us-east-1a", "instance": "db-1"},
                               "members": [], "azByInstance": {}}
        m.DB_WRITER_ENDPOINT = m.DB_READER_ENDPOINT = ""

    def test_state_has_no_errors_and_every_field_the_page_reads(self):
        data = m.app.test_client().get("/api/state").get_json()
        self.assertEqual(data.get("errors"), {})
        for key in ["self", "aurora", "writerAz", "preferredAz", "deployment", "pods", "podsByAz",
                    "nodes", "endpoints", "pdb", "rebalancer", "grabbers", "latency", "replicaBounds"]:
            self.assertIn(key, data)
        self.assertEqual([g["phase"] for g in data["grabbers"]], ["Pending"])
        self.assertEqual(data["rebalancer"]["decisions"][0]["event"], "writer_az")

    def test_page_renders(self):
        self.assertEqual(m.app.test_client().get("/").status_code, 200)


if __name__ == "__main__":
    unittest.main()
