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


"""Tests for the demand a run generates."""

import dataclasses

import pytest

from hack.fleetsim import workload


@dataclasses.dataclass
class DailyCase:
    """A test case for workload.daily."""

    name: str
    reason: str
    t: float
    want: float


# The default demand peaks at 15:00, with an amplitude of 0.4.
DAILY_CASES = [
    DailyCase(name="Peak", reason="Demand is whole at the daily peak.", t=15 * workload.HOUR, want=1.0),
    DailyCase(
        name="Trough",
        reason="Demand falls by the amplitude twelve hours after the peak.",
        t=3 * workload.HOUR,
        want=0.6,
    ),
    DailyCase(name="Ramp", reason="Demand is halfway six hours before the peak.", t=9 * workload.HOUR, want=0.8),
    DailyCase(
        name="NextDay",
        reason="The cycle repeats each day.",
        t=workload.DAY + 3 * workload.HOUR,
        want=0.6,
    ),
]


@pytest.mark.parametrize("case", DAILY_CASES, ids=lambda case: case.name)
def test_daily(case: DailyCase) -> None:
    """Daily scales serving demand through the day."""
    got = workload.daily(workload.Demand(), case.t)
    assert got == pytest.approx(case.want), case.reason
