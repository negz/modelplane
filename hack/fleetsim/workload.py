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

"""What runs on the fleet: replica shapes, and the demand a run generates.

A run's demand is generated up front from its own random stream, before any
scheduler runs, so every variant sees exactly the same deployments, replica
counts and post-training jobs for a given seed.
"""

import dataclasses
import math
import random
import typing

HOUR = 3600.0
DAY = 24 * HOUR

H100 = "H100"
L4 = "L4"

PRODUCTION = 1000
STANDARD = 500
DEV = 100
POST_TRAINING = 10

PRIORITY_CLASSES = {PRODUCTION: "production", STANDARD: "standard", DEV: "dev", POST_TRAINING: "post-training"}

# A member's role, as a ModelDeployment names it.
Role = typing.Literal["Standalone", "Leader", "Worker"]
ROLE_STANDALONE: Role = "Standalone"
ROLE_LEADER: Role = "Leader"
ROLE_WORKER: Role = "Worker"


@dataclasses.dataclass(frozen=True)
class Member:
    """A Standalone or Leader member is one pod. A Worker member is pods pods."""

    role: Role
    pods: int
    gpus: int


@dataclasses.dataclass(frozen=True)
class Engine:
    """An engine runs copies copies of its members, all on one pool."""

    name: str
    copies: int
    members: tuple[Member, ...]

    def pods(self) -> list[int]:
        """The GPUs each of the engine's pods claims, copy by copy, member by member."""
        return [m.gpus for _ in range(self.copies) for m in self.members for _ in range(m.pods)]


@dataclasses.dataclass(frozen=True)
class Shape:
    """What one replica runs: its engines, all of one GPU kind, all on one cluster."""

    name: str
    gpu_kind: str
    engines: tuple[Engine, ...]
    # Seconds from a replica's last pod binding to it serving.
    cold_start: float

    def engine_pods(self) -> list[list[int]]:
        """Each engine's pods, as fit.place_replica takes them."""
        return [e.pods() for e in self.engines]

    def gpus(self) -> int:
        """The GPUs one replica claims."""
        return sum(sum(e.pods()) for e in self.engines)


def small(kind: str, copies: int) -> Shape:
    """copies one-GPU pods."""
    member = Member(role=ROLE_STANDALONE, pods=1, gpus=1)
    return Shape(name="small", gpu_kind=kind, engines=(Engine("main", copies, (member,)),), cold_start=3 * 60)


def medium(kind: str, gpus: int) -> Shape:
    """One pod of gpus GPUs."""
    member = Member(role=ROLE_STANDALONE, pods=1, gpus=gpus)
    return Shape(name="medium", gpu_kind=kind, engines=(Engine("main", 1, (member,)),), cold_start=6 * 60)


def large(kind: str) -> Shape:
    """One whole-node pod of 8 GPUs."""
    member = Member(role=ROLE_STANDALONE, pods=1, gpus=8)
    return Shape(name="large", gpu_kind=kind, engines=(Engine("main", 1, (member,)),), cold_start=15 * 60)


def multi_node(kind: str) -> Shape:
    """A leader and one worker, each a whole-node pod of 8 GPUs."""
    members = (Member(role=ROLE_LEADER, pods=1, gpus=8), Member(role=ROLE_WORKER, pods=1, gpus=8))
    return Shape(name="multi-node", gpu_kind=kind, engines=(Engine("main", 1, members),), cold_start=25 * 60)


def prefill_decode(kind: str) -> Shape:
    """Three one-GPU prefill pods and two two-GPU decode pods."""
    prefill = Engine("prefill", 3, (Member(role=ROLE_STANDALONE, pods=1, gpus=1),))
    decode = Engine("decode", 2, (Member(role=ROLE_STANDALONE, pods=1, gpus=2),))
    return Shape(name="prefill-decode", gpu_kind=kind, engines=(prefill, decode), cold_start=6 * 60)


