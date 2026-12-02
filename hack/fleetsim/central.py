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
fit. Both judge fit against the ledger in plan.py, and rank the clusters a
replica fits on by how few of its deployment's replicas they host, then by
name. Both stop counting on a pool growing while its autoscaler backs off from
a failed scale-up.

They differ in how they commit a placement, and so in what they believe.

B (predicted) plans each pass with plan.plan, from a snapshot of the fleet as
it sees it, then assigns each replica the plan places to its cluster and
pools, leaving binding to the cluster's scheduler. Until the view shows where
a pod bound, B
believes it's on the node B predicted, by the node choice the cluster
publishes, but the cluster may bind it elsewhere. Once the view shows where it
bound, B believes that, unless observe_pods is off. Its preemption credits
victims' GPUs back to the nodes it believes they're on, holds the nodes it
frees, and assigns the preemptor to them at once. A replica whose pods don't
all bind within the correction timeout is taken off its cluster to wait again.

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

from hack.fleetsim import engine, fit, fleet, kube, plan, workload


@dataclasses.dataclass(frozen=True)
class Config:
    """How a fleet scheduler behaves."""

    # Variant C: confirm each placement with its cluster. Otherwise variant B.
    confirm: bool = False
    # Order the queue by priority, and preempt. Otherwise the queue is oldest first.
    priority: bool = True
    # Variant B: take a replica whose pods haven't all bound within the timeout off its cluster.
    correction: bool = True
    # Variant B: believe the node the view shows a pod bound to, rather than the one predicted.
    observe_pods: bool = True
    correction_timeout: float = 15 * 60.0
    debounce: float = 5.0
    admission_rtt: float = 5.0


