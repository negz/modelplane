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

"""One Kubernetes cluster: its nodes, its scheduler, its autoscaler, and the status it publishes.

A cluster knows nothing about replicas or fleet schedulers. It binds the pods
it's given, tells its Listener what happened to them, and publishes a view of
its pools that lags its live state.
"""

import dataclasses
import enum
import typing

from hack.fleetsim import engine, fit


class NodeState(enum.StrEnum):
    """Whether a node can run pods."""

    PROVISIONING = "Provisioning"
    READY = "Ready"
    FAILED = "Failed"


@dataclasses.dataclass(eq=False)
class Pod:
    """A pod claiming gpus GPUs on a node of one pool."""

    id: int
    # The id of the replica the pod belongs to. A gang is a replica's pods.
    replica: int
    pool: str
    gpus: int
    # The priority of the pod's replica. With pod_priority, it orders binding.
    priority: int = 0
    # The node a pod may bind only to, holding its GPUs there until it does.
    pin: "Node | None" = None
    node: "Node | None" = None
    bound_at: float | None = None
    deleted: bool = False


@dataclasses.dataclass(eq=False)
class Node:
    """A node of gpus GPUs."""

    name: str
    # The node's position in its pool. Node failures are generated per slot.
    slot: int
    gpus: int
    state: NodeState
    # GPUs held by pods bound here.
    allocated: int = 0
    # GPUs held for pods pinned here that haven't bound yet.
    reserved: int = 0
    pods: list[Pod] = dataclasses.field(default_factory=list)
    pinned: list[Pod] = dataclasses.field(default_factory=list)
    # When the node last had nothing bound or reserved on it, or None if it has.
    empty_since: float | None = None

    def free(self) -> int:
        """GPUs neither allocated nor reserved.

        Negative while a pod is pinned to GPUs that pods being drained still
        hold.
        """
        return self.gpus - self.allocated - self.reserved


@dataclasses.dataclass(eq=False)
class Pool:
    """Nodes of one GPU kind. Autoscaled when max_nodes exceeds min_nodes."""

    name: str
    gpu_kind: str
    gpus_per_node: int
    min_nodes: int
    max_nodes: int
    nodes: list[Node] = dataclasses.field(default_factory=list)
    # The most nodes the cloud can supply the pool right now.
    obtainable: int = 0
    # The autoscaler won't try to grow the pool again until then.
    backoff_until: float = 0.0
    # When a pod last bound to one of the pool's nodes, or None if none has.
    last_bound: float | None = None

    def autoscaled(self) -> bool:
        """Whether the autoscaler manages the pool's node count."""
        return self.max_nodes > self.min_nodes

    def ready(self) -> list[Node]:
        """The pool's ready nodes, in slot order."""
        return [n for n in self.nodes if n.state == NodeState.READY]


@dataclasses.dataclass(frozen=True)
class PoolView:
    """A pool as its cluster published it."""

    name: str
    gpu_kind: str
    gpus_per_node: int
    max_nodes: int
    # Nodes the pool has, ready or not.
    observed_nodes: int
    # (name, free GPUs) of each ready node, in slot order. Never negative.
    free: tuple[tuple[str, int], ...]
    # Pods holding GPUs on the pool's ready nodes, bound or pinned, by id, and
    # the node each is on. Modelplane's cluster agent doesn't publish this
    # today, only a histogram of free devices.
    held: dict[int, str]
    # When a pod last bound to one of the pool's nodes, or None if none has.
    last_bound: float | None


@dataclasses.dataclass(frozen=True)
class ClusterView:
    """A cluster's pools as they were at time."""

    time: float
    pools: tuple[PoolView, ...]


