"""Tests for utils/chat_server.py: "Start chatting" on the setup page runs llama-server for the chosen model.

The llama-server here is tests/fake_llama_server.py, a real process on a real localhost port, so starting, the
starting -> running switch, failures with their log, and stopping are exercised for real on Windows, macOS and Linux.
Which OS the commands are built for is pinned (rule 2), never taken from the machine running the tests.
"""
import http.client
import os
import re
import subprocess
import sys
import threading
import time
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "utils"))
import chat_server  # noqa: E402

FAKE = str(HERE / "fake_llama_server.py")
SERVER = [sys.executable, FAKE]


class QuickServer(ThreadingHTTPServer):
    """A test web server that binds without HTTPServer's host-name lookup (getfqdn), which is slow on macOS."""

    def server_bind(self):
        super(HTTPServer, self).server_bind()           # socketserver.TCPServer.server_bind: bind only
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


def free_port():
    s = QuickServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    port = s.server_address[1]
    s.server_close()
    return port


class Occupied:
    """Something else listening on a port: a plain web server, or one that looks like llama-server."""

    def __init__(self, test, llama=False):
        class H(BaseHTTPRequestHandler):
            server_version = "OtherApp/1.0"

            def log_message(self, *_a):
                pass

            def do_GET(self):
                body = b'{"model_path": "/somewhere/else.gguf"}' if llama and self.path == "/props" else b"hello"
                self.send_response(200 if llama or self.path == "/" else 404)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        self.server = QuickServer(("127.0.0.1", 0), H)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        test.addCleanup(self.server.server_close)
        test.addCleanup(self.server.shutdown)


class Base(unittest.TestCase):
    system = "Linux"

    def setUp(self):
        self.env = {"PORT": str(free_port()), "EXTRA_ARGS": ""}
        self.model = Path("/models/My Model-Q4_K_M.gguf")
        self.ran = []
        self.cs = self.make()
        self.addCleanup(self.cs.stop)

    def make(self, server=SERVER, run_output=None):
        def run(args, timeout=20):
            self.ran.append(list(args))
            return (run_output or {}).get(Path(args[0]).name, "")
        return chat_server.ChatServer(find_server=lambda: list(server), environ=self.env, system=self.system,
                                      which=lambda name: "", run=run, help=lambda argv: HELP)

    def wait(self, *states, timeout=30):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            s = self.cs.status()
            if s["state"] in states:
                return s
            time.sleep(0.05)
        self.fail(f"never reached {states}: {self.cs.status()}")


class TestCommand(Base):
    def test_same_arguments_as_the_serve_scripts_with_port_and_extra_args_from_the_environment(self):
        """serve.sh and serve.ps1 run: llama-server -m MODEL --host 127.0.0.1 --port PORT, then EXTRA_ARGS split on
        whitespace."""
        self.env.update(PORT="9123", EXTRA_ARGS="  -t 8   -c 8192 ")
        argv, port = self.cs.command(self.model)
        self.assertEqual(argv, SERVER + ["-m", str(self.model), "--host", "127.0.0.1", "--port", "9123",
                                         "-t", "8", "-c", "8192"])
        self.assertEqual(port, 9123)

    def test_the_host_is_always_this_computer_only(self):
        """llama-server's default host is not ours to rely on: it is always passed, so another build or a changed
        default cannot open the model to the network."""
        argv, _ = self.cs.command(None)
        self.assertEqual(argv[argv.index("--host") + 1], "127.0.0.1")


class TestUnsafeExtraArgs(Base):
    """EXTRA_ARGS come last, so they win. Flags that open llama-server to the network, or make it download a model
    by itself (no SHA-256 check, no record), are refused with the reason, never dropped silently."""

    def test_safe_extra_args_are_accepted(self):
        for extra in ("", "-t 8 -c 8192", "--host 127.0.0.1", "--host=localhost", "--host ::1", "-ngl 99 --flash-attn on",
                      "--temp -1 --seed -1"):
            with self.subTest(extra=extra):
                self.assertEqual(chat_server.unsafe_extra(extra.split(), {}), "")

    def test_a_network_host_is_refused_unless_allowed(self):
        for extra in ("--host 0.0.0.0", "--host=0.0.0.0", "--host 192.168.1.20", "--host ::", "--host"):
            with self.subTest(extra=extra):
                why = chat_server.unsafe_extra(extra.split(), {})
                self.assertIn("LP_ALLOW_LAN=1", why)
                self.assertIn("other computers", why)
        self.assertEqual(chat_server.unsafe_extra(["--host", "0.0.0.0"], {"LP_ALLOW_LAN": "1"}), "")

    def test_flags_that_download_by_themselves_are_refused(self):
        for flag in ("-hf", "-hfr", "--hf-repo", "--hf-repo=x/y", "-hff", "--hf-file", "-hfd", "--hf-token",
                     "-mu", "--model-url", "-dr", "--docker-repo"):
            with self.subTest(flag=flag):
                why = chat_server.unsafe_extra([flag, "x"], {"LP_ALLOW_LAN": "1"})
                self.assertIn(flag.split("=")[0], why)
                self.assertIn("download", why)

    def test_long_flags_spelled_with_underscores_are_refused_too(self):
        """llama.cpp reads _ as - in long option names, so --model_url is --model-url."""
        for flag in ("--model_url", "--hf_repo", "--hf_repo=x/y", "--docker_repo", "--hf_file"):
            with self.subTest(flag=flag):
                self.assertIn("download", chat_server.unsafe_extra([flag, "x"], {}))

    def test_preview_and_start_refuse_unsafe_extra_args(self):
        self.env["EXTRA_ARGS"] = "--host 0.0.0.0"
        p = self.cs.preview(self.model, check_port=False)
        self.assertIn("LP_ALLOW_LAN=1", p["refused"])
        code, body = self.cs.start(self.model, "My Model")
        self.assertEqual(code, 409)
        self.assertIn("LP_ALLOW_LAN=1", body["error"])
        self.assertEqual(self.cs.status()["state"], "idle", "nothing was started")

    def test_defaults_to_port_8080_like_the_serve_scripts(self):
        self.env.clear()
        self.assertEqual(self.cs.command(self.model)[1], 8080)
        self.env["PORT"] = "not-a-port"
        self.assertEqual(self.cs.command(self.model)[1], 8080)

    def test_a_port_chosen_on_the_page_replaces_port(self):
        self.env["PORT"] = "9123"
        argv, port = self.cs.command(self.model, 9200)
        self.assertEqual((port, argv[argv.index("--port") + 1]), (9200, "9200"))

    def test_shown_command_is_quoted_for_this_os(self):
        """Quoting follows the pinned OS. The model path is a plain string: a host Path would turn /models into
        \\models on a Windows runner (rule 2; failed on windows-latest)."""
        model = "/models/My Model-Q4_K_M.gguf"
        for system, expect in (("Linux", f"'{model}'"), ("Darwin", f"'{model}'"), ("Windows", f'"{model}"')):
            with self.subTest(system=system):
                cs = chat_server.ChatServer(find_server=lambda: ["llama-server"], environ={"PORT": "8080"}, system=system,
                                            which=lambda n: "", run=lambda a, timeout=20: "")
                shown = cs.preview(model, check_port=False)["cmd"]
                self.assertTrue(shown.startswith("llama-server -m "), shown)
                self.assertIn(expect, shown)
                self.assertTrue(shown.endswith("--host 127.0.0.1 --port 8080"), shown)

    def test_no_llama_server_means_no_command(self):
        """Rule 3: never show a command whose program was not found."""
        cs = self.make(server=[])
        p = cs.preview(self.model)
        self.assertNotIn("cmd", p)
        self.assertIn("llama-server was not found", p["missing"])
        code, body = cs.start(self.model, "My Model")
        self.assertEqual(code, 409)
        self.assertIn("llama-server was not found", body["error"])
        self.assertEqual(cs.status()["state"], "idle")


