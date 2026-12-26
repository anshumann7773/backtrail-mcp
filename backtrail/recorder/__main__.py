"""Runs a Python program and records it.

    python backtrail/recorder --out run.db --root . -- -m pytest tests/test_cart.py

This runs inside the Python of the project that is being debugged, so it uses
nothing but the standard library and works from Python 3.8 on.
"""

import argparse
import atexit
import builtins
import gc
import hashlib
import importlib.abc
import importlib.machinery
import importlib.util
import marshal
import os
import runpy
import sys
import time
import traceback
import types

HERE = os.path.dirname(os.path.abspath(__file__))

SKIPPED = {"site-packages", "dist-packages", "node_modules", ".venv", "venv", ".tox", ".nox", ".git", ".eggs"}


def load_package():
    """Import the recorder without putting its folder on sys.path."""
    name = "_backtrail_recorder"
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, "__init__.py"), submodule_search_locations=[HERE])
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    from _backtrail_recorder.rewrite import rewrite
    from _backtrail_recorder.runtime import Recorder

    return Recorder, rewrite


class Rewriter(importlib.abc.MetaPathFinder):
    """Rewrites the project's own files when they are imported."""

    def __init__(self, recorder, rewrite, root, cache=None):
        self.recorder = recorder
        self.rewrite = rewrite
        self.root = os.path.join(os.path.realpath(root), "")
        self.cache = cache
        self.skipped = []
        # A cached file is only good for the same recorder and the same Python.
        self.version = hashlib.sha1(sys.version.encode())
        for name in ("rewrite.py", "runtime.py"):
            with open(os.path.join(HERE, name), "rb") as file:
                self.version.update(file.read())

    def wants(self, path):
        real = os.path.realpath(path)
        if not real.startswith(self.root) or not real.endswith(".py") or real.startswith(os.path.join(HERE, "")):
            return False
        return not SKIPPED.intersection(real[len(self.root) :].split(os.sep))

    def compile(self, source, path):
        """Rewrite one file. A file that can't be rewritten runs unchanged."""
        real = os.path.realpath(path)
        # Two versions of a file, before and after importlib.reload, are two files.
        number = int(hashlib.sha1((real + source).encode("utf8", "surrogatepass")).hexdigest()[:12], 16)
        saved = self._saved_name(source, path)
        try:
            code, table = self._load(saved)
        except (OSError, EOFError, ValueError, TypeError):
            try:
                code, table = self.rewrite(source, path, number)
            except (SyntaxError, UnicodeError):
                raise
            except Exception as error:
                self.skipped.append("%s: %s: %s" % (path, type(error).__name__, error))
                return compile(source, path, "exec", dont_inherit=True)
            self._save(saved, code, table)
        self.recorder.file(number, real, source, table)
        return code

    def _saved_name(self, source, path):
        if not self.cache:
            return None
        key = self.version.copy()
        key.update(path.encode())
        key.update(source.encode("utf8", "surrogatepass"))
        return os.path.join(self.cache, key.hexdigest())

    @staticmethod
    def _load(saved):
        if not saved:
            raise OSError
        with open(saved, "rb") as file:
            return marshal.load(file)

    @staticmethod
    def _save(saved, code, table):
        if not saved:
            return
        try:
            part = "%s.%d" % (saved, os.getpid())
            with open(part, "wb") as file:
                marshal.dump((code, table), file)
            os.replace(part, saved)
        except OSError:
            pass  # a full or read-only disk only costs time

    def find_spec(self, name, path=None, target=None):
        for finder in sys.meta_path:
            if finder is self or not hasattr(finder, "find_spec"):
                continue
            spec = finder.find_spec(name, path, target)
            if spec is not None:
                break
        else:
            return None
        if type(spec.loader) is importlib.machinery.SourceFileLoader and spec.origin and self.wants(spec.origin):
            spec.loader = Loader(name, spec.origin, self)
        return spec


class Loader(importlib.machinery.SourceFileLoader):
    def __init__(self, name, path, rewriter):
        super().__init__(name, path)
        self.rewriter = rewriter

    def get_code(self, name):
        path = self.get_filename(name)
        return self.rewriter.compile(self.get_source(name), path)


class PytestPlugin:
    """Notes when each test runs and which exception made it fail."""

    def __init__(self, recorder):
        self.recorder = recorder
        self.started = {}

    def pytest_runtest_logstart(self, nodeid, location):
        self.started[nodeid] = self.recorder.now()

    def pytest_runtest_makereport(self, item, call):
        # A wrapper (see run below): let pytest judge, then note what it said.
        outcome = (yield).get_result().outcome
        if outcome == "passed" and call.when != "call":
            return
        error = call.excinfo.value if call.excinfo else None
        self.recorder.test(
            item.nodeid,
            outcome,
            describe(error),
            error if outcome == "failed" else None,
            self.started.get(item.nodeid, 0),
        )


    def pytest_exception_interact(self, node, call, report):
        """A test file that can't even be imported."""
        if getattr(report, "when", None) != "collect":
            return  # a test, already noted
        error = call.excinfo.value.__cause__ or call.excinfo.value
        self.recorder.test(node.nodeid, "failed", describe(error), error, 0)


