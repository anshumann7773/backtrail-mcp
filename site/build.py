"""Builds the demo page in docs/ from real recordings.

The page plays the part of Claude: it shows the same trail view that the MCP
server gives to an app, and answers its questions from saved answers.

    python site/build.py                       # only the bakery
    python site/build.py --keep recordings     # also the real bugs, after bench/localise.py --keep recordings
"""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from backtrail import questions, view  # noqa: E402
from backtrail.recording import Recording  # noqa: E402

DOCS = ROOT / "docs"
REAL = {"sphinx": "sphinx-doc__sphinx-8056", "astropy": "astropy__astropy-14365"}


def answers(path: Path, name: str, limit: int) -> dict:
    """The first trail, and the answer for each value on it that leads further."""
    recording = Recording(path)
    first = view.trail(recording, name, questions.why(recording, limit=limit))
    known = {s["id"] for s in first["steps"]}
    more, steps = {}, list(first["steps"])
    while steps and len(more) < 80:
        step = steps.pop(0)
        for used in [*step["used"], step["because"] or {}]:
            number = used.get("step")
            if number and number not in known and number not in more:
                trail = view.trail(recording, name, questions.why(recording, number, limit=1))
                more[number] = [s for s in trail["steps"] if s["id"] not in known]
                steps += more[number]
    recording.close()
    return {"trail": first, "more": more}


def bakery(folder: Path) -> Path:
    path = folder / "bakery.db"
    project = ROOT / "examples" / "bakery"
    command = [sys.executable, str(ROOT / "backtrail" / "recorder"), "--out", str(path), "--root", str(project), "--", "-m", "pytest", "-q", "test_orders.py"]
    subprocess.run(command, cwd=project, capture_output=True, check=False)
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", type=Path, help="folder with the recordings of bench/localise.py")
    options = parser.parse_args()
    (DOCS / "data").mkdir(parents=True, exist_ok=True)
    (DOCS / "trail.html").write_text(view.page())
    (DOCS / "fonts.css").write_text((ROOT / "backtrail" / "ui" / "fonts.css").read_text())
    with tempfile.TemporaryDirectory() as folder:
        found = {"bakery": (bakery(Path(folder)), 12)}
        if options.keep:
            found |= {name: (options.keep / bug / "run.db", 25) for name, bug in REAL.items()}
        for name, (path, limit) in found.items():
            text = json.dumps(answers(path, name, limit), separators=(",", ":"))
            (DOCS / "data" / f"{name}.json").write_text(text)
            print(f"{name}: {len(text) // 1024} KB")


if __name__ == "__main__":
    main()
