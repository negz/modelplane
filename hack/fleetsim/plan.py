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

"""A fleet scheduler's plan: its ledger, its prediction of fit, and its choice of victims.

Everything here is a function of a Snapshot, which is all a scheduler reads
when it plans: each cluster's published view and node choice, every replica,
and the nodes held for preemptors. Variant B plans each pass from one, and
every reconcile of variant D plans from one. Variant C judges fit against the
same ledger, then asks a cluster to confirm.

The ledger is each pool's free GPUs per node as its cluster last published
them, less the pods the published view doesn't show yet (an assume cache, as
kube-scheduler keeps), each charged to the node the scheduler believes it's on.
Fit is predicted by the node choice each cluster publishes, smallest pods
first, as the cluster binds a replica's pods in order.
"""

import collections
import collections.abc
import dataclasses
import math

from hack.fleetsim import fit, fleet, kube, workload

# The states of a replica that holds, or is waiting to bind, a place on a cluster.
PLACED = (fleet.State.ASSIGNED, fleet.State.STARTING, fleet.State.SERVING)


@dataclasses.dataclass(frozen=True)
class Pod:
    """A replica's pod, as a scheduler knows it."""

    id: int
    pool: str
    gpus: int
    # The node the scheduler believes the pod is on when the view doesn't
    # show it: where it predicted the pod would bind, or pinned it. None if
    # it has no belief.
    node: str | None


@dataclasses.dataclass(frozen=True)
class Target:
    """Where a replica goes: a cluster, each engine's pool, and each engine's pods' nodes.

    Nodes are listed as Shape.engine_pods lists the pods. A node is None where
    it's one the pool could still add.
    """

    cluster: str
    pools: tuple[str, ...]
    nodes: tuple[tuple[str | None, ...], ...]


@dataclasses.dataclass(frozen=True)
class Replica:
    """A replica, as a scheduler knows it."""

    id: int
    deployment: str
    priority: int
    shape: workload.Shape
    wanted_at: float
    state: fleet.State
    cluster: str | None
    assigned_at: float | None
    serving_since: float | None
    pods: tuple[Pod, ...]
    # Variant D: where a Waiting replica has claimed a place, if it has.
    claim: Target | None = None


@dataclasses.dataclass(frozen=True)
class Hold:
    """The nodes a preempting replica holds, freed by its victims.

    The preemptor is placed on the held nodes when it preempts, so its pods
    are pending there while its victims drain. A scheduler gives the held
    nodes to no other replica until the victims' pods are gone and the view
    no longer shows them.
    """

    preemptor: int
    target: Target
    victims: tuple[int, ...]
    # The victims' pods when they were preempted.
    victim_pods: frozenset[int]


@dataclasses.dataclass(frozen=True)
class Cluster:
    """A cluster, as a scheduler knows it."""

    name: str
    node_choice: fit.NodeChoice
    # Its pools, as it last published them.
    pools: tuple[kube.PoolView, ...]
    # Pools not to count on growing: their autoscaler is backing off from a
    # failed scale-up.
    blocked: frozenset[str]


@dataclasses.dataclass(frozen=True)
class Snapshot:
    """Everything a scheduler reads when it plans."""

    clusters: tuple[Cluster, ...]
    replicas: tuple[Replica, ...]
    holds: tuple[Hold, ...]


def replica(
    r: fleet.Replica, node: collections.abc.Callable[[kube.Pod], str | None], claim: Target | None = None
) -> Replica:
    """A replica as a scheduler knows it, believing node(pod) of each pod the view doesn't show."""
    return Replica(
        id=r.id,
        deployment=r.deployment.name,
        priority=r.deployment.priority,
        shape=r.deployment.shape,
        wanted_at=r.wanted_at,
        state=r.state,
        cluster=r.cluster.name if r.cluster is not None else None,
        assigned_at=r.assigned_at,
        serving_since=r.serving_since,
        pods=tuple(Pod(id=p.id, pool=p.pool, gpus=p.gpus, node=node(p)) for p in r.pods),
        claim=claim,
    )


@dataclasses.dataclass
class Slots:
    """A pool in the ledger: each node's free GPUs, and its name.

    The pool's ready nodes come first, then an empty node, named None, for each
    node the pool could still add.
    """

    names: list[str | None]
    free: list[int]

    def index(self, name: str | None) -> int | None:
        """The position of the ready node with this name, if the pool has it."""
        if name is None or name not in self.names:
            return None
        return self.names.index(name)


