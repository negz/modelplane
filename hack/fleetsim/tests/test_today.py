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

import collections.abc
import dataclasses
import functools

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
    # Reconciles that run at once, and how long each takes.
    workers: int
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
        workers=100,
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
        workers=100,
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
        workers=100,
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
        workers=100,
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
        workers=100,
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
        workers=100,
        reconcile_duration=1,
        arrivals=[(0, "d1", LARGE, 3)],
        scales=[(100, "d1", 1)],
        until=200,
        want={"d1": [(STARTING, "a", ["a/h100/0"])]},
    ),
    # With one worker, d2's reconcile waits for d1's, which creates its
    # replica at 1s. d2 reconciles from 1s and sees it.
    Case(
        name="OneWorkerNoOvercommit",
        reason="With one worker, reconciles run one after another, so the second sees the first's replica.",
        clusters={"a": _pool(cluster="a", nodes=1)},
        workers=1,
        reconcile_duration=1,
        arrivals=[(0, "d1", LARGE, 1), (0, "d2", LARGE, 1)],
        scales=[],
        until=100,
        want={"d1": [(STARTING, "a", ["a/h100/0"])], "d2": [(WAITING, None, [])]},
    ),
    # The deployment reconciles at 100s, and deletes the replicas it drops
    # when its reconcile ends at 103s.
    Case(
        name="ScaleDownWaitsForReconcile",
        reason="Placed replicas stay until the deployment's reconcile drops them.",
        clusters={"a": _pool(cluster="a", nodes=2), "b": _pool(cluster="b", nodes=2)},
        workers=100,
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
        workers=100,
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
    f.scheduler = today.Today(sim, f, today.Config(workers=case.workers, reconcile_duration=case.reconcile_duration))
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


@dataclasses.dataclass
class QueueCase:
    """A test case for today.WorkQueue."""

    name: str
    reason: str
    workers: int
    duration: float
    # When each deployment is added to the queue: (time, deployment name).
    adds: list[tuple[float, str]]
    # When each reconcile starts: (time, deployment name).
    want: list[tuple[float, str]]


QUEUE_CASES = [
    QueueCase(
        name="QueuedOnce",
        reason="A deployment added while it's queued isn't queued again.",
        workers=1,
        duration=10,
        adds=[(0, "a"), (1, "b"), (2, "b")],
        want=[(0, "a"), (10, "b")],
    ),
    QueueCase(
        name="RequeuedAfterRunning",
        reason="A deployment added while it's reconciled is reconciled again once that ends.",
        workers=1,
        duration=10,
        adds=[(0, "a"), (5, "a")],
        want=[(0, "a"), (10, "a")],
    ),
    QueueCase(
        name="RequeuedOnce",
        reason="A deployment added twice while it's reconciled is reconciled again only once.",
        workers=1,
        duration=10,
        adds=[(0, "a"), (5, "a"), (6, "a")],
        want=[(0, "a"), (10, "a")],
    ),
    QueueCase(
        name="WorkersRunTogether",
        reason="Reconciles run at once up to the number of workers, and the rest wait for one to end.",
        workers=2,
        duration=10,
        adds=[(0, "a"), (0, "b"), (0, "c")],
        want=[(0, "a"), (0, "b"), (10, "c")],
    ),
    QueueCase(
        name="OldestFirst",
        reason="Queued deployments are reconciled in the order they were added.",
        workers=1,
        duration=10,
        adds=[(0, "a"), (1, "c"), (2, "b")],
        want=[(0, "a"), (10, "c"), (20, "b")],
    ),
]


@pytest.mark.parametrize("case", QUEUE_CASES, ids=lambda case: case.name)
def test_queue(case: QueueCase) -> None:
    """WorkQueue reconciles each deployment once per change, on as many workers as it has."""
    sim = engine.Sim()
    deployments = {n: fleet.Deployment(name=n, priority=workload.STANDARD, shape=LARGE) for _, n in case.adds}
    got: list[tuple[float, str]] = []

    def process(d: fleet.Deployment) -> collections.abc.Callable[[], None]:
        got.append((sim.now, d.name))
        return lambda: None

    queue = today.WorkQueue(sim, case.workers, case.duration, process)
    for t, n in case.adds:
        sim.at(t, functools.partial(queue.add, deployments[n]))
    sim.run(until=100)

    assert got == case.want, case.reason
