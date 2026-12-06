#!/usr/bin/env python3
"""The one way to run the tests, on every OS (same command locally and in CI). Standard library only.

  python tests/run.py                  run everything
  python tests/run.py -k ollama        only tests whose name contains 'ollama' (repeatable)
  python tests/run.py --fast           skip slow browser and launcher subprocess suites (fast TDD loop)
  python tests/run.py --repeat 5       run the whole suite 5 times; any failure fails (finds flaky tests)
  python tests/run.py --failfast       stop at the first failure
  python tests/run.py --list           print the tests that would run, run nothing
  python tests/run.py --as mac         pretend to be an Apple Silicon Mac (also: mac-intel, linux, linux-arm)
  python tests/run.py --cov            measure line+branch coverage of utils/ (needs: pip install coverage)
  python tests/run.py --cov --min 85   ... and fail if coverage is below 85 %

Exit code: 0 all passed, 1 a test failed, 2 nothing ran or bad usage (zero tests is never a pass).
Syntax warnings, invalid escape sequences and FutureWarnings are errors here: they have hidden real bugs.
"""
from __future__ import annotations

import argparse
import os
import platform
import subprocess
import sys
import time
import unittest
import warnings
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
# Machines the suite can pretend to be (--as NAME). No Windows persona: ctypes.windll and winreg cannot be faked on
# another OS, and CI already runs the real thing on windows-latest.
PERSONAS = {"mac": ("Darwin", "arm64"), "mac-intel": ("Darwin", "x86_64"),
            "linux": ("Linux", "x86_64"), "linux-arm": ("Linux", "aarch64")}


class TimedResult(unittest.TextTestResult):
    def startTest(self, test):
        self._t0 = time.perf_counter()
        super().startTest(test)

    def stopTest(self, test):
        self.timings = getattr(self, "timings", [])
        self.timings.append((time.perf_counter() - self._t0, test.id()))
        super().stopTest(test)


# Slow end-to-end suites skipped under --fast (still run in default, --repeat, and CI).
SLOW_CLASSES = {"TestBrowser", "TestPageHistoryAndFiles", "TestServeMenuSplitModels",
                "TestLauncherExitStatus", "TestLaunchpadLauncher"}


def collect(patterns: list, fast: bool = False) -> unittest.TestSuite:
    loader = unittest.TestLoader()
    if patterns:
        loader.testNamePatterns = [p if "*" in p else f"*{p}*" for p in patterns]
    suite = loader.discover(str(HERE), pattern="test_*.py", top_level_dir=str(HERE))
    if not fast:
        return suite
    kept = [t for t in flatten(suite) if t.id().rsplit(".", 2)[-2] not in SLOW_CLASSES]
    return unittest.TestSuite(kept)


def flatten(suite) -> list:
    out = []
    for item in suite:
        out.extend(flatten(item) if isinstance(item, unittest.TestSuite) else [item])
    return out


def run_once(patterns: list, failfast: bool, quiet: bool, fast: bool = False) -> tuple:
    suite = collect(patterns, fast=fast)
    count = suite.countTestCases()
    if count == 0:
        return 2, 0
    runner = unittest.TextTestRunner(verbosity=1 if quiet else 2, failfast=failfast, buffer=quiet,
                                     resultclass=TimedResult, stream=sys.stdout)
    result = runner.run(suite)
    slow = sorted(getattr(result, "timings", []), reverse=True)[:5]
    print("\nslowest: " + ", ".join(f"{t:.1f}s {i.rsplit('.', 2)[-2]}.{i.rsplit('.', 1)[-1]}" for t, i in slow))
    return (0 if result.wasSuccessful() else 1), count


def run_with_coverage(argv: list, minimum: int) -> int:
    try:
        import coverage  # noqa: F401
    except ImportError:
        print("coverage is not installed:  python -m pip install coverage   (it is in requirements.txt)")
        return 2
    base = [sys.executable, "-m", "coverage"]
    env = dict(os.environ, COVERAGE_FILE=str(ROOT / ".coverage"))
    rc = subprocess.run(base + ["run", "--branch", f"--source={ROOT / 'utils'}", str(Path(__file__).resolve())] + argv,
                        cwd=str(ROOT), env=env).returncode
    report = subprocess.run(base + ["report", "-m"] + ([f"--fail-under={minimum}"] if minimum else []),
                            cwd=str(ROOT), env=env).returncode
    return rc or report


