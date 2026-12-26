"""Starts recordings and keeps the files."""

from __future__ import annotations

import itertools
import os
import re
import shlex
import shutil
import signal
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

import anyio

from .questions import Unanswerable
from .recording import Recording

RECORDER = Path(__file__).parent / "recorder"
KEEP = 20  # recordings on disk
OUTPUT = 3000  # characters of the program's own output that are shown

PYTHON_NAME = re.compile(r"python(\d(\.\d+)?)?(\.exe)?")


@dataclass
class Run:
    id: str
    exit: int | None  # None if it was stopped for taking too long
    seconds: float
    output: str


class Runs:
    def __init__(self, folder: Path | None = None):
        home = os.environ.get("BACKTRAIL_HOME") or Path.home() / ".cache" / "backtrail"
        self.folder = Path(folder or home)
        self.open: OrderedDict[str, Recording] = OrderedDict()
        self.lock = threading.RLock()  # one question at a time

    def path(self, run: str) -> Path:
        return self.folder / "runs" / f"{run}.db"

    def new_id(self) -> str:
        """run-1, run-2, ... also after the server was started again."""
        for number in itertools.count(self._newest() + 1):
            try:
                self.path(f"run-{number}").touch(exist_ok=False)
                return f"run-{number}"
            except FileExistsError:
                continue
        raise AssertionError

    def _newest(self) -> int:
        self.path("x").parent.mkdir(parents=True, exist_ok=True)
        numbers = [int(p.stem[4:]) for p in self.path("x").parent.glob("run-*.db") if p.stem[4:].isdigit()]
        return max(numbers, default=0)

    def get(self, run: str) -> Recording:
        with self.lock:
            if run in self.open:
                self.open.move_to_end(run)
                return self.open[run]
            path = self.path(run)
            if not re.fullmatch(r"run-\d+", run) or not path.exists() or not path.stat().st_size:
                known = sorted((p.stem for p in path.parent.glob("run-*.db")), key=lambda s: int(s[4:]))
                raise Unanswerable(f"There is no recording {run!r}. " + (f"The newest is {known[-1]}." if known else "Use record first."))
            self.open[run] = Recording(path)
            while len(self.open) > 4:
                self.open.popitem(last=False)[1].close()
            return self.open[run]

    def tidy(self) -> None:
        """Delete the oldest recordings."""
        paths = sorted(self.path("x").parent.glob("run-*.db"), key=lambda p: p.stat().st_mtime)
        with self.lock:
            for path in paths[:-KEEP]:
                opened = self.open.pop(path.stem, None)
                if opened:
                    opened.close()
                path.unlink(missing_ok=True)

    async def record(self, command: str, project: str, python: str | None = None, timeout: float = 120, limit: int = 3_000_000) -> Run:
        """Run a command in a project and record it."""
        folder = Path(project).expanduser()
        if not folder.is_absolute() or not folder.is_dir():
            raise Unanswerable(f"{project} is not a folder. Give the full path of the project.")
        folder = folder.resolve()
        interpreter, arguments = understand(command, folder, python)
        run = self.new_id()
        whole = [
            interpreter,
            str(RECORDER),
            *("--out", str(self.path(run)), "--root", str(folder), "--cache", str(self.folder / "code")),
            *("--limit", str(limit), "--", *arguments),
        ]
        started = time.monotonic()
        output = bytearray()
        code: int | None = None
        # A group of its own, so that everything the program starts can be stopped too.
        process = await anyio.open_process(whole, cwd=folder, stdin=-3, stderr=-2, start_new_session=True)
        try:
            with anyio.move_on_after(timeout):
                async for chunk in process.stdout:
                    output += chunk
                    if len(output) > 4_000_000:
                        del output[: len(output) - 1_000_000]
                code = await process.wait()
        finally:
            if process.returncode is None:
                _stop(process)
                with anyio.CancelScope(shield=True):
                    with anyio.move_on_after(5):
                        await process.wait()
                    await process.aclose()
        self.tidy()
        text = output.decode("utf8", "replace").strip()
        if not self.path(run).stat().st_size:
            self.path(run).unlink()
            raise Unanswerable(f"The recorder could not start with {interpreter}:\n{text[-OUTPUT:]}")
        if code and arguments[0] == "-m" and re.search(rf"No module named '?{re.escape(arguments[1])}'?$", text):
            self.path(run).unlink()
            raise Unanswerable(
                f"{arguments[1]} is not installed for {interpreter}. "
                "Pass the project's own Python as `python`, or create a .venv in the project."
            )
        if len(text) > OUTPUT:
            text = "...\n" + text[-OUTPUT:]
        return Run(run, code, time.monotonic() - started, text)


def _stop(process) -> None:
    try:
        # SIGTERM first would let the program save its last rows, but many ignore it.
        os.killpg(process.pid, signal.SIGINT)
        time.sleep(0.5)
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, AttributeError):
        process.kill()


def understand(command: str, folder: Path, python: str | None) -> tuple[str, list[str]]:
    """Split "python -m pytest tests" into an interpreter and its arguments."""
    try:
        words = shlex.split(command)
    except ValueError as error:
        raise Unanswerable(f"The command is not readable: {error}.") from None
    if words[:2] in (["uv", "run"], ["poetry", "run"]):
        words = words[2:]
    if not words:
        raise Unanswerable("The command is empty. Use something like: pytest tests/test_cart.py")
    first = Path(words[0]).name
    if PYTHON_NAME.fullmatch(first):
        python = python or (words[0] if "/" in words[0] else None)
        words = words[1:]
        while words and words[0].startswith("-") and words[0] != "-m":
            if words[0] == "-c":
                raise Unanswerable("python -c can't be recorded. Put the code in a file and record that.")
            words = words[2 if words[0] in ("-W", "-X") else 1 :]  # -u, -B, -W ignore and the like
    elif first in ("pytest", "py.test"):
        words = ["-m", "pytest", *words[1:]]
    elif not words[0].endswith(".py"):
        raise Unanswerable(f"Only Python programs can be recorded, and {words[0]!r} is not one. Use pytest ..., python -m ... or script.py.")
    if not words or words == ["-m"]:
        raise Unanswerable("Say which script or module to run, for example: python app.py")
    if words[0] != "-m" and not (folder / words[0]).is_file():
        raise Unanswerable(f"There is no file {words[0]} in {folder}.")
    return find_python(folder, python), words


def find_python(folder: Path, python: str | None) -> str:
    """The project's own Python: given, in a virtual environment, or on the PATH."""
    if python:
        found = shutil.which(str(Path(python).expanduser())) or shutil.which(str(folder / python))
        if not found:
            raise Unanswerable(f"There is no Python at {python}.")
        return found
    for name in (".venv", "venv", "env"):
        for inside in ("bin/python", "Scripts/python.exe"):
            if (folder / name / inside).exists():
                return str(folder / name / inside)
    return shutil.which("python3") or shutil.which("python") or sys.executable
