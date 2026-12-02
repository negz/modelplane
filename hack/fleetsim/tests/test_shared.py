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

"""Tests for variant D, a shared plan computed by every deployment."""

import dataclasses
import functools

import pytest

from hack.fleetsim import engine, fleet, kube, shared, workload

ORDER = shared.Mode.ORDER
CLAIM = shared.Mode.CLAIM

PLAN = shared.StepAside.PLAN
HOLDS = shared.StepAside.HOLDS

WAITING = fleet.State.WAITING
ASSIGNED = fleet.State.ASSIGNED
STARTING = fleet.State.STARTING
SERVING = fleet.State.SERVING

LARGE = workload.large(workload.H100)
# Six one-GPU pods, so two don't fit one node, and the cluster binds both
# replicas' pods partly.
SIX = workload.small(workload.H100, 6)
# A replica no fleet here has a pool for, whose reconciles never write.
NOWHERE = workload.small(workload.L4, 1)


def _pool(*, cluster: str, nodes: int) -> kube.Pool:
    """A fixed H100 pool, named h100, of ready empty 8-GPU nodes."""
    ready = [kube.Node(name=f"{cluster}/h100/{i}", slot=i, gpus=8, state=kube.NodeState.READY) for i in range(nodes)]
    return kube.Pool("h100", workload.H100, 8, nodes, nodes, ready, nodes)


@dataclasses.dataclass
class Outcome:
    """Where each replica is, and what it took to get there."""

    # Each deployment's one replica: state, cluster, and the nodes its bound pods are on.
    replicas: dict[str, tuple[fleet.State, str | None, list[str]]]
    assignments: float
    corrections: float
    claims_written: float
    claims_released: float
    step_asides: float
    preemptions_disagreed: float


@dataclasses.dataclass
class Case:
    """A test case for every deployment planning a small fleet."""

    name: str
    reason: str
    mode: shared.Mode
    step_aside: shared.StepAside
    workers: int
    reconcile_duration: float
    claim_settle: float
    clusters: dict[str, kube.Pool]
    # Pods the fleet doesn't know about: (time, cluster, GPUs). Each appears on
    # its cluster at its time.
    blockers: list[tuple[float, str, int]]
    # When to delete each blocker: (time, index in blockers).
    unblocks: list[tuple[float, int]]
    # When each deployment arrives: (time, name, shape, priority, replicas).
    arrivals: list[tuple[float, str, workload.Shape, int, int]]
    # When deployments' desired replicas change: (time, name, replicas).
    scales: list[tuple[float, str, int]]
    until: float
    want: Outcome


