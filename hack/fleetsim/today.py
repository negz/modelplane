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

"""Variant A: Modelplane's scheduler today, one deployment at a time.

Each deployment reconciles on its own, as compose-model-deployment does, from
Crossplane's work queue: any change to an InferenceCluster or a ModelReplica
enqueues every deployment, since each requires them all, and a change to a
deployment enqueues it. A
reconcile builds the objects compose-model-deployment reads, an
InferenceCluster per cluster and a ModelReplica per placed replica, from what
the control plane would have observed, and hands them to the real
scheduling.schedule(). When it finishes, it deletes the replicas schedule()
dropped and creates a ModelReplica for each new candidate. Placement is
permanent: nothing preempts, corrects or moves a replica.

The fleet's Waiting replicas are a deployment's unmet demand. Modelplane has
no object for them, only spec.replicas, so a new candidate takes the oldest.
"""

import collections
import collections.abc
import dataclasses
import datetime
import json
import typing

from function import cel, name, scheduling
from models.ai.modelplane.inferencecluster import v1alpha1 as icv1alpha1
from models.ai.modelplane.modeldeployment import v1alpha1 as mdv1alpha1
from models.ai.modelplane.modelreplica import v1alpha1 as mrv1alpha1
from models.io.k8s.apimachinery.pkg.apis.meta import v1 as metav1

from hack.fleetsim import engine, fleet, kube, workload

# The wall clock time of the simulator's time zero, for the times the cluster
# agent publishes.
EPOCH = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

# Every pool's GPUs are DRA devices of one driver and DeviceClass, told apart
# by product name.
GPU_DRIVER = "gpu.nvidia.com"
GPU_DEVICE_CLASS = "gpu.nvidia.com"

# Labels and a condition compose-model-deployment's scheduler reads.
LABEL_DEPLOYMENT = "modelplane.ai/deployment"
LABEL_CLUSTER = "modelplane.ai/cluster"
LABEL_REPLICA_INDEX = "modelplane.ai/replica-index"
CONDITION_MODEL_PODS_SCHEDULED = "ModelPodsScheduled"

# Every member's container. The scheduler doesn't read it, but the schema
# requires one.
IMAGE = "vllm/vllm-openai:latest"


class _Program(cel.Program):
    """A compiled selector that remembers whether each device it's seen matches.

    Evaluating CEL with celpy is most of what a reconcile costs, and every
    reconcile matches the same few selectors against the same few devices.
    Whether a device matches depends only on the selector and the device, so
    remembering it changes nothing schedule() decides.
    """

    results: typing.ClassVar[dict[tuple[str, str], bool]] = {}

    def __init__(self, expr: str) -> None:
        """Compile expr."""
        super().__init__(expr)
        self.expr = expr

    def matches(self, device: dict) -> bool:
        """Whether the device matches, evaluated the first time this selector sees it."""
        key = (self.expr, json.dumps(device, sort_keys=True))
        if key not in self.results:
            self.results[key] = super().matches(device)
        return self.results[key]


# NOTE(negz): schedule() compiles its selectors with cel.Program, so replacing
# it is the only way to have it remember results. A run takes more than twice
# as long without it.
cel.Program = _Program  # ty: ignore[invalid-assignment]  # A subclass, replaced on purpose.


# What a ModelReplica's status says: whether its pods have scheduled, and its
# time on each pool.
_Status = tuple[bool, tuple[tuple[str, float], ...]]


@dataclasses.dataclass(frozen=True)
class Config:
    """How today's scheduler behaves."""

    # Reconciles running at once: Crossplane's --max-reconcile-rate.
    workers: int = 100
    # From a reconcile reading its snapshot to applying its result, during which
    # other deployments' reconciles can't see the replicas it creates.
    reconcile_duration: float = 3.0