@dataclasses.dataclass
class Ledger:
    """What a scheduler believes is free, and where it believes it counted each pod."""

    # Each cluster's pools, by cluster name then pool name.
    pools: dict[str, dict[str, Slots]]
    # Each placed pod the ledger counts, by id: its pool and node index. For a
    # pod the view shows, it's where the scheduler believes the view shows
    # it. For one it doesn't, it's where the ledger charged it.
    located: dict[int, tuple[str, int]]
    # Each cluster's held nodes: (pool, node index).
    held: dict[str, set[tuple[str, int]]]
    # The holds in force, by preemptor id.
    holds: dict[int, Hold]


# A replica's placement on a cluster: each engine's pool and the node index of
# each of its pods.
Placement = list[fit.EnginePlacement]


def ledger(snapshot: Snapshot, *, observe: bool) -> Ledger:
    """Each pool's free GPUs as published, less placed pods the view doesn't show yet, and held nodes.

    With observe, the scheduler believes a pod is where the view shows it,
    rather than the node the snapshot says it believes. Each pod the view
    doesn't show is charged to the node the scheduler believes it's on, if
    that node has room for it, or else to the node the cluster's node choice
    would bind it to. A pod that fits nowhere isn't charged. A preemptor's
    pods on its held nodes aren't charged, since the hold stands for them.
    """
    out = Ledger(pools={}, located={}, held={}, holds={})
    shown: dict[int, str] = {}
    choice: dict[str, fit.NodeChoice] = {}
    for c in snapshot.clusters:
        choice[c.name] = c.node_choice
        out.pools[c.name] = {}
        out.held[c.name] = set()
        for pool in c.pools:
            names: list[str | None] = [name for name, _ in pool.free]
            free = [f for _, f in pool.free]
            if pool.name not in c.blocked:
                growth = max(pool.max_nodes - pool.observed_nodes, 0)
                names += [None] * growth
                free += [pool.gpus_per_node] * growth
            out.pools[c.name][pool.name] = Slots(names=names, free=free)
            shown |= pool.held

    out.holds = _in_force(snapshot, shown)
    for hold in out.holds.values():
        for pool, held in zip(hold.target.pools, hold.target.nodes, strict=True):
            slots = out.pools[hold.target.cluster][pool]
            out.held[hold.target.cluster] |= {(pool, i) for i in map(slots.index, held) if i is not None}

    placed = [(r, r.cluster) for r in snapshot.replicas if r.cluster is not None]
    for r, c in sorted(placed, key=lambda rc: (rc[0].assigned_at or 0, rc[0].id)):
        for pod in sorted(r.pods, key=lambda p: p.gpus):
            slots = out.pools[c][pod.pool]
            i = slots.index(shown[pod.id] if observe and pod.id in shown else pod.node)
            if pod.id in shown and i is not None:
                out.located[pod.id] = (pod.pool, i)
            if pod.id in shown or (r.id in out.holds and (pod.pool, i) in out.held[c]):
                continue
            if i is None or slots.free[i] < pod.gpus:
                i = fit.choose(slots.free, pod.gpus, choice[c])
            if i is not None:
                slots.free[i] -= pod.gpus
                out.located[pod.id] = (pod.pool, i)

    for hold in out.holds.values():
        apply(hold, out)
    return out


def _in_force(snapshot: Snapshot, shown: dict[int, str]) -> dict[int, Hold]:
    """The holds in force: their preemptor is placed, and some victim's pod still exists or still shows in the view."""
    states = {r.id: r.state for r in snapshot.replicas}
    pods = {p.id for r in snapshot.replicas for p in r.pods}
    out = {}
    for hold in snapshot.holds:
        if states.get(hold.preemptor, fleet.State.WAITING) == fleet.State.WAITING:
            continue
        if any(p in pods or p in shown for p in hold.victim_pods):
            out[hold.preemptor] = hold
    return out


def apply(hold: Hold, ledger: Ledger) -> None:
    """Take a hold's nodes from the ledger: a held node has no free GPUs for anyone else."""
    for pool, names in zip(hold.target.pools, hold.target.nodes, strict=True):
        slots = ledger.pools[hold.target.cluster][pool]
        for i in map(slots.index, names):
            if i is not None:
                slots.free[i] = 0
                ledger.held[hold.target.cluster].add((pool, i))


def _kinds(c: Cluster) -> dict[str, str]:
    """The GPU kind of each of a cluster's pools."""
    return {p.name: p.gpu_kind for p in c.pools}


