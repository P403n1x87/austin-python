<p align="center">
  <br/>
  <img src="docs/source/images/logo.png"
       alt="Austin"
       height="256px" />
  <br/>
</p>

<h3 align="center">Python wrapper for Austin</h3>

<p align="center">
  <a href="https://github.com/P403n1x87/austin-python/actions?workflow=Tests">
    <img src="https://github.com/P403n1x87/austin-python/workflows/Tests/badge.svg"
         alt="GitHub Actions: Tests">
  </a>
  <a href="https://github.com/P403n1x87/austin-python/actions?workflow=Checks">
    <img src="https://github.com/P403n1x87/austin-python/workflows/Checks/badge.svg"
         alt="GitHub Actions: Checks">
  </a>  <a href="https://codecov.io/gh/P403n1x87/austin-python">
    <img src="https://codecov.io/gh/P403n1x87/austin-python/branch/main/graph/badge.svg"
         alt="Codecov">
  </a>
  <a href="https://austin-python.readthedocs.io/">
    <img src="https://readthedocs.org/projects/austin-python/badge/"
         alt="Documentation">
  </a>
  <br/>
  <a href="https://pypi.org/project/austin-python/">
    <img src="https://img.shields.io/pypi/v/austin-python.svg"
         alt="PyPI">
  </a>
  <a href="https://pepy.tech/project/austin-python">
    <img src="https://static.pepy.tech/personalized-badge/austin-python?period=total&units=international_system&left_color=grey&right_color=blue&left_text=downloads"
         alt="Downloads" />
  <a/>
  <br/>
  <a href="https://github.com/P403n1x87/austin-python/blob/main/LICENSE.md">
    <img src="https://img.shields.io/badge/license-GPLv3-ff69b4.svg"
         alt="LICENSE">
  </a>
</p>

<p align="center">
  <a href="#synopsis"><b>Synopsis</b></a>&nbsp;&bull;
  <a href="#installation"><b>Installation</b></a>&nbsp;&bull;
  <a href="#usage"><b>Usage</b></a>&nbsp;&bull;
  <a href="#compatibility"><b>Compatibility</b></a>&nbsp;&bull;
  <a href="#documentation"><b>Documentation</b></a>&nbsp;&bull;
  <a href="#contribute"><b>Contribute</b></a>
</p>

<p align="center">
  <a href="https://www.buymeacoffee.com/Q9C1Hnm28" target="_blank">
    <img src="https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png" alt="Buy Me A Coffee" />
  </a>
</p>


# Synopsis

The `austin-python` package is a Python wrapper around the [Austin] binary that
provides convenience classes to quickly develop your statistical profiling
tools. Whether your code is thread-based or asynchronous, `austin-python` has
you covered. This is, for instance, how you would turn Austin into a Python
application:

~~~ python
import asyncio
import sys

from austin.aio import AsyncAustin
from austin.format.collapsed_stack import AustinEventCollapsedStackFormatter

FORMATTER = AustinEventCollapsedStackFormatter()


class CollapsedStackAsyncAustin(AsyncAustin):
    async def on_sample(self, sample):
        print(FORMATTER.format(sample))

    async def on_metadata(self, metadata):
        print(FORMATTER.format(metadata))


if sys.platform == "win32":
    asyncio.set_event_loop(asyncio.ProactorEventLoop())


async def main():
    austin = CollapsedStackAsyncAustin()
    await austin.start(["-i", "10ms", "python", "myscript.py"])
    await austin.wait()


asyncio.run(main())
~~~