HELP = (HERE / "fixtures" / "llama_server_help.txt").read_text(encoding="utf-8")
OLD_HELP = "-m,    --model FNAME       model path\n--port PORT                 port to listen\n"
# The real --help of the official b12810 build. Note: the older fixture above also lists --spec-type and
# --reasoning-budget, so "this build lacks them" needs help text made on purpose (the helpers below).
B12810 = (HERE / "fixtures" / "llama_server_help_b12810.txt").read_text(encoding="utf-8")


def without_ngram_mod(text: str) -> str:
    """--spec-type is listed, but ngram-mod is not one of its values. Only the value list is edited: the
    --spec-ngram-mod-n-* flags and the removed --draft lines also say "ngram-mod", so a substring check on the whole
    help text would give the wrong answer."""
    out = re.sub(r"(?m)^(--spec-type \S*?),ngram-mod\b", r"\1", text)
    assert out != text
    return out


def without_flag(text: str, flag: str) -> str:
    """The help text with the lines of one flag (its line and its indented description) removed."""
    out, skipping = [], False
    for line in text.splitlines():
        if line.startswith("-"):
            skipping = re.match(rf"(-\w+,\s+)?{re.escape(flag)}\b", line) is not None
        if not skipping:
            out.append(line)
    assert len(out) < len(text.splitlines())
    return "\n".join(out) + "\n"


