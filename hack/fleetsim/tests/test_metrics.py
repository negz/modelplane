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

"""Tests for how the fleet's GPUs and replicas' waits are accounted for."""

import dataclasses

import pytest

from hack.fleetsim import engine, fleet, kube, metrics, workload


class Bystander:
    """A scheduler that places nothing, so a test can drive the fleet itself. Lost pods are recreated as they were."""

    def __init__(self, f: fleet.Fleet) -> None:
        """Recreate f's lost pods."""
        self.fleet = f

    def wanted(self, replica: fleet.Replica) -> None:
        """Ignore it."""

    def scale_down(self, deployment: fleet.Deployment, n: int) -> list[fleet.Replica]:  # noqa: ARG002  # The protocol passes them.
        """Remove nothing."""
        return []

    def removed(self, replica: fleet.Replica) -> None:
        """Ignore it."""

    def published(self, cluster: kube.Cluster, old: kube.ClusterView, new: kube.ClusterView) -> None:
        """Ignore it."""

    def pods_lost(self, replica: fleet.Replica, pods: list[kube.Pod]) -> None:
        """Recreate them on the same pools."""
        self.fleet.recreate(replica, pods)

    def scale_up_failed(self, cluster: kube.Cluster, pool: kube.Pool) -> None:
        """Ignore it."""


@dataclasses.dataclass
class GPUsCase:
    """A test case for Sampler.gpus."""

    name: str
    reason: str
    # A replica that's Waiting when the sample is taken, if any.
    waiting: workload.Shape | None
    want: dict[str, int]


# Every case runs the same fleet: one pool of four empty 8-GPU nodes. At the
# start four replicas are assigned to it, in this order, and bind by
# LeastAllocated as their pods appear 15s later:
#
#   serving:    one 4-GPU pod, on n0. Serving 6 minutes later.
#   draining:   one 2-GPU pod, on n1. Preempted at 1000s, so draining at 1010s.
#   recovering: one 2-GPU pod, on n2. n2 fails at 1000s, and the pod is
#               recreated and binds to n1 at 1001s, so it's re-loading at 1010s.
#   stranded:   two 8-GPU pods. One binds to n3. The other never fits.
#
# And at 990s:
#
#   loading:    one 1-GPU pod. It binds to n0 at 1006s, and is starting at
#               1010s.
#
# At 1010s n0 has 3 free GPUs, n1 has 4, n2 has failed, and n3 has none: 7 idle.
GPUS_CASES = [
    GPUsCase(
        name="NothingWaits",
        reason="Idle GPUs that can't host the one pending pod aren't idle while waiting.",
        waiting=None,
        want={
            "serving": 4,
            "loading": 1,
            "stranded": 8,
            "recovering": 2,
            "draining": 2,
            "idle": 7,
            "idle_while_waiting": 0,
            "idle_whole_replica": 0,
        },
    ),
    GPUsCase(
        name="SmallReplicaWaits",
        reason="A Waiting 1-GPU replica fits every node with a free GPU, and fits the pool whole.",
        waiting=workload.small(workload.H100, 1),
        want={
            "serving": 4,
            "loading": 1,
            "stranded": 8,
            "recovering": 2,
            "draining": 2,
            "idle": 7,
            "idle_while_waiting": 7,
            "idle_whole_replica": 7,
        },
    ),
    GPUsCase(
        name="LargeReplicaWaits",
        reason="A Waiting 8-GPU replica fits no node, so no idle GPU counts as waiting.",
        waiting=workload.large(workload.H100),
        want={
            "serving": 4,
            "loading": 1,
            "stranded": 8,
            "recovering": 2,
            "draining": 2,
            "idle": 7,
            "idle_while_waiting": 0,
            "idle_whole_replica": 0,
        },
    ),
]


