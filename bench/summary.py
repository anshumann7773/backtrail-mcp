"""Prints the numbers for the README from the result of localise.py."""

import json
import statistics
import sys
from collections import Counter
from pathlib import Path


def main() -> None:
    results = json.loads(Path(sys.argv[1]).read_text())
    measured = [r for r in results if "traceback" in r]
    left_out = Counter(r.get("skipped") or r.get("error") for r in results if "traceback" not in r)
    ran = [r for r in measured if r["fix_ran"]]
    count = len(measured)
    print(f"{len(results)} bugs, {count} measured. Left out: {dict(left_out)}")
    print(f"Same error with and without recording: {sum(r['same_error'] for r in results if 'same_error' in r)} of {sum('same_error' in r for r in results)}")
    print(f"The changed function ran at all: {len(ran)} of {count}\n")
    print("| | Changed function | Changed line | Functions to read |\n| --- | --- | --- | --- |")
    for key, name in (("traceback", "Error message"), ("trail_12", "Trail, 12 steps"), ("trail_25", "Trail, 25 steps"), ("trail_50", "Trail, 50 steps")):
        functions, lines = (sum(r[key][what] for r in measured) for what in ("function", "line"))
        read = statistics.median(r[key].get("functions", 0) for r in measured)
        print(f"| {name} | {functions} ({functions / count:.0%}) | {lines} ({lines / count:.0%}) | {read or '-'} |")
    print(f"\nFunctions of the project that ran, median: {statistics.median(r['functions_run'] for r in measured):.0f}")
    for key, name in (("recorded_seconds", "First recording"), ("again_seconds", "Later recordings")):
        slower = sorted(r[key] / r["plain_seconds"] for r in measured)
        seconds = statistics.median(r[key] for r in measured)
        print(f"{name}: {statistics.median(slower):.1f} times as long (from {slower[0]:.1f} to {slower[-1]:.1f}), median {seconds:.1f} s")
    print(f"Without recording: median {statistics.median(r['plain_seconds'] for r in measured):.1f} s")


if __name__ == "__main__":
    main()
