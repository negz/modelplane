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

"""Whether pods fit on nodes, and which node each lands on.

Everything here works on lists of free GPUs, one entry per node, so the same
code answers the question for a cluster's live nodes, for a fleet scheduler's
lagged view of them, and for nodes a pool doesn't have yet. Nothing here
mutates its inputs.
"""

import enum


class NodeChoice(enum.StrEnum):
    """How a scheduler picks among the nodes a pod fits on."""

    # Most free GPUs first. kube-scheduler's default, which spreads.
    LEAST_ALLOCATED = "LeastAllocated"
    # Fewest free GPUs that still fit, which packs.
    MOST_ALLOCATED = "MostAllocated"


def choose(free: list[int], gpus: int, policy: NodeChoice) -> int | None:
    """The index of the node a pod claiming gpus lands on, or None if it fits none.

    Ties go to the lowest index, so a choice is deterministic.
    """
    fits = [i for i, f in enumerate(free) if f >= gpus]
    if not fits:
        return None
    if policy == NodeChoice.LEAST_ALLOCATED:
        return min(fits, key=lambda i: (-free[i], i))
    return min(fits, key=lambda i: (free[i], i))


def place(free: list[int], pods: list[int], policy: NodeChoice) -> tuple[list[int], list[int]] | None:
    """Place pods one at a time, in the order given.

    Returns the node index of each pod, in the order given, and the free GPUs
    left on each node. Returns None if any pod doesn't fit.
    """
    left = list(free)
    nodes = []
    for gpus in pods:
        i = choose(left, gpus, policy)
        if i is None:
            return None
        left[i] -= gpus
        nodes.append(i)
    return nodes, left


# An engine's placement: the pool it's on and the node index of each of its
# pods, in the order Shape.engine_pods lists them.
EnginePlacement = tuple[str, list[int]]


def place_replica(
    pools: dict[str, list[int]],
    engines: list[list[int]],
    policy: NodeChoice,
    *,
    largest_first: bool,
) -> tuple[list[EnginePlacement], dict[str, list[int]]] | None:
    """Place every engine of a replica on one pool each, all of its pods at once.

    pools are one cluster's pools of the replica's GPU kind, each a list of its
    nodes' free GPUs. engines are each engine's pods, as the GPUs each claims.
    Each engine takes the first pool, in the order given, that has room for all
    of its pods. Engines of one replica may land on different pools.

    largest_first places the engine with the largest pod first, and each
    engine's largest pods first, which packs best. Otherwise the smallest go
    first, which is how Modelplane's scheduler predicts placement today.

    Returns each engine's placement, in the order given, and the pools' free
    GPUs once the replica is placed. Returns None if any engine has no pool.
    """
    trial = dict(pools)
    order = sorted(range(len(engines)), key=lambda e: max(engines[e]), reverse=largest_first)
    placed: dict[int, EnginePlacement] = {}
    for e in order:
        pods = sorted(range(len(engines[e])), key=lambda p: engines[e][p], reverse=largest_first)
        for name, free in trial.items():
            result = place(free, [engines[e][p] for p in pods], policy)
            if result is None:
                continue
            nodes, left = result
            trial[name] = left
            by_pod = [0] * len(pods)
            for p, node in zip(pods, nodes, strict=True):
                by_pod[p] = node
            placed[e] = (name, by_pod)
            break
        else:
            return None
    return [placed[e] for e in range(len(engines))], trial
