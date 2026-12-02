# Copyright 2026 The Modelplane Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for variant A, Modelplane's scheduler today."""

import dataclasses
import functools
import random

import pytest

from hack.fleetsim import engine, fleet, kube, today, workload

WAITING = fleet.State.WAITING
ASSIGNED = fleet.State.ASSIGNED
STARTING = fleet.State.STARTING

LARGE = workload.large(workload.H100)


def _pool(*, cluster: str, nodes: int) -> kube.Pool:
    """A fixed H100 pool, named h100, of ready empty 8-GPU nodes."""
    ready = [kube.Node(name=f"{cluster}/h100/{i}", slot=i, gpus=8, state=kube.NodeState.READY) for i in range(nodes)]
    return kube.Pool("h100", workload.H100, 8, nodes, nodes, ready, nodes)


@dataclasses.dataclass
class Case:
    """A test case for today's scheduler placing deployments' replicas on a small fleet."""

    name: str
    reason: str
    # Cluster name to its one pool.
    clusters: dict[str, kube.Pool]
    # Every reconcile starts as soon as it's triggered, and takes this long.
    reconcile_duration: float
    # When each deployment arrives: (time, name, shape, desired replicas).
    arrivals: list[tuple[float, str, workload.Shape, int]]
    # When deployments' desired replicas change: (time, name, desired replicas).
    scales: list[tuple[float, str, int]]
    until: float
    # Each deployment's replicas, oldest first: state, cluster, and the nodes its bound pods are on.
    want: dict[str, list[tuple[fleet.State, str | None, list[str]]]]


