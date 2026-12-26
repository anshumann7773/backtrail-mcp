"""Turns answers into short text that an AI can read.

Every number written as #123 is a step, and can be used in the next question.
"""

from __future__ import annotations

from collections import Counter

from .questions import Change, Difference, Moment, Trail, WhyNot
from .recording import Recording, Source, Step

VALUE = 110


def cut(text: str, limit: int = VALUE) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def step_line(step: Step) -> str:
    return f"#{step.id}  {step.place}  in {step.function}\n    {cut(step.code, 160)}"


def results(step: Step) -> str:
    """`t = -6`, or `returned None`."""
    out = []
    for name, value in step.results[:6]:
        if name in ("returned", "raised", "yielded"):
            out.append(f"{name} {cut(value)}")
        elif name != "test":
            out.append(f"{name} = {cut(value)}")
    return ", ".join(out)


# How a value got here, by the note of its source.
HOW = {
    "argument": "passed in at",
    "last changed": "last changed at",
    "put in": "put in at",
    "raised at": "raised at",
    "caught at": "caught at",
    "first seen at": "first seen at",
    "built by": "built by",
}


def source_line(recording: Recording, source: Source) -> str:
    line = f"      {cut(source.text, 70)} = {cut(source.value)}"
    if source.step:
        line += f"   <- {HOW.get(source.note, 'from')} #{source.step}"
        if source.via:
            places = [recording.step(v).place for v in source.via[:4]]
            more = f" and {len(source.via) - 4} more" if len(source.via) > 4 else ""
            line += f", handed on through {', '.join(places)}{more}"
        if recording.is_plain(source):
            origin = recording.step(source.step)
            line += f"  {origin.place}  `{cut(origin.code, 80)}`"
    elif source.note:
        line += f"   ({source.note})"
    return line


def step_block(recording: Recording, step: Step) -> str:
    lines = [step_line(step)]
    result = results(step)
    if result:
        lines[0] += f"\n    gave: {result}"
    if step.sources:
        lines.append("    used:")
        lines += [source_line(recording, s) for s in step.sources[:10]]
        if len(step.sources) > 10:
            lines.append(f"      and {len(step.sources) - 10} more values")
    if step.because and step.because.value == "called":
        lines.append(f"    {step.because.text} was called at #{step.because.step}")
    elif step.because:
        lines.append(f"    ran because `{cut(step.because.text, 80)}` was {step.because.value}   <- #{step.because.step}")
    return "\n".join(lines)


def run_head(recording: Recording, run, timeout: float) -> str:
    """The first lines after a recording."""
    outcomes = Counter(t["outcome"] for t in recording.tests)
    if run.exit is None:
        end = f"was stopped after {timeout} seconds; what it did until then is recorded"
    elif outcomes:
        end = f"ran {outcomes.total()} test{'s' if outcomes.total() > 1 else ''}: " + ", ".join(f"{n} {o}" for o, n in sorted(outcomes.items()))
    else:
        end = f"ended with exit code {run.exit}"
    lines = [f"{run.id}: `{' '.join(recording.meta['command'])}` {end}. {recording.size:,} steps recorded in {run.seconds:.1f} s."]
    if recording.meta.get("dropped_before"):
        lines.append(f"The run was too long to keep whole: everything before step #{recording.meta['dropped_before']} is gone.")
    if recording.meta.get("skipped"):
        lines.append("These files ran without being recorded: " + "; ".join(recording.meta["skipped"][:5]))
    failed = [t["name"] for t in recording.tests if t["outcome"] == "failed"]
    if len(failed) > 1:
        lines.append(f"This is about the first failure. Others: {', '.join(failed[1:6])}. Ask why with test=... for one of them.")
    return "\n".join(lines)


def trail(recording: Recording, answer: Trail) -> str:
    head = []
    if answer.test:
        head.append(f"Failing test: {answer.test}")
    if answer.error:
        head.append(answer.error)
    if len(answer.stack) > 1:
        head.append("The error passed through:")
        stack = answer.stack if len(answer.stack) <= 14 else answer.stack[:4] + [None] + answer.stack[-9:]
        for step in stack:
            head.append(f"  #{step.id}  {step.place} in {step.function}  `{cut(step.code, 80)}`" if step else f"  ... {len(answer.stack) - 13} more ...")
    head.append("The trail, from the end back towards the cause:" if answer.steps else "Nothing was recorded here.")
    return "\n".join(head) + "\n\n" + "\n\n".join(step_block(recording, s) for s in answer.steps)


def why_not(recording: Recording, answer: WhyNot) -> str:
    head = f"{answer.place}  {cut(answer.code, 160)}"
    if answer.ran:
        count = len(answer.ran)
        times = "once" if count == 1 else f"{count} times"
        out = [head, f"This line did run, {times}."]
        out += [f"  #{s.id}  {results(s) or 'no new values'}" for s in answer.steps]
        return "\n".join(out)
    return "\n\n".join([f"{head}\nThis line never ran. {answer.reason}"] + [step_block(recording, s) for s in answer.steps])


def history(name: str, changes: list[Change], limit: int = 40) -> str:
    count = len(changes)
    lines = [f"{name} was set {'once' if count == 1 else f'{count} times'}:"]
    shown = changes if count <= limit else changes[:10] + [None] + changes[-(limit - 10) :]
    for change in shown:
        if change is None:
            lines.append(f"  ... {count - limit} more ...")
            continue
        owner = f"  ({change.owner})" if change.owner else ""
        lines.append(f"  #{change.step}  {change.place} in {change.function}:  {cut(change.value)}{owner}")
    return "\n".join(lines)


def found(recording: Recording, value: str, total: int, steps: list[Step]) -> str:
    head = f"{value} appeared in {total} step{'' if total == 1 else 's'}. First seen here (one line of code is listed once):"
    return head + "\n\n" + "\n\n".join(step_block(recording, s) for s in steps)


def moment(recording: Recording, answer: Moment) -> str:
    step = answer.step
    lines = [step_block(recording, step), "", "Code:"]
    for number, code in answer.lines:
        lines.append(f"  {'>' if step.line <= number <= step.last else ' '} {number:4} {code}")
    lines += ["", "Variables before this line:" if step.kind != "Enter" else "Parameters:"]
    lines += [f"  {v.text} = {cut(v.value)}   <- #{v.step}" for v in answer.variables] or ["  none"]
    if answer.callers:
        lines += ["", "Called from:"]
        lines += [f"  #{c.id}  {c.place} in {c.function}:  {cut(c.code, 100)}" for c in answer.callers]
    return "\n".join(lines)


def difference(one: Recording, two: Recording, answer: Difference) -> str:
    lines = [f"The two runs took the same {answer.same} steps at first."]
    if answer.value:
        a, b = answer.value
        lines += ["", f"First different value, at {a.place} in {a.function}:  {cut(a.code)}"]
        lines += [f"  first run   #{a.id}:  {results(a) or cut(str(a.results))}", f"  second run  #{b.id}:  {results(b) or cut(str(b.results))}"]
    if answer.path:
        a, b = answer.path
        lines += ["", "First step that only one run took:"]
        lines.append(f"  first run:   {step_line(a)}" if a else "  first run:   had already ended")
        lines.append(f"  second run:  {step_line(b)}" if b else "  second run:  had already ended")
        if answer.decided:
            lines += ["", "The last test or loop before that:"]
            lines += ["first run:", step_block(one, answer.decided[0]), "second run:", step_block(two, answer.decided[1])]
    if not answer.value and not answer.path:
        lines.append("There is no difference.")
    return "\n".join(lines)
