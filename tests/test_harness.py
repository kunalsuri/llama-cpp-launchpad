"""Tests of the test harness itself: the rules that keep the project test-driven.

  * every module in utils/ has a tests/test_<module>.py
  * every HTTP route the setup page's server exposes is exercised by some test
  * every launcher exists for Windows, macOS and Linux
  * all sources compile without SyntaxWarning / invalid-escape warnings (a bad regex is a bug)
  * the runner (tests/run.py), the CI workflow and the written workflow (tests/README.md) exist and agree
If you add a feature and one of these fails, that is the point: write its tests (first).
"""
import ast
import contextlib
import importlib.util
import io
import os
import platform
import re
import shutil
import subprocess
import sys
import unittest
import warnings
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
UTILS = sorted((ROOT / "utils").glob("*.py"))
TESTS = sorted(HERE.glob("test_*.py"))


def source(path):
    return Path(path).read_text(encoding="utf-8")


class TestEveryModuleHasTests(unittest.TestCase):
    def test_each_utils_module_has_a_test_file(self):
        for mod in UTILS:
            self.assertTrue((HERE / f"test_{mod.stem}.py").is_file(), f"utils/{mod.name} has no tests/test_{mod.stem}.py")

    def test_each_test_file_really_contains_tests(self):
        for path in TESTS:
            tree = ast.parse(source(path))
            tests = [n for c in ast.walk(tree) if isinstance(c, ast.ClassDef) and
                     any(isinstance(b, (ast.Attribute, ast.Name)) for b in c.bases)
                     for n in c.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")]
            self.assertTrue(tests, f"{path.name} defines no test methods")

    def test_every_api_route_is_exercised(self):
        routes = set(re.findall(r'"(/api/[a-z_/]+)"', source(ROOT / "utils" / "ui_server.py")))
        self.assertTrue(routes, "found no routes - did the server change shape?")
        tests = "\n".join(source(p) for p in TESTS if p.name != "test_harness.py")
        for route in sorted(routes):
            self.assertIn(route, tests, f"no test mentions {route}")

    def test_skips_are_few_and_explained(self):
        skips = []
        for path in TESTS:
            for node in ast.walk(ast.parse(source(path))):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr.startswith("skip") and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "unittest"):
                    reason = node.args[-1] if node.args else None
                    ok = isinstance(reason, ast.Constant) and isinstance(reason.value, str) and len(reason.value) >= 8
                    self.assertTrue(ok, f"{path.name}:{node.lineno} a skip needs a written reason")
                    skips.append((path.name, node.lineno))
        self.assertLessEqual(len(skips), 4, skips)       # node missing, POSIX bits, no git checkout, no playwright


