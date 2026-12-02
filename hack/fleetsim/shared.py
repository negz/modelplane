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

"""Variant D: a shared plan, computed by every deployment.

Each deployment reconciles on its own, from the same work queue as variant A:
any change to an InferenceCluster or a ModelReplica enqueues every deployment.
A reconcile reads a snapshot of the fleet when it starts and plans the whole
fleet from it with B's plan.plan. When it ends, it writes only its own
deployment's replicas. Reconciles that read the same snapshot compute the same
plan, so they agree. Reconciles that read different snapshots may not.

Nothing is shared between deployments but the objects they read. What they
coordinate through lives on each replica's object, written only by the
replica's own deployment: its claim, where its pods were predicted to bind,
and, for a preemptor, the nodes it holds and the victims it holds them from.
Waiting replicas have objects too, so every snapshot holds the fleet's queue.

In order mode a replica the plan places is assigned at once. In claim mode it
is first claimed: its target is written on it, with no pods. Every plan
charges claims before placing anything else, and where claims overcommit a
node the lower-ordered loses, and its deployment releases it. A deployment
assigns a claimed replica only from a reconcile that starts claim_settle after
the claim was written, and whose plan still keeps the claim.

A preemptor is assigned at once in either mode, holding its target's nodes. A
victim's deployment drains it when a hold recorded on a preemptor names it,
and by default also when its own plan chooses the replica as a victim.
"""

import collections
import collections.abc
import dataclasses
import enum
import functools

from hack.fleetsim import central, engine, fleet, kube, plan, today

# A write a reconcile makes when it ends. It returns whether it wrote.
Write = collections.abc.Callable[[], bool]


class Mode(enum.StrEnum):
    """How a deployment commits a replica the plan places."""

    # Assign it at once.
    ORDER = "order"
    # Claim its target first, and assign it once the claim has settled.
    CLAIM = "claim"


class StepAside(enum.StrEnum):
    """What has a victim's deployment drain it."""

    # Its own plan choosing it as a victim, or a recorded hold naming it.
    PLAN = "plan"
    # Only a recorded hold naming it.
    HOLDS = "holds"


@dataclasses.dataclass(frozen=True)
class Config:
    """How every deployment schedules."""

    mode: Mode = Mode.ORDER
    step_aside: StepAside = StepAside.PLAN
    # Reconciles running at once, and how long each takes, as for variant A.
    workers: int = 100
    reconcile_duration: float = 3.0
    # Claim mode: how long after a claim is written a reconcile must start to assign it.
    claim_settle: float = 10.0
    # Order the queue by priority, and preempt. Otherwise the queue is oldest first.
    priority: bool = True
    # Take back a replica whose pods haven't all bound within the timeout.
    correction: bool = True
    # Believe the node the view shows a pod bound to, rather than the one predicted.
    observe_pods: bool = True
    correction_timeout: float = 15 * 60.0


@dataclasses.dataclass
class Record:
    """What a replica's object records beyond its state and pods."""

    # Claim mode: where the replica has claimed a place, and when the claim was written.
    claim: plan.Target | None = None
    claimed_at: float = 0.0
    # Where the deployment predicted each pod would bind, by pod id.
    predicted: dict[int, str | None] = dataclasses.field(default_factory=dict)
    # The nodes a preemptor holds, and whom from.
    hold: plan.Hold | None = None
    # When the correction timeout started: when the replica was assigned, or last lost pods.
    watched: float = 0.0


@dataclasses.dataclass(frozen=True)
class Planned:
    """A snapshot, its plan, and what the plan means for each deployment."""

    snapshot: plan.Snapshot
    plan: plan.Plan
    # Each deployment's replicas, by deployment name.
    replicas: dict[str, list[plan.Replica]]
    # The replicas the plan chooses as victims.
    victims: frozenset[int]
    # The pods named as victims' by the holds in force.
    held_from: frozenset[int]