class Listener(typing.Protocol):
    """What a cluster tells about its pods and pools."""

    def bound(self, cluster: "Cluster", pods: list[Pod]) -> None:
        """Pods bound to nodes."""
        ...

    def lost(self, cluster: "Cluster", pods: list[Pod]) -> None:
        """Pods were deleted because their node failed."""
        ...

    def published(self, cluster: "Cluster", old: ClusterView, new: ClusterView) -> None:
        """The cluster's published view changed."""
        ...

    def scale_up_failed(self, cluster: "Cluster", pool: Pool) -> None:
        """The autoscaler couldn't get the nodes it asked for, and the failure became observable."""
        ...


@dataclasses.dataclass(frozen=True)
class Config:
    """How a cluster behaves."""

    node_choice: fit.NodeChoice = fit.NodeChoice.LEAST_ALLOCATED
    # Bind a replica's pending pods all at once or not at all.
    gang: bool = False
    # Bind pending pods highest priority first, then oldest first, rather than
    # oldest first. Priority orders binding only: as with preemptionPolicy
    # Never, the cluster never preempts a pod to bind another.
    pod_priority: bool = False
    bind_delay: float = 1.0
    observation_lag: float = 15.0
    provision_delay: float = 8 * 60.0
    scale_up_backoff: float = 5 * 60.0
    scale_up_failure_delay: float = 30.0
    scale_down_idle: float = 15 * 60.0
    autoscaler_interval: float = 10.0
    scale_down_interval: float = 60.0


