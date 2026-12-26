"""Does the trail reach the line that had to be fixed?

Takes real bugs from SWE-bench Verified. Each comes as a container with the
project as it was before the fix, and a test that fails because of the bug.
The test is recorded, the trail is followed back from the failure, and the
steps are compared with the lines that the real fix changed. No AI is
involved, so the result is the same every time.

    python bench/localise.py --out results/bugs.json --jobs 4 django__django-15987 ...
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
from backtrail.recording import Recording  # noqa: E402

PYTHON = "/opt/miniconda3/envs/testbed/bin/python"

# Imports the test's module and calls it, for projects with their own test runner.
CALL = """import importlib
for name in {modules!r}:
    module = importlib.import_module(name)
    if hasattr(module, {name!r}):
        getattr(module, {name!r})()
        break
else:
    raise SystemExit("no such test")
"""


def command_for(bug):
    """The command that runs one failing test, and a helper file if needed."""
    tests = json.loads(bug["FAIL_TO_PASS"])
    name = tests[0]
    if bug["repo"] == "django/django":
        for name in tests:
            match = re.fullmatch(r"(\w+) \(([\w.]+)\)", name)
            if match:
                label = match[2] if match[2].endswith("." + match[1]) else f"{match[2]}.{match[1]}"
                return ["tests/runtests.py", "--parallel", "1", "--settings", "test_sqlite", "-v", "0", label], None
        return None, None
    if bug["repo"] == "sympy/sympy":
        paths = re.findall(r"^\+\+\+ b/(.*test_\w+\.py)$", bug["test_patch"], re.M)
        return ["/work/call.py"], CALL.format(modules=[p[:-3].replace("/", ".") for p in paths], name=name)
    return ["-m", "pytest", "-q", "-x", "--assert=plain", name], None


def changed_lines(patch):
    """{file: lines of the old version that the fix touches}"""
    out, path, line = {}, None, 0
    for text in patch.splitlines():
        if text.startswith("--- "):
            path = text[6:] if text.startswith("--- a/") else None
        elif text.startswith("@@"):
            line = int(re.match(r"@@ -(\d+)", text)[1])
        elif path and path.endswith(".py"):
            if text.startswith("-"):
                out.setdefault(path, set()).add(line)
                line += 1
            elif text.startswith("+") and not text.startswith("+++"):
                # New lines go between two old ones; both count.
                out.setdefault(path, set()).update((line - 1, line))
            elif text.startswith(" ") or not text:
                line += 1
    return out


def shell(*args, timeout=600, **kwargs):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, errors="replace", **kwargs)


def last_error(done):
    """The last line that names an exception, without memory addresses."""
    lines = re.findall(r"^(?:E +)?([\w.]*(?:Error|Exception|Exit|Warning)\b.*)$", done.stdout + done.stderr, re.M)
    return done.returncode, re.sub(r"0x[0-9a-f]+", "0x", lines[-1]) if lines else ""


def measure(bug, keep=None):
    """Record one bug and return what was found."""
    name = bug["instance_id"]
    image = f"swebench/sweb.eval.x86_64.{name.replace('__', '_1776_')}:latest"
    result = {"bug": name}
    command, helper = command_for(bug)
    if command is None:
        return {**result, "skipped": "no test name that can be run"}
    folder = Path(keep) / name if keep else Path(tempfile.mkdtemp())
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "test.patch").write_text(bug["test_patch"])
    if helper:
        (folder / "call.py").write_text(helper)
    if shell("docker", "pull", "-q", image, timeout=900).returncode:
        return {**result, "skipped": "no container"}
    box = f"bt-{name}"
    try:
        shell("docker", "rm", "-f", box)
        shell("docker", "run", "-d", "--name", box, "--network", "none", "-v", f"{HERE}/backtrail:/backtrail:ro", "-v", f"{folder}:/work",
              "-w", "/testbed", "-e", "PYTHONPATH=/testbed", image, "sleep", "3600")
        inside = ["docker", "exec", box]
        result["python"] = shell(*inside, PYTHON, "-c", "import sys; print('%d.%d' % sys.version_info[:2])").stdout.strip()
        if int(result["python"].partition(".")[2] or 0) < 8:
            return {**result, "skipped": "Python older than 3.8"}
        shell(*inside, "git", "apply", "/work/test.patch")
        start = time.time()
        plain = shell(*inside, PYTHON, *command)
        result["plain_seconds"] = round(time.time() - start, 2)
        start = time.time()
        recorder = [*inside, PYTHON, "/backtrail/recorder", "--root", "/testbed", "--cache", "/tmp/backtrail"]
        recorded = shell(*recorder, "--out", "/work/run.db", "--", *command)
        result["recorded_seconds"] = round(time.time() - start, 2)
        # From the second time on, the rewritten files are ready.
        start = time.time()
        shell(*recorder, "--out", "/tmp/again.db", "--", *command)
        result["again_seconds"] = round(time.time() - start, 2)
        (folder / "plain.txt").write_text(plain.stdout + plain.stderr)
        (folder / "recorded.txt").write_text(recorded.stdout + recorded.stderr)
        result["same_error"] = last_error(plain) == last_error(recorded)
        if plain.returncode == 0:
            return {**result, "skipped": "the test does not fail"}
        scores = score(folder / "run.db", bug)
        if "skipped" in scores and "ERROR: not found:" in plain.stdout + plain.stderr:
            scores["skipped"] = "no test name that can be run"  # some names in the dataset are cut off
        return {**result, **scores}
    except subprocess.TimeoutExpired:
        return {**result, "skipped": "too slow"}
    finally:
        shell("docker", "rm", "-f", box)
        shell("docker", "rmi", image)


def score(path, bug, sizes=(12, 25, 50)):
    """Compare the traceback alone, and with the trail, with the real fix."""
    fix = changed_lines(bug["patch"])
    recording = Recording(path)
    result = {"statements": recording.size}
    failure = recording.failure()
    if failure is None:
        return {**result, "skipped": "no failure in the recording"}
    raised, _ = failure
    files = {f.name: f for f in recording.files.values()}

    def functions_at(name, lines):
        """The innermost functions that contain these lines."""
        file = files.get(name)
        if file is None:
            return set()
        out = set()
        for line in lines:
            around = [(f["line"], n) for n, f in file.functions.items() if n and f["line"] <= line <= f["last"]]
            if around:
                out.add((name, max(around)[1]))
            else:
                out.add((name, f"line {line}"))  # code outside functions must be hit exactly
        return out

    wanted = set().union(*(functions_at(name, lines) for name, lines in fix.items()))
    result["fix_functions"] = sorted(f"{n}:{f if isinstance(f, str) else files[n].functions[f]['name']}" for n, f in wanted)

    def step_places(steps):
        lines, functions = set(), set()
        for step in steps:
            frame = recording.frame(step.frame)
            lines |= {(step.file, line) for line in range(step.line, step.last + 1)}
            functions.add((step.file, frame.func or f"line {step.line}"))
            # Calls that only handed a value on are part of the answer too.
            # So are plain steps such as `total = 0`, which are shown with the value.
            plain = {s.step for s in step.sources if recording.is_plain(s)}
            for number in plain | {n for source in step.sources for n in source.via}:
                call = recording.step(number)
                if call:
                    lines |= {(call.file, line) for line in range(call.line, call.last + 1)}
                    functions.add((call.file, recording.frame(call.frame).func or f"line {call.line}"))
        return lines, functions

    fixed = {(name, line) for name, lines in fix.items() for line in lines}
    # What a developer sees today: the traceback, from the test to the error.
    trace = recording.traceback(raised)
    trace_lines, trace_functions = lines, functions = step_places(trace)
    result["traceback"] = {"line": bool(lines & fixed), "function": bool(functions & wanted), "steps": len(trace)}
    longest = recording.trail(raised.step, limit=max(sizes))
    for size in sizes:
        # The answer to `why` holds both.
        lines, functions = step_places(longest[:size])
        lines, functions = lines | trace_lines, functions | trace_functions
        result[f"trail_{size}"] = {"line": bool(lines & fixed), "function": bool(functions & wanted), "functions": len(functions)}
    result["functions_run"] = recording.db.execute("SELECT count(*) FROM (SELECT DISTINCT file, func FROM frames)").fetchone()[0]
    ran = {(recording.files[f].name, n) for f, n in recording.db.execute("SELECT DISTINCT file, func FROM frames")}
    result["fix_ran"] = bool(ran & wanted)
    recording.close()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bugs", nargs="+")
    parser.add_argument("--data", default="bench/swebench_verified.json")
    parser.add_argument("--out", required=True)
    parser.add_argument("--score-only", action="store_true", help="use the recordings in --keep again")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--keep", help="folder for the recordings")
    options = parser.parse_args()
    bugs = {b["instance_id"]: b for b in json.loads(Path(options.data).read_text())}
    results = []

    def one(name):
        try:
            if options.score_only:
                result = {"bug": name, **score(Path(options.keep) / name / "run.db", bugs[name])}
            else:
                result = measure(bugs[name], options.keep)
        except Exception as error:
            result = {"bug": name, "error": f"{type(error).__name__}: {error}"}
        results.append(result)
        Path(options.out).write_text(json.dumps(sorted(results, key=lambda r: r["bug"]), indent=1))
        print(json.dumps(result), flush=True)

    with ThreadPoolExecutor(options.jobs) as pool:
        list(pool.map(one, options.bugs))


if __name__ == "__main__":
    main()