class Shared:
    """Variant D: every deployment plans the whole fleet, and acts on its own replicas."""

    def __init__(self, sim: engine.Sim, f: fleet.Fleet, config: Config) -> None:
        """Schedule f's replicas."""
        self.sim = sim
        self.fleet = f
        self.config = config
        self.queue = today.WorkQueue(sim, config.workers, config.reconcile_duration, self._reconcile)
        self._clusters = {c.name: c for c in f.clusters}
        # Each replica's object, by replica id.
        self.objects: dict[int, Record] = {}
        # When each (cluster, pool) may be counted on to grow again, as its
        # cluster publishes.
        self.growth_blocked: dict[tuple[str, str], float] = {}
        # Changes whenever an object or published view changes.
        self._version = 0
        # The last snapshot, and the versions and blocked pools it was taken at.
        self._snapshot_at: tuple[tuple[int, int, frozenset[tuple[str, str]]], plan.Snapshot] | None = None
        self._planned: Planned | None = None
        self._requeues: set[tuple[str, float]] = set()
        # For counting preemptions plans disagreed on: the pods holds have
        # named as their victims', and the pods each replica that stepped
        # aside had when it did.
        self._named: set[int] = set()
        self._stepped: dict[int, frozenset[int]] = {}

    # What the fleet tells the scheduler.

    def wanted(self, replica: fleet.Replica) -> None:
        """A replica is new, or back to waiting, so its object changed."""
        stepped = self._stepped.pop(replica.id, None)
        if stepped is not None and not stepped & self._named:
            self.fleet.count("preemptions_disagreed")
        self.objects[replica.id] = Record()
        self._changed()

    def scale_down(self, deployment: fleet.Deployment, n: int) -> list[fleet.Replica]:
        """Remove replicas as B does."""
        return central.removals(deployment, n)

    def removed(self, replica: fleet.Replica) -> None:
        """A replica's object was deleted."""
        self.objects.pop(replica.id, None)
        self._stepped.pop(replica.id, None)
        self._changed()

    def published(self, cluster: kube.Cluster, old: kube.ClusterView, new: kube.ClusterView) -> None:  # noqa: ARG002  # Any status change reconciles every deployment.
        """A cluster's status changed, so every deployment reconciles."""
        if old.pools != new.pools:
            self._changed()

    def pods_lost(self, replica: fleet.Replica, pods: list[kube.Pod]) -> None:
        """The cluster recreates a replica's lost pods on the same pools, and its correction timeout restarts."""
        self.fleet.recreate(replica, pods)
        self.objects[replica.id].watched = self.sim.now
        self._requeue(replica.deployment, self.sim.now + self.config.correction_timeout)
        self._changed()

    def scale_up_failed(self, cluster: kube.Cluster, pool: kube.Pool) -> None:
        """The cluster publishes that a pool can't grow until its autoscaler's backoff ends."""
        self.growth_blocked[(cluster.name, pool.name)] = pool.backoff_until
        self.sim.at(max(pool.backoff_until, self.sim.now), self._changed)
        self._changed()

    # Reconciles.

    def _changed(self) -> None:
        """An object or a cluster's status changed: every deployment reconciles."""
        self._version += 1
        for d in self.fleet.deployments:
            self.queue.add(d)

    def _requeue(self, deployment: fleet.Deployment, at: float) -> None:
        """Reconcile a deployment again at a time, as a function's requested requeue does."""
        key = (deployment.name, at)
        if key in self._requeues:
            return
        self._requeues.add(key)

        def add() -> None:
            self._requeues.discard(key)
            if not deployment.ended:
                self.queue.add(deployment)

        self.sim.at(max(at, self.sim.now), add)

    def _snapshot(self) -> plan.Snapshot:
        """Every cluster's status and every replica's object, as they are now.

        A snapshot is rebuilt whenever anything it holds may have changed, so
        reconciles share one only while the fleet they'd read is identical.
        """
        blocked = frozenset(k for k, until in self.growth_blocked.items() if self.sim.now < until)
        at = (self.fleet.version, self._version, blocked)
        if self._snapshot_at is not None and self._snapshot_at[0] == at:
            return self._snapshot_at[1]

        def node(pod: kube.Pod) -> str | None:
            return self.objects[pod.replica].predicted.get(pod.id)

        snapshot = plan.Snapshot(
            clusters=tuple(
                plan.Cluster(
                    name=c.name,
                    node_choice=c.config.node_choice,
                    pools=c.view.pools,
                    blocked=frozenset(p for name, p in blocked if name == c.name),
                )
                for c in self.fleet.clusters
            ),
            replicas=tuple(plan.replica(r, node, claim=self.objects[r.id].claim) for r in self.fleet.replicas.values()),
            holds=tuple(o.hold for o in self.objects.values() if o.hold is not None),
        )
        self._snapshot_at = (at, snapshot)
        return snapshot

    def _plan(self, snapshot: plan.Snapshot) -> Planned:
        """The plan of a snapshot, computed once however many reconciles read it."""
        if self._planned is not None and self._planned.snapshot is snapshot:
            return self._planned
        p = plan.plan(snapshot, priority=self.config.priority, observe=self.config.observe_pods)
        replicas: dict[str, list[plan.Replica]] = collections.defaultdict(list)
        for r in snapshot.replicas:
            replicas[r.deployment].append(r)
        self._planned = Planned(
            snapshot=snapshot,
            plan=p,
            replicas=replicas,
            victims=frozenset(v for h in p.preempting.values() for v in h.victims),
            held_from=frozenset(pod for h in p.holds.values() for pod in h.victim_pods),
        )
        return self._planned

    def _reconcile(self, deployment: fleet.Deployment) -> collections.abc.Callable[[], None]:
        """Plan the fleet from a snapshot, and return how to write what the plan means for this deployment.

        Each reconcile counts the replicas its plan took from the queue, though
        reconciles that read the same snapshot share one plan.
        """
        if deployment.ended:
            return lambda: None
        self.fleet.count("reconciles")
        planned = self._plan(self._snapshot())
        self.fleet.count("plan_work", planned.plan.planned)
        writes: list[Write] = []
        for r in planned.replicas.get(deployment.name, []):
            held = self.objects[r.id].hold
            if held is not None and r.id not in planned.plan.holds:
                writes.append(functools.partial(self._clear_hold, r.id, held))
            write = None
            if r.state == fleet.State.WAITING:
                write = self._decide_waiting(deployment, r, planned.plan)
            elif r.state in plan.PLACED:
                write = self._decide_placed(deployment, r, planned)
            if write is not None:
                writes.append(write)
        return lambda: self._finish(deployment, writes)

    def _decide_waiting(self, deployment: fleet.Deployment, r: plan.Replica, p: plan.Plan) -> Write | None:
        """What a reconcile writes to one of its deployment's Waiting replicas, if anything."""
        if r.id in p.kept and r.claim is not None:
            settled = self.objects[r.id].claimed_at + self.config.claim_settle
            if self.sim.now < settled:
                self._requeue(deployment, settled)
                return None
            return functools.partial(self._assign, r.id, r.claim, r.claim, None)
        target = p.placed.get(r.id)
        if target is None:
            return functools.partial(self._release, r.id, r.claim) if r.id in p.lost else None
        hold = p.preempting.get(r.id)
        if hold is None and self.config.mode == Mode.CLAIM:
            return functools.partial(self._claim, r.id, r.claim, target)
        return functools.partial(self._assign, r.id, r.claim, target, hold)

    def _decide_placed(self, deployment: fleet.Deployment, r: plan.Replica, planned: Planned) -> Write | None:
        """What a reconcile writes to one of its deployment's placed replicas, if anything.

        It steps aside if a hold names it, or with StepAside.PLAN if its plan
        chooses it as a victim. Otherwise it's taken back if its pods haven't
        all bound in time.
        """
        chosen = self.config.step_aside == StepAside.PLAN and r.id in planned.victims
        if chosen or any(pod.id in planned.held_from for pod in r.pods):
            return functools.partial(self._step_aside, r.id, frozenset(pod.id for pod in r.pods))
        if not self.config.correction or r.state != fleet.State.ASSIGNED:
            return None
        watched = self.objects[r.id].watched
        timeout = watched + self.config.correction_timeout
        if self.sim.now < timeout:
            self._requeue(deployment, timeout)
            return None
        return functools.partial(self._correct, r.id, watched)

    def _finish(self, deployment: fleet.Deployment, writes: list[Write]) -> None:
        """Make a reconcile's writes, skipping any whose replica changed meanwhile.

        Writing a ModelReplica reconciles every deployment.
        """
        if deployment.ended:
            return
        wrote = False
        for write in writes:
            wrote = write() or wrote
        if wrote:
            self._changed()

    # Writes. Each returns whether it wrote, and writes only if the replica is
    # still as its reconcile's snapshot showed it.

    def _current(self, replica_id: int, state: tuple[fleet.State, ...]) -> fleet.Replica | None:
        """A replica, if it still exists in one of states."""
        replica = self.fleet.replicas.get(replica_id)
        if replica is None or replica.state not in state:
            return None
        return replica

    def _assign(self, replica_id: int, claim: plan.Target | None, target: plan.Target, hold: plan.Hold | None) -> bool:
        """Assign a Waiting replica to its target, holding the target's nodes if it's preempting."""
        replica = self._current(replica_id, (fleet.State.WAITING,))
        record = self.objects.get(replica_id)
        if replica is None or record is None or record.claim != claim:
            return False
        if claim is not None and claim != target:
            self.fleet.count("claims_released")
        self.fleet.assign(replica, self._clusters[target.cluster], list(target.pools))
        nodes = [n for names in target.nodes for n in names]
        record.predicted = {pod.id: n for pod, n in zip(replica.pods, nodes, strict=True)}
        record.claim = None
        record.hold = hold
        record.watched = self.sim.now
        if hold is not None:
            self._named |= hold.victim_pods
        if self.config.correction:
            self._requeue(replica.deployment, self.sim.now + self.config.correction_timeout)
        return True

    def _claim(self, replica_id: int, claim: plan.Target | None, target: plan.Target) -> bool:
        """Claim a target for a Waiting replica, releasing any claim it lost."""
        replica = self._current(replica_id, (fleet.State.WAITING,))
        record = self.objects.get(replica_id)
        if replica is None or record is None or record.claim != claim:
            return False
        if claim is not None:
            self.fleet.count("claims_released")
        record.claim = target
        record.claimed_at = self.sim.now
        self.fleet.count("claims_written")
        self._requeue(replica.deployment, self.sim.now + self.config.claim_settle)
        return True

    def _release(self, replica_id: int, claim: plan.Target | None) -> bool:
        """Release a claim that lost to a higher-ordered one."""
        record = self.objects.get(replica_id)
        if self._current(replica_id, (fleet.State.WAITING,)) is None or record is None or record.claim != claim:
            return False
        record.claim = None
        self.fleet.count("claims_released")
        return True

    def _step_aside(self, replica_id: int, pods: frozenset[int]) -> bool:
        """Drain a replica chosen as a victim, if it still has the pods it had when chosen."""
        replica = self._current(replica_id, plan.PLACED)
        if replica is None or not any(p.id in pods for p in replica.pods):
            return False
        self.fleet.preempt(replica)
        self.fleet.count("step_asides")
        self._stepped[replica_id] = pods
        return True

    def _correct(self, replica_id: int, watched: float) -> bool:
        """Take back a replica whose pods haven't all bound within the correction timeout."""
        replica = self._current(replica_id, (fleet.State.ASSIGNED,))
        record = self.objects.get(replica_id)
        if replica is None or record is None or record.watched != watched:
            return False
        self.fleet.count("corrections")
        self.fleet.unassign(replica, fleet.Cause.CORRECTED)
        return True

    def _clear_hold(self, replica_id: int, hold: plan.Hold | None) -> bool:
        """Forget a hold that's no longer in force."""
        record = self.objects.get(replica_id)
        if record is None or record.hold is not hold:
            return False
        record.hold = None
        return True
