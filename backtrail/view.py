"""The data that the trail view in ui/trail.html draws."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from .questions import Trail
from .recording import Recording, Step

AROUND = 3  # lines of code before and after


def page() -> str:
    """The trail view as one HTML document with its fonts inside."""
    folder = Path(__file__).parent / "ui"
    fonts = (folder / "fonts.css").read_text()
    return (folder / "trail.html").read_text().replace("/* FONTS */", fonts)


def trail(recording: Recording, run: str, answer: Trail) -> dict:
    steps = {s.id: s for s in answer.steps}
    # The places where a value was simply written down are the ends of the trail.
    for step in answer.steps:
        for source in step.sources:
            if source.step not in steps and recording.is_plain(source):
                steps[source.step] = replace(recording.step(source.step), sources=[])
    return {
        "run": run,
        "command": " ".join(recording.meta["command"]),
        "test": answer.test,
        "error": answer.error,
        "title": answer.title,
        "steps": [_step(recording, s) for s in steps.values()],
        "last": recording.meta.get("rows", 0),
    }


def _step(recording: Recording, step: Step) -> dict:
    file = recording.files[recording.frame(step.frame).file]
    first, last = max(1, step.line - AROUND), min(len(file.lines), step.last + AROUND)
    return {
        "id": step.id,
        "file": step.file,
        "line": step.line,
        "last": step.last,
        "function": step.function,
        "code": step.code,
        "lines": [[n, file.lines[n - 1]] for n in range(first, last + 1)],
        "gave": [[name, value] for name, value in step.results],
        "used": [
            {"text": s.text, "value": s.value, "step": s.step, "note": s.note, "via": [recording.step(v).place for v in s.via]}
            for s in step.sources
        ],
        "because": step.because and {"text": step.because.text, "value": step.because.value, "step": step.because.step},
    }
