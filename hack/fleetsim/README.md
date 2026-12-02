# Fleet scheduling simulator

A discrete-event simulator for choosing between designs for Modelplane's fleet
scheduler, in a world with more work than GPUs. It runs the same generated
workload against each scheduler variant and reports what each costs in idle
GPUs, waiting, disruption and scheduler work.

The question it exists to answer: does one fleet scheduler that makes decisions
one at a time, against a view that includes its own recent decisions, fix
misplacement on its own (variant B)? Or does each cluster also need to confirm
and reserve a placement against its live nodes before the fleet commits to it
(variant C)? Variant A, Modelplane's scheduler today, drives the real
`schedule()` from compose-model-deployment, for comparison. Variant D asks
whether B's benefits survive keeping scheduling in each ModelDeployment's
composition function: every deployment computes B's plan for the whole fleet,
and acts only on its own replicas.

## Running it

From the repository root:

```bash
# Every variant on the baseline scenario, 10 seeds, LeastAllocated clusters,
# compared with C.
nix run .#fleetsim

# B and C under both cluster node-choice policies, two scenarios, compared
# with B, and results as JSON too.
nix run .#fleetsim -- --scenario baseline failures --variant B C \
  --reference B --node-choice LeastAllocated MostAllocated --json results.json

# The unit tests.
nix run .#test -- fleetsim
```

Variant A imports compose-model-deployment's scheduler and the generated
models, so run the simulator through Nix, which puts both on its path. `--help`
lists the toggles: `--cluster-gang`, `--no-priority`, `--no-correction`,
`--no-observe-pods`, `--pod-priority`, `--reconcile-workers`,
`--reconcile-duration`, `--claim-settle`, `--step-aside`, `--oversubscription`,
`--diurnal-amplitude`, `--walk-interval`, `--seeds`, `--days` and `--jobs`. A
run of the baseline, 12 simulated hours of warm-up and 3 days measured, takes
about half a minute for B or C, a minute or two for D, which plans the whole
fleet for many of its reconciles, and a few minutes for A, which runs the real
scheduler. Runs go in parallel, one per CPU.

The output is a markdown section per scenario, with a table per goal: a row per
metric and a column per variant. Every variant sees the same workload for a
given seed, so variants are compared seed by seed. Each cell is the variant's
mean over seeds. Other than the reference variant's (`--reference`, default C),
it's followed by its difference from the reference with the same toggles, seed
by seed: the mean difference, ± the standard error of that mean, and the number
of seeds it was better in. A `*` marks a mean difference a two-sided paired
t-test finds at the 5% level, roughly one more than 2.3 standard errors from
zero over 10 seeds. `--json` writes every run's metrics.

## Layout

| Module | Holds |
|---|---|
| `engine.py` | The clock and event queue. Events at the same time run in the order they were scheduled. |
| `fit.py` | Node choice and fit on lists of free GPUs: shared by clusters, schedulers and metrics. |
| `kube.py` | A cluster: nodes, pools, its scheduler, autoscaler, failures and published view. |
| `workload.py` | Replica shapes, the catalog, and demand generation. |
| `fleet.py` | Deployments, replicas and their lifecycle, and the `Scheduler` protocol variants implement. |
| `today.py` | Variant A. |
| `plan.py` | A fleet scheduler's ledger, fit prediction and victim choice, and B's pass, as functions of a snapshot. |
| `central.py` | Variants B and C. |
| `shared.py` | Variant D. |
| `metrics.py` | GPU-use sampling and the end-of-run summary. |
| `scenarios.py` | The fleet and the scenarios. |
| `run.py` | One run: scenario, variant, seed. `SCHEDULERS` maps variant names to schedulers. |
| `report.py` | The metrics the CLI reports, and how it compares variants. |
| `__main__.py` | The CLI. |

## The model

Time is in seconds. Every run warms up for 12 hours, then measures for 3 days
(`--days`), sampling GPU use every 60 seconds.

### Fleet and clusters

