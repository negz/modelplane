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

"""The fleets and conditions a run can simulate."""

import dataclasses
import math
import random

from hack.fleetsim import workload

HOUR = workload.HOUR
DAY = workload.DAY


@dataclasses.dataclass(frozen=True)
class PoolSpec:
    """A pool. It's autoscaled between min_nodes and max_nodes if they differ, else fixed at max_nodes."""

    name: str
    gpu_kind: str
    gpus_per_node: int
    max_nodes: int
    min_nodes: int


@dataclasses.dataclass(frozen=True)
class ClusterSpec:
    """A cluster."""

    name: str
    pools: tuple[PoolSpec, ...]


@dataclasses.dataclass(frozen=True)
class Scenario:
    """A fleet, the demand on it, and what goes wrong."""

    name: str
    clusters: tuple[ClusterSpec, ...]
    demand: workload.Demand
    # Autoscaled pools run out of cloud capacity from time to time.
    stockouts: bool = False
    # Each node's mean time between failures, or None for no failures.
    node_mtbf: float | None = None
    days: float = 3.0
    # Simulated before measuring starts, so the fleet reaches a steady state.
    warmup: float = 12 * HOUR


def _h100(name: str, nodes: int) -> PoolSpec:
    """A fixed pool of 8-GPU H100 nodes."""
    return PoolSpec(name=name, gpu_kind=workload.H100, gpus_per_node=8, max_nodes=nodes, min_nodes=nodes)


def _l4(name: str, nodes: int) -> PoolSpec:
    """A fixed pool of 4-GPU L4 nodes."""
    return PoolSpec(name=name, gpu_kind=workload.L4, gpus_per_node=4, max_nodes=nodes, min_nodes=nodes)


FLEET = (
    ClusterSpec("us-east", (_h100("h100", 16), _l4("l4", 24))),
    ClusterSpec("us-west", (_h100("h100", 24), _h100("h100-b", 8), _l4("l4", 16))),
    ClusterSpec("eu-west", (_h100("h100", 12), _l4("l4", 32))),
    ClusterSpec("eu-north", (_h100("h100", 32), _l4("l4", 8))),
    ClusterSpec("ap-south", (_h100("h100", 8), _h100("h100-b", 16), _l4("l4", 12))),
    ClusterSpec("ap-east", (_h100("h100", 20), _l4("l4", 20))),
)


def _autoscaled(clusters: tuple[ClusterSpec, ...]) -> tuple[ClusterSpec, ...]:
    """The same fleet with every pool of 12 or more nodes autoscaled from a quarter of its nodes."""
    return tuple(
        ClusterSpec(
            c.name,
            tuple(
                dataclasses.replace(p, min_nodes=p.max_nodes // 4) if p.max_nodes >= 12 else p  # noqa: PLR2004  # Pools of 8 stay fixed.
                for p in c.pools
            ),
        )
        for c in clusters
    )


SCENARIOS = {
    s.name: s
    for s in (
        Scenario(name="baseline", clusters=FLEET, demand=workload.Demand()),
        Scenario(name="autoscaled", clusters=_autoscaled(FLEET), demand=workload.Demand(), stockouts=True),
        Scenario(name="failures", clusters=FLEET, demand=workload.Demand(), node_mtbf=30 * DAY),
        Scenario(name="post-training", clusters=FLEET, demand=workload.Demand(post_training_interval=2 * HOUR)),
        Scenario(
            name="everything",
            clusters=_autoscaled(FLEET),
            demand=workload.Demand(post_training_interval=2 * HOUR),
            stockouts=True,
            node_mtbf=30 * DAY,
        ),
    )
}


def stockouts(pool: PoolSpec, demand: workload.Demand, horizon: float, rng: random.Random) -> list[tuple[float, int]]:
    """When an autoscaled pool's obtainable node count changes, and to what: (time, nodes).

    The cloud supplies every node the pool can have, except that on half of
    days, at random, it runs short during the morning ramp in demand. The
    shortage starts 1 to 7 hours after the daily trough, lasts 2 to 6 hours,
    and supplies half to nine tenths of max_nodes.
    """
    trough = (demand.diurnal_peak + 12 * HOUR) % DAY
    changes = [(0.0, pool.max_nodes)]
    for day in range(math.ceil(horizon / DAY)):
        if rng.random() < 0.5:  # noqa: PLR2004  # Half of days.
            start = day * DAY + trough + rng.uniform(1 * HOUR, 7 * HOUR)
            changes.append((start, round(rng.uniform(0.5, 0.9) * pool.max_nodes)))
            changes.append((start + rng.uniform(2 * HOUR, 6 * HOUR), pool.max_nodes))
    return [(t, n) for t, n in changes if t < horizon]


def failures(pool: PoolSpec, mtbf: float, horizon: float, rng: random.Random) -> list[tuple[float, int, float]]:
    """When each of a pool's node slots fails, and for how long: (time, slot, repair seconds).

    Each slot fails as a Poisson process, so a run's failures don't depend on
    which nodes the scheduler happens to use. A failure only takes effect if
    the slot holds a ready node at the time.
    """
    out = []
    for slot in range(pool.max_nodes):
        t = rng.expovariate(1 / mtbf)
        while t < horizon:
            out.append((t, slot, rng.uniform(1 * HOUR, 4 * HOUR)))
            t += rng.expovariate(1 / mtbf)
    return sorted(out)
