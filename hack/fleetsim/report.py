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

"""How the CLI reports runs: which metrics, compared how, laid out as markdown."""

import math
import statistics

from hack.fleetsim import run, workload

# Values at least this large are shown without decimals.
WHOLE = 100

# Whether more of a metric is better (1) or worse (-1).
MORE = 1
LESS = -1

# Each table's title, then its rows: (label, metric, which way is better).
TABLES: list[tuple[str, list[tuple[str, str, int]]]] = [
    (
        "GPU-hours on ready nodes (goal 1)",
        [
            ("serving", "gpu_hours_serving", MORE),
            ("loading", "gpu_hours_loading", LESS),
            ("stranded", "gpu_hours_stranded", LESS),
            ("recovering", "gpu_hours_recovering", LESS),
            ("draining", "gpu_hours_draining", LESS),
            ("idle", "gpu_hours_idle", LESS),
            ("idle, a pod waits", "gpu_hours_idle_while_waiting", LESS),
            ("idle, a replica fits", "gpu_hours_idle_whole_replica", LESS),
            *[(f"serving, {c}", f"serving_gpu_hours_{c}", MORE) for c in workload.PRIORITY_CLASSES.values()],
        ],
    ),
    (
        "Minutes waiting, by priority class (goal 2)",
        [
            (f"{c}, {label} {stat}", f"{metric}_minutes_{stat}_{c}", LESS)
            for c in workload.PRIORITY_CLASSES.values()
            for label, metric in (("placed", "placed"), ("total waiting", "waiting"), ("first serving", "serve"))
            for stat in ("p50", "p90", "p99", "max")
        ]
        + [
            row
            for c in workload.PRIORITY_CLASSES.values()
            for row in (
                (f"{c}, never served", f"never_served_{c}", LESS),
                (f"{c}, removed unserved", f"removed_unserved_{c}", LESS),
            )
        ],
    ),
    (
        "Disruption and waiting (goals 4 and 5)",
        [
            ("preemptions per day", "preemptions_per_day", LESS),
            ("corrections", "corrections", LESS),
            ("withdrawals", "withdrawals", LESS),
            ("failure restarts", "failure_restarts", LESS),
            ("loading GPU-h, preempted", "loading_gpu_hours_preempted", LESS),
            ("loading GPU-h, corrected", "loading_gpu_hours_corrected", LESS),
            ("loading GPU-h, withdrawn", "loading_gpu_hours_withdrawn", LESS),
            ("loading GPU-h, failure", "loading_gpu_hours_failure", LESS),
            ("longest wait (h)", "longest_wait_hours", LESS),
            ("waiting > 1h at end", "waiting_over_1h_at_end", LESS),
        ],
    ),
    (
        "Post-training and cost (goal 7)",
        [
            ("post-training useful GPU-h", "post_training_useful_gpu_hours", MORE),
            ("jobs completed", "jobs_completed", MORE),
            ("scale-up failures", "scale_up_failures", LESS),
            ("reconciles", "reconciles", LESS),
            ("passes", "passes", LESS),
            ("assignments", "assignments", LESS),
            ("admission attempts", "admission_attempts", LESS),
            ("admission refusals", "admission_refusals", LESS),
        ],
    ),
]


def label(v: run.Variant) -> str:
    """A variant and its toggles, as a column heading."""
    flags = [str(v.node_choice)]
    if v.cluster_gang:
        flags.append("gang")
    if not v.priority:
        flags.append("no priority")
    if not v.correction:
        flags.append("no correction")
    if not v.observe_pods:
        flags.append("no observe pods")
    return f"{v.name} ({', '.join(flags)})"


def number(x: float, *, sign: bool = False) -> str:
    """x, without decimals if it's large."""
    plus = "+" if sign else ""
    return f"{x:{plus},.0f}" if abs(x) >= WHOLE else f"{x:{plus}.1f}"


def cell(values: list[float], reference: list[float], better: int, *, is_reference: bool) -> str:
    """A variant's mean, and unless it's the reference, its seed-by-seed difference from the reference.

    Seeds where either value is NaN, such as a percentile of nothing, are left out.
    """
    mine = [v for v in values if not math.isnan(v)]
    if not mine:
        return "-"
    mean = number(statistics.fmean(mine))
    if is_reference:
        return mean
    diffs = [v - r for v, r in zip(values, reference, strict=True) if not math.isnan(v) and not math.isnan(r)]
    if not diffs:
        return mean
    sd = statistics.stdev(diffs) if len(diffs) > 1 else 0.0
    wins = sum(1 for d in diffs if d * better > 0)
    return f"{mean} ({number(statistics.fmean(diffs), sign=True)} ± {number(sd)}, {wins}/{len(diffs)})"


def table(title: str, headings: list[str], rows: list[list[str]]) -> str:
    """A titled markdown table."""
    lines = [f"### {title}\n", "| " + " | ".join(headings) + " |", "|" + "---|" * len(headings)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines) + "\n"
