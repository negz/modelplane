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

"""Variants B and C: one fleet scheduler that places Waiting replicas one at a time.

Both keep one queue of Waiting replicas, in priority order then oldest first,
and run a pass over it whenever something happens that could let a replica
fit. Both judge fit against a ledger: each pool's free GPUs per node as its
cluster last published them, less the pods of the scheduler's own placements
that the published view doesn't show yet (an assume cache, as kube-scheduler
keeps), each charged to the node the scheduler believes it's on. Both rank the
clusters a replica fits on by how few of its deployment's replicas they host,
then by name.

They differ in how they commit a placement, and so in what they believe.

B (predicted) assigns the replica to the best cluster and pools, and leaves
binding to the cluster's scheduler. It believes each pod is on the node it
predicted, the way Modelplane's scheduler predicts today, but the cluster may
bind it elsewhere. Its preemption credits victims' GPUs back to the nodes it
believes they're on. A replica whose pods don't all bind within the correction
timeout is taken off its cluster to wait again.

C (confirmed) asks the best cluster to admit the replica. The cluster checks
its live nodes and either pins every pod to a node, holding the GPUs, or
refuses, and the scheduler asks the next cluster. Each ask is a round trip. It
believes each pod is on the node the cluster pinned it to, which is true. The
cluster chooses preemption victims against its live nodes. A cluster may admit
against nodes an autoscaled pool could still add, and withdraws the admission
if the autoscaler can't get them.
"""

import collections.abc
import dataclasses
import math

from hack.fleetsim import engine, fit, fleet, kube, workload


@dataclasses.dataclass(frozen=True)
class Config:
    """How a fleet scheduler behaves."""

    # Variant C: confirm each placement with its cluster. Otherwise variant B.
    confirm: bool = False
    # Order the queue by priority, and preempt. Otherwise the queue is oldest first.
    priority: bool = True
    # Variant B: take a replica whose pods haven't all bound within the timeout off its cluster.
    correction: bool = True
    correction_timeout: float = 15 * 60.0
    debounce: float = 5.0
    admission_rtt: float = 5.0


@dataclasses.dataclass
class Nomination:
    """A replica waiting on a cluster for its preemption victims to drain. Variant B only."""

    cluster: kube.Cluster
    pools: list[str]
    victims: list[fleet.Replica]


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


# Each cluster's pools, by cluster name then pool name.
Ledger = dict[str, dict[str, Slots]]

# A replica's placement on a cluster: each engine's pool and the node index of
# each of its pods.
Placement = list[fit.EnginePlacement]