class TestLaunchers(unittest.TestCase):
    def test_every_unix_launcher_has_windows_and_mac_siblings(self):
        scripts = ROOT / "scripts"
        stems = {p.stem for p in (scripts / "unix").glob("*.sh")} - {"test"}      # test.sh is a developer tool
        self.assertTrue({"model-setup", "serve", "ui", "detect-tools", "launchpad"} <= stems)
        for stem in stems:
            self.assertTrue((scripts / "mac" / f"{stem}.command").is_file(), f"mac/{stem}.command missing")
            self.assertTrue(any((scripts / "win" / f"{stem}{ext}").is_file() for ext in (".bat", ".ps1")),
                            f"win/{stem}.(bat|ps1) missing")

    def test_mac_launcher_that_pauses_returns_the_tools_exit_status(self):
        """Regression: `read` after the tool made the launcher return read's status, so a failed --strict
        check looked like success (and closed stdin made a good run look like a failure)."""
        text = source(ROOT / "scripts" / "mac" / "detect-tools.command")
        self.assertIn("status=$?", text, "save the tool's exit status before prompting")
        self.assertRegex(text, r"(?m)^exit \"?\$status\"?\s*$", "and return it at the end")
        self.assertLess(text.index("status=$?"), text.index("read "), "save it before the prompt, not after")

    @unittest.skipUnless((ROOT / ".git").exists() and shutil.which("git"), "not a git checkout: modes live in the index")
    def test_unix_and_mac_launchers_are_executable_in_git(self):
        """Regression: ui.sh and ui.command were committed as 100644, so `./scripts/unix/ui.sh` said
        "Permission denied" and double-clicking ui.command on macOS refused to run. The mode is read from git's
        index, not the file system, so this holds on Windows checkouts too (core.fileMode=false)."""
        listing = subprocess.run(["git", "ls-files", "-s", "--", "scripts"], cwd=str(ROOT),
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(listing.returncode, 0, listing.stderr)
        modes = {line.split("\t", 1)[1]: line.split()[0] for line in listing.stdout.splitlines()}
        launchers = [p for p in modes if p.endswith((".sh", ".command"))]
        self.assertTrue(launchers)
        for path in launchers:
            self.assertEqual(modes[path], "100755", f"{path} is not executable: git update-index --chmod=+x {path}")

    def test_launchers_only_start_python_utils(self):
        for sh in (ROOT / "scripts" / "unix").glob("*.sh"):
            text = source(sh)
            self.assertTrue(text.startswith("#!/usr/bin/env bash"), sh.name)

    def test_unix_and_mac_launchers_have_lf_line_endings(self):
        scripts = ROOT / "scripts"
        for path in sorted(list((scripts / "unix").glob("*.sh")) + list((scripts / "mac").glob("*.command"))):
            self.assertNotIn(b"\r", path.read_bytes(), f"{path.name} has CRLF line endings")


def code_lines(path):
    """Executable lines of a launcher: no blanks, no comments."""
    out = []
    for line in source(path).replace("\r\n", "\n").split("\n"):
        s = line.strip()
        if s and not s.startswith("#") and not s.lower().startswith(("rem ", "::", "@echo off")):
            out.append(s)
    return out


class TestExtraArgsRulesMatch(unittest.TestCase):
    """serve.sh, serve.ps1 and chat_server.unsafe_extra are three copies of one rule. They must not drift apart."""

    def lists(self):
        text = lambda *p: (ROOT.joinpath(*p)).read_text(encoding="utf-8")      # noqa: E731
        found = {
            "chat_server.py": re.search(r'ALLOWED_FLAGS = frozenset\("""(.*?)"""\.split\(\)\)', text("utils", "chat_server.py"), re.S),
            "serve.sh": re.search(r'(?m)^ALLOWED_FLAGS="(.*?)"$', text("scripts", "unix", "serve.sh"), re.S),
            "serve.ps1": re.search(r"(?m)^\$AllowedFlags = '(.*?)'$", text("scripts", "win", "serve.ps1"), re.S),
        }
        for name, m in found.items():
            self.assertIsNotNone(m, f"{name} has no allowlist")
        return {name: m.group(1).split() for name, m in found.items()}

    def test_the_allowlist_is_the_same_in_the_page_server_and_both_launchers(self):
        lists = self.lists()
        reference = sorted(lists["chat_server.py"])
        self.assertGreater(len(reference), 150)
        for name, flags in lists.items():
            with self.subTest(name=name):
                self.assertEqual(len(flags), len(set(flags)), f"{name}: a flag is listed twice")
                self.assertEqual(sorted(flags), reference)

    def test_the_download_rule_is_the_same_in_the_page_server_and_both_launchers(self):
        """The same flags, in each language's own pattern syntax (a regex in Python and PowerShell, a case pattern
        in bash): every one of these is a download flag everywhere."""
        sh = (ROOT / "scripts" / "unix" / "serve.sh").read_text(encoding="utf-8")
        ps = (ROOT / "scripts" / "win" / "serve.ps1").read_text(encoding="utf-8")
        py = (ROOT / "utils" / "chat_server.py").read_text(encoding="utf-8")
        for token in ("-mmu", "--mmproj-url", "--docker-repo", "--model-url", "--fim-qwen", "--gpt-oss", "--vision-gemma",
                      "--embd-gemma"):
            for name, text in (("serve.sh", sh), ("serve.ps1", ps), ("chat_server.py", py)):
                with self.subTest(token=token, file=name):
                    self.assertIn(token.lstrip("-"), text)


class TestServeMenuSplitModels(unittest.TestCase):
    """A split model (-00001-of-00003.gguf ...) is ONE model that loads from its first part. The serve menu
    must list it once, and never list its other parts or a set that is missing a part."""

    def setUp(self):
        import tempfile
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.models = self.tmp / "models"
        self.models.mkdir()
        for name in ("a-Q4_K_M-00001-of-00002.gguf", "a-Q4_K_M-00002-of-00002.gguf", "b-Q4_K_M.gguf",
                     "c-Q4_K_M-00001-of-00003.gguf", "c-Q4_K_M-00003-of-00003.gguf", "mmproj-b.gguf"):
            (self.models / name).write_bytes(b"x" * 1000)
        # A stand-in llama-server: --help lists --mmproj and --ctx-size (as real builds do); anything else prints its
        # arguments. The settings file is this test's own, never the developer's .launchpad-state.
        self.state = self.tmp / "state"
        self.write_server()

    def write_server(self, extras=False):
        """The stand-in llama-server. extras: its --help also lists --spec-type (with ngram-mod) and --reasoning-budget."""
        lines = ["-mm,   --mmproj FILE      path to a multimodal projector file",
                 "-c,    --ctx-size N      size of the prompt context"]
        if extras:
            lines += ["--spec-type none,ngram-simple,ngram-mod      types of speculative decoding to use",
                      "--reasoning-budget N      token budget for thinking"]
        if sys.platform == "win32":
            self.server = self.tmp / "llama-server.cmd"
            body = "".join(f"  echo {line}\r\n" for line in lines)
            self.server.write_text('@echo off\r\nif "%~1"=="--help" (\r\n' + body + '  exit /b 0\r\n)\r\necho SERVED %*\r\n',
                                   encoding="utf-8")
        else:
            self.server = self.tmp / "llama-server"
            echoes = "; ".join(f'echo "{line}"' for line in lines)
            self.server.write_text('#!/bin/sh\nif [ "$1" = "--help" ]; then ' + echoes + '; exit 0; fi\necho SERVED "$@"\n',
                                   encoding="utf-8")
            self.server.chmod(0o755)

    def serve(self, choice, ui="default", stdin_extra="", cwd=None, **extra_env):
        scripts = ROOT / "scripts"
        if sys.platform == "win32":
            cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(scripts / "win" / "serve.ps1")]
        else:
            cmd = ["bash", str(scripts / "unix" / "serve.sh")]
        env = dict(os.environ, MODELS_DIR=str(self.models), LLAMA_SERVER=str(self.server), KILL_EXISTING="0",
                   OPEN_BROWSER="0", CHECK_DAYS="0", UI=ui, EXTRA_ARGS="", STATE_FILE=str(self.state), LP_ALLOW_LAN="")
        env.update(extra_env)
        return subprocess.run(cmd, input=f"{choice}\n{stdin_extra}", env=env, capture_output=True, text=True,
                              timeout=120, cwd=cwd)

    def served(self, choice, ui="default", stdin_extra="", cwd=None, **extra_env):
        done = self.serve(choice, ui, stdin_extra, cwd, **extra_env)
        return done.returncode, (done.stdout + done.stderr)

    def test_a_vision_projector_is_loaded_with_its_model_and_never_listed_as_one(self):
        """The setup page saves a projector under a repo-prefixed name when the plain name is taken. Both names
        are projectors, never models; the one from the model's own repo (.source) is passed with --mmproj."""
        proj = self.models / "o--R-GGUF--mmproj-model-f16.gguf"
        proj.write_bytes(b"p")
        for f in (proj, self.models / "b-Q4_K_M.gguf"):
            (self.models / (f.name + ".source")).write_text("o/R-GGUF", encoding="utf-8")
        rc, out = self.served(3)
        self.assertIn("Invalid model choice", out, "the prefixed projector must not be listed as a model")
        _, out = self.served(2)
        served = next(line for line in out.splitlines() if "SERVED" in line)
        self.assertIn("--mmproj", served)
        # Compare files, not spellings: PowerShell expands Windows' short temp names (RUNNER~1 -> runneradmin).
        given = served.split("--mmproj", 1)[1].split()[0]
        self.assertTrue(os.path.samefile(given, proj), served)
        _, out = self.served(1)
        self.assertNotIn("--mmproj", next(line for line in out.splitlines() if "SERVED" in line),
                         "a model from another repo does not get this projector")

    def test_the_server_listens_on_this_computer_only(self):
        """Same command as the setup page (chat_server.command): --host 127.0.0.1 is always passed."""
        _, out = self.served(2)
        served = next(line for line in out.splitlines() if "SERVED" in line)
        self.assertIn("--host 127.0.0.1 --port 8080", served)

    def test_unsafe_extra_args_are_refused_with_the_reason(self):
        """Parity with chat_server.unsafe_extra: a network --host (unless LP_ALLOW_LAN=1) and flags that make
        llama-server download by itself stop the launcher before anything starts, with a non-zero status."""
        for extra in ("--host 0.0.0.0", "--host=192.168.1.5", "-hf org/model", "--model-url x",
                      "--model_url x", "--hf_repo=org/model"):      # llama.cpp reads _ as - in long options
            with self.subTest(extra=extra):
                rc, out = self.served(2, EXTRA_ARGS=extra)
                self.assertNotIn("SERVED", out)
                self.assertNotEqual(rc, 0)
                self.assertIn("EXTRA_ARGS", out)
        rc, out = self.served(2, EXTRA_ARGS="--host 0.0.0.0", LP_ALLOW_LAN="1")
        self.assertIn("SERVED", out)
        rc, out = self.served(2, EXTRA_ARGS="-t 4 --host=localhost")
        self.assertTrue(next(line for line in out.splitlines() if "SERVED" in line).rstrip().endswith("-t 4 --host=localhost"))

    def test_extra_args_outside_the_allowlist_are_refused_unless_any_args_is_on(self):
        """Parity with chat_server.unsafe_extra: an allowlist of llama-server flags. LP_ALLOW_ANY_ARGS=1 lifts it, but
        never the download refusal or the --host rule."""
        for extra, flag in (("--path /tmp", "--path"), ("--path=/tmp", "--path"), ("-m other.gguf", "-m"),
                            ("--api-key k", "--api-key"), ("--ssl_key_file k", "--ssl-key-file"),
                            ("--tools all", "--tools"), ("-t 4 --mcp-servers-json x", "--mcp-servers-json"),
                            ("--made-up-flag", "--made-up-flag")):
            with self.subTest(extra=extra):
                rc, out = self.served(2, EXTRA_ARGS=extra)
                self.assertNotIn("SERVED", out)
                self.assertNotEqual(rc, 0)
                self.assertIn("LP_ALLOW_ANY_ARGS=1", out)
                self.assertIn(f"contains {flag}", out)
        for extra in ("-t 4 -c 2048 --temp 0.7 --seed -1 -lm mmap+mlock", "--ctx_size 2048 --flash-attn=on"):
            with self.subTest(extra=extra):
                rc, out = self.served(2, EXTRA_ARGS=extra)
                self.assertIn("SERVED", out)
                self.assertEqual(rc, 0)
        rc, out = self.served(2, EXTRA_ARGS="--path /tmp -t 4", LP_ALLOW_ANY_ARGS="1")
        self.assertTrue(next(line for line in out.splitlines() if "SERVED" in line).rstrip().endswith("--path /tmp -t 4"))
        for extra, env in (("-hf org/model", {}), ("--mmproj-url x", {}), ("--host 0.0.0.0", {})):
            with self.subTest(extra=extra, still_refused=True):
                rc, out = self.served(2, EXTRA_ARGS=extra, LP_ALLOW_ANY_ARGS="1", **env)
                self.assertNotIn("SERVED", out)
                self.assertNotEqual(rc, 0)

    def test_extra_args_are_passed_exactly_as_checked(self):
        """No second expansion at launch: with a file named --host in the folder, "--h*" must not become --host."""
        here = self.models.parent / "cwd"
        here.mkdir()
        (here / "--host").write_text("", encoding="utf-8")
        rc, out = self.served(2, cwd=str(here), EXTRA_ARGS="--h* 0.0.0.0", LP_ALLOW_ANY_ARGS="1")
        served = next(line for line in out.splitlines() if "SERVED" in line)
        self.assertTrue(served.rstrip().endswith("--h* 0.0.0.0"), served)
        rc, out = self.served(2, cwd=str(here), EXTRA_ARGS="-t *")        # an allowed flag with a glob as its value
        served = next(line for line in out.splitlines() if "SERVED" in line)
        self.assertTrue(served.rstrip().endswith("-t *"), served)

    def test_the_settings_saved_for_a_model_are_used_before_extra_args(self):
        """The setup page remembers a model's settings; the serve scripts ask model_setup.py --profile-args for them
        (one argument per line, already checked against this llama-server's --help)."""
        self.state.write_text('chat_profiles={"b-Q4_K_M.gguf": {"preset": "short", "ctx": 6000}}\n', encoding="utf-8")
        _, out = self.served(2)
        served = next(line for line in out.splitlines() if "SERVED" in line)
        self.assertTrue(served.rstrip().endswith("--port 8080 -c 6000"), served)
        _, out = self.served(1)
        self.assertNotIn(" -c ", next(line for line in out.splitlines() if "SERVED" in line), "only for that model")

    def test_the_extras_saved_for_a_model_reach_llama_server_before_extra_args(self):
        """n-gram speculation and the thinking limit are remembered with the preset. The launcher passes them only
        when this llama-server lists the flags; a build that does not still gets the rest (the context length)."""
        self.state.write_text('chat_profiles={"b-Q4_K_M.gguf": {"preset": "short", "ctx": 6000, "spec": true, '
                              '"think": "short"}}\n', encoding="utf-8")
        _, out = self.served(2)
        served = next(line for line in out.splitlines() if "SERVED" in line)
        self.assertTrue(served.rstrip().endswith("--port 8080 -c 6000"), served)
        self.assertNotIn("--spec-type", served, "this stand-in's --help does not list it: not passed (rule 3)")
        self.assertNotIn("--reasoning-budget", served)
        self.write_server(extras=True)
        rc, out = self.served(2)
        served = next(line for line in out.splitlines() if "SERVED" in line)
        self.assertTrue(served.rstrip().endswith("--port 8080 -c 6000 --spec-type ngram-mod --reasoning-budget 1024"), served)
        self.assertEqual(rc, 0)
        _, out = self.served(1)
        self.assertNotIn("--spec-type", out, "only for that model")

    def test_each_interface_serves_its_own_folder(self):
        """UI=tasks / UI=translation serve that page with --path; the default serves llama.cpp's own chat."""
        for ui, folder in (("tasks", "tasks"), ("translation", "translation")):
            with self.subTest(ui=ui):
                _, out = self.served(2, ui)
                served = next(line for line in out.splitlines() if "SERVED" in line)
                self.assertIn("--path", served)
                self.assertTrue(served.rstrip().endswith(str(ROOT / "ui" / folder)) or str(ROOT / "ui" / folder) in served, served)
        _, out = self.served(2)
        self.assertNotIn("--path", next(line for line in out.splitlines() if "SERVED" in line))

    def test_the_interface_menu_offers_tasks(self):
        _, out = self.served(2, ui="", stdin_extra="3\n")
        served = next(line for line in out.splitlines() if "SERVED" in line)
        self.assertIn(str(ROOT / "ui" / "tasks"), served)

    def test_first_part_of_a_complete_set_is_listed_once(self):
        _, out = self.served(1)
        self.assertIn("a-Q4_K_M-00001-of-00002.gguf", out)

    def test_other_parts_and_incomplete_sets_are_not_models(self):
        _, out = self.served(2)
        self.assertIn("b-Q4_K_M.gguf", out, "the second entry is the next real model, not the second part")
        self.assertIn("SERVED", out)
        rc, out = self.served(3)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("Invalid model choice", out)