The fleet (`scenarios.FLEET`) is six clusters with two or three pools each:
136 H100 nodes of 8 GPUs and 112 L4 nodes of 4 GPUs, 1,536 GPUs in all. A pool
has one GPU kind and node size, and between `min_nodes` and `max_nodes` nodes.
A node is provisioning, ready or failed.

Each cluster runs a scheduler modelled on kube-scheduler. Pods are pinned to a
pool. Every second it binds the first pending pod that fits a ready node of its
pool, skipping pods that don't fit, until none can bind. Pods come oldest
first, or with pod priority (`--pod-priority`, on by default for B and C, off
for A, since Modelplane sets no pod priority today) highest priority first,
then oldest. A pod's priority is its replica's. Priority only orders binding,
as with `preemptionPolicy: Never`: the cluster never preempts a pod to bind
another, so preemption stays the fleet scheduler's decision. It picks among
nodes by `LeastAllocated` (most free GPUs) or `MostAllocated` (fewest free GPUs
that fit). Ties go to the node in the lowest slot. With `--cluster-gang` it
binds a replica's pending pods all at once, or none of them. A pod pinned to a
node holds that node's GPUs from the moment it's pinned, and binds only there.

Each cluster publishes a view of its pools: each ready node's free GPUs, the
pool's node count (ready or not) and maximum, and which pods hold GPUs on which
nodes. A view reaches the fleet 15 seconds after the state it shows. Modelplane
publishes only a histogram of free devices per pool today; A reads only what
that histogram would say, and B reads where pods are only with `observe_pods`.

The autoscaler looks at an autoscaled pool every 10 seconds while it has
pending pods that aren't pinned to a node. Like cluster-autoscaler, it counts
the room on ready and provisioning nodes first, then bin-packs the rest onto
new nodes, up to `max_nodes`. New nodes are ready 8 minutes later. The cloud
can supply a pool only so many nodes (`obtainable`), which changes over time.
If it supplies fewer than asked, the autoscaler takes what it can get, backs
off for 5 minutes, and the failure becomes observable 30 seconds later. Nodes
empty for 15 minutes are removed, highest slot first, down to `min_nodes`.

A node fails as a Poisson process per pool slot (mean 30 days), so failures are
the same whichever nodes a variant uses. A failure only takes effect if the
slot holds a ready node. The node's pods are lost and it's ready again, empty,
after 1 to 4 hours.

### Workloads

A replica's shape is its engines. An engine runs `copies` copies of its
members, all on one pool, and a replica's engines all run on one cluster,
though they may use different pools. The catalog is the spec's: small (1 to 4
one-GPU pods), medium (one pod of 2 or 4 GPUs), large (one 8-GPU pod),
multi-node (a leader and a worker, 8 GPUs each), and prefill/decode (three
one-GPU and two two-GPU pods). Whole-node shapes only run on H100. A
deployment's shape, priority class and lifetime are drawn when it arrives.

Each GPU kind gets its own stream of deployments, at the Poisson rate that by
Little's law requests 1.5 times that kind's GPUs (at max nodes) in steady state
at the daily peak. Deployments alive at the start arrive over the first hour.
A deployment lives a mean of a day. Its base replicas start between 1 and 4 and
move by -1, 0 or +1, each equally likely, every 4 hours on average
(`--walk-interval`), between 1 and twice the starting count less one.

Serving demand follows a daily cycle. It peaks at 15:00, and falls to 60% of
the peak at 03:00 (`--diurnal-amplitude`, 0.4), so at the trough the fleet is
asked for about 0.9 of its GPUs. A deployment's desired replicas are its base
replicas times the cycle's factor, rounded down after adding an offset drawn
once per deployment. That keeps the fleet's demand on the cycle though most
deployments have a handful of replicas, and means a deployment may want none at
the trough. Desired replicas are recomputed every 15 minutes. Measuring starts
at noon, after the warm-up, so a run of whole days measures whole cycles.

Post-training jobs arrive every 2 hours on average in the scenarios that have
them. A job is a gang of 1 to 8 whole H100 nodes, at priority 10, that needs 2
to 12 hours of running. It checkpoints every 30 minutes of running. Preempted
or lost, it resumes from its last checkpoint. Done, it leaves.