class TestSettings(Base):
    """Presets for the page: a plain-language choice that maps to real llama-server flags, offered only when this
    llama-server lists those flags in its --help (rule 3: installed is not the same as can run)."""

    def test_flags_are_read_from_the_flag_column_of_help(self):
        flags = chat_server.server_flags(HELP)
        for f in ("--ctx-size", "--cache-type-k", "--n-gpu-layers", "--fit", "--mmproj", "--models-preset", "--port"):
            self.assertIn(f, flags)
        self.assertNotIn("--option", flags, "words in the description column are not flags")
        self.assertEqual(chat_server.server_flags(OLD_HELP), {"--model", "--port"})

    def test_a_wrapped_description_line_that_starts_with_a_flag_is_not_a_flag(self):
        """b12810 wraps descriptions onto indented lines, and some start with another flag's name
        ("                --spec-ngram-*-size-n or ..."). Those are description, not this build's flags."""
        flags = chat_server.server_flags(B12810)
        self.assertNotIn("--spec-ngram-", flags)
        self.assertIn("--spec-ngram-mod-n-min", flags, "the real flag of that name is still read")
        only_described = "--port PORT                 port\n                            --made-up-flag too\n"
        self.assertEqual(chat_server.server_flags(only_described), {"--port"})

    def test_each_preset_maps_to_flags(self):
        flags = chat_server.server_flags(HELP)
        args = lambda p, **kw: chat_server.settings_args(p, flags, **kw)  # noqa: E731
        self.assertEqual(args("short"), (["-c", "4096"], ""))
        self.assertEqual(args("long"), (["-c", "32768", "-ctk", "q8_0"], ""))
        self.assertEqual(args("fast", gpu=True), (["-c", "2048", "-ngl", "99"], ""))
        self.assertEqual(args("auto"), ([], ""))

    def test_context_never_exceeds_what_the_model_was_trained_on(self):
        flags = chat_server.server_flags(HELP)
        self.assertEqual(chat_server.settings_args("long", flags, train_ctx=8192)[0][:2], ["-c", "8192"])
        self.assertEqual(chat_server.settings_args("short", flags, train_ctx=8192)[0], ["-c", "4096"])

    def test_a_context_typed_by_the_user_replaces_the_presets(self):
        flags = chat_server.server_flags(HELP)
        self.assertEqual(chat_server.settings_args("long", flags, ctx=12000)[0], ["-c", "12000", "-ctk", "q8_0"])
        for bad in (100, 10 ** 8, "4096", True):
            with self.subTest(ctx=bad):
                _, why = chat_server.settings_args("short", flags, ctx=bad)
                self.assertIn("context length must be a whole number", why)

    def test_a_preset_that_cannot_run_here_says_what_is_missing(self):
        flags = chat_server.server_flags(OLD_HELP)
        args, why = chat_server.settings_args("short", flags)
        self.assertEqual(args, [])
        self.assertIn("--ctx-size", why)
        _, why = chat_server.settings_args("fast", chat_server.server_flags(HELP), gpu=False)
        self.assertIn("graphics card", why)
        _, why = chat_server.settings_args("nonsense", chat_server.server_flags(HELP))
        self.assertIn("Unknown setting", why)

    def test_cache_type_values_are_read_even_when_the_list_wraps(self):
        """b12810 prints 'allowed values: ...' under -ctk on indented lines wrapped at 70 columns, so q5_1 sits
        alone on the next line, followed by '(default: f16)' and '(env: ...)'."""
        flags = chat_server.flag_values(chat_server.server_flags(B12810), "--cache-type-k")
        self.assertEqual(flags, {"f32", "f16", "bf16", "f8_e4m3", "q8_0", "q4_0", "q4_1", "iq4_nl", "q5_0", "q5_1"})
        self.assertIn("--cache-type-k", chat_server.server_flags(B12810))
        self.assertEqual(chat_server.flag_values(chat_server.server_flags(HELP), "--cache-type-k"), set(),
                         "a help with no value list gives no values")

    def test_long_preset_runs_when_this_build_lists_q8_0(self):
        flags = chat_server.server_flags(B12810)
        self.assertEqual(chat_server.settings_args("long", flags), (["-c", "32768", "-ctk", "q8_0"], ""))

    def test_long_preset_is_refused_when_the_value_list_lacks_q8_0(self):
        """Rule 3: --cache-type-k being listed is not enough; this build must accept q8_0. Say what it accepts.
        Only the -ctk list is edited: -ctv and the draft model's -ctkd/-ctvd still list q8_0, and must not count."""
        no_q8 = B12810.replace("f8_e4m3, q8_0, ", "f8_e4m3, ", 1)
        self.assertNotIn("q8_0", no_q8.split("--cache-type-v")[0].split("--cache-type-k TYPE")[1],
                         "test setup: q8_0 removed from the -ctk list")
        self.assertIn("q8_0", no_q8, "test setup: the other lists keep it")
        args, why = chat_server.settings_args("long", chat_server.server_flags(no_q8))
        self.assertEqual(args, [])
        self.assertIn("q8_0", why)
        self.assertIn("--cache-type-k", why)
        self.assertIn("f16", why, "the reason names the values this build does accept")
        self.assertEqual(chat_server.settings_args("short", chat_server.server_flags(no_q8)),
                         (["-c", "4096"], ""), "presets that do not set a cache type are unaffected")

    def test_long_preset_still_runs_when_help_lists_no_values(self):
        """Older builds (and the main fixture) name -ctk without values: no list is not a refusal."""
        self.assertEqual(chat_server.settings_args("long", chat_server.server_flags(HELP)),
                         (["-c", "32768", "-ctk", "q8_0"], ""))

    def test_default_lets_llama_cpp_fit_the_model_only_when_it_can(self):
        """Builds with --fit pick a context that fits memory; older ones load the model's whole trained context
        with -c 0, which can be 128k tokens and run out of memory. Those get the short preset."""
        self.assertEqual(chat_server.default_preset(chat_server.server_flags(HELP)), "auto")
        no_fit = chat_server.server_flags(HELP.replace("--fit [on|off]", "--nofit-here"))
        self.assertEqual(chat_server.default_preset(no_fit), "short")
        self.assertEqual(chat_server.default_preset(set()), "auto", "nothing can be set: nothing is passed")

    # --- extras that combine with any preset: n-gram speculation and the thinking budget ---
    def test_the_values_of_spec_type_are_read_whether_or_not_the_description_shares_the_line(self):
        """b12810 puts the value list alone on the line; the older fixture follows it with the description."""
        for name, text in (("b12810", B12810), ("older", HELP)):
            with self.subTest(build=name):
                flags = chat_server.server_flags(text)
                self.assertIn("--spec-type", flags)
                self.assertIn("--spec-type=ngram-mod", flags)
                self.assertIn("--spec-type=none", flags)
                self.assertNotIn("--spec-type=comma-separated", flags, "the description is not a value")
        self.assertEqual({f for f in chat_server.server_flags(OLD_HELP) if f.startswith("--spec-type")}, set())

    def test_spec_type_without_ngram_mod_does_not_count_as_ngram_mod(self):
        text = without_ngram_mod(B12810)
        self.assertIn("--spec-ngram-mod-n-max", text, "the other lines that say ngram-mod are still there")
        flags = chat_server.server_flags(text)
        self.assertIn("--spec-type", flags)
        self.assertNotIn("--spec-type=ngram-mod", flags)
        self.assertIn("--spec-type=ngram-simple", flags)

    def test_the_toggle_adds_spec_type_ngram_mod_to_any_preset(self):
        flags = chat_server.server_flags(B12810)
        args = lambda p, **kw: chat_server.settings_args(p, flags, **kw)  # noqa: E731
        self.assertEqual(args("short", spec=True), (["-c", "4096", "--spec-type", "ngram-mod"], ""))
        self.assertEqual(args("long", spec=True), (["-c", "32768", "-ctk", "q8_0", "--spec-type", "ngram-mod"], ""))
        self.assertEqual(args("fast", gpu=True, spec=True)[0][-2:], ["--spec-type", "ngram-mod"])
        self.assertEqual(args("auto", spec=True), (["--spec-type", "ngram-mod"], ""))
        self.assertEqual(args("short", spec=False), (["-c", "4096"], ""), "off: nothing is added")
        everything = " ".join(a for p in chat_server.PRESETS for a in args(p, gpu=True, spec=True, think="short")[0])
        for removed in ("--draft", "--draft-max", "--draft-min"):
            self.assertNotIn(removed, everything.split(), "removed from llama.cpp: never passed")

    def test_the_thinking_choices_map_to_a_reasoning_budget(self):
        flags = chat_server.server_flags(B12810)
        args = lambda **kw: chat_server.settings_args("short", flags, **kw)  # noqa: E731
        self.assertEqual(args(think="default"), (["-c", "4096"], ""), "the model's own way: no flag")
        self.assertEqual(args(think="short"), (["-c", "4096", "--reasoning-budget", "1024"], ""))
        self.assertEqual(args(think="off"), (["-c", "4096", "--reasoning-budget", "0"], ""))
        self.assertEqual(args(spec=True, think="off")[0][-4:], ["--spec-type", "ngram-mod", "--reasoning-budget", "0"])
        _, why = args(think="rm -rf")
        self.assertIn("thinking", why)

    def test_an_extra_this_llama_server_cannot_run_says_what_is_missing(self):
        """Rule 3: never a command with a flag this build does not list. The reason names the flag, and for
        --spec-type the values it did list (rule 5)."""
        no_flag = chat_server.server_flags(OLD_HELP + "--ctx-size N  context\n")
        args, why = chat_server.settings_args("short", no_flag, spec=True)
        self.assertEqual(args, [])
        self.assertIn("--spec-type", why)
        no_value = chat_server.server_flags(without_ngram_mod(B12810))
        args, why = chat_server.settings_args("short", no_value, spec=True)
        self.assertEqual(args, [])
        self.assertIn("ngram-mod", why)
        self.assertIn("ngram-simple", why, "says which values it did find")
        no_budget = chat_server.server_flags(without_flag(B12810, "--reasoning-budget"))
        self.assertNotIn("--reasoning-budget", no_budget)
        for think in ("short", "off"):
            args, why = chat_server.settings_args("short", no_budget, think=think)
            self.assertEqual((args, "--reasoning-budget" in why), ([], True))
        self.assertEqual(chat_server.settings_args("short", no_budget)[0], ["-c", "4096"], "not asked: not needed")

    def test_extras_are_offered_per_build_with_a_reason_when_not(self):
        both = chat_server.server_flags(B12810)
        self.assertEqual(chat_server.extras_unavailable(both), {"spec": "", "think": ""})
        none = chat_server.extras_unavailable(chat_server.server_flags(OLD_HELP))
        self.assertIn("--spec-type", none["spec"])
        self.assertIn("--reasoning-budget", none["think"])
        self.assertIn("ngram-mod", chat_server.extras_unavailable(chat_server.server_flags(without_ngram_mod(B12810)))["spec"])

    def test_remembered_extras_are_cut_back_to_what_this_build_can_run(self):
        both = chat_server.server_flags(B12810)
        self.assertEqual(chat_server.usable_extras(both, True, "short"), (True, "short"))
        none = chat_server.server_flags(OLD_HELP)
        self.assertEqual(chat_server.usable_extras(none, True, "short"), (False, "default"))
        no_value = chat_server.server_flags(without_ngram_mod(B12810))
        self.assertEqual(chat_server.usable_extras(no_value, True, "off"), (False, "off"))
        self.assertEqual(chat_server.usable_extras(both, "yes", "rm -rf"), (False, "default"), "junk is dropped")

    def test_settings_go_before_extra_args_so_the_users_own_flags_win(self):
        self.env.update(PORT="9123", EXTRA_ARGS="-c 1000")
        argv, _ = self.cs.command(self.model, settings=["-c", "4096"])
        self.assertEqual(argv[-4:], ["-c", "4096", "-c", "1000"])

    def test_help_flags_come_from_the_real_program_and_are_remembered(self):
        cs = chat_server.ChatServer(find_server=lambda: list(SERVER), environ=self.env, system=self.system,
                                    which=lambda n: "")
        self.assertIn("--ctx-size", cs.help_flags())
        cs.find_server = lambda: []
        self.assertEqual(cs.help_flags(), set(), "no llama-server: no flags")


