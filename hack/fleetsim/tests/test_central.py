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

"""Tests for variants B and C, the fleet schedulers."""

import dataclasses
import functools

import pytest

from hack.fleetsim import central, engine, fit, fleet, kube, workload

LEAST = fit.NodeChoice.LEAST_ALLOCATED
MOST = fit.NodeChoice.MOST_ALLOCATED

WAITING = fleet.State.WAITING
ASSIGNED = fleet.State.ASSIGNED
STARTING = fleet.State.STARTING
SERVING = fleet.State.SERVING
DRAINING = fleet.State.DRAINING


def _replica(*, id: int, priority: int, serving_since: float | None) -> fleet.Replica:  # noqa: A002  # Named for the field it sets.
    """A replica of its own deployment, serving since serving_since if that's set."""
    d = fleet.Deployment(name=f"d{id}", priority=priority, shape=workload.medium(workload.H100, 4))
    return fleet.Replica(id=id, deployment=d, wanted_at=0, waiting_since=0, serving_since=serving_since)


@dataclasses.dataclass
class VictimsCase:
    """A test case for central.choose_victims."""

    name: str
    reason: str
    candidates: list[fleet.Replica]
    # The replica fits once victims holding this many GPUs are gone.
    need: int
    # The GPUs each candidate holds, by id.
    gpus: dict[int, int]
    # The ids of the victims, or None if no victims make it fit.
    want: list[int] | None


VICTIMS_CASES = [
    VictimsCase(
        name="LowestPriorityFirst",
        reason="Of a dev and a standard replica, either of which makes room, the dev one goes.",
        candidates=[
            _replica(id=1, priority=workload.STANDARD, serving_since=200),
            _replica(id=2, priority=workload.DEV, serving_since=100),
        ],
        need=4,
        gpus={1: 4, 2: 4},
        want=[2],
    ),
    VictimsCase(
        name="MostRecentFirst",
        reason="Of two dev replicas, the one that started serving most recently goes.",
        candidates=[
            _replica(id=1, priority=workload.DEV, serving_since=100),
            _replica(id=2, priority=workload.DEV, serving_since=200),
        ],
        need=4,
        gpus={1: 4, 2: 4},
        want=[2],
    ),
    VictimsCase(
        name="NotServingFirst",
        reason="A replica that isn't serving yet goes before one that is.",
        candidates=[
            _replica(id=1, priority=workload.DEV, serving_since=100),
            _replica(id=2, priority=workload.DEV, serving_since=None),
        ],
        need=4,
        gpus={1: 4, 2: 4},
        want=[2],
    ),
    VictimsCase(
        name="SparesWhatItCan",
        reason="Taking victims in order overshoots, so the first, which the second makes unneeded, is spared.",
        candidates=[
            _replica(id=1, priority=workload.DEV, serving_since=200),
            _replica(id=2, priority=workload.DEV, serving_since=100),
        ],
        need=8,
        gpus={1: 4, 2: 8},
        want=[2],
    ),
    VictimsCase(
        name="NotEnough",
        reason="When even every candidate doesn't make room, there are no victims.",
        candidates=[_replica(id=1, priority=workload.DEV, serving_since=100)],
        need=8,
        gpus={1: 4},
        want=None,
    ),
    VictimsCase(
        name="FitsAlready",
        reason="A replica that fits without preempting anything has no victims.",
        candidates=[_replica(id=1, priority=workload.DEV, serving_since=100)],
        need=0,
        gpus={1: 4},
        want=[],
    ),
]


@pytest.mark.parametrize("case", VICTIMS_CASES, ids=lambda case: case.name)
def test_victims(case: VictimsCase) -> None:
    """Choose_victims takes the fewest, least valuable victims that make room."""
    victims = central.choose_victims(case.candidates, lambda vs: sum(case.gpus[v.id] for v in vs) >= case.need)
    got = None if victims is None else [v.id for v in victims]
    assert got == case.want, case.reason


def _pool(*, cluster: str, ready: int, max_nodes: int, obtainable: int) -> kube.Pool:
    """An H100 pool, named h100, of ready empty 8-GPU nodes that autoscales up to max_nodes if that's more."""
    nodes = [kube.Node(name=f"{cluster}/h100/{i}", slot=i, gpus=8, state=kube.NodeState.READY) for i in range(ready)]
    return kube.Pool("h100", workload.H100, 8, ready, max_nodes, nodes, obtainable)