def parse_args(argv: list | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Run the llama-cpp-launchpad tests.")
    ap.add_argument("-k", action="append", default=[], metavar="TEXT", help="only tests whose name contains TEXT")
    ap.add_argument("--repeat", type=int, default=1, metavar="N", help="run the suite N times (flaky-test hunt)")
    ap.add_argument("--failfast", action="store_true")
    ap.add_argument("--fast", action="store_true", help="skip slow browser and launcher subprocess suites")
    ap.add_argument("--list", action="store_true", help="list the selected tests and exit")
    ap.add_argument("--quiet", "-q", action="store_true")
    ap.add_argument("--as", dest="persona", choices=sorted(PERSONAS), metavar="NAME",
                    help="pretend to be another machine (%s) so host-dependent tests fail here, not on CI" % ", ".join(sorted(PERSONAS)))
    ap.add_argument("--cov", action="store_true", help="measure coverage of utils/")
    ap.add_argument("--min", type=int, default=0, metavar="PCT", help="with --cov: fail below this percentage")
    args = ap.parse_args(argv)
    if args.repeat < 1:
        ap.error("--repeat must be at least 1")
    return args


def child_args(args: argparse.Namespace) -> list:
    """The options to hand to the coverage child process, rebuilt from the parsed values so that any spelling
    the user typed (`--min 85`, `--min=85`, `-q`, `--repeat=2`) works. --cov and --min are for the parent."""
    out = ["--as", args.persona] if args.persona else []
    for text in args.k:
        out += ["-k", text]
    if args.repeat != 1:
        out += ["--repeat", str(args.repeat)]
    for flag, on in (("--failfast", args.failfast), ("--fast", args.fast), ("--list", args.list),
                     ("--quiet", args.quiet)):
        if on:
            out.append(flag)
    return out


def apply_persona(name: str):
    """Make platform.system() / platform.machine() report another machine. Returns a function that undoes it.
    LP_TEST_PERSONA is set so a test can tell it is running as a persona. sys.platform is left alone on purpose:
    the standard library (os.path, subprocess) needs the real value."""
    system, machine = PERSONAS[name]
    real = (platform.system, platform.machine, os.environ.get("LP_TEST_PERSONA"))
    platform.system, platform.machine = (lambda: system), (lambda: machine)
    os.environ["LP_TEST_PERSONA"] = name

    def undo() -> None:
        platform.system, platform.machine = real[0], real[1]
        if real[2] is None:
            os.environ.pop("LP_TEST_PERSONA", None)
        else:
            os.environ["LP_TEST_PERSONA"] = real[2]
    return undo


# Files the app writes for the user. A test that forgets to pin one must not overwrite the developer's own setup.
ISOLATED_VARS = ("STATE_FILE", "MODELS_DIR", "LP_RADAR_DIR", "LP_GUARD_LOG")
PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
NO_PROXY_VARS = ("no_proxy", "NO_PROXY")


def isolate_user_state():
    """Point the app's state file, models folder and radar folder at a fresh temp dir, and isolate localhost
    from host proxy variables. Returns an undo function. Used here and by conftest.py for pytest."""
    import shutil
    import tempfile
    tmp = Path(tempfile.mkdtemp(prefix="launchpad-tests-"))
    tracked = ISOLATED_VARS + PROXY_VARS + NO_PROXY_VARS
    before = {v: os.environ.get(v) for v in tracked}
    for var in PROXY_VARS:
        os.environ.pop(var, None)
    os.environ.update({"STATE_FILE": str(tmp / "state"), "MODELS_DIR": str(tmp / "models"),
                       "LP_RADAR_DIR": str(tmp / "radar"), "LP_GUARD_LOG": str(tmp / "guard.log"),
                       "no_proxy": "127.0.0.1,localhost", "NO_PROXY": "127.0.0.1,localhost"})

    def undo() -> None:
        for var, value in before.items():
            if value is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = value
        shutil.rmtree(tmp, ignore_errors=True)
    return undo


def main(argv: list | None = None) -> int:
    args = parse_args(argv)
    if args.cov:
        return run_with_coverage(child_args(args), args.min)
    undo_state = isolate_user_state()
    undo_persona = lambda: None  # noqa: E731
    if args.persona:
        print(f"pretending to be {PERSONAS[args.persona][0]} {PERSONAS[args.persona][1]}")
        undo_persona = apply_persona(args.persona)
    try:
        return run_selected(args)
    finally:
        undo_persona()
        undo_state()


def run_selected(args: argparse.Namespace) -> int:
    warnings.simplefilter("default")
    for category in (SyntaxWarning, FutureWarning):
        warnings.simplefilter("error", category)
    warnings.filterwarnings("error", message="invalid escape", category=DeprecationWarning)
    sys.path.insert(0, str(HERE))
    sys.path.insert(0, str(ROOT / "utils"))

    if args.list:
        names = [t.id() for t in flatten(collect(args.k, fast=args.fast))]
        print("\n".join(names))
        return 0 if names else 2
    worst, total = 0, 0
    for n in range(1, args.repeat + 1):
        if args.repeat > 1:
            print(f"\n=== run {n} of {args.repeat} ===")
        rc, count = run_once(args.k, args.failfast, args.quiet, fast=args.fast)
        total += count
        worst = max(worst, rc)
        if rc and args.failfast:
            break
    print(f"\n{'PASS' if worst == 0 else 'FAIL'}: {total} test runs ({args.repeat} x suite)")
    return worst


if __name__ == "__main__":
    sys.exit(main())
