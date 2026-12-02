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

"""Standalone HTML report for Austin profiles.

The report is a single, self-contained HTML file with no external
dependencies, so that it can be shared as is (e.g. attached to a pull
request). It contains an interactive flame graph, a top view, and, for
profiles of asyncio applications (Python 3.14+), a task trace.

The profile data is reduced to a compact model before being embedded:

- frames are merged by (filename, function) into a call tree per thread,
  numbered in pre-order, so that a node's subtree is a contiguous range;
- samples are aggregated into a fixed number of time buckets, each holding
  the metrics of the call tree leaves observed within it, split by the
  idle/GC state of the samples. This keeps the size bounded while still
  allowing the report to slice the profile by time, thread and state;
- asyncio task reports are turned into position spans, running spans and
  await-time breakdowns per task.

The model is serialized as JSON, gzip-compressed and base64-encoded, and the
browser decompresses it with the native ``DecompressionStream`` API.
"""

import base64
import gzip
import json
import math
import typing as t
from array import array
from collections import Counter
from collections import defaultdict
from pathlib import Path

from austin.events import AustinFrame
from austin.events import AustinMetadata
from austin.events import AustinSample
from austin.events import AustinTask
from austin.format import STDIN
from austin.format import open_profile
from austin.format import stderr_progress

__version__ = "0.1.0"

ASSETS = Path(__file__).parent / "assets"

# Sample state flags.
IDLE = 1
GC = 2

# The default number of time buckets.
DEFAULT_BUCKETS = 400

# The maximum number of hot lines kept for each call tree node.
MAX_LINES = 8

# The timeline resolution is halved, down to MIN_BUCKETS, until it has at most
# MAX_RECORDS records.
MAX_RECORDS = 100_000
MIN_BUCKETS = 25

# The default pruning threshold, as a percentage of the samples.
DEFAULT_PRUNE = 0.01

# The frame that stands for the pruned subtrees of a node.
PRUNED = AustinFrame("", "…", 0)

ThreadKey = t.Tuple[int, t.Optional[int], str]
StackKey = t.Tuple[AustinFrame, ...]
PathKey = t.Tuple[int, t.Optional[StackKey]]


class _Task:
    """The accumulated state of an asyncio task."""

    __slots__ = (
        "id",
        "name",
        "owner",
        "start",
        "end",
        "positions",
        "running",
        "waiters",
    )

    def __init__(self, task_id: int, name: t.Optional[str], owner: int) -> None:
        self.id = task_id
        self.name = name
        self.owner = owner
        self.start: t.Optional[int] = None
        self.end: t.Optional[int] = None
        # [sample index, stack id, await time] position changes. The await
        # time is the time the task spent suspended at that position.
        self.positions: t.List[t.List[int]] = []
        # [start, end, time] sample index runs during which the task was
        # running, with the time of the samples of the run.
        self.running: t.List[t.List[int]] = []
        self.waiters: t.Set[int] = set()

    def run(self, index: int, time: int) -> None:
        """Mark the task as running at the given sample."""
        if self.running and self.running[-1][1] == index:
            self.running[-1][1] = index + 1
            self.running[-1][2] += time
        else:
            self.running.append([index, index + 1, time])