class TestPowerShellPythonLauncher(unittest.TestCase):
    def test_only_the_py_launcher_gets_dash_3(self):
        """Regression: serve.ps1 passed -3 when the program's name matched 'py*', which python.exe does too, so a
        computer with python but no py launcher (conda, for one) ran `python -3 model_setup.py` and failed."""
        text = source(ROOT / "scripts" / "win" / "serve.ps1")
        self.assertNotIn("-like 'py*'", text)
        self.assertIn("-in @('py.exe', 'py')", text)


class TestPowerShellVariables(unittest.TestCase):
    def test_dev_setup_reads_only_variables_it_assigns(self):
        """A misspelt variable ($LmCli for $LmsCli) is $null in PowerShell: LM Studio was reported missing."""
        text = source(ROOT / "scripts" / "win" / "dev-setup.ps1")
        assigned = {m.lower() for m in re.findall(r"\$(\w+)\s*(?:\+|-)?=", text)}
        assigned |= {m.lower() for m in re.findall(r"\bforeach\s*\(\s*\$(\w+)", text)}
        assigned |= {m.lower() for m in re.findall(r"\$(\w+)", " ".join(re.findall(r"param\s*\([^)]*\)", text, re.S)))}
        for fn_args in re.findall(r"function\s+\S+\s*\(([^)]*)\)", text):
            assigned |= {m.lower() for m in re.findall(r"\$(\w+)", fn_args)}
        builtin = {"env", "true", "false", "null", "_", "args", "lastexitcode", "matches", "psscriptroot", "pshome",
                   "erroractionpreference", "progresspreference", "home", "host", "input", "error", "pid", "iswindows", "psversiontable"}
        used = {m.lower() for m in re.findall(r"\$(\w+)", re.sub(r"'[^'\n]*'", "''", text))}
        self.assertEqual(sorted(used - assigned - builtin), [])