All of this is generated before the run from the run's own random streams. A
seed gives every variant the same deployments, replica counts, jobs, failures
and stockouts, and every scenario the same deployments: post-training jobs,
failures and stockouts come on top.

### Replica lifecycle

A replica is Waiting (no cluster), Assigned (on a cluster, some pods not
bound), Starting (every pod bound, cold start running), Serving, or Draining
(preempted, holding its GPUs for 60 seconds before its pods are deleted).

Placing a replica creates its pods, which appear on the cluster 15 seconds
later. A pod lost to a node failure stops its replica serving. The replica
starts again, with a full cold start, once its pods are all bound again.

A ready node's GPUs are serving, loading, stranded, recovering, draining or
idle. Most follow the state of the replica whose pod holds them: Serving,
Starting, Assigned and Draining are serving, loading, stranded and draining. A
replica that lost pods to a node failure is recovering, whether it's re-binding
them (Assigned) or re-loading (Starting), until it serves again, so failures'
cost doesn't mix with misplacement.

### Variants

Variants share everything above and differ only in how they place replicas.
Each implements `fleet.Scheduler`, and `run.SCHEDULERS` names them.

**A: today.** Each deployment schedules its own replicas by calling
`schedule()` from compose-model-deployment, unchanged, with the objects that
function would read. Reconciles come from a work queue, as in Crossplane 2.4,
whose required-resource watches enqueue every ModelDeployment when any
InferenceCluster or ModelReplica changes. So every deployment is queued when
any cluster's published status changes, which is also when replicas' statuses
change, and when any ModelReplica is created or deleted. A deployment is queued
alone when its desired replicas change. A deployment already queued isn't
queued twice, and one queued while it's being reconciled is queued again once
that reconcile ends. A pool of workers (`--reconcile-workers`, 100) takes
deployments from the queue oldest first.

A reconcile reads a snapshot when it starts: an InferenceCluster per cluster,
built from its published view, and a ModelReplica per placed replica. It hands
them and the ModelDeployment to `schedule()`, and 3 seconds later
(`--reconcile-duration`) applies the result: it deletes the replicas
`schedule()` dropped, and creates a ModelReplica for each new candidate.

Most reconciles change nothing, and calling `schedule()` is most of what a run
costs, so A skips the call where its result is certain, though the reconcile
still holds a worker for its duration. `schedule()` keeps every placed replica,
since no cluster or pool ever goes away, so a deployment with as many placed
replicas as it wants gets back what it has. And it places a replica only where
each engine's largest pod fits some node of a pool, and all its pods fit the
pool's free GPUs, both against capacity no greater than the cluster
publishes, so where no cluster's published capacity has that, it places
nothing. Reconciles of different deployments that
overlap read the same snapshot, so they can place onto the same free GPUs. A
created replica's pods appear on its cluster after the creation delay, and the
cluster binds them by its own node choice. Nothing preempts, corrects or moves
a replica. One whose pods can't bind stays on its cluster.

The objects are what Modelplane publishes. A pool's devices are 8 or 4 GPUs of
one DeviceClass with its kind as product name, and each member's nodeSelector
selects that product by CEL. A pool's `nodes` is its maximum, `observedNodes`
its nodes ready or not, and `nodesByFreeDevices` the histogram of its ready
nodes' free GPUs. The cluster agent records when it first sees each claim
allocated, which here is when its pod binds. A pool's `lastAllocationTime` is
the last bind on the pool its view shows. A replica's status is the agent's
report as of an observation lag ago: `ModelPodsScheduled` once every pod has
bound, and for each pool the latest its pods there bound.

When a deployment's desired replicas drop, its replicas A never placed go at
once, newest first, since Modelplane has no object for them. Placed replicas go
when a reconcile's `schedule()` drops them.

