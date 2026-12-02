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

import base64
import gzip
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from austin.events import AustinFrame
from austin.events import AustinMetadata
from austin.events import AustinMetrics
from austin.events import AustinSample
from austin.events import AustinTask
from austin.events import AustinTaskReport
from austin.format import open_profile
from austin.format.collapsed_stack import parse_collapsed_stack
from austin.format.html import GC
from austin.format.html import IDLE
from austin.format.html import HtmlReport
from austin.format.html import main
from austin.format.html import mojo2html


def payload(html: str) -> dict:
    """Extract the embedded profile data from an HTML report."""
    m = re.search(
        r'<script type="application/octet-stream" id="profile-data">([^<]*)</script>',
        html,
    )
    assert m is not None
    return json.loads(gzip.decompress(base64.b64decode(m.group(1))))


def stack_values(data: dict, metric: str = "time") -> dict:
    """Map each call stack, as a tuple of function names, to its value."""
    frames = data["frames"]
    strings = data["strings"]
    parent = data["tree"]["parent"]
    frame = data["tree"]["frame"]

    def path(node: int) -> tuple:
        names = []
        while node >= 0 and frame[node] >= 0:
            names.append(strings[frames[2 * frame[node] + 1]])
            node = parent[node]
        return tuple(reversed(names))

    values: dict = {}
    for node, value in zip(data["series"]["node"], data["series"][metric]):
        values[path(node)] = values.get(path(node), 0) + value
    return values


def test_html_tree_is_preorder(datapath: Path):
    data = mojo2html(datapath / "test.mojo").asdict()

    parent = data["tree"]["parent"]
    frame = data["tree"]["frame"]
    roots = [t["node"] for t in data["threads"]]

    assert len(roots) == 2
    for i, p in enumerate(parent):
        assert p < i
        assert (p == -1) == (i in roots) == (frame[i] == -1)

    # Each subtree is a contiguous range of nodes
    end = list(range(1, len(parent) + 1))
    for i in reversed(range(len(parent))):
        if parent[i] >= 0:
            end[parent[i]] = max(end[parent[i]], end[i])
    for i, p in enumerate(parent):
        if p >= 0:
            assert p < i < end[p]


def test_html_preserves_metrics(datapath: Path):
    data = mojo2html(datapath / "test.mojo", prune=0).asdict()

    with open_profile(datapath / "test.mojo") as events:
        samples = [e for e in events if isinstance(e, AustinSample)]

    assert data["samples"] == len(samples)
    assert sum(data["series"]["count"]) == len(samples)
    assert sum(data["series"]["time"]) == sum(s.metrics.time or 0 for s in samples)
    assert data["metadata"]["mode"] == "wall"

    expected: dict = {}
    for s in samples:
        key = tuple(f.function for f in s.frames or ())
        expected[key] = expected.get(key, 0) + (s.metrics.time or 0)
    assert stack_values(data) == expected


def test_html_pruning_preserves_totals(datapath: Path):
    full = mojo2html(datapath / "test.mojo", prune=0).asdict()
    pruned = mojo2html(datapath / "test.mojo", prune=1).asdict()

    assert full["pruned"] is None
    assert pruned["pruned"] is not None
    assert len(pruned["tree"]["parent"]) < len(full["tree"]["parent"])
    assert sum(pruned["series"]["time"]) == sum(full["series"]["time"])

    # Pruned subtrees are folded into a single child of the kept parent.
    frame = pruned["tree"]["frame"]
    parent = pruned["tree"]["parent"]
    folded = [p for p, f in zip(parent, frame) if f == pruned["pruned"]]
    assert folded and len(folded) == len(set(folded))

    # Every kept stack has the same value as without pruning.
    kept = stack_values(pruned)
    exact = stack_values(full)
    strings = pruned["strings"]
    for stack, value in kept.items():
        if "…" not in stack:
            assert exact[stack] == value, stack
    assert "…" == strings[pruned["frames"][2 * pruned["pruned"] + 1]]