class Cluster:
    """A cluster's live state, its scheduler and its autoscaler."""

    def __init__(self, sim: engine.Sim, name: str, pools: list[Pool], config: Config, listener: Listener) -> None:
        """Start with every pool at its initial node count, ready, and publish that with no lag."""
        self.sim = sim
        self.name = name
        self.pools = {p.name: p for p in pools}
        self.config = config
        self.listener = listener
        # Pods that have appeared on the cluster but haven't bound, oldest first.
        self.pending: list[Pod] = []
        self._binding: engine.Event | None = None
        self._scanning: engine.Event | None = None
        self._snapshotting: engine.Event | None = None
        for pool in pools:
            for node in pool.nodes:
                node.empty_since = sim.now
        self.view = self._snapshot()
        if any(p.autoscaled() for p in pools):
            sim.after(config.scale_down_interval, self._scale_down)

    # Pods.

    def reserve(self, pod: Pod, node: Node) -> None:
        """Pin a pod to a node, holding its GPUs there until it binds."""
        pod.pin = node
        node.pinned.append(pod)
        node.reserved += pod.gpus
        node.empty_since = None
        self._changed()

    def add(self, pods: list[Pod]) -> None:
        """Pods appear on the cluster, pending. Pods deleted before they appeared are skipped."""
        for pod in pods:
            if pod.deleted:
                continue
            self.pending.append(pod)
        self._kick()

    def delete(self, pods: list[Pod]) -> None:
        """Delete pods, freeing whatever they hold."""
        for pod in pods:
            if pod.deleted:
                continue
            pod.deleted = True
            if pod.node is not None:
                pod.node.pods.remove(pod)
                pod.node.allocated -= pod.gpus
                self._maybe_empty(pod.node)
            elif pod.pin is not None:
                pod.pin.pinned.remove(pod)
                pod.pin.reserved -= pod.gpus
                self._maybe_empty(pod.pin)
            if pod.node is None and pod in self.pending:
                self.pending.remove(pod)
        self._changed()
        self._kick()

    def _bindable(self, pod: Pod, free: dict[Node, int]) -> Node | None:
        """The node a pending pod binds to now, given each node's free GPUs, or None."""
        if pod.pin is not None:
            # The pod's own reservation is part of its node's reserved GPUs, so
            # it fits once nothing on the node is overcommitted.
            node = pod.pin
            return node if node.state == NodeState.READY and free[node] >= 0 else None
        ready = self.pools[pod.pool].ready()
        i = fit.choose([free[n] for n in ready], pod.gpus, self.config.node_choice)
        return None if i is None else ready[i]

    def _kick(self) -> None:
        """Bind pending pods, one each bind_delay, until none can bind."""
        if self._binding is None and self.pending:
            self._binding = self.sim.after(self.config.bind_delay, self._bind)

    def _bind(self) -> None:
        """Bind the first pending pod that fits, or with gang set the first replica's pods that all fit.

        Pods come oldest first, or with pod_priority highest priority first,
        then oldest first.
        """
        self._binding = None
        free = {n: n.free() for p in self.pools.values() for n in p.nodes}
        # Sorting is stable, so pods of one priority stay oldest first.
        pending = sorted(self.pending, key=lambda p: -p.priority) if self.config.pod_priority else self.pending
        bound: list[Pod] = []
        if self.config.gang:
            gangs: dict[int, list[Pod]] = {}
            for pod in pending:
                gangs.setdefault(pod.replica, []).append(pod)
            for pods in gangs.values():
                trial = dict(free)
                nodes = []
                for pod in pods:
                    node = self._bindable(pod, trial)
                    if node is None:
                        break
                    if pod.pin is None:
                        trial[node] -= pod.gpus
                    nodes.append(node)
                else:
                    bound = [self._bind_pod(pod, node) for pod, node in zip(pods, nodes, strict=True)]
                    break
        else:
            for pod in pending:
                node = self._bindable(pod, free)
                if node is not None:
                    bound = [self._bind_pod(pod, node)]
                    break

        if not bound:
            self._kick_autoscaler()
            return
        self._changed()
        self._kick()
        self.listener.bound(self, bound)

    def _bind_pod(self, pod: Pod, node: Node) -> Pod:
        """Bind a pending pod to a node."""
        self.pending.remove(pod)
        if pod.pin is not None:
            node.pinned.remove(pod)
            node.reserved -= pod.gpus
        pod.node = node
        pod.bound_at = self.sim.now
        self.pools[pod.pool].last_bound = self.sim.now
        node.pods.append(pod)
        node.allocated += pod.gpus
        node.empty_since = None
        return pod

    def _maybe_empty(self, node: Node) -> None:
        """Note when a node last became empty, for scale-down."""
        if node.allocated == 0 and node.reserved == 0 and node.empty_since is None:
            node.empty_since = self.sim.now

    # Autoscaler.

    def _kick_autoscaler(self) -> None:
        """Have the autoscaler look at pending pods after its interval, unless it's going to already."""
        if self._scanning is None:
            self._scanning = self.sim.after(self.config.autoscaler_interval, self._scale_up)

    def _scale_up(self) -> None:
        """Grow each autoscaled pool by the nodes its unschedulable pending pods need.

        Like cluster-autoscaler, it first counts the room on nodes that are
        already provisioning, then bin-packs the pods that still don't fit onto
        new empty nodes, up to max_nodes. A pool that recently failed to grow
        is left alone until its backoff ends. Pods pinned to a node wait for
        it, and never trigger a scale-up.
        """
        self._scanning = None
        pending = False
        for pool in self.pools.values():
            if not pool.autoscaled():
                continue
            pods = [p for p in self.pending if p.pool == pool.name and p.pin is None]
            if not pods:
                continue
            pending = True
            if self.sim.now < pool.backoff_until:
                continue
            room = [max(n.free(), 0) for n in pool.nodes if n.state != NodeState.FAILED]
            new: list[int] = []
            for gpus in sorted((p.gpus for p in pods), reverse=True):
                i = next((i for i, f in enumerate(room) if f >= gpus), None)
                if i is not None:
                    room[i] -= gpus
                    continue
                i = next((i for i, f in enumerate(new) if f >= gpus), None)
                if i is None:
                    new.append(pool.gpus_per_node)
                    i = len(new) - 1
                new[i] -= gpus
            want = min(len(new), pool.max_nodes - len(pool.nodes))
            if want <= 0:
                continue
            got = min(want, max(pool.obtainable - len(pool.nodes), 0))
            for _ in range(got):
                self._provision(pool)
            if got > 0:
                self._changed()
            if got < want:
                pool.backoff_until = self.sim.now + self.config.scale_up_backoff
                self.sim.after(
                    self.config.scale_up_failure_delay, lambda p=pool: self.listener.scale_up_failed(self, p)
                )
        # Like cluster-autoscaler, keep looking while pods are pending, in case
        # the nodes coming don't bind them or a backoff ends.
        if pending:
            self._kick_autoscaler()

    def _provision(self, pool: Pool) -> None:
        """Add a node to the lowest free slot of a pool. It becomes ready after the provisioning delay."""
        used = {n.slot for n in pool.nodes}
        slot = next(s for s in range(pool.max_nodes) if s not in used)
        node = Node(
            name=f"{self.name}/{pool.name}/{slot}", slot=slot, gpus=pool.gpus_per_node, state=NodeState.PROVISIONING
        )
        pool.nodes.append(node)
        pool.nodes.sort(key=lambda n: n.slot)
        self.sim.after(self.config.provision_delay, lambda: self._ready(node))

    def _ready(self, node: Node) -> None:
        """A provisioned or repaired node becomes ready, empty."""
        node.state = NodeState.READY
        node.empty_since = self.sim.now
        self._changed()
        self._kick()

    def _scale_down(self) -> None:
        """Remove nodes that have been empty for scale_down_idle, down to each pool's min_nodes."""
        self.sim.after(self.config.scale_down_interval, self._scale_down)
        changed = False
        for pool in self.pools.values():
            if not pool.autoscaled():
                continue
            idle = [
                n
                for n in pool.nodes
                if n.state == NodeState.READY
                and n.empty_since is not None
                and self.sim.now - n.empty_since >= self.config.scale_down_idle
            ]
            for node in sorted(idle, key=lambda n: -n.slot)[: len(pool.nodes) - pool.min_nodes]:
                pool.nodes.remove(node)
                changed = True
        if changed:
            self._changed()

    def set_obtainable(self, pool: str, nodes: int) -> None:
        """Set the most nodes the cloud can supply a pool from now on."""
        self.pools[pool].obtainable = nodes

    # Failures.

    def fail(self, pool: str, slot: int, repair: float) -> None:
        """Fail the ready node in a pool's slot, if it has one, losing its pods. It's repaired after repair seconds."""
        node = next((n for n in self.pools[pool].nodes if n.slot == slot), None)
        if node is None or node.state != NodeState.READY:
            return
        lost = node.pods + node.pinned
        for pod in lost:
            pod.deleted = True
        self.pending = [p for p in self.pending if not p.deleted]
        node.pods, node.pinned = [], []
        node.allocated, node.reserved = 0, 0
        node.state = NodeState.FAILED
        node.empty_since = None
        self.sim.after(repair, lambda: self._ready(node))
        self._changed()
        if lost:
            self.listener.lost(self, lost)

    # Publishing.

    def _changed(self) -> None:
        """Publish the cluster's state once everything happening now has happened."""
        if self._snapshotting is None:
            self._snapshotting = self.sim.after(0, self._publish)

    def _publish(self) -> None:
        """Take a snapshot now and deliver it observation_lag later."""
        self._snapshotting = None
        view = self._snapshot()
        self.sim.after(self.config.observation_lag, lambda: self._deliver(view))

    def _deliver(self, view: ClusterView) -> None:
        """Make view the cluster's published view."""
        old, self.view = self.view, view
        self.listener.published(self, old, view)

    def _snapshot(self) -> ClusterView:
        """The cluster's pools as they are now."""
        pools = []
        for pool in self.pools.values():
            ready = pool.ready()
            pools.append(
                PoolView(
                    name=pool.name,
                    gpu_kind=pool.gpu_kind,
                    gpus_per_node=pool.gpus_per_node,
                    max_nodes=pool.max_nodes,
                    observed_nodes=len(pool.nodes),
                    free=tuple((n.name, max(n.free(), 0)) for n in ready),
                    held={p.id: n.name for n in ready for p in n.pods + n.pinned},
                    last_bound=pool.last_bound,
                )
            )
        return ClusterView(time=self.sim.now, pools=tuple(pools))
