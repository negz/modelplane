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

"""Run scenarios under scheduler variants across seeds, and summarize the results as markdown tables.

python -m hack.fleetsim --scenario baseline --variant B C --seeds 3
"""

import argparse
import concurrent.futures
import dataclasses
import json
import math
import os
import pathlib
import statistics

from hack.fleetsim import fit, run, scenarios, workload

# Values at least this large are shown without decimals.
WHOLE = 100

# Each table's title, then its columns: (heading, metric).
TABLES: list[tuple[str, list[tuple[str, str]]]] = [
    (
        "GPU-hours on ready nodes (goal 1)",
        [
            ("serving", "gpu_hours_serving"),
            ("loading", "gpu_hours_loading"),
            ("stranded", "gpu_hours_stranded"),
            ("draining", "gpu_hours_draining"),
            ("idle", "gpu_hours_idle"),
            ("idle, pod waits", "gpu_hours_idle_while_waiting"),
            ("idle, replica fits", "gpu_hours_idle_whole_replica"),
        ],
    ),
    (
        "Disruption and waiting (goals 4 and 5)",
        [
            ("preemptions", "preemptions"),
            ("corrections", "corrections"),
            ("withdrawals", "withdrawals"),
            ("failure restarts", "failure_restarts"),
            ("loading GPU-h, preempted", "loading_gpu_hours_preempted"),
            ("loading GPU-h, corrected", "loading_gpu_hours_corrected"),
            ("loading GPU-h, withdrawn", "loading_gpu_hours_withdrawn"),
            ("loading GPU-h, failure", "loading_gpu_hours_failure"),
            ("longest wait (h)", "longest_wait_hours"),
            ("waiting > 1h at end", "waiting_over_1h_at_end"),
        ],
    ),
    (
        "Post-training and cost (goal 7)",
        [
            ("useful GPU-h", "post_training_useful_gpu_hours"),
            ("jobs completed", "jobs_completed"),
            ("reconciles", "reconciles"),
            ("passes", "passes"),
            ("assignments", "assignments"),
            ("admission attempts", "admission_attempts"),
            ("admission refusals", "admission_refusals"),
            ("scale-up failures", "scale_up_failures"),
        ],
    ),
]


@dataclasses.dataclass(frozen=True)
class Job:
    """One run to do."""

    scenario: str
    days: float
    # Overrides the scenario's oversubscription, if set.
    oversubscription: float | None
    variant: run.Variant
    seed: int


def _run(job: Job) -> dict[str, float]:
    """Do one run. A module-level function, so a process pool can call it."""
    scenario = dataclasses.replace(scenarios.SCENARIOS[job.scenario], days=job.days)
    if job.oversubscription is not None:
        demand = dataclasses.replace(scenario.demand, oversubscription=job.oversubscription)
        scenario = dataclasses.replace(scenario, demand=demand)
    return run.simulate(scenario, job.variant, job.seed)


def main() -> None:
    """Parse arguments, do every run, and print the summary."""
    parser = argparse.ArgumentParser(
        prog="python -m hack.fleetsim", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--scenario", nargs="+", default=["baseline"], choices=sorted(scenarios.SCENARIOS))
    parser.add_argument("--variant", nargs="+", default=sorted(run.SCHEDULERS), choices=sorted(run.SCHEDULERS))
    parser.add_argument(
        "--node-choice", nargs="+", default=[fit.NodeChoice.LEAST_ALLOCATED], choices=list(fit.NodeChoice)
    )
    parser.add_argument("--seeds", type=int, default=3, help="Run seeds 1 to this.")
    parser.add_argument("--days", type=float, default=3.0, help="Days to measure, after the warm up.")
    parser.add_argument(
        "--oversubscription", type=float, help="Requested GPUs over GPUs at max nodes, in steady state. Default 1.5."
    )
    parser.add_argument("--cluster-gang", action="store_true", help="Clusters bind a replica's pods all or nothing.")
    parser.add_argument("--no-priority", action="store_true", help="No priority order, and no preemption.")
    parser.add_argument("--no-correction", action="store_true", help="B never takes a stuck replica off its cluster.")
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1, help="Runs to do at once.")
    parser.add_argument("--json", type=pathlib.Path, help="Also write every run's metrics here.")
    args = parser.parse_args()

    variants = [
        run.Variant(
            name=name,
            node_choice=fit.NodeChoice(choice),
            cluster_gang=args.cluster_gang,
            priority=not args.no_priority,
            correction=not args.no_correction,
        )
        for name in args.variant
        for choice in args.node_choice
    ]
    jobs = [
        Job(s, args.days, args.oversubscription, v, seed)
        for s in args.scenario
        for v in variants
        for seed in range(1, args.seeds + 1)
    ]
    with concurrent.futures.ProcessPoolExecutor(args.jobs) as pool:
        results = list(pool.map(_run, jobs))

    if args.json:
        records = [
            {"scenario": j.scenario, "variant": dataclasses.asdict(j.variant), "seed": j.seed, "metrics": m}
            for j, m in zip(jobs, results, strict=True)
        ]
        args.json.write_text(json.dumps(records, indent=2))

    for scenario in args.scenario:
        print(f"## {scenario}\n")
        oversubscription = args.oversubscription or scenarios.SCENARIOS[scenario].demand.oversubscription
        print(
            f"{args.seeds} seeds, {args.days:g} days each, {oversubscription:g}x oversubscribed. "
            "Mean ± standard deviation across seeds.\n"
        )
        by_variant = {
            v: [m for j, m in zip(jobs, results, strict=True) if j.scenario == scenario and j.variant == v]
            for v in variants
        }
        for title, columns in TABLES:
            print(
                _table(
                    title,
                    ["variant", *[h for h, _ in columns]],
                    [[_label(v), *[_cell([m[k] for m in runs]) for _, k in columns]] for v, runs in by_variant.items()],
                )
            )
        latency = [("p50", "serve_minutes_p50"), ("p90", "serve_minutes_p90"), ("p99", "serve_minutes_p99")]
        latency += [("max", "serve_minutes_max"), ("never served", "never_served")]
        latency += [("removed unserved", "removed_unserved")]
        rows = [
            [_label(v), name, *[_cell([m[f"{k}_{name}"] for m in runs]) for _, k in latency]]
            for v, runs in by_variant.items()
            for name in workload.PRIORITY_CLASSES.values()
        ]
        print(
            _table(
                "Minutes from wanted to first serving (goal 2)", ["variant", "class", *[h for h, _ in latency]], rows
            )
        )


def _label(v: run.Variant) -> str:
    """A variant and its toggles, as a table row's label."""
    flags = [str(v.node_choice)]
    if v.cluster_gang:
        flags.append("gang")
    if not v.priority:
        flags.append("no priority")
    if not v.correction:
        flags.append("no correction")
    return f"{v.name} ({', '.join(flags)})"


def _cell(values: list[float]) -> str:
    """Values' mean and standard deviation, ignoring NaNs."""
    values = [v for v in values if not math.isnan(v)]
    if not values:
        return "-"
    mean = statistics.fmean(values)
    sd = statistics.stdev(values) if len(values) > 1 else 0.0
    return f"{mean:,.0f} ± {sd:,.0f}" if abs(mean) >= WHOLE else f"{mean:.1f} ± {sd:.1f}"


def _table(title: str, headings: list[str], rows: list[list[str]]) -> str:
    """A titled markdown table."""
    lines = [f"### {title}\n", "| " + " | ".join(headings) + " |", "|" + "---|" * len(headings)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    main()
