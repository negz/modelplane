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

"""The fleet: its clusters, its deployments, and each replica's lifecycle.

The fleet owns everything every scheduler variant shares. It creates a
deployment's replicas Waiting as its desired count grows, and moves them
through their lifecycle as the scheduler and the clusters act on them. Where
the variants differ, it asks its Scheduler.
"""

import collections
import dataclasses
import enum
import itertools
import typing

from hack.fleetsim import engine, kube, workload


class State(enum.StrEnum):
    """Where a replica is in its lifecycle."""

    # Wanted, with no cluster.
    WAITING = "Waiting"
    # On a cluster, with some pods not bound.
    ASSIGNED = "Assigned"
    # Every pod bound, cold start running.
    STARTING = "Starting"
    SERVING = "Serving"
    # Preempted, holding its GPUs for the drain period before its pods are deleted.
    DRAINING = "Draining"


class Cause(enum.StrEnum):
    """Why a replica is loading: the reason it last lost its place or its pods."""

    NEW = "new"
    PREEMPTED = "preempted"
    CORRECTED = "corrected"
    WITHDRAWN = "withdrawn"
    FAILURE = "failure"


# The states in which a replica is wanted but its pods aren't all bound.
UNBOUND = (State.WAITING, State.ASSIGNED)


@dataclasses.dataclass(eq=False)
class Deployment:
    """A deployment, or a post-training job, which is a deployment of one replica that finishes."""

    name: str
    priority: int
    shape: workload.Shape
    replicas: list["Replica"] = dataclasses.field(default_factory=list)
    # Replicas wanted. A scheduler may keep more until it chooses which to remove.
    desired: int = 0
    # Seconds of running a job needs, or None for a serving deployment.
    work: float | None = None
    # Seconds of running a job has kept, as of its last checkpoint.
    checkpointed: float = 0.0
    ended: bool = False


@dataclasses.dataclass(eq=False)
class Replica:
    """One replica of a deployment."""

    id: int
    deployment: Deployment
    wanted_at: float
    # When the replica last started waiting to serve: when it was wanted, or last stopped serving.
    waiting_since: float
    state: State = State.WAITING
    cause: Cause = Cause.NEW
    cluster: kube.Cluster | None = None
    # The pool of each engine, in the shape's engine order.
    pools: list[str] = dataclasses.field(default_factory=list)
    pods: list[kube.Pod] = dataclasses.field(default_factory=list)
    assigned_at: float | None = None
    # When every one of the replica's pods was first bound.
    first_bound_at: float | None = None
    serving_since: float | None = None
    first_served_at: float | None = None
    removed_at: float | None = None
    # Seconds spent Waiting or Assigned, up to unbound_since.
    waited: float = 0.0
    # When the replica last became Waiting or Assigned, or None if it isn't.
    unbound_since: float | None = None
    # Whether the replica is re-binding or re-loading pods it lost to a node failure.
    recovering: bool = False
    # The cold start, or a job's next checkpoint or completion.
    timer: engine.Event | None = None

    def bound(self) -> bool:
        """Whether every one of the replica's pods is bound."""
        return all(p.node is not None for p in self.pods)


class Scheduler(typing.Protocol):
    """What places replicas: the part of the fleet each variant implements its own way."""

    def wanted(self, replica: Replica) -> None:
        """A replica started waiting: it's new, or it lost its place."""
        ...

    def scale_down(self, deployment: Deployment, n: int) -> list[Replica]:
        """Choose up to n of a deployment's replicas to remove now. The scheduler removes any others itself, later."""
        ...

    def removed(self, replica: Replica) -> None:
        """A replica was removed."""
        ...

    def published(self, cluster: kube.Cluster, old: kube.ClusterView, new: kube.ClusterView) -> None:
        """A cluster's published view changed."""
        ...

    def pods_lost(self, replica: Replica, pods: list[kube.Pod]) -> None:
        """Some of a replica's pods were lost to a node failure. The fleet has already stopped it serving."""
        ...

    def scale_up_failed(self, cluster: kube.Cluster, pool: kube.Pool) -> None:
        """A cluster's autoscaler couldn't get the nodes it asked for, and the failure became observable."""
        ...


@dataclasses.dataclass(frozen=True)
class Config:
    """How the fleet behaves, whatever the scheduler."""

    # From a replica being placed to its pods appearing on its cluster.
    creation_delay: float = 15.0
    drain_period: float = 60.0
    checkpoint_interval: float = 30 * 60.0
    # Counters only count from here, so a run can warm up first.
    measure_from: float = 0.0