class Central:
    """A fleet scheduler: variant B, or variant C if its config says confirm."""

    def __init__(self, sim: engine.Sim, f: fleet.Fleet, config: Config) -> None:
        """Schedule f's replicas."""
        self.sim = sim
        self.fleet = f
        self.config = config
        self.nominated: dict[int, Nomination] = {}
        self.corrections: dict[int, engine.Event] = {}
        # The node B predicted each of its pods would bind to, by pod id.
        self.predicted: dict[int, str | None] = {}
        # When each (cluster, pool) may be counted on to grow again. Variant C only.
        self.growth_blocked: dict[tuple[str, str], float] = {}
        self._scheduled: engine.Event | None = None
        self._running = False
        self._rerun = False

    # What the fleet tells the scheduler.

    def wanted(self, replica: fleet.Replica) -> None:  # noqa: ARG002  # Any Waiting replica triggers a pass.
        """Run a pass soon."""
        self._trigger()

    def scale_down(self, deployment: fleet.Deployment, n: int) -> list[fleet.Replica]:
        """Remove Waiting replicas first, then ones not serving yet, then the most recently started."""

        def order(r: fleet.Replica) -> tuple[int, float, int]:
            if r.state in (fleet.State.WAITING, fleet.State.DRAINING):
                return (0, -r.wanted_at, -r.id)
            if r.serving_since is None:
                return (1, -(r.assigned_at or 0), -r.id)
            return (2, -r.serving_since, -r.id)

        return sorted(deployment.replicas, key=order)[:n]

    def removed(self, replica: fleet.Replica) -> None:
        """Forget a removed replica."""
        self.nominated.pop(replica.id, None)
        timer = self.corrections.pop(replica.id, None)
        if timer is not None:
            timer.cancel()

    def published(self, cluster: kube.Cluster, old: kube.ClusterView, new: kube.ClusterView) -> None:  # noqa: ARG002  # Any cluster that grew triggers a pass.
        """Run a pass soon if the cluster has more room than it did."""
        before = {p.name: p for p in old.pools}
        for pool in new.pools:
            was = before[pool.name]
            if pool.max_nodes - pool.observed_nodes > was.max_nodes - was.observed_nodes:
                self._trigger()
                return
            free = dict(was.free)
            if any(f > free.get(name, 0) for name, f in pool.free):
                self._trigger()
                return

    def pods_lost(self, replica: fleet.Replica, pods: list[kube.Pod]) -> None:
        """Replace a replica's lost pods.

        B recreates them on the same pools for the cluster to bind, and starts
        the correction timeout. C's cluster pins them to nodes it has room on,
        or withdraws the replica's admission if it has none.
        """
        if not self.config.confirm:
            self.fleet.recreate(replica, pods)
            self._watch(replica)
            return

        on = replica.cluster
        if on is None:
            raise ValueError(f"replica {replica.id} lost pods but has no cluster")
        pools, nodes = self._live(on, replica.deployment.shape.gpu_kind, growth=True)
        pins: list[kube.Node | None] = [None] * len(pods)
        for name in dict.fromkeys(p.pool for p in pods):
            idx = sorted((i for i, p in enumerate(pods) if p.pool == name), key=lambda i: -pods[i].gpus)
            result = fit.place(pools[name], [pods[i].gpus for i in idx], on.config.node_choice)
            if result is None:
                self.fleet.count("withdrawals")
                self.fleet.unassign(replica, fleet.Cause.FAILURE)
                return
            for i, node in zip(idx, result[0], strict=True):
                pins[i] = nodes[name][node]
        self.fleet.recreate(replica, pods, pins)

    def scale_up_failed(self, cluster: kube.Cluster, pool: kube.Pool) -> None:
        """Withdraw C's admissions that counted on nodes the pool won't get. B ignores this.

        Replicas keep their admissions in the order they were admitted, while
        the nodes the pool has, or is provisioning, have room for them. Until
        the autoscaler's backoff ends the scheduler and the cluster stop
        counting on the pool growing.
        """
        if not self.config.confirm:
            return
        self.growth_blocked[(cluster.name, pool.name)] = pool.backoff_until
        self.sim.at(max(pool.backoff_until, self.sim.now), self._trigger)

        room = [max(n.free(), 0) for n in pool.ready()]
        room += [pool.gpus_per_node for n in pool.nodes if n.state == kube.NodeState.PROVISIONING]
        admitted = sorted(
            (r for r in self.fleet.replicas.values() if r.cluster is cluster and _growth_pods(r, pool.name)),
            key=lambda r: (r.assigned_at or 0, r.id),
        )
        for replica in admitted:
            pods = sorted((p.gpus for p in _growth_pods(replica, pool.name)), reverse=True)
            result = fit.place(room, pods, fit.NodeChoice.MOST_ALLOCATED)
            if result is not None:
                room = result[1]
                continue
            self.fleet.count("withdrawals")
            self.fleet.unassign(replica, fleet.Cause.WITHDRAWN)

    # Passes.

    def _trigger(self) -> None:
        """Run a pass after the debounce, or once the running one ends."""
        if self._running:
            self._rerun = True
            return
        if self._scheduled is None:
            self._scheduled = self.sim.after(self.config.debounce, self._start)

    def _start(self) -> None:
        """Start a pass."""
        self._scheduled = None
        self._running = True
        self.sim.start(self._pass())

    def _queue(self, skip: set[int]) -> list[fleet.Replica]:
        """Waiting replicas, in the order a pass takes them."""
        waiting = [r for r in self.fleet.replicas.values() if r.state == fleet.State.WAITING and r.id not in skip]
        if self.config.priority:
            return sorted(waiting, key=lambda r: (-r.deployment.priority, r.wanted_at, r.id))
        return sorted(waiting, key=lambda r: (r.wanted_at, r.id))

    def _pass(self) -> engine.Process:
        """Try to place each Waiting replica once, best first.

        Once a replica of a shape and priority fits nowhere and can't preempt,
        the pass skips the rest of that shape and priority: nothing the pass
        does gives them more room.
        """
        self.fleet.count("passes")
        ledger = self._ledger()
        tried: set[int] = set()
        hopeless: set[tuple[workload.Shape, int]] = set()
        queue = self._queue(tried)
        while queue:
            replica = queue.pop(0)
            key = (replica.deployment.shape, replica.deployment.priority)
            if replica.state != fleet.State.WAITING or key in hopeless:
                continue
            tried.add(replica.id)

            nomination = self.nominated.get(replica.id)
            if nomination is not None:
                if all(v.state != fleet.State.DRAINING or v.removed_at is not None for v in nomination.victims):
                    del self.nominated[replica.id]
                    self._assign(replica, nomination.cluster, nomination.pools, ledger)
                continue

            if self.config.confirm:
                began = self.sim.now
                placed = yield from self._admit(replica, ledger)
                if not placed and self.config.priority:
                    placed = yield from self._preempt_confirmed(replica, ledger)
                # Round trips take time, and the world moves on meanwhile.
                if self.sim.now > began:
                    ledger = self._ledger()
                    queue = self._queue(tried)
            else:
                placed = self._assign_predicted(replica, ledger)
                if not placed and self.config.priority:
                    placed = self._preempt_predicted(replica, ledger)
            if not placed:
                hopeless.add(key)

        self._running = False
        if self._rerun:
            self._rerun = False
            self._trigger()

    def _believed(self, pod: kube.Pod) -> str | None:
        """The node the scheduler believes a pod is on: where B predicted it, or where C's cluster pinned it."""
        if not self.config.confirm:
            return self.predicted.get(pod.id)
        node = pod.node or pod.pin
        return node.name if node is not None else None

    def _ledger(self) -> Ledger:
        """Each pool's free GPUs as published, less the scheduler's own pods the view doesn't show yet.

        Each such pod is charged to the node the scheduler believes it's on, if
        that node has room for it, or else to the node with the most free GPUs.
        A pod that fits nowhere isn't charged.
        """
        ledger: Ledger = {}
        held: dict[str, set[int]] = {}
        for c in self.fleet.clusters:
            ledger[c.name] = {}
            held[c.name] = set()
            for pool in c.view.pools:
                names: list[str | None] = [name for name, _ in pool.free]
                free = [f for _, f in pool.free]
                if not self._blocked(c.name, pool.name):
                    growth = max(pool.max_nodes - pool.observed_nodes, 0)
                    names += [None] * growth
                    free += [pool.gpus_per_node] * growth
                ledger[c.name][pool.name] = Slots(names=names, free=free)
                held[c.name] |= pool.held

        assigned = [(r, r.cluster) for r in self.fleet.replicas.values() if r.cluster is not None]
        for replica, c in sorted(assigned, key=lambda rc: (rc[0].assigned_at or 0, rc[0].id)):
            for pod in sorted(replica.pods, key=lambda p: p.gpus):
                if pod.id in held[c.name]:
                    continue
                slots = ledger[c.name][pod.pool]
                i = slots.index(self._believed(pod))
                if i is None or slots.free[i] < pod.gpus:
                    i = fit.choose(slots.free, pod.gpus, fit.NodeChoice.LEAST_ALLOCATED)
                if i is not None:
                    slots.free[i] -= pod.gpus

        for replica_id, nomination in self.nominated.items():
            shape = self.fleet.replicas[replica_id].deployment.shape
            for pool, pods in zip(nomination.pools, shape.engine_pods(), strict=True):
                slots = ledger[nomination.cluster.name][pool]
                for gpus in sorted(pods):
                    i = fit.choose(slots.free, gpus, fit.NodeChoice.LEAST_ALLOCATED)
                    if i is not None:
                        slots.free[i] -= gpus
        return ledger

    def _blocked(self, c: str, pool: str) -> bool:
        """Whether the scheduler and cluster mustn't count on a pool growing."""
        return self.sim.now < self.growth_blocked.get((c, pool), 0.0)

    def _fits(self, replica: fleet.Replica, ledger: Ledger) -> list[tuple[kube.Cluster, Placement]]:
        """The clusters the ledger predicts the replica fits on, best first, with its predicted placement on each.

        The prediction is today's: each pod on the node with the most free
        GPUs, smallest pods first.
        """
        shape = replica.deployment.shape
        fits = []
        for c in self.fleet.clusters:
            pools = {name: s.free for name, s in ledger[c.name].items() if c.pools[name].gpu_kind == shape.gpu_kind}
            result = fit.place_replica(pools, shape.engine_pods(), fit.NodeChoice.LEAST_ALLOCATED, largest_first=False)
            if result is not None:
                fits.append((c, result[0]))
        return sorted(fits, key=lambda f: (self._load(replica.deployment, f[0]), f[0].name))

    def _load(self, deployment: fleet.Deployment, c: kube.Cluster) -> int:
        """How many of a deployment's replicas a cluster hosts."""
        placed = (fleet.State.ASSIGNED, fleet.State.STARTING, fleet.State.SERVING)
        return sum(1 for r in deployment.replicas if r.cluster is c and r.state in placed)

    def _assign(
        self,
        replica: fleet.Replica,
        c: kube.Cluster,
        pools: list[str],
        ledger: Ledger,
        nodes: list[list[int]] | None = None,
    ) -> None:
        """Assign a replica to a cluster's pools, charging each pod to the ledger on the node B predicts.

        nodes are each engine's pods' node indices, as predicted. Without them
        each pod is predicted to land on the node with the most free GPUs.
        """
        self.fleet.assign(replica, c, pools)
        offset = 0
        for e, engine_pods in enumerate(replica.deployment.shape.engine_pods()):
            slots = ledger[c.name][pools[e]]
            for p in sorted(range(len(engine_pods)), key=lambda p: engine_pods[p]):
                gpus = engine_pods[p]
                i = nodes[e][p] if nodes is not None else fit.choose(slots.free, gpus, fit.NodeChoice.LEAST_ALLOCATED)
                self.predicted[replica.pods[offset + p].id] = None if i is None else slots.names[i]
                if i is not None:
                    slots.free[i] -= gpus
            offset += len(engine_pods)
        self._watch(replica)

    def _candidates(self, replica: fleet.Replica) -> dict[str, list[fleet.Replica]]:
        """Replicas a replica may preempt, by cluster: lower priority, on its GPU kind, placed and not draining."""
        kind = replica.deployment.shape.gpu_kind
        placed = (fleet.State.ASSIGNED, fleet.State.STARTING, fleet.State.SERVING)
        candidates: dict[str, list[fleet.Replica]] = {}
        for r in self.fleet.replicas.values():
            if r.cluster is None or r.state not in placed or r.deployment.shape.gpu_kind != kind:
                continue
            if r.deployment.priority < replica.deployment.priority:
                candidates.setdefault(r.cluster.name, []).append(r)
        return candidates

    def _victim_options(
        self, replica: fleet.Replica, ledger: Ledger
    ) -> list[tuple[kube.Cluster, Placement, list[fleet.Replica]]]:
        """For each cluster where preempting lower priority replicas makes a replica fit the ledger: where, and whom.

        Each victim's GPUs are credited back to the nodes the scheduler
        believes its pods are on. Clusters come best first: lowest priority
        victims, then fewest.
        """
        shape = replica.deployment.shape
        everyone = self._candidates(replica)
        options = []
        for c in self.fleet.clusters:
            candidates = everyone.get(c.name, [])
            if not candidates:
                continue
            slots = {name: s for name, s in ledger[c.name].items() if c.pools[name].gpu_kind == shape.gpu_kind}

            def place(
                victims: list[fleet.Replica], c: kube.Cluster = c, slots: dict[str, Slots] = slots
            ) -> Placement | None:
                pools = {name: list(s.free) for name, s in slots.items()}
                for victim in victims:
                    for pod in victim.pods:
                        if pod.pool not in slots:
                            continue
                        i = slots[pod.pool].index(self._believed(pod))
                        if i is not None:
                            cap = c.pools[pod.pool].gpus_per_node
                            pools[pod.pool][i] = min(pools[pod.pool][i] + pod.gpus, cap)
                result = fit.place_replica(
                    pools, shape.engine_pods(), fit.NodeChoice.LEAST_ALLOCATED, largest_first=False
                )
                return None if result is None else result[0]

            victims = choose_victims(candidates, lambda v, place=place: place(v) is not None)
            if not victims:
                continue
            placement = place(victims)
            if placement is not None:
                options.append((c, placement, victims))
        return sorted(options, key=lambda o: (max(v.deployment.priority for v in o[2]), len(o[2]), o[0].name))

    def _watch(self, replica: fleet.Replica) -> None:
        """Take a replica off its cluster if its pods haven't all bound by the correction timeout. Variant B only."""
        if self.config.confirm or not self.config.correction:
            return
        timer = self.corrections.pop(replica.id, None)
        if timer is not None:
            timer.cancel()
        self.corrections[replica.id] = self.sim.after(self.config.correction_timeout, lambda: self._correct(replica))

    def _correct(self, replica: fleet.Replica) -> None:
        """The correction timeout for a replica ended."""
        self.corrections.pop(replica.id, None)
        if replica.removed_at is not None or replica.state != fleet.State.ASSIGNED:
            return
        self.fleet.count("corrections")
        self.fleet.unassign(replica, fleet.Cause.CORRECTED)

    # Variant B.

    def _assign_predicted(self, replica: fleet.Replica, ledger: Ledger) -> bool:
        """Assign a replica to the best cluster the ledger predicts it fits on, if any."""
        fits = self._fits(replica, ledger)
        if not fits:
            return False
        c, placement = fits[0]
        self._assign(replica, c, [pool for pool, _ in placement], ledger, [nodes for _, nodes in placement])
        return True

    def _preempt_predicted(self, replica: fleet.Replica, ledger: Ledger) -> bool:
        """Preempt the victims that make a replica fit the ledger, and nominate it to their cluster.

        The replica is assigned there once its victims have drained, whether or
        not it fits by then.
        """
        options = self._victim_options(replica, ledger)
        if not options:
            return False
        c, placement, victims = options[0]
        for victim in victims:
            self.fleet.preempt(victim)
        pools = [pool for pool, _ in placement]
        self.nominated[replica.id] = Nomination(cluster=c, pools=pools, victims=victims)
        for pool, pods in zip(pools, replica.deployment.shape.engine_pods(), strict=True):
            for gpus in sorted(pods):
                i = fit.choose(ledger[c.name][pool].free, gpus, fit.NodeChoice.LEAST_ALLOCATED)
                if i is not None:
                    ledger[c.name][pool].free[i] -= gpus
        return True

    # Variant C.

    def _admit(self, replica: fleet.Replica, ledger: Ledger) -> collections.abc.Generator[float, None, bool]:
        """Ask each cluster the ledger predicts a replica fits on to admit it, best first.

        Returns whether the replica no longer needs placing: admitted, or gone.
        """
        for c, _ in self._fits(replica, ledger):
            self.fleet.count("admission_attempts")
            yield self.config.admission_rtt
            if replica.removed_at is not None or replica.state != fleet.State.WAITING:
                return True
            if self._reserve(c, replica, []):
                return True
            self.fleet.count("admission_refusals")
        return False

    def _preempt_confirmed(
        self, replica: fleet.Replica, ledger: Ledger
    ) -> collections.abc.Generator[float, None, bool]:
        """Ask each cluster where the ledger says preemption helps to admit a replica, preempting what it must.

        Each cluster first checks whether the replica fits with no victims at
        all, then chooses its own victims against its live nodes.
        """
        for c, _, _ in self._victim_options(replica, ledger):
            self.fleet.count("admission_attempts")
            yield self.config.admission_rtt
            if replica.removed_at is not None or replica.state != fleet.State.WAITING:
                return True
            if self._reserve(c, replica, []):
                return True
            candidates = self._candidates(replica).get(c.name, [])
            victims = choose_victims(candidates, lambda v, c=c: self._place_live(c, replica, v) is not None)
            if victims:
                for victim in victims:
                    self.fleet.preempt(victim)
                self._reserve(c, replica, victims)
                return True
            self.fleet.count("admission_refusals")
        return False

    def _reserve(self, c: kube.Cluster, replica: fleet.Replica, victims: list[fleet.Replica]) -> bool:
        """Have a cluster admit a replica if it fits its live nodes once victims are gone, pinning each pod."""
        placed = self._place_live(c, replica, victims)
        if placed is None:
            return False
        pools, pins = placed
        self.fleet.assign(replica, c, pools, pins)
        return True

    def _place_live(
        self, c: kube.Cluster, replica: fleet.Replica, victims: list[fleet.Replica]
    ) -> tuple[list[str], list[list[kube.Node | None]]] | None:
        """Where a replica's pods go on a cluster's live nodes once victims are gone, or None if they don't fit.

        Returns each engine's pool, and the node each of its pods is pinned to,
        or None for a pod admitted against a node its pool could still add.
        Only a replica placed without preemption may count on growth.
        """
        shape = replica.deployment.shape
        pools, nodes = self._live(c, shape.gpu_kind, growth=not victims, victims=victims)
        result = fit.place_replica(pools, shape.engine_pods(), c.config.node_choice, largest_first=True)
        if result is None:
            return None
        placements, _ = result
        return [pool for pool, _ in placements], [[nodes[pool][i] for i in idx] for pool, idx in placements]

    def _live(
        self, c: kube.Cluster, kind: str, *, growth: bool, victims: list[fleet.Replica] | None = None
    ) -> tuple[dict[str, list[int]], dict[str, list[kube.Node | None]]]:
        """A cluster's live free GPUs on each pool of a GPU kind, as the cluster sees them.

        Returns each pool's free GPUs per node, and the node each entry is, or
        None for a node the pool doesn't have ready. Victims' GPUs count as
        free. With growth, each pool also has its provisioning nodes and the
        nodes it could still add, less what earlier admissions are waiting on
        them for, unless a failure to grow it is still in backoff.
        """
        freed: dict[kube.Node, int] = {}
        for victim in victims or []:
            for pod in victim.pods:
                node = pod.node or pod.pin
                if node is not None:
                    freed[node] = freed.get(node, 0) + pod.gpus
        pools: dict[str, list[int]] = {}
        nodes: dict[str, list[kube.Node | None]] = {}
        for pool in c.pools.values():
            if pool.gpu_kind != kind:
                continue
            ready = pool.ready()
            pools[pool.name] = [max(n.free() + freed.get(n, 0), 0) for n in ready]
            nodes[pool.name] = list(ready)
            if not growth or self._blocked(c.name, pool.name):
                continue
            coming = sum(1 for n in pool.nodes if n.state == kube.NodeState.PROVISIONING)
            extra = [pool.gpus_per_node] * (coming + pool.max_nodes - len(pool.nodes))
            waiting = [p for r in self.fleet.replicas.values() if r.cluster is c for p in _growth_pods(r, pool.name)]
            for gpus in sorted((p.gpus for p in waiting), reverse=True):
                i = fit.choose(extra, gpus, fit.NodeChoice.MOST_ALLOCATED)
                if i is not None:
                    extra[i] -= gpus
            pools[pool.name] += extra
            nodes[pool.name] += [None] * len(extra)
        return pools, nodes


def _growth_pods(replica: fleet.Replica, pool: str) -> list[kube.Pod]:
    """A C replica's pods on a pool that were admitted against nodes the pool didn't have ready."""
    return [p for p in replica.pods if p.pool == pool and p.node is None and p.pin is None]


def choose_victims(
    candidates: list[fleet.Replica], fits: collections.abc.Callable[[list[fleet.Replica]], bool]
) -> list[fleet.Replica] | None:
    """The victims that make a replica fit, or None if even all of them don't.

    Takes candidates lowest priority first, then most recently started, until
    the replica fits. Then spares each, most valuable first, if the rest still
    make it fit. Returns no victims if the replica fits without any.
    """

    def order(r: fleet.Replica) -> tuple[int, float, int]:
        # A replica that isn't serving has lost the least by stopping.
        started = r.serving_since if r.serving_since is not None else math.inf
        return (r.deployment.priority, -started, -r.id)

    chosen: list[fleet.Replica] = []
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
