"""llama-cpp-launchpad: "Start chatting" on the setup page. Runs llama-server for one model and reports on it.

The command is the one the serve scripts run (serve.sh / serve.ps1):
    llama-server -m MODEL --port PORT [EXTRA_ARGS split on whitespace]
with PORT (default 8080) and EXTRA_ARGS read from the page server's environment when the command is built.

Rules this file keeps:
  - it only ever stops the one process it started itself (no "stop every llama-server", unlike KILL_EXISTING)
  - stopping works the same on Windows, macOS and Linux: Popen.terminate(), then Popen.kill() if it does not exit
    (TerminateProcess on Windows; no POSIX signals are named here)
  - a busy port is never taken over: it says what is using it (and where it looked) and offers the next free port
  - no command is shown or run unless llama-server was found
  - llama-server gets a password of its own every run (--api-key, only if its --help lists it); it is never shown,
    and the guard's address (guard.AuditProxy) sends it upstream, so a web page or program that finds llama-server's
    own port cannot skip the guard. A "Start chatting" run does not use --path, so no page needs that port without it.

Python standard library only. Writes nothing to disk: the server's output is kept in memory (the last lines).
"""
from __future__ import annotations

import collections
import http.client
import json
import os
import platform
import re
import secrets
import shlex
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

DEFAULT_PORT = 8080
LOG_LINES = 200
NOT_FOUND = ("llama-server was not found (looked in LLAMA_SERVER, your PATH, this project's bin folder and "
             "~/llama.cpp/build/bin), so a chat cannot be started yet.")


# --- Ports ---------------------------------------------------------------------------------------
class _BindProbe(HTTPServer):
    # Windows: SO_REUSEADDR would let us bind a port another program is listening on, so never set it there.
    # Elsewhere set it as llama-server's HTTP library does, so a port in TIME_WAIT is not reported as busy.
    allow_reuse_address = platform.system() != "Windows"

    def server_bind(self):
        # HTTPServer.server_bind also looks up the host name (socket.getfqdn), which can take seconds on macOS and
        # is done for every port tried. Binding is all this probe needs: call socketserver.TCPServer.server_bind.
        super(HTTPServer, self).server_bind()


def port_in_use(port: int) -> bool:
    """Is something listening on 127.0.0.1:port, or would llama-server fail to bind it?"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
    try:
        conn.connect()
        return True
    except OSError:
        pass
    finally:
        conn.close()
    try:
        probe = _BindProbe(("127.0.0.1", port), BaseHTTPRequestHandler)
    except OSError:
        return True
    probe.server_close()
    return False


def next_free_port(port: int) -> int:
    for p in range(port + 1, min(port + 101, 65536)):
        if not port_in_use(p):
            return p
    return 0


KEYS = {}          # port -> the --api-key of the llama-server this process started there (see ChatServer.start)
MASK = "HIDDEN"


def auth_headers(port: int) -> dict:
    """The Authorization header for the llama-server this process started on port (none when it has no key)."""
    key = KEYS.get(port)
    return {"Authorization": f"Bearer {key}"} if key else {}


def http_get(port: int, path: str, timeout: float = 1.0):
    """GET http://127.0.0.1:port/path, directly (never through a proxy) -> (status, headers, body) or None."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path, headers=auth_headers(port))
        r = conn.getresponse()
        return r.status, r, r.read(65536)
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def http_post_json(port: int, path: str, body: dict, timeout: float = 600.0):
    """POST JSON to http://127.0.0.1:port/path, directly (never through a proxy) -> (status, parsed JSON or None),
    or None when nothing answered."""
    data = json.dumps(body).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("POST", path, body=data, headers={"Content-Type": "application/json", **auth_headers(port)})
        r = conn.getresponse()
        raw = r.read()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, None
    except (OSError, http.client.HTTPException):
        return None
    finally:
        conn.close()


def http_probe(port: int) -> tuple:
    """What answers HTTP on the port? -> (description or "", what was checked, for the log)."""
    where = f"HTTP on 127.0.0.1:{port}"
    props = http_get(port, "/props")
    if props is None:
        return "", f"{where}: no answer over HTTP"
    if props[0] == 200:
        try:
            model = json.loads(props[2]).get("model_path") or ""
        except (ValueError, AttributeError):
            model = ""
        if model:
            name = re.split(r"[\\/]", model)[-1]
            return f"another llama-server (model {name})", f"{where}: a llama-server answered /props"
    server = props[1].getheader("Server") or ""
    if server:
        return f"a web server that calls itself {server}", f"{where}: answered, Server header {server!r}"
    return "a program that answers HTTP", f"{where}: answered, but did not say what it is"