def post_training(kind: str, pods: int) -> Shape:
    """A gang of pods whole-node pods of 8 GPUs: a leader, and workers for the rest."""
    if pods == 1:
        members: tuple[Member, ...] = (Member(role=ROLE_STANDALONE, pods=1, gpus=8),)
    else:
        members = (Member(role=ROLE_LEADER, pods=1, gpus=8), Member(role=ROLE_WORKER, pods=pods - 1, gpus=8))
    return Shape(name="post-training", gpu_kind=kind, engines=(Engine("trainer", 1, members),), cold_start=10 * 60)


@dataclasses.dataclass(frozen=True)
class CatalogEntry:
    """A kind of replica a deployment can have. A deployment picks entries by weight, then a variant uniformly."""

    weight: float
    variants: tuple[Shape, ...]


# Whole-node shapes need 8-GPU nodes, so only H100 pools can run them.
CATALOG: dict[str, tuple[CatalogEntry, ...]] = {
    H100: (
        CatalogEntry(0.2, tuple(small(H100, c) for c in (1, 2, 3, 4))),
        CatalogEntry(0.25, (medium(H100, 2), medium(H100, 4))),
        CatalogEntry(0.25, (large(H100),)),
        CatalogEntry(0.1, (multi_node(H100),)),
        CatalogEntry(0.2, (prefill_decode(H100),)),
    ),
    L4: (
        CatalogEntry(0.4, tuple(small(L4, c) for c in (1, 2, 3, 4))),
        CatalogEntry(0.35, (medium(L4, 2), medium(L4, 4))),
        CatalogEntry(0.25, (prefill_decode(L4),)),
    ),
}


def mean_gpus_per_replica(catalog: tuple[CatalogEntry, ...]) -> float:
    """The GPUs a replica of a deployment drawn from catalog claims, on average."""
    total = sum(e.weight for e in catalog)
    return sum(e.weight / total * sum(s.gpus() for s in e.variants) / len(e.variants) for e in catalog)


@dataclasses.dataclass(frozen=True)
class Demand:
    """The parameters a run's demand is generated from."""

    # Steady-state requested GPUs of each kind at the daily peak, over that
    # kind's GPUs at max nodes.
    oversubscription: float = 1.5
    # How far serving demand falls from its daily peak to its trough, as a
    # fraction of the peak.
    diurnal_amplitude: float = 0.4
    # The time of day demand peaks. The trough is twelve hours later.
    diurnal_peak: float = 15 * HOUR
    mean_lifetime: float = DAY
    # Deployments of each priority class, by weight.
    priorities: tuple[tuple[int, float], ...] = ((PRODUCTION, 0.3), (STANDARD, 0.4), (DEV, 0.3))
    # A deployment's base replicas start uniformly from 1 to this, then
    # random-walk between 1 and twice the starting count less one, whose
    # uniform stationary distribution has the starting count as its mean. Its
    # desired replicas are its base replicas scaled by the daily cycle.
    max_initial_replicas: int = 4
    mean_walk_interval: float = 4 * HOUR
    # Deployments alive at the start arrive over this long, rather than all at once.
    initial_ramp: float = HOUR
    # Mean seconds between post-training job arrivals, or None for no jobs.
    post_training_interval: float | None = None
    post_training_pods: tuple[int, int] = (1, 8)
    post_training_work: tuple[float, float] = (2 * HOUR, 12 * HOUR)


@dataclasses.dataclass(frozen=True)
class DeploymentPlan:
    """A deployment: when it arrives and leaves, and its desired replicas over that time."""

    name: str
    priority: int
    shape: Shape
    arrival: float
    end: float
    # (time, desired replicas), the first at arrival.
    desired: tuple[tuple[float, int], ...]


@dataclasses.dataclass(frozen=True)
class JobPlan:
    """A post-training job: one replica that leaves once it has run for work seconds."""

    name: str
    shape: Shape
    arrival: float
    work: float


