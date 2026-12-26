import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
RECORDER = ROOT / "backtrail" / "recorder"
sys.path.insert(0, str(ROOT))

# The recorder runs inside the Python of the debugged project. Set this to test another version.
PYTHON = os.environ.get("BACKTRAIL_TEST_PYTHON", sys.executable)


def run(folder, *command, out=None):
    """Run a command in a folder, recorded if `out` is given."""
    extra = [str(RECORDER), "--out", str(out), "--root", str(folder), "--"] if out else []
    return subprocess.run([PYTHON, *extra, *command], cwd=folder, capture_output=True, text=True, timeout=60)


@pytest.fixture
def record(tmp_path):
    """Write files, run them, and open the recording."""
    from backtrail.recording import Recording

    opened = []

    def record(command=("main.py",), **files):
        for name, text in files.items():
            (tmp_path / f"{name}.py").write_text(textwrap.dedent(text))
        number = len(opened)
        done = run(tmp_path, *command, out=tmp_path / f"run{number}.db")
        recording = Recording(tmp_path / f"run{number}.db")
        recording.output = done.stdout + done.stderr
        opened.append(recording)
        return recording

    yield record
    for recording in opened:
        recording.close()
