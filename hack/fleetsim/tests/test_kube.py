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

"""Tests for a cluster's scheduler and autoscaler."""

import dataclasses

import pytest

from hack.fleetsim import engine, fit, kube

LEAST = fit.NodeChoice.LEAST_ALLOCATED
MOST = fit.NodeChoice.MOST_ALLOCATED


class Recorder:
    """A cluster Listener that records when the autoscaler's failures became observable."""

    def __init__(self, sim: engine.Sim) -> None:
        """Record against sim's clock."""
        self.sim = sim
        self.failures: list[float] = []

    def bound(self, cluster: kube.Cluster, pods: list[kube.Pod]) -> None:
        """Ignore binds."""

    def lost(self, cluster: kube.Cluster, pods: list[kube.Pod]) -> None:
        """Ignore lost pods."""

    def published(self, cluster: kube.Cluster, old: kube.ClusterView, new: kube.ClusterView) -> None:
        """Ignore views."""

    def scale_up_failed(self, cluster: kube.Cluster, pool: kube.Pool) -> None:  # noqa: ARG002  # The Listener protocol passes them.
        """Record the time."""
        self.failures.append(self.sim.now)


def _node(*, name: str, allocated: int) -> kube.Node:
    """A ready 8-GPU node with allocated GPUs already held by something else."""
    return kube.Node(name=name, slot=int(name[1:]), gpus=8, state=kube.NodeState.READY, allocated=allocated)


@dataclasses.dataclass
class BindCase:
    """A test case for a cluster binding pending pods."""

    name: str
    reason: str
    # The GPUs already allocated on each 8-GPU node, n0, n1 and so on.
    nodes: list[int]
    # Each pod's replica, GPUs and priority, in the order they appear.
    pods: list[tuple[int, int, int]]
    # Pods pinned to a node: pod index to node index.
    pins: dict[int, int]
    node_choice: fit.NodeChoice
    gang: bool
    pod_priority: bool
    # The node each pod is bound to after a minute, or None.
    want: list[str | None]


BIND_CASES = [
    BindCase(
        name="LeastAllocatedSpreads",
        reason="LeastAllocated binds the second pod to the emptier node.",
        nodes=[0, 0],
        pods=[(1, 1, 0), (2, 1, 0)],
        pins={},
        node_choice=LEAST,
        gang=False,
        pod_priority=False,
        want=["n0", "n1"],
    ),
    BindCase(
        name="MostAllocatedPacks",
        reason="MostAllocated binds the second pod beside the first.",
        nodes=[0, 0],
        pods=[(1, 1, 0), (2, 1, 0)],
        pins={},
        node_choice=MOST,
        gang=False,
        pod_priority=False,
        want=["n0", "n0"],
    ),
    BindCase(
        name="PodsBindAlone",
        reason="Without gang, a replica's pod binds though its sibling can't, stranding its GPUs.",
        nodes=[0, 8],
        pods=[(1, 8, 0), (1, 8, 0)],
        pins={},
        node_choice=LEAST,
        gang=False,
        pod_priority=False,
        want=["n0", None],
    ),
    BindCase(
        name="GangHoldsNothing",
        reason="With gang, a replica's pods bind all at once or not at all.",
        nodes=[0, 8],
        pods=[(1, 8, 0), (1, 8, 0)],
        pins={},
        node_choice=LEAST,
        gang=True,
        pod_priority=False,
        want=[None, None],
    ),
    BindCase(
        name="GangBindsAll",
        reason="With gang, a replica whose pods all fit binds them all.",
        nodes=[0, 0],
        pods=[(1, 8, 0), (1, 8, 0)],
        pins={},
        node_choice=LEAST,
        gang=True,
        pod_priority=False,
        want=["n0", "n1"],
    ),
    BindCase(
        name="GangSkipsStuckReplica",
        reason="With gang, an older replica that doesn't fit doesn't block a younger one that does.",
        nodes=[0, 8],
        pods=[(1, 8, 0), (1, 8, 0), (2, 4, 0)],
        pins={},
        node_choice=LEAST,
        gang=True,
        pod_priority=False,
        want=[None, None, "n0"],
    ),
    BindCase(
        name="PinnedBindsToPin",
        reason="A pinned pod binds to its node, though the policy prefers another.",
        nodes=[0, 0],
        pods=[(1, 1, 0)],
        pins={0: 1},
        node_choice=LEAST,
        gang=False,
        pod_priority=False,
        want=["n1"],
    ),
    BindCase(
        name="PinnedWaitsForRoom",
        reason="A pod pinned to GPUs something else still holds waits for them.",
        nodes=[8, 0],
        pods=[(1, 8, 0)],
        pins={0: 0},
        node_choice=LEAST,
        gang=False,
        pod_priority=False,
        want=[None],
    ),
    BindCase(
        name="UnpinnedAvoidsReservation",
        reason="An unpinned pod can't take GPUs reserved for a pinned pod, so it binds to the other node.",
        nodes=[0, 0],
        pods=[(2, 8, 0), (1, 8, 0)],
        pins={1: 0},
        node_choice=LEAST,
        gang=False,
        pod_priority=False,
        want=["n1", "n0"],
    ),
    BindCase(
        name="FirstComeFirstBound",
        reason="Without pod priority, the older pod binds first, though the younger has higher priority.",
        nodes=[0],
        pods=[(1, 8, 100), (2, 8, 1000)],
        pins={},
        node_choice=LEAST,
        gang=False,
        pod_priority=False,
        want=["n0", None],
    ),
    BindCase(
        name="HighestPriorityFirst",
        reason="With pod priority, the higher priority pod binds first, though it's younger.",
        nodes=[0],
        pods=[(1, 8, 100), (2, 8, 1000)],
        pins={},
        node_choice=LEAST,
        gang=False,
        pod_priority=True,
        want=[None, "n0"],
    ),
    BindCase(
        name="OrdersNeverPreempts",
        reason="A higher priority pod that doesn't fit lets a lower one bind, and never evicts it.",
        nodes=[4],
        pods=[(1, 8, 1000), (2, 4, 10)],
        pins={},
        node_choice=LEAST,
        gang=False,
        pod_priority=True,
        want=[None, "n0"],
    ),
    BindCase(
        name="GangByPriority",
        reason="With gang and pod priority, the higher priority replica's pods bind first.",
        nodes=[0, 8],
        pods=[(1, 8, 100), (2, 8, 1000)],
        pins={},
        node_choice=LEAST,
        gang=True,
        pod_priority=True,
        want=[None, "n0"],
    ),
]


