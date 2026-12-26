"""The MCP server, asked by a real MCP client."""

import json
import re
import sys
import venv
from pathlib import Path

import pytest
from mcp import Client, StdioServerParameters

from backtrail.runs import understand
from backtrail.server import TRAIL_PAGE, mcp, runs

BAKERY = Path(__file__).parent.parent / "examples" / "bakery"
TOOLS = {"record", "why", "why_not", "history", "find_value", "look", "compare"}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "folder", tmp_path / "home")
    runs.open.clear()


@pytest.fixture
async def client():
    async with Client(mcp) as client:
        yield client


async def record(client, command="pytest -q test_orders.py", project=BAKERY, **more):
    return await client.call_tool("record", {"command": command, "project": str(project), "python": sys.executable, **more})


async def test_tools_are_described(client):
    tools = {t.name: t for t in (await client.list_tools()).tools}
    assert set(tools) == TOOLS
    for tool in tools.values():
        assert tool.description and tool.annotations
        assert all(p.get("description") for p in tool.input_schema["properties"].values()), tool.name
    assert tools["why"].annotations.read_only_hint and not tools["record"].annotations.read_only_hint


async def test_a_failing_test_leads_to_the_cause(client):
    result = await record(client)
    words = result.content[0].text
    assert not result.is_error
    assert "1380" in words and "self.lines.append(Line(name, price, count))" in words and "Rye bread" in words
    assert result.structured_content["run"] == "run-1"
    json.dumps(result.structured_content)


async def test_every_question(client):
    words = (await record(client)).content[0].text
    step = int(re.search(r"#(\d+)", words)[1])
    await record(client)
    asked = {
        "why": {"run": "run-1", "step": step},
        "why_not": {"run": "run-1", "place": "orders.py:21"},
        "history": {"run": "run-1", "name": "total"},
        "find_value": {"run": "run-1", "value": "1380"},
        "look": {"run": "run-1", "step": step},
        "compare": {"first": "run-1", "second": "run-2"},
    }
    for name, arguments in asked.items():
        result = await client.call_tool(name, arguments)
        assert not result.is_error and len(result.content[0].text) > 20, name


@pytest.mark.parametrize(
    "tool, arguments, words",
    [
        ("record", {"command": "npm test", "project": str(BAKERY)}, "Only Python"),
        ("record", {"command": "missing.py", "project": str(BAKERY)}, "no file missing.py"),
        ("record", {"command": "pytest", "project": "somewhere"}, "full path"),
        ("record", {"command": "python -c 'print(1)'", "project": str(BAKERY)}, "Put the code in a file"),
        ("record", {"command": "pytest 'tests", "project": str(BAKERY)}, "No closing quotation"),
        ("record", {"command": "python -m", "project": str(BAKERY)}, "Say which"),
        ("why", {"run": "run-99"}, "no recording"),
        ("why", {"run": "../../etc/passwd"}, "no recording"),
    ],
)
async def test_mistakes_get_a_helpful_answer(client, tool, arguments, words):
    result = await client.call_tool(tool, arguments)
    assert result.is_error and words in result.content[0].text


def test_options_of_python_are_not_the_script(tmp_path):
    (tmp_path / "app.py").touch()
    for options in ("-u", "-W ignore", "-Wignore", "-X dev", "-u -X dev -W error"):
        assert understand(f"python {options} app.py -W 3", tmp_path, None)[1] == ["app.py", "-W", "3"]


async def test_a_python_without_pytest(client, tmp_path):
    venv.create(tmp_path / ".venv", with_pip=False)
    result = await client.call_tool("record", {"command": "pytest", "project": str(tmp_path)})
    assert result.is_error and "pytest is not installed for" in result.content[0].text


async def test_a_program_that_never_ends(client, tmp_path):
    (tmp_path / "forever.py").write_text("n = 0\nwhile True:\n    n = (n + 1) % 1000\n")
    words = (await record(client, "forever.py", tmp_path, timeout=3)).content[0].text
    assert "was stopped after 3 seconds" in words
    assert "main" in words or "steps" in words
    assert not (await client.call_tool("history", {"run": "run-1", "name": "n"})).is_error


async def test_the_trail_page(client):
    page = (await client.read_resource(TRAIL_PAGE)).contents[0]
    assert page.mime_type == "text/html;profile=mcp-app"
    assert "/* FONTS */" not in page.text
    assert not re.search(r"(src|href)=[\"']https?:", page.text), "the page must not load anything from the internet"


async def test_over_stdio(tmp_path):
    """The way Claude, Cursor and the others start it."""
    server = StdioServerParameters(command=sys.executable, args=["-m", "backtrail"], env={"BACKTRAIL_HOME": str(tmp_path)}, cwd=Path(__file__).parent.parent)
    async with Client(server) as client:
        assert {t.name for t in (await client.list_tools()).tools} == TOOLS
        assert "1380" in (await record(client)).content[0].text