def describe(error):
    if error is None:
        return None
    return "".join(traceback.format_exception_only(type(error), error)).strip()[:2000]


def watch_unittest(recorder):
    """The same for unittest."""
    import unittest

    result = unittest.TestResult
    started = {}

    def wrap(method, outcome):
        original = getattr(result, method)

        def wrapped(self, test, *args):
            error = args[0][1] if outcome == "failed" and args and args[0] else None
            if outcome != "started":
                recorder.test(str(test.id() if hasattr(test, "id") else test), outcome, describe(error), error, started.get(id(test), 0))
            else:
                started[id(test)] = recorder.now()
            return original(self, test, *args)

        setattr(result, method, wrapped)

    sub_test = result.addSubTest

    def add_sub_test(self, test, subtest, error):
        if error:
            recorder.test(str(subtest.id()), "failed", describe(error[1]), error[1], started.get(id(test), 0))
        return sub_test(self, test, subtest, error)

    result.addSubTest = add_sub_test

    # Before Python 3.11, a failed subTest is only reported when the whole test is over.
    # Its lines must be noted earlier, while they are still running.
    plain_sub_test = unittest.TestCase.subTest

    class SubTest:
        def __init__(self, *args, **params):
            self.inner = plain_sub_test(*args, **params)

        def __enter__(self):
            return self.inner.__enter__()

        def __exit__(self, kind, error, trace):
            if error is not None:
                recorder.note_error(error)
            return self.inner.__exit__(kind, error, trace)

    unittest.TestCase.subTest = lambda self, *args, **params: SubTest(self, *args, **params)
    wrap("startTest", "started")
    wrap("addSuccess", "passed")
    wrap("addFailure", "failed")
    wrap("addError", "failed")


def run(command, rewriter, recorder):
    """Run `script.py ...` or `-m module ...` like the python command does."""
    if command[0] == "-m":
        module, sys.argv = command[1], command[1:]
        sys.path[0] = os.getcwd()
        if module in ("pytest", "py.test"):
            import pytest

            hook = PytestPlugin.pytest_runtest_makereport
            PytestPlugin.pytest_runtest_makereport = pytest.hookimpl(hookwrapper=True)(hook)
            sys.argv[0] = pytest.__file__
            # pytest would rewrite the assert statements itself.
            sys.exit(pytest.main(["--assert=plain", "-p", "no:cacheprovider"] + command[2:], plugins=[PytestPlugin(recorder)]))
        watch_unittest(recorder)
        runpy.run_module(module, run_name="__main__", alter_sys=True)
        return
    script = command[0]
    sys.argv = command
    sys.path[0] = os.path.dirname(os.path.abspath(script))
    watch_unittest(recorder)
    if sys.version_info >= (3, 9):
        script = os.path.abspath(script)  # as Python itself does
    with open(script, "rb") as file:
        source = importlib.util.decode_source(file.read())
    if rewriter.wants(script):
        code = rewriter.compile(source, script)
    else:
        code = compile(source, script, "exec", dont_inherit=True)
    main = types.ModuleType("__main__")
    main.__file__ = script
    main.__builtins__ = builtins
    main.__loader__ = importlib.machinery.SourceFileLoader("__main__", script)
    sys.modules["__main__"] = main
    exec(code, main.__dict__)


def main():
    parser = argparse.ArgumentParser(prog="backtrail/recorder")
    parser.add_argument("--out", required=True)
    parser.add_argument("--root", required=True)
    parser.add_argument("--cache", help="folder that keeps rewritten files for the next run")
    parser.add_argument("--limit", type=int, default=3_000_000)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    options = parser.parse_args()
    command = options.command[1:] if options.command[:1] == ["--"] else options.command

    Recorder, rewrite = load_package()
    if options.cache:
        os.makedirs(options.cache, exist_ok=True)
    # Rows are many and never garbage, so Python needn't look for garbage as often.
    gc.set_threshold(100_000, 20, 50)
    if os.path.exists(options.out):
        os.remove(options.out)
    recorder = Recorder(options.out, options.limit)
    builtins._bt_ = recorder
    rewriter = Rewriter(recorder, rewrite, options.root, options.cache)
    sys.meta_path.insert(0, rewriter)
    sys.dont_write_bytecode = True
    recorder.meta(command=command, root=rewriter.root, python=sys.version.split()[0], started=time.time())

    end = {"exit": 0, "error": None, "exception": None}

    def finish():
        recorder.meta(finished=time.time(), skipped=rewriter.skipped, **end)
        recorder.close()

    atexit.register(finish)
    try:
        run(command, rewriter, recorder)
    except SystemExit as error:
        code = error.code
        end["exit"] = code if isinstance(code, int) else 0 if code is None else 1
        raise
    except BaseException as error:
        recorder.note_error(error)
        end.update(exit=1, error=describe(error), exception=recorder.number(error))
        # Leave this file out of the traceback the user sees.
        trace = error.__traceback__
        while trace is not None and trace.tb_frame.f_code.co_filename.startswith((HERE, "<frozen runpy>")):
            trace = trace.tb_next
        sys.excepthook(type(error), error.with_traceback(trace), trace)
        sys.exit(1)


if __name__ == "__main__":
    main()