**B: one fleet scheduler, predicted fit.** A pass over the Waiting replicas
runs 5 seconds after anything that could let one fit: a replica starts
waiting, or a published view shows more room. It takes replicas in priority
order, then oldest first. It judges fit against a ledger: each node's free GPUs
from the published view, less its own pods the view doesn't show yet (an
assume cache), each charged to the node it believes the pod is on. Until the
view shows where a pod bound, B believes it's where B predicted. It predicts
each pod on the node the cluster's published node-choice policy would pick,
smallest pods first, as the cluster binds a replica's pods in order. Once the
view shows where a pod bound, B believes that, as
kube-scheduler's assume cache does, unless `--no-observe-pods` leaves it
believing its prediction. A pool's nodes it could still add count as empty
nodes, except while the pool's autoscaler backs off from a failed scale-up,
which B hears about as C does. Of the clusters a replica fits, it takes the one
hosting the fewest of its deployment's replicas, then the first by name. The
cluster then binds the pods by its own node choice.

If a replica fits nowhere, B looks for strictly lower priority replicas whose
removal would make it fit one cluster. It credits each victim's GPUs back to
where its ledger counts them: the node it believes a pod the view shows is on,
or where the ledger charged a pod the view doesn't show. It takes victims
lowest priority first, then the most recently started (one not serving counts
as most recent), until the replica fits, then spares each victim it can, most
valuable first. Of the clusters where that works, it takes the one with the
lowest priority victims, then the fewest. Victims drain, then wait again with
their original arrival times.

The preemptor holds the nodes its placement used. B gives held nodes to no
other replica: in the ledger they have no free GPUs, which also stands for the
preemptor's pods, so it isn't charged on top of its victims. B assigns the
preemptor to the held nodes as it preempts, so its pods are pending, with their
priority, when the victims' GPUs free up. The hold lasts until the victims'
pods are gone and the view no longer shows them, so the preemptor's pods
aren't charged against GPUs the view still shows the victims holding. The hold
is B's alone: nothing on the cluster stops an older or higher priority pending
pod taking the freed GPUs first.

A replica that isn't fully bound 15 minutes after it was placed, or after it
lost pods, is taken off its cluster to wait again. That's a correction.

When a deployment's desired replicas drop, B and C remove its Waiting
replicas first, then those not serving yet, then the most recently started.

**C: one fleet scheduler, cluster-confirmed.** The same queue, ledger and
ranking as B. Instead of assigning, it asks the best cluster to admit the
replica, and on refusal the next, each ask a 5-second round trip. The cluster
checks its live nodes, placing the largest pods first by its own node choice.
If they all fit, it pins each pod to a node and holds its GPUs. Otherwise it
refuses. C's ledger charges its pods to the nodes they're pinned to.

A cluster may admit against nodes an autoscaled pool could still add. Those
pods are pinned to the pool, not a node. When the autoscaler's failure to get
nodes becomes observable, the cluster keeps those admissions, in the order it
made them, while the nodes the pool has or is provisioning have room for them.
It withdraws the rest, and those replicas wait again. Until the autoscaler's
backoff ends, neither the scheduler nor the cluster counts on that pool
growing.

If a replica fits nowhere, C finds the clusters where preemption would make it
fit, as B does, but its ledger knows where pods are pinned. It asks each to
admit the replica. The cluster first tries without preemption, then chooses
victims against its live nodes, so that removing them frees specific nodes.
The preemptor's pods are pinned to those nodes at once, and bind when the
victims have drained.

When a node fails, the cluster pins the lost pods to other nodes of their pool
if it has room, including room the pool could grow into. Otherwise it
withdraws the replica's admission. C has no correction.

**D: a shared plan, computed by every deployment.** Each deployment
reconciles from the same work queue as A, with the same workers and reconcile
duration, and the same triggers: any change to a ModelReplica or to a
cluster's published status queues every deployment. A Waiting replica has a
ModelReplica too, with no cluster, so every snapshot holds the fleet's whole
queue. A reconcile reads a snapshot when it starts, and plans the whole fleet
from it with B's pass (`plan.plan`): B's ledger, prediction, ranking, queue
order and victim choice. The plan is a function of the snapshot alone. When
the reconcile ends, it writes only its own deployment's replicas. Another
deployment sees those writes as soon as they're made, while clusters' views
lag as they do for every variant.

