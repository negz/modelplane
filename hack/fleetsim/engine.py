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

"""The discrete-event engine: a clock and a queue of callbacks.

Events at the same time run in the order they were scheduled, so a run is a
deterministic function of its inputs.
"""

import collections.abc
import dataclasses
import heapq


@dataclasses.dataclass
class Event:
    """A scheduled callback. Cancel it to stop it running."""

    time: float
    fn: collections.abc.Callable[[], None]
    cancelled: bool = False

    def cancel(self) -> None:
        """Stop the callback running, if it hasn't already."""
        self.cancelled = True


# A process is a generator that yields how many seconds to wait before it
# resumes. It models something that takes time between steps, such as a
# scheduler pass waiting on a round trip to a cluster.
Process = collections.abc.Generator[float, None, None]


class Sim:
    """A clock and the events scheduled against it."""

    def __init__(self) -> None:
        """Start the clock at zero with nothing scheduled."""
        self.now = 0.0
        self._queue: list[tuple[float, int, Event]] = []
        self._seq = 0

    def at(self, time: float, fn: collections.abc.Callable[[], None]) -> Event:
        """Run fn at time, which mustn't be in the past."""
        if time < self.now:
            raise ValueError(f"can't schedule an event at {time}, before now ({self.now})")
        event = Event(time=time, fn=fn)
        heapq.heappush(self._queue, (time, self._seq, event))
        self._seq += 1
        return event

    def after(self, delay: float, fn: collections.abc.Callable[[], None]) -> Event:
        """Run fn delay seconds from now."""
        return self.at(self.now + delay, fn)

    def start(self, process: Process) -> None:
        """Run process until its first yield, then resume it each time its wait ends."""
        try:
            delay = next(process)
        except StopIteration:
            return
        self.after(delay, lambda: self.start(process))

    def run(self, until: float) -> None:
        """Run events in time order until the next one is after until, then set the clock to until."""
        while self._queue and self._queue[0][0] <= until:
            time, _, event = heapq.heappop(self._queue)
            if event.cancelled:
                continue
            self.now = time
            event.fn()
        self.now = until