@pytest.mark.parametrize("case", BIND_CASES, ids=lambda case: case.name)
def test_bind(case: BindCase) -> None:
    """A cluster binds pending pods by its node choice, gang setting, pod priority and pins."""
    sim = engine.Sim()
    nodes = [_node(name=f"n{i}", allocated=a) for i, a in enumerate(case.nodes)]
    pool = kube.Pool("p", "H100", 8, len(nodes), len(nodes), nodes, len(nodes))
    cluster = kube.Cluster(
        sim,
        "c",
        [pool],
        kube.Config(node_choice=case.node_choice, gang=case.gang, pod_priority=case.pod_priority),
        Recorder(sim),
    )
    pods = [kube.Pod(id=i, replica=r, pool="p", gpus=g, priority=q) for i, (r, g, q) in enumerate(case.pods)]
    for pod, node in case.pins.items():
        cluster.reserve(pods[pod], nodes[node])
    cluster.add(pods)
    sim.run(until=60)

    got = [p.node.name if p.node is not None else None for p in pods]
    assert got == case.want, case.reason


@dataclasses.dataclass
class Scaled:
    """What the autoscaler did: each node's slot and state, when its failures became observable, and pods bound."""

    nodes: list[tuple[int, kube.NodeState]]
    failures: list[float]
    bound: int


@dataclasses.dataclass
class AutoscaleCase:
    """A test case for a cluster's autoscaler."""

    name: str
    reason: str
    initial: int
    min_nodes: int
    max_nodes: int
    # The most nodes the cloud can supply.
    obtainable: int
    # The GPUs of each pending pod, which appear at the start.
    pods: list[int]
    until: float
    want: Scaled


AUTOSCALE_CASES = [
    AutoscaleCase(
        name="GrowsToFit",
        reason="The autoscaler bin-packs pending pods onto new nodes, which bind them once provisioned.",
        initial=0,
        min_nodes=0,
        max_nodes=4,
        obtainable=4,
        pods=[8, 8, 4, 4],
        until=600,
        want=Scaled(
            nodes=[(0, kube.NodeState.READY), (1, kube.NodeState.READY), (2, kube.NodeState.READY)],
            failures=[],
            bound=4,
        ),
    ),
    AutoscaleCase(
        name="StockoutGrowsPartly",
        reason="A stockout grants the nodes the cloud has, fails observably 30s later, and retries after backoff.",
        initial=0,
        min_nodes=0,
        max_nodes=4,
        obtainable=1,
        pods=[8, 8],
        until=600,
        # The first scan is 10s after the first bind attempt, at 11s. It
        # retries when the 300s backoff ends, at 311s, and fails again.
        want=Scaled(nodes=[(0, kube.NodeState.READY)], failures=[41.0, 341.0], bound=1),
    ),
    AutoscaleCase(
        name="CappedAtMaxNodes",
        reason="Pods that would need more than max_nodes stay pending, which isn't a failure.",
        initial=0,
        min_nodes=0,
        max_nodes=1,
        obtainable=4,
        pods=[8, 8],
        until=600,
        want=Scaled(nodes=[(0, kube.NodeState.READY)], failures=[], bound=1),
    ),
    AutoscaleCase(
        name="ScalesDownIdle",
        reason="Nodes empty for 15 minutes are removed, highest slot first, down to min_nodes.",
        initial=3,
        min_nodes=1,
        max_nodes=3,
        obtainable=3,
        pods=[],
        until=1000,
        want=Scaled(nodes=[(0, kube.NodeState.READY)], failures=[], bound=0),
    ),
]


@pytest.mark.parametrize("case", AUTOSCALE_CASES, ids=lambda case: case.name)
def test_autoscale(case: AutoscaleCase) -> None:
    """A cluster's autoscaler grows pools for pending pods, within what the cloud can supply, and shrinks idle ones."""
    sim = engine.Sim()
    nodes = [_node(name=f"n{i}", allocated=0) for i in range(case.initial)]
    pool = kube.Pool("p", "H100", 8, case.min_nodes, case.max_nodes, nodes, case.obtainable)
    recorder = Recorder(sim)
    cluster = kube.Cluster(sim, "c", [pool], kube.Config(), recorder)
    pods = [kube.Pod(id=i, replica=i, pool="p", gpus=g) for i, g in enumerate(case.pods)]
    cluster.add(pods)
    sim.run(until=case.until)

    got = Scaled(
        nodes=[(n.slot, n.state) for n in pool.nodes],
        failures=recorder.failures,
        bound=sum(1 for p in pods if p.node is not None),
    )
    assert got == case.want, case.reason
