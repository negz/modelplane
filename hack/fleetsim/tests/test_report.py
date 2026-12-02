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


"""Tests for how runs are compared."""

import dataclasses
import math

import pytest

from hack.fleetsim import report


@dataclasses.dataclass
class CellCase:
    """A test case for report.cell."""

    name: str
    reason: str
    values: list[float]
    reference: list[float]
    better: int
    is_reference: bool
    want: str


CELL_CASES = [
    CellCase(
        name="Reference",
        reason="The reference variant's cell is just its mean.",
        values=[1, 2, 3],
        reference=[1, 2, 3],
        better=report.LESS,
        is_reference=True,
        want="2.0",
    ),
    CellCase(
        name="PairedDifference",
        reason="Another variant's cell has its mean, its mean difference and that mean's standard error, and its wins.",
        values=[2, 2, 5],
        reference=[1, 3, 2],
        better=report.LESS,
        is_reference=False,
        want="3.0 (+1.0 ± 1.2 SE, 1/3)",
    ),
    CellCase(
        name="MoreIsBetter",
        reason="Where more is better, a seed with a larger value counts as a win.",
        values=[2, 2, 5],
        reference=[1, 3, 2],
        better=report.MORE,
        is_reference=False,
        want="3.0 (+1.0 ± 1.2 SE, 2/3)",
    ),
    CellCase(
        name="SkipsNaN",
        reason="A seed where either variant has no value is left out of the comparison.",
        values=[2, math.nan, 4],
        reference=[1, 1, math.nan],
        better=report.LESS,
        is_reference=False,
        want="3.0 (+1.0 ± - SE, 0/1)",
    ),
    CellCase(
        name="LargeValues",
        reason="Large values are shown without decimals.",
        values=[1000, 1200],
        reference=[900, 900],
        better=report.MORE,
        is_reference=False,
        want="1,100 (+200 ± 100 SE, 2/2)",
    ),
    CellCase(
        name="Significant",
        reason="A mean difference beyond the paired t-test's 5% critical value is marked.",
        values=[5, 6, 7],
        reference=[1, 1, 1],
        better=report.MORE,
        is_reference=False,
        want="6.0 (+5.0* ± 0.6 SE, 3/3)",
    ),
]


@pytest.mark.parametrize("case", CELL_CASES, ids=lambda case: case.name)
def test_cell(case: CellCase) -> None:
    """Cell compares a variant with the reference seed by seed."""
    got = report.cell(case.values, case.reference, case.better, is_reference=case.is_reference)
    assert got == case.want, case.reason