CASES = [
    # f1 and f2 hold both workers from 0s to 3s, writing nothing. d1 and d2
    # wait in the queue, and start at 3s with one snapshot. Planning only
    # themselves against it, both would take a, the first cluster by name.
    Case(
        name="SameSnapshotAgrees",
        reason="Reconciles that read one snapshot compute one plan, so their writes don't overcommit a node.",
        mode=ORDER,
        step_aside=PLAN,
        workers=2,
        reconcile_duration=3,
        claim_settle=10,
        clusters={"a": _pool(cluster="a", nodes=1), "b": _pool(cluster="b", nodes=1)},
        blockers=[],
        unblocks=[],
        arrivals=[
            (0, "f1", NOWHERE, workload.STANDARD, 1),
            (0, "f2", NOWHERE, workload.STANDARD, 1),
            (1, "d1", LARGE, workload.STANDARD, 1),
            (2, "d2", LARGE, workload.STANDARD, 1),
        ],
        scales=[],
        until=100,
        want=Outcome(
            replicas={
                "f1": (WAITING, None, []),
                "f2": (WAITING, None, []),
                "d1": (STARTING, "a", ["a/h100/0"]),
                "d2": (STARTING, "b", ["b/h100/0"]),
            },
            assignments=2,
            corrections=0,
            claims_written=0,
            claims_released=0,
            step_asides=0,
            preemptions_disagreed=0,
        ),
    ),
    # a's blocker binds at 1s and shows at 16s. It's deleted at 50s, which
    # shows at 65s. d1 reconciles from 60s to 70s, seeing a full, so its plan
    # puts it on b. d2 reconciles from 66s to 76s, seeing a free, so its plan
    # puts d1, the older, on a and d2 on b. d1's six pods bind to b from 86s,
    # then two of d2's.
    Case(
        name="DifferentSnapshotsConflict",
        reason="Reconciles that read different snapshots plan differently, so both assign to b and d2 is stranded.",
        mode=ORDER,
        step_aside=PLAN,
        workers=100,
        reconcile_duration=10,
        claim_settle=10,
        clusters={"a": _pool(cluster="a", nodes=1), "b": _pool(cluster="b", nodes=1)},
        blockers=[(0, "a", 8)],
        unblocks=[(50, 0)],
        arrivals=[(60, "d1", SIX, workload.STANDARD, 1), (66, "d2", SIX, workload.STANDARD, 1)],
        scales=[],
        until=200,
        want=Outcome(
            replicas={
                "d1": (STARTING, "b", ["b/h100/0"] * 6),
                "d2": (ASSIGNED, "b", ["b/h100/0"] * 2),
            },
            assignments=2,
            corrections=0,
            claims_written=0,
            claims_released=0,
            step_asides=0,
            preemptions_disagreed=0,
        ),
    ),
    # As DifferentSnapshotsConflict, but each plan's placements are claims.
    # d1 claims b at 70s, and d2 at 76s. d2's reconcile from 76s sees both
    # claims, and d1's is the higher-ordered, so it releases its claim and
    # claims a, which it assigns once that claim has settled.
    Case(
        name="DifferentSnapshotsClaimsRelease",
        reason="Claims from different snapshots conflict on b, and the lower-ordered is released before it has pods.",
        mode=CLAIM,
        step_aside=PLAN,
        workers=100,
        reconcile_duration=10,
        claim_settle=10,
        clusters={"a": _pool(cluster="a", nodes=1), "b": _pool(cluster="b", nodes=1)},
        blockers=[(0, "a", 8)],
        unblocks=[(50, 0)],
        arrivals=[(60, "d1", SIX, workload.STANDARD, 1), (66, "d2", SIX, workload.STANDARD, 1)],
        scales=[],
        until=200,
        want=Outcome(
            replicas={
                "d1": (STARTING, "b", ["b/h100/0"] * 6),
                "d2": (STARTING, "a", ["a/h100/0"] * 6),
            },
            assignments=2,
            corrections=0,
            claims_written=3,
            claims_released=1,
            step_asides=0,
            preemptions_disagreed=0,
        ),
    ),
    # d1 claims at 3s. Its reconcile from 3s keeps the claim, but it hasn't
    # settled, so it asks to reconcile again at 13s.
    Case(
        name="ClaimNotSettled",
        reason="A reconcile that starts before a claim has settled leaves it unassigned.",
        mode=CLAIM,
        step_aside=PLAN,
        workers=100,
        reconcile_duration=3,
        claim_settle=10,
        clusters={"a": _pool(cluster="a", nodes=1)},
        blockers=[],
        unblocks=[],
        arrivals=[(0, "d1", LARGE, workload.STANDARD, 1)],
        scales=[],
        until=15,
        want=Outcome(
            replicas={"d1": (WAITING, None, [])},
            assignments=0,
            corrections=0,
            claims_written=1,
            claims_released=0,
            step_asides=0,
            preemptions_disagreed=0,
        ),
    ),
    # As ClaimNotSettled. The reconcile from 13s assigns d1 at 16s, its pod
    # appears at 31s and binds at 32s.
    Case(
        name="ClaimSettles",
        reason="A reconcile that starts once a claim has settled, and whose plan keeps it, assigns the replica.",
        mode=CLAIM,
        step_aside=PLAN,
        workers=100,
        reconcile_duration=3,
        claim_settle=10,
        clusters={"a": _pool(cluster="a", nodes=1)},
        blockers=[],
        unblocks=[],
        arrivals=[(0, "d1", LARGE, workload.STANDARD, 1)],
        scales=[],
        until=40,
        want=Outcome(
            replicas={"d1": (STARTING, "a", ["a/h100/0"])},
            assignments=1,
            corrections=0,
            claims_written=1,
            claims_released=0,
            step_asides=0,
            preemptions_disagreed=0,
        ),
    ),
    # a is full from 16s, so d1 claims b at 23s, to settle at 53s. A blocker
    # takes b at 21s, which shows at 36s, so the reconcile from 36s releases
    # the claim. a frees at 40s, which shows at 55s, and d1 claims it.
    Case(
        name="ClaimNoLongerPlaced",
        reason="A claim the plan no longer places is released, not assigned, and the replica claims where it fits.",
        mode=CLAIM,
        step_aside=PLAN,
        workers=100,
        reconcile_duration=3,
        claim_settle=30,
        clusters={"a": _pool(cluster="a", nodes=1), "b": _pool(cluster="b", nodes=1)},
        blockers=[(0, "a", 8), (20, "b", 8)],
        unblocks=[(40, 0)],
        arrivals=[(20, "d1", LARGE, workload.STANDARD, 1)],
        scales=[],
        until=200,
        want=Outcome(
            replicas={"d1": (STARTING, "a", ["a/h100/0"])},
            assignments=1,
            corrections=0,
            claims_written=2,
            claims_released=1,
            step_asides=0,
            preemptions_disagreed=0,
        ),
    ),
    # d2 takes node 0 and serves at 918s. d1 takes half of node 1 at 618s and
    # serves at 978s, so it's the more recently started. p is wanted at
    # 1000s, and the reconciles from then share a snapshot whose plan has p
    # preempt d1. They end at 1003s in the order their deployments arrived,
    # so p's deployment assigns it, holding node 1, before d1's drains d1. d3
    # arrives at 1010s, while the view still shows node 1 half free.
    Case(
        name="VictimStepsAside",
        reason="A victim's own deployment drains it, and no plan gives the node it held to another replica.",
        mode=ORDER,
        step_aside=PLAN,
        workers=100,
        reconcile_duration=3,
        claim_settle=10,
        clusters={"a": _pool(cluster="a", nodes=2)},
        blockers=[],
        unblocks=[],
        arrivals=[
            (0, "d2", LARGE, workload.DEV, 1),
            (0, "p", LARGE, workload.PRODUCTION, 0),
            (600, "d1", workload.medium(workload.H100, 4), workload.DEV, 1),
            (1010, "d3", workload.medium(workload.H100, 4), workload.DEV, 1),
        ],
        scales=[(1000, "p", 1)],
        until=1200,
        want=Outcome(
            replicas={
                "d2": (SERVING, "a", ["a/h100/0"]),
                "p": (STARTING, "a", ["a/h100/1"]),
                "d1": (WAITING, None, []),
                "d3": (WAITING, None, []),
            },
            assignments=3,
            corrections=0,
            claims_written=0,
            claims_released=0,
            step_asides=1,
            preemptions_disagreed=0,
        ),
    ),
    # As VictimStepsAside, but d1's deployment arrived before p's, so of the
    # reconciles that end at 1003s, d1's drains d1 before p's records its
    # hold. d2's reconcile starts between them, with p still waiting, and
    # d1 draining and held by no one, so its plan has p preempt d2. d2 waits
    # again at 1066s, ahead of d3, and takes node 0 once its pod has gone.
    Case(
        name="PlansDisagree",
        reason="A victim that steps aside before its preemptor holds its node leads a later plan to preempt another.",
        mode=ORDER,
        step_aside=PLAN,
        workers=100,
        reconcile_duration=3,
        claim_settle=10,
        clusters={"a": _pool(cluster="a", nodes=2)},
        blockers=[],
        unblocks=[],
        arrivals=[
            (0, "d2", LARGE, workload.DEV, 1),
            (600, "d1", workload.medium(workload.H100, 4), workload.DEV, 1),
            (1000, "p", LARGE, workload.PRODUCTION, 1),
            (1010, "d3", workload.medium(workload.H100, 4), workload.DEV, 1),
        ],
        scales=[],
        until=1200,
        want=Outcome(
            replicas={
                "d2": (STARTING, "a", ["a/h100/0"]),
                "d1": (WAITING, None, []),
                "p": (STARTING, "a", ["a/h100/1"]),
                "d3": (WAITING, None, []),
            },
            assignments=4,
            corrections=0,
            claims_written=0,
            claims_released=0,
            step_asides=2,
            preemptions_disagreed=1,
        ),
    ),
    # As PlansDisagree, but d1's deployment drains d1 only for a recorded
    # hold. Its reconcile from 1000s chooses d1 as p's victim, but writes
    # nothing. p's records the hold at 1003s, and d1's reconcile from 1003s
    # finds it, and drains d1 at 1006s. No plan between saw d1 draining
    # without a hold, so d2 keeps node 0.
    Case(
        name="StepAsideOnlyForHolds",
        reason="A victim that steps aside only once its preemptor's hold names it leaves no plan to preempt another.",
        mode=ORDER,
        step_aside=HOLDS,
        workers=100,
        reconcile_duration=3,
        claim_settle=10,
        clusters={"a": _pool(cluster="a", nodes=2)},
        blockers=[],
        unblocks=[],
        arrivals=[
            (0, "d2", LARGE, workload.DEV, 1),
            (600, "d1", workload.medium(workload.H100, 4), workload.DEV, 1),
            (1000, "p", LARGE, workload.PRODUCTION, 1),
            (1010, "d3", workload.medium(workload.H100, 4), workload.DEV, 1),
        ],
        scales=[],
        until=1200,
        want=Outcome(
            replicas={
                "d2": (SERVING, "a", ["a/h100/0"]),
                "d1": (WAITING, None, []),
                "p": (STARTING, "a", ["a/h100/1"]),
                "d3": (WAITING, None, []),
            },
            assignments=3,
            corrections=0,
            claims_written=0,
            claims_released=0,
            step_asides=1,
            preemptions_disagreed=0,
        ),
    ),
    # As VictimStepsAside, but with one worker, and p's deployment arriving
    # before d1's with no replicas. When p is wanted at 1000s, d2 then p then
    # d1 reconcile, one after another. p's plan preempts d1, and p's
    # deployment records the hold at 1006s. d1's plan, from 1006s, finds p
    # already placed, so chooses no victims, but the hold names d1.
    Case(
        name="VictimStepsAsideForHold",
        reason="A victim's deployment drains it when a preemptor's recorded hold names it, though its own plan didn't.",
        mode=ORDER,
        step_aside=PLAN,
        workers=1,
        reconcile_duration=3,
        claim_settle=10,
        clusters={"a": _pool(cluster="a", nodes=2)},
        blockers=[],
        unblocks=[],
        arrivals=[
            (0, "d2", LARGE, workload.DEV, 1),
            (0, "p", LARGE, workload.PRODUCTION, 0),
            (600, "d1", workload.medium(workload.H100, 4), workload.DEV, 1),
        ],
        scales=[(1000, "p", 1)],
        until=1200,
        want=Outcome(
            replicas={
                "d2": (SERVING, "a", ["a/h100/0"]),
                "d1": (WAITING, None, []),
                "p": (STARTING, "a", ["a/h100/1"]),
            },
            assignments=3,
            corrections=0,
            claims_written=0,
            claims_released=0,
            step_asides=1,
            preemptions_disagreed=0,
        ),
    ),
]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_shared(case: Case) -> None:
    """Every deployment plans the fleet and writes its own replicas."""
    sim = engine.Sim()
    f = fleet.Fleet(sim, fleet.Config())
    clusters = {}
    for name, pool in case.clusters.items():
        # D's clusters bind pending pods by priority, as in a run.
        clusters[name] = f.add_cluster(name, [pool], kube.Config(pod_priority=True))
    blockers = []
    for i, (t, name, gpus) in enumerate(case.blockers):
        pod = kube.Pod(id=-i - 1, replica=-1, pool="h100", gpus=gpus)
        blockers.append((clusters[name], pod))
        sim.at(t, functools.partial(clusters[name].add, [pod]))
    for t, i in case.unblocks:
        c, pod = blockers[i]
        sim.at(t, functools.partial(c.delete, [pod]))
    config = shared.Config(
        mode=case.mode,
        step_aside=case.step_aside,
        workers=case.workers,
        reconcile_duration=case.reconcile_duration,
        claim_settle=case.claim_settle,
    )
    f.scheduler = shared.Shared(sim, f, config)
    deployments = {}
    for t, name, shape, priority, replicas in case.arrivals:
        deployments[name] = fleet.Deployment(name=name, priority=priority, shape=shape)
        sim.at(t, functools.partial(f.add_deployment, deployments[name], replicas))
    for t, name, replicas in case.scales:
        sim.at(t, functools.partial(f.set_desired, deployments[name], replicas))
    sim.run(until=case.until)

    replicas = {}
    for name, d in deployments.items():
        for r in d.replicas:
            nodes = sorted(p.node.name for p in r.pods if p.node is not None)
            replicas[name] = (r.state, r.cluster.name if r.cluster is not None else None, nodes)
    got = Outcome(
        replicas=replicas,
        assignments=f.counters["assignments"],
        corrections=f.counters["corrections"],
        claims_written=f.counters["claims_written"],
        claims_released=f.counters["claims_released"],
        step_asides=f.counters["step_asides"],
        preemptions_disagreed=f.counters["preemptions_disagreed"],
    )
    assert got == case.want, case.reason


