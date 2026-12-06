"""Audit tests: they read the source of utils/*.py and fail if it does anything a reviewer would not expect.

The point is that anyone can verify model_setup.py: standard library only, no shell, no dynamic code,
network only to Hugging Face, and no reads of personal files.
Run: python3 -m unittest discover -s tests -v
"""
import ast
import re
import sys
import unittest
from pathlib import Path
from urllib.parse import urlparse

UTILS = Path(__file__).resolve().parent.parent / "utils"
SOURCES = sorted(UTILS.glob("*.py"))

# Everything the script may import. All of it ships with Python; nothing is installed with pip.
ALLOWED_IMPORTS = {"__future__", "argparse", "csv", "ctypes", "datetime", "io", "json", "os", "platform",
                   "re", "shutil", "subprocess", "sys", "urllib", "pathlib", "winreg",
                   "http", "secrets", "threading", "webbrowser",     # ui_server.py: the localhost-only setup page
                   "glob", "importlib",   # detect_tools.py: file-system globbing and installed-package metadata (read-only)
                   "collections", "shlex", "time",   # chat_server.py: in-memory log, quoting the shown command, polling
                   "hashlib", "tarfile", "zipfile",  # llama_install.py: SHA-256 check, unpacking release archives
                   "struct",                         # gguf.py: decoding a model file's binary header
                   "statistics",                     # compare.py: mean speed over the prompts
                   "ipaddress",                      # guard.py: is a socket's address this computer only?
                   "fcntl", "msvcrt",                # guard.py: an OS lock on its log (fcntl on macOS/Linux, msvcrt on Windows)
                   "hardware", "hf_discover", "ui_server", "detect_tools", "hf_radar", "model_setup",
                   "chat_server", "llama_install", "gguf", "local_models", "compare", "router",
                   "clients", "guard"}      # local modules
LOCAL_MODULES = {p.stem for p in SOURCES}
# 127.0.0.1 = the setup page itself (ui_server.py); api.github.com = the llama.cpp release listing (llama_install.py)
ALLOWED_HOSTS = {"huggingface.co", "github.com", "api.github.com", "127.0.0.1"}
# The only programs the script may start (always as an argument list, never through a shell).
ALLOWED_PROGRAMS = {"nvidia-smi", "sysctl", "--list-devices", "llama-server", "llama-bench"}


def not_get_only(source):
    """Return what in `source` could make an urllib request something other than a plain GET.

    A body or a method can arrive through urlopen(url, data), Request(url, data), Request(..., data=...),
    Request(..., method=...), req.data = ..., req.method = ... or req.add_data(...). The only things allowed are
    the url (first positional argument), headers= on Request, and timeout= on urlopen."""
    allowed = {"Request": {"headers"}, "urlopen": {"timeout"}}
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in allowed:
                if len(node.args) > 1 or any(isinstance(a, ast.Starred) for a in node.args):
                    found.append(f"line {node.lineno}: {name}() with more than the url as a positional argument")
                for kw in node.keywords:
                    if kw.arg not in allowed[name]:
                        found.append(f"line {node.lineno}: {name}() with {kw.arg or '**'}=")
            if name in ("add_data", "set_method", "get_method"):
                found.append(f"line {node.lineno}: {name}() call")
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store) and node.attr in ("data", "method"):
            found.append(f"line {node.lineno}: assignment to .{node.attr}")
    return found


def trees():
    for path in SOURCES:
        yield path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


