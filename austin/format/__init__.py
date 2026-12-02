import io
import os
import sys
import threading
import typing as t
from contextlib import contextmanager
from contextlib import nullcontext
from enum import Enum
from pathlib import Path

from austin.events import AustinEventIterator

MOJO_MAGIC = b"MOJ"

ProgressCallback = t.Callable[[float], None]


class Mode(Enum):
    """Austin profiling mode."""

    CPU = 0
    WALL = 1
    MEMORY = 2
    FULL = 3

    @classmethod
    def from_metadata(cls, mode: str) -> "Mode":
        """Get mode from metadata information."""
        return {
            "cpu": Mode.CPU,
            "wall": Mode.WALL,
            "memory": Mode.MEMORY,
            "full": Mode.FULL,
        }[mode]


@contextmanager
def file_progress(
    f: t.IO, on_progress: ProgressCallback, interval: float = 0.5
) -> t.Iterator[None]:
    """Report the fraction of a file that has been read.

    The ``on_progress`` callback is called periodically from a background
    thread, and once with ``1.0`` when the context exits normally. The file
    position is read from the OS, so this works with any reader of the file.
    """
    size = os.fstat(f.fileno()).st_size

    def report() -> None:
        while not done.wait(interval):
            on_progress(os.lseek(f.fileno(), 0, os.SEEK_CUR) / size if size else 1.0)

    done = threading.Event()
    reporter = threading.Thread(target=report, daemon=True)
    reporter.start()
    try:
        yield
    finally:
        done.set()
        reporter.join()

    on_progress(1.0)


def stderr_progress(label: str) -> t.Optional[ProgressCallback]:
    """Get a progress callback that prints to stderr, if it is a terminal."""
    if not sys.stderr.isatty():
        return None

    def on_progress(fraction: float) -> None:
        line = f"{label} {fraction:.0%}"
        if fraction >= 1.0:
            # Done: clear the progress line
            line = " " * len(line)
        print(f"\r{line}\r", end="", file=sys.stderr, flush=True)

    return on_progress


# The path that stands for the standard input
STDIN = "-"


class _Prefixed(io.RawIOBase):
    """A raw stream that replays a prefix before the rest of a stream."""

    def __init__(self, prefix: bytes, stream: t.BinaryIO) -> None:
        self._prefix = prefix
        self._stream = stream

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: t.Any) -> int:
        if self._prefix:
            n = min(len(buffer), len(self._prefix))
            buffer[:n], self._prefix = self._prefix[:n], self._prefix[n:]
            return n
        data = self._stream.read(len(buffer))
        buffer[: len(data)] = data
        return len(data)


def _sniff(stream: t.BinaryIO) -> t.Tuple[t.BinaryIO, bool]:
    """Tell whether a non-seekable stream is MOJO, without consuming it."""
    prefix = b""
    while len(prefix) < len(MOJO_MAGIC):
        chunk = stream.read(len(MOJO_MAGIC) - len(prefix))
        if not chunk:
            break
        prefix += chunk
    return (
        t.cast(t.BinaryIO, io.BufferedReader(_Prefixed(prefix, stream))),
        prefix == MOJO_MAGIC,
    )


@contextmanager
def open_profile(
    path: t.Union[str, Path], on_progress: t.Optional[ProgressCallback] = None
) -> t.Iterator[AustinEventIterator]:
    """Open a MOJO or a collapsed stack profile file.

    The format is detected from the content of the file. The returned event
    iterator is only valid within the context. If ``on_progress`` is given, it
    is called with the fraction of the file read so far (see `file_progress`).

    A path of ``-`` reads the profile from the standard input, e.g. when the
    output of Austin is piped. Progress is not reported in this case, as the
    size of the input is not known.
    """
    from austin.format.collapsed_stack import AustinFileReader
    from austin.format.mojo import MojoStreamReader

    if str(path) == STDIN:
        stream, is_mojo = _sniff(sys.stdin.buffer)
        yield (
            MojoStreamReader(stream)
            if is_mojo
            else AustinFileReader(io.TextIOWrapper(stream, encoding="utf-8"))
        )
        return

    with open(path, "rb") as f:
        is_mojo = f.read(len(MOJO_MAGIC)) == MOJO_MAGIC

    with open(path, "rb" if is_mojo else "r") as f:
        with file_progress(f, on_progress) if on_progress else nullcontext():
            yield (
                MojoStreamReader(f)
                if is_mojo
                else AustinFileReader(t.cast(t.TextIO, f))
            )