class WorkQueue:
    """Crossplane's work queue of deployments to reconcile, and the workers that drain it.

    Like controller-runtime's queue, a deployment added while it's queued
    isn't queued twice, and one added while it's being reconciled is queued
    again once that reconcile ends. Workers take deployments oldest first.

    A reconcile is process(deployment), called when a worker takes it, which
    returns what to do when the reconcile ends, duration later.
    """

    def __init__(
        self,
        sim: engine.Sim,
        workers: int,
        duration: float,
        process: collections.abc.Callable[[fleet.Deployment], collections.abc.Callable[[], None]],
    ) -> None:
        """Run process on deployments as they're added, at most workers at a time."""
        self.sim = sim
        self.workers = workers
        self.duration = duration
        self.process = process
        self.queue: collections.deque[fleet.Deployment] = collections.deque()
        self.queued: set[fleet.Deployment] = set()
        self.running: set[fleet.Deployment] = set()
        # Deployments added while they were being reconciled.
        self.dirty: set[fleet.Deployment] = set()

    def add(self, deployment: fleet.Deployment) -> None:
        """Queue a deployment for a reconcile, unless it's queued already."""
        if deployment in self.running:
            self.dirty.add(deployment)
            return
        if deployment in self.queued:
            return
        self.queued.add(deployment)
        self.queue.append(deployment)
        self._dispatch()

    def _dispatch(self) -> None:
        """Start reconciles while there are deployments queued and workers free."""
        while self.queue and len(self.running) < self.workers:
            deployment = self.queue.popleft()
            self.queued.discard(deployment)
            self.running.add(deployment)
            finish = self.process(deployment)
            self.sim.after(self.duration, lambda d=deployment, f=finish: self._done(d, f))

    def _done(self, deployment: fleet.Deployment, finish: collections.abc.Callable[[], None]) -> None:
        """A reconcile ended: apply it, and queue its deployment again if it changed meanwhile."""
        self.running.discard(deployment)
        finish()
        if deployment in self.dirty:
            self.dirty.discard(deployment)
            self.add(deployment)
        self._dispatch()