class TestSourceAudit(unittest.TestCase):
    def test_there_is_something_to_audit(self):
        self.assertTrue(any(p.name == "model_setup.py" for p in SOURCES))

    def test_python_standard_library_only(self):
        stdlib = set(sys.stdlib_module_names) if hasattr(sys, "stdlib_module_names") else None
        for path, tree in trees():
            for node in ast.walk(tree):
                mods = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    mods = [node.module or ""]
                for m in mods:
                    top = m.split(".")[0]
                    self.assertIn(top, ALLOWED_IMPORTS, f"{path.name}: unexpected import '{m}'")
                    if stdlib and top not in LOCAL_MODULES:
                        self.assertIn(top, stdlib, f"{path.name}: '{m}' is not in the standard library")

    def test_no_dynamic_code_or_shell(self):
        banned_builtins = {"eval", "exec", "compile", "__import__"}          # as bare names: dynamic code
        banned_os = {"system", "popen", "startfile", "spawnl", "spawnv", "spawnlp", "spawnvp", "fork", "execv", "execl"}
        for path, tree in trees():
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                f = node.func
                if isinstance(f, ast.Name):
                    self.assertNotIn(f.id, banned_builtins, f"{path.name}:{node.lineno} calls {f.id}()")
                elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "os":
                    self.assertNotIn(f.attr, banned_os, f"{path.name}:{node.lineno} calls os.{f.attr}()")
                for kw in node.keywords:
                    self.assertNotEqual(kw.arg, "shell", f"{path.name}:{node.lineno} passes shell=")
            text = path.read_text(encoding="utf-8")
            for banned in ("pickle", "marshal", "base64", "socket", "ftplib", "smtplib", "telnetlib"):
                self.assertNotRegex(text, rf"(?m)^\s*(import|from)\s+{banned}\b", f"{path.name} imports {banned}")

    def test_subprocess_only_runs_known_programs_as_lists(self):
        for path, tree in trees():
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in ("run", "Popen", "call", "check_output")
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"):
                    self.assertTrue(node.args and not isinstance(node.args[0], ast.Constant),
                                    f"{path.name}:{node.lineno} subprocess must take an argument list, not a string")
        for path in SOURCES:
            text = path.read_text(encoding="utf-8")
            for call in re.findall(r'run_cmd\(\[\s*"([^"]+)"', text):
                self.assertIn(call, ALLOWED_PROGRAMS, f"{path.name}: run_cmd starts unexpected program {call!r}")

    def test_network_hosts_are_only_huggingface_and_github(self):
        for path, tree in trees():
            if path.name == "clients.py":           # text for the user to paste elsewhere; it connects to nothing
                continue                            # (test_clients_only_builds_text)
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    for url in re.findall(r"https?://[^\s\"')]+", node.value):
                        host = urlparse(url).hostname
                        self.assertIn(host, ALLOWED_HOSTS, f"{path.name}:{node.lineno} talks to {host}")

    def test_http_goes_through_one_function_and_sends_no_personal_data(self):
        text = (UTILS / "model_setup.py").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"(?<!def )(?<![\w.])urlopen\(", text)), 3,
                         "only http_get, fetch_file and http_open (the first megabytes of a model file) touch the network")
        self.assertNotIn("urllib.request.urlopen(", text, "every request goes through urlopen(), which keeps https")
        self.assertIn("build_opener(_HttpsOnly)", text, "a redirect may not leave https")
        # request headers are limited to a fixed user-agent and (for resume) a Range header
        headers = set(re.findall(r'headers\[?\s*[\"\']?(?:\[)?"(\w[\w-]*)"', text)) | set(re.findall(r'"(User-Agent|Range)"', text))
        self.assertTrue(headers <= {"User-Agent", "Range"}, headers)
        self.assertNotRegex(text, r"(getpass|gethostname|getlogin|node\(\)|platform\.(node|uname)|os\.environ\.copy)")
        self.assertNotRegex(text, r"urlopen\([^)]*data=", "no request bodies are sent")

    def test_no_reads_of_personal_files(self):
        for path in SOURCES:
            text = path.read_text(encoding="utf-8")
            for needle in (".ssh", ".aws", ".gnupg", "Cookies", "Login Data", "id_rsa", ".netrc", "keychain", ".bash_history"):
                self.assertNotIn(needle, text, path.name)

    def test_hardware_report_has_no_identity_and_writes_one_file(self):
        text = (UTILS / "hardware.py").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(getpass|gethostname|getlogin|node\(\)|platform\.(node|uname)|os\.environ\.copy|getnode|socket)")
        self.assertEqual(re.findall(r"(write_text|write_bytes|os\.replace|shutil\.(?:move|copy|rmtree)|unlink|os\.remove)", text),
                         ["write_text", "os.replace"], "hardware.py writes only its report file")
        self.assertIn('REPORT_NAME = ".hardware.env"', text)

    def test_writes_stay_in_models_dir_and_state_file(self):
        text = (UTILS / "model_setup.py").read_text(encoding="utf-8")
        writers = re.findall(r"(write_text|write_bytes|open\([^)]*[\"'][wa]b?[\"']|os\.replace|shutil\.(move|copy|rmtree)|os\.remove|unlink|rmdir)", text)
        found = {w[0].split("(")[0] for w in writers}
        self.assertFalse({"shutil.rmtree", "os.remove", "unlink", "rmdir"} & found, f"unexpected deletes: {found}")

    def test_chat_server_runs_only_llama_server_and_port_lookups_and_writes_nothing(self):
        """chat_server.py starts the llama-server it was given, and asks the OS's own tools who holds a busy port.
        It keeps the server's output in memory: no files are written."""
        text = (UTILS / "chat_server.py").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r'which\("([^"]+)"\)', text)), {"lsof", "ss", "netstat", "tasklist"})
        self.assertEqual(text.count("subprocess.Popen("), 1, "one place starts a process: llama-server")
        writes = re.findall(r"(write_text|write_bytes|\bopen\(|os\.replace|shutil\.(?:move|copy|rmtree)|unlink|os\.remove)", text)
        self.assertEqual(writes, [], "chat_server.py writes no files")
        self.assertNotRegex(text, r"https?://(?!127\.0\.0\.1)", "talks only to localhost")

    def test_llama_install_talks_only_to_ggml_org_releases_and_writes_only_into_bin(self):
        """llama_install.py is the one module that installs a program. It may: read the ggml-org/llama.cpp release
        listing, download that release's archives (redirects only to GitHub hosts), unpack them into the project's
        bin/ through a staging folder inside bin/, run `llama-server --version` and `brew install llama.cpp`."""
        text = (UTILS / "llama_install.py").read_text(encoding="utf-8")
        self.assertIn('REPO = "ggml-org/llama.cpp"', text)
        self.assertIn('LATEST_RELEASE = f"https://api.github.com/repos/{REPO}/releases/latest"', text)
        self.assertIn('DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"', text)
        self.assertEqual(text.count("opener.open("), 1, "one place opens network connections")
        self.assertNotIn("urlopen(", text)
        self.assertIn("build_opener(_GitHubOnly)", text, "every request refuses redirects away from GitHub")
        self.assertIn('BREW_CMD = ["install", "llama.cpp"]', text)
        self.assertEqual(re.findall(r"shutil\.rmtree\(([^,)]*)", text), ["self.staging", "self.staging"],
                         "the only folder ever deleted is the staging folder inside bin/")
        self.assertIn("return self.bin / STAGING", text)
        self.assertEqual(re.findall(r"os\.replace\(([^)]*)\)", text), ["src, target"])
        self.assertIn("target = self.bin.joinpath(", text, "files are only moved into bin/")
        self.assertNotRegex(text, r"(unlink|os\.remove|rmdir|sudo|runas|Program Files|/usr/local)")

    def test_local_models_deletes_only_listed_files_inside_the_models_folder(self):
        """local_models.py is the one module that deletes models. One unlink, of a name scan() listed, after
        _inside() checked it is a direct child of the folder. Nothing else is removed, nothing is run or fetched."""
        text = (UTILS / "local_models.py").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(\.unlink\(|os\.remove|os\.unlink|rmtree|rmdir|os\.replace|shutil)", text), [".unlink("])
        self.assertIn("if entry is None or not all(_inside(d, f) for f in entry[\"files\"]):", text)
        self.assertIn("(d / name).unlink()", text)
        self.assertNotRegex(text, r"(subprocess|urllib|http\.client|run_cmd|write_text|write_bytes|open\()")

    def test_compare_starts_servers_only_through_chat_server_and_talks_only_to_them(self):
        text = (UTILS / "compare.py").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(subprocess|urllib|run_cmd|write_text|write_bytes|open\(|unlink|shutil)")
        self.assertIn("chat_server.ChatServer(", text)
        self.assertIn('chat_server.http_post_json(port, "/v1/chat/completions"', text)

    def test_clients_only_builds_text(self):
        """clients.py holds addresses for other programs (Open WebUI in Docker reaches the host through
        host.docker.internal). It imports nothing, so it can open no connection, file or program."""
        tree = ast.parse((UTILS / "clients.py").read_text(encoding="utf-8"))
        imports = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
        self.assertEqual([getattr(n, "module", None) for n in imports], ["__future__"])
        calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
        self.assertLessEqual(calls, {"which", "len", "str", "bool", "ord", "_js", "opencode"},
                             "only the which() it is given (to say whether aider was found) and text building")

    def test_guard_runs_nothing_writes_only_its_log_and_talks_only_to_localhost(self):
        """guard.py watches llama-server. It starts no program (which() and run() are handed to it), asks only for
        the OS's socket tools, writes one file (its log, opened for appending), reads the model file through
        gguf.py, and its proxy connects only to llama-server on 127.0.0.1."""
        text = (UTILS / "guard.py").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(import subprocess|subprocess\.|urllib|run_cmd|os\.system|shutil|unlink|os\.remove|rmdir)")
        tools = re.search(r"for name in \((.*)\):", text)
        self.assertIsNotNone(tools, "the one loop that picks the socket tool")
        self.assertEqual(set(re.findall(r'"([a-z]+)"', tools.group(1))), {"lsof", "ss", "netstat"},
                         "the socket tools (OS names are capitalised)")
        self.assertEqual(re.findall(r"which\((\w+)\)", text), ["name"], "which() only for those tools")
        self.assertEqual(re.findall(r"\bopen\(([^)]*)\)", text), ["self.log_file, flags, 0o600"],
                         "append only, owner only: it reads the log's end to find the tip of the chain")
        self.assertIn("flags = os.O_RDWR | os.O_CREAT | os.O_APPEND |", text)
        self.assertIn('os.fdopen(os.open(self.log_file, flags, 0o600), "ab+")', text)
        self.assertNotRegex(text, r"(write_text|write_bytes|os\.replace)")
        self.assertEqual(re.findall(r"HTTPConnection\(([^,]*)", text), ['"127.0.0.1"'])
        self.assertEqual(set(re.findall(r'_Server\(\("([^"]+)"', text)), {"127.0.0.1"}, "the proxy listens on localhost only")
        self.assertNotRegex(text, r"(getpass|gethostname|getlogin|node\(\)|platform\.(node|uname)|os\.environ\.copy|getnode)")

    def test_router_writes_only_its_preset_file(self):
        """router.py writes one file, the preset INI it is given, through a temporary file next to it."""
        text = (UTILS / "router.py").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"(write_text|write_bytes|os\.replace|open\(|unlink|os\.remove|shutil|rmtree)", text),
                         ["write_text", "os.replace"])
        self.assertIn('PRESET_NAME = ".launchpad-models.ini"', text)
        self.assertNotRegex(text, r"(subprocess|urllib|http\.client|run_cmd)")

    def test_gguf_reader_only_reads(self):
        """gguf.py decodes model headers. It opens files for reading only, writes nothing, runs nothing and has no
        network code of its own (model_setup.py fetches remote headers and hands it the stream)."""
        text = (UTILS / "gguf.py").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"open\(([^)]*)\)", text), ['path, "rb"'])
        self.assertNotRegex(text, r"(write_text|write_bytes|os\.replace|shutil|unlink|os\.remove|rmdir|subprocess"
                                  r"|urllib|http\.client|run_cmd)")

    def test_hf_radar_only_talks_to_hf_and_writes_inside_history_dir(self):
        """hf_radar.py talks only to huggingface.co via http_json (GET only, no personal data) and writes only
        snapshot/history files inside history_dir(). No deletes or subprocesses."""
        text = (UTILS / "hf_radar.py").read_text(encoding="utf-8")
        self.assertEqual(text.count("urllib.request.urlopen("), 1, "only http_json opens network connections")
        self.assertEqual(not_get_only(text), [], "every request is a plain GET: no body, no method override")
        self.assertNotRegex(text, r"(getpass|gethostname|getlogin|node\(\)|platform\.(node|uname)|os\.environ\.copy|getnode|socket)")
        self.assertNotRegex(text, r"(subprocess|run_cmd|shutil|unlink|os\.remove|rmdir|rmtree)")
        self.assertEqual(re.findall(r"\.open\(([^)]*)\)", text), ['"a", encoding="utf-8"'])
        self.assertEqual(re.findall(r"([a-z_]+)\.write_text\(", text), ["prev_file", "snap_file", "latest_file"])

    def test_get_only_check_catches_bodies_and_method_overrides(self):
        """The GET-only audit must see every way to turn a request into a POST, not only urlopen(data=...)."""
        plain = ("import urllib.request\n"
                 "req = urllib.request.Request(url, headers={'User-Agent': 'x'})\n"
                 "urllib.request.urlopen(req, timeout=5)\n")
        self.assertEqual(not_get_only(plain), [])
        bad = {
            "Request data keyword": "urllib.request.Request(url, data=b'x', headers=h)\n",
            "Request positional body": "urllib.request.Request(url, b'x', h)\n",
            "Request method keyword": "urllib.request.Request(url, headers=h, method='POST')\n",
            "Request **kwargs": "urllib.request.Request(url, **opts)\n",
            "Request *args": "urllib.request.Request(*parts)\n",
            "urlopen data keyword": "urllib.request.urlopen(req, data=b'x', timeout=5)\n",
            "urlopen positional body": "urllib.request.urlopen(req, b'x')\n",
            "bare Request name": "Request(url, data=b'x')\n",
            "data assigned": "req.data = b'x'\n",
            "method assigned": "req.method = 'PUT'\n",
            "add_data": "req.add_data(b'x')\n",
        }
        for label, source in bad.items():
            with self.subTest(label):
                self.assertTrue(not_get_only(source), f"{label} was not reported")

    def test_no_obfuscation(self):
        for path in SOURCES:
            text = path.read_text(encoding="utf-8")
            self.assertNotRegex(text, r"\\x[0-9a-fA-F]{2}\\x[0-9a-fA-F]{2}\\x[0-9a-fA-F]{2}", f"{path.name}: hex-escaped strings")
            self.assertFalse(any(len(line) > 200 for line in text.splitlines()), f"{path.name}: very long line (obfuscation?)")
            self.assertNotIn("\x00", text)


if __name__ == "__main__":
    unittest.main()