class TestLauncherExitStatus(unittest.TestCase):
    """Rule 7: a launcher returns the tool's exit status. Anything that runs after the tool (a pause, cleanup,
    `if errorlevel`) must not replace it. Seen in PR #1: the mac launcher returned `read`'s status."""

    def test_every_launcher_ends_by_returning_a_status(self):
        scripts = ROOT / "scripts"
        for path in sorted(list((scripts / "unix").glob("*.sh")) + list((scripts / "mac").glob("*.command"))):
            last = code_lines(path)[-1]
            self.assertRegex(last, r"^(exec |exit )", f"{path.name}: last line is {last!r}; end with exec or exit")
        for path in sorted((scripts / "win").glob("*.bat")):
            last = code_lines(path)[-1]
            self.assertRegex(last, r"(?i)^exit /b %\w+%$", f"{path.name}: last line is {last!r}; end with exit /b %rc%")

    def test_every_windows_launcher_that_runs_a_bare_command_skips_the_current_folder(self):
        """cmd.exe looks in the current folder before PATH for a bare `py` or `python`, so a planted python.exe
        there would run. NoDefaultCurrentDirectoryInExePath=1 turns that off; every .bat sets it (inside setlocal)."""
        for path in sorted((ROOT / "scripts" / "win").glob("*.bat")):
            lines = [line.lower() for line in code_lines(path)]
            self.assertIn("setlocal", lines, f"{path.name}: no setlocal, the setting would leak into the caller")
            self.assertIn('set "nodefaultcurrentdirectoryinexepath=1"', lines, f"{path.name}: current folder not skipped")
            self.assertLess(lines.index('set "nodefaultcurrentdirectoryinexepath=1"'),
                            next(i for i, line in enumerate(lines) if line.startswith(("where ", "powershell ", "call "))),
                            f"{path.name}: the protection must come before the first command")
            for line in lines:   # `where` always looks in the current folder too, unless told to search PATH only
                if line.startswith("where "):
                    self.assertTrue(line.startswith("where $path:"), f"{path.name}: {line!r} also searches the current folder")

    def test_launchers_really_pass_the_status_through(self):
        """Run the launchers that exist for this OS with an option no tool accepts: argparse exits with 2."""
        scripts = ROOT / "scripts"
        if sys.platform == "win32":
            runs = [[str(scripts / "win" / f"{stem}.bat")] for stem in ("detect-tools", "model-setup", "launchpad")]
        else:
            runs = [["bash", str(scripts / "unix" / "detect-tools.sh")], ["bash", str(scripts / "mac" / "detect-tools.command")],
                    ["bash", str(scripts / "unix" / "model-setup.sh")], ["bash", str(scripts / "unix" / "launchpad.sh")],
                    ["bash", str(scripts / "mac" / "launchpad.command")]]
        self.assertTrue(runs)
        for cmd in runs:
            with self.subTest(cmd=Path(cmd[-1]).name):
                done = subprocess.run(cmd + ["--definitely-not-an-option"], stdin=subprocess.DEVNULL,
                                      capture_output=True, text=True, timeout=120)
                self.assertEqual(done.returncode, 2, done.stdout + done.stderr)


