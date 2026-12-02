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

import sys
import typing as t
from pathlib import Path
from test.format.test_html import payload

import pytest

from austin.format.collapsed_stack import parse_collapsed_stack
from austin.format.html import main
from austin.format.html.diff import DiffError
from austin.format.html.diff import Run
from austin.format.html.diff import compare
from austin.format.html.diff import components


def make_run(stacks: t.Dict[str, int], mode: str = "wall") -> Run:
    """Make a run from folded stacks, e.g. {"a.py:f:1;b.py:g:2": 100}."""
    run = Run("run", mode)
    for stack, value in stacks.items():
        sample = parse_collapsed_stack(f"P1;T0:1;{stack} {value}")
        run.add(tuple((f.filename, f.function) for f in sample.frames or ()), sample)
    return run


def values(diff: dict, metric: str = "wall") -> dict:
    r = diff["values"][metric]
    return {
        ";".join(f for _, f in s) if s is not None else None: (a, b)
        for s, a, b in zip(diff["stacks"], r["base"], r["target"])
    }


BASE = {"m.py:main:1;m.py:a:2": 100, "m.py:main:1;m.py:b:3": 50, "m.py:old:9": 30}
TARGET = {
    # Line numbers differ: frames still match by file and function
    "m.py:main:1;m.py:a:20": 60,
    "m.py:main:1;m.py:b:3": 80,
    "m.py:new:9": 10,
}


def test_diff_decomposition():
    diff = compare(make_run(BASE), make_run(TARGET))
    r = diff["values"]["wall"]

    assert diff["metrics"] == ["wall", "count"]
    assert values(diff) == {
        "main;a": (100, 60),
        "main;b": (50, 80),
        "old": (30, 0),
        "new": (0, 10),
    }
    # Δ = (Δ⁺a + Δ⁺g) − (Δ⁻d + Δ⁻s)
    parts = components(r["base"], r["target"])
    assert parts == {"appeared": 10, "grown": 30, "disappeared": 30, "shrunk": 40}
    assert parts["appeared"] + parts["grown"] - parts["disappeared"] - parts[
        "shrunk"
    ] == sum(r["target"]) - sum(r["base"])


def test_diff_threads_are_merged():
    run = Run("run", "wall")
    for line in ["P1;T0:1;a.py:f:1 10", "P1;T0:2;a.py:f:1 5", "P2;T0:3;a.py:f:1 1"]:
        sample = parse_collapsed_stack(line)
        run.add(tuple((f.filename, f.function) for f in sample.frames or ()), sample)

    assert run.values == {(("a.py", "f"),): [16, 16, 0, 0, 3]}


def test_diff_pruning_keeps_the_totals():
    base = make_run({**BASE, "m.py:tiny:1": 1})
    target = make_run({**TARGET, "m.py:tiny:1": 2})
    diff = compare(base, target, prune=2)  # 2% of 181: folds the tiny stack
    r = diff["values"]["wall"]

    assert diff["stacks"][-1] is None
    assert values(diff)[None] == (1, 2)
    assert sum(r["base"]) == 181
    assert sum(r["target"]) == 152


def test_diff_modes_must_match():
    with pytest.raises(DiffError):
        compare(make_run({"a.py:f:1": 1}), make_run({"a.py:f:1": 1}, mode="cpu"))


def write_run(path: Path, stacks: t.Dict[str, int]) -> Path:
    path.write_text(
        "# mode: wall\n\n" + "".join(f"P1;T0:1;{s} {v}\n" for s, v in stacks.items())
    )
    return path


def test_diff_main(tmp_path: Path, monkeypatch):
    base = write_run(tmp_path / "base.austin", BASE)
    pr = write_run(tmp_path / "pr.austin", TARGET)
    output = tmp_path / "diff.html"
    monkeypatch.setattr(
        sys, "argv", ["mojo2html", str(pr), str(output), "--base", str(base), "-p", "0"]
    )
    main()

    data = payload(output.read_text(encoding="utf-8"))
    diff = data["diff"]
    assert diff["base"] == "base.austin"
    assert diff["target"] == "pr.austin"
    names = {
        ";".join(data["strings"][data["frames"][2 * f + 1]] for f in stack)
        for stack in diff["stacks"]
    }
    assert names == {"main;a", "main;b", "old", "new"}


def test_diff_main_mode_mismatch(tmp_path: Path, monkeypatch):
    base = tmp_path / "base.austin"
    base.write_text("# mode: cpu\n\nP1;T0:1;a.py:f:1 10\n")
    pr = write_run(tmp_path / "pr.austin", TARGET)
    monkeypatch.setattr(sys, "argv", ["mojo2html", str(pr), "--base", str(base)])
    with pytest.raises(SystemExit):
        main()


def test_diff_real_profiles(datapath: Path):
    # Austin's target_gc.py, with and without the garbage collector.
    base = Run.load(datapath / "gc_disabled.mojo")
    target = Run.load(datapath / "gc.mojo")
    diff = compare(base, target)

    assert diff["mode"] == "full"
    for metric in diff["metrics"]:
        r = diff["values"][metric]
        parts = components(r["base"], r["target"])
        # Δ = (Δ⁺a + Δ⁺g) − (Δ⁻d + Δ⁻s) holds for the totals
        assert parts.get("appeared", 0) + parts.get("grown", 0) - parts.get(
            "disappeared", 0
        ) - parts.get("shrunk", 0) == sum(r["target"]) - sum(r["base"])

    # Collections happen in Foo.__init__, which grows the most in CPU time.
    r = diff["values"]["cpu"]
    growth = {
        stack[-1][1]: b - a
        for stack, a, b in zip(diff["stacks"], r["base"], r["target"])
        if stack
    }
    assert max(growth, key=lambda k: growth[k]) == "Foo.__init__"
