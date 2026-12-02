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

"""What a run measures: GPU use sampled over time, and replicas' waits at the end."""

import collections
import math

from hack.fleetsim import engine, fit, fleet, kube, workload

HOUR = 3600.0

# The category each replica state puts the GPUs its bound pods hold in.
CATEGORIES = {
    fleet.State.SERVING: "serving",
    fleet.State.STARTING: "loading",
    fleet.State.ASSIGNED: "stranded",
    fleet.State.DRAINING: "draining",
}

GPU_CATEGORIES = (
    "serving",
    "loading",
    "stranded",
    "draining",
    "idle",
    "idle_while_waiting",
    "idle_whole_replica",
)


class Sampler:
    """Samples how the fleet's ready GPUs are used every interval from start until end."""

    def __init__(self, sim: engine.Sim, f: fleet.Fleet, start: float, end: float, interval: float) -> None:
        """Take the first sample at start."""
        self.sim = sim
        self.fleet = f
        self.end = end
        self.interval = interval
        # GPU-seconds by category, and by the cause of loading.
        self.gpu_seconds: collections.defaultdict[str, float] = collections.defaultdict(float)
        self.loading_by_cause: collections.defaultdict[str, float] = collections.defaultdict(float)
        sim.at(start, self.sample)

    def sample(self) -> None:
        """Add interval seconds of how each ready GPU is used now, then sample again after interval."""
        if self.sim.now + self.interval < self.end:
            self.sim.after(self.interval, self.sample)
        for category, gpus in self.gpus().items():
            self.gpu_seconds[category] += gpus * self.interval
        for pod in (p for c in self.fleet.clusters for pool in c.pools.values() for n in pool.ready() for p in n.pods):
            replica = self.fleet.replicas[pod.replica]
            if replica.state == fleet.State.STARTING:
                self.loading_by_cause[replica.cause] += pod.gpus * self.interval

    def gpus(self) -> dict[str, int]:
        """How the fleet's ready GPUs are used now.

        Every ready GPU is serving, loading, stranded, draining or idle, by the
        state of the replica its pod belongs to. idle_while_waiting counts the
        free GPUs on each node that could host a pod of some Waiting replica
        of the node's GPU kind, or some pending pod of the node's pool. Free
        GPUs are neither allocated nor reserved. idle_whole_replica counts the
        free GPUs of the pools where some Waiting replica fits whole, now,
        against the live nodes.
        """
        waiting = [r for r in self.fleet.replicas.values() if r.state == fleet.State.WAITING]
        smallest_waiting: dict[str, int] = {}
        for replica in waiting:
            shape = replica.deployment.shape
            gpus = min(min(pods) for pods in shape.engine_pods())
            smallest_waiting[shape.gpu_kind] = min(gpus, smallest_waiting.get(shape.gpu_kind, gpus))
        smallest_pending: dict[tuple[str, str], int] = {}
        for c in self.fleet.clusters:
            for pod in c.pending:
                if pod.pin is None:
                    key = (c.name, pod.pool)
                    smallest_pending[key] = min(pod.gpus, smallest_pending.get(key, pod.gpus))

        used = dict.fromkeys(GPU_CATEGORIES, 0)
        for c in self.fleet.clusters:
            for pool in c.pools.values():
                for node in pool.ready():
                    for pod in node.pods:
                        used[CATEGORIES[self.fleet.replicas[pod.replica].state]] += pod.gpus
                    used["idle"] += node.gpus - node.allocated
                    free = node.free()
                    eligible = min(
                        smallest_waiting.get(pool.gpu_kind, math.inf),
                        smallest_pending.get((c.name, pool.name), math.inf),
                    )
                    if free > 0 and free >= eligible:
                        used["idle_while_waiting"] += free
            used["idle_whole_replica"] += _whole_replica_free(c, {r.deployment.shape for r in waiting})
        return used


def _whole_replica_free(c: kube.Cluster, shapes: set[workload.Shape]) -> int:
    """The free GPUs of a cluster's pools that some replica of one of shapes fits on whole, now."""
    pools: set[str] = set()
    for shape in shapes:
        free = {p.name: [max(n.free(), 0) for n in p.ready()] for p in c.pools.values() if p.gpu_kind == shape.gpu_kind}
        result = fit.place_replica(free, shape.engine_pods(), fit.NodeChoice.MOST_ALLOCATED, largest_first=True)
        if result is not None:
            pools |= {pool for pool, _ in result[0]}
    return sum(max(n.free(), 0) for pool in pools for n in c.pools[pool].ready())


def summarize(f: fleet.Fleet, sampler: Sampler, start: float, end: float) -> dict[str, float]:
    """A run's metrics, from its sampler, its fleet's counters, and its replicas as they are at end.

    Time to first serving is measured for replicas wanted from start on, and
    its percentiles are of those that served. Never served counts every
    replica there at end that has never served, and removed unserved those
    wanted from start on that were removed before they served.
    """
    out: dict[str, float] = {}
    for category in GPU_CATEGORIES:
        out[f"gpu_hours_{category}"] = sampler.gpu_seconds[category] / HOUR
    for cause in fleet.Cause:
        out[f"loading_gpu_hours_{cause}"] = sampler.loading_by_cause[cause] / HOUR

    for priority, name in workload.PRIORITY_CLASSES.items():
        replicas = [r for r in f.history if r.deployment.priority == priority and r.wanted_at >= start]
        waits = sorted((r.first_served_at - r.wanted_at) / 60 for r in replicas if r.first_served_at is not None)
        for q in (50, 90, 99):
            out[f"serve_minutes_p{q}_{name}"] = _percentile(waits, q)
        out[f"serve_minutes_max_{name}"] = waits[-1] if waits else math.nan
        out[f"never_served_{name}"] = sum(
            1 for r in f.replicas.values() if r.deployment.priority == priority and r.first_served_at is None
        )
        out[f"removed_unserved_{name}"] = sum(
            1 for r in replicas if r.first_served_at is None and r.removed_at is not None
        )

    def wait(r: fleet.Replica) -> float:
        served = r.first_served_at if r.first_served_at is not None else r.removed_at
        return (served if served is not None else end) - r.wanted_at

    out["longest_wait_hours"] = max((wait(r) for r in f.history), default=0.0) / HOUR
    out["waiting_over_1h_at_end"] = sum(
        1 for r in f.replicas.values() if r.state != fleet.State.SERVING and end - r.waiting_since > HOUR
    )

    for counter in (
        "preemptions",
        "corrections",
        "withdrawals",
        "failure_restarts",
        "scale_up_failures",
        "jobs_completed",
        "reconciles",
        "passes",
        "assignments",
        "admission_attempts",
        "admission_refusals",
    ):
        out[counter] = f.counters[counter]
    out["post_training_useful_gpu_hours"] = f.counters["post_training_useful_gpu_seconds"] / HOUR
    return out


def _percentile(values: list[float], q: int) -> float:
    """The nearest-rank qth percentile of sorted values, or NaN if there are none."""
    if not values:
        return math.nan
    return values[max(math.ceil(q / 100 * len(values)) - 1, 0)]
