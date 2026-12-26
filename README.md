# Backtrail

**An MCP server that lets an AI walk back through a Python program, from the wrong value to the line that caused it.**

[Click through a recorded bug in your browser](https://anshumann7773.github.io/backtrail-mcp/)

![A failing Astropy test. Two steps back, the values stand under the code: the line says "read terr 1", the pattern only knows "READ" in capital letters](docs/pictures/astropy-dark.png)

When a test fails, you see where the program ended up, not where it went wrong. An AI that helps you debug has the same problem, so it guesses, adds print statements and runs the test again.

Backtrail records one run completely. After that the AI can ask questions about the past: where did this `None` come from, why did this line never run, where did these two runs part? The picture is a real bug in Astropy. The error says `Unrecognized QDP line: read terr 1`. Two steps back you see why.

## What is an MCP server?

An AI model can only read and write text. The [Model Context Protocol](https://modelcontextprotocol.io) is an open standard for giving it tools. An MCP server is a small program that offers such tools, and every app that speaks the protocol can use them: Claude, VS Code, Cursor and others. You build it once and it works in all of them.

Backtrail offers seven tools:

| Tool | Question it answers |
| --- | --- |
| `record` | Run this test or script once and keep everything it did. If it fails, the answer already holds the trail. |
| `why` | Where did this value come from? It is followed through variables, attributes, lists, calls and files. |
| `why_not` | Why did this line never run? |
| `history` | Which values did this variable have, and which lines set them? |
| `find_value` | Where did this strange number first appear? |
| `look` | What did this moment look like: code, all variables, callers? |
| `compare` | Where did a good and a bad run start to differ? |

In apps that support [MCP Apps](https://github.com/modelcontextprotocol/ext-apps), the trail also appears as the small interactive page in the pictures. Everywhere else the AI gets it as text.

## An example

A bakery charges Leo 13.80 instead of 5.40 ([code](examples/bakery)). The AI calls `record("pytest test_orders.py")` and gets this back, shortened here:

```text
Failing test: test_orders.py::test_each_customer_pays_for_their_own_order
AssertionError: assert leo.total() == 540, but leo.total() is 1380

#107  orders.py:26  in Order.total
    total += line.cost
    gave: total = 1380
    used:
      total = 840   <- from #96
      line.cost = 540   <- from #110

#99  orders.py:12  in Line.cost
    return self.price * self.count
    gave: returned 840
    used:
      self.price = 420   <- from #44
      self.count = 2   <- from #46

#44  orders.py:7  in Line.__init__
    self.price = price
    gave: self.price = 420
    used:
      price = 420   <- passed in at #29, handed on through orders.py:21  test_orders.py:6  `mia.add("Rye bread", 420, count=2)`
```

Leo pays for Mia's rye bread, because both orders share one list: `def __init__(self, customer, lines=[])`.

![The same trail as a page: the dashed line shows the way back to the line where Mia's bread was added](docs/pictures/cause.png)

## Does it find real bugs?

I took 100 bugs from [SWE-bench Verified](https://huggingface.co/datasets/princeton-nlp/SWE-bench_Verified), drawn at random: real bugs in Django, SymPy, Matplotlib, Sphinx and other well-known projects, each with a failing test and the fix the maintainers made. Backtrail recorded the failing test once. Does the answer lead to a function that the real fix changed?

| What the AI gets | Reaches a changed function | Reaches a changed line | Functions it has to read |
| --- | --- | --- | --- |
| Error message with traceback | 19 of 91 (21%) | 11 (12%) | |
| Backtrail, 12 steps | 36 of 91 (40%) | 24 (26%) | 6 |
| Backtrail, 50 steps | **41 of 91 (45%)** | **31 (34%)** | 13 |

So Backtrail leads to the right function in about twice as many bugs, and the AI reads 13 functions instead of the 913 that ran (both medians).

- **Same error.** In all 91 bugs the test failed with the same error message with and without the recorder.
- **Slower.** The first recording took 9.5 times as long as the plain test (median, 1.0 s became 10.9 s), the worst one 40 times. Later recordings took 4.7 times as long, because the rewritten files are kept.
- **Nine bugs are missing.** Six have no test name that can be run, two need a Python older than 3.8, and one test didn't fail.
- **It can't win them all.** In 13 of the 91 the function that the fix changed never ran, so no recording can show it.

No AI took part in this test. It shows how often the answer contains the right place, not how many more bugs an AI fixes with it. The traceback is part of Backtrail's answer, so it can never do worse than the traceback alone.

I tuned the trail on 33 other bugs. A first pass over the 100 showed two mistakes in the recorder. I fixed both, left the choice of the trail as it was, and measured all 100 again. The [method](bench/README.md) and the [result for every bug](results/unseen.json) are here.

## Install

You need [uv](https://docs.astral.sh/uv/) and Python 3.11 or newer for the server. The project you debug can use Python 3.8 or newer. Backtrail runs it with the Python in its `.venv` or `venv` folder. If your environment is somewhere else, tell the AI where, because pytest and the other packages must be installed there.

**Claude Code**

```sh
claude mcp add backtrail -- uvx --from git+https://github.com/anshumann7773/backtrail-mcp backtrail
```

**Claude Desktop, Cursor and most others** use this entry in their MCP settings file:

```json
{
  "mcpServers": {
    "backtrail": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/anshumann7773/backtrail-mcp", "backtrail"]
    }
  }
}
```

VS Code uses the same entry in `.vscode/mcp.json`, but calls the outer key `servers`.

Then ask: *"Record `pytest tests/test_cart.py` in /path/to/project with Backtrail and find out why it fails."*

`record` runs your program with your rights, just as a terminal would, so apps ask before they use it. Everything stays on your computer: recordings are SQLite files in `~/.cache/backtrail`, and the newest 20 are kept. They contain the values your program worked with, passwords included.

## How it works

```mermaid
flowchart LR
  AI["AI app"] -- "record, why, ..." --> S["MCP server"]
  S -- starts --> P["Your program<br>with the recorder inside"]
  P -- "values and statements" --> D[("SQLite")]
  D --> Q["Questions"] --> S
```

1. **Rewriting.** An import hook takes the syntax tree of each file in your project and wraps the expressions in small calls that note a value and hand it on. `total += line.cost` becomes roughly `step(41); total += note(line.cost); set("total", total)`. Line numbers, tracebacks and results stay the same. Installed packages are not touched, which keeps it fast enough.
2. **Recording.** Each value is stored as a short text at the moment it is used, next to the statement and the function call it belongs to. Objects get a number, so that a change made through another name is noticed. Making the text never runs your code: a custom `__repr__` with side effects would change the program that is being watched.
3. **Asking.** `why` searches backwards for the statement that made each value, and follows parameters to the caller, results to the `return`, list items to the `append`, and imported names to their file. Many ways lead back, so it takes the likeliest first: plain values, then conditions, then whole objects.

| File | What it does |
| --- | --- |
| [`recorder/rewrite.py`](backtrail/recorder/rewrite.py) | Wraps the code |
| [`recorder/runtime.py`](backtrail/recorder/runtime.py) | Notes the values, no dependencies |
| [`recording.py`](backtrail/recording.py) | Reads a recording, finds where a value came from |
| [`questions.py`](backtrail/questions.py) | The seven questions |
| [`server.py`](backtrail/server.py) | The MCP server |
| [`ui/trail.html`](backtrail/ui/trail.html) | The page inside the AI app |

## Limits

- **Missing code leaves no trace.** If the fix is a check that nobody wrote, the trail ends near it at best.
- **Only your project is recorded.** A value that changes inside an installed package or a C extension shows up as "changed outside the recorded code".
- **It is slower.** See the numbers above. Long loops fill the recording, which then drops its oldest part (after 3 million rows).
- Functions that use `locals()`, `exec` or `eval` run, but are not recorded, because they would see the added names.
- Code that looks at itself, such as a line-by-line debugger or a check of a function's local names, sees the added code. I also recorded test files from CPython 3.13 itself, and several of them gave a different result than without the recorder.
- Child processes are not recorded, so tests that run in parallel must run in one process. It has not been tested on Windows.

## What was there before

The idea is old and good. [Whyline](https://www.cs.cmu.edu/~marmalade/whyline-java.html) (Ko and Myers, Carnegie Mellon) let people ask a Java program "why did" and "why didn't" questions, and Backtrail brings those questions to Python and to AI assistants.

What I found when I looked in December 2026:

- [Undo](https://docs.undo.io/UndoAIWithYourAgent.html) (commercial, C++ and Java) and [rr-mcp](https://github.com/jnjaeschke/rr-mcp) (native programs on Linux) give an AI a debugger that can also run backwards.
- [mcp-debugger](https://github.com/debugmcpdev/mcp-debugger) and similar servers set breakpoints in Python and step forwards.
- [tracesnap](https://github.com/bangi98/mindplayer) records Python line by line for a person to replay in the browser.

I found none that records Python and tells an AI where a value came from.

## Work on it

```sh
git clone https://github.com/anshumann7773/backtrail-mcp && cd backtrail-mcp
uv run pytest
uv run ruff check .
python site/build.py   # rebuilds the demo page
```

The tests run on Python 3.11 to 3.14, and the recorder also on 3.8 to 3.10. They compare a recorded program with the same program running alone: output, exit code and traceback must be equal.

I built this project with the help of an AI coding assistant.

MIT licence. The font Overpass is under the [SIL Open Font License](backtrail/ui/OFL.txt), and the code in the pictures belongs to [Astropy](https://github.com/astropy/astropy) and [Sphinx](https://github.com/sphinx-doc/sphinx) (both BSD).
