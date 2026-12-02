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

# The two-sided 95% critical values of Student's t, by degrees of freedom.
# Beyond the table, the normal distribution's.
T_95 = {1: 12.71, 2: 4.30, 3: 3.18, 4: 2.78, 5: 2.57, 6: 2.45, 7: 2.36, 8: 2.31, 9: 2.26, 10: 2.23,
        11: 2.20, 12: 2.18, 13: 2.16, 14: 2.14, 15: 2.13, 16: 2.12, 17: 2.11, 18: 2.10, 19: 2.09, 20: 2.09,
        25: 2.06, 30: 2.04}  # fmt: skip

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
            ("step-asides", "step_asides", LESS),
            ("step-asides plans disagreed on", "preemptions_disagreed", LESS),
            ("failure restarts", "failure_restarts", LESS),
            ("loading GPU-h, preempted", "loading_gpu_hours_preempted", LESS),
            ("loading GPU-h, corrected", "loading_gpu_hours_corrected", LESS),
            ("loading GPU-h, withdrawn", "loading_gpu_hours_withdrawn", LESS),
            ("loading GPU-h, moved after a failure", "loading_gpu_hours_failure", LESS),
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
            ("plan work (replicas planned)", "plan_work", LESS),
            ("claims written", "claims_written", LESS),
            ("claims released", "claims_released", LESS),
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
    if v.pod_priority is not None and v.pod_priority != run.POD_PRIORITY[v.name]:
        flags.append("pod priority" if v.pod_priority else "no pod priority")
    if v.name in run.RECONCILED and (v.reconcile_workers, v.reconcile_duration) != (100, 3.0):
        flags.append(f"{v.reconcile_workers} workers, {v.reconcile_duration:g}s reconciles")
    if v.name == "D-claim" and v.claim_settle != run.CLAIM_SETTLE:
        flags.append(f"{v.claim_settle:g}s claim settle")
    if v.name.startswith("D-") and v.step_aside != run.STEP_ASIDE:
        flags.append(f"step aside for {v.step_aside}")
    if v.observation_lag != run.OBSERVATION_LAG:
        flags.append(f"{v.observation_lag:g}s lag")
    return f"{v.name} ({', '.join(flags)})"


def number(x: float, *, sign: bool = False) -> str:
    """x, without decimals if it's large."""
    plus = "+" if sign else ""
    return f"{x:{plus},.0f}" if abs(x) >= WHOLE else f"{x:{plus}.1f}"


def cell(values: list[float], reference: list[float], better: int, *, is_reference: bool) -> str:
    """A variant's mean, and unless it's the reference, its seed-by-seed difference from the reference.

    The difference is its mean, the standard error of that mean, and the seeds
    the variant was better in. A * marks a difference a paired t-test finds
    at the 5% level. Seeds where either value is NaN, such as a percentile of
    nothing, are left out.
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
    diff = statistics.fmean(diffs)
    if len(diffs) > 1:
        se = statistics.stdev(diffs) / math.sqrt(len(diffs))
        significant = "*" if abs(diff) > _critical(len(diffs) - 1) * se else ""
    else:
        se, significant = math.nan, ""
    wins = sum(1 for d in diffs if d * better > 0)
    error = "-" if math.isnan(se) else number(se)
    return f"{mean} ({number(diff, sign=True)}{significant} ± {error} SE, {wins}/{len(diffs)})"


def _critical(df: int) -> float:
    """The two-sided 95% critical value of t with df degrees of freedom, or of the next fewer the table has."""
    if df > max(T_95):
        return 1.96
    return T_95[max(k for k in T_95 if k <= df)]


def table(title: str, headings: list[str], rows: list[list[str]]) -> str:
    """A titled markdown table."""
    lines = [f"### {title}\n", "| " + " | ".join(headings) + " |", "|" + "---|" * len(headings)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return "\n".join(lines) + "\n"