def fits(
    clusters: tuple[Cluster, ...],
    ledger: Ledger,
    shape: workload.Shape,
    load: collections.abc.Callable[[str], int],
) -> list[tuple[Cluster, Placement, dict[str, list[int]]]]:
    """The clusters the ledger predicts a replica of shape fits on, best first.

    Best is the cluster hosting the fewest of the replica's deployment's
    replicas, as load says, then the first by name. For each it returns the
    predicted placement and the pools' free GPUs once it's placed. Each pod is
    predicted on the node each cluster's node choice would bind it to,
    smallest pods first.
    """
    out = []
    for c in clusters:
        kinds = _kinds(c)
        pools = {name: s.free for name, s in ledger.pools[c.name].items() if kinds[name] == shape.gpu_kind}
        result = fit.place_replica(pools, shape.engine_pods(), c.node_choice, largest_first=False)
        if result is not None:
            out.append((c, *result))
    return sorted(out, key=lambda f: (load(f[0].name), f[0].name))


def candidates(replicas: collections.abc.Iterable[Replica], priority: int, kind: str) -> dict[str, list[Replica]]:
    """Replicas a replica of priority and GPU kind may preempt, by cluster: lower priority, on its kind, placed."""
    out: dict[str, list[Replica]] = {}
    for r in replicas:
        if r.cluster is None or r.state not in PLACED or r.shape.gpu_kind != kind:
            continue
        if r.priority < priority:
            out.setdefault(r.cluster, []).append(r)
    return out


def victim_options(
    clusters: tuple[Cluster, ...],
    ledger: Ledger,
    shape: workload.Shape,
    everyone: dict[str, list[Replica]],
) -> list[tuple[Cluster, Placement, list[Replica]]]:
    """For each cluster where preempting candidates makes a replica of shape fit the ledger: where, and whom.

    everyone is each cluster's candidates. Each victim's GPUs are credited back
    to where the ledger counts its pods, except on held nodes. Clusters come
    best first: lowest priority victims, then fewest.
    """
    options = []
    for c in clusters:
        candidates = everyone.get(c.name, [])
        if not candidates:
            continue
        kinds = _kinds(c)
        size = {p.name: p.gpus_per_node for p in c.pools}
        slots = {name: s for name, s in ledger.pools[c.name].items() if kinds[name] == shape.gpu_kind}

        def place(
            victims: list[Replica],
            c: Cluster = c,
            slots: dict[str, Slots] = slots,
            size: dict[str, int] = size,
        ) -> Placement | None:
            pools = {name: list(s.free) for name, s in slots.items()}
            for victim in victims:
                for pod in victim.pods:
                    where = ledger.located.get(pod.id)
                    if where is None or where in ledger.held[c.name]:
                        continue
                    pool, i = where
                    # Without observe_pods, B may believe a pod the view
                    # shows is on a node it isn't on. B knows each node's
                    # size, so it never believes a node has more free.
                    pools[pool][i] = min(pools[pool][i] + pod.gpus, size[pool])
            result = fit.place_replica(pools, shape.engine_pods(), c.node_choice, largest_first=False)
            return None if result is None else result[0]

        victims = choose_victims(candidates, lambda v, place=place: place(v) is not None)
        if not victims:
            continue
        placement = place(victims)
        if placement is not None:
            options.append((c, placement, victims))
    return sorted(options, key=lambda o: (max(v.priority for v in o[2]), len(o[2]), o[0].name))


def choose_victims(
    candidates: list[Replica], fits: collections.abc.Callable[[list[Replica]], bool]
) -> list[Replica] | None:
    """The victims that make a replica fit, or None if even all of them don't.

    Takes candidates lowest priority first, then most recently started, until
    the replica fits. Then spares each, most valuable first, if the rest still
    make it fit. Returns no victims if the replica fits without any.
    """

    def order(r: Replica) -> tuple[int, float, int]:
        # A replica that isn't serving has lost the least by stopping.
        started = r.serving_since if r.serving_since is not None else math.inf
        return (r.priority, -started, -r.id)

    chosen: list[Replica] = []
    for candidate in [None, *sorted(candidates, key=order)]:
        if candidate is not None:
            chosen.append(candidate)
        if fits(chosen):
            break
    else:
        return None
    for victim in reversed(list(chosen)):
        rest = [v for v in chosen if v is not victim]
        if fits(rest):
            chosen = rest
    return chosen


def target(c: Cluster, ledger: Ledger, placement: Placement) -> Target:
    """Where a placement on a cluster puts a replica, naming each node."""
    slots = ledger.pools[c.name]
    return Target(
        cluster=c.name,
        pools=tuple(pool for pool, _ in placement),
        nodes=tuple(tuple(slots[pool].names[i] for i in idx) for pool, idx in placement),
    )