The `austin-python` package is at the heart of the [Austin
TUI](https://github.com/P403n1x87/austin-tui) and the [Austin
Web](https://github.com/P403n1x87/austin-web) Python applications. Go check them
out if you are looking for full-fledged usage examples.

Included with the package come two applications for the conversion of Austin
collected output, which is in the form of [collapsed
stacks](https://github.com/brendangregg/FlameGraph), to either the
[Speedscope](https://speedscope.app/) JSON format or the [Google pprof
format](https://github.com/google/pprof). Note, however, that the Speedscope web
application supports Austin native format directly.


# Installation

This package can be installed from PyPI with

~~~ bash
pip install --user austin-python --upgrade
~~~

Please note that `austin-python` requires the [Austin] binary. The default
lookup locations are, in order,

- current working directory;
- the `AUSTINPATH` environment variable which gives the path to the folder that
  contains the Austin binary;
- the `.austinrc` TOML configuration file in the user's home folder, e.g.
  `~/.austinrc` on Linux (see below for a sample `.austinrc` file);
- the `PATH` environment variable.

A sample `.austinrc` file would look like so

~~~ toml
binary = "/path/to/austin"
~~~


# Usage

A simple example of an echo application was shown above. Other examples using,
e.g., threads, can be found in the official documentation. You can also browse
through the code of the [Austin TUI](https://github.com/P403n1x87/austin-tui)
and the [Austin Web](https://github.com/P403n1x87/austin-web) Python
applications to see how they leverage `austin-python`.

## Format conversion

As it was mentioned before, this package also comes with scripts for format
conversion, namely `austin2speedscope` and `austin2pprof`. They both take two
mandatory arguments, that is, the input and output file. The input file can be
either in the MOJO binary format (the default output of Austin 4) or in the
collapsed stack format, and is detected automatically; use `-` to read it from
the standard input. For example, to convert
the Austin profile data file `myscript.mojo` to the Google pprof data file
`myscript.pprof`, you can run

~~~ bash
austin2pprof myscript.mojo myscript.pprof
~~~

The package also provide the `austin-compress` utility to compress the Austin
raw samples by aggregation.

## Shareable HTML reports

The `mojo2html` script turns a profile into a single, self-contained HTML file
that opens in any modern browser with no network access. It is designed to be
compact (the profile data is gzip-compressed and embedded in the page; a
typical report is under 100 KB), so it can easily be shared, e.g. attached to
a pull request, or published as a CI artifact.

~~~ bash
mojo2html myscript.mojo              # writes myscript.html
mojo2html myscript.mojo report.html --title "PR #123: faster parser"
~~~

Use `-` as the input to read the profile from the standard input, e.g. to pipe
the output of Austin straight into a report (an output file is then required):

~~~ bash
austin -P python myscript.py | mojo2html - report.html
~~~

The report contains

- an interactive **flame graph**, in caller order (from the entry points down
  to the functions they call) or callee order (from where time is spent down
  to the callers), with click-to-zoom, breadcrumbs, search (by function, file
  or `file:line`) and hot-line breakdowns in the tooltips;
- a **top** view of the functions by own and total time (recursive calls are
  counted once), with callers and callees;
- a **timeline** of the samples: drag on it to restrict every view to a time
  range;
- filters by thread and, when the data is available, by idle/on-CPU state (in
  `full` mode) and by garbage collection;
- for profiles collected with `austin -g`, the share of time spent in
  **garbage collection**, overall and per thread, a GC strip on the timeline
  showing when collections happen, and the time in GC under each function in
  the top view;
- for asyncio applications profiled on Python 3.14+, a zoomable **task trace**
  showing each task's lifetime, where it was suspended and for how long, laid out
  along the waiter tree, and a **task flame graph** of the time tasks spend at
  each coroutine chain.

Use `--buckets` to change the resolution of the timeline (default: 400).

### Differential reports

Pass a baseline profile with `--base` to compare against it, e.g. to show the
performance impact of a pull request:

~~~ bash
mojo2html pr.mojo diff.html --base main.mojo
~~~

The comparison follows the algebraic model of flame graphs of [On the
Algebraic Properties of Flame Graphs](https://arxiv.org/abs/2301.08941): the
difference Δ between the two profiles is split into the stacks that appeared,
grew, disappeared and shrank, and the report shows the flame graphs of what
increased (Δ⁺) and decreased (Δ⁻), the input profile coloured by change, and
a table of the changed stacks. Frames are matched by file and function name,
so code that merely moved still matches, and threads are merged, since thread
identifiers differ from one run to another.

## Querying profiles

The `austin.query` module provides the `ProfileQuery` class to answer the most
common questions about a profile, like which functions are the hottest, what the
sampled stacks are, or who calls a given function:

~~~ python
from austin.query import ProfileQuery

q = ProfileQuery.from_file("myscript.mojo")

print(q.top(10))                       # hottest functions
print(q.callers("db.py:execute"))      # who calls execute
print(q.filter(thread="main").tree())  # call tree of the main thread
~~~

Every result renders as a text table when printed, and can be converted to
JSON-ready data with `to_dict()`. For asyncio profiles (Python 3.14+),
`q.tasks()` shows the task trees, `q.task_stacks("worker-0")` where a task was
running and awaiting, and `q.filter(task="worker-0")` narrows any query down to
the samples in which a task was running.

The same queries are available from the command line with `austin-query`:

~~~ console
austin-query myscript.mojo top -n 10
austin-query myscript.mojo callers db.py:execute --thread main
austin-query myscript.mojo tasks --json
austin-query myscript.mojo task-stacks worker-0  # where a task ran and awaited
~~~

Run `austin-query --help` for the selector syntax and a suggested workflow.

# Compatibility

The latest `austin-python` package is tested on Linux, macOS and Windows with
Python 3.11-3.15.


# Documentation

The official documentation is hosted on readthedocs.io at
[austin-python.readthedocs.io](https://austin-python.readthedocs.io/).


# Contribute

If you want to help with the development, then have a look at the open issues
and have a look at the [contributing guidelines](CONTRIBUTING.md) before you
open a pull request.

You can also contribute to the development by either [becoming a
Patron](https://www.patreon.com/bePatron?u=19221563) on Patreon, by [buying me a
coffee](https://www.buymeacoffee.com/Q9C1Hnm28) on BMC or by chipping in a few
pennies on [PayPal.Me](https://www.paypal.me/gtornetta/1).

<p align="center">
  <a href="https://www.buymeacoffee.com/Q9C1Hnm28" target="_blank">
    <img src="https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png"
         alt="Buy Me A Coffee" />
  </a>
</p>


[Austin]: https://github.com/p403n1x87/austin