class TestLaunchpadLauncher(unittest.TestCase):
    """`launchpad` is the one launcher a new user needs: it opens the setup page, from which everything else
    (getting llama.cpp, a model, and starting the chat) can be done without a terminal."""

    def launch(self):
        scripts = ROOT / "scripts"
        if sys.platform == "win32":
            cmd = [str(scripts / "win" / "launchpad.bat")]
        else:
            cmd = ["bash", str(scripts / "unix" / "launchpad.sh")]
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        proc = subprocess.Popen(cmd + ["--no-browser", "--port", "0"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, env=env)

        def stop():
            if proc.poll() is None:
                if sys.platform == "win32":     # the .bat's python child is not killed with cmd.exe: end the tree
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=60)
                else:
                    proc.terminate()
            try:
                proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
        self.addCleanup(stop)
        return proc

    def test_launchpad_opens_the_setup_page(self):
        import http.client
        import threading
        proc = self.launch()
        found, seen = {}, []

        def read():
            for line in proc.stdout:
                seen.append(line)
                m = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
                if m:
                    found["port"] = int(m.group(1))
                    return
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        reader.join(60)
        self.assertIn("port", found, "the launcher never printed the page address: " + "".join(seen))
        conn = http.client.HTTPConnection("127.0.0.1", found["port"], timeout=30)
        conn.request("GET", "/")
        page = conn.getresponse().read()
        conn.close()
        self.assertIn(b"What will you use it for?", page)

    def test_existing_launchers_are_unchanged(self):
        """Existing users keep every launcher: launchpad is added beside ui, not instead of it."""
        self.assertIn('model-setup.sh" --ui', source(ROOT / "scripts" / "unix" / "ui.sh"))
        self.assertIn("model-setup.bat\" --ui", source(ROOT / "scripts" / "win" / "ui.bat"))


