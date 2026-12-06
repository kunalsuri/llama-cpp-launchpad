"""llama-cpp-launchpad: the simple setup page (`model-setup --ui`).

A tiny web server for ONE page (ui/setup/index.html). The page asks what you want to do, shows the model
that fits your computer, and downloads and speed-tests it. All the real work is done by model_setup.py;
this file only exposes it over HTTP.

Python standard library only. Safe by construction:
  - listens on 127.0.0.1 only, and refuses requests whose Host header is not localhost (DNS rebinding)
  - changing things (download) needs a random per-run token that only the page itself is given
  - the browser never sends a repo or file name: it sends an id of a model this server offered earlier
  - serves one fixed file; no directory listing, no file paths from the browser
  - contacts nothing itself: Hugging Face traffic goes through model_setup.py, as in the command line
"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import shutil
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import chat_server
import clients
import compare
import detect_tools
import gguf
import guard
import hf_discover
import llama_install
import local_models
import router

PAGE = Path(__file__).resolve().parent.parent / "ui" / "setup" / "index.html"
GUARD_PAGE = Path(__file__).resolve().parent.parent / "ui" / "guard" / "index.html"
GUARD_EVERY = 3                                  # seconds between the guard's checks of the running llama-server
USES = ("chat", "coding", "translation", "fast")
SEARCH_FOR_USE = {"coding": "coder"}            # extra Hub search text per use
MAX_BODY = 4096
LLAMA_RELEASES = "github.com/ggml-org/llama.cpp/releases"
SHARD = re.compile(r"-\d{5}-of-\d{5}\.gguf$", re.I)      # one part of a split model (as in hf_discover)


def _llama_cpp_install(probe) -> dict:
    """Windows: winget. macOS: Homebrew. Linux: Homebrew if present, else the release download the README describes.
    A command is only given when its package manager was found (rule 3); otherwise say what to do instead."""
    if probe.system == "Windows":
        if probe.which("winget"):
            return {"install_cmd": "winget install ggml.llamacpp"}
        return {"install": f"Download a Windows release from {LLAMA_RELEASES} and copy llama-server.exe into this "
                           "project's bin folder. (winget, which installs it in one step, was not found.)"}
    if probe.which("brew"):
        return {"install_cmd": "brew install llama.cpp"}
    if probe.system == "Darwin":
        return {"install": "Install Homebrew (see brew.sh), then run: brew install llama.cpp"}
    return {"install": f"Download a Linux release from {LLAMA_RELEASES} and copy llama-server into this project's "
                       "bin folder, or build it from source."}


def _unsloth_install(probe) -> dict:
    pip = "pip" if probe.which("pip") else "pip3" if probe.which("pip3") else ""
    if pip:
        return {"install_cmd": f"{pip} install unsloth"}
    return {"install": "Install it with pip: pip install unsloth (pip was not found on your PATH)."}


# What to tell the user about each local-LLM tool: plain text (the page never links elsewhere), or a function of the
# machine returning {"install": text} and/or {"install_cmd": a command whose program was found}.
INSTALL_HINTS = {
    "ollama": "Download it from ollama.com/download",
    "llama-cpp": _llama_cpp_install,
    "lmstudio": "Download it from lmstudio.ai",
    "unsloth": _unsloth_install,
}


def install_hint(tool_id: str, probe) -> dict:
    """-> {"install": always text to show, "install_cmd": only when it is a command that can run here}."""
    hint = INSTALL_HINTS[tool_id]
    try:
        out = dict(hint(probe)) if callable(hint) else {"install": hint}
    except Exception:                                       # noqa: BLE001 - a failed check must not take the page down
        out = {"install": "Could not check this computer for a package manager. See the README for install steps."}
    out.setdefault("install", out.get("install_cmd", ""))
    return out


def os_name(system: str) -> str:
    return {"Windows": "windows", "Darwin": "mac"}.get(system, "linux")


def launcher(system: str, name: str) -> str:
    """The project's own launcher for this OS (it finds Python itself: `py -3` on Windows, never `python3` there)."""
    return f"scripts\\win\\{name}.bat" if system == "Windows" else f"./scripts/unix/{name}.sh"
