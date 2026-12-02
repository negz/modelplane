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

"""Tests for how the fleet's GPUs are accounted for."""

import dataclasses

import pytest

from hack.fleetsim import engine, fleet, kube, metrics, workload


class Bystander:
    """A scheduler that places nothing, so a test can drive the fleet itself."""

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
        """Ignore it."""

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


# Every case runs the same fleet: one pool of three empty 8-GPU nodes. At the
# start four replicas are assigned to it, in this order, and bind by
# LeastAllocated as their pods appear 15s later:
#
#   serving:  one 4-GPU pod, on n0. Serving 6 minutes later.
#   draining: one 2-GPU pod, on n1. Preempted at 1000s, so draining at 1010s.
#   stranded: two 8-GPU pods. One binds to n2. The other never fits.
#   loading:  one 1-GPU pod, assigned at 990s. It binds to n1 at 1006s, and is
#             starting at 1010s.
#
# At 1010s n0 has 4 free GPUs, n1 has 5 and n2 has none: 9 idle.
GPUS_CASES = [
    GPUsCase(
        name="NothingWaits",
        reason="Idle GPUs that can't host the one pending pod aren't idle while waiting.",
        waiting=None,
        want={
            "serving": 4,
            "loading": 1,
            "stranded": 8,
            "draining": 2,
            "idle": 9,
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
            "draining": 2,
            "idle": 9,
            "idle_while_waiting": 9,
            "idle_whole_replica": 9,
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
            "draining": 2,
            "idle": 9,
            "idle_while_waiting": 0,
            "idle_whole_replica": 0,
        },
    ),
]


@pytest.mark.parametrize("case", GPUS_CASES, ids=lambda case: case.name)
def test_gpus(case: GPUsCase) -> None:
    """Every ready GPU is serving, loading, stranded, draining or idle, and idle GPUs count when work could use them."""
    sim = engine.Sim()
    f = fleet.Fleet(sim, fleet.Config())
    nodes = [kube.Node(name=f"n{i}", slot=i, gpus=8, state=kube.NodeState.READY) for i in range(3)]
    c = f.add_cluster("c", [kube.Pool("a", workload.H100, 8, 3, 3, nodes, 3)], kube.Config())
    f.scheduler = Bystander()

    def replica(name: str, shape: workload.Shape) -> fleet.Replica:
        d = fleet.Deployment(name=name, priority=workload.STANDARD, shape=shape)
        f.add_deployment(d, 1)
        return d.replicas[0]

    serving = replica("serving", workload.medium(workload.H100, 4))
    draining = replica("draining", workload.medium(workload.H100, 2))
    stranded = replica("stranded", workload.multi_node(workload.H100))
    loading = replica("loading", workload.small(workload.H100, 1))
    if case.waiting is not None:
        replica("waiting", case.waiting)
    for r in (serving, draining, stranded):
        f.assign(r, c, ["a"])
    sim.at(990, lambda: f.assign(loading, c, ["a"]))
    sim.at(1000, lambda: f.preempt(draining))
    sim.run(until=1010)

    got = metrics.Sampler(sim, f, start=2000, end=2000, interval=60).gpus()
    assert got == case.want, case.reason