class HtmlReport:
    """Austin HTML report generator.

    Feed it with metadata and samples, in stream order, and then call
    ``asdict`` to get the report model, or ``dump`` to write the HTML report.
    """

    def __init__(
        self, name: str, buckets: int = DEFAULT_BUCKETS, prune: float = DEFAULT_PRUNE
    ) -> None:
        self.name = name
        self.buckets = max(1, buckets)
        self.prune = max(0.0, prune)
        self.metadata: t.Dict[str, str] = {}

        self.strings: t.List[str] = []
        self._string_map: t.Dict[str, int] = {}

        # Frames are (filename, function) pairs.
        self.frames: t.List[t.Tuple[int, int]] = []
        self._frame_map: t.Dict[t.Tuple[str, str], int] = {}

        # Call tree. Thread roots have frame -1. Nodes are numbered in
        # creation order, so a node always comes after its parent.
        self._parent: t.List[int] = []
        self._frame: t.List[int] = []
        self._children: t.Dict[t.Tuple[int, int], int] = {}

        self.threads: t.List[ThreadKey] = []
        self._thread_map: t.Dict[ThreadKey, int] = {}  # thread -> root node
        self._thread_index: t.Dict[ThreadKey, int] = {}

        # Stack -> node path cache, per thread root, with the number of
        # samples of each stack (for the line hits).
        self._paths: t.Dict[PathKey, t.List[int]] = {}
        self._path_counts: t.Dict[PathKey, int] = Counter()

        # Samples: leaf node, flags, time, memory allocated, memory released.
        self._s_node = array("l")
        self._s_flags = array("b")
        self._s_time = array("q")
        self._s_alloc = array("q")
        self._s_free = array("q")
        self.has_time = False
        self.has_memory = False
        self.has_idle = False
        self.has_gc = False

        # Asyncio tasks
        self.tasks: t.Dict[int, _Task] = {}
        self._task_order: t.List[int] = []
        self.stacks: t.List[t.List[int]] = []
        self._stack_map: t.Dict[StackKey, int] = {}
        self._last_trees: t.Dict[int, t.Tuple[AustinTask, ...]] = {}

        # Differential profile, if any
        self.diff: t.Optional[t.Dict[str, t.Any]] = None

    # ---- Interning ----------------------------------------------------------

    def _string(self, s: str) -> int:
        try:
            return self._string_map[s]
        except KeyError:
            self._string_map[s] = index = len(self.strings)
            self.strings.append(s)
            return index

    def _frame_id(self, frame: AustinFrame) -> int:
        return self._frame_key_id((frame.filename, frame.function))

    def _frame_key_id(self, key: t.Tuple[str, str]) -> int:
        try:
            return self._frame_map[key]
        except KeyError:
            self._frame_map[key] = index = len(self.frames)
            self.frames.append((self._string(key[0]), self._string(key[1])))
            return index

    def _stack_id(self, frames: StackKey) -> int:
        try:
            return self._stack_map[frames]
        except KeyError:
            self._stack_map[frames] = index = len(self.stacks)
            self.stacks.append([self._frame_id(f) for f in frames])
            return index

    def _new_node(self, parent: int, frame: int) -> int:
        index = len(self._parent)
        self._parent.append(parent)
        self._frame.append(frame)
        return index

    def _node(self, parent: int, frame: int) -> int:
        key = (parent, frame)
        try:
            return self._children[key]
        except KeyError:
            self._children[key] = index = self._new_node(parent, frame)
            return index

    def _thread_root(self, sample: AustinSample) -> t.Tuple[int, int]:
        key = (sample.pid, sample.iid, sample.thread)
        try:
            return self._thread_map[key], self._thread_index[key]
        except KeyError:
            self._thread_map[key] = root = self._new_node(-1, -1)
            self._thread_index[key] = index = len(self.threads)
            self.threads.append(key)
            return root, index

    def _path(self, root: int, frames: t.Optional[StackKey]) -> t.List[int]:
        key = (root, frames)
        self._path_counts[key] += 1
        try:
            return self._paths[key]
        except KeyError:
            path = [root]
            node = root
            for frame in frames or ():
                node = self._node(node, self._frame_id(frame))
                path.append(node)
            self._paths[key] = path
            return path

    # ---- Input --------------------------------------------------------------

    def add_metadata(self, metadata: AustinMetadata) -> None:
        """Add a metadata event."""
        self.metadata[metadata.name] = metadata.value

    def add_sample(self, sample: AustinSample) -> None:
        """Add a sample."""
        index = len(self._s_node)
        root, thread = self._thread_root(sample)
        path = self._path(root, sample.frames)

        flags = (IDLE if sample.idle else 0) | (GC if sample.gc else 0)
        time = sample.metrics.time
        memory = sample.metrics.memory

        # The idle and GC filters are only useful if some samples are.
        self.has_idle |= bool(sample.idle)
        self.has_gc |= bool(sample.gc)
        if time is not None:
            self.has_time = True
        if memory is not None:
            self.has_memory = True

        self._s_node.append(path[-1])
        self._s_flags.append(flags)
        self._s_time.append(time or 0)
        self._s_alloc.append(memory if memory and memory > 0 else 0)
        self._s_free.append(-memory if memory and memory < 0 else 0)

        if sample.tasks or sample.task_reports or sample.running_task is not None:
            self._add_tasks(sample, index, thread)

    def _task(self, task_id: int, name: t.Optional[str], owner: int) -> _Task:
        try:
            task = self.tasks[task_id]
        except KeyError:
            task = self.tasks[task_id] = _Task(task_id, name, owner)
            self._task_order.append(task_id)
        if name is not None:
            task.name = name
        return task

    def _add_tasks(self, sample: AustinSample, index: int, thread: int) -> None:
        # Waiter edges, from the task trees. The reader returns the same trees
        # until the task state changes, so we only walk them when they do.
        if sample.tasks is not self._last_trees.get(thread):
            self._last_trees[thread] = sample.tasks
            stack = list(sample.tasks)
            while stack:
                tree = stack.pop()
                self._task(tree.task_id, tree.name, thread)
                for awaited in tree.awaiting:
                    self._task(awaited.task_id, awaited.name, thread).waiters.add(
                        tree.task_id
                    )
                    stack.append(awaited)

        for report in sample.task_reports:
            task = self._task(report.task_id, report.name, thread)
            if report.previous is not None and report.elapsed:
                # The elapsed time is for the position this report replaces,
                # which is the latest one we know of.
                previous = self._stack_id(report.previous)
                if task.positions and task.positions[-1][1] == previous:
                    task.positions[-1][2] += report.elapsed
                else:
                    task.positions.append([index, previous, report.elapsed])
            if report.closing:
                task.end = index
            elif report.frames != report.previous:
                if task.start is None:
                    task.start = index
                task.positions.append([index, self._stack_id(report.frames), 0])

        if sample.running_task is not None:
            task = self._task(sample.running_task, None, thread)
            if task.start is None:
                task.start = index
            task.run(index, sample.metrics.time or 0)

    # ---- Output -------------------------------------------------------------

    def _prune(self, n: int) -> t.Tuple[t.List[int], t.List[int], t.List[int]]:
        """Prune the call tree.

        Nodes seen in fewer samples than the pruning threshold are too small to
        ever be visible. Each pruned subtree is folded into a single child of
        its nearest kept ancestor, labelled with the PRUNED frame, so that
        the totals and the own values of the kept nodes are not affected.

        Return the parent and frame of each node, with the folded nodes
        appended, and the node that each original node maps to.
        """
        parent = list(self._parent)
        frame = list(self._frame)
        size = len(parent)
        target = list(range(size))

        threshold = math.ceil(n * self.prune / 100)
        if threshold <= 1:
            return parent, frame, target

        counts = [0] * size
        for node in self._s_node:
            counts[node] += 1
        for i in range(size - 1, -1, -1):
            if parent[i] >= 0:
                counts[parent[i]] += counts[i]

        pruned_frame = -1
        folded: t.Dict[int, int] = {}
        for i in range(size):
            p = parent[i]
            if p < 0 or counts[i] >= threshold:
                continue
            if target[p] != p:
                # Inside a pruned subtree
                target[i] = target[p]
                continue
            try:
                target[i] = folded[p]
            except KeyError:
                if pruned_frame < 0:
                    pruned_frame = self._frame_id(PRUNED)
                folded[p] = target[i] = len(parent)
                parent.append(p)
                frame.append(pruned_frame)

        return parent, frame, target

    def asdict(self) -> t.Dict[str, t.Any]:
        """Return the report model."""
        n = len(self._s_node)
        old_parent, old_frame, target = self._prune(n)
        size = len(target)

        # Number the kept nodes in pre-order, thread by thread, so that the
        # subtree of each node is a contiguous range.
        children: t.List[t.List[int]] = [[] for _ in old_parent]
        for i, p in enumerate(old_parent):
            if p >= 0 and (i >= size or target[i] == i):
                children[p].append(i)
        order: t.List[int] = []
        stack = [self._thread_map[key] for key in reversed(self.threads)]
        while stack:
            node = stack.pop()
            order.append(node)
            stack.extend(reversed(children[node]))
        del children

        remap = [-1] * len(old_parent)
        for new, old in enumerate(order):
            remap[old] = new
        parent = [remap[old_parent[i]] if old_parent[i] >= 0 else -1 for i in order]
        frame = [old_frame[i] for i in order]
        node_of = [remap[target[i]] for i in range(size)]

        # Hot lines per kept node, by sample count.
        line_hits: t.Dict[t.Tuple[int, int], int] = Counter()
        for path_key, count in self._path_counts.items():
            for node, f in zip(self._paths[path_key][1:], path_key[1] or ()):
                if target[node] == node:
                    line_hits[(remap[node], f.line)] += count
        node_lines: t.Dict[int, t.List[t.Tuple[int, int]]] = defaultdict(list)
        for (node, line), count in line_hits.items():
            node_lines[node].append((line, count))
        lines = {
            str(node): [
                v
                for line_count in sorted(hits, key=lambda x: -x[1])[:MAX_LINES]
                for v in line_count
            ]
            for node, hits in node_lines.items()
        }

        # Time buckets. Each bucket is a run of consecutive samples; Austin
        # samples every thread at each sampling cycle, so the sample index is a
        # good proxy for time.
        buckets = min(self.buckets, n) or 1
        records: t.Dict[t.Tuple[int, int, int], t.List[int]] = {}
        for i in range(n):
            key = (i * buckets // n, node_of[self._s_node[i]], self._s_flags[i])
            try:
                r = records[key]
            except KeyError:
                r = records[key] = [0, 0, 0, 0]
            r[0] += 1
            r[1] += self._s_time[i]
            r[2] += self._s_alloc[i]
            r[3] += self._s_free[i]

        # Keep the size of the timeline in check, by halving its resolution.
        while len(records) > MAX_RECORDS and buckets >= 2 * MIN_BUCKETS:
            if buckets % 2:
                break
            buckets //= 2
            merged: t.Dict[t.Tuple[int, int, int], t.List[int]] = {}
            for (b, node, flags), values in records.items():
                key = (b // 2, node, flags)
                try:
                    r = merged[key]
                except KeyError:
                    merged[key] = list(values)
                    continue
                for k, v in enumerate(values):
                    r[k] += v
            records = merged

        # Only keep the frames, and strings, that are still referenced.
        frame_map: t.Dict[int, int] = {}
        string_map: t.Dict[int, int] = {}
        strings: t.List[str] = []
        frames: t.List[int] = []

        def new_frame(f: int) -> int:
            try:
                return frame_map[f]
            except KeyError:
                frame_map[f] = index = len(frame_map)
                for s in self.frames[f]:
                    try:
                        frames.append(string_map[s])
                    except KeyError:
                        string_map[s] = len(strings)
                        frames.append(len(strings))
                        strings.append(self.strings[s])
                return index

        frame = [new_frame(f) if f >= 0 else -1 for f in frame]
        stacks = [[new_frame(f) for f in stack] for stack in self.stacks]
        diff = self._diff_dict(new_frame)
        pruned = self._frame_map.get((PRUNED.filename, PRUNED.function))
        pruned = frame_map.get(pruned) if pruned is not None else None

        series: t.Dict[str, t.List[int]] = {
            "bucket": [],
            "node": [],
            "flags": [],
            "count": [],
        }
        if self.has_time:
            series["time"] = []
        if self.has_memory:
            series["alloc"] = []
            series["free"] = []
        for (b, node, flags), (count, time, alloc, free) in sorted(records.items()):
            series["bucket"].append(b)
            series["node"].append(node)
            series["flags"].append(flags)
            series["count"].append(count)
            if self.has_time:
                series["time"].append(time)
            if self.has_memory:
                series["alloc"].append(alloc)
                series["free"].append(free)

        return {
            "version": 1,
            "exporter": f"mojo2html {__version__}",
            "name": self.name,
            "metadata": self.metadata,
            "samples": n,
            "buckets": buckets,
            "flags": {"idle": self.has_idle, "gc": self.has_gc},
            "pruned": pruned,
            "strings": strings,
            "frames": frames,
            "threads": [
                {"pid": pid, "iid": iid, "name": name, "node": remap[root]}
                for (pid, iid, name), root in (
                    (key, self._thread_map[key]) for key in self.threads
                )
            ],
            "tree": {"parent": parent, "frame": frame},
            "lines": lines,
            "series": series,
            "stacks": stacks,
            "tasks": [self._task_dict(self.tasks[i], n) for i in self._task_order],
            "diff": diff,
        }

    def set_diff(self, diff: t.Dict[str, t.Any]) -> None:
        """Add a diff model (see austin.format.html.diff.compare)."""
        self.diff = diff

    def _diff_dict(
        self, new_frame: t.Callable[[int], int]
    ) -> t.Optional[t.Dict[str, t.Any]]:
        if self.diff is None:
            return None
        pruned = (PRUNED.filename, PRUNED.function)
        stacks = [
            [
                new_frame(self._frame_key_id(key))
                for key in (stack if stack is not None else (pruned,))
            ]
            for stack in self.diff["stacks"]
        ]
        return {**self.diff, "stacks": stacks}

    @staticmethod
    def _task_dict(task: _Task, n: int) -> t.Dict[str, t.Any]:
        start = task.start
        if start is None:
            start = task.positions[0][0] if task.positions else 0
        return {
            "id": task.id,
            "name": task.name,
            "thread": task.owner,
            "start": start,
            "end": task.end if task.end is not None else n,
            "closed": task.end is not None,
            "waiters": sorted(task.waiters),
            "positions": [v for p in task.positions for v in p],
            "running": [v for r in task.running for v in r],
        }

    def html(self, title: t.Optional[str] = None) -> str:
        """Return the HTML report."""
        data = json.dumps(self.asdict(), separators=(",", ":")).encode()
        payload = base64.b64encode(gzip.compress(data, 9, mtime=0)).decode()

        template = (ASSETS / "report.html").read_text(encoding="utf-8")
        logo = (ASSETS / "logo.svg").read_text(encoding="utf-8").strip()
        # The favicon keeps the glasses visible on dark browser tabs.
        favicon = logo.replace(
            "<g ",
            "<style>@media (prefers-color-scheme: dark)"
            "{.glasses{stroke:#9db8ff}}</style><g ",
            1,
        )
        replacements = {
            "{{title}}": _escape(title or f"{self.name} · Austin profile"),
            "{{favicon}}": "data:image/svg+xml;base64,"
            + base64.b64encode(favicon.encode()).decode(),
            "{{logo}}": logo,
            "{{style}}": (ASSETS / "report.css").read_text(encoding="utf-8"),
            "{{script}}": (ASSETS / "report.js").read_text(encoding="utf-8"),
            "{{data}}": payload,
        }
        for k, v in replacements.items():
            template = template.replace(k, v)
        return template

    def dump(self, stream: t.TextIO, title: t.Optional[str] = None) -> None:
        """Write the HTML report to a text stream."""
        stream.write(self.html(title))


def _escape(s: str) -> str:
    import html

    return html.escape(s, quote=True)


def mojo2html(
    path: t.Union[str, Path],
    buckets: int = DEFAULT_BUCKETS,
    name: t.Optional[str] = None,
    progress: bool = False,
    prune: float = DEFAULT_PRUNE,
    run: t.Optional[t.Any] = None,
) -> HtmlReport:
    """Build an HTML report from a MOJO or collapsed stack file.

    A path of ``-`` reads the profile from the standard input. If ``run`` is
    given (a ``austin.format.html.diff.Run``), it is fed with the same events,
    so that the input is read only once.
    """
    stdin = str(path) == STDIN
    report = HtmlReport(name or ("stdin" if stdin else Path(path).name), buckets, prune)
    on_progress = (
        stderr_progress(f"Reading {path} ...") if progress and not stdin else None
    )
    with open_profile(path, on_progress) as events:
        for event in events:
            if isinstance(event, AustinSample):
                report.add_sample(event)
            elif isinstance(event, AustinMetadata):
                report.add_metadata(event)
            if run is not None:
                run.feed(event)
    return report


def main() -> None:
    """mojo2html entry point."""
    from argparse import ArgumentParser

    from austin.format.html.diff import DiffError
    from austin.format.html.diff import Run
    from austin.format.html.diff import compare

    arg_parser = ArgumentParser(
        prog="mojo2html",
        description=(
            "Convert an Austin profile into a self-contained interactive HTML "
            "report, with a flame graph, a top view and, for asyncio "
            "applications, a task trace. The report has no external "
            "dependencies, so it can be shared as a single file. With --base, "
            "the report also shows how the profile differs from a baseline."
        ),
    )

    arg_parser.add_argument(
        "input",
        type=Path,
        help=(
            "The input MOJO or collapsed stack file containing Austin samples. "
            "Use - to read from the standard input, e.g. to pipe the output of "
            "Austin: austin -P python app.py | mojo2html - report.html"
        ),
    )
    arg_parser.add_argument(
        "output",
        type=Path,
        nargs="?",
        help=(
            "The output HTML file. Defaults to the input file with .html suffix, "
            "and is required when reading from the standard input."
        ),
    )
    arg_parser.add_argument(
        "--base",
        type=Path,
        help="A baseline profile to compare the input against.",
    )
    arg_parser.add_argument("-t", "--title", type=str, help="The report title.")
    arg_parser.add_argument(
        "-b",
        "--buckets",
        type=int,
        default=DEFAULT_BUCKETS,
        help=(
            "The resolution of the timeline, in time buckets. Higher values "
            "produce larger reports; the resolution is reduced automatically "
            f"for very large profiles. Defaults to {DEFAULT_BUCKETS}."
        ),
    )
    arg_parser.add_argument(
        "-p",
        "--prune",
        type=float,
        default=DEFAULT_PRUNE,
        help=(
            "Fold the call stacks seen in fewer than this percentage of the "
            "samples, which are too small to be visible, to keep the report "
            f"compact. Use 0 to keep everything. Defaults to {DEFAULT_PRUNE}."
        ),
    )
    arg_parser.add_argument("-V", "--version", action="version", version=__version__)

    args = arg_parser.parse_args()

    stdin = str(args.input) == STDIN
    if stdin and args.output is None:
        arg_parser.error("an output file is required when reading from stdin")
    if stdin and args.base is not None and str(args.base) == STDIN:
        arg_parser.error("the input and the base cannot both be read from stdin")
    output = args.output or args.input.with_suffix(".html")

    try:
        # The base is read first: if it comes from stdin, the input is a file.
        base = Run.load(args.base) if args.base is not None else None
        target = Run("stdin" if stdin else args.input.name) if base else None
        report = mojo2html(
            args.input, args.buckets, progress=True, prune=args.prune, run=target
        )
        if base is not None and target is not None:
            target.check()
            report.set_diff(compare(base, target, prune=args.prune))
    except FileNotFoundError as e:
        print(f"No such input file: {e.filename}")
        exit(1)
    except DiffError as e:
        print(f"Cannot compare the profiles: {e}")
        exit(1)

    if not report.metadata.get("mode") and not len(report._s_node):
        print(f"Invalid input file: {args.input}")
        exit(1)

    with output.open("w", encoding="utf-8") as fout:
        report.dump(fout, args.title)

    print(f"Report written to {output}")


if __name__ == "__main__":
    main()