class Central:
    """A fleet scheduler: variant B, or variant C if its config says confirm."""

    def __init__(self, sim: engine.Sim, f: fleet.Fleet, config: Config) -> None:
        """Schedule f's replicas."""
        self.sim = sim
        self.fleet = f
        self.config = config
        self._clusters = {c.name: c for c in f.clusters}
        # Nodes held for preempting replicas, by preemptor id. Variant B only.
        self.holds: dict[int, plan.Hold] = {}
        self.corrections: dict[int, engine.Event] = {}
        # The node B predicted each of its pods would bind to, by pod id.
        self.predicted: dict[int, str | None] = {}
        # When each (cluster, pool) may be counted on to grow again.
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
        return removals(deployment, n)

    def removed(self, replica: fleet.Replica) -> None:
        """Forget a removed replica."""
        self.holds.pop(replica.id, None)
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
        """Stop counting on a pool growing until its autoscaler's backoff ends, and withdraw C's admissions.

        C's cluster keeps the admissions that counted on the pool growing in the
        order it made them, while the nodes the pool has, or is provisioning,
        have room for them. It withdraws the rest. B's replicas stay assigned.
        """
        self.growth_blocked[(cluster.name, pool.name)] = pool.backoff_until
        self.sim.at(max(pool.backoff_until, self.sim.now), self._trigger)
        if not self.config.confirm:
            return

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
        """Place Waiting replicas: B as its plan says, C one at a time, asking clusters to confirm."""
        self.fleet.count("passes")
        if self.config.confirm:
            yield from self._confirm_pass()
        else:
            self._plan_pass()
        self._running = False
        if self._rerun:
            self._rerun = False
            self._trigger()

    def _snapshot(self) -> plan.Snapshot:
        """What the scheduler sees: each cluster's published view, every replica, and its holds.

        B believes each pod is where it predicted the pod would bind. C
        believes it's where its cluster pinned it.
        """

        def node(pod: kube.Pod) -> str | None:
            if not self.config.confirm:
                return self.predicted.get(pod.id)
            n = pod.node or pod.pin
            return n.name if n is not None else None

        return plan.Snapshot(
            clusters=tuple(
                plan.Cluster(
                    name=c.name,
                    node_choice=c.config.node_choice,
                    pools=c.view.pools,
                    blocked=frozenset(p for p in c.pools if self._blocked(c.name, p)),
                )
                for c in self.fleet.clusters
            ),
            replicas=tuple(plan.replica(r, node) for r in self.fleet.replicas.values()),
            holds=tuple(self.holds.values()),
        )

    def _blocked(self, c: str, pool: str) -> bool:
        """Whether the scheduler and cluster mustn't count on a pool growing."""
        return self.sim.now < self.growth_blocked.get((c, pool), 0.0)

    def _load(self, deployment: fleet.Deployment, c: str) -> int:
        """How many of a deployment's replicas a cluster hosts."""
        return sum(
            1 for r in deployment.replicas if r.cluster is not None and r.cluster.name == c and r.state in plan.PLACED
        )

    def _assign(self, replica: fleet.Replica, target: plan.Target) -> None:
        """Assign a replica to a cluster's pools, predicting its pods land on the target's nodes."""
        self.fleet.assign(replica, self._clusters[target.cluster], list(target.pools))
        pods = iter(replica.pods)
        for names in target.nodes:
            for name in names:
                self.predicted[next(pods).id] = name
        self._watch(replica)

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

    def _plan_pass(self) -> None:
        """Plan a pass, then assign each replica it places, preempting the victims of those it places by preempting.

        A preemptor's pods are pending on its held nodes while its victims
        drain, and with pod priority they bind ahead of lower priority pods
        once the victims are gone.
        """
        p = plan.plan(self._snapshot(), priority=self.config.priority, observe=self.config.observe_pods)
        self.fleet.count("plan_work", p.planned)
        self.holds = {i: h for i, h in self.holds.items() if i in p.holds}
        for i, target in p.placed.items():
            hold = p.preempting.get(i)
            if hold is not None:
                for victim in hold.victims:
                    self.fleet.preempt(self.fleet.replicas[victim])
                self.holds[i] = hold
            self._assign(self.fleet.replicas[i], target)

    # Variant C.

    def _confirm_pass(self) -> engine.Process:
        """Ask clusters to admit each Waiting replica once, best first.

        Once a replica of a shape and priority fits nowhere and can't preempt,
        the pass skips the rest of that shape and priority: nothing the pass
        does gives them more room.
        """
        snapshot = self._snapshot()
        ledger = plan.ledger(snapshot, observe=False)
        tried: set[int] = set()
        hopeless: set[tuple[workload.Shape, int]] = set()
        queue = self._queue(tried)
        self.fleet.count("plan_work", len(queue))
        while queue:
            replica = queue.pop(0)
            if replica.state != fleet.State.WAITING:
                continue
            tried.add(replica.id)
            key = (replica.deployment.shape, replica.deployment.priority)
            if key in hopeless:
                continue
            began = self.sim.now
            placed = yield from self._admit(replica, snapshot, ledger)
            if not placed and self.config.priority:
                placed = yield from self._preempt_confirmed(replica, snapshot, ledger)
            # Round trips take time, and the world moves on meanwhile.
            if self.sim.now > began:
                snapshot = self._snapshot()
                ledger = plan.ledger(snapshot, observe=False)
                queue = self._queue(tried)
            if not placed:
                hopeless.add(key)

    def _admit(
        self, replica: fleet.Replica, snapshot: plan.Snapshot, ledger: plan.Ledger
    ) -> collections.abc.Generator[float, None, bool]:
        """Ask each cluster the ledger predicts a replica fits on to admit it, best first.

        Returns whether the replica no longer needs placing: admitted, or gone.
        """
        shape = replica.deployment.shape
        for c, _, _ in plan.fits(snapshot.clusters, ledger, shape, lambda c: self._load(replica.deployment, c)):
            self.fleet.count("admission_attempts")
            yield self.config.admission_rtt
            if replica.removed_at is not None or replica.state != fleet.State.WAITING:
                return True
            if self._reserve(self._clusters[c.name], replica, []):
                return True
            self.fleet.count("admission_refusals")
        return False

    def _candidates(self, replica: fleet.Replica) -> dict[str, list[plan.Replica]]:
        """Replicas a replica may preempt now, by cluster."""
        priority, kind = replica.deployment.priority, replica.deployment.shape.gpu_kind
        # Few replicas are lower priority on the same GPU kind, so pass only
        # those, rather than describe every replica.
        lower = (
            plan.replica(r, lambda _: None)
            for r in self.fleet.replicas.values()
            if r.deployment.priority < priority and r.deployment.shape.gpu_kind == kind
        )
        return plan.candidates(lower, priority, kind)

    def _preempt_confirmed(
        self, replica: fleet.Replica, snapshot: plan.Snapshot, ledger: plan.Ledger
    ) -> collections.abc.Generator[float, None, bool]:
        """Ask each cluster where the ledger says preemption helps to admit a replica, preempting what it must.

        Each cluster first checks whether the replica fits with no victims at
        all, then chooses its own victims against its live nodes.
        """
        options = plan.victim_options(snapshot.clusters, ledger, replica.deployment.shape, self._candidates(replica))
        for option, _, _ in options:
            c = self._clusters[option.name]
            self.fleet.count("admission_attempts")
            yield self.config.admission_rtt
            if replica.removed_at is not None or replica.state != fleet.State.WAITING:
                return True
            if self._reserve(c, replica, []):
                return True
            candidates = self._candidates(replica).get(c.name, [])
            victims = plan.choose_victims(
                candidates, lambda v, c=c: self._place_live(c, replica, self._replicas(v)) is not None
            )
            if victims:
                for victim in self._replicas(victims):
                    self.fleet.preempt(victim)
                self._reserve(c, replica, self._replicas(victims))
                return True
            self.fleet.count("admission_refusals")
        return False

    def _replicas(self, replicas: list[plan.Replica]) -> list[fleet.Replica]:
        """The fleet's replicas, as the scheduler knows them."""
        return [self.fleet.replicas[r.id] for r in replicas]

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


def removals(deployment: fleet.Deployment, n: int) -> list[fleet.Replica]:
    """The n of a deployment's replicas to remove.

    Waiting replicas go first, then ones not serving yet, then the most
    recently started.
    """

    def order(r: fleet.Replica) -> tuple[int, float, int]:
        if r.state in (fleet.State.WAITING, fleet.State.DRAINING):
            return (0, -r.wanted_at, -r.id)
        if r.serving_since is None:
            return (1, -(r.assigned_at or 0), -r.id)
        return (2, -r.serving_since, -r.id)

    return sorted(deployment.replicas, key=order)[:n]