Nothing is shared between deployments but the objects they read. What they
coordinate through lives on each replica's object, written only by its own
deployment: its claim, the node it predicted each pod would bind to, and, for
a preemptor, the nodes it holds and its victims' pods.

`D-order` assigns a replica the plan places at once. `D-claim` first writes
its target, its cluster, pools and nodes, on the replica as a claim, with no
pods. Every plan charges claims, in queue order, to the nodes they name before
it places anything else, and a claim that no longer fits there, because a
higher-ordered claim, a placed replica, a hold or the view took the room,
loses. Its deployment releases it at its next reconcile, which also claims
wherever that plan places the replica instead. A deployment assigns a claimed
replica from a reconcile that starts at least `--claim-settle` (10 seconds)
after the claim was written, if that reconcile's plan keeps the claim.

When a plan has a replica preempt, its deployment assigns it at once, in
either setting, and records the hold on it. Every plan then treats the hold as
B does. A victim's deployment drains it when its own plan chooses the replica
as a victim, or when a hold in force names one of its pods. The two differ
when reconciles read different snapshots, and then plans can disagree: a
victim whose deployment's plan chose it can step aside before its preemptor's
deployment records the hold, and a reconcile that starts between sees the
victim draining, held by no one, and has the preemptor take someone else. A
step-aside no hold has named by the time the victim has drained counts as one
plans disagreed on. With `--step-aside holds`, a victim steps aside only once a
hold names it, never for its own plan, so a victim never drains before its
preemptor holds its node, at the cost of a reconcile's delay.

A deployment takes back its own replica whose pods haven't all bound 15
minutes after it was assigned or lost pods, as B's correction does. It
requeues itself for that moment, and for when a claim settles, as a
composition function can.

Most reconciles read a snapshot an earlier one already planned, since nothing
changed in between, and they share its plan. The snapshot is rebuilt whenever
a replica, an object or a cluster's published pools change, so reconciles
share a plan only while they'd read identical snapshots. Plan work still
counts every reconcile.

**Toggles.** `--no-priority` orders the queue oldest first and turns
preemption off. `--no-correction` turns B's and D's correction off. A has
neither. `--cluster-gang` and `--node-choice` change every cluster.

## Metrics

| Goal | Metric |
|---|---|
| 1 | GPU-hours on ready nodes by category: serving, loading, stranded, recovering, draining, idle. Serving GPU-hours by priority class too. |
| 1 | Idle while a pod waits: at each sample, the free GPUs on each ready node with room for a pod of some Waiting replica of its GPU kind, or some pending pod of its pool. Free means neither allocated nor reserved. |
| 1 | Idle while a replica fits: at each sample, the free GPUs of each pool that some Waiting replica fits on whole, now, against the live nodes. |
| 2 | By priority class, p50, p90, p99 and max over the replicas wanted after the warm-up: time placed, from wanted until its pods first all bound, excluding cold start; total time waiting, all the time it was Waiting or Assigned, including after being preempted, corrected, withdrawn or losing pods, up to its removal or the end; and time from wanted to first serving. Time placed and to first serving are over the replicas placed or served. |
| 2 | Never served counts the replicas there at the end that never have. Removed unserved counts those wanted after the warm-up and removed, by scale-down or their deployment leaving, before they served. |
| 4 | Preemptions per simulated day, corrections, withdrawals and replicas that lost pods to failures, and the GPU-hours spent loading because of each. Recovering in place after a failure is its own GPU category, so loading after a failure is C's: a replica whose admission its cluster withdrew because a failure left no room, loading wherever it's placed next. |
| 5 | The longest any replica waited to first serve, counting a replica that never did up to its removal or the end. Replicas not serving at the end that have waited over an hour. |
| 7 | Post-training GPU-hours kept by checkpoints, and jobs completed. |
| 4 | D's step-asides, and of those, the ones plans disagreed on (see variant D). |
| Cost | Reconciles (A and D), scheduler passes, assignments, admission attempts and refusals. Plan work: the Waiting replicas each plan took from its queue, summed over B's and C's passes, or over every one of D's reconciles. D's claims written, and claims released after losing to another. |