# A start command is only offered when the program it runs was really found (not just an app bundle, a Python
# package or a sibling program): tool id -> (program the command needs, what to say when it is missing).
START_NEEDS = {
    "ollama": ("ollama", "The ollama command was not found. Open the Ollama app, or add ollama to your PATH."),
    "llama-cpp": ("llama-server", "llama-server was not found, and the serve script needs it. {install}"),
    "lmstudio": ("lms", "The lms command was not found. Start the server from the LM Studio app instead."),
}
# Found, but not where the start command will look: say where it is instead of showing a command that fails.
OFF_PATH = {
    "ollama": "ollama was found at {path}, but it is not on your PATH, so 'ollama serve' would fail. "
              "Add its folder to your PATH.",
    "llama-cpp": "llama-server was found at {path}, but the serve script does not look there. "
                 "Set LLAMA_SERVER to that path, or copy it into this project's bin folder.",
    "lmstudio": "lms was found at {path}, but it is not on your PATH, so 'lms server start' would fail. "
                "Add its folder to your PATH.",
}
START_CMD = {"ollama": "ollama serve", "lmstudio": "lms server start"}      # llama.cpp: the project's serve script
CHAT_BUSY = ("reserved", "starting", "running", "stopping")             # chat_server.ChatServer states
INSTALL_BUSY = ("checking", "downloading", "verifying", "installing")    # llama_install.Installer states
# What the page says when model_setup.download() fails, by the reason it gives (model_setup.last_download_error).
DOWNLOAD_ERRORS = {
    "": "The download did not finish (disk space or connection). Press Try again to resume, or resume it from a terminal.",
    "disk": "There is not enough free disk space for this model. Free some space, then press Try again.",
    "network": "The connection to Hugging Face failed. Press Try again to resume, or resume it from a terminal.",
    "size": "The download stopped before the whole file arrived. Press Try again to resume, or resume it from a terminal.",
    "checksum": "The downloaded file does not match the SHA-256 checksum Hugging Face publishes, so it was not kept. "
                "Press Try again to download it from the start.",
}
# Scripts run only with the per-response nonce (see page_with_nonce): no inline handlers, no eval, nothing injected
# can run. style-src keeps 'unsafe-inline' on purpose: the pages use inline style="" attributes and CSS cannot run
# code here, so the risk is lower; the cost of removing them is not worth it.
CSP_TEMPLATE = ("default-src 'none'; script-src {script}; style-src 'unsafe-inline'; "
                "img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
CSP = CSP_TEMPLATE.format(script="'none'")             # answers that are not pages run no script at all


def page_with_nonce(path: Path) -> tuple[bytes, str]:
    """-> (the page with a fresh nonce on its <script> tags, the CSP that allows exactly those scripts)."""
    nonce = secrets.token_urlsafe(18)
    html = re.sub(rb"<script(?=[\s>])", f'<script nonce="{nonce}"'.encode(), path.read_bytes())
    return html, CSP_TEMPLATE.format(script=f"'nonce-{nonce}'")


def find_program(tool: dict, program: str, probe) -> tuple:
    """Where is the executable `program`? -> (path or "", runnable: will the start command reach it?).
    Found in a known location is not enough: `lms server start` needs lms on PATH. The serve script (llama.cpp)
    also looks in $LLAMA_SERVER, the project's bin folder and ~/llama.cpp/build/bin."""
    j = probe.join
    serve_dirs = [j(probe.root, "bin")] + ([] if probe.system == "Windows" else [j(probe.home, "llama.cpp", "build", "bin")])
    serve_dirs = [probe.norm(d) for d in serve_dirs]
    found = ""
    for e in tool["evidence"]:
        stem = re.split(r"[\\/]", e["path"])[-1].lower()
        stem = stem[:-4] if stem.endswith(".exe") else stem
        if not (e["kind"].startswith("env-") or (e["kind"] in ("on-PATH", "known-location") and stem == program)):
            continue
        found = found or e["path"]
        parent = probe.norm(e["path"]).rsplit("/", 1)[0]
        if e["kind"] == "on-PATH" or (tool["id"] == "llama-cpp" and (e["kind"].startswith("env-") or parent in serve_dirs)):
            return e["path"], True
    return found, False


def serve_cmd(system: str) -> str:
    return launcher(system, "serve")


def shown_path(path: Path) -> str:
    """A path as the user should type it from the project folder: relative when inside it, else as is."""
    try:
        return str(Path(path).resolve().relative_to(detect_tools.ROOT.resolve()))
    except ValueError:
        return str(path)


NO_GUARD_ADDRESS = ("The guarded address could not be opened (no free port), and llama-server's own address needs a "
                    "password that is not shown, so nothing can connect yet. Stop other programs that use ports "
                    "near it, then start the chat again.")


class App:
    """Everything the page can ask for. `ms` is the model_setup module (passed in, so there is one copy of it)."""

    def __init__(self, ms, probe=None):
        self.ms = ms
        self.probe = probe or detect_tools.Probe()          # tests pass a fake computer
        self.token = secrets.token_urlsafe(24)
        self.hw = ms.detect_hw()
        ms.save_hw(self.hw)
        self.offered = {}                       # id -> what may be downloaded; the browser can only pick from this
        self.lock = threading.Lock()
        self.job = {"state": "idle"}
        # "Start chatting": the one llama-server this page runs. It follows self.probe, which tests replace.
        self.chat = chat_server.ChatServer(
            find_server=lambda: [p] if (p := ms.find_llama_server()) else [],
            system=lambda: self.probe.system, which=lambda name: self.probe.which(name),
            run=lambda args, timeout=20: self.probe.run(args, timeout))
        # Installing llama.cpp: into the project's bin/ (Windows, Linux) or with Homebrew (macOS, if found).
        self.bin_dir = detect_tools.ROOT / "bin"
        self.llama_version = llama_install.server_version       # `llama-server --version`: does the copy found run?
        self.installer = self.make_installer()
        # Starting a chat and installing llama.cpp exclude each other: an install replaces the files a chat runs.
        self.run_lock = threading.Lock()
        # The guard (guard.py): watches the llama-server this page runs, and puts an audit address in front of it.
        self.guard = guard.Guard(guard.log_path(), system=lambda: self.probe.system,
                                 which=lambda name: self.probe.which(name),
                                 run=lambda args, timeout=20: self.probe.run(args, timeout))
        self.guard_proxy = None
        self.guard_pid = None
        self.guard_lock = threading.Lock()

    def make_installer(self, **kw):
        args = dict(bin_dir=lambda: self.bin_dir, system=lambda: self.probe.system, machine=lambda: self.probe.machine,
                    gpu_kind=self._install_gpu_kind, cuda_max=lambda: getattr(self.hw, "cuda_version", ""),
                    find=lambda: self.ms.find_llama_server(),
                    which=lambda name: self.probe.which(name), version=lambda argv: self.llama_version(argv),
                    on_done=self._after_install)
        args.update(kw)
        return llama_install.Installer(**args)

    def _install_gpu_kind(self) -> str:
        """Which build to install: an AMD / Intel Arc card (hw.other_gpu) wants the Vulkan build, like a GPU set by
        hand. hw.gpu_kind itself is left alone, so recommendations do not change."""
        kind = self.hw.gpu_kind
        return "gpu" if kind == "none" and getattr(self.hw, "other_gpu", "") else kind

    def _after_install(self) -> None:
        """A new llama.cpp build may use the GPU where the old one could not: detect again, so picks follow."""
        self.hw = self.ms.detect_hw()
        self.ms.save_hw(self.hw)

    def llama_info(self, check_update: bool = False) -> dict:
        """What llama-server the serve scripts would use, whether it runs, and why (and how) to install one.
        check_update adds "update": is there a newer release, and how could it be installed. That asks GitHub (cached
        for an hour), so only /api/llama and the install route ask: /api/state is polled and never waits for it."""
        found = self.ms.find_llama_server()
        works, out = self.llama_version([found]) if found else (False, "")
        version = next((line.strip() for line in out.splitlines() if "version" in line.lower()), "") if works else ""
        info = {"found": found, "works": works, "version": version,
                "need": llama_install.why_install(found, works, self.hw),
                "offer": self.installer.offer(), "job": self.installer.status()}
        if check_update:
            info["update"] = self.installer.update_info(found, works, out)
        return info

    def llama_install(self, body: dict):
        variant = body.get("variant", "auto")
        if variant not in ("auto", "cpu"):
            return 400, {"error": "bad request"}
        with self.run_lock:
            if self.chat.status().get("state") in CHAT_BUSY:
                return 409, {"error": "Stop the chat first, and wait until it has stopped: llama-server cannot be "
                                      "replaced while it is running."}
            if self._comparing():
                return 409, {"error": "A model comparison is running llama-server. Install when it has finished."}
            if not self.llama_info()["need"]:                  # nothing missing: only a newer release is a reason
                update = self.llama_info(check_update=True)["update"]
                if not (update["status"] == "update" and update["how"] == "download"):
                    return 409, {"error": "A working llama-server that can use this computer is already installed, "
                                          "and there is no newer release this page can install over it."}
            return self.installer.start(variant)

    def close(self) -> None:
        """The page server is stopping: stop the chat it started (and nothing else), and the guard's address."""
        self.chat.stop()
        self.guard_tick()

    # --- the guard (guard.py) ---------------------------------------------------------------------------------
    def guard_tick(self) -> None:
        """One round of the guard: follow the chat server (a new one is watched and gets an audit address; a stopped
        one closes it), then check its network connections. serve() runs this every GUARD_EVERY seconds."""
        with self.guard_lock:
            c = self.chat.status()
            pid = c.get("pid") if c.get("state") in CHAT_BUSY else None
            if pid != self.guard_pid and self.guard_pid is not None:
                if self.guard_proxy is not None:
                    self.guard_proxy.stop()
                self.guard.record("info", "session", f"llama-server (process {self.guard_pid}) stopped; the guarded "
                                                     "address is closed.")
                self.guard_proxy, self.guard_pid = None, None
            if pid is not None and pid != self.guard_pid:
                self.guard_pid = pid
                self.guard.record("info", "session", f"Watching llama-server (process {pid}), {c.get('model') or 'a model'}.")
                if c.get("model_path"):
                    self.guard.check_model(Path(c["model_path"]))
                else:                       # All my models (router mode): an older file's result must not stay up
                    self.guard.clear_model("All my models is running: the chat templates of those model files were "
                                           "not checked. Start one model on its own to check its template.")
                proxy = guard.AuditProxy(self.guard, c["port"])
                proxy.upstream_key = self.chat.api_key        # llama-server's per-run --api-key ("" when none)
                if proxy.start(c["port"] + 1 if c["port"] < 65535 else 0):
                    self.guard_proxy = proxy
                    self.guard.record("info", "session", f"Guarded address for agents: http://127.0.0.1:{proxy.port}/v1")
                else:
                    self.guard.record("warn", "session", "No free port for the guarded address, so agent traffic is "
                                                         "not checked. Stop other programs and start the chat again.")
            if pid is not None:
                self.guard.check_network(pid)

    def chat_view(self) -> dict:
        """The chat's status for the page. With a per-run --api-key, llama-server's own port refuses requests without
        the key, so "Open the chat" links to the guarded address, which adds it (security audit item A)."""
        c = self.chat.status()
        if c.get("state") == "running" and self.chat.api_key:
            if self.guard_proxy is None or self.guard_pid != c.get("pid"):     # not yet, or a previous run's
                self.guard_tick()
            if self.guard_proxy is not None:
                c["url"] = f"http://127.0.0.1:{self.guard_proxy.port}/"
            else:                                       # the direct address needs the hidden key: do not offer it
                c["url"], c["guard_error"] = None, NO_GUARD_ADDRESS
        return c

    def guard_status(self) -> dict:
        c = self.chat.status()
        proxy = self.guard_proxy.port if self.guard_proxy is not None else 0
        ok, lines, why = guard.verify_log(self.guard.log_file)
        return {"guard": self.guard.status(), "every": GUARD_EVERY, "system": self.probe.system,
                "chat": {k: c.get(k) for k in ("state", "pid", "port", "model", "url")},
                "proxy": {"port": proxy, "url": f"http://127.0.0.1:{proxy}/v1"} if proxy else None,
                "verify": guard.verify_commands(self.probe.system, self.guard_pid) if self.guard_pid else [],
                "facts": guard.FACTS, "log_check": {"ok": ok, "lines": lines, "why": why, "limit": guard.LOG_LIMIT}}

    # --- read-only answers ------------------------------------------------------------------------
    def state(self) -> dict:
        ms, hw = self.ms, self.hw
        gpu = hw.gpu_kind in ("nvidia", "gpu") and hw.gpu_usable
        llama = self.llama_info()
        return {
            "token": self.token,
            "ram_gb": (hw.ram_mb + 512) // 1024,
            "gpu": hw.gpu_name if hw.gpu_kind != "none" else "",
            "vram_gb": hw.vram_mb // 1024,
            "gpu_unused": (hw.gpu_kind in ("nvidia", "gpu") and not hw.gpu_usable)
                          or bool(getattr(hw, "other_gpu", "") and not getattr(hw, "other_gpu_usable", False)),
            "mode": "gpu" if gpu or hw.gpu_kind == "apple" else "cpu",
            "llama_server": bool(llama["found"] and llama["works"]),     # found AND runs (rule 3)
            "llama": llama,
            "llama_install": install_hint("llama-cpp", self.probe),
            "installed": ms.state_get("installed"),
            "os": os_name(self.probe.system),
            "serve_cmd": serve_cmd(self.probe.system),
            "chat": self.chat_view(),
        }

    # --- Start chatting ------------------------------------------------------------------------------
    def _chat_model(self, mid):
        """An offered, fully downloaded model -> (path of its first part, title), or (http status, error body)."""
        offer = self.offered.get(mid) if isinstance(mid, str) else None
        if not offer:
            return None, (404, {"error": "Unknown model. Reload the page."})
        paths = [self.ms.local_path(offer["repo"], f, size) for f, size in offer["files"]]
        if not all(have for _, have in paths):
            return None, (409, {"error": f"{offer['title']} is not downloaded yet. Get it first."})
        return (paths[0][0], offer["title"]), None

    # --- settings presets (chat_server.PRESETS) and the memory each needs (gguf.py) -----------------------------
    def _gpu(self) -> bool:
        hw = self.hw
        return (hw.gpu_kind in ("nvidia", "gpu") and hw.gpu_usable) or hw.gpu_kind == "apple"

    def _describe(self, path: Path) -> dict:
        """The model's header (gguf.describe), remembered while the file is unchanged."""
        try:
            st = Path(path).stat()
            key = (str(path), st.st_mtime_ns, st.st_size)
        except OSError:
            return gguf.describe(path)
        cache = self.__dict__.setdefault("_described", {})
        if key not in cache:
            cache[key] = gguf.describe(path)
        return cache[key]

    def _memory(self, d: dict, preset: str, ctx, flags: set) -> dict:
        s, p = d["shape"], chat_server.PRESETS[preset]
        want = ctx if ctx is not None else p["ctx"]
        want = min(want, s["train_ctx"]) if want and s["train_ctx"] else want
        e = gguf.estimate(s, d["weights_bytes"], want, p.get("type_k", "f16"), "f16")
        where, share = hf_discover.place(e["need_mb"], self.hw)
        notes = [gguf.NOTE_TEXT[n] for n in e["notes"]]
        if not want:
            notes.insert(0, "This is at the model's whole trained context. "
                            + ("This llama-server has --fit, so it shrinks the context until the model fits your memory."
                               if "--fit" in flags else
                               "This llama-server has no --fit: it really asks for all of it, which may not load."))
        return dict(e, where=where, gpu_share=round(share, 2), note=" ".join(notes))

    def chat_extras(self, flags: set) -> dict:
        """The two extras that combine with every preset (chat_server.EXTRAS_INFO), and whether this llama-server
        lists the flags each needs (with the reason when not)."""
        why, info = chat_server.extras_unavailable(flags), chat_server.EXTRAS_INFO
        options = [{"id": o, "label": info["think"]["options"][o][0], "text": info["think"]["options"][o][1],
                    "available": not chat_server.think_why(flags, o), "why": chat_server.think_why(flags, o)}
                   for o in chat_server.THINK_ORDER]
        return {"spec": {"label": info["spec"]["label"], "text": info["spec"]["text"],
                         "available": not why["spec"], "why": why["spec"]},
                "think": {"label": info["think"]["label"], "text": info["think"]["text"],
                          "available": not why["think"], "why": why["think"], "options": options}}

    def chat_settings(self, path: Path, ctx=None, spec=False, think="default") -> list:
        """Every preset for this model: its flags (or why it cannot run here), exact command and memory. spec and
        think (already cut back to what this llama-server lists) are part of every preset's command."""
        flags, d = self.chat.help_flags(), self._describe(path)
        train = d["shape"]["train_ctx"] if "shape" in d else 0
        vision = self._projector_args(path)
        if "shape" in d and vision:                         # the projector is loaded too: count it
            d = dict(d, weights_bytes=d["weights_bytes"] + local_models.file_size(vision[1]))
        out = []
        for pid in chat_server.PRESET_ORDER:
            p = chat_server.PRESETS[pid]
            args, why = chat_server.settings_args(pid, flags, ctx, self._gpu(), train, spec, think)
            args = args + vision if not why else args
            row = {"id": pid, "label": p["label"], "text": p["text"], "available": not why, "why": why,
                   "args": args, "memory": None, "memory_error": d.get("error", "")}
            if not why:
                row["cmd"] = self.chat.shown(self.chat.command(path, settings=args)[0])
            if "shape" in d:
                row["memory"] = self._memory(d, pid, ctx, flags)
            out.append(row)
        return out

    def _settings_for(self, path: Path, preset, ctx, spec=False, think="default", strict=True) -> tuple:
        """-> (preset id, llama-server arguments, "") or (preset id, [], why not). A vision projector downloaded for
        this model is passed with --mmproj when this llama-server lists that flag. An extra this llama-server does
        not list is refused with the reason (strict: starting) or left out (not strict: the preview, which says
        why in its extras)."""
        flags = self.chat.help_flags()
        preset = preset or chat_server.default_preset(flags)
        d = self._describe(path)
        if not strict:
            spec, think = chat_server.usable_extras(flags, spec, think)
        args, why = chat_server.settings_args(preset, flags, ctx, self._gpu(),
                                              d["shape"]["train_ctx"] if "shape" in d else 0, spec, think)
        return preset, (args + self._projector_args(path) if not why else args), why

    # --- image support: the model's vision projector (mmproj) -------------------------------------------------
    def _projector(self, path: Path):
        name = local_models.projector_for(Path(path).parent, Path(path).name)
        return Path(path).parent / name if name else None

    def _projector_args(self, path: Path) -> list:
        proj = self._projector(path)
        return ["--mmproj", str(proj)] if proj and "--mmproj" in self.chat.help_flags() else []

    def _projector_offer(self, repo: str) -> tuple:
        """(file, size) of the repo's projector, or None, and why not: asked of the Hub once per repo."""
        cache = self.__dict__.setdefault("_projectors", {})
        if repo not in cache or cache[repo][0] is None and "reach" in cache[repo][1]:
            cache[repo] = self.ms.find_projector(repo)
        return cache[repo]

    def vision(self, mid) -> tuple:
        found, refused = self._chat_model(mid)
        if refused:
            return refused
        # The job first, then the file: a download that finishes in between must not read "done" but "not here"
        # (seen on the macOS runner).
        with self.lock:
            job = dict(self.__dict__.get("vision_job") or {"state": "idle"})
        proj, flag = self._projector(found[0]), "--mmproj" in self.chat.help_flags()
        out = {"have": bool(proj), "file": proj.name if proj else "", "flag": flag, "available": None, "why": "",
               "job": job}
        if proj and not flag:
            out["why"] = ("The image support file is here, but this llama-server does not list --mmproj in its --help "
                          "(it may be an old build), so it is not loaded.")
        if not proj:
            offer, why = self._projector_offer(self.offered[mid]["repo"])
            out["available"] = {"file": offer[0], "size": offer[1]} if offer else None
            out["why"] = why
        return 200, out

    def vision_get(self, body: dict) -> tuple:
        mid = body.get("id")
        found, refused = self._chat_model(mid)
        if refused:
            return refused
        repo = self.offered[mid]["repo"]
        offer, why = self._projector_offer(repo)
        if not offer:
            return 409, {"error": why}
        with self.lock:
            if (self.__dict__.get("vision_job") or {}).get("state") == "downloading":
                return 409, {"error": "Image support is already downloading."}
            if self.job.get("state") in ("downloading", "testing"):     # one download at a time: they share
                return 409, {"error": "A model download is running. Add image support when it has finished."}
            self.vision_job = {"state": "downloading", "done": 0, "total": offer[1], "file": offer[0]}

        def run():
            def progress(done):
                with self.lock:
                    self.vision_job["done"] = done
            try:
                path = self.ms.download(repo, offer[0], offer[1], progress)
            except Exception as e:                          # noqa: BLE001 - report, never take the page down
                path, err = None, str(e)
            else:
                err = DOWNLOAD_ERRORS.get(getattr(self.ms, "last_download_error", ""), DOWNLOAD_ERRORS[""])
            with self.lock:
                self.vision_job = ({"state": "done", "file": Path(path).name} if path
                                   else {"state": "error", "error": err})
        threading.Thread(target=run, daemon=True).start()
        return 202, {"ok": True}

    def chat_status(self, mid=None, preset=None, ctx=None, spec=None, think=None) -> dict:
        """spec / think: None = not given, so a remembered choice (or off) is used; otherwise what the page shows."""
        out = {"chat": self.chat_view()}
        if mid:
            found, _ = self._chat_model(mid)
            if found:
                preset = preset if preset in chat_server.PRESETS else None
                if preset is None and ctx is None:          # the settings this model last ran with, if any
                    saved = self.ms.load_profile(Path(found[0]).name)
                    if saved and saved["preset"] in chat_server.PRESETS:
                        preset, ctx = saved["preset"], saved["ctx"]
                        spec = saved["spec"] if spec is None else spec
                        think = saved["think"] if think is None else think
                flags = self.chat.help_flags()
                spec, think = chat_server.usable_extras(flags, spec, think)    # never shown on for what it cannot run
                preset, args, why = self._settings_for(found[0], preset, ctx, spec, think, strict=False)
                out["preview"] = self.chat.preview(found[0], settings=args)
                out["preview"].update(preset=preset, ctx=ctx, why=why, spec=spec, think=think,
                                      presets=self.chat_settings(found[0], ctx, spec, think),
                                      extras=self.chat_extras(flags))
        return out

    def clients(self) -> tuple:
        """What to type into other programs to use the running llama-server (clients.py)."""
        c = self.chat.status()
        if c.get("state") != "running":
            return {"error": "Start a chat (or All my models) first: other programs connect to the running llama-server."}
        names = c.get("router") or [Path(c.get("model_path") or "local").stem]
        if c.get("pid") != self.guard_pid:  # running before the watch thread's next round: guard it now
            self.guard_tick()
        guarded = self.guard_proxy.port if self.guard_proxy is not None else 0
        if not guarded and self.chat.api_key:
            return {"error": NO_GUARD_ADDRESS}
        return {"clients": clients.snippets(c["port"], names, self.probe.system, self.probe.which, guarded=guarded)}

    def chat_start(self, body: dict):
        port, preset, ctx = body.get("port"), body.get("preset"), body.get("ctx")
        if port is not None and (type(port) is not int or not 1024 <= port <= 65535):
            return 400, {"error": "The port must be a number from 1024 to 65535."}
        if preset is not None and preset not in chat_server.PRESETS:
            return 400, {"error": "Unknown setting. Reload the page."}
        if ctx is not None and (type(ctx) is not int or not chat_server.CTX_MIN <= ctx <= chat_server.CTX_MAX):
            return 400, {"error": f"The context length must be a whole number from {chat_server.CTX_MIN} to "
                                  f"{chat_server.CTX_MAX}."}
        spec, think = body.get("spec", False), body.get("think", "default")
        if type(spec) is not bool or not isinstance(think, str) or think not in chat_server.THINK_ARGS:
            return 400, {"error": "Unknown setting. Reload the page."}
        with self.run_lock:
            if self.installer.status().get("state") in INSTALL_BUSY:
                return 409, {"error": "llama.cpp is being installed. Start the chat when the install has finished."}
            if self._comparing():
                return 409, {"error": "A model comparison is running (My models). Start the chat when it has finished."}
            found, refused = self._chat_model(body.get("id"))
            if refused:
                return refused
            used, args, why = self._settings_for(found[0], preset, ctx, spec, think)
            if why:
                return 409, {"error": why}
            code, out = self.chat.start(found[0], found[1], port, args)
            if code == 202:                                  # remembered for next time, and for the serve scripts
                try:
                    self.ms.save_profile(Path(found[0]).name, used, ctx, spec, think)
                except OSError:
                    pass
            return code, out

    # --- My models: the models folder, and deleting from it (local_models.py) ---------------------------------
    def local_models(self) -> dict:
        d = self.ms.models_dir()
        rows = []
        for e in local_models.scan(d):
            row = dict(e, header_error="")
            if e["kind"] == "model":
                info = self._describe(d / e["files"][0])
                if info.get("error"):
                    row["header_error"] = info["error"]
                else:
                    s = info["shape"]
                    row.update(arch=s["arch"], layers=s["n_layer"], train_ctx=s["train_ctx"], name=info.get("name", ""))
            rows.append(row)
        try:
            free = shutil.disk_usage(d if d.is_dir() else d.parent).free
        except OSError:
            free = 0
        return {"dir": str(d), "models": rows, "total": sum(r["size"] for r in rows), "free": free}

    def delete_model(self, body: dict):
        mid = body.get("id")
        d = self.ms.models_dir()
        entry = next((e for e in local_models.scan(d) if e["id"] == mid), None) if isinstance(mid, str) else None
        if entry is None:
            return 404, {"error": local_models.NOT_HERE}
        with self.run_lock:
            with self.lock:
                if (self.job.get("state") in ("downloading", "testing")
                        or (self.__dict__.get("vision_job") or {}).get("state") == "downloading"
                        or self.ms.state_get("dl_active") == "1"):             # also one started in a terminal
                    return 409, {"error": "A download is running. Delete models when it has finished."}
            if self._comparing():
                return 409, {"error": "A model comparison is running. Delete models when it has finished."}
            chat = self.chat.status()
            if chat.get("state") in CHAT_BUSY and chat.get("router"):
                return 409, {"error": "llama-server is serving all your models. Stop it first, then delete."}
            in_use = {str(d / f) for f in entry["files"]}
            loaded = {chat.get("model_path") or ""}
            if loaded != {""}:                               # its image support file is loaded too
                proj = self._projector(Path(chat["model_path"]))
                loaded.add(str(proj) if proj else "")
            if chat.get("state") in CHAT_BUSY and in_use & loaded:
                return 409, {"error": "The chat is using this file. Stop the chat first, then delete it."}
            removed, error = local_models.delete(d, mid)
        if error and not removed:
            return 409, {"error": error}
        return 200, dict(self.local_models(), removed=removed, error=error)

    # --- All my models at one address: llama-server's router mode (router.py) ---------------------------------
    @property
    def router_preset(self) -> Path:
        return self.__dict__.get("_router_preset") or detect_tools.ROOT / router.PRESET_NAME

    @router_preset.setter
    def router_preset(self, path) -> None:
        self.__dict__["_router_preset"] = Path(path)

    def _router_plan(self) -> dict:
        flags = self.chat.help_flags()
        rows = router.entries(self.ms.models_dir())
        out = {"available": False, "why": "", "models": [r["name"] for r in rows], "rows": rows}
        if not self.chat.find_server():
            out["why"] = chat_server.NOT_FOUND
            return out
        args, why = router.router_args(self.router_preset, flags)
        if why:
            out["why"] = why
        elif len(rows) < 2:
            out["why"] = "Serving several models at one address needs at least two downloaded models."
        else:
            out.update(available=True, args=args, shared={"c": 4096} if "--ctx-size" in flags else {})
            out["idle_seconds"], out["idle_why"] = router.idle_sleep(flags)
        return out

    def router_info(self) -> dict:
        plan = self._router_plan()
        out = {k: plan[k] for k in ("available", "why", "models")}
        if plan["available"]:
            out.update(idle_seconds=plan["idle_seconds"], idle_why=plan["idle_why"])
        if plan["available"]:
            out["cmd"] = self.chat.shown(self.chat.command(None, settings=plan["args"])[0])
            out["url"] = f"http://127.0.0.1:{self.chat.port()}/v1"
        return out

    def router_start(self) -> tuple:
        with self.run_lock:
            if self.installer.status().get("state") in INSTALL_BUSY:
                return 409, {"error": "llama.cpp is being installed. Start when the install has finished."}
            if self._comparing():
                return 409, {"error": "A model comparison is running (My models). Start when it has finished."}
            plan = self._router_plan()
            if not plan["available"]:
                return 409, {"error": plan["why"]}
            if self.chat.status().get("state") in CHAT_BUSY:
                return 409, {"error": "A chat server is already running. Stop it first."}
            try:
                router.write_preset(self.router_preset, router.preset_ini(plan["rows"], plan["shared"]))
            except (OSError, ValueError) as e:
                return 500, {"error": f"Could not write the model list for llama-server: {e}"}
            code, body = self.chat.start(None, f"All my models ({len(plan['rows'])})", None, plan["args"], ready="/models")
            if code == 202:
                self.chat._set(router=plan["models"])
                self.chat.log.append(f"launchpad: idle sleep after {plan['idle_seconds']} s ({router.SLEEP_FLAG} "
                                     f"{plan['idle_seconds']})" if plan["idle_seconds"] else f"launchpad: {plan['idle_why']}")
                body = self.chat.status()
            return code, body

    # --- Compare models (compare.py): the same prompts on 2-3 models, one in memory at a time ------------------
    compare = None

    def _comparing(self) -> bool:
        return self.compare is not None and self.compare.status()["state"] == "running"

    def compare_status(self) -> dict:
        return self.compare.status() if self.compare is not None else {"state": "idle", "models": [], "prompts": []}

    def compare_start(self, body: dict):
        ids = body.get("ids")
        d = self.ms.models_dir()
        models = {e["id"]: e for e in local_models.scan(d) if e["kind"] == "model"}
        if (not isinstance(ids, list) or not 2 <= len(ids) <= 3 or len(set(map(str, ids))) != len(ids)
                or not all(isinstance(i, str) and i in models for i in ids)):
            return 400, {"error": "Pick two or three different models from the models folder."}
        with self.run_lock:
            if self.chat.status().get("state") in CHAT_BUSY:
                return 409, {"error": "Stop the chat first: a comparison loads each model in turn and needs the memory."}
            if self.installer.status().get("state") in INSTALL_BUSY:
                return 409, {"error": "llama.cpp is being installed. Compare when the install has finished."}
            if self._comparing():
                return 409, {"error": "A comparison is already running."}
            flags = self.chat.help_flags()
            self.compare = compare.Comparison(
                [(d / i, i) for i in ids], find_server=self.chat.find_server, system=lambda: self.probe.system,
                settings=["-c", "4096"] if "--ctx-size" in flags else [])
            out = self.compare.start()
        return (409, out) if out.get("error") else (202, out)

    def compare_stop(self) -> dict:
        return self.compare.stop() if self.compare is not None else self.compare_status()

    def tools(self, ids=None, verbose: bool = False) -> dict:
        """Which of Ollama / llama.cpp / LM Studio / Unsloth are installed: detect_tools.py, plus next-step hints."""
        result = detect_tools.detect(self.probe, ids)
        system = self.probe.system
        for tool in result["tools"]:
            if not verbose:
                del tool["searched"]
            hint = install_hint(tool["id"], self.probe)
            if tool["status"] == "installed" and tool["id"] in START_NEEDS:
                program, missing = START_NEEDS[tool["id"]]
                where, runnable = find_program(tool, program, self.probe)
                if runnable:
                    hint["start"] = serve_cmd(system) if tool["id"] == "llama-cpp" else START_CMD[tool["id"]]
                elif where:
                    hint["setup"] = OFF_PATH[tool["id"]].format(path=where)
                else:
                    hint["setup"] = missing.format(install=hint["install"])
            tool["hint"] = hint
        return result

    def card(self, m: dict) -> dict:
        ms = self.ms
        files = [(f, int(sz)) for f, sz in (m.get("files") or [(m["file"], m["size"])])]
        mid = f"{m['repo']}|{files[0][0]}"
        stem = Path(files[0][0]).stem
        quant = hf_discover.quant_of(stem)
        title = re.sub(r"-?(\d{5}-of-\d{5})$", "", stem)
        if quant:
            title = re.sub(re.escape(quant), "", title, flags=re.I)
        title = re.sub(r"[-_.]+$", "", title) or stem
        offer = self.offered[mid] = {"repo": m["repo"], "files": files, "size": int(m["size"]),
                                     "name": m.get("name") or stem, "title": title}
        tps = int(m["tps"])
        return {"id": mid, "title": title, "repo": m["repo"], "quant": quant, "size": int(m["size"]),
                "size_h": ms.human_size(int(m["size"])), "tps": tps,
                "verdict": "tight" if m.get("mode") == "tight" else ms.verdict(tps),
                "where": m.get("mode", "cpu"), "gpu_share": m.get("gpu_share", 0), "note": m.get("note", ""),
                "have": all(ms.local_path(m["repo"], f, sz)[1] for f, sz in files),
                "need_mb": m.get("need_mb"), "memory_from": m.get("memory_from", "estimate"),
                "memory_bound": m.get("memory_bound", ""), "memory_note": m.get("memory_note", ""),
                "commands": self.download_commands(offer)}

    def download_commands(self, offer: dict) -> list:
        """Terminal commands for one model, for this OS, built only from programs that were found (rule 3).
          resume  the project's launcher: continues the app's own partial download (.part) and records the model
          manual  plain curl into the exact file the app looks for. A fresh download (curl cannot continue the
                  app's .part file), so it is labelled as such. Only when curl is on PATH; Windows needs curl.exe,
                  because `curl` in Windows PowerShell 5 is an alias of Invoke-WebRequest and rejects -L / -o."""
        system, repo, files = self.probe.system, offer["repo"], offer["files"]
        if not all(self.ms.hf_name_ok(repo, f) for f, _ in files):      # a name like x$(cmd) never reaches a shell
            return []
        # A split model is resumed whole. A download started in a terminal is only known by its first shard (and
        # the whole size), so a shard name alone also means "split": never --file one shard, never curl one shard.
        single = len(files) == 1 and not SHARD.search(files[0][0])
        resume = f'{launcher(system, "radar")} --download "{repo}"' + (f' --file "{files[0][0]}"' if single else "")
        out = [{"kind": "resume", "label": "Download or resume it from a terminal", "cmd": resume}]
        if single and self.probe.which("curl"):
            f, size = files[0]
            dest, _ = self.ms.local_path(repo, f, size)
            url = offer.get("download_url") or f"{self.ms.HF_BASE}/{repo}/resolve/main/{f}"
            curl = "curl.exe" if system == "Windows" else "curl"
            out.append({"kind": "manual", "label": "Or download it by hand with curl (starts from zero)",
                        "cmd": f'{curl} -L -o "{shown_path(dest)}" "{url}"'})
        return out

    def _offer_hub_model(self, m: dict) -> None:
        """Make a radar/history model downloadable by id, and attach its terminal commands."""
        repo = m.get("repo", "")
        name = m.get("name") or repo.split("/")[-1] or "model"
        size = int(m.get("size_bytes") or m.get("size") or 0)
        fname = m.get("file") or (m.get("files")[0][0] if m.get("files") else f"{name}.gguf")
        files = m.get("files") or [(fname, size)]
        dl_url = m.get("download_url") or f"https://huggingface.co/{repo}/resolve/main/{fname}"
        mid = f"{repo}|{fname}"
        offer = self.offered[mid] = {"repo": repo, "file": fname, "files": files, "size": size, "name": name,
                                     "title": m.get("title") or name, "download_url": dl_url}
        m.update(id=mid, file=fname, files=files, download_url=dl_url, commands=self.download_commands(offer))

    def recommend(self, use: str) -> dict:
        """The best catalog models for this machine (instant, no network)."""
        return {"models": [self.card(m) for m in self.ms.recommend(use, self.hw)]}

    def more(self, use: str, everything: bool) -> dict:
        """Search all of Hugging Face (slow: one request per repo)."""
        ms = self.ms
        a = argparse.Namespace(hub="downloads", search=SEARCH_FOR_USE.get(use, ""), author=None, all=everything,
                               max_lookups=30, ctx=hf_discover.DEFAULT_CTX, min_tps=3)
        cands = ms.discover_candidates(a, self.hw, lambda _msg: None)
        if cands is None:
            return {"error": "Could not reach Hugging Face. Check your connection and try again."}
        results, _ = ms.discover_check(cands, self.hw, a)
        rows = hf_discover.rank(results, "speed" if use == "fast" else "popular")[:10]
        rows = [ms.refine_memory(r, self.hw, a.ctx) for r in rows]       # the model file's own header, if readable
        return {"models": [self.card(r) for r in rows]}

    def radar(self, gpu_only: bool = False, search: str | None = None,
              sync: bool = False, cluster: str | None = None) -> dict:
        """Dynamic Hugging Face radar of trending/new models and historical status."""
        import hf_radar
        if sync:
            latest = hf_radar.sync_radar(self.hw, search=search)
        else:
            latest = hf_radar.load_latest()
            if not latest:
                latest = hf_radar.sync_radar(self.hw, search=search)
        models = latest.get("models") or []
        for m in models:
            if "clusters" not in m:
                m["clusters"] = hf_radar.classify_clusters(m, m.get("name", ""))
        if gpu_only:
            models = [m for m in models if m.get("fit_mode") == "gpu"]
        if cluster and cluster != "all":
            models = [m for m in models if cluster in m.get("clusters", [])]
        for m in models:
            self._offer_hub_model(m)
        out = {"updated_at": latest.get("updated_at"), "models": models}
        if latest.get("offline"):
            out["offline"] = True           # the Hub could not be reached: these are the saved results
        return out

    def radar_history(self, base: str | None = None) -> dict:
        """Historical snapshot diff showing what changed since last sync."""
        import hf_radar
        diff = hf_radar.compute_sync_diff(base_snap=base)
        for cat in ("new_models", "top_movers", "all_movers"):
            for m in diff.get(cat) or []:
                self._offer_hub_model(m)
        return diff

    # --- download job ------------------------------------------------------------------------------
    def snapshot(self) -> dict:
        with self.lock:
            if self.job.get("state") in ("downloading", "testing"):
                return dict(self.job)
        ms = self.ms
        if ms.state_get("dl_active") == "1":
            repo, file, total = ms.state_get("dl_repo"), ms.state_get("dl_file"), ms.state_int("dl_total")
            return {
                "state": ms.state_get("dl_state") or "downloading",
                "title": ms.state_get("dl_title") or repo or "Terminal Download",
                "done": ms.state_int("dl_done"),
                "total": total,
                "source": "terminal",
                "repo": repo,
                "file": file,
                "commands": self.download_commands({"repo": repo, "files": [(file, total)]}) if repo and file else [],
            }
        with self.lock:
            return dict(self.job)

    def _set(self, **kw) -> None:
        with self.lock:
            self.job.update(kw)

    def start_install(self, mid: str):
        """-> (http status, body). Starts a background download of an offered model."""
        offer = self.offered.get(mid)
        if not offer:
            return 404, {"error": "Unknown model. Reload the page."}
        with self.lock:
            if (self.job.get("state") in ("downloading", "testing")
                    or (self.__dict__.get("vision_job") or {}).get("state") == "downloading"):
                return 409, {"error": "Another download is running."}
            self.job = {
                "state": "downloading",
                "id": mid,                      # the page starts the chat with this model when it is done
                "title": offer["title"],
                "done": 0,
                "total": offer["size"],
                "repo": offer["repo"],
                "file": offer.get("file", ""),
                "commands": self.download_commands(offer),
            }
        threading.Thread(target=self._install, args=(offer,), daemon=True).start()
        return 202, {"ok": True}

    def _install(self, offer: dict) -> None:
        ms = self.ms
        try:
            base, paths = 0, []
            total_size = offer.get("size") or sum(sz for _, sz in offer.get("files", []))
            ms.state_update({
                "dl_active": "1",
                "dl_state": "downloading",
                "dl_title": offer["title"],
                "dl_repo": offer["repo"],
                "dl_file": offer.get("file", ""),
                "dl_done": 0,
                "dl_total": total_size,
            })
            sys.stderr.write(f"\n[LAUNCHPAD] Starting download: {offer['repo']}\n")
            sys.stderr.write(f"[LAUNCHPAD] Total payload: {ms.human_size(total_size)}\n")
            sys.stderr.flush()

            for f, size in offer["files"]:                  # split models: every part, into the same folder
                dest, have = ms.local_path(offer["repo"], f, size)

                def on_chunk(done, b=base, sz=total_size, fn=f):
                    cur = b + done
                    self._set(done=cur)
                    ms.state_update({"dl_done": cur})
                    pct = int(cur * 100 // max(sz, 1))
                    bar_len = 25
                    filled = int(bar_len * pct // 100)
                    bar = "=" * filled + (">" if filled < bar_len else "")
                    bar = bar.ljust(bar_len, " ")
                    sys.stderr.write(
                        f"\r[LAUNCHPAD] [{bar}] {pct:3d}%  {ms.human_size(cur)} / {ms.human_size(sz)} ({fn})"
                    )
                    sys.stderr.flush()

                path = dest if have else ms.download(offer["repo"], f, size, on_chunk)
                if not path:
                    resume = self.download_commands(offer)[0]["cmd"]
                    sys.stderr.write(f"\n[LAUNCHPAD] Download stopped. It keeps what it has; to continue, run:\n  {resume}\n")
                    sys.stderr.flush()
                    ms.state_update({"dl_active": "0", "dl_state": "error"})
                    self._set(
                        state="error",
                        error=DOWNLOAD_ERRORS.get(getattr(ms, "last_download_error", ""), DOWNLOAD_ERRORS[""]),
                        file=f,
                        repo=offer["repo"],
                    )
                    return
                base += size
                self._set(done=base)
                ms.state_update({"dl_done": base})
                paths.append(path)

            sys.stderr.write("\n[LAUNCHPAD] Download complete! Running speed test with llama-bench...\n")
            sys.stderr.flush()
            ms.record_installed(offer["name"], offer["repo"], offer["size"])
            self._set(state="testing")
            ms.state_update({"dl_state": "testing"})
            rc = ms.check_model_speed(paths[0], offer["size"], self.hw)
            tps = ms.state_int("measured_tps") if rc == 0 else 0
            ms.state_update({"dl_active": "0", "dl_state": "done"})
            cmd = serve_cmd(self.probe.system)
            sys.stderr.write(
                f"[LAUNCHPAD] Ready! Speed: ~{tps} tokens/s. Start server with: {cmd}\n\n"
            )
            sys.stderr.flush()
            try:                                            # why a slow run was slow (model_setup.diagnose_speed)
                notes = json.loads(ms.state_get("speed_notes") or "[]") if rc == 0 else []
            except ValueError:
                notes = []
            self._set(state="done", bench="ok" if rc == 0 else "skipped" if rc == 2 else "failed", tps=tps,
                      speed_notes=notes if isinstance(notes, list) else [])
        except Exception as e:                              # noqa: BLE001 - show the user something, never crash the page
            ms.state_update({"dl_active": "0", "dl_state": "error"})
            sys.stderr.write(f"\n[LAUNCHPAD] Error during download: {e}\n")
            sys.stderr.flush()
            self._set(state="error", error=f"Something went wrong: {e}")


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "launchpad-ui"

        def log_message(self, *_args):                      # keep the terminal quiet
            pass

        # --- guards ---
        def host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)
            return host[0] in ("127.0.0.1", "localhost") and (len(host) == 2 and host[1] == str(self.server.server_address[1]))

        def send(self, code: int, body: bytes, ctype: str, csp: str = CSP) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", csp)
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def reply(self, code: int, obj) -> None:
            self.send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

        # --- routes ---
        def do_GET(self):
            if not self.host_ok():
                return self.reply(403, {"error": "forbidden"})
            url = urlparse(self.path)
            q = parse_qs(url.query)
            use = (q.get("use") or ["chat"])[0]
            use = use if use in USES else "chat"
            if url.path == "/":
                try:
                    html, csp = page_with_nonce(PAGE)
                    return self.send(200, html, "text/html; charset=utf-8", csp)
                except OSError:
                    return self.reply(500, {"error": "ui/setup/index.html is missing"})
            if url.path == "/guard":
                try:
                    html, csp = page_with_nonce(GUARD_PAGE)
                    return self.send(200, html, "text/html; charset=utf-8", csp)
                except OSError:
                    return self.reply(500, {"error": "ui/guard/index.html is missing"})
            # GETs that ask the network or write caches are not safe to leave open: a web page can fire a GET with
            # <img src>. They need the page token (which only a script that read /api/state has), like a POST.
            if (url.path in ("/api/more", "/api/llama", "/api/vision") or (url.path == "/api/radar" and (q.get("sync") or ["0"])[0] == "1")) \
                    and not secrets.compare_digest(self.headers.get("X-LP-Token") or "", app.token):
                return self.reply(403, {"error": "forbidden"})
            if url.path == "/api/guard":
                return self.reply(200, app.guard_status())
            if url.path == "/api/state":
                return self.reply(200, app.state())
            if url.path == "/api/recommend":
                return self.reply(200, app.recommend(use))
            if url.path == "/api/more":
                return self.reply(200, app.more(use, (q.get("all") or ["0"])[0] == "1"))
            if url.path == "/api/radar":
                gpu_only = (q.get("gpu_only") or ["0"])[0] == "1"
                search = (q.get("search") or [None])[0]
                sync = (q.get("sync") or ["0"])[0] == "1"
                cluster = (q.get("cluster") or [None])[0]
                return self.reply(200, app.radar(
                    gpu_only=gpu_only, search=search, sync=sync, cluster=cluster
                ))
            if url.path == "/api/radar/history":
                base = (q.get("base") or [None])[0]
                return self.reply(200, app.radar_history(base=base))
            if url.path == "/api/progress":
                return self.reply(200, app.snapshot())
            if url.path == "/api/chat":
                ctx = (q.get("ctx") or [""])[0]
                spec, think = (q.get("spec") or [""])[0], (q.get("think") or [""])[0]
                return self.reply(200, app.chat_status(
                    (q.get("id") or [None])[0], (q.get("preset") or [None])[0],
                    int(ctx) if ctx.isascii() and ctx.isdigit() and len(ctx) < 9 else None,
                    {"1": True, "0": False}.get(spec), think if think in chat_server.THINK_ARGS else None))
            if url.path == "/api/llama":
                return self.reply(200, app.llama_info(check_update=True))
            if url.path == "/api/models":
                return self.reply(200, app.local_models())
            if url.path == "/api/compare":
                return self.reply(200, app.compare_status())
            if url.path == "/api/router":
                return self.reply(200, app.router_info())
            if url.path == "/api/clients":
                return self.reply(200, app.clients())
            if url.path == "/api/vision":
                code, out = app.vision((q.get("id") or [None])[0])
                return self.reply(code, out)
            if url.path == "/api/tools":
                ids = q.get("tool") or None
                if ids and any(i not in detect_tools.SPECS for i in ids):
                    return self.reply(400, {"error": "unknown tool"})
                try:
                    return self.reply(200, app.tools(ids, (q.get("verbose") or ["0"])[0] == "1"))
                except Exception:                           # noqa: BLE001 - a failed check must not take the page down
                    return self.reply(500, {"error": "Could not check for installed tools."})
            self.reply(404, {"error": "not found"})

        def do_POST(self):
            # Read the body first, even if we are about to refuse the request: answering without reading it
            # makes the client's connection reset (WinError 10054) instead of showing our 403.
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            raw = self.rfile.read(length) if 0 < length <= MAX_BODY else b""
            if length < 0 or length > MAX_BODY:
                self.close_connection = True                # the unread rest of a huge body is not worth draining
            if not self.host_ok():
                return self.reply(403, {"error": "forbidden"})
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).netloc != self.headers.get("Host"):
                return self.reply(403, {"error": "forbidden"})
            if not secrets.compare_digest(self.headers.get("X-LP-Token") or "", app.token):
                return self.reply(403, {"error": "forbidden"})
            try:
                body = json.loads(raw or b"{}")
            except (ValueError, OSError):
                return self.reply(400, {"error": "bad request"})
            path = urlparse(self.path).path
            if not isinstance(body, dict):
                return self.reply(400, {"error": "bad request"})
            if path == "/api/install" and isinstance(body.get("id"), str):
                code, out = app.start_install(body["id"])
                return self.reply(code, out)
            if path == "/api/chat/start":
                code, out = app.chat_start(body)
                return self.reply(code, out)
            if path == "/api/chat/stop":
                return self.reply(200, app.chat.stop())
            if path == "/api/guard/check":
                app.guard_tick()
                return self.reply(200, app.guard_status())
            if path == "/api/llama/install":
                code, out = app.llama_install(body)
                return self.reply(code, out)
            if path == "/api/router/start":
                code, out = app.router_start()
                return self.reply(code, out)
            if path == "/api/compare/start":
                code, out = app.compare_start(body)
                return self.reply(code, out)
            if path == "/api/compare/stop":
                return self.reply(200, app.compare_stop())
            if path == "/api/vision/get":
                code, out = app.vision_get(body)
                return self.reply(code, out)
            if path == "/api/models/delete":
                code, out = app.delete_model(body)
                return self.reply(code, out)
            self.reply(404, {"error": "not found"})

    return Handler


class Server(ThreadingHTTPServer):
    allow_reuse_address = False         # on Windows reuse would let another program share (and read) our port

    def server_bind(self):
        # Bind only: HTTPServer.server_bind also runs socket.getfqdn(), which can take seconds on macOS, per port tried.
        super(HTTPServer, self).server_bind()
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


def serve(ms, port: int = 8765, open_browser: bool = True, initial_hash: str = "") -> int:
    """Run the page until Ctrl+C. Uses the first free port from `port` upward."""
    app = App(ms)
    server = None
    for p in range(port, port + 20):
        try:
            server = Server(("127.0.0.1", p), make_handler(app))
            break
        except OSError:
            continue
    if server is None:
        print(f"Could not open a port between {port} and {port + 19}. Try --port N.")
        return 1
    target = f"{initial_hash}" if initial_hash else ""
    url = f"http://127.0.0.1:{server.server_address[1]}/{target}"
    print(f"\n  llama-cpp-launchpad setup page: {url}\n  Only this computer can open it. Press Ctrl+C to stop.\n")
    print(f"  Guard (what the local AI does): http://127.0.0.1:{server.server_address[1]}/guard\n")
    if open_browser:
        threading.Timer(0.6, webbrowser.open, [url]).start()

    def watch():
        while True:
            try:
                app.guard_tick()
            except Exception as e:                  # noqa: BLE001 - the guard must keep running, and say why it missed
                app.guard.record("warn", "guard", f"A guard check failed: {e}")
            time.sleep(GUARD_EVERY)
    threading.Thread(target=watch, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if hasattr(app, "close"):
            app.close()                 # stops the llama-server this page started, if any
    return 0