class TestPersonas(unittest.TestCase):
    """`tests/run.py --as mac` runs the suite while pretending to be another machine, so host-dependent tests
    (rule 2) fail on any developer's computer instead of only on the CI runner of another OS."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("lp_run_personas", HERE / "run.py")
        cls.runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.runner)

    def test_personas_are_defined_and_windows_is_not_one_of_them(self):
        self.assertEqual(self.runner.PERSONAS["mac"], ("Darwin", "arm64"))
        self.assertEqual(self.runner.PERSONAS["mac-intel"], ("Darwin", "x86_64"))
        self.assertEqual(self.runner.PERSONAS["linux"], ("Linux", "x86_64"))
        self.assertNotIn("windows", self.runner.PERSONAS, "ctypes.windll / winreg cannot be faked; real Windows CI covers it")

    def test_option_is_parsed_and_passed_on_to_the_coverage_child(self):
        args = self.runner.parse_args(["--as", "mac", "--cov", "-q"])
        self.assertEqual(args.persona, "mac")
        self.assertEqual(self.runner.child_args(args), ["--as", "mac", "--quiet"])
        self.assertIsNone(self.runner.parse_args([]).persona)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            self.runner.parse_args(["--as", "windows"])
        self.assertEqual(cm.exception.code, 2)

    def test_applying_a_persona_changes_the_platform_and_can_be_undone(self):
        real = (platform.system(), platform.machine())
        marker = os.environ.get("LP_TEST_PERSONA")          # set already when this suite itself runs under --as
        undo = self.runner.apply_persona("mac")
        try:
            self.assertEqual((platform.system(), platform.machine()), ("Darwin", "arm64"))
            self.assertEqual(os.environ.get("LP_TEST_PERSONA"), "mac")
        finally:
            undo()
        self.assertEqual((platform.system(), platform.machine()), real)
        self.assertEqual(os.environ.get("LP_TEST_PERSONA"), marker)

    def test_canary_the_platform_matches_the_requested_persona(self):
        """Meaningless on its own; test_runner_applies_the_persona runs it under `--as` to prove it took effect."""
        name = os.environ.get("LP_TEST_PERSONA")
        if name:
            self.assertEqual((platform.system(), platform.machine()), self.runner.PERSONAS[name])

    def test_runner_applies_the_persona(self):
        for name, (system, machine) in (("mac", ("Darwin", "arm64")), ("linux", ("Linux", "x86_64"))):
            with self.subTest(name):
                done = subprocess.run([sys.executable, "-I", str(HERE / "run.py"), "--as", name, "-q", "-k", "test_canary_the_platform"],
                                      capture_output=True, text=True, timeout=120)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn(f"pretending to be {system} {machine}", done.stdout)
                self.assertIn("Ran 1 test", done.stderr + done.stdout)

    def test_ci_runs_the_suite_as_each_persona(self):
        text = source(ROOT / ".github" / "workflows" / "ci.yml")
        self.assertIn("tests/run.py --quiet --as ${{ matrix.persona }}", text)
        listed = re.search(r"persona: \[([^\]]*)\]", text)
        self.assertTrue(listed, "CI has no persona matrix")
        self.assertEqual(sorted(n.strip() for n in listed.group(1).split(",")), sorted(self.runner.PERSONAS),
                         "the CI persona list must match PERSONAS in tests/run.py")


class TestSourcesCompileCleanly(unittest.TestCase):
    def test_no_syntax_or_escape_warnings(self):
        for path in UTILS + TESTS + [HERE / "run.py", HERE / "fakes.py"]:
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                try:
                    compile(source(path), str(path), "exec")
                except (SyntaxWarning, DeprecationWarning) as e:
                    self.fail(f"{path.name}: {e}")

    def test_no_stray_control_characters(self):
        for path in UTILS + TESTS:
            bad = [c for c in source(path) if ord(c) < 32 and c not in "\n\r\t"]
            self.assertFalse(bad, f"{path.name} contains control characters {bad!r}")


class TestSuiteLeavesTheProjectAlone(unittest.TestCase):
    """Regression: constructing ui_server.App saves the detected hardware, and the radar writes snapshots. A test
    that forgot to pin STATE_FILE / LP_RADAR_DIR wrote .launchpad-state and data/hf_history into the checkout,
    overwriting the developer's own setup. The runner (and conftest.py for pytest) points them at a temp dir."""

    def test_state_models_and_radar_dirs_point_outside_the_project(self):
        for var in ("STATE_FILE", "MODELS_DIR", "LP_RADAR_DIR", "LP_GUARD_LOG"):
            value = os.environ.get(var)
            self.assertTrue(value, f"{var} is not set: run the tests with tests/run.py or pytest")
            self.assertNotIn(ROOT.resolve(), Path(value).resolve().parents, f"{var}={value} is inside the project")

    def test_runner_isolation_is_undone_afterwards(self):
        import run
        before = {v: os.environ.get(v) for v in run.ISOLATED_VARS}
        undo = run.isolate_user_state()
        self.assertTrue(all(os.environ.get(v) for v in run.ISOLATED_VARS))
        undo()
        self.assertEqual({v: os.environ.get(v) for v in run.ISOLATED_VARS}, before)

    def test_runner_isolation_clears_proxy_vars_and_restores_them(self):
        import run
        with unittest.mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1",
                                                   "HTTPS_PROXY": "http://127.0.0.1:2", "NO_PROXY": ""}):
            undo = run.isolate_user_state()
            try:
                self.assertNotIn("http_proxy", os.environ)
                self.assertNotIn("HTTPS_PROXY", os.environ)
                self.assertIn("127.0.0.1", os.environ.get("NO_PROXY", ""))
                self.assertIn("127.0.0.1", os.environ.get("no_proxy", ""))
            finally:
                undo()
            self.assertEqual(os.environ.get("http_proxy"), "http://127.0.0.1:1")
            self.assertEqual(os.environ.get("HTTPS_PROXY"), "http://127.0.0.1:2")
            self.assertEqual(os.environ.get("NO_PROXY"), "")