class TestRouterMode(Base):
    """Router mode: llama-server without -m; it is ready when its documented GET /models answers."""

    def test_no_model_means_no_dash_m(self):
        argv, _ = self.cs.command(None, settings=["--models-preset", "/p/x.ini"])
        self.assertNotIn("-m", argv)
        self.assertIn("--models-preset", argv)

    def test_a_router_is_running_when_it_lists_its_models(self):
        import tempfile
        ini = Path(tempfile.mkdtemp()) / "x.ini"
        ini.write_text("version = 1\n\n[*]\n\n[A]\nmodel = /m/a.gguf\n", encoding="utf-8")
        with unittest.mock.patch.dict(os.environ, {"FAKE_LLAMA_LOAD_S": "600"}):   # /health never turns 200
            code, body = self.cs.start(None, "All my models", settings=["--models-preset", str(ini)], ready="/models")
            self.assertEqual(code, 202, body)
            s = self.wait("running")
        self.assertEqual(s["model_path"], "")
        self.assertNotIn(" -m ", s["cmd"])


class TestAllowlistedExtraArgs(Base):
    """EXTRA_ARGS is an allowlist: only flags known to be safe pass. Anything else is refused with its name and the
    override (LP_ALLOW_ANY_ARGS=1), which never lifts the download refusal or the --host rule."""

    def test_the_usual_tuning_flags_pass_in_every_spelling(self):
        for extra in ("-t 8 -tb 4 -c 8192 -b 512 -ub 256", "--threads=8 --ctx-size=4096", "--ctx_size 4096",
                      "-ngl 99 -fa on -lm mmap+mlock", "--temp 0.7 --top-k 40 --top-p 0.9 --min-p 0.05 --seed -1",
                      "--jinja --chat-template-file t.jinja --reasoning-budget 0", "-np 4 --cache-type-k q8_0",
                      "--rope-scale 2 --rope-freq-base 1e6", "-ctk q8_0 -ctv q8_0 --no-warmup", "-sm layer -ts 3,1"):
            with self.subTest(extra=extra):
                self.assertEqual(chat_server.unsafe_extra(extra.split(), {}), "")

    def test_flags_that_fetch_serve_open_or_load_other_things_are_refused_naming_the_flag_and_the_override(self):
        for flag in ("-m", "--model", "--port", "--path", "--api-prefix", "--api-key", "--api-key-file",
                     "--ssl-key-file", "--ssl-cert-file", "--cors-origins", "--rpc", "--tools", "--mcp-servers-json",
                     "--mcp-servers-config", "--ui-mcp-proxy", "--models-dir", "--models-preset", "--media-path",
                     "--slot-save-path", "--log-file", "--props", "--connect", "--ui-config", "--made-up-flag",
                     "--allow-unauthenticated-tools", "--video-ffmpeg-dir", "-ag"):
            for spelled in ([flag, "x"], [flag + "=x"]):
                with self.subTest(arg=spelled):
                    why = chat_server.unsafe_extra(spelled, {})
                    self.assertIn(flag, why)
                    self.assertIn("LP_ALLOW_ANY_ARGS=1", why)

    def test_the_override_turns_the_allowlist_off_but_not_the_download_or_host_rules(self):
        any_args = {"LP_ALLOW_ANY_ARGS": "1"}
        self.assertEqual(chat_server.unsafe_extra(["--path", "/x", "--api-key", "k"], any_args), "")
        for flag in ("-hf", "--model-url", "-mmu", "--mmproj-url", "--fim-qwen-7b-default", "--gpt-oss-20b-default"):
            with self.subTest(flag=flag):
                self.assertIn("download", chat_server.unsafe_extra([flag, "x"], {**any_args, "LP_ALLOW_LAN": "1"}))
        self.assertIn("LP_ALLOW_LAN=1", chat_server.unsafe_extra(["--host", "0.0.0.0"], any_args))
        self.assertNotEqual(chat_server.unsafe_extra(["--path", "/x"], {"LP_ALLOW_ANY_ARGS": "0"}), "")

    def test_a_refusal_names_the_first_flag_that_is_not_allowed(self):
        why = chat_server.unsafe_extra("-t 8 --path /x --tools all".split(), {})
        self.assertIn("--path", why)
        self.assertNotIn("--tools", why)

    def test_every_allowed_flag_is_a_real_flag_of_the_b12810_help(self):
        # --mmap / --no-mmap / --mlock are what builds before b12810 call -lm: not in the fixture, kept on purpose
        legacy = {"--mmap", "--no-mmap", "--mlock"}
        listed = chat_server.server_flags(B12810) | chat_server.server_flags(HELP) | legacy
        shorts = set()
        for line in B12810.splitlines():                 # the flag column only, as server_flags reads it
            for part in re.split(r"\s{2,}", line.strip()) if line.startswith("-") else []:
                if not part.startswith("-"):
                    break
                shorts.update(re.findall(r"(?<![\w-])-[A-Za-z][\w-]*(?=[,\s]|$)", part))
        for flag in sorted(chat_server.ALLOWED_FLAGS):
            with self.subTest(flag=flag):
                if flag.startswith("--"):
                    self.assertIn(flag, listed)
                else:
                    self.assertIn(flag, shorts)

    def test_nothing_that_fetches_or_exposes_is_on_the_list(self):
        for flag in ("-m", "--model", "--host", "--port", "--path", "--api-key", "-hf", "--hf-repo", "-mu", "-mmu",
                     "--mmproj-url", "--ssl-key-file", "--rpc", "--tools", "--mcp-servers-json", "--api-prefix",
                     "--models-dir", "--models-preset", "--cors-origins", "--media-path", "--log-file", "--props"):
            with self.subTest(flag=flag):
                self.assertNotIn(flag, chat_server.ALLOWED_FLAGS - {"--host"})