CASES = [
    # Both deployments reconcile at 0s against a snapshot with no replicas,
    # and create their replicas at 1s. d1's pod binds at 17s.
    Case(
        name="ConcurrentOvercommit",
        reason="Two deployments reconciling at once read the same snapshot, so both take the last node.",
        clusters={"a": _pool(cluster="a", nodes=1)},
        reconcile_duration=1,
        arrivals=[(0, "d1", LARGE, 1), (0, "d2", LARGE, 1)],
        scales=[],
        until=100,
        want={"d1": [(STARTING, "a", ["a/h100/0"])], "d2": [(ASSIGNED, "a", [])]},
    ),
    # d0 binds at 17s, so the pool has an allocation time. d1's replica exists
    # from 101s, and d2 reconciles at 105s, before d1's pod binds at 117s.
    Case(
        name="UnsettledCharged",
        reason="A replica the pool's histogram doesn't count yet is charged, so a later reconcile leaves its node.",
        clusters={"a": _pool(cluster="a", nodes=2)},
        reconcile_duration=1,
        arrivals=[(0, "d0", LARGE, 1), (100, "d1", LARGE, 1), (105, "d2", LARGE, 1)],
        scales=[],
        until=200,
        want={
            "d0": [(STARTING, "a", ["a/h100/0"])],
            "d1": [(STARTING, "a", ["a/h100/1"])],
            "d2": [(WAITING, None, [])],
        },
    ),
    # d1's pod binds at 17s, and the cluster's status and d1's show it at 32s.
    Case(
        name="SettledNotCharged",
        reason="A replica the cluster's histogram counts isn't charged again, so the node it leaves free is used.",
        clusters={"a": _pool(cluster="a", nodes=2)},
        reconcile_duration=1,
        arrivals=[(0, "d1", LARGE, 1), (100, "d2", LARGE, 1)],
        scales=[],
        until=200,
        want={"d1": [(STARTING, "a", ["a/h100/0"])], "d2": [(STARTING, "a", ["a/h100/1"])]},
    ),
    # d1 takes a's only node. d2 would go to a, the first cluster by name.
    Case(
        name="FillsFreeNodes",
        reason="A replica goes to a cluster with a free node, passing over one with none.",
        clusters={"a": _pool(cluster="a", nodes=1), "b": _pool(cluster="b", nodes=1)},
        reconcile_duration=1,
        arrivals=[(0, "d1", LARGE, 1), (100, "d2", LARGE, 1)],
        scales=[],
        until=200,
        want={"d1": [(STARTING, "a", ["a/h100/0"])], "d2": [(STARTING, "b", ["b/h100/0"])]},
    ),
    # One reconcile places all three: a, then b, then a again. The replicas are
    # created in the order schedule() returns them, a's two then b's.
    Case(
        name="SpreadThenPack",
        reason="A deployment's replicas spread across clusters, and pack onto one only once each has its share.",
        clusters={"a": _pool(cluster="a", nodes=2), "b": _pool(cluster="b", nodes=2)},
        reconcile_duration=1,
        arrivals=[(0, "d1", LARGE, 3)],
        scales=[],
        until=100,
        want={
            "d1": [
                (STARTING, "a", ["a/h100/0"]),
                (STARTING, "a", ["a/h100/1"]),
                (STARTING, "b", ["b/h100/0"]),
            ]
        },
    ),
    # schedule() drops a's second replica, then b's, the later cluster by name.
    Case(
        name="ScaleDownDropsWhatScheduleDrops",
        reason="Scaling down removes the replicas schedule() drops: the most loaded cluster's highest index first.",
        clusters={"a": _pool(cluster="a", nodes=2), "b": _pool(cluster="b", nodes=2)},
        reconcile_duration=1,
        arrivals=[(0, "d1", LARGE, 3)],
        scales=[(100, "d1", 1)],
        until=200,
        want={"d1": [(STARTING, "a", ["a/h100/0"])]},
    ),
    # The deployment reconciles at 100s, and deletes the replicas it drops
    # when its reconcile ends at 103s.
    Case(
        name="ScaleDownWaitsForReconcile",
        reason="Placed replicas stay until the deployment's reconcile drops them.",
        clusters={"a": _pool(cluster="a", nodes=2), "b": _pool(cluster="b", nodes=2)},
        reconcile_duration=3,
        arrivals=[(0, "d1", LARGE, 3)],
        scales=[(100, "d1", 1)],
        until=102,
        want={
            "d1": [
                (STARTING, "a", ["a/h100/0"]),
                (STARTING, "a", ["a/h100/1"]),
                (STARTING, "b", ["b/h100/0"]),
            ]
        },
    ),
    # Dropping the placed replica instead would leave the other waiting until
    # the cluster's status shows the freed node at 115s.
    Case(
        name="ScaleDownUnmetDemandFirst",
        reason="Scaling down a deployment that has replicas it couldn't place drops those first.",
        clusters={"a": _pool(cluster="a", nodes=1)},
        reconcile_duration=1,
        arrivals=[(0, "d1", LARGE, 2)],
        scales=[(100, "d1", 1)],
        until=110,
        want={"d1": [(STARTING, "a", ["a/h100/0"])]},
    ),
]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_today(case: Case) -> None:
    """Today's scheduler places deployments' replicas on a small fleet."""
    sim = engine.Sim()
    f = fleet.Fleet(sim, fleet.Config())
    for name, pool in case.clusters.items():
        f.add_cluster(name, [pool], kube.Config())
    config = today.Config(max_delay=0, reconcile_duration=case.reconcile_duration)
    f.scheduler = today.Today(sim, f, config, random.Random(0))
    deployments = {}
    for t, name, shape, replicas in case.arrivals:
        deployments[name] = fleet.Deployment(name=name, priority=workload.STANDARD, shape=shape)
        sim.at(t, functools.partial(f.add_deployment, deployments[name], replicas))
    for t, name, replicas in case.scales:
        sim.at(t, functools.partial(f.set_desired, deployments[name], replicas))
    sim.run(until=case.until)

    got = {
        name: [
            (
                r.state,
                r.cluster.name if r.cluster is not None else None,
                sorted(p.node.name for p in r.pods if p.node is not None),
            )
            for r in d.replicas
        ]
        for name, d in deployments.items()
    }
    assert got == case.want, case.reason