class Today:
    """Variant A: every deployment schedules its own replicas with compose-model-deployment's scheduler."""

    def __init__(self, sim: engine.Sim, f: fleet.Fleet, config: Config) -> None:
        """Schedule f's replicas."""
        self.sim = sim
        self.fleet = f
        self.config = config
        self.queue = WorkQueue(sim, config.workers, config.reconcile_duration, self._reconcile)
        # The ModelReplica of each placed replica, without its status, by replica id.
        self.replicas: dict[int, mrv1alpha1.ModelReplica] = {}
        # Each placed replica's ModelReplica with its status, and what its status was built from.
        self.observed: dict[int, tuple[_Status, mrv1alpha1.ModelReplica]] = {}
        # Each cluster's InferenceCluster, and the view it was built from, by cluster name.
        self.clusters: dict[str, tuple[kube.ClusterView, icv1alpha1.InferenceCluster]] = {}

    # What the fleet tells the scheduler.

    def wanted(self, replica: fleet.Replica) -> None:
        """A deployment wants another replica, so it reconciles."""
        self.queue.add(replica.deployment)

    def scale_down(self, deployment: fleet.Deployment, n: int) -> list[fleet.Replica]:
        """Drop unmet demand now, newest first, and reconcile to drop placed replicas.

        Modelplane has no object for a replica it couldn't place, so lowering
        spec.replicas drops one at once. A placed replica goes only once a
        reconcile's schedule() drops it.
        """
        self.queue.add(deployment)
        waiting = sorted(
            (r for r in deployment.replicas if r.id not in self.replicas), key=lambda r: (-r.wanted_at, -r.id)
        )
        return waiting[:n]

    def removed(self, replica: fleet.Replica) -> None:
        """Forget a removed replica. Deleting its ModelReplica reconciles every deployment."""
        self.observed.pop(replica.id, None)
        if self.replicas.pop(replica.id, None) is not None:
            self._enqueue_all()

    def published(self, cluster: kube.Cluster, old: kube.ClusterView, new: kube.ClusterView) -> None:  # noqa: ARG002  # Any status change reconciles every deployment.
        """A cluster's status changed, so every deployment reconciles.

        A replica's status changes when its pods bind, which its cluster's
        status shows at the same time, so this covers ModelReplica status
        changes too.
        """
        if _status(old) != _status(new):
            self._enqueue_all()

    def pods_lost(self, replica: fleet.Replica, pods: list[kube.Pod]) -> None:
        """The cluster recreates a replica's lost pods on the same pools."""
        self.fleet.recreate(replica, pods)

    def scale_up_failed(self, cluster: kube.Cluster, pool: kube.Pool) -> None:
        """Nothing in Modelplane today reacts to a failed scale-up."""

    # Reconciles.

    def _enqueue_all(self) -> None:
        """Queue every deployment, as a change to a resource they all require does."""
        for d in self.fleet.deployments:
            self.queue.add(d)

    def _reconcile(self, deployment: fleet.Deployment) -> collections.abc.Callable[[], None]:
        """Schedule a deployment against a snapshot of the fleet, and return how to apply the result.

        schedule() keeps every placed replica, since no cluster or pool goes
        away, then adds or drops replicas to meet spec.replicas. So a
        deployment with as many placed replicas as it wants, or whose next
        replica no cluster's published capacity could hold, gets back what it
        has. That's settled without calling schedule(), which is most of what
        a run costs, but the reconcile still takes a worker for its duration.
        """
        if deployment.ended:
            return lambda: None
        self.fleet.count("reconciles")
        placed = {_name(self.replicas[r.id]): r for r in deployment.replicas if r.id in self.replicas}
        if len(placed) == deployment.desired or (
            len(placed) < deployment.desired and not self._could_place(deployment)
        ):
            return lambda: None
        observed = [self._observed(r) for r in self.fleet.replicas.values() if r.id in self.replicas]
        candidates = scheduling.schedule(self._deployment(deployment), self._clusters(), observed)
        keep = {name.replica(deployment.name, c) for c in candidates}
        drop = [r for n, r in placed.items() if n not in keep]
        new = [c for c in candidates if name.replica(deployment.name, c) not in placed]
        return lambda: self._finish(deployment, drop, new)

    def _could_place(self, deployment: fleet.Deployment) -> bool:
        """Whether some cluster's published capacity could hold another of a deployment's replicas.

        schedule() places pods against each pool's published free devices,
        plus the nodes it could add, less what it charges unsettled replicas.
        A replica it places has each engine on one pool with a node holding
        its largest pod and room in all for all its pods. So if no cluster's
        published capacity has that, schedule() places nothing.
        """
        shape = deployment.shape
        for c in self.fleet.clusters:
            pools = []
            for p in c.view.pools:
                if p.gpu_kind != shape.gpu_kind:
                    continue
                free = [f for _, f in p.free] + [p.gpus_per_node] * max(p.max_nodes - p.observed_nodes, 0)
                pools.append(free)
            if all(
                any(f and max(f) >= max(pods) and sum(f) >= sum(pods) for f in pools) for pods in shape.engine_pods()
            ):
                return True
        return False

    def _finish(self, deployment: fleet.Deployment, drop: list[fleet.Replica], new: list[scheduling.Candidate]) -> None:
        """Delete the replicas a reconcile dropped, and create one for each new candidate from unmet demand.

        Creating or deleting a ModelReplica reconciles every deployment.
        """
        if deployment.ended:
            return
        for replica in drop:
            if replica.removed_at is None:
                self.fleet.remove(replica)
        waiting = sorted(
            (r for r in deployment.replicas if r.id not in self.replicas), key=lambda r: (r.wanted_at, r.id)
        )
        clusters = {c.name: c for c in self.fleet.clusters}
        for candidate, replica in zip(new, waiting, strict=False):
            pools = [e.members[0].pool for e in candidate.engines]
            self.fleet.assign(replica, clusters[candidate.name], pools)
            self.replicas[replica.id] = _replica(deployment, candidate)
        if new:
            self._enqueue_all()

    # What a reconcile reads.

    def _deployment(self, deployment: fleet.Deployment) -> mdv1alpha1.ModelDeployment:
        """The ModelDeployment, whose engines select GPUs of its shape's kind."""
        selector = f'device.attributes["{GPU_DRIVER}"].productName == "{deployment.shape.gpu_kind}"'
        engines = [
            mdv1alpha1.Engine(
                name=e.name,
                copies=e.copies,
                members=[
                    mdv1alpha1.Member(
                        role=m.role,
                        worker=mdv1alpha1.Worker(nodes=m.pods) if m.role == workload.ROLE_WORKER else None,
                        nodeSelector=mdv1alpha1.NodeSelector(
                            devices=[
                                mdv1alpha1.Device(
                                    name="gpu", count=m.gpus, selectors=[mdv1alpha1.Selector(cel=selector)]
                                )
                            ]
                        ),
                        template=mdv1alpha1.Template(
                            spec=mdv1alpha1.Spec(containers=[mdv1alpha1.Container(name="engine", image=IMAGE)])
                        ),
                    )
                    for m in e.members
                ],
            )
            for e in deployment.shape.engines
        ]
        return mdv1alpha1.ModelDeployment(
            metadata=metav1.ObjectMeta(name=deployment.name),
            spec=mdv1alpha1.SpecModel2(
                replicas=deployment.desired,
                template=mdv1alpha1.TemplateModel1(spec=mdv1alpha1.SpecModel1(engines=engines)),
            ),
        )

    def _clusters(self) -> list[icv1alpha1.InferenceCluster]:
        """Every cluster's InferenceCluster, as of its published view."""
        out = []
        for c in self.fleet.clusters:
            cached = self.clusters.get(c.name)
            if cached is None or cached[0] is not c.view:
                cached = (c.view, self._cluster(c.name, c.view))
                self.clusters[c.name] = cached
            out.append(cached[1])
        return out

    def _cluster(self, cluster: str, view: kube.ClusterView) -> icv1alpha1.InferenceCluster:
        """A Ready InferenceCluster publishing the cluster agent's observation of each pool in view.

        The agent counts a node, ready or not, in observedNodes, and a ready
        one in the histogram. A pool's lastAllocationTime is the latest time
        the agent first saw a claim allocated there, which is when a pod last
        bound there.
        """
        pools = []
        for p in view.pools:
            histogram: dict[int, int] = {}
            for _, free in p.free:
                histogram[free] = histogram.get(free, 0) + 1
            pools.append(
                icv1alpha1.SchedulablePool(
                    name=p.name,
                    nodes=p.max_nodes,
                    observedNodes=p.observed_nodes,
                    devices=[
                        icv1alpha1.Device(
                            name="gpu",
                            claim="DRA",
                            driver=GPU_DRIVER,
                            deviceClassName=GPU_DEVICE_CLASS,
                            count=p.gpus_per_node,
                            attributes={"productName": icv1alpha1.Attributes(string=p.gpu_kind)},
                        )
                    ],
                    nodesByFreeDevices=[
                        icv1alpha1.NodesByFreeDevice(nodes=n, freeDevices={GPU_DEVICE_CLASS: free})
                        for free, n in sorted(histogram.items())
                    ],
                    lastAllocationTime=_time(p.last_bound) if p.last_bound is not None else None,
                )
            )
        return icv1alpha1.InferenceCluster(
            metadata=metav1.ObjectMeta(name=cluster),
            spec=icv1alpha1.Spec(
                cluster=icv1alpha1.Cluster(
                    source="Existing", existing=icv1alpha1.Existing(secretRef=icv1alpha1.SecretRef(name=cluster))
                ),
            ),
            status=icv1alpha1.Status(
                conditions=[
                    icv1alpha1.Condition(type="Ready", status="True", reason="Available", lastTransitionTime=_time(0))
                ],
                gateway=icv1alpha1.Gateway(address="10.0.0.1", hostname=f"{cluster}.gateway.modelplane.internal"),
                schedulablePools=pools,
            ),
        )

    def _observed(self, replica: fleet.Replica) -> mrv1alpha1.ModelReplica:
        """A placed replica's ModelReplica, with the status the cluster agent reported an observation lag ago.

        Its pods have scheduled once every one has bound. Its time on a pool
        is the latest its pods there bound, which is when the agent first saw
        their claims allocated.
        """
        if replica.cluster is None:
            raise ValueError(f"replica {replica.id} has no cluster")
        cutoff = self.sim.now - replica.cluster.config.observation_lag
        last: dict[str, float] = {}
        seen = 0
        for p in replica.pods:
            if p.bound_at is None or p.bound_at > cutoff:
                continue
            seen += 1
            last[p.pool] = max(last.get(p.pool, p.bound_at), p.bound_at)
        scheduled = seen == len(replica.pods)
        key: _Status = (scheduled, tuple(sorted(last.items())))
        cached = self.observed.get(replica.id)
        if cached is not None and cached[0] == key:
            return cached[1]
        observed = self.replicas[replica.id].model_copy(
            update={
                "status": mrv1alpha1.Status(
                    conditions=[
                        mrv1alpha1.Condition(
                            type=CONDITION_MODEL_PODS_SCHEDULED,
                            status="True" if scheduled else "False",
                            reason="AllPodsScheduled" if scheduled else "WaitingForPods",
                            lastTransitionTime=_time(0),
                        )
                    ],
                    pools=[mrv1alpha1.Pool(name=pool, lastAllocationTime=_time(t)) for pool, t in key[1]],
                )
            }
        )
        self.observed[replica.id] = (key, observed)
        return observed