def generate(
    demand: Demand, gpus_by_kind: dict[str, int], horizon: float, rng: random.Random
) -> tuple[list[DeploymentPlan], list[JobPlan]]:
    """Generate every deployment and job that arrives before horizon.

    gpus_by_kind is the fleet's GPUs of each kind at max nodes. Each kind's
    deployments arrive as a Poisson process at the rate that, by Little's law,
    requests demand.oversubscription times those GPUs in steady state at the
    daily peak. The deployments alive at the start are drawn from that steady
    state.

    A deployment's desired replicas are its base replicas times the daily
    factor, rounded down after adding an offset drawn once per deployment from
    0 to 1. That rounding has the scaled count as its mean, so the fleet's
    demand follows the cycle though most deployments have few replicas. A
    deployment may want none at the trough. Desired replicas are recomputed
    every 15 minutes and at each step of the base walk.
    """
    mean_replicas = (1 + demand.max_initial_replicas) / 2
    deployments: list[DeploymentPlan] = []
    for kind, gpus in sorted(gpus_by_kind.items()):
        catalog = CATALOG[kind]
        per_deployment = mean_replicas * mean_gpus_per_replica(catalog)
        rate = demand.oversubscription * gpus / (demand.mean_lifetime * per_deployment)

        # A Poisson process over one mean lifetime has as many arrivals as a
        # steady state has deployments alive. Lifetimes are exponential, so a
        # live deployment's remaining lifetime is distributed like a new one's.
        arrivals = [rng.uniform(0, demand.initial_ramp) for _ in _poisson_times(rate, demand.mean_lifetime, rng)]
        arrivals += _poisson_times(rate, horizon, rng)
        for arrival in sorted(arrivals):
            entry = rng.choices(catalog, weights=[e.weight for e in catalog])[0]
            shape = rng.choice(entry.variants)
            priority = rng.choices([p for p, _ in demand.priorities], weights=[w for _, w in demand.priorities])[0]
            end = arrival + rng.expovariate(1 / demand.mean_lifetime)
            initial = rng.randint(1, demand.max_initial_replicas)
            base = [(arrival, initial)]
            t = arrival + rng.expovariate(1 / demand.mean_walk_interval)
            while t < min(end, horizon):
                step = rng.choice((-1, 0, 1))
                base.append((t, min(max(base[-1][1] + step, 1), 2 * initial - 1)))
                t += rng.expovariate(1 / demand.mean_walk_interval)
            offset = rng.random()
            times = sorted({t for t, _ in base} | set(_grid(arrival, min(end, horizon), 15 * 60)))
            desired: list[tuple[float, int]] = []
            for t in times:
                count = next(n for start, n in reversed(base) if start <= t)
                scaled = math.floor(count * daily(demand, t) + offset)
                if not desired or desired[-1][1] != scaled:
                    desired.append((t, scaled))
            name = f"{kind.lower()}-{len(deployments)}"
            deployments.append(DeploymentPlan(name, priority, shape, arrival, end, tuple(desired)))

    jobs: list[JobPlan] = []
    if demand.post_training_interval is not None:
        for arrival in _poisson_times(1 / demand.post_training_interval, horizon, rng):
            shape = post_training(H100, rng.randint(*demand.post_training_pods))
            work = rng.uniform(*demand.post_training_work)
            jobs.append(JobPlan(f"job-{len(jobs)}", shape, arrival, work))
    return deployments, jobs


def daily(demand: Demand, t: float) -> float:
    """The daily factor serving demand is scaled by at time t: 1 at the peak, 1 - amplitude at the trough."""
    return 1 - demand.diurnal_amplitude * (1 - math.cos(2 * math.pi * (t - demand.diurnal_peak) / DAY)) / 2


def _grid(start: float, end: float, step: float) -> list[float]:
    """The multiples of step from start, inclusive, to end, exclusive."""
    first = math.ceil(start / step) * step
    return [first + i * step for i in range(max(math.ceil((end - first) / step), 0))]


def _poisson_times(rate: float, horizon: float, rng: random.Random) -> list[float]:
    """The arrival times of a Poisson process of rate per second, from zero to horizon."""
    times = []
    t = rng.expovariate(rate)
    while t < horizon:
        times.append(t)
        t += rng.expovariate(rate)
    return times