Counters and GPU-hours cover only the measured period, after the warm-up.

## Scenarios

| Scenario | Adds to the baseline |
|---|---|
| `baseline` | The fleet above, fixed-size pools, 1.5x oversubscribed at the peak. |
| `autoscaled` | Every pool of 12 or more nodes autoscales from a quarter of its nodes. On half of days, a pool's cloud runs short during the morning ramp in demand: from 1 to 7 hours after the trough, for 2 to 6 hours, it supplies half to nine tenths of `max_nodes`. Pools shrink overnight, then fail to grow back. |
| `failures` | Node failures. |
| `post-training` | A post-training job every 2 hours on average. |
| `everything` | All of the above. |

Post-training gets little, for two reasons. There's little slack by
construction: at the default amplitude the trough still asks for about 0.9 of
the fleet. And a job needs whole nodes, which spreading placement leaves few
of. In sample runs under LeastAllocated, 150 to 250 of the 1,088 H100 GPUs are
free between 01:00 and 05:00, but spread over most nodes: no more than four
nodes are wholly free at any hour, and usually none, and dev replicas of
whole-node shapes wait for the same nodes at higher priority. Packing helps:
over 4 seeds, C's jobs keep 592 useful GPU-hours and complete 4.0 under
LeastAllocated, and 1,045 and 8.0 under MostAllocated.

## Interpretations of the spec

Where the spec was silent or ambiguous, the simulator does the following.

- **A's Waiting replicas are unmet demand.** Modelplane has no object for a
  replica it couldn't place, only `spec.replicas`, so a new candidate takes the
  oldest Waiting replica.
- **A's reconcile takes 3 seconds** from reading its snapshot to its writes,
  as the spec defaults. This window, and how many reconciles overlap in it, is
  what lets two deployments place onto the same GPUs, so A's overcommitment
  depends on it and on the worker count.
- **A's queue has no rate limit or resync.** Crossplane requeues on errors
  with backoff and resyncs periodically; neither happens here.
- **A's post-training jobs are deployments of one replica** until they finish.
  Modelplane has no equivalent of a job today.
- **A replica's status lags as a cluster's does**, by the observation lag,
  though in Modelplane the two travel separately. So a ModelReplica's status
  changes when its cluster's does, and the same enqueue covers both.
- **B's preemption is node-level, against its beliefs.** The spec has B use
  "the same predicted view" for preemption, and C be node-aware. B credits a
  victim's GPUs to the nodes it believes the victim's pods are on, which with
  `observe_pods` is where the view shows them, and otherwise may not be where
  the cluster bound them. C's cluster decides against live nodes. Crediting
  victims to each pool's total free GPUs instead can't see fragmentation at
  all, and makes B a strawman.
- **B's beliefs can't exceed a node's size.** Without `observe_pods`, a credit
  to a node B wrongly believes a victim is on could leave it believing the node
  has more free GPUs than it holds, so B caps each node at its size.
- **B holds whole nodes for a preemptor**, including GPUs on them the
  preemptor doesn't need, which is the plain reading of "gives those nodes to
  no one else". Holding only the GPUs it needs made no measurable difference.
- **B publishes no reservations.** A hold lives in B's ledger, so the cluster
  binds any fitting pod there, by priority then age. Many of B's corrections
  are holds lost this way, to another preemptor or a higher priority pending
  pod.
- **Every variant pays the 15-second creation delay** the spec gives A, since
  B and C also create a ModelReplica that becomes pods. C's reservation holds
  the GPUs from admission.
- **An admission is checked and reserved at the end of its round trip**, in
  one step.
- **C asks only clusters its ledger predicts fit.** If all refuse, it tries
  preemption.
- **Correction is B's alone.** The spec gives C no correction loop; its
  withdrawals cover stockouts and failures.