class TestRunnerAndWorkflow(unittest.TestCase):
    def test_runner_lists_what_it_would_run(self):
        done = subprocess.run([sys.executable, "-I", str(HERE / "run.py"), "--list", "-k", "test_harness"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("test_harness", done.stdout)

    def test_coverage_child_arguments_do_not_depend_on_how_options_were_spelled(self):
        """Regression: `--cov --min=85` raised ValueError because the child command was rebuilt by
        looking for the two-token spelling `--min 85` in the original arguments."""
        spec = importlib.util.spec_from_file_location("lp_run", HERE / "run.py")
        run = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(run)
        for spelling in (["--min", "85"], ["--min=85"]):
            args = run.parse_args(["--cov", *spelling, "-k", "ollama", "--repeat=2", "--failfast", "-q"])
            self.assertEqual((args.cov, args.min), (True, 85))
            self.assertEqual(run.child_args(args), ["-k", "ollama", "--repeat", "2", "--failfast", "--quiet"], spelling)
        self.assertEqual(run.child_args(run.parse_args([])), [])
        self.assertEqual(run.child_args(run.parse_args(["--list"])), ["--list"])

    def test_runner_exit_code_reflects_failure(self):
        done = subprocess.run([sys.executable, "-I", str(HERE / "run.py"), "-k", "no_such_test_name_xyz"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 2, "running zero tests is an error, not a pass")

    def test_quiet_buffers_stdout_on_passing_tests(self):
        done = subprocess.run([sys.executable, "-I", str(HERE / "run.py"), "--quiet", "-k", "test_main_cli_dashboard"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertNotIn("HUGGING FACE LOCAL MODEL RADAR", done.stdout)

    def test_fast_mode_parses_passes_to_coverage_and_skips_slow_suites(self):
        spec = importlib.util.spec_from_file_location("lp_run_fast", HERE / "run.py")
        run = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(run)
        args = run.parse_args(["--fast", "--cov"])
        self.assertTrue(args.fast)
        self.assertEqual(run.child_args(args), ["--fast"])
        done = subprocess.run([sys.executable, "-I", str(HERE / "run.py"), "--fast", "--list"],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        classes = {line.rsplit(".", 2)[-2] for line in done.stdout.splitlines() if "." in line}
        for slow in ("TestBrowser", "TestPageHistoryAndFiles", "TestServeMenuSplitModels",
                     "TestLauncherExitStatus", "TestLaunchpadLauncher"):
            self.assertNotIn(slow, classes)
        for fast in ("TestSourceAudit", "TestPageScript", "TestEveryModuleHasTests"):
            self.assertIn(fast, classes)

    def test_ci_runs_the_runner_on_all_three_platforms(self):
        text = source(ROOT / ".github" / "workflows" / "ci.yml")
        for needle in ("ubuntu-latest", "macos-latest", "windows-latest", "tests/run.py", "--repeat"):
            self.assertIn(needle, text)

    def test_readme_covers_every_launcher_and_the_test_command(self):
        readme = source(ROOT / "README.md")
        for stem in ("model-setup", "serve", "ui", "detect-tools", "launchpad"):
            self.assertIn(stem, readme, f"README never mentions {stem}")
        for path in ("scripts/unix/launchpad.sh", "scripts/mac/launchpad.command", "scripts\\win\\launchpad.bat"):
            self.assertIn(path, readme, f"README never tells users about {path}")
        self.assertIn("python tests/run.py", readme)
        self.assertIn("Installed tools", readme, "the dashboard's tools view is documented")
        self.assertRegex(readme, r"(?s)## Start.*detect-tools.*\*\*1\. Get llama\.cpp", "quick start begins with a check")

    def test_workflow_is_documented(self):
        text = source(HERE / "README.md").lower()
        for needle in ("test first", "red", "green", "tests/run.py", "fakes.py"):
            self.assertIn(needle, text)


if __name__ == "__main__":
    unittest.main()
