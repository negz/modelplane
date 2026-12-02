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

"""Tests for node choice and fit."""

import dataclasses

import pytest

from hack.fleetsim import fit

LEAST = fit.NodeChoice.LEAST_ALLOCATED
MOST = fit.NodeChoice.MOST_ALLOCATED


@dataclasses.dataclass
class ChooseCase:
    """A test case for fit.choose."""

    name: str
    reason: str
    free: list[int]
    gpus: int
    policy: fit.NodeChoice
    want: int | None


CHOOSE_CASES = [
    ChooseCase(
        name="LeastAllocatedSpreads",
        reason="LeastAllocated picks the node with the most free GPUs.",
        free=[2, 8, 4],
        gpus=1,
        policy=LEAST,
        want=1,
    ),
    ChooseCase(
        name="MostAllocatedPacks",
        reason="MostAllocated picks the node with the fewest free GPUs that still fit.",
        free=[2, 8, 4],
        gpus=1,
        policy=MOST,
        want=0,
    ),
    ChooseCase(
        name="MostAllocatedSkipsSmall",
        reason="MostAllocated never picks a node the pod doesn't fit on.",
        free=[1, 8, 4],
        gpus=2,
        policy=MOST,
        want=2,
    ),
    ChooseCase(
        name="TiesGoLowest",
        reason="Nodes with equally many free GPUs tie, and the tie goes to the lowest index.",
        free=[4, 8, 8],
        gpus=4,
        policy=LEAST,
        want=1,
    ),
    ChooseCase(
        name="FitsNowhere",
        reason="A pod that fits no node gets no node.",
        free=[1, 1],
        gpus=2,
        policy=LEAST,
        want=None,
    ),
]


@pytest.mark.parametrize("case", CHOOSE_CASES, ids=lambda case: case.name)
def test_choose(case: ChooseCase) -> None:
    """Choose picks the node a pod lands on by policy."""
    got = fit.choose(case.free, case.gpus, case.policy)
    assert got == case.want, case.reason


@dataclasses.dataclass
class PlaceReplicaCase:
    """A test case for fit.place_replica."""

    name: str
    reason: str
    pools: dict[str, list[int]]
    engines: list[list[int]]
    policy: fit.NodeChoice
    largest_first: bool
    want: tuple[list[fit.EnginePlacement], dict[str, list[int]]] | None


PLACE_REPLICA_CASES = [
    PlaceReplicaCase(
        name="SmallestFirstMisses",
        reason="Placing the 1-GPU pod first on the emptiest node leaves no node for the 4-GPU pod.",
        pools={"a": [4, 2]},
        engines=[[4, 1]],
        policy=LEAST,
        largest_first=False,
        want=None,
    ),
    PlaceReplicaCase(
        name="LargestFirstFits",
        reason="Placing the 4-GPU pod first leaves the 1-GPU pod room, and placements follow the engine's pod order.",
        pools={"a": [4, 2]},
        engines=[[4, 1]],
        policy=LEAST,
        largest_first=True,
        want=([("a", [0, 1])], {"a": [0, 1]}),
    ),
    PlaceReplicaCase(
        name="EnginesOnDifferentPools",
        reason="Each engine takes the first pool with room for all its pods, so a replica's engines can split.",
        pools={"a": [2], "b": [8]},
        engines=[[2], [8]],
        policy=LEAST,
        largest_first=False,
        want=([("a", [0]), ("b", [0])], {"a": [0], "b": [0]}),
    ),
    PlaceReplicaCase(
        name="EngineNeverSplits",
        reason="An engine's pods all land on one pool, so two 1-GPU pods don't fit two pools with one free GPU each.",
        pools={"a": [1], "b": [1]},
        engines=[[1, 1]],
        policy=LEAST,
        largest_first=False,
        want=None,
    ),
    PlaceReplicaCase(
        name="MostAllocatedPacksPods",
        reason="MostAllocated stacks an engine's pods on the fullest node that fits them.",
        pools={"a": [8, 3]},
        engines=[[1, 1, 1]],
        policy=MOST,
        largest_first=True,
        want=([("a", [1, 1, 1])], {"a": [8, 0]}),
    ),
]


@pytest.mark.parametrize("case", PLACE_REPLICA_CASES, ids=lambda case: case.name)
def test_place_replica(case: PlaceReplicaCase) -> None:
    """Place_replica places every engine of a replica on one pool, or reports it doesn't fit."""
    got = fit.place_replica(case.pools, case.engines, case.policy, largest_first=case.largest_first)
    assert got == case.want, case.reason