class TestApiKey(Base):
    """llama-server gets a password of its own (--api-key) so a web page that finds its port, or any local program,
    cannot bypass the guard. The guard's address sends it upstream; the key is never shown."""

    def started(self, cs=None):
        cs = cs or self.cs
        with unittest.mock.patch.object(chat_server.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            code, body = cs.start(self.model, "My Model")
        self.assertEqual(code, 202, body)
        return popen.call_args[0][0], body

    def test_a_fresh_key_is_passed_when_this_llama_server_lists_api_key(self):
        argv, body = self.started()
        key = argv[argv.index("--api-key") + 1]
        self.assertGreaterEqual(len(key), 32)
        self.assertEqual(self.cs.api_key, key)
        self.wait("running")
        self.cs.stop()
        self.assertEqual(self.cs.api_key, "", "no key once the server is stopped")
        argv2, _ = self.started()
        self.assertNotEqual(argv2[argv2.index("--api-key") + 1], key, "a new key every run")

    def test_the_key_is_never_shown_not_in_the_command_the_status_or_the_log(self):
        argv, body = self.started()
        key = argv[argv.index("--api-key") + 1]
        s = self.wait("running")
        self.assertIn("--api-key HIDDEN", s["cmd"])
        self.assertNotIn(key, repr(self.cs.status()))
        self.assertTrue(any("HIDDEN" in line for line in s["log"]), s["log"])
        self.assertNotIn(key, repr(self.cs.preview(self.model, check_port=False)))
        self.assertIn("--api-key HIDDEN", self.cs.preview(self.model, check_port=False)["cmd"])

    def test_a_build_without_api_key_is_never_given_it(self):
        cs = chat_server.ChatServer(find_server=lambda: list(SERVER), environ=self.env, system=self.system,
                                    which=lambda n: "", run=lambda a, timeout=20: "", help=lambda argv: OLD_HELP)
        self.addCleanup(cs.stop)
        argv, body = self.started(cs)
        self.assertNotIn("--api-key", argv)
        self.assertNotIn("--api-key", cs.preview(self.model, check_port=False)["cmd"])
        self.assertEqual(cs.api_key, "")

    def test_the_helpers_that_talk_to_the_server_send_the_key(self):
        seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *_a):
                pass

            def do_GET(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")
            do_POST = do_GET
        srv = QuickServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        chat_server.http_get(port, "/health")
        self.assertEqual(seen, [None], "no key known for that port: nothing is sent")
        with unittest.mock.patch.dict(chat_server.KEYS, {port: "secret"}):
            chat_server.http_get(port, "/health")
            chat_server.http_post_json(port, "/v1/chat/completions", {})
        self.assertEqual(seen[1:], ["Bearer secret", "Bearer secret"])

    def test_a_user_set_api_key_in_extra_args_is_refused(self):
        self.env["EXTRA_ARGS"] = "--api-key mine"
        self.assertIn("--api-key", self.cs.refusal())

    def test_the_launcher_owns_the_key_so_a_user_key_is_refused_even_with_any_args_on(self):
        for extra in ("--api-key mine", "--api-key=mine", "--api_key mine", "--api-key-file /k.txt"):
            with self.subTest(extra=extra):
                self.env.update({"EXTRA_ARGS": extra, "LP_ALLOW_ANY_ARGS": "1"})
                why = self.cs.refusal()
                self.assertIn("--api-key", why)
                self.assertIn("launcher", why)
                code, body = self.cs.start(self.model, "My Model")
                self.assertEqual(code, 409, body)
                self.assertTrue(body.get("refused"), body)
                self.assertEqual(self.cs.api_key, "")

    def test_a_user_key_is_left_alone_on_a_build_that_gets_no_launcher_key(self):
        # chat_server only: the serve scripts add no key, so unsafe_extra (shared with them) stays unchanged.
        self.env.update({"EXTRA_ARGS": "--api-key mine", "LP_ALLOW_ANY_ARGS": "1"})
        cs = chat_server.ChatServer(find_server=lambda: list(SERVER), environ=self.env, system=self.system,
                                    which=lambda n: "", run=lambda a, timeout=20: "", help=lambda argv: OLD_HELP)
        self.assertEqual(cs.refusal(), "")

    def test_an_old_watcher_cannot_clear_the_key_of_a_replacement_run(self):
        self.started()
        old_proc = self.cs.proc
        self.cs.stop()
        argv, _ = self.started()
        new_key = argv[argv.index("--api-key") + 1]
        port = self.cs.job["port"]
        self.assertEqual(chat_server.KEYS.get(port), new_key)
        self.cs._drop_key(port, old_proc)          # the old watcher wakes up late, holding the old process
        self.assertEqual(self.cs.api_key, new_key)
        self.assertEqual(chat_server.KEYS.get(port), new_key)
        self.cs._drop_key(port, self.cs.proc)      # the current run's own cleanup still works
        self.assertEqual(self.cs.api_key, "")
        self.assertNotIn(port, chat_server.KEYS)


class TestLifecycle(Base):
    def test_the_chosen_settings_reach_llama_server(self):
        code, body = self.cs.start(self.model, "My Model", settings=["-c", "2048", "-ngl", "99"])
        self.assertEqual(code, 202, body)
        self.assertIn("-c 2048 -ngl 99", body["cmd"])
        self.assertEqual(body["model_path"], str(self.model), "My models must know which file the chat holds")
        s = self.wait("running")
        self.assertTrue(any('"-c", "2048", "-ngl", "99"' in line for line in s["log"]), s["log"])

    def test_starting_then_running_then_stopped(self):
        self.env["EXTRA_ARGS"] = "-c 4096"
        code, body = self.cs.start(self.model, "My Model")
        self.assertEqual(code, 202, body)
        self.assertIn(body["state"], ("starting", "running"))
        self.assertIn("-c 4096", body["cmd"])
        s = self.wait("running")
        port = int(self.env["PORT"])
        self.assertEqual(s["url"], f"http://127.0.0.1:{port}/")
        self.assertEqual(s["model"], "My Model")
        self.assertTrue(any('"-c", "4096"' in line for line in s["log"]), s["log"])
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/health")
        self.assertEqual(conn.getresponse().status, 200)
        conn.close()
        s = self.cs.stop()
        self.assertEqual(s["state"], "stopped")
        self.assertIsNotNone(self.cs.proc.poll(), "the process is gone")

    def test_a_second_start_while_running_is_refused(self):
        self.cs.start(self.model, "My Model")
        self.wait("running")
        code, body = self.cs.start(self.model, "My Model")
        self.assertEqual(code, 409)
        self.assertIn("already", body["error"].lower())

    def test_a_server_that_exits_while_loading_is_failed_with_its_log(self):
        self.env["FAKE_LLAMA_EXIT"] = "3"
        with unittest.mock.patch.dict(os.environ, {"FAKE_LLAMA_EXIT": "3"}):
            self.cs.start(self.model, "My Model")
            s = self.wait("failed")
        self.assertEqual(s["exit_code"], 3)
        self.assertIn("failed to load model", "\n".join(s["log"]))
        self.assertIn("exit code 3", s["error"])

    def test_failed_is_reported_only_with_the_whole_log(self):
        """The output reader runs in its own thread: "failed" must wait for it, or the error line can be missing."""
        real = self.cs._read

        def slow_reader(proc):
            time.sleep(0.5)
            real(proc)
        self.cs._read = slow_reader
        with unittest.mock.patch.dict(os.environ, {"FAKE_LLAMA_EXIT": "3"}):
            self.cs.start(self.model, "My Model")
            s = self.wait("failed")
        self.assertIn("failed to load model", "\n".join(s["log"]))

    def test_a_server_that_dies_while_running_is_failed_not_running(self):
        self.cs.start(self.model, "My Model")
        self.wait("running")
        self.cs.proc.kill()                         # not through stop(): as if it crashed
        s = self.wait("failed")
        self.assertIn("stopped unexpectedly", s["error"])

    def test_a_server_that_never_gets_ready_stays_starting_and_can_be_stopped(self):
        with unittest.mock.patch.dict(os.environ, {"FAKE_LLAMA_LOAD_S": "600"}):
            self.cs.start(self.model, "My Model")
            time.sleep(1.0)
            self.assertEqual(self.cs.status()["state"], "starting")
            self.assertEqual(self.cs.stop()["state"], "stopped")

    def test_it_can_start_again_after_stopping_or_failing(self):
        self.cs.start(self.model, "My Model")
        self.wait("running")
        self.cs.stop()
        self.assertEqual(self.cs.start(self.model, "My Model")[0], 202)
        self.wait("running")


class TestStartIsAtomic(Base):
    """Regression (review on #3): the idle check and Popen were not one step, so two Start clicks (two tabs) could
    both start a server; the first was then out of reach of Stop and of the page's shutdown."""

    def test_two_starts_at_once_start_one_server(self):
        real = chat_server.port_in_use

        def slow(port):
            time.sleep(0.3)                     # both requests are past the state check before either starts
            return real(port)
        results = []
        with unittest.mock.patch.object(chat_server, "port_in_use", slow), \
                unittest.mock.patch.object(chat_server.subprocess, "Popen", wraps=subprocess.Popen) as popen:
            ports = [free_port(), free_port()]      # different ports: the busy-port check cannot hide the race
            threads = [threading.Thread(target=lambda p=p: results.append(self.cs.start(self.model, "M", p)[0])) for p in ports]
            for t in threads:
                t.start()
            for t in threads:
                t.join(30)
        self.assertEqual(sorted(results), [202, 409])
        self.assertEqual(popen.call_count, 1, "only one llama-server was started")

    def test_no_start_while_stopping(self):
        self.cs.job = {"state": "stopping"}
        self.addCleanup(setattr, self.cs, "job", {"state": "idle"})
        code, body = self.cs.start(self.model, "M")
        self.assertEqual(code, 409)
        self.assertIn("stopping", body["error"])

    def test_a_start_that_cannot_launch_releases_its_reservation(self):
        for failure in ("busy-port", "popen"):
            with self.subTest(failure=failure):
                if failure == "busy-port":
                    with unittest.mock.patch.object(chat_server, "port_in_use", return_value=True), \
                            unittest.mock.patch.object(self.cs, "busy", return_value={"used_by": "", "free_port": 0, "looked": []}):
                        self.assertEqual(self.cs.start(self.model, "M")[0], 409)
                else:
                    with unittest.mock.patch.object(chat_server.subprocess, "Popen", side_effect=OSError("exec format error")):
                        code, body = self.cs.start(self.model, "M")
                    self.assertEqual(code, 500)
                    self.assertEqual(self.cs.status()["state"], "failed")
                self.assertEqual(self.cs.start(self.model, "M")[0], 202, "the next start is not blocked")
                self.wait("running")
                self.cs.stop()


class TestOnlyItsOwnServer(Base):
    """Never copy serve.sh's KILL_EXISTING (it stops every llama-server on the machine)."""

    def other_port(self) -> int:
        """A free port that is not ours. Two free_port() calls can return the same number (it is only free until
        something binds it): CI once gave both servers one port, ours bound it first and the other exited 1."""
        port = free_port()
        while str(port) == self.env["PORT"]:
            port = free_port()
        return port

    def other_llama_server(self):
        port = self.other_port()
        other = subprocess.Popen(SERVER + ["-m", "other.gguf", "--port", str(port)], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(other.wait, 30)
        self.addCleanup(other.kill)
        return other

    def test_the_other_server_never_gets_our_port(self):
        ours = int(self.env["PORT"])
        with unittest.mock.patch(f"{__name__}.free_port", side_effect=[ours, ours, ours + 1]):
            self.assertEqual(self.other_port(), ours + 1)

    def test_stop_with_nothing_started_touches_nothing(self):
        other = self.other_llama_server()
        self.assertEqual(self.cs.stop()["state"], "idle")
        time.sleep(0.3)
        self.assertIsNone(other.poll(), "a llama-server this page did not start was stopped")

    def test_stopping_ours_leaves_others_running(self):
        other = self.other_llama_server()
        self.cs.start(self.model, "My Model")
        self.wait("running")
        self.cs.stop()
        time.sleep(0.3)
        self.assertIsNone(other.poll(), "a llama-server this page did not start was stopped")

    def test_stop_uses_no_posix_signals_or_process_name_kills(self):
        """Windows has no POSIX signals: stop the one process we started through Popen (TerminateProcess there),
        never by name (pkill / taskkill /IM) and never with os.kill or signal."""
        text = (HERE.parent / "utils" / "chat_server.py").read_text(encoding="utf-8")
        for banned in ("import signal", "os.kill", "pkill", "killall", "taskkill", "/IM", "SIGKILL", "SIGTERM"):
            self.assertNotIn(banned, text)

    def test_stop_terminates_then_kills_if_it_does_not_exit(self):
        proc = unittest.mock.Mock()
        proc.poll.return_value = None
        proc.wait.side_effect = [subprocess.TimeoutExpired("llama-server", 10), 0]
        self.cs.proc, self.cs.job = proc, {"state": "running"}
        self.cs.stop()
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()


class TestBusyPort(Base):
    def test_a_busy_port_is_not_used_and_the_next_free_one_is_offered(self):
        occ = Occupied(self)
        self.env["PORT"] = str(occ.port)
        code, body = self.cs.start(self.model, "My Model")
        self.assertEqual(code, 409)
        busy = body["port_busy"]
        self.assertEqual(busy["port"], occ.port)
        self.assertIn(f"Port {occ.port} is already in use", body["error"])
        self.assertGreater(busy["free_port"], occ.port)
        self.assertFalse(chat_server.port_in_use(busy["free_port"]))
        self.assertEqual(self.cs.status()["state"], "idle", "nothing was started")
        self.assertEqual(self.cs.start(self.model, "My Model", busy["free_port"])[0], 202)
        self.assertEqual(self.wait("running")["port"], busy["free_port"])

    def test_preview_says_what_is_using_the_port(self):
        occ = Occupied(self)
        self.env["PORT"] = str(occ.port)
        busy = self.cs.preview(self.model)["busy"]
        self.assertIn("OtherApp/1.0", busy["used_by"])
        self.assertTrue(any(f"127.0.0.1:{occ.port}" in line for line in busy["looked"]), busy["looked"])

    def test_another_llama_server_on_the_port_is_named_with_its_model(self):
        occ = Occupied(self, llama=True)
        self.env["PORT"] = str(occ.port)
        busy = self.cs.preview(self.model)["busy"]
        self.assertIn("another llama-server", busy["used_by"])
        self.assertIn("else.gguf", busy["used_by"])

    def test_a_free_port_is_not_busy(self):
        self.assertIsNone(self.cs.preview(self.model)["busy"])


class TestPortChecksDoNoNameLookups(unittest.TestCase):
    """Regression (macOS CI): http.server's HTTPServer.server_bind() calls socket.getfqdn(), a host-name lookup that
    can take seconds on macOS. The port check binds up to 100 ports to find a free one, so it must not look names up."""

    def test_port_checks_never_resolve_host_names(self):
        import socket
        with unittest.mock.patch.object(socket, "getfqdn", side_effect=AssertionError("getfqdn called")), \
                unittest.mock.patch.object(socket, "gethostbyaddr", side_effect=AssertionError("gethostbyaddr called")):
            port = free_port()
            self.assertFalse(chat_server.port_in_use(port))
            occ = Occupied(self)
            self.assertTrue(chat_server.port_in_use(occ.port))
            self.assertGreater(chat_server.next_free_port(occ.port), occ.port)


class TestWhoUsesThePort(unittest.TestCase):
    """The program name comes from the OS tools that exist on this kind of machine; every miss is logged (rule 5)."""

    def who(self, system, which, outputs):
        ran = []

        def run(args, timeout=20):
            ran.append(list(args))
            return outputs.get(re.split(r"[\\/]", args[0])[-1], "")      # a Windows path, split the same on any host
        with unittest.mock.patch.object(chat_server, "http_probe", return_value=("", "no answer over HTTP")):
            used_by, looked = chat_server.who_uses(8080, system, lambda n: which.get(n, ""), run)
        return used_by, looked, ran

    def test_lsof_on_mac_and_linux(self):
        out = "p4242\ncollama\nf3\n"
        for system in ("Darwin", "Linux"):
            used_by, looked, ran = self.who(system, {"lsof": "/usr/sbin/lsof"}, {"lsof": out})
            self.assertEqual(used_by, "ollama (process 4242)")
            self.assertEqual(ran[0][:2], ["/usr/sbin/lsof", "-nP"])

    def test_ss_on_linux_without_lsof(self):
        out = 'LISTEN 0 4096 127.0.0.1:8080 0.0.0.0:* users:(("python3",pid=777,fd=3))\n'
        used_by, looked, ran = self.who("Linux", {"ss": "/usr/bin/ss"}, {"ss": out})
        self.assertEqual(used_by, "python3 (process 777)")
        self.assertTrue(any("lsof: not found" in line for line in looked), looked)

    def test_netstat_and_tasklist_on_windows(self):
        netstat = ("  Proto  Local Address          Foreign Address        State           PID\n"
                   "  TCP    0.0.0.0:80             0.0.0.0:0              LISTENING       4\n"
                   "  TCP    127.0.0.1:8080         0.0.0.0:0              LISTENING       5150\n"
                   "  TCP    127.0.0.1:18080        0.0.0.0:0              LISTENING       9\n")
        tasklist = '"Docker Desktop.exe","5150","Console","1","12,345 K"\n'
        used_by, looked, ran = self.who("Windows", {"netstat": r"C:\Windows\System32\NETSTAT.EXE",
                                                    "tasklist": r"C:\Windows\System32\tasklist.exe"},
                                        {"NETSTAT.EXE": netstat, "tasklist.exe": tasklist})
        self.assertEqual(used_by, "Docker Desktop.exe (process 5150)")
        self.assertIn("PID eq 5150", " ".join(ran[1]))

    def test_nothing_found_says_where_it_looked(self):
        used_by, looked, _ = self.who("Linux", {}, {})
        self.assertEqual(used_by, "")
        self.assertEqual(len(looked), 3, looked)            # HTTP, lsof, ss: each one a recorded miss
        self.assertTrue(all(line for line in looked))


if __name__ == "__main__":
    unittest.main()
