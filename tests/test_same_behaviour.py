"""A recorded program must do exactly what it does without recording."""

import subprocess
from pathlib import Path

import pytest
from conftest import PYTHON, run

from backtrail.recording import Recording

PROGRAMS = Path(__file__).parent / "programs"


def version():
    code = "import sys; print(*sys.version_info[:2])"
    return tuple(map(int, subprocess.run([PYTHON, "-c", code], capture_output=True, text=True).stdout.split()))


def both(folder, *command):
    plain, recorded = run(folder, *command), run(folder, *command, out=folder / "run.db")
    return plain, recorded


@pytest.mark.parametrize("name, needs", [("syntax.py", (3, 8)), ("newer_syntax.py", (3, 12))])
def test_same_output(tmp_path, name, needs):
    if version() < needs:
        pytest.skip(f"needs Python {needs}")
    (tmp_path / name).write_text((PROGRAMS / name).read_text())
    plain, recorded = both(tmp_path, name)
    assert plain.stdout.count("\n") >= 5
    assert Recording(tmp_path / "run.db").meta["skipped"] == [], "every file must be recorded"
    assert recorded.stdout == plain.stdout
    assert recorded.stderr == plain.stderr
    assert recorded.returncode == plain.returncode


def test_same_traceback(tmp_path):
    (tmp_path / "main.py").write_text(
        "def inner(items):\n    return items[\n        5\n    ]\n\n\ndef outer():\n    for i in range(2):\n        inner([i])\n\n\nouter()\n"
    )
    plain, recorded = both(tmp_path, "main.py")
    assert "IndexError" in plain.stderr
    # The carets under the code may differ, the lines and the error may not.
    lines = [[t for t in run.stderr.splitlines() if t.strip(" ^~")] for run in (plain, recorded)]
    assert lines[0] == lines[1]


def test_reload_and_import_forms(tmp_path):
    (tmp_path / "pack").mkdir()
    (tmp_path / "pack" / "__init__.py").write_text("from .part import *\nfrom . import part as other\n")
    (tmp_path / "pack" / "part.py").write_text("print('loading')\nLIMIT = 3\n_private = 1\n")
    (tmp_path / "main.py").write_text(
        "import importlib, pack, pack.part\nimportlib.reload(pack.part)\nprint(pack.LIMIT, pack.other.LIMIT, hasattr(pack, '_private'))\n"
    )
    plain, recorded = both(tmp_path, "main.py")
    assert plain.stdout == recorded.stdout == "loading\nloading\n3 3 False\n"
    assert not recorded.stderr


def test_child_processes_do_not_disturb_the_recording(record):
    recording = record(
        main="""
        import os
        before = 1
        pid = os.fork()
        if pid == 0:
            child = 2
            os._exit(0)
        os.waitpid(pid, 0)
        after = 3
        """
    )
    names = {r.key for r in recording.rows("kind = 'N'")}
    assert {"before", "after"} <= names and "child" not in names


def test_dead_objects_are_let_go(record):
    recording = record(
        main="""
        import gc, weakref
        class Thing: pass
        thing = Thing()
        watch = weakref.ref(thing)
        del thing
        print("gone" if watch() is None else "kept alive")
        """
    )
    assert recording.output == "gone\n"


def test_long_runs_keep_the_end(tmp_path):
    from conftest import RECORDER

    (tmp_path / "main.py").write_text("total = 0\nfor i in range(60000):\n    total += i\nraise SystemExit(total and 'done')\n")
    command = [PYTHON, str(RECORDER), "--out", str(tmp_path / "r.db"), "--root", str(tmp_path), "--limit", "50000", "--", str(tmp_path / "main.py")]
    assert subprocess.run(command, capture_output=True, text=True).stderr == "done\n"
    recording = Recording(tmp_path / "r.db")
    assert recording.meta["dropped_before"] > 0
    assert recording.row("kind = 'N' AND key = 'total' ORDER BY seq DESC").value == str(sum(range(60000)))