@pytest.mark.parametrize("case", GPUS_CASES, ids=lambda case: case.name)
def test_gpus(case: GPUsCase) -> None:
    """Every ready GPU is in one category, and idle GPUs count when work could use them."""
    sim = engine.Sim()
    f = fleet.Fleet(sim, fleet.Config())
    nodes = [kube.Node(name=f"n{i}", slot=i, gpus=8, state=kube.NodeState.READY) for i in range(4)]
    c = f.add_cluster("c", [kube.Pool("a", workload.H100, 8, 4, 4, nodes, 4)], kube.Config())
    f.scheduler = Bystander(f)

    def replica(name: str, shape: workload.Shape) -> fleet.Replica:
        d = fleet.Deployment(name=name, priority=workload.STANDARD, shape=shape)
        f.add_deployment(d, 1)
        return d.replicas[0]

    serving = replica("serving", workload.medium(workload.H100, 4))
    draining = replica("draining", workload.medium(workload.H100, 2))
    recovering = replica("recovering", workload.medium(workload.H100, 2))
    stranded = replica("stranded", workload.multi_node(workload.H100))
    loading = replica("loading", workload.small(workload.H100, 1))
    if case.waiting is not None:
        replica("waiting", case.waiting)
    for r in (serving, draining, recovering, stranded):
        f.assign(r, c, ["a"])
    sim.at(990, lambda: f.assign(loading, c, ["a"]))
    sim.at(1000, lambda: f.preempt(draining))
    sim.at(1000, lambda: c.fail("a", 2, 3600))
    sim.run(until=1010)

    got = metrics.Sampler(sim, f, start=2000, end=2000, interval=60).gpus()
    assert got == case.want, case.reason


@dataclasses.dataclass
class WaitsCase:
    """A test case for metrics.waits."""

    name: str
    reason: str
    # What happens to the replica, a 4-GPU pod with a 6-minute cold start:
    # (time, "assign", "preempt" or "remove").
    events: list[tuple[float, str]]
    end: float
    want: metrics.Waits


# Every case has one replica wanted at the start, on a pool of one empty
# 8-GPU node. Its pods appear 15s after it's assigned and bind a second later.
# A preempted replica drains for 60s before it waits again.
WAITS_CASES = [
    WaitsCase(
        name="NeverPlaced",
        reason="A replica never placed waited the whole run, and was never placed or served.",
        events=[],
        end=1000,
        want=metrics.Waits(placed=None, waiting=1000, served=None),
    ),
    WaitsCase(
        name="PlacedOnce",
        reason="A replica waits until its pods bind, and serves a cold start later.",
        events=[(100, "assign")],
        end=1000,
        want=metrics.Waits(placed=116, waiting=116, served=476),
    ),
    WaitsCase(
        name="WaitsAgain",
        reason="Total waiting counts the wait after a preemption, from the drain's end until the pods bind again.",
        events=[(100, "assign"), (1000, "preempt"), (1200, "assign")],
        end=2000,
        want=metrics.Waits(placed=116, waiting=272, served=476),
    ),
    WaitsCase(
        name="StillWaiting",
        reason="A replica waiting again at the end counts its wait up to the end.",
        events=[(100, "assign"), (1000, "preempt")],
        end=2000,
        want=metrics.Waits(placed=116, waiting=1056, served=476),
    ),
    WaitsCase(
        name="RemovedWaiting",
        reason="A replica removed while it waits counts its wait up to its removal.",
        events=[(300, "remove")],
        end=1000,
        want=metrics.Waits(placed=None, waiting=300, served=None),
    ),
]


@pytest.mark.parametrize("case", WAITS_CASES, ids=lambda case: case.name)
def test_waits(case: WaitsCase) -> None:
    """Waits measures time to placement, total time waiting, and time to first serving."""
    sim = engine.Sim()
    f = fleet.Fleet(sim, fleet.Config())
    nodes = [kube.Node(name="n0", slot=0, gpus=8, state=kube.NodeState.READY)]
    c = f.add_cluster("c", [kube.Pool("a", workload.H100, 8, 1, 1, nodes, 1)], kube.Config())
    f.scheduler = Bystander(f)
    d = fleet.Deployment(name="d", priority=workload.STANDARD, shape=workload.medium(workload.H100, 4))
    f.add_deployment(d, 1)
    replica = d.replicas[0]
    actions = {
        "assign": lambda: f.assign(replica, c, ["a"]),
        "preempt": lambda: f.preempt(replica),
        "remove": lambda: f.remove(replica),
    }
    for t, action in case.events:
        sim.at(t, actions[action])
    sim.run(until=case.end)

    got = metrics.waits(replica, case.end)
    assert got == case.want, case.reason
