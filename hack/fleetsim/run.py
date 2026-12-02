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

"""One run: a scenario, a scheduler variant, and a seed.

Each source of randomness draws from its own stream, seeded from the run's
seed, so the demand, failures and stockouts a seed produces are the same
whatever the variant. Scenarios share streams too: a seed's deployments are the
same in every scenario, and post-training jobs, failures and stockouts come on
top.
"""

import collections.abc
import dataclasses
import functools
import random

from hack.fleetsim import central, engine, fit, fleet, kube, metrics, scenarios, shared, today, workload

# How often the sampler measures GPU use.
SAMPLE_INTERVAL = 60.0

# How long a cluster's view takes to reach the fleet by default.
OBSERVATION_LAG = 15.0

# How long after a claim is written D-claim may assign it, by default.
CLAIM_SETTLE = 10.0

# What has D's victims step aside, by default.
STEP_ASIDE = "plan"


@dataclasses.dataclass(frozen=True)
class Variant:
    """A scheduler variant and its toggles."""

    name: str
    node_choice: fit.NodeChoice = fit.NodeChoice.LEAST_ALLOCATED
    cluster_gang: bool = False
    priority: bool = True
    correction: bool = True
    observe_pods: bool = True
    # Whether clusters bind pending pods by priority, or None for the
    # variant's default in POD_PRIORITY.
    pod_priority: bool | None = None
    # Variants A and D: reconciles running at once, and how long each takes.
    reconcile_workers: int = 100
    reconcile_duration: float = 3.0
    # Variant D-claim: how long after a claim is written a reconcile must start to assign it.
    claim_settle: float = CLAIM_SETTLE
    # Variant D: whether a victim steps aside when its own plan chooses it
    # (plan), or only when a recorded hold names it (holds).
    step_aside: str = STEP_ASIDE
    # Seconds before a cluster's view reaches the fleet.
    observation_lag: float = OBSERVATION_LAG


# Builds a variant's scheduler.
SchedulerFactory = collections.abc.Callable[[engine.Sim, fleet.Fleet, Variant], fleet.Scheduler]


def _today(sim: engine.Sim, f: fleet.Fleet, variant: Variant) -> fleet.Scheduler:
    """Variant A."""
    config = today.Config(workers=variant.reconcile_workers, reconcile_duration=variant.reconcile_duration)
    return today.Today(sim, f, config)


def _central(sim: engine.Sim, f: fleet.Fleet, variant: Variant, *, confirm: bool) -> fleet.Scheduler:
    """Variant B, or C if confirm."""
    config = central.Config(
        confirm=confirm, priority=variant.priority, correction=variant.correction, observe_pods=variant.observe_pods
    )
    return central.Central(sim, f, config)


def _shared(sim: engine.Sim, f: fleet.Fleet, variant: Variant, *, mode: shared.Mode) -> fleet.Scheduler:
    """Variant D, assigning at once or claiming first."""
    config = shared.Config(
        mode=mode,
        workers=variant.reconcile_workers,
        reconcile_duration=variant.reconcile_duration,
        claim_settle=variant.claim_settle,
        step_aside=shared.StepAside(variant.step_aside),
        priority=variant.priority,
        correction=variant.correction,
        observe_pods=variant.observe_pods,
    )
    return shared.Shared(sim, f, config)


# Whether each variant's clusters bind pending pods by priority by default.
# Modelplane sets no pod priority today, so A's don't.
POD_PRIORITY = {"A": False, "B": True, "C": True, "D-order": True, "D-claim": True}

SCHEDULERS: dict[str, SchedulerFactory] = {
    "A": _today,
    "B": functools.partial(_central, confirm=False),
    "C": functools.partial(_central, confirm=True),
    "D-order": functools.partial(_shared, mode=shared.Mode.ORDER),
    "D-claim": functools.partial(_shared, mode=shared.Mode.CLAIM),
}

# The variants whose deployments each reconcile from Crossplane's work queue.
RECONCILED = ("A", "D-order", "D-claim")


def simulate(scenario: scenarios.Scenario, variant: Variant, seed: int) -> dict[str, float]:
    """Run a scenario under a variant and return its metrics."""
    horizon = scenario.warmup + scenario.days * scenarios.DAY

    def rng(stream: str) -> random.Random:
        return random.Random(f"{seed}/{stream}")

    sim = engine.Sim()
    f = fleet.Fleet(sim, fleet.Config(measure_from=scenario.warmup))
    pod_priority = POD_PRIORITY[variant.name] if variant.pod_priority is None else variant.pod_priority
    config = kube.Config(
        node_choice=variant.node_choice,
        gang=variant.cluster_gang,
        pod_priority=pod_priority,
        observation_lag=variant.observation_lag,
    )
    for spec in scenario.clusters:
        c = f.add_cluster(spec.name, [_pool(spec.name, p) for p in spec.pools], config)
        for p in spec.pools:
            if scenario.stockouts and p.max_nodes > p.min_nodes:
                for t, n in scenarios.stockouts(p, scenario.demand, horizon, rng(f"stockouts/{spec.name}/{p.name}")):
                    sim.at(t, functools.partial(c.set_obtainable, p.name, n))
            if scenario.node_mtbf is not None:
                for t, slot, repair in scenarios.failures(
                    p, scenario.node_mtbf, horizon, rng(f"failures/{spec.name}/{p.name}")
                ):
                    sim.at(t, functools.partial(c.fail, p.name, slot, repair))
    f.scheduler = SCHEDULERS[variant.name](sim, f, variant)

    gpus_by_kind: dict[str, int] = {}
    for spec in scenario.clusters:
        for p in spec.pools:
            gpus_by_kind[p.gpu_kind] = gpus_by_kind.get(p.gpu_kind, 0) + p.max_nodes * p.gpus_per_node
    deployments, jobs = workload.generate(scenario.demand, gpus_by_kind, horizon, rng("workload"))
    for plan in deployments:
        d = fleet.Deployment(name=plan.name, priority=plan.priority, shape=plan.shape)
        sim.at(plan.arrival, functools.partial(f.add_deployment, d, plan.desired[0][1]))
        for t, n in plan.desired[1:]:
            sim.at(t, functools.partial(f.set_desired, d, n))
        if plan.end < horizon:
            sim.at(plan.end, functools.partial(f.end_deployment, d))
    for job in jobs:
        d = fleet.Deployment(name=job.name, priority=workload.POST_TRAINING, shape=job.shape, work=job.work)
        sim.at(job.arrival, functools.partial(f.add_deployment, d, 1))

    sampler = metrics.Sampler(sim, f, start=scenario.warmup, end=horizon, interval=SAMPLE_INTERVAL)
    sim.run(until=horizon)
    return metrics.summarize(f, sampler, start=scenario.warmup, end=horizon)


def _pool(cluster: str, spec: scenarios.PoolSpec) -> kube.Pool:
    """A pool with its initial nodes, all ready, that the cloud can supply up to max_nodes."""
    nodes = [
        kube.Node(name=f"{cluster}/{spec.name}/{slot}", slot=slot, gpus=spec.gpus_per_node, state=kube.NodeState.READY)
        for slot in range(spec.min_nodes)
    ]
    return kube.Pool(
        name=spec.name,
        gpu_kind=spec.gpu_kind,
        gpus_per_node=spec.gpus_per_node,
        min_nodes=spec.min_nodes,
        max_nodes=spec.max_nodes,
        nodes=nodes,
        obtainable=spec.max_nodes,
    )