- **Removal doesn't drain.** Only preemption drains. Scale-down, correction
  and withdrawal delete pods at once. A preempted replica's pending pods hold
  nothing, so they're deleted when its drain starts.
- **Recreated pods appear at once**, without the creation delay: a controller
  on the cluster recreates them.
- **C's reserved but unbound GPUs count as idle**, since nothing holds them,
  but not as free for idle-while-waiting, since nothing else can use them.
- **Time to first serving is over replicas that served.** A scheduler that
  starves more replicas can look faster, so read it with never served and
  removed unserved. A replica that's removed while it waits isn't served, but
  isn't wanted any more either, so it counts in neither the percentiles nor
  never served.
- **The pass debounce doesn't restart.** The first trigger schedules a pass 5
  seconds later, and triggers before then join it. Triggers during a pass
  (C's take time) schedule one more after it.
- **A pass skips replicas like one that couldn't be placed.** Once a replica
  of a shape and priority fits nowhere and can't preempt, the rest of that
  shape and priority are skipped for the pass, since nothing in the pass gives
  them more room.
- **C admits one replica at a time.** A pass waits out each admission's round
  trip before asking about the next replica, so the replicas last in the
  queue, the lowest priority, wait longest. It adds about a minute and a half
  to dev's median time placed, but doesn't change how GPUs are shared out. A
  fleet scheduler could pipeline admissions to different clusters.
- **Oversubscription is per GPU kind**, so neither kind's demand dwarfs the
  other's. Post-training demand comes on top, and doesn't follow the daily
  cycle.
- **The daily cycle has one phase**, every cluster on one clock, peaking at
  15:00.
- **Demand parameters the spec leaves open:** catalog weights (in
  `workload.CATALOG`), a 30/40/30 production/standard/dev mix, the replica
  walk's bounds, the cycle's rounding, a 10-minute post-training cold start, a
  12-hour warm-up, and initial deployments arriving over an hour.
- **Stockouts** are as the autoscaled scenario describes. Pools of 8 nodes
  stay fixed there.
- **Failed nodes still count** toward their pool's node count, and the
  autoscaler doesn't replace them.
- **Node choice ties are deterministic**, where kube-scheduler breaks them at
  random.
- **D reads replicas as B does.** A snapshot holds each replica's state and
  when it started serving as they are, not as a cluster agent would report
  them an observation lag later, so D and B differ only in who plans and
  when.
- **D's Waiting replicas exist from when they're wanted**, and go at once when
  their deployment scales down, as B's do, rather than at its next
  reconcile.
- **D's claims beat later placements.** A plan charges every claim before
  placing anything, so a claim keeps its room for up to the settle time
  even from higher priority replicas that arrive after it.
- **D's victims are named, not found by node.** A hold records its victims'
  pods, and only those step aside for it. B's holds cover whole nodes, which
  can host replicas that aren't victims, so a hold displacing whatever its
  nodes host would preempt them too.
- **A scale-up failure is cluster status in D.** Every deployment reads that a
  pool's autoscaler is backing off, as B and C hear it, from the cluster's
  published status rather than from one another.
- **D skips a write whose replica changed** since its reconcile's snapshot:
  removed, no longer Waiting or placed, or with a different claim.

## Explicit simplifications

- No namespace quotas (goal 3) or status and explanations (goal 6).
- No CPU or memory. Pods claim GPUs only.
- One GPU kind per pool, and no topology below the pool.
- Cluster labels and selectors, cache footprints and taints aren't modelled.
  Every pool of the right GPU kind is eligible.
- Routing and traffic aren't modelled, beyond the fixed drain period.
- Pods bind one per second per cluster. Nothing else on a cluster takes time,
  except provisioning and the round trips and delays above.
- Clusters never fail as a whole, and the fleet's view of a cluster is never
  lost, only late.
- Clusters never preempt. Pods have `preemptionPolicy: Never` semantics:
  kube-scheduler's own preemption is left out, so only the fleet scheduler
  evicts anything.