def _lsof(port, which, run):
    exe = which("lsof")
    if not exe:
        return "", "lsof: not found"
    out = run([exe, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"])
    pid = re.search(r"(?m)^p(\d+)$", out)
    cmd = re.search(r"(?m)^c(.+)$", out)
    if pid and cmd:
        return f"{cmd.group(1).strip()} (process {pid.group(1)})", f"lsof: process {pid.group(1)} listens on {port}"
    return "", f"lsof: no listener on {port} that this user can see"


def _ss(port, which, run):
    exe = which("ss")
    if not exe:
        return "", "ss: not found"
    out = run([exe, "-ltnpH", f"sport = :{port}"])
    m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', out)
    if m:
        return f"{m.group(1)} (process {m.group(2)})", f"ss: process {m.group(2)} listens on {port}"
    return "", f"ss: no listener on {port} that this user can see"


def _netstat(port, which, run):
    exe = which("netstat")
    if not exe:
        return "", "netstat: not found"
    pid = ""
    for line in run([exe, "-ano", "-p", "TCP"]).splitlines():
        cols = line.split()
        if len(cols) >= 5 and cols[0].upper() == "TCP" and cols[1].endswith(f":{port}") and cols[3].upper() == "LISTENING":
            pid = cols[4]
            break
    if not pid:
        return "", f"netstat: no listener on {port}"
    tasklist = which("tasklist")
    if not tasklist:
        return f"process {pid}", f"netstat: process {pid} listens on {port}; tasklist: not found"
    m = re.match(r'\s*"([^"]+)"', run([tasklist, "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"]))
    name = m.group(1) if m else ""
    return (f"{name} (process {pid})" if name else f"process {pid}"), f"netstat: process {pid} listens on {port}"


# --- What llama-server may be told to do -----------------------------------------------------------------
# It always listens on this computer only. EXTRA_ARGS are the user's own flags and come last (so they win), which
# is why the two kinds of flag that would undo the guard rails are refused there, with the reason, never dropped:
#   - a --host other than this computer: anyone on the same network could use the model (llama-server has no
#     password unless --api-key is given). LP_ALLOW_LAN=1 allows it on purpose.
#   - flags that make llama-server fetch a model by itself (-hf..., --model-url, --docker-repo): no SHA-256 check,
#     no record on the setup page, and a network connection from the process the guard expects to stay offline.
HOST = "127.0.0.1"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
DOWNLOAD_FLAG = re.compile(r"^(-hf[a-z]*|--hf-[a-z-]+|-mu|--model-url|-mmu|--mmproj-url|-dr|--docker-repo"
                           r"|--(embd-gemma|fim-qwen-[0-9.]+b|gpt-oss-[0-9]+b|vision-gemma-[0-9]+b)-(default|spec))$")

# EXTRA_ARGS is an allowlist: a flag that is not here is refused (LP_ALLOW_ANY_ARGS=1 turns that off; the download
# refusal and the --host rule stay). Read from the real flags of llama-server b12810 (tests/fixtures/
# llama_server_help_b12810.txt): threads and CPU placement, context and batch sizes, GPU and memory, KV cache, RoPE,
# sampling, speculative decoding, chat template, reasoning, parallel slots, logging. Left out on purpose: anything
# that fetches from the network or takes a URL, opens a proxy, tools or MCP, changes the address, port, path, API
# prefix, API key, CORS or SSL, serves or writes files (--path, --media-path, --log-file, --slot-save-path, lookup
# caches), picks another model (-m, the router flags) or runs a program (--video-ffmpeg-dir). scripts/unix/serve.sh and
# scripts/win/serve.ps1 carry the same list (tests/test_harness.py checks that the three are identical).
ALLOWED_FLAGS = frozenset("""
-t --threads -tb --threads-batch -C --cpu-mask -Cr --cpu-range --cpu-strict --prio --poll -Cb --cpu-mask-batch
-Crb --cpu-range-batch --cpu-strict-batch --prio-batch --poll-batch
-c --ctx-size -n --predict --n-predict -b --batch-size -ub --ubatch-size --keep --swa-full -fa --flash-attn
--perf --no-perf -e --escape --no-escape
--rope-scaling --rope-scale --rope-freq-base --rope-freq-scale --yarn-orig-ctx --yarn-ext-factor
--yarn-attn-factor --yarn-beta-slow --yarn-beta-fast
-kvo --kv-offload -nkvo --no-kv-offload --repack -nr --no-repack --no-host -ctk --cache-type-k -ctv --cache-type-v
-lm --load-mode -lzm --lazy-mode --mmap --no-mmap --mlock --numa -dev --device
-ot --override-tensor -cmoe --cpu-moe -ncmoe --n-cpu-moe --moe-cache-mib --moe-cache-cpu-share -ncffn --n-cpu-ffn
-ngl --gpu-layers --n-gpu-layers -sm --split-mode -ts --tensor-split -mg --main-gpu
-fit --fit -fitt --fit-target -fitc --fit-ctx --check-tensors --override-kv --op-offload --no-op-offload
--lora --lora-scaled --lora-init-without-apply
--control-vector --control-vector-scaled --control-vector-layer-range
--log-disable --log-colors --log-jsonl --no-log-jsonl -v --verbose --log-verbose -lv --verbosity --log-verbosity
--log-prefix --no-log-prefix --log-timestamps --no-log-timestamps --offline
--spec-draft-type-k -ctkd --cache-type-k-draft --spec-draft-type-v -ctvd --cache-type-v-draft
--samplers -s --seed --sampler-seq --sampling-seq --ignore-eos --temp --temperature --top-k --top-p --min-p
--top-nsigma --top-n-sigma --xtc-probability --xtc-threshold --typical --typical-p --repeat-last-n
--repeat-penalty --presence-penalty --frequency-penalty --dry-multiplier --dry-base --dry-allowed-length
--dry-penalty-last-n --dry-sequence-breaker --adaptive-target --adaptive-decay --dynatemp-range --dynatemp-exp
--mirostat --mirostat-lr --mirostat-ent -l --logit-bias --grammar --grammar-file -j --json-schema -jf
--json-schema-file -bs --backend-sampling --defrag-thold
--spec-draft-threads -td --threads-draft --spec-draft-threads-batch -tbd --threads-batch-draft
--spec-draft-cpu-mask -Cd --cpu-mask-draft --spec-draft-cpu-range -Crd --cpu-range-draft
--spec-draft-cpu-strict --cpu-strict-draft --spec-draft-prio --prio-draft --spec-draft-poll --poll-draft
--spec-draft-cpu-mask-batch -Cbd --cpu-mask-batch-draft --spec-draft-cpu-strict-batch --cpu-strict-batch-draft
--spec-draft-prio-batch --prio-batch-draft --spec-draft-poll-batch --poll-batch-draft
--spec-draft-override-tensor -otd --override-tensor-draft --spec-draft-cpu-moe -cmoed --cpu-moe-draft
--spec-draft-n-cpu-moe --spec-draft-ncmoe -ncmoed --n-cpu-moe-draft --spec-draft-n-max --spec-draft-n-min
--spec-draft-n-ubatch --spec-synth-len --spec-synth-rates --spec-draft-p-split --draft-p-split --spec-draft-p-min
--draft-p-min --spec-draft-backend-sampling --no-spec-draft-backend-sampling --spec-draft-sampling
--spec-draft-device -devd --device-draft --spec-draft-ngl -ngld --gpu-layers-draft --n-gpu-layers-draft
--spec-draft-model -md --model-draft --spec-type
--spec-ngram-mod-n-min --spec-ngram-mod-n-max --spec-ngram-mod-n-match
--spec-ngram-simple-size-n --spec-ngram-simple-size-m --spec-ngram-simple-min-hits
--spec-ngram-map-k-size-n --spec-ngram-map-k-size-m --spec-ngram-map-k-min-hits
--spec-ngram-map-k4v-size-n --spec-ngram-map-k4v-size-m --spec-ngram-map-k4v-min-hits
--kv-unified-per-slot -ctxcp --ctx-checkpoints --swa-checkpoints -cms --checkpoint-min-step -cram --cache-ram
-kvu --kv-unified -no-kvu --no-kv-unified --cache-idle-slots --no-cache-idle-slots
--context-shift --no-context-shift -r --reverse-prompt -sp --special --warmup --no-warmup --spm-infill --pooling
-np --parallel -cb --cont-batching -nocb --no-cont-batching
-mm --mmproj --mmproj-auto --no-mmproj --no-mmproj-auto --mmproj-offload --no-mmproj-offload -mmdev
--mmproj-device --image-min-tokens --image-max-tokens --mtmd-batch-max-tokens --video-fps
--video-timestamp-interval -a --alias --tags --embd-normalize --host
--ui --webui --no-ui --no-webui --embedding --embeddings --rerank --reranking --chat-template-kwargs
-to --timeout --sse-ping-interval --threads-http --cache-prompt --no-cache-prompt --cache-reuse --metrics
--slots --no-slots -sps --slot-prompt-similarity --sleep-idle-seconds --tts-lang --tts-voice
--jinja --no-jinja --reasoning-format -rea --reasoning --reasoning-effort --reasoning-budget
--reasoning-budget-message --reasoning-preserve --no-reasoning-preserve --chat-template --chat-template-file
--skip-chat-parsing --no-skip-chat-parsing --prefill-assistant --no-prefill-assistant
""".split())
NUMBER = re.compile(r"^-[0-9.]")                      # "-1" after a flag is its value, not another flag


def unsafe_extra(extra: list, environ) -> str:
    """-> why these extra llama-server flags are refused, or "" when they are fine."""
    allow_lan = str(environ.get("LP_ALLOW_LAN") or "") == "1"
    allow_any = str(environ.get("LP_ALLOW_ANY_ARGS") or "") == "1"
    for i, arg in enumerate(extra):
        flag, eq, value = arg.partition("=")
        flag = "--" + flag[2:].replace("_", "-") if flag.startswith("--") else flag    # llama.cpp reads _ as -
        if DOWNLOAD_FLAG.match(flag):
            return (f"EXTRA_ARGS contains {flag}, which makes llama-server download a model by itself (no SHA-256 "
                    "check, and a network connection the guard treats as an alert). Download models with the setup "
                    "page instead, then start them from there.")
        if flag == "--host" and not allow_lan:
            value = value if eq else (extra[i + 1] if i + 1 < len(extra) else "")
            if value not in LOOPBACK_HOSTS:
                return (f"EXTRA_ARGS asks llama-server to listen on {value or '(nothing given)'}, which lets other "
                        "computers on your network use the model, with no password. Remove --host from EXTRA_ARGS, "
                        "or set LP_ALLOW_LAN=1 if you really want that.")
        if flag.startswith("-") and not NUMBER.match(flag) and flag not in ALLOWED_FLAGS and not allow_any:
            return (f"EXTRA_ARGS contains {flag}, which is not on the list of llama-server flags this launcher passes "
                    "on (speed, memory, sampling, context, chat template and similar settings). Flags that fetch "
                    "files, open a proxy or tools, or change what llama-server serves or listens on are left out. "
                    "Remove it, or set LP_ALLOW_ANY_ARGS=1 to pass any flag (downloads and a network --host stay "
                    "refused).")
    return ""


def who_uses(port: int, system: str, which, run) -> tuple:
    """-> (what is using the port, or "" if nothing could tell; every place looked, hit or miss)."""
    http_desc, looked_http = http_probe(port)
    looked = [looked_http]
    finders = [_netstat] if system == "Windows" else [_lsof] + ([_ss] if system == "Linux" else [])
    proc_desc = ""
    for find in finders:
        proc_desc, note = find(port, which, run)
        looked.append(note)
        if proc_desc:
            break
    return ", ".join(d for d in (proc_desc, http_desc) if d), looked


# --- Settings: plain-language presets that map to real llama-server flags --------------------------------
# A preset is only offered when this llama-server lists every flag it needs in its --help (rule 3). Tokens are
# about 3/4 of an English word, so 4096 tokens hold roughly 3,000 words.
PRESETS = {
    "auto": {"label": "Let llama.cpp decide", "ctx": 0,
             "text": "llama.cpp picks the context length and how much goes on the graphics card."},
    "short": {"label": "Short chats", "ctx": 4096,
              "text": "Remembers about 3,000 words of the conversation. Uses the least memory."},
    "long": {"label": "Long documents", "ctx": 32768, "type_k": "q8_0",
             "text": "Remembers about 24,000 words, so you can paste long documents. Uses much more memory; "
                     "part of it is stored at 8 bits to save space."},
    "fast": {"label": "Fastest replies", "ctx": 2048, "gpu": True,
             "text": "A short memory, and every layer of the model on the graphics card."},
}
PRESET_ORDER = ("short", "long", "fast", "auto")
FLAG_FOR = {"-c": "--ctx-size", "-ctk": "--cache-type-k", "-ngl": "--n-gpu-layers"}
CTX_MIN, CTX_MAX = 256, 1048576

# Extras that combine with any preset above (they do not change the context, so they are not presets):
#   spec:  n-gram speculative decoding. The server guesses the next tokens by looking for the same words earlier in
#          the conversation, and checks them in one go. No second model needed. It only helps when the reply copies
#          the input (rewriting, explaining or editing code, summaries that quote); it does little for open chat.
#          n-min / n-max / n-match are left at llama.cpp's own defaults. (--draft, --draft-max and --draft-min were
#          removed from llama.cpp; they are never passed.)
#   think: how long a model that thinks may think before it answers, as a token budget. "default" passes nothing
#          (llama.cpp's own default is unrestricted). Only models that think are affected.
SPEC_ARGS = ["--spec-type", "ngram-mod"]
THINK_ARGS = {"default": [], "short": ["--reasoning-budget", "1024"], "off": ["--reasoning-budget", "0"]}
THINK_ORDER = ("default", "short", "off")
# What the setup page says about them. Plain claims only: no speed-up figure, because none was measured here (the
# speed test runs llama-bench on a synthetic prompt and passes no llama-server flags, so it cannot show this).
EXTRAS_INFO = {
    "spec": {"label": "Faster replies when the answer repeats the input",
             "text": "Helps when the reply copies from what you gave the model: rewriting a text, explaining or "
                     "editing code, summaries that quote it. It does little for open conversation. It needs no "
                     "second model. How much it helps depends on what you ask, and this page does not measure it: "
                     "try it on your own task."},
    "think": {"label": "Thinking models: think less, answer sooner",
              "text": "Only for models that think before they answer (other models ignore it). A limit makes the "
                      "model stop thinking sooner, so the answer comes sooner, but it can be less careful on hard "
                      "questions.",
              "options": {"default": ("Let the model decide", "No limit is set."),
                          "short": ("Think briefly", "At most about 1,000 tokens (roughly 750 words) of thinking."),
                          "off": ("Skip thinking", "The model answers straight away.")}},
}


VALUED_FLAGS = ("--cache-type-k",)                  # flags whose "allowed values:" list is recorded as "--flag=value"


def server_flags(help_text: str) -> set:
    """The long flags a llama-server --help lists. Only the flag column is read (the leading parts of a line, split
    on wide gaps, that start with a dash: "-m,    --model FNAME      model path"), so a flag named in another
    flag's description does not count, nor does one that starts a wrapped (indented) description line. A flag that
    takes one of a listed set of values ("--spec-type none,ngram-mod, ...") also adds one "--spec-type=ngram-mod"
    entry per value, so "does this build know that value" is the same membership check as "does it know that flag".
    VALUED_FLAGS do the same from the "allowed values: f32, f16, q8_0, ..." list a recent build prints in the
    description (indented lines, wrapped at 70 columns); an older build lists none, and then only the flag is there."""
    flags, entry, text = set(), set(), []

    def take_values():
        found = re.search(r"allowed values:\s*(.*?)\s*(?:\(default|\(env:|$)", " ".join(text))
        for f in entry & set(VALUED_FLAGS) if found else ():
            flags.update(f"{f}={v.strip()}" for v in found.group(1).split(",") if v.strip())

    for line in (help_text or "").splitlines():
        if line[:1].isspace():                          # a continuation line of the current flag's description
            text.append(line.strip())
            continue
        take_values()
        entry, text = set(), []
        parts = re.split(r"\s{2,}", line.strip())
        for i, part in enumerate(parts):
            if not part.startswith("-"):
                text = parts[i:]
                break
            entry.update(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*", part))
        flags |= entry
        m = re.match(r"--spec-type\s+(\S+)", line)
        if m:                                   # the values are the first word after the flag, with or without a
            flags.update(f"--spec-type={v}" for v in m.group(1).split(",") if v)    # description on the same line
    take_values()
    return flags


def flag_values(flags: set, flag: str) -> set:
    """The values this llama-server lists for flag (see server_flags); empty when its --help lists none."""
    return {f.split("=", 1)[1] for f in flags if f.startswith(flag + "=")}


def spec_why(flags: set) -> str:
    if "--spec-type" not in flags:
        return "This llama-server does not list --spec-type in its --help (it may be an old build)."
    if "--spec-type=ngram-mod" not in flags:
        listed = sorted(f.split("=", 1)[1] for f in flags if f.startswith("--spec-type="))
        return ("This llama-server lists --spec-type but not its ngram-mod value (it lists: "
                + (", ".join(listed) or "none") + "); it may be an old build.")
    return ""


def think_why(flags: set, think: str) -> str:
    if think not in THINK_ARGS:
        return f"Unknown thinking setting {think!r}."
    if THINK_ARGS[think] and "--reasoning-budget" not in flags:
        return "This llama-server does not list --reasoning-budget in its --help (it may be an old build)."
    return ""


def extras_unavailable(flags: set) -> dict:
    """-> {"spec": why, "think": why}: "" when this llama-server can run the extra (the thinking limit is judged on
    "short", which needs the same flag as "off")."""
    return {"spec": spec_why(flags), "think": think_why(flags, "short")}


def usable_extras(flags: set, spec, think) -> tuple:
    """-> (spec, think) cut back to what this llama-server can run and what is a real choice. For remembered
    settings, which must never turn into a command this build would refuse; the page and the serve scripts both use it."""
    spec = spec is True and not spec_why(flags)
    think = think if isinstance(think, str) and think in THINK_ARGS and not think_why(flags, think) else "default"
    return spec, think


def default_preset(flags: set) -> str:
    """A build with --fit sizes the context to the memory it finds: let it. Without --fit, -c 0 means the model's
    whole trained context (often 128k tokens), so ask for a short one instead, when -c can be set at all."""
    return "short" if "--ctx-size" in flags and "--fit" not in flags else "auto"


def settings_args(preset: str, flags: set, ctx=None, gpu: bool = False, train_ctx: int = 0,
                  spec: bool = False, think: str = "default") -> tuple:
    """-> (arguments for llama-server, "") or ([], why this preset cannot run here). ctx: a context length the
    user typed, replacing the preset's. train_ctx: the model's own limit (from its header); never asked to exceed it.
    spec / think: the extras above; asking for one this llama-server does not list is refused with the reason."""
    p = PRESETS.get(preset)
    if p is None:
        return [], f"Unknown setting {preset!r}."
    if type(spec) is not bool:
        return [], "Unknown speed-up setting."
    why = think_why(flags, think) if isinstance(think, str) else "Unknown thinking setting."
    if why or (spec and spec_why(flags)):
        return [], why or spec_why(flags)
    if ctx is not None and (type(ctx) is not int or not CTX_MIN <= ctx <= CTX_MAX):
        return [], f"The context length must be a whole number from {CTX_MIN} to {CTX_MAX}."
    if p.get("gpu") and not gpu:
        return [], "This needs a graphics card that llama.cpp can use, and none was found."
    args = []
    want = ctx if ctx is not None else p["ctx"]
    if want:
        args += ["-c", str(min(want, train_ctx) if train_ctx else want)]
    if p.get("type_k"):
        args += ["-ctk", p["type_k"]]
    if p.get("gpu"):
        args += ["-ngl", "99"]
    missing = [FLAG_FOR[a] for a in args if a in FLAG_FOR and FLAG_FOR[a] not in flags]
    if missing:
        return [], f"This llama-server does not list {', '.join(missing)} in its --help (it may be an old build)."
    allowed = flag_values(flags, "--cache-type-k")
    if p.get("type_k") and allowed and p["type_k"] not in allowed:  # no list (older builds): nothing to check
        return [], (f"This llama-server does not accept {p['type_k']} for --cache-type-k; its --help lists "
                    f"{', '.join(sorted(allowed))}.")
    return args + (SPEC_ARGS if spec else []) + THINK_ARGS[think], ""


# --- The server this page runs -----------------------------------------------------------------
class ChatServer:
    """One llama-server started by the setup page. All state lives here; status() is safe to call any time."""

    def __init__(self, find_server, environ=None, system=None, which=None, run=None, help=None):
        import shutil
        from hardware import run_cmd
        self.find_server = find_server                     # -> argument list that starts llama-server, or []
        self.environ = os.environ if environ is None else environ
        self._system = system                               # "Windows" | "Darwin" | "Linux", or a function giving it
        self.which = which or shutil.which
        self.run = run or run_cmd
        self.help = help or (lambda argv: run_cmd(argv + ["--help"], 20))      # -> llama-server --help output
        self._flags = {}                                    # llama-server argv -> its flags (asked once per program)
        self.lock = threading.Lock()
        self.proc = None
        self.job = {"state": "idle"}
        self.log = collections.deque(maxlen=LOG_LINES)
        self.api_key = ""                                   # this run's --api-key ("" when none); see start()

    @property
    def system(self) -> str:
        s = self._system() if callable(self._system) else self._system
        return s or platform.system()

    # --- the command ---
    def port(self, chosen=None) -> int:
        if chosen:
            return int(chosen)
        value = str(self.environ.get("PORT") or "").strip()
        return int(value) if value.isdigit() and 0 < int(value) < 65536 else DEFAULT_PORT

    def help_flags(self) -> set:
        """The flags this llama-server lists in --help (asked once per program; none when it is not found)."""
        argv = tuple(self.find_server())
        if not argv:
            return set()
        if argv not in self._flags:
            self._flags[argv] = server_flags(self.help(list(argv)))
        return self._flags[argv]

    def command(self, model: Path, port=None, settings=None, key: str = "") -> tuple:
        """settings (from settings_args) go before EXTRA_ARGS: for a flag given twice the last wins, so flags the
        user set in the environment keep winning, as in the serve scripts. key: passed as --api-key (start() gives
        a fresh one, preview() the mask)."""
        port = self.port(port)
        model_args = ["-m", str(model)] if model is not None else []          # None: router mode (router.py)
        key_args = ["--api-key", key] if key else []
        return (list(self.find_server()) + key_args + model_args + ["--host", HOST, "--port", str(port)]
                + list(settings or []) + self.extra(), port)

    def key_wanted(self) -> bool:
        """llama-server gets its own password only when this build lists --api-key in its --help (rule 3)."""
        return "--api-key" in self.help_flags()

    def extra(self) -> list:
        return str(self.environ.get("EXTRA_ARGS") or "").split()

    def refusal(self) -> str:
        """Why EXTRA_ARGS may not be used (unsafe_extra), or "".
        Chat-server only (the serve scripts add no key): when the launcher gives llama-server its own --api-key, a
        user --api-key / --api-key-file would override it and the guard would get 401, even with LP_ALLOW_ANY_ARGS=1."""
        if self.key_wanted():
            for arg in self.extra():
                flag = arg.partition("=")[0].replace("_", "-")
                if flag in ("--api-key", "--api-key-file"):
                    return (f"EXTRA_ARGS contains {flag}, but the launcher manages llama-server's password itself "
                            "(a fresh one every run, used by the guarded address). Remove it from EXTRA_ARGS.")
        return unsafe_extra(self.extra(), self.environ)

    def shown(self, argv: list) -> str:
        """The command as text, with the value of --api-key hidden: the key is never shown."""
        argv = [MASK if i and argv[i - 1] == "--api-key" else ("--api-key=" + MASK if a.startswith("--api-key=") else a)
                for i, a in enumerate(argv)]
        return subprocess.list2cmdline(argv) if self.system == "Windows" else shlex.join(argv)

    def preview(self, model: Path, port=None, check_port: bool = True, settings=None) -> dict:
        """What Start chatting would run, and whether its port is free. Starts nothing."""
        argv, port = self.command(model, port, settings, MASK if self.find_server() and self.key_wanted() else "")
        if not self.find_server():
            return {"missing": NOT_FOUND, "port": port}
        out = {"cmd": self.shown(argv), "port": port, "busy": None}
        if self.refusal():
            out["refused"] = self.refusal()
        if check_port and port_in_use(port):
            out["busy"] = self.busy(port)
        return out

    def busy(self, port: int) -> dict:
        used_by, looked = who_uses(port, self.system, self.which, self.run)
        return {"port": port, "used_by": used_by, "looked": looked, "free_port": next_free_port(port)}

    # --- status ---
    def status(self) -> dict:
        with self.lock:
            out = dict(self.job)
            out["log"] = list(self.log)
        return out

    def _set(self, **kw) -> None:
        with self.lock:
            self.job.update(kw)

    # --- start / stop ---
    def start(self, model: Path, title: str, port=None, settings=None, ready: str = "/health") -> tuple:
        """-> (http status, body). 202 when llama-server was started (it is then "starting" until it answers).
        The slot is reserved under the lock first, so two Start requests at once cannot both launch a server."""
        with self.lock:
            state = self.job.get("state")
            if state in ("starting", "running", "reserved"):
                return 409, {"error": "A chat server is already running. Stop it first.", **self.job}
            if state == "stopping":
                return 409, {"error": "The chat server is still stopping. Try again in a moment.", **self.job}
            previous = dict(self.job)
            self.job = {"state": "reserved"}

        def release(code, body):
            with self.lock:
                self.job = previous
            return code, body
        if not self.find_server():
            return release(409, {"error": NOT_FOUND, "missing": True})
        if self.refusal():
            return release(409, {"error": self.refusal(), "refused": True})
        key = secrets.token_urlsafe(24) if self.key_wanted() else ""     # this run's password for llama-server
        argv, port = self.command(model, port, settings, key)
        if port_in_use(port):
            busy = self.busy(port)
            who = busy["used_by"] or "another program (it could not be identified)"
            free = f" Port {busy['free_port']} is free." if busy["free_port"] else ""
            return release(409, {"error": f"Port {port} is already in use by {who}.{free}", "port_busy": busy})
        env = dict(os.environ)
        libdir = str(Path(argv[0]).parent)           # release builds keep their libraries next to llama-server
        for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"):
            env[var] = libdir + (os.pathsep + env[var] if env.get(var) else "")
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    env=env, text=True, encoding="utf-8", errors="replace")
        except OSError as e:
            error = f"llama-server could not be started: {e}"
            with self.lock:
                self.job = {"state": "failed", "error": error, "cmd": self.shown(argv), "port": port, "model": title}
            return 500, {"error": error}
        with self.lock:
            self.proc = proc
            self.log.clear()
            self.api_key = key
            if key:
                KEYS[port] = key
            self.job = {"state": "starting", "cmd": self.shown(argv), "port": port, "model": title,
                        "model_path": str(model) if model is not None else "",
                        "url": f"http://127.0.0.1:{port}/", "pid": proc.pid, "started": time.time()}
        reader = threading.Thread(target=self._read, args=(proc,), daemon=True)
        reader.start()
        threading.Thread(target=self._watch, args=(proc, port, reader, ready), daemon=True).start()
        return 202, self.status()

    def _drop_key(self, port: int, proc) -> None:
        """The server `proc` is gone: forget its key (a later server on the same port gets its own). A late caller
        holding an older process changes nothing: the check and the clearing happen under one lock."""
        with self.lock:
            if proc is not self.proc:
                return
            if self.api_key and KEYS.get(port) == self.api_key:
                del KEYS[port]
            self.api_key = ""

    def _read(self, proc) -> None:
        with self.lock:
            key = self.api_key                              # hidden wherever llama-server's own output repeats it
        with proc.stdout:                                   # closed when llama-server's output ends
            for line in proc.stdout:
                with self.lock:
                    self.log.append(line.rstrip("\r\n").replace(key, MASK) if key else line.rstrip("\r\n"))

    def _watch(self, proc, port: int, reader=None, ready: str = "/health") -> None:
        while True:
            code = proc.poll()
            with self.lock:
                if proc is not self.proc:
                    return
                state = self.job.get("state")
            if code is not None:
                self._drop_key(port, proc)
                if reader is not None:
                    reader.join(10)                         # report the failure with llama-server's last words
                if state in ("starting", "running"):
                    why = ("llama-server stopped unexpectedly" if state == "running"
                           else "llama-server stopped before it was ready")
                    self._set(state="failed", exit_code=code, error=f"{why} (exit code {code}). Its output is below.")
                return
            if state == "starting":
                answer = http_get(port, ready)
                if answer and answer[0] == 200:
                    self._set(state="running")
            time.sleep(0.25)

    def stop(self) -> dict:
        """Stop the llama-server this page started, and nothing else."""
        with self.lock:
            proc = self.proc
            if proc is None or self.job.get("state") not in ("starting", "running"):
                return dict(self.job, log=list(self.log))
            self.job["state"] = "stopping"
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(10)
        self._drop_key(self.job.get("port") or 0, proc)
        self._set(state="stopped", exit_code=proc.poll())
        return self.status()
