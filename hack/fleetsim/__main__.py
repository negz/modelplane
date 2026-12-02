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

"""Run scenarios under scheduler variants across seeds, and compare them as markdown tables.

    python -m hack.fleetsim --scenario baseline --variant A B C --reference C

Every variant sees the same workload for a given seed, so each variant is
compared with the reference variant seed by seed.
"""

import argparse
import concurrent.futures
import dataclasses
import json
import os
import pathlib

from hack.fleetsim import fit, report, run, scenarios, workload


@dataclasses.dataclass(frozen=True)
class Job:
    """One run to do."""

    scenario: scenarios.Scenario
    variant: run.Variant
    seed: int


def _run(job: Job) -> dict[str, float]:
    """Do one run. A module-level function, so a process pool can call it."""
    return run.simulate(job.scenario, job.variant, job.seed)


def _parser() -> argparse.ArgumentParser:
    """The CLI's arguments."""
    parser = argparse.ArgumentParser(
        prog="python -m hack.fleetsim", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--scenario", nargs="+", default=["baseline"], choices=sorted(scenarios.SCENARIOS))
    parser.add_argument("--variant", nargs="+", default=sorted(run.SCHEDULERS), choices=sorted(run.SCHEDULERS))
    parser.add_argument("--reference", default="C", choices=sorted(run.SCHEDULERS), help="Compare variants with this.")
    parser.add_argument(
        "--node-choice", nargs="+", default=[fit.NodeChoice.LEAST_ALLOCATED], choices=list(fit.NodeChoice)
    )
    parser.add_argument("--seeds", type=int, default=10, help="Run seeds 1 to this.")
    parser.add_argument("--days", type=float, default=3.0, help="Days to measure, after the warm up.")
    parser.add_argument("--oversubscription", type=float, help="Requested GPUs over GPUs at max nodes, at the peak.")
    parser.add_argument("--diurnal-amplitude", type=float, help="How far demand falls from its peak, as a fraction.")
    parser.add_argument("--walk-interval", type=float, help="Mean hours between a deployment's replica steps.")
    parser.add_argument("--cluster-gang", action="store_true", help="Clusters bind a replica's pods all or nothing.")
    parser.add_argument("--no-priority", action="store_true", help="No priority order, and no preemption.")
    parser.add_argument("--no-correction", action="store_true", help="B never takes a stuck replica off its cluster.")
    parser.add_argument("--no-observe-pods", action="store_true", help="B never learns where pods bound.")
    parser.add_argument(
        "--pod-priority",
        choices=["on", "off"],
        help="Whether clusters bind pending pods by priority. Default on for B and C, off for A.",
    )
    parser.add_argument("--reconcile-workers", type=int, default=100, help="A's and D's reconciles running at once.")
    parser.add_argument(
        "--reconcile-duration", type=float, default=3.0, help="Seconds each of A's and D's reconciles takes."
    )
    parser.add_argument(
        "--claim-settle",
        type=float,
        default=run.CLAIM_SETTLE,
        help="Seconds after D-claim writes a claim before a reconcile may assign it.",
    )
    parser.add_argument(
        "--step-aside",
        choices=["plan", "holds"],
        default=run.STEP_ASIDE,
        help="Whether D's victims step aside when their own plan chooses them, or only for a recorded hold.",
    )
    parser.add_argument(
        "--observation-lag",
        type=float,
        default=run.OBSERVATION_LAG,
        help="Seconds before a cluster's view reaches the fleet.",
    )
    parser.add_argument("--jobs", type=int, default=os.cpu_count() or 1, help="Runs to do at once.")
    parser.add_argument("--json", type=pathlib.Path, help="Also write every run's metrics here.")
    return parser


def main() -> None:
    """Parse arguments, do every run, and print the comparison."""
    args = _parser().parse_args()

    names = list(dict.fromkeys([args.reference, *args.variant]))
    variants = [
        run.Variant(
            name=name,
            node_choice=fit.NodeChoice(choice),
            cluster_gang=args.cluster_gang,
            priority=not args.no_priority,
            correction=not args.no_correction,
            observe_pods=not args.no_observe_pods,
            pod_priority=None if args.pod_priority is None else args.pod_priority == "on",
            reconcile_workers=args.reconcile_workers,
            reconcile_duration=args.reconcile_duration,
            claim_settle=args.claim_settle,
            step_aside=args.step_aside,
            observation_lag=args.observation_lag,
        )
        for choice in args.node_choice
        for name in names
    ]
    demand = {}
    if args.oversubscription is not None:
        demand["oversubscription"] = args.oversubscription
    if args.diurnal_amplitude is not None:
        demand["diurnal_amplitude"] = args.diurnal_amplitude
    if args.walk_interval is not None:
        demand["mean_walk_interval"] = args.walk_interval * workload.HOUR
    chosen = []
    for name in args.scenario:
        s = scenarios.SCENARIOS[name]
        chosen.append(dataclasses.replace(s, days=args.days, demand=dataclasses.replace(s.demand, **demand)))
    jobs = [Job(s, v, seed) for s in chosen for v in variants for seed in range(1, args.seeds + 1)]
    # Runs of variants that reconcile every deployment take far longer than the
    # others', so start them first.
    order = sorted(range(len(jobs)), key=lambda i: jobs[i].variant.name not in run.RECONCILED)
    with concurrent.futures.ProcessPoolExecutor(args.jobs) as pool:
        done = dict(zip(order, pool.map(_run, [jobs[i] for i in order]), strict=True))
    results = [done[i] for i in range(len(jobs))]

    if args.json:
        records = [
            {"scenario": j.scenario.name, "variant": dataclasses.asdict(j.variant), "seed": j.seed, "metrics": m}
            for j, m in zip(jobs, results, strict=True)
        ]
        args.json.write_text(json.dumps(records, indent=2))

    for s in chosen:
        print(f"## {s.name}\n")
        print(
            f"{args.seeds} seeds of {s.days:g} days, {s.demand.oversubscription:g}x oversubscribed at the daily peak, "
            f"{s.demand.diurnal_amplitude:g} diurnal amplitude, replicas stepping every "
            f"{s.demand.mean_walk_interval / workload.HOUR:g}h on average.\n"
        )
        print(
            f"Each cell is the variant's mean over seeds. Other than {args.reference}'s, it's followed by its "
            f"difference from {args.reference}, seed by seed: the mean difference, ± the standard error of that "
            f"mean, and the seeds it was better in. * marks a difference a paired t-test finds at the 5% level.\n"
        )
        runs = {
            v: [m for j, m in zip(jobs, results, strict=True) if j.scenario is s and j.variant == v] for v in variants
        }
        for title, rows in report.TABLES:
            cells = []
            for label, key, better in rows:
                row = [label]
                for v in variants:
                    reference = dataclasses.replace(v, name=args.reference)
                    values = [m[key] for m in runs[v]]
                    row.append(
                        report.cell(values, [m[key] for m in runs[reference]], better, is_reference=v == reference)
                    )
                cells.append(row)
            print(report.table(title, ["metric", *[report.label(v) for v in variants]], cells))


if __name__ == "__main__":
    main()
