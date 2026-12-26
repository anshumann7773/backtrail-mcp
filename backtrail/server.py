"""The MCP server: seven tools over recorded Python runs."""

from __future__ import annotations

import functools
from typing import Annotated

import anyio.to_thread
from mcp.server import MCPServer
from mcp.server.apps import Apps
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import Field

from . import questions, text, view
from .runs import Runs

INSTRUCTIONS = """\
Backtrail records a Python program while it runs, so that you can ask about the past instead of adding print statements.

1. Call record with the command that fails, for example `pytest tests/test_cart.py::test_total`. If it fails, the answer already \
holds the trail: the failing line, the values it used, and the earlier steps that made them.
2. Read the trail from top to bottom and find the first step whose result is wrong although the values it used are right. The bug is there.
3. If the trail ends too early, call why with one of the step numbers. Call why_not for a line that should have run but didn't.
4. After a fix, record again. compare shows where the two runs start to differ.

Steps are written #123. They belong to one run."""

TRAIL_PAGE = "ui://backtrail/trail.html"

READS = ToolAnnotations(read_only_hint=True, open_world_hint=False)
# Recording runs the user's program, which may do anything.
RUNS_CODE = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True)

RunId = Annotated[str, Field(description="The recording, for example run-3.")]
StepId = Annotated[int, Field(description="A step number from an earlier answer, without the #.")]
Test = Annotated[str | None, Field(description="Part of a test's name, if several tests ran.")]
Limit = Annotated[int, Field(ge=1, le=60, description="How many steps to follow back.")]

runs = Runs()
apps = Apps()


def answers(function):
    """Run a question in a thread, one at a time, and pass on what the AI can fix."""

    @functools.wraps(function)
    async def tool(**arguments):
        def work():
            with runs.lock:
                return function(**arguments)

        try:
            return await anyio.to_thread.run_sync(work)
        except questions.Unanswerable as problem:
            raise ToolError(str(problem)) from None

    return tool


def with_view(words: str, data: dict) -> CallToolResult:
    """Words for the AI, and data for the trail view."""
    return CallToolResult(content=[TextContent(text=words)], structured_content=data)


@apps.tool(resource_uri=TRAIL_PAGE, title="Record a Python run", annotations=RUNS_CODE)
async def record(
    command: Annotated[str, Field(description="pytest ..., python -m ..., or script.py with its arguments. Run as few tests as you can.")],
    project: Annotated[str, Field(description="Full path of the project folder. Only code inside it is recorded.")],
    python: Annotated[str | None, Field(description="The project's Python, if it isn't in .venv or venv.")] = None,
    timeout: Annotated[int, Field(ge=1, le=1800, description="Stop after this many seconds.")] = 120,
) -> CallToolResult:
    """Run a Python program or test once and record everything it does. If it fails, the answer shows the trail from the failure back to its cause."""
    try:
        run = await runs.record(command, project, python, timeout)
    except questions.Unanswerable as problem:
        raise ToolError(str(problem)) from None

    def describe() -> CallToolResult:
        with runs.lock:
            recording = runs.get(run.id)
            words = [text.run_head(recording, run, timeout)]
            data = {}
            if recording.failure():
                answer = questions.why(recording)
                words.append(text.trail(recording, answer))
                data = view.trail(recording, run.id, answer)
            elif run.output:
                words.append("What the program printed:\n" + run.output)
            return with_view("\n\n".join(words), data)

    return await anyio.to_thread.run_sync(describe)


@apps.tool(resource_uri=TRAIL_PAGE, title="Why did this happen?", annotations=READS)
@answers
def why(
    run: RunId,
    step: Annotated[int | None, Field(description="Start at this step. Leave it out to start at the failure.")] = None,
    name: Annotated[str | None, Field(description="Follow only this value of the step, written as in the code, for example self.price.")] = None,
    test: Test = None,
    limit: Limit = 12,
) -> CallToolResult:
    """Follow a value back to where it came from: through variables, attributes, lists, calls and files. Every line shows real values from the run."""
    recording = runs.get(run)
    answer = questions.why(recording, step, name, test, limit)
    return with_view(text.trail(recording, answer), view.trail(recording, run, answer))


apps.add_html_resource(TRAIL_PAGE, view.page(), title="Trail", prefers_border=False)

mcp = MCPServer(
    "backtrail",
    title="Backtrail",
    instructions=INSTRUCTIONS,
    website_url="https://github.com/anshumann7773/backtrail-mcp",
    extensions=[apps],
)


@mcp.tool(title="Why did this line not run?", annotations=READS)
@answers
def why_not(run: RunId, place: Annotated[str, Field(description="file:line, for example shop/cart.py:21.")]) -> str:
    """Explain why a line never ran: which condition was wrong, where the function left early, or that nobody called it. If it did run, say when."""
    recording = runs.get(run)
    return text.why_not(recording, questions.why_not(recording, place))


@mcp.tool(title="All values of a variable", annotations=READS)
@answers
def history(
    run: RunId,
    name: Annotated[str, Field(description="A variable (total), or an attribute with a dot (self.qty).")],
    where: Annotated[str | None, Field(description="Only in this function or file.")] = None,
) -> str:
    """List every value that a variable or attribute had, in order, with the step that set it."""
    return text.history(name, questions.history(runs.get(run), name, where))


@mcp.tool(title="Where did this value first appear?", annotations=READS)
@answers
def find_value(run: RunId, value: Annotated[str, Field(description="As Python shows it, for example -6 or 'abc'.")]) -> str:
    """Find the first steps at which a value appeared anywhere in the program. Good for a strange number in the output."""
    recording = runs.get(run)
    return text.found(recording, value, *questions.find_value(recording, value))


@mcp.tool(title="Look at one moment", annotations=READS)
@answers
def look(run: RunId, step: StepId) -> str:
    """Show one moment like a debugger would: the code around it, all local variables, and who called the function."""
    recording = runs.get(run)
    return text.moment(recording, questions.look(recording, step))


@mcp.tool(title="Compare two runs", annotations=READS)
@answers
def compare(first: RunId, second: RunId, test: Test = None) -> str:
    """Find the first step at which two runs went different ways. Good for a test that only fails sometimes, or for before and after a fix."""
    one, two = runs.get(first), runs.get(second)
    return text.difference(one, two, questions.compare(one, two, test))


@mcp.prompt(title="Find the cause of a failing test")
def find_cause(command: str, project: str) -> str:
    """Record a failing command, find the cause and explain it."""
    return (
        f"Record `{command}` in {project} with Backtrail. Follow the trail back to the first step whose result is wrong "
        "although the values it used are right. Tell me in plain words what went wrong, show the steps that prove it, "
        "then suggest the smallest fix. Don't change any file before I agree."
    )


def main() -> None:
    mcp.run()