@dataclasses.dataclass(frozen=True)
class Plan:
    """What a pass over the Waiting replicas decides."""

    # The Waiting replicas the pass took from its queue.
    planned: int
    # Where each Waiting replica the plan places goes, by id, in the order it
    # placed them.
    placed: dict[int, Target]
    # The hold each replica the plan places by preempting takes, by its id.
    preempting: dict[int, Hold]
    # The snapshot's holds that are in force, by preemptor id.
    holds: dict[int, Hold]
    # Variant D: the claims the plan keeps, and those that lose to a
    # higher-ordered claim.
    kept: frozenset[int]
    lost: frozenset[int]


def plan(snapshot: Snapshot, *, priority: bool, observe: bool) -> Plan:
    """Try to place each Waiting replica once, best first, against the snapshot's ledger.

    Replicas come in priority order, then oldest first, or with priority off
    oldest first. Claimed replicas are charged first, in that order, each on
    the nodes it claimed. A claim that no longer fits there loses, and its
    replica is planned like any other. Each other replica takes the best
    cluster it fits, or with priority, preempts strictly lower priority
    replicas to fit.
    Once a replica of a shape and priority fits nowhere and can't preempt,
    the rest of that shape and priority are skipped: nothing the pass does
    gives them more room.
    """
    led = ledger(snapshot, observe=observe)
    waiting = [r for r in snapshot.replicas if r.state == fleet.State.WAITING]
    if priority:
        queue = sorted(waiting, key=lambda r: (-r.priority, r.wanted_at, r.id))
    else:
        queue = sorted(waiting, key=lambda r: (r.wanted_at, r.id))
    # Where each placed replica is, as the pass goes: its own placements
    # join, and its victims leave.
    placed_on = {r.id: r.cluster for r in snapshot.replicas if r.state in PLACED}
    by_deployment: dict[str, list[int]] = collections.defaultdict(list)
    for r in snapshot.replicas:
        by_deployment[r.deployment].append(r.id)

    def load(deployment: str, c: str) -> int:
        return sum(1 for i in by_deployment[deployment] if placed_on.get(i) == c)

    kept = {r.id for r in queue if r.claim is not None and _charge(led, r.claim, r.shape)}
    lost = {r.id for r in queue if r.claim is not None and r.id not in kept}

    placed: dict[int, Target] = {}
    preempting: dict[int, Hold] = {}
    hopeless: set[tuple[workload.Shape, int]] = set()
    for r in queue:
        key = (r.shape, r.priority)
        if r.id in kept or key in hopeless:
            continue
        found = fits(snapshot.clusters, led, r.shape, lambda c, r=r: load(r.deployment, c))
        if found:
            c, placement, trial = found[0]
            placed[r.id] = target(c, led, placement)
            for pool, free in trial.items():
                led.pools[c.name][pool].free = free
            placed_on[r.id] = c.name
            continue
        if not priority:
            hopeless.add(key)
            continue
        everyone = candidates((v for v in snapshot.replicas if v.id in placed_on), r.priority, r.shape.gpu_kind)
        options = victim_options(snapshot.clusters, led, r.shape, everyone)
        if not options:
            hopeless.add(key)
            continue
        c, placement, victims = options[0]
        hold = Hold(
            preemptor=r.id,
            target=target(c, led, placement),
            victims=tuple(v.id for v in victims),
            victim_pods=frozenset(p.id for v in victims for p in v.pods),
        )
        apply(hold, led)
        placed[r.id] = hold.target
        preempting[r.id] = hold
        for v in victims:
            del placed_on[v.id]
        placed_on[r.id] = c.name

    return Plan(
        planned=len(queue),
        placed=placed,
        preempting=preempting,
        holds=led.holds,
        kept=frozenset(kept),
        lost=frozenset(lost),
    )


def _charge(ledger: Ledger, claim: Target, shape: workload.Shape) -> bool:
    """Charge a claim to the nodes it names, if they all have room for its pods.

    A node named None is any node the pool could still add.
    """
    pools = ledger.pools[claim.cluster]
    trial = {name: list(pools[name].free) for name in claim.pools}
    for pool, names, gpus in zip(claim.pools, claim.nodes, shape.engine_pods(), strict=True):
        slots, free = pools[pool], trial[pool]
        for name, g in zip(names, gpus, strict=True):
            if name is None:
                i = next((j for j, n in enumerate(slots.names) if n is None and free[j] >= g), None)
            else:
                i = slots.index(name)
            if i is None or free[i] < g:
                return False
            free[i] -= g
    for name, free in trial.items():
        pools[name].free = free
    return True
