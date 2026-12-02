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

"""Tests for a fleet scheduler's plan."""

import dataclasses

import pytest

from hack.fleetsim import fleet, plan, workload


def _replica(*, id: int, priority: int, serving_since: float | None) -> plan.Replica:  # noqa: A002  # Named for the field it sets.
    """A replica of its own deployment, serving since serving_since if that's set."""
    return plan.Replica(
        id=id,
        deployment=f"d{id}",
        priority=priority,
        shape=workload.medium(workload.H100, 4),
        wanted_at=0,
        state=fleet.State.SERVING,
        cluster="a",
        assigned_at=0,
        serving_since=serving_since,
        pods=(),
    )


@dataclasses.dataclass
class VictimsCase:
    """A test case for plan.choose_victims."""

    name: str
    reason: str
    candidates: list[plan.Replica]
    # The replica fits once victims holding this many GPUs are gone.
    need: int
    # The GPUs each candidate holds, by id.
    gpus: dict[int, int]
    # The ids of the victims, or None if no victims make it fit.
    want: list[int] | None


VICTIMS_CASES = [
    VictimsCase(
        name="LowestPriorityFirst",
        reason="Of a dev and a standard replica, either of which makes room, the dev one goes.",
        candidates=[
            _replica(id=1, priority=workload.STANDARD, serving_since=200),
            _replica(id=2, priority=workload.DEV, serving_since=100),
        ],
        need=4,
        gpus={1: 4, 2: 4},
        want=[2],
    ),
    VictimsCase(
        name="MostRecentFirst",
        reason="Of two dev replicas, the one that started serving most recently goes.",
        candidates=[
            _replica(id=1, priority=workload.DEV, serving_since=100),
            _replica(id=2, priority=workload.DEV, serving_since=200),
        ],
        need=4,
        gpus={1: 4, 2: 4},
        want=[2],
    ),
    VictimsCase(
        name="NotServingFirst",
        reason="A replica that isn't serving yet goes before one that is.",
        candidates=[
            _replica(id=1, priority=workload.DEV, serving_since=100),
            _replica(id=2, priority=workload.DEV, serving_since=None),
        ],
        need=4,
        gpus={1: 4, 2: 4},
        want=[2],
    ),
    VictimsCase(
        name="SparesWhatItCan",
        reason="Taking victims in order overshoots, so the first, which the second makes unneeded, is spared.",
        candidates=[
            _replica(id=1, priority=workload.DEV, serving_since=200),
            _replica(id=2, priority=workload.DEV, serving_since=100),
        ],
        need=8,
        gpus={1: 4, 2: 8},
        want=[2],
    ),
    VictimsCase(
        name="NotEnough",
        reason="When even every candidate doesn't make room, there are no victims.",
        candidates=[_replica(id=1, priority=workload.DEV, serving_since=100)],
        need=8,
        gpus={1: 4},
        want=None,
    ),
    VictimsCase(
        name="FitsAlready",
        reason="A replica that fits without preempting anything has no victims.",
        candidates=[_replica(id=1, priority=workload.DEV, serving_since=100)],
        need=0,
        gpus={1: 4},
        want=[],
    ),
]


@pytest.mark.parametrize("case", VICTIMS_CASES, ids=lambda case: case.name)
def test_victims(case: VictimsCase) -> None:
    """Choose_victims takes the fewest, least valuable victims that make room."""
    victims = plan.choose_victims(case.candidates, lambda vs: sum(case.gpus[v.id] for v in vs) >= case.need)
    got = None if victims is None else [v.id for v in victims]
    assert got == case.want, case.reason