def test_html_mojo_and_collapsed_stack_agree(datapath: Path):
    mojo = mojo2html(datapath / "test.mojo").asdict()
    austin = mojo2html(datapath / "test.austin").asdict()

    assert sum(mojo["series"]["time"]) == sum(austin["series"]["time"])
    assert len(mojo["threads"]) == len(austin["threads"])


def test_html_buckets(datapath: Path):
    data = mojo2html(datapath / "test.mojo", buckets=10).asdict()

    assert data["buckets"] == 10
    assert set(data["series"]["bucket"]) == set(range(10))

    # Fewer samples than buckets
    report = HtmlReport("x", buckets=100)
    report.add_sample(parse_collapsed_stack("P1;T1;a.py:f:1 10"))
    assert report.asdict()["buckets"] == 1


def test_html_buckets_are_capped(datapath: Path, monkeypatch):
    import austin.format.html as html

    exact = mojo2html(datapath / "test.mojo", buckets=400).asdict()
    monkeypatch.setattr(html, "MAX_RECORDS", len(exact["series"]["node"]) // 3)
    capped = mojo2html(datapath / "test.mojo", buckets=400).asdict()

    assert capped["buckets"] < 400
    assert 400 % capped["buckets"] == 0
    assert len(capped["series"]["node"]) <= html.MAX_RECORDS
    assert max(capped["series"]["bucket"]) < capped["buckets"]
    for metric in ("count", "time"):
        assert sum(capped["series"][metric]) == sum(exact["series"][metric])


def test_html_full_mode_flags_and_memory():
    report = HtmlReport("full")
    report.add_metadata(AustinMetadata("mode", "full"))
    for line in [
        "P42;T123;foo.py:foo:10 10,1,-30",
        "P42;T123;foo.py:foo:10 10,0,20",
        "P42;T123;foo.py:foo:10;bar.py:bar:5 5,0,7",
    ]:
        report.add_sample(parse_collapsed_stack(line))

    data = report.asdict()
    series = data["series"]

    assert data["flags"] == {"idle": True, "gc": False}
    assert sum(series["time"]) == 25
    assert sum(series["alloc"]) == 27
    assert sum(series["free"]) == 30
    assert {f & IDLE for f in series["flags"]} == {0, IDLE}
    assert not any(f & GC for f in series["flags"])


def test_html_gc(datapath: Path):
    # gc.mojo was recorded with ``austin -f -g`` from Austin's target_gc.py
    # test target, which keeps the garbage collector busy.
    data = mojo2html(datapath / "gc.mojo").asdict()
    series = data["series"]

    assert data["flags"]["gc"]
    assert data["metadata"]["mode"] == "full"

    gc_time = sum(t for t, f in zip(series["time"], series["flags"]) if f & GC)
    with open_profile(datapath / "gc.mojo") as events:
        samples = [e for e in events if isinstance(e, AustinSample)]
    assert gc_time == sum(s.metrics.time or 0 for s in samples if s.gc)
    # Austin reports the total GC time in the metadata.
    assert gc_time == int(data["metadata"]["gc"])
    assert 0 < gc_time < sum(series["time"])


def test_html_gc_flag(datapath: Path):
    # Recorded without GC sampling: no GC filter or views in the report.
    assert not mojo2html(datapath / "mp.mojo").asdict()["flags"]["gc"]
    # With the GC disabled, a handful of collections still show up.
    data = mojo2html(datapath / "gc_disabled.mojo").asdict()
    assert data["flags"]["gc"]
    assert 0 < sum(1 for f in data["series"]["flags"] if f & GC) < 10


def test_html_hot_lines():
    report = HtmlReport("lines")
    for line in [
        "P1;T1;a.py:f:1;b.py:g:10 1",
        "P1;T1;a.py:f:1;b.py:g:10 1",
        "P1;T1;a.py:f:2;b.py:g:11 1",
    ]:
        report.add_sample(parse_collapsed_stack(line))

    data = report.asdict()
    lines = {int(k): v for k, v in data["lines"].items()}

    # One node for f, one for g under it, with the line hit counts sorted.
    assert sorted(lines.values()) == [[1, 2, 2, 1], [10, 2, 11, 1]]


def _frame(function: str, line: int = 1) -> AustinFrame:
    return AustinFrame("app.py", function, line)


def _sample(time: int, **kwargs) -> AustinSample:
    return AustinSample(
        pid=1,
        iid=0,
        thread="MainThread",
        metrics=AustinMetrics(time=time),
        frames=(_frame("run_forever"), _frame("select")),
        **kwargs,
    )


def test_html_tasks():
    main_pos = (_frame("main"), _frame("gather"))
    worker_a = (_frame("worker"), _frame("sleep"))
    worker_b = (_frame("worker"), _frame("read"))
    child = AustinTask(2, "worker", worker_a)
    tree = (AustinTask(1, None, main_pos, (child,)),)

    report = HtmlReport("tasks")
    report.add_metadata(AustinMetadata("mode", "wall"))
    report.add_sample(
        _sample(
            100,
            tasks=tree,
            task_reports=(
                AustinTaskReport(1, None, main_pos, None, 0),
                AustinTaskReport(2, "worker", worker_a, None, 0),
            ),
        )
    )
    report.add_sample(_sample(100, tasks=tree))
    report.add_sample(
        _sample(
            100,
            tasks=tree,
            task_reports=(AustinTaskReport(2, "worker", worker_b, worker_a, 200),),
            running_task=2,
        )
    )
    report.add_sample(
        _sample(
            100,
            tasks=(AustinTask(1, None, main_pos),),
            task_reports=(AustinTaskReport(2, "worker", (), worker_b, 50),),
        )
    )
    report.add_sample(
        _sample(
            100,
            tasks=(AustinTask(1, None, main_pos),),
            task_reports=(AustinTaskReport(1, None, main_pos, main_pos, 500),),
        )
    )

    data = report.asdict()
    tasks = {t["id"]: t for t in data["tasks"]}
    stacks = data["stacks"]
    strings = data["strings"]
    frames = data["frames"]

    def names(stack: int) -> list:
        return [strings[frames[2 * f + 1]] for f in stacks[stack]]

    assert set(tasks) == {1, 2}

    # The main task is still alive at the end of the profile.
    main_task = tasks[1]
    assert main_task["name"] is None
    assert main_task["waiters"] == []
    assert main_task["start"] == 0
    assert main_task["end"] == 5
    assert not main_task["closed"]
    positions = main_task["positions"]
    assert len(positions) == 3
    assert positions[0] == 0
    assert names(positions[1]) == ["main", "gather"]
    assert positions[2] == 500

    # The worker is awaited by the main task, moves once and then closes.
    worker = tasks[2]
    assert worker["name"] == "worker"
    assert worker["waiters"] == [1]
    assert worker["start"] == 0
    assert worker["end"] == 3
    assert worker["closed"]
    positions = worker["positions"]
    assert len(positions) == 6
    assert positions[0] == 0 and names(positions[1]) == ["worker", "sleep"]
    assert positions[2] == 200
    assert positions[3] == 2 and names(positions[4]) == ["worker", "read"]
    assert positions[5] == 50
    assert worker["running"] == [2, 3, 100]


def test_html_document_is_self_contained(datapath: Path):
    report = mojo2html(datapath / "test.mojo")
    html = report.html(title="<Profile & co>")

    assert html.startswith("<!doctype html>")
    assert "<title>&lt;Profile &amp; co&gt;</title>" in html
    for placeholder in ("{{title}}", "{{style}}", "{{script}}", "{{data}}"):
        assert placeholder not in html

    # No external resources: anything loaded is inlined as a data URI
    assert not re.search(r"<(script|link|img)[^>]+(src|href)=\"(?!data:)", html)
    assert (
        '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml;base64,' in html
    )
    assert 'class="glasses"' in html

    assert payload(html) == json.loads(json.dumps(report.asdict()))


def test_html_main(datapath: Path, tmp_path: Path, monkeypatch):
    output = tmp_path / "report.html"
    monkeypatch.setattr(
        sys, "argv", ["mojo2html", str(datapath / "mp.mojo"), str(output), "-b", "50"]
    )
    main()

    data = payload(output.read_text(encoding="utf-8"))
    assert data["name"] == "mp.mojo"
    assert data["buckets"] == 50
    assert len({t["pid"] for t in data["threads"]}) == 3


def test_html_does_not_depend_on_the_locale_encoding(datapath: Path, tmp_path: Path):
    # The assets and the report are UTF-8. Any text I/O that relies on the
    # locale encoding breaks on platforms where that is not UTF-8 (e.g.
    # cp1252 on Windows), so make it an error everywhere.
    output = tmp_path / "report.html"
    result = subprocess.run(
        [
            sys.executable,
            "-X",
            "warn_default_encoding",
            "-W",
            "error::EncodingWarning",
            "-m",
            "austin.format.html",
            str(datapath / "test.mojo"),
            str(output),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    assert payload(output.read_text(encoding="utf-8"))["name"] == "test.mojo"


def run_mojo2html(stdin: Path, *args: str) -> subprocess.CompletedProcess:
    with stdin.open("rb") as f:
        return subprocess.run(
            [sys.executable, "-m", "austin.format.html", *args],
            stdin=f,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )


@pytest.mark.parametrize("name", ["test.mojo", "test.austin"])
def test_html_main_stdin(datapath: Path, tmp_path: Path, name):
    output = tmp_path / "report.html"
    result = run_mojo2html(datapath / name, "-", str(output))
    assert result.returncode == 0, result.stderr

    from_stdin = payload(output.read_text(encoding="utf-8"))
    assert from_stdin.pop("name") == "stdin"
    from_file = json.loads(json.dumps(mojo2html(datapath / name).asdict()))
    from_file.pop("name")
    assert from_stdin == from_file


def test_html_main_stdin_with_base(datapath: Path, tmp_path: Path):
    # The input from stdin, the base from a file
    output = tmp_path / "diff.html"
    result = run_mojo2html(
        datapath / "gc.mojo",
        "-",
        str(output),
        "--base",
        str(datapath / "gc_disabled.mojo"),
    )
    assert result.returncode == 0, result.stderr
    diff = payload(output.read_text(encoding="utf-8"))["diff"]
    assert (diff["base"], diff["target"]) == ("gc_disabled.mojo", "stdin")

    # The input from a file, the base from stdin
    result = run_mojo2html(
        datapath / "gc_disabled.mojo",
        str(datapath / "gc.mojo"),
        str(output),
        "--base",
        "-",
    )
    assert result.returncode == 0, result.stderr
    diff = payload(output.read_text(encoding="utf-8"))["diff"]
    assert (diff["base"], diff["target"]) == ("stdin", "gc.mojo")


@pytest.mark.parametrize(
    "args,error",
    [
        (["-"], "an output file is required"),
        (["-", "out.html", "--base", "-"], "cannot both be read from stdin"),
    ],
)
def test_html_main_stdin_errors(datapath: Path, tmp_path: Path, args, error):
    result = run_mojo2html(
        datapath / "test.mojo",
        *[str(tmp_path / a) if a.endswith(".html") else a for a in args],
    )
    assert result.returncode != 0
    assert error in result.stderr


def test_html_main_default_output(datapath: Path, tmp_path: Path, monkeypatch):
    source = tmp_path / "profile.mojo"
    source.write_bytes((datapath / "test.mojo").read_bytes())
    monkeypatch.setattr(sys, "argv", ["mojo2html", str(source)])
    main()

    assert (tmp_path / "profile.html").exists()


def test_html_main_missing_input(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["mojo2html", str(tmp_path / "missing.mojo")])
    with pytest.raises(SystemExit):
        main()