@dataclasses.dataclass
class WorkCase:
    """A test case for counting plan work."""

    name: str
    reason: str
    # When each deployment of one replica arrives: (time, name).
    arrivals: list[tuple[float, str]]
    reconciles: float
    plan_work: float


WORK_CASES = [
    # d1, d2 and d3 arrive at 0s, each reconciling from a snapshot holding the
    # replicas wanted so far: one, two and three. d1 and d2 changed while they
    # ran, so reconcile again at 3s, from d3's snapshot, which nothing has
    # changed since. Each of those reconciles plans three replicas.
    WorkCase(
        name="MemoizedPlansCount",
        reason="Every reconcile counts the replicas its plan took, though reconciles of one snapshot share its plan.",
        arrivals=[(0, "d1"), (0, "d2"), (0, "d3")],
        reconciles=5,
        plan_work=1 + 2 + 3 + 3 + 3,
    ),
]


@pytest.mark.parametrize("case", WORK_CASES, ids=lambda case: case.name)
def test_plan_work(case: WorkCase) -> None:
    """Plan work is the replicas every reconcile planned."""
    sim = engine.Sim()
    f = fleet.Fleet(sim, fleet.Config())
    f.add_cluster("a", [_pool(cluster="a", nodes=1)], kube.Config(pod_priority=True))
    f.scheduler = shared.Shared(sim, f, shared.Config())
    for t, name in case.arrivals:
        d = fleet.Deployment(name=name, priority=workload.STANDARD, shape=NOWHERE)
        sim.at(t, functools.partial(f.add_deployment, d, 1))
    sim.run(until=100)

    got = (f.counters["reconciles"], f.counters["plan_work"])
    assert got == (case.reconciles, case.plan_work), case.reason