class Fleet:
    """The clusters and deployments, and every replica's lifecycle."""

    def __init__(self, sim: engine.Sim, config: Config) -> None:
        """Start with no clusters and no deployments. Add clusters, then set the scheduler."""
        self.sim = sim
        self.config = config
        self.clusters: list[kube.Cluster] = []
        self.scheduler: Scheduler | None = None
        self.deployments: list[Deployment] = []
        # Replicas that haven't been removed, by id.
        self.replicas: dict[int, Replica] = {}
        # Every replica there has been.
        self.history: list[Replica] = []
        self.counters: collections.defaultdict[str, float] = collections.defaultdict(float)
        # Changes whenever a replica comes or goes, or its state or pods
        # change, so a scheduler can tell whether what it last saw of the
        # replicas is still current.
        self.version = 0
        self._ids = itertools.count()

    def add_cluster(self, name: str, pools: list[kube.Pool], config: kube.Config) -> kube.Cluster:
        """Add a cluster that reports to the fleet."""
        c = kube.Cluster(self.sim, name, pools, config, self)
        self.clusters.append(c)
        return c

    def count(self, counter: str, n: float = 1) -> None:
        """Add n to a counter, if the run is past its warm up."""
        if self.sim.now >= self.config.measure_from:
            self.counters[counter] += n

    def _scheduler(self) -> Scheduler:
        """The scheduler, which must be set before anything happens."""
        if self.scheduler is None:
            raise RuntimeError("the fleet has no scheduler")
        return self.scheduler

    # Demand.

    def add_deployment(self, deployment: Deployment, desired: int) -> None:
        """A deployment arrives, wanting desired replicas."""
        self.deployments.append(deployment)
        self.set_desired(deployment, desired)

    def set_desired(self, deployment: Deployment, desired: int) -> None:
        """Create Waiting replicas, or remove the ones the scheduler chooses, to have desired replicas."""
        if deployment.ended:
            return
        deployment.desired = desired
        for _ in range(desired - len(deployment.replicas)):
            replica = Replica(
                id=next(self._ids),
                deployment=deployment,
                wanted_at=self.sim.now,
                waiting_since=self.sim.now,
                unbound_since=self.sim.now,
            )
            deployment.replicas.append(replica)
            self.replicas[replica.id] = replica
            self.version += 1
            self.history.append(replica)
            self._scheduler().wanted(replica)
        if desired < len(deployment.replicas):
            for replica in self._scheduler().scale_down(deployment, len(deployment.replicas) - desired):
                self.remove(replica)

    def end_deployment(self, deployment: Deployment) -> None:
        """A deployment leaves, removing all of its replicas."""
        if deployment.ended:
            return
        for replica in list(deployment.replicas):
            self.remove(replica)
        deployment.ended = True
        self.deployments.remove(deployment)

    # Lifecycle.

    def assign(
        self,
        replica: Replica,
        on: kube.Cluster,
        pools: list[str],
        pins: list[list[kube.Node | None]] | None = None,
    ) -> None:
        """Place a Waiting replica on a cluster, each engine on a pool.

        Its pods appear on the cluster, pending, after the creation delay. pins
        are, for each engine, the node each of its pods is pinned to, or None
        to leave a pod free to bind to any node of its pool. A pod is pinned,
        and holds its node's GPUs, from now.
        """
        if replica.state != State.WAITING or replica.removed_at is not None:
            raise ValueError(f"can't assign replica {replica.id}, which is {replica.state} or removed")
        self._enter(replica, State.ASSIGNED)
        replica.cluster = on
        replica.pools = pools
        replica.assigned_at = self.sim.now
        replica.pods = []
        for e, engine_pods in enumerate(replica.deployment.shape.engine_pods()):
            for p, gpus in enumerate(engine_pods):
                pod = kube.Pod(
                    id=next(self._ids),
                    replica=replica.id,
                    pool=pools[e],
                    gpus=gpus,
                    priority=replica.deployment.priority,
                )
                replica.pods.append(pod)
                node = pins[e][p] if pins is not None else None
                if node is not None:
                    on.reserve(pod, node)
        pods = list(replica.pods)
        self.sim.after(self.config.creation_delay, lambda: on.add(pods))
        self.count("assignments")

    def recreate(self, replica: Replica, lost: list[kube.Pod], pins: list[kube.Node | None] | None = None) -> None:
        """Replace a replica's lost pods with new ones on the same pools, pending now.

        pins are the node each new pod is pinned to, in the order of lost, or
        None to leave it free to bind to any node of its pool.
        """
        if replica.cluster is None:
            raise ValueError(f"can't recreate pods of replica {replica.id}, which has no cluster")
        new = []
        for i, old in enumerate(lost):
            pod = kube.Pod(id=next(self._ids), replica=replica.id, pool=old.pool, gpus=old.gpus, priority=old.priority)
            node = pins[i] if pins is not None else None
            if node is not None:
                replica.cluster.reserve(pod, node)
            new.append(pod)
        replica.pods += new
        self.version += 1
        replica.cluster.add(new)

    def unassign(self, replica: Replica, cause: Cause) -> None:
        """Take a replica off its cluster, deleting its pods, and have it wait again."""
        self._stop(replica)
        if replica.cluster is not None:
            replica.cluster.delete(replica.pods)
        self._enter(replica, State.WAITING)
        replica.cause = cause
        replica.recovering = False
        replica.cluster = None
        replica.pools = []
        replica.pods = []
        replica.assigned_at = None
        self._scheduler().wanted(replica)

    def preempt(self, replica: Replica) -> None:
        """Drain a replica, then take it off its cluster and have it wait again.

        It keeps the GPUs its bound pods hold for the drain period. Its pending
        pods hold nothing, so they go at once.
        """
        if replica.cluster is None:
            raise ValueError(f"can't preempt replica {replica.id}, which has no cluster")
        self._stop(replica)
        self._enter(replica, State.DRAINING)
        unbound = [p for p in replica.pods if p.node is None]
        replica.cluster.delete(unbound)
        replica.pods = [p for p in replica.pods if p.node is not None]
        self.count("preemptions")
        self.sim.after(self.config.drain_period, lambda: self._drained(replica))

    def _drained(self, replica: Replica) -> None:
        """A preempted replica's drain period ended."""
        if replica.removed_at is not None:
            return
        self.unassign(replica, Cause.PREEMPTED)

    def remove(self, replica: Replica) -> None:
        """Remove a replica: it's no longer wanted."""
        self._stop(replica)
        if replica.cluster is not None:
            replica.cluster.delete(replica.pods)
        replica.removed_at = self.sim.now
        replica.deployment.replicas.remove(replica)
        del self.replicas[replica.id]
        self.version += 1
        self._scheduler().removed(replica)

    def _stop(self, replica: Replica) -> None:
        """Stop a replica serving or starting, if it is."""
        if replica.timer is not None:
            replica.timer.cancel()
            replica.timer = None
        if replica.state == State.SERVING:
            replica.waiting_since = self.sim.now
        if replica.state in (State.STARTING, State.SERVING):
            self._enter(replica, State.ASSIGNED)
        replica.serving_since = None

    def _enter(self, replica: Replica, state: State) -> None:
        """Move a replica to a state, accounting for the time it spends Waiting or Assigned."""
        if replica.state in UNBOUND and state not in UNBOUND:
            if replica.unbound_since is None:
                raise ValueError(f"replica {replica.id} is {replica.state} with no time it became so")
            replica.waited += self.sim.now - replica.unbound_since
            replica.unbound_since = None
        if replica.state not in UNBOUND and state in UNBOUND:
            replica.unbound_since = self.sim.now
        replica.state = state
        self.version += 1

    def _serve(self, replica: Replica) -> None:
        """A replica's cold start finished."""
        self._enter(replica, State.SERVING)
        replica.recovering = False
        replica.serving_since = self.sim.now
        if replica.first_served_at is None:
            replica.first_served_at = self.sim.now
        replica.timer = None
        if replica.deployment.work is not None:
            self._run_job(replica)

    def _run_job(self, replica: Replica) -> None:
        """Run a job's replica until its next checkpoint, or until it's done."""
        job = replica.deployment
        if job.work is None:
            raise ValueError(f"{job.name} isn't a job")
        step = min(self.config.checkpoint_interval, job.work - job.checkpointed)
        replica.timer = self.sim.after(step, lambda: self._checkpoint(replica, step))

    def _checkpoint(self, replica: Replica, step: float) -> None:
        """A job's replica ran step more seconds and checkpointed them, or finished."""
        job = replica.deployment
        job.checkpointed += step
        self.count("post_training_useful_gpu_seconds", step * job.shape.gpus())
        if job.work is not None and job.checkpointed >= job.work:
            self.count("jobs_completed")
            replica.timer = None
            self.end_deployment(job)
            return
        self._run_job(replica)

    # What the clusters tell the fleet.

    def bound(self, cluster: kube.Cluster, pods: list[kube.Pod]) -> None:  # noqa: ARG002  # The Listener protocol passes the cluster.
        """Start the cold start of each replica whose pods are now all bound."""
        for replica_id in dict.fromkeys(p.replica for p in pods):
            replica = self.replicas.get(replica_id)
            if replica is None or replica.state != State.ASSIGNED or not replica.bound():
                continue
            self._enter(replica, State.STARTING)
            if replica.first_bound_at is None:
                replica.first_bound_at = self.sim.now
            replica.timer = self.sim.after(replica.deployment.shape.cold_start, lambda r=replica: self._serve(r))

    def lost(self, cluster: kube.Cluster, pods: list[kube.Pod]) -> None:  # noqa: ARG002  # The Listener protocol passes the cluster.
        """Stop each replica that lost pods serving, and have the scheduler handle the loss."""
        for replica_id in dict.fromkeys(p.replica for p in pods):
            replica = self.replicas.get(replica_id)
            if replica is None:
                continue
            lost = [p for p in pods if p.replica == replica_id]
            replica.pods = [p for p in replica.pods if p not in lost]
            self.version += 1
            if replica.state == State.DRAINING:
                continue
            self._stop(replica)
            replica.cause = Cause.FAILURE
            replica.recovering = True
            self.count("failure_restarts")
            self._scheduler().pods_lost(replica, lost)

    def published(self, cluster: kube.Cluster, old: kube.ClusterView, new: kube.ClusterView) -> None:
        """Pass a cluster's new view to the scheduler."""
        self._scheduler().published(cluster, old, new)

    def scale_up_failed(self, cluster: kube.Cluster, pool: kube.Pool) -> None:
        """Pass a cluster's failure to grow a pool to the scheduler."""
        self.count("scale_up_failures")
        self._scheduler().scale_up_failed(cluster, pool)