def _status(view: kube.ClusterView) -> tuple:
    """What an InferenceCluster built from a view shows: each pool's free GPU histogram, node counts and last bind."""
    return tuple(
        (p.name, tuple(sorted(f for _, f in p.free)), p.observed_nodes, p.max_nodes, p.last_bound) for p in view.pools
    )


def _replica(deployment: fleet.Deployment, candidate: scheduling.Candidate) -> mrv1alpha1.ModelReplica:
    """The ModelReplica compose-model-deployment composes for a candidate, without its status."""
    engines = {e.name: e for e in deployment.shape.engines}
    return mrv1alpha1.ModelReplica(
        metadata=metav1.ObjectMeta(
            name=name.replica(deployment.name, candidate),
            labels={
                LABEL_DEPLOYMENT: deployment.name,
                LABEL_CLUSTER: candidate.name,
                LABEL_REPLICA_INDEX: str(candidate.index),
            },
        ),
        spec=mrv1alpha1.SpecModel1(
            clusterName=candidate.name,
            engines=[
                mrv1alpha1.Engine(
                    name=ep.name,
                    copies=engines[ep.name].copies,
                    members=[
                        mrv1alpha1.Member(
                            role=m.role,
                            worker=mrv1alpha1.Worker(nodes=m.pods) if m.role == workload.ROLE_WORKER else None,
                            nodePoolName=mp.pool,
                            deviceRequests=[
                                mrv1alpha1.DeviceRequest(
                                    name=r.name,
                                    deviceClassName=r.device_class_name,
                                    count=r.count,
                                    selectors=[mrv1alpha1.Selector(cel=c) for c in r.cel_selectors],
                                )
                                for r in mp.device_requests
                            ],
                            template=mrv1alpha1.Template(
                                spec=mrv1alpha1.Spec(containers=[mrv1alpha1.Container(name="engine", image=IMAGE)])
                            ),
                        )
                        for m, mp in zip(engines[ep.name].members, ep.members, strict=True)
                    ],
                )
                for ep in candidate.engines
            ],
        ),
    )


def _name(replica: mrv1alpha1.ModelReplica) -> str:
    """A ModelReplica's name, which _replica always sets."""
    if replica.metadata is None or replica.metadata.name is None:
        raise ValueError("ModelReplica has no name")
    return replica.metadata.name


def _time(t: float) -> datetime.datetime:
    """The wall clock time of simulator time t."""
    return EPOCH + datetime.timedelta(seconds=t)
