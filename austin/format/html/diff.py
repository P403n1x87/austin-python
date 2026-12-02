# This file is part of "austin-python" which is released under GPL.
#
# See file LICENCE or go to http://www.gnu.org/licenses/ for full license
# details.
#
# austin-python is a Python wrapper around Austin, the CPython frame stack
# sampler.
#
# Copyright (c) 2018-2026 Gabriele N. Tornetta <phoenix1987@gmail.com>.
# All rights reserved.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Differential profiles.

This follows the algebraic model of flame graphs of G. N. Tornetta, "On the
Algebraic Properties of Flame Graphs" (arXiv:2301.08941). A flame graph is a
vector over the stacks, mapping each stack to its own value, and the
difference of two flame graphs, Δ = f₂ - f₁, decomposes into four flame graphs
with disjoint supports,

    Δ = (Δ⁺ₐ + Δ⁺g) - (Δ⁻d + Δ⁻s)

of the stacks that appeared, grew, disappeared and shrank respectively.

Stacks are matched across profiles by an equivalence relation on frames: two
frames are equivalent if they have the same file name and function name, so
that edits that only move code around do not break the matching. Threads are
not part of the stacks, since process and thread identifiers differ from one
run to another.
"""

import typing as t
from collections import Counter
from pathlib import Path

from austin.events import AustinEvent
from austin.events import AustinMetadata
from austin.events import AustinSample
from austin.format import STDIN
from austin.format import open_profile

FrameKey = t.Tuple[str, str]
Stack = t.Tuple[FrameKey, ...]

# All the metrics, with the same keys as the report, and those of each mode.
METRICS = ("cpu", "wall", "alloc", "free", "count")
MODE_METRICS = {
    "cpu": ("cpu", "count"),
    "wall": ("wall", "count"),
    "memory": ("alloc", "free", "count"),
    "full": ("cpu", "wall", "alloc", "free", "count"),
}


class DiffError(Exception):
    """Raised when profiles cannot be compared."""


class Run:
    """A flame graph: the own value of each stack, for each metric."""

    def __init__(self, name: str, mode: t.Optional[str] = None) -> None:
        self.name = name
        self.mode = mode
        self.values: t.Dict[Stack, t.List[int]] = {}
        self._stack_keys: t.Dict[int, Stack] = {}
        self._frames: t.List[t.Any] = []

    @property
    def metrics(self) -> t.Tuple[str, ...]:
        """The metrics of the profiling mode of the run."""
        return MODE_METRICS.get(self.mode or "", ())

    @classmethod
    def load(cls, path: t.Union[str, Path]) -> "Run":
        """Load a run from a MOJO or collapsed stack file (``-`` for stdin)."""
        run = cls("stdin" if str(path) == STDIN else Path(path).name)
        with open_profile(path) as events:
            for event in events:
                run.feed(event)
        run.check()
        return run

    def feed(self, event: AustinEvent) -> None:
        """Add an event to the run."""
        if isinstance(event, AustinMetadata):
            if event.name == "mode":
                self.mode = event.value
        elif isinstance(event, AustinSample):
            frames = event.frames or ()
            # Samples of repeated stacks share the frame tuple.
            try:
                stack = self._stack_keys[id(frames)]
            except KeyError:
                stack = tuple((f.filename, f.function) for f in frames)
                if len(self._stack_keys) > 100_000:
                    self._stack_keys.clear()
                    self._frames.clear()
                # Keep the frames alive, so that their id stays unique.
                self._stack_keys[id(frames)] = stack
                self._frames.append(frames)
            self.add(stack, event)

    def check(self) -> None:
        """Check that the run can be compared."""
        if self.mode not in MODE_METRICS:
            raise DiffError(f"{self.name}: unknown profiling mode {self.mode!r}")

    def add(self, stack: Stack, sample: AustinSample) -> None:
        """Add a sample to the run."""
        time = sample.metrics.time or 0
        memory = sample.metrics.memory or 0
        try:
            v = self.values[stack]
        except KeyError:
            v = self.values[stack] = [0, 0, 0, 0, 0]
        v[0] += 0 if sample.idle else time  # cpu
        v[1] += time  # wall
        v[2] += memory if memory > 0 else 0  # alloc
        v[3] += -memory if memory < 0 else 0  # free
        v[4] += 1  # count


def compare(base: Run, target: Run, prune: float = 0.0) -> t.Dict[str, t.Any]:
    """Compare two runs.

    Return the diff model, with the stacks as tuples of frame keys, and the
    flame graphs of both runs for each metric. Stacks that are smaller than
    ``prune`` percent of the larger of the two profiles, in the main metric of
    the mode, are folded into a single residual entry, the stack None.
    """
    if base.mode != target.mode:
        raise DiffError(
            f"Cannot compare a {base.mode} mode profile with a {target.mode} one"
        )
    metrics = base.metrics
    columns = [METRICS.index(m) for m in metrics]

    stacks: t.List[Stack] = sorted(
        set(base.values) | set(target.values), key=lambda s: (len(s), s)
    )
    zero = [0] * len(METRICS)
    pairs = [(base.values.get(s, zero), target.values.get(s, zero)) for s in stacks]
    norms = {
        m: (sum(a[k] for a, _ in pairs), sum(b[k] for _, b in pairs))
        for m, k in zip(metrics, columns)
    }

    # Keep the stacks that are large enough in the main metric.
    main, k0 = metrics[0], columns[0]
    threshold = max(norms[main]) * prune / 100
    kept = [i for i, (a, b) in enumerate(pairs) if max(a[k0], b[k0]) >= threshold]
    folded = len(kept) < len(stacks)

    values: t.Dict[str, t.Dict[str, t.List[int]]] = {}
    for m, k in zip(metrics, columns):
        base_values = [pairs[i][0][k] for i in kept]
        target_values = [pairs[i][1][k] for i in kept]
        if folded:
            base_values.append(norms[m][0] - sum(base_values))
            target_values.append(norms[m][1] - sum(target_values))
        values[m] = {"base": base_values, "target": target_values}

    return {
        "base": base.name,
        "target": target.name,
        "mode": base.mode,
        "metrics": list(metrics),
        "stacks": [stacks[i] for i in kept] + ([None] if folded else []),
        "values": values,
    }


def components(base: t.List[int], target: t.List[int]) -> t.Dict[str, int]:
    """The norms of the four components of Δ (Δ⁺ₐ, Δ⁺g, Δ⁻d, Δ⁻s)."""
    out: t.Dict[str, int] = Counter()
    for a, b in zip(base, target):
        if a == 0 and b > 0:
            out["appeared"] += b
        elif b == 0 and a > 0:
            out["disappeared"] += a
        elif b > a:
            out["grown"] += b - a
        elif a > b:
            out["shrunk"] += a - b
    return dict(out)