@dataclasses.dataclass
class Outcome:
    """Where each replica is, and the disruption it took to get there."""

    # Each replica's state, cluster, and the nodes its bound pods are on.
    replicas: dict[str, tuple[fleet.State, str | None, list[str]]]
    preemptions: float
    corrections: float
    withdrawals: float
    admission_refusals: float


@dataclasses.dataclass
class ScheduleCase:
    """A test case for a fleet scheduler placing replicas on a small fleet."""

    name: str
    reason: str
    # Variant C if set, else variant B.
    confirm: bool
    # Whether B believes where the view shows pods bound.
    observe_pods: bool
    node_choice: fit.NodeChoice
    clusters: dict[str, kube.Pool]
    # Pods the fleet doesn't know about, by cluster, which appear at the start.
    blockers: dict[str, list[int]]
    # When each one-replica deployment arrives: (time, name, shape, priority).
    arrivals: list[tuple[float, str, workload.Shape, int]]
    # When deployments leave: (time, name).
    ends: list[tuple[float, str]]
    until: float
    want: Outcome


SCHEDULE_CASES = [
    # Both replicas are placed in the pass at 5s, before the view shows either.
    ScheduleCase(
        name="AssumeSamePass",
        reason="B charges its first placement to the ledger, so the second doesn't double-book the first cluster.",
        confirm=False,
        observe_pods=True,
        node_choice=LEAST,
        clusters={
            "a": _pool(cluster="a", ready=1, max_nodes=1, obtainable=1),
            "b": _pool(cluster="b", ready=1, max_nodes=1, obtainable=1),
        },
        blockers={},
        arrivals=[
            (0, "r1", workload.large(workload.H100), workload.STANDARD),
            (0, "r2", workload.large(workload.H100), workload.STANDARD),
        ],
        ends=[],
        until=100,
        want=Outcome(
            replicas={"r1": (STARTING, "a", ["a/h100/0"]), "r2": (STARTING, "b", ["b/h100/0"])},
            preemptions=0,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # r1 is placed at 5s and r2 at 13s. The view doesn't show r1's pod until
    # it has appeared at 20s, bound at 21s, and been observed at 36s.
    ScheduleCase(
        name="AssumeNextPass",
        reason="B's ledger charges its own placements the view doesn't show yet, so a later pass doesn't double-book.",
        confirm=False,
        observe_pods=True,
        node_choice=LEAST,
        clusters={
            "a": _pool(cluster="a", ready=1, max_nodes=1, obtainable=1),
            "b": _pool(cluster="b", ready=1, max_nodes=1, obtainable=1),
        },
        blockers={},
        arrivals=[
            (0, "r1", workload.large(workload.H100), workload.STANDARD),
            (8, "r2", workload.large(workload.H100), workload.STANDARD),
        ],
        ends=[],
        until=100,
        want=Outcome(
            replicas={"r1": (STARTING, "a", ["a/h100/0"]), "r2": (STARTING, "b", ["b/h100/0"])},
            preemptions=0,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # The blocker binds to node 0 at 1s, but the view doesn't show it until
    # 16s. B assigns both replicas at 5s, believing they'll take a node each.
    ScheduleCase(
        name="PredictedMisfit",
        reason="B places against a stale view, so one replica can't bind, and correction takes it back in 15 minutes.",
        confirm=False,
        observe_pods=True,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=2, max_nodes=2, obtainable=2)},
        blockers={"a": [8]},
        arrivals=[
            (0, "r1", workload.large(workload.H100), workload.STANDARD),
            (0, "r2", workload.large(workload.H100), workload.STANDARD),
        ],
        ends=[],
        until=1000,
        want=Outcome(
            replicas={"r1": (SERVING, "a", ["a/h100/1"]), "r2": (WAITING, None, [])},
            preemptions=0,
            corrections=1,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # The same stale view. The cluster admits r1 at 10s, pinning it to the
    # only free node, and refuses r2 at 15s.
    ScheduleCase(
        name="ConfirmedRefusal",
        reason="C's cluster checks its live nodes, so it pins r1 where it fits and refuses r2 rather than strand it.",
        confirm=True,
        observe_pods=True,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=2, max_nodes=2, obtainable=2)},
        blockers={"a": [8]},
        arrivals=[
            (0, "r1", workload.large(workload.H100), workload.STANDARD),
            (0, "r2", workload.large(workload.H100), workload.STANDARD),
        ],
        ends=[],
        until=1000,
        want=Outcome(
            replicas={"r1": (SERVING, "a", ["a/h100/1"]), "r2": (WAITING, None, [])},
            preemptions=0,
            corrections=0,
            withdrawals=0,
            admission_refusals=1,
        ),
    ),
    # A blocker the view doesn't show yet takes half of node 0 at 1s. B
    # predicts d1 on node 0, but it binds to node 1 at 21s. d2, placed once the
    # view is current, binds to node 0 as predicted, filling it. Not observing
    # pods, B believes preempting d2 and d1 frees node 0 for p, and holds it.
    # p binds to node 1, which d1 actually freed, once they've drained. d1,
    # Waiting first, is placed on node 1 by the stale view, but binds to the
    # half of node 0 left free, which the ledger charges it, so d2 waits.
    ScheduleCase(
        name="PredictedPreemption",
        reason="Without observing pods, B believes a victim is where it predicted it, so it preempts one too many.",
        confirm=False,
        observe_pods=False,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=2, max_nodes=2, obtainable=2)},
        blockers={"a": [4]},
        arrivals=[
            (0, "d1", workload.medium(workload.H100, 4), workload.DEV),
            (100, "d2", workload.medium(workload.H100, 4), workload.DEV),
            (1000, "p", workload.large(workload.H100), workload.PRODUCTION),
        ],
        ends=[],
        until=1200,
        want=Outcome(
            replicas={
                "d1": (STARTING, "a", ["a/h100/0"]),
                "d2": (WAITING, None, []),
                "p": (STARTING, "a", ["a/h100/1"]),
            },
            preemptions=2,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # The same fleet, but B believes the view, which shows d1 on node 1.
    # Preempting d1 alone frees node 1. p's pods are pending there while d1
    # drains, and bind at 1066s.
    ScheduleCase(
        name="ObservedPreemption",
        reason="Observing where pods bound, B frees a whole node with one victim and assigns the preemptor to it.",
        confirm=False,
        observe_pods=True,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=2, max_nodes=2, obtainable=2)},
        blockers={"a": [4]},
        arrivals=[
            (0, "d1", workload.medium(workload.H100, 4), workload.DEV),
            (100, "d2", workload.medium(workload.H100, 4), workload.DEV),
            (1000, "p", workload.large(workload.H100), workload.PRODUCTION),
        ],
        ends=[],
        until=1200,
        want=Outcome(
            replicas={
                "d1": (WAITING, None, []),
                "d2": (SERVING, "a", ["a/h100/0"]),
                "p": (STARTING, "a", ["a/h100/1"]),
            },
            preemptions=1,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # As ObservedPreemption, a moment after p preempts d1 at 1005s. p's pod
    # appeared at 1020s, and is pending while d1 drains on node 1.
    ScheduleCase(
        name="AssignedAtPreemption",
        reason="B assigns a preemptor when it preempts, so its pods are pending before its victims are gone.",
        confirm=False,
        observe_pods=True,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=2, max_nodes=2, obtainable=2)},
        blockers={"a": [4]},
        arrivals=[
            (0, "d1", workload.medium(workload.H100, 4), workload.DEV),
            (100, "d2", workload.medium(workload.H100, 4), workload.DEV),
            (1000, "p", workload.large(workload.H100), workload.PRODUCTION),
        ],
        ends=[],
        until=1030,
        want=Outcome(
            replicas={
                "d1": (DRAINING, "a", ["a/h100/1"]),
                "d2": (SERVING, "a", ["a/h100/0"]),
                "p": (ASSIGNED, "a", []),
            },
            preemptions=1,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # r0 half fills node 0 of a packing cluster. Predicting most free first, B
    # would put r1 on node 1, leaving no node for r2. Predicting as the cluster
    # binds, r1 goes beside r0 and r2 takes node 1.
    ScheduleCase(
        name="PredictsClusterPolicy",
        reason="B predicts with the node choice the cluster publishes, so it places both r1 and r2 in one pass.",
        confirm=False,
        observe_pods=True,
        node_choice=MOST,
        clusters={"a": _pool(cluster="a", ready=2, max_nodes=2, obtainable=2)},
        blockers={},
        arrivals=[
            (0, "r0", workload.medium(workload.H100, 4), workload.STANDARD),
            (100, "r1", workload.medium(workload.H100, 4), workload.STANDARD),
            (100, "r2", workload.large(workload.H100), workload.STANDARD),
        ],
        ends=[],
        until=130,
        want=Outcome(
            replicas={
                "r0": (STARTING, "a", ["a/h100/0"]),
                "r1": (STARTING, "a", ["a/h100/0"]),
                "r2": (STARTING, "a", ["a/h100/1"]),
            },
            preemptions=0,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # The cluster packs d1 and d2 on node 0 and d3 on node 1, and C knows it.
    # Preempting d3 frees node 1, so p is pinned there and binds once d3 has
    # drained at 1070s.
    ScheduleCase(
        name="ConfirmedPreemption",
        reason="C's cluster chooses victims against its live nodes, so it frees a whole node with one victim.",
        confirm=True,
        observe_pods=True,
        node_choice=MOST,
        clusters={"a": _pool(cluster="a", ready=2, max_nodes=2, obtainable=2)},
        blockers={},
        arrivals=[
            (0, "d1", workload.medium(workload.H100, 4), workload.DEV),
            (0, "d2", workload.medium(workload.H100, 4), workload.DEV),
            (0, "d3", workload.medium(workload.H100, 4), workload.DEV),
            (1000, "p", workload.large(workload.H100), workload.PRODUCTION),
        ],
        ends=[],
        until=1200,
        want=Outcome(
            replicas={
                "d1": (SERVING, "a", ["a/h100/0"]),
                "d2": (SERVING, "a", ["a/h100/0"]),
                "d3": (WAITING, None, []),
                "p": (STARTING, "a", ["a/h100/1"]),
            },
            preemptions=1,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # d1 serves on the only node. p preempts it at 1005s, then d1's deployment
    # leaves mid-drain, deleting its pods. The view shows the free node at
    # 1025s, and p is assigned in the pass that triggers.
    ScheduleCase(
        name="VictimRemoved",
        reason="A preemption victim removed while draining no longer holds up the replica that preempted it.",
        confirm=False,
        observe_pods=True,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=1, max_nodes=1, obtainable=1)},
        blockers={},
        arrivals=[
            (0, "d1", workload.large(workload.H100), workload.DEV),
            (1000, "p", workload.large(workload.H100), workload.PRODUCTION),
        ],
        ends=[(1010, "d1")],
        until=1100,
        want=Outcome(
            replicas={"p": (STARTING, "a", ["a/h100/0"])},
            preemptions=1,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # The pool has no nodes and the cloud has none to give. The cluster admits
    # r1 against a node the pool could add, at 10s. Its pod appears at 25s,
    # the autoscaler fails to add a node at 36s, and that's observable at 66s.
    ScheduleCase(
        name="WithdrawnAdmission",
        reason="C's cluster withdraws an admission that counted on a node the autoscaler couldn't get.",
        confirm=True,
        observe_pods=True,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=0, max_nodes=2, obtainable=0)},
        blockers={},
        arrivals=[(0, "r1", workload.large(workload.H100), workload.STANDARD)],
        ends=[],
        until=300,
        want=Outcome(
            replicas={"r1": (WAITING, None, [])},
            preemptions=0,
            corrections=0,
            withdrawals=1,
            admission_refusals=0,
        ),
    ),
    # The cloud has one node to give. Both replicas are admitted against
    # growth. The autoscaler gets one node of the two it asks for, so the
    # replica admitted first keeps its admission and the other loses it.
    ScheduleCase(
        name="PartlyWithdrawn",
        reason="When the autoscaler gets some of the nodes it asked for, the earliest admissions keep them.",
        confirm=True,
        observe_pods=True,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=0, max_nodes=2, obtainable=1)},
        blockers={},
        arrivals=[
            (0, "r1", workload.large(workload.H100), workload.STANDARD),
            (0, "r2", workload.large(workload.H100), workload.STANDARD),
        ],
        ends=[],
        until=300,
        want=Outcome(
            replicas={"r1": (ASSIGNED, "a", []), "r2": (WAITING, None, [])},
            preemptions=0,
            corrections=0,
            withdrawals=1,
            admission_refusals=0,
        ),
    ),
    # r1 is assigned against a node the pool could add. The autoscaler fails
    # to add it at 31s, observably at 61s, and backs off until 331s. r2
    # arrives at 100s, while B no longer counts on the pool growing.
    ScheduleCase(
        name="StockoutBlocksGrowth",
        reason="B hears about a failed scale-up, so it stops counting on the pool growing but leaves r1 assigned.",
        confirm=False,
        observe_pods=True,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=0, max_nodes=2, obtainable=0)},
        blockers={},
        arrivals=[
            (0, "r1", workload.large(workload.H100), workload.STANDARD),
            (100, "r2", workload.large(workload.H100), workload.STANDARD),
        ],
        ends=[],
        until=300,
        want=Outcome(
            replicas={"r1": (ASSIGNED, "a", []), "r2": (WAITING, None, [])},
            preemptions=0,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # d2 takes node 0 at 21s and serves at 921s. d1 takes half of node 1 at
    # 621s and serves at 981s, so it's the more recently started. p preempts
    # d1 at 1005s and B holds node 1 for it. d3 arrives at 1010s, while the
    # view still shows node 1 half free, but B won't place it there.
    ScheduleCase(
        name="HoldKeepsFreedNode",
        reason="B gives no other replica a node it holds for a preemptor, so the preemptor binds there once d1 drains.",
        confirm=False,
        observe_pods=True,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=2, max_nodes=2, obtainable=2)},
        blockers={},
        arrivals=[
            (0, "d2", workload.large(workload.H100), workload.DEV),
            (600, "d1", workload.medium(workload.H100, 4), workload.DEV),
            (1000, "p", workload.large(workload.H100), workload.PRODUCTION),
            (1010, "d3", workload.medium(workload.H100, 4), workload.DEV),
        ],
        ends=[],
        until=1200,
        want=Outcome(
            replicas={
                "d2": (SERVING, "a", ["a/h100/0"]),
                "d1": (WAITING, None, []),
                "p": (STARTING, "a", ["a/h100/1"]),
                "d3": (WAITING, None, []),
            },
            preemptions=1,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
    # A blocker takes node 0 at 1s. B predicts d1 on node 0 and d2 on node 1,
    # but both bind to node 1. At 30s the view shows the blocker but neither
    # d, so the ledger charges d1, which doesn't fit node 0, to node 1. To make
    # room for p, crediting d1 back to node 0, where B predicted it, would
    # free nothing p could use.
    ScheduleCase(
        name="CreditWhereCharged",
        reason="B credits a victim's pod back where its ledger charged it, so preempting d1 and d2 frees node 1.",
        confirm=False,
        observe_pods=True,
        node_choice=LEAST,
        clusters={"a": _pool(cluster="a", ready=2, max_nodes=2, obtainable=2)},
        blockers={"a": [8]},
        arrivals=[
            (0, "d1", workload.medium(workload.H100, 4), workload.DEV),
            (0, "d2", workload.medium(workload.H100, 4), workload.DEV),
            (25, "p", workload.large(workload.H100), workload.PRODUCTION),
        ],
        ends=[],
        until=200,
        want=Outcome(
            replicas={
                "d1": (WAITING, None, []),
                "d2": (WAITING, None, []),
                "p": (STARTING, "a", ["a/h100/1"]),
            },
            preemptions=2,
            corrections=0,
            withdrawals=0,
            admission_refusals=0,
        ),
    ),
]


@pytest.mark.parametrize("case", SCHEDULE_CASES, ids=lambda case: case.name)
def test_schedule(case: ScheduleCase) -> None:
    """A fleet scheduler places replicas on a small fleet."""
    sim = engine.Sim()
    f = fleet.Fleet(sim, fleet.Config())
    for name, pool in case.clusters.items():
        # B's and C's clusters bind pending pods by priority, as in a run.
        c = f.add_cluster(name, [pool], kube.Config(node_choice=case.node_choice, pod_priority=True))
        blockers = [
            kube.Pod(id=-i - 1, replica=-1, pool=pool.name, gpus=g) for i, g in enumerate(case.blockers.get(name, []))
        ]
        c.add(blockers)
    f.scheduler = central.Central(sim, f, central.Config(confirm=case.confirm, observe_pods=case.observe_pods))
    deployments = {}
    for t, name, shape, priority in case.arrivals:
        deployments[name] = fleet.Deployment(name=name, priority=priority, shape=shape)
        sim.at(t, functools.partial(f.add_deployment, deployments[name], 1))
    for t, name in case.ends:
        sim.at(t, functools.partial(f.end_deployment, deployments[name]))
    sim.run(until=case.until)

    replicas = {}
    for name, d in deployments.items():
        for r in d.replicas:
            nodes = sorted(p.node.name for p in r.pods if p.node is not None)
            replicas[name] = (r.state, r.cluster.name if r.cluster is not None else None, nodes)
    got = Outcome(
        replicas=replicas,
        preemptions=f.counters["preemptions"],
        corrections=f.counters["corrections"],
        withdrawals=f.counters["withdrawals"],
        admission_refusals=f.counters["admission_refusals"],
    )
    assert got == case.want, case.reason
