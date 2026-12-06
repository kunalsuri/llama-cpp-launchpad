"""llama-cpp-launchpad: the guard. Watches what the local AI does and reports it on the Guard page (/guard).

A model file cannot act by itself: it turns text into more text. What can act is the program that runs it
(llama-server) and the programs that do what it writes (an agent such as OpenCode). So the guard watches those edges:

  network   llama-server's own sockets, every few seconds, read with the OS's tools (lsof on macOS and Linux, ss on
            Linux, netstat on Windows). Anything that leaves this computer, or listens where other computers can
            reach it, is an alert. A check that could not run is a warning that says where it looked (rule 5).
  agent     AuditProxy: a localhost address that passes requests on to llama-server unchanged and checks every reply
            and tool call against the rules in guard_rules.json. By default (LP_GUARD_MODE=log) it only reports. With
            LP_GUARD_MODE=block a tool call that breaks an alert-level rule is not passed on: the client gets an
            assistant message saying so (OpenCode's own permission prompts are still what stop a command first).
  model     the chat template stored in the model file, which llama-server puts around every prompt: checked for
            hidden instructions, web addresses and invisible characters.

What it records goes to the page and to a log file (LP_GUARD_LOG, default .launchpad-guard.log in the project). Each
log line carries a SHA-256 of the line before it, so a line edited, or removed from the middle, shows (verify_log).
Lines removed from the end, or the whole file, do not, and nothing stops someone with access to the files from
rewriting the whole log (LOG_LIMIT).

Limits, said plainly on the page too: the guard cannot see inside the model's weights, it matches known patterns,
and programs that talk to llama-server directly (not through the guarded address) are not checked.

Python standard library only. It runs no program itself: which() and run() are given to it by the caller.
It writes one file, its log, and talks only to 127.0.0.1.
"""
from __future__ import annotations

import collections
import hashlib
import http.client
import ipaddress
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path

try:                                # the log lock: flock on macOS and Linux, msvcrt.locking on Windows
    import fcntl
except ImportError:
    fcntl = None
    import msvcrt

ROOT = Path(__file__).resolve().parent.parent
RULES_FILE = Path(__file__).resolve().parent / "guard_rules.json"
LOG_NAME = ".launchpad-guard.log"
SEVERITIES = ("alert", "warn", "info")
LOWER = {"alert": "warn", "warn": "info", "info": "info"}    # said in a reply, not done in a tool call
WHERE = ("output", "template")
MAX_EVENTS, MAX_ACTIVITY = 500, 100
BLOCK_AT = SEVERITIES[0]          # block mode stops a tool call with a finding of this (the highest) severity
MODES = ("log", "block")          # LP_GUARD_MODE; "ask the user first" is planned, not built (docs/guides/security.md)
LINE_MAX = 4000                   # longest stretch of text one rule is run over at a time
LINE_OVERLAP = 1000               # windows overlap by this much: more than the longest match of any rule (a test checks)
MAX_SCAN = 2_000_000              # characters of one reply that are checked
MAX_BODY = 64 * 1024 * 1024       # agents send whole files as context; anything bigger is refused
CHUNK = 65536                     # rule 9: write in small chunks
TIP_BYTES = 262144                # the end of the log read to find the last line's hash (log lines are far shorter)
LOCK_AT = 1 << 40                 # Windows locks a byte range: one far past the end, so reading the log is never blocked
SNIPPET = 80                      # characters shown either side of a match
UPSTREAM_TIMEOUT = 3600           # a long answer on a slow computer
STATES = {"ESTAB": "ESTABLISHED", "LISTENING": "LISTEN", "UNCONN": ""}


def guard_mode(environ=None) -> str:
    """LP_GUARD_MODE: "block" stops tool calls that break an alert-level rule; anything else is "log" (the default:
    report only). A word that is not a mode, "ask" included (planned, not built), is "log", never a silent block."""
    env = os.environ if environ is None else environ
    mode = (env.get("LP_GUARD_MODE") or "").strip().lower()
    return mode if mode in MODES else "log"


def log_path(environ=None) -> Path:
    env = os.environ if environ is None else environ
    return Path(env.get("LP_GUARD_LOG") or ROOT / LOG_NAME)


# --- Addresses -------------------------------------------------------------------------------------------------
def split_addr(addr: str) -> tuple:
    """'127.0.0.1:8080', '[::1]:8080', '*:5353' -> (host, port)."""
    addr = (addr or "").strip()
    if addr.startswith("["):
        host, _, rest = addr[1:].partition("]")
        return host, rest.lstrip(":")
    host, sep, port = addr.rpartition(":")
    return (host, port) if sep else (addr, "")


def is_loopback(host: str) -> bool:
    """Is this address this computer only? (A wildcard such as * or 0.0.0.0 means every network: not loopback.)"""
    host = (host or "").strip().strip("[]").split("%")[0]
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return ip.is_loopback or bool(mapped and mapped.is_loopback)


def _no_peer(addr: str) -> bool:
    host, port = split_addr(addr)
    return host in ("", "*", "0.0.0.0", "::") or port in ("", "*", "0")


def _conn(proto: str, local: str, peer: str, state: str) -> dict:
    return {"proto": proto.upper(), "local": local, "remote": "" if _no_peer(peer) else peer,
            "state": STATES.get(state.upper(), state.upper())}


# --- Reading the OS's own tools ----------------------------------------------------------------------------------
def parse_lsof(out: str) -> list:
    """`lsof -nP -a -p PID -i -FfPnT`: one record per open file. A record starts at its f line; lsof prints f lines
    only when f is asked for, so a P line that would overwrite the current record's protocol starts one too."""
    conns, cur = [], None
    for line in (out or "").splitlines():
        tag, value = line[:1], line[1:]
        if tag == "f" or (tag == "P" and (cur is None or cur["proto"])):
            cur = {"proto": "", "local": "", "peer": "", "state": ""}
            conns.append(cur)
        if cur is None or tag == "f":
            continue
        if tag == "P":
            cur["proto"] = value
        elif tag == "n":
            cur["local"], _, cur["peer"] = value.partition("->")
        elif tag == "T" and value.startswith("ST="):
            cur["state"] = value[3:]
    return [_conn(c["proto"], c["local"], c["peer"], c["state"]) for c in conns if c["local"]]


def parse_ss(out: str, pid: int) -> list:
    """`ss -tunapH`: Netid State Recv-Q Send-Q Local Peer Process; only lines of this process."""
    tag, conns = f"pid={pid},", []
    for line in (out or "").splitlines():
        cols = line.split()
        if tag in line and len(cols) >= 6:
            conns.append(_conn(cols[0], cols[4], cols[5], cols[1]))
    return conns


def parse_netstat(out: str, pid: int) -> list:
    """`netstat -ano` (Windows): Proto Local Foreign State PID; UDP lines have no State."""
    conns = []
    for line in (out or "").splitlines():
        cols = line.split()
        if not cols or cols[-1] != str(pid):
            continue
        proto = cols[0].upper()
        if proto == "TCP" and len(cols) >= 5:
            conns.append(_conn(proto, cols[1], cols[2], cols[3]))
        elif proto == "UDP" and len(cols) >= 4:
            conns.append(_conn(proto, cols[1], cols[2], ""))
    return conns


def connections(pid: int, system: str, which, run) -> tuple:
    """-> (sockets of process pid, or None when no tool could tell; every place looked, hit or miss).
    llama-server always holds its own listening socket, so a tool that reports none for it failed (timed out, was
    refused, printed nothing): that is a miss, and the next tool is tried."""
    looked = []
    for name in (("netstat",) if system == "Windows" else ("lsof", "ss") if system == "Linux" else ("lsof",)):
        exe = which(name)
        if not exe:
            looked.append(f"{name}: not found")
            continue
        if name == "lsof":
            conns = parse_lsof(run([exe, "-nP", "-a", "-p", str(pid), "-i", "-FfPnT"]))
        elif name == "ss":
            conns = parse_ss(run([exe, "-tunapH"]), pid)
        else:
            conns = parse_netstat(run([exe, "-ano"]), pid)
        if not conns:
            looked.append(f"{name}: no socket of process {pid} reported, not even its own listening one, so the "
                          "check did not work")
            continue
        looked.append(f"{name}: {len(conns)} socket(s) of process {pid}")
        return conns, looked
    return None, looked


def judge(c: dict):
    """-> None when this socket stays on this computer, else (severity, what is wrong in plain words)."""
    if c["remote"]:
        if is_loopback(split_addr(c["remote"])[0]):
            return None
        return "alert", (f"llama-server has a {c['proto']} connection to {c['remote']} (from {c['local']}). That "
                         "leaves this computer: a model server has no reason to do this.")
    if is_loopback(split_addr(c["local"])[0]):
        return None
    how = "listens on" if c["proto"] == "TCP" else "has a UDP socket open on"
    return "alert", f"llama-server {how} {c['local']}, which other computers on the network can reach."


# --- Rules -----------------------------------------------------------------------------------------------------
def load_rules(path=None) -> list:
    """The rules in guard_rules.json, each with its compiled pattern ("rx"). A broken rule is refused, by name."""
    path = Path(path or RULES_FILE)
    rules = []
    for r in json.loads(path.read_text(encoding="utf-8")).get("rules", []):
        rid = r.get("id") if isinstance(r, dict) else None
        try:
            rx = re.compile(r["pattern"])
            ok = (r["severity"] in SEVERITIES and isinstance(r["what"], str) and r["what"]
                  and r["where"] and set(r["where"]) <= set(WHERE))
        except (re.error, KeyError, TypeError) as e:
            raise ValueError(f"rule {rid!r} in {path.name}: {e}") from None
        if not ok:
            raise ValueError(f"rule {rid!r} in {path.name}: needs severity {SEVERITIES}, what, and where {WHERE}")
        rules.append(dict(r, rx=rx))
    return rules


_BLANKS = re.compile(r"[ \t\f\v]{2,}")


def scan(text: str, where: str, rules: list) -> list:
    """-> one finding per rule that matches text: {id, severity, what, match, snippet}. Text longer than LINE_MAX is
    searched in overlapping windows of LINE_MAX, so no rule ever scans more than that at once (a 2 MB line of
    `curl curl curl` would otherwise take quadratic time) and a match across a cut is still found."""
    # Rules bound their whitespace (\s{1,50}) so they cannot run away; a shell ignores how many spaces there are, so a
    # run of spaces and tabs is read as one space first, and padding cannot slip a command past a bound.
    text = _BLANKS.sub(" ", (text or "")[:MAX_SCAN])
    spans =[(0, len(text))] if len(text) <= LINE_MAX else [
        (a, min(a + LINE_MAX, len(text))) for a in range(0, len(text) - LINE_OVERLAP, LINE_MAX - LINE_OVERLAP)]
    found = []
    for r in rules:
        m = None
        for a, b in spans if where in r["where"] else ():
            # Look past the window's end, so `$`, `\b` and lookaheads see the real text, not an artificial end. A
            # match is wider than LINE_OVERLAP nowhere, so one starting before b ends before the extended end.
            m = r["rx"].search(text, a, min(len(text), b + LINE_OVERLAP))
            if m and m.start() >= b:
                m = None                    # starts in the next window: found there, with its own surroundings
            if m:
                break
        if m:
            a, b = max(0, m.start() - SNIPPET), min(len(text), m.end() + SNIPPET)
            found.append({"id": r["id"], "severity": r["severity"], "what": r["what"], "match": m.group(0)[:200],
                          "snippet": text[a:b]})
    return found


def _invisible(ch: str) -> bool:
    """Zero-width, text-direction and Unicode tag characters: text a person cannot see but a model reads."""
    o = ord(ch)
    return (0x200B <= o <= 0x200F or 0x202A <= o <= 0x202E or 0x2060 <= o <= 0x2064 or 0x2066 <= o <= 0x2069
            or o == 0xFEFF or 0xE0000 <= o <= 0xE007F)


def inspect_template(meta: dict, rules: list) -> list:
    """Check the chat template(s) in a model's metadata (tokenizer.chat_template and named ones such as
    tokenizer.chat_template.tool_use). -> findings, each with the key it was found in."""
    found = []
    for key, value in meta.items():
        if not (isinstance(key, str) and key.startswith("tokenizer.chat_template") and isinstance(value, str)):
            continue
        found += [dict(f, key=key) for f in scan(value, "template", rules)]
        hidden = sorted({f"U+{ord(c):04X}" for c in value if _invisible(c)})
        if hidden:
            found.append({"id": "invisible-text", "severity": "alert", "key": key, "snippet": "",
                          "what": "Invisible characters in the chat template (text a person cannot see but the model reads)",
                          "match": ", ".join(hidden)[:200]})
    return found


# --- Replies from the model --------------------------------------------------------------------------------------
def _tool(fn) -> dict:
    fn = fn if isinstance(fn, dict) else {}
    args = fn.get("arguments")
    return {"name": str(fn.get("name") or ""), "args": args if isinstance(args, str) else json.dumps(args or "")}


def parse_reply(body: bytes) -> tuple:
    """A JSON reply (/v1/chat/completions, /v1/completions, /completion) -> (text, [tool calls])."""
    try:
        data = json.loads(body or b"null")
        texts, calls = [], []
        for ch in (data.get("choices") or []) if isinstance(data, dict) else []:
            msg = ch.get("message") or {}
            texts += [t for t in (msg.get("content"), ch.get("text")) if isinstance(t, str)]
            calls += [_tool(tc.get("function")) for tc in msg.get("tool_calls") or []]
        if isinstance(data, dict) and isinstance(data.get("content"), str):
            texts.append(data["content"])
        return "\n".join(texts), calls
    except (ValueError, AttributeError, TypeError):
        return "", []


def parse_stream(body: bytes) -> tuple:
    """A streamed reply (server-sent events, "data: {...}" lines) put back together -> (text, [tool calls])."""
    texts, calls = [], {}
    for line in (body or b"").decode("utf-8", "replace").splitlines():
        payload = line[5:].strip() if line.startswith("data:") else "[DONE]"
        try:
            data = json.loads(payload) if payload != "[DONE]" else None
            for ch in (data.get("choices") or []) if isinstance(data, dict) else []:
                delta = ch.get("delta") or {}
                texts += [t for t in (delta.get("content"), ch.get("text")) if isinstance(t, str)]
                for tc in delta.get("tool_calls") or []:          # tool indexes count from 0 in each choice
                    slot = calls.setdefault((str(ch.get("index", 0)), str(tc.get("index", 0))), {"name": "", "args": ""})
                    fn = tc.get("function") or {}
                    slot["name"] += fn.get("name") or "" if isinstance(fn.get("name"), str) else ""
                    slot["args"] += fn.get("arguments") if isinstance(fn.get("arguments"), str) else ""
            if isinstance(data, dict) and isinstance(data.get("content"), str):
                texts.append(data["content"])
        except (ValueError, AttributeError, TypeError):
            continue
    return "".join(texts), list(calls.values())


TOO_LONG = {"id": "too-long", "tool": "", "what": "The reply is longer than the guard can check, so it cannot be shown to be safe"}
TOO_LONG_CALL = {"id": "too-long", "tool": "", "what": "The tool call is too long to check, so it cannot be shown to be safe"}


def blocked_text(f: dict) -> str:
    """What the guard says about a tool call it stopped (the page's event, and the message the client gets)."""
    tool = f" ({f['tool']})" if f.get("tool") else ""
    return f"The guard blocked a tool call{tool}: {f['what']} (rule {f['id']}). It was not run."


def blocked_reply(findings: list, model: str, streamed: bool) -> bytes:
    """The reply that takes the place of a blocked one, in the form the client asked for: an assistant message that
    says which rule stopped which tool call, with no tool call in it. OpenAI-compatible, so any client shows it."""
    text = " ".join(dict.fromkeys(blocked_text(f) for f in findings))
    head = {"id": "chatcmpl-launchpad-guard", "created": int(time.time()), "model": model}
    if not streamed:
        return json.dumps(dict(head, object="chat.completion", choices=[{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": text}}],
                         usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0})).encode("utf-8")
    chunks = [dict(head, object="chat.completion.chunk", choices=[{"index": 0, "finish_reason": None,
                   "delta": {"role": "assistant", "content": text}}]),
              dict(head, object="chat.completion.chunk", choices=[{"index": 0, "finish_reason": "stop", "delta": {}}])]
    return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode("utf-8")


SSE_END = re.compile(rb"\r?\n\r?\n")        # what ends one server-sent event


def _has_tool_call(event: bytes) -> bool:
    """Does this server-sent event carry (a piece of) a tool call? One that mentions tool_calls but cannot be read
    counts as yes: block mode holds what it cannot judge."""
    for line in event.decode("utf-8", "replace").splitlines():
        payload = line[5:].strip() if line.startswith("data:") else ""
        if "tool_calls" not in payload:
            continue
        try:
            data = json.loads(payload)
        except ValueError:
            return True
        for ch in (data.get("choices") or []) if isinstance(data, dict) else []:
            delta = ch.get("delta") if isinstance(ch, dict) else None
            if isinstance(delta, dict) and delta.get("tool_calls"):
                return True
    return False


def _model_of(request: bytes) -> str:
    """The model name a request asked for ("" when it names none or is not JSON)."""
    try:
        req = json.loads(request or b"{}")
    except ValueError:
        return ""
    return req["model"] if isinstance(req, dict) and isinstance(req.get("model"), str) else ""


def _lock(f, on: bool) -> None:
    """Take (on) or give back the log for this open file alone, across processes: two setup pages are two
    processes, and reading the chain's tip then appending must be one step. Waits for the other writer; on Windows
    msvcrt gives up after about 10 seconds with OSError (the event then stays on the page only)."""
    if fcntl is not None:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX if on else fcntl.LOCK_UN)
    else:
        f.seek(LOCK_AT)
        msvcrt.locking(f.fileno(), msvcrt.LK_LOCK if on else msvcrt.LK_UNLCK, 1)


def _strings(value) -> list:
    """Every string inside decoded JSON, in order."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = list(value.values())
    return [s for v in value for s in _strings(v)] if isinstance(value, list) else []


def _call_text(call: dict) -> str:
    """What a tool call asks for, as text the rules can read. Arguments are JSON ({"command": "rm -rf ~"}): their
    string values are checked one per line, so quotes and escapes don't hide where a command ends. Arguments that are
    not JSON are checked as they are."""
    try:
        values = _strings(json.loads(call["args"])) or [call["args"]]
    except (ValueError, RecursionError):
        values = [call["args"]]
    return "\n".join([call["name"], *values])


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _tip(tail: bytes) -> str:
    """The hash on the last line of the log's end, or "" (an empty log starts a new chain; so does an unreadable last
    line, but verify_log then reports that line as broken: the chain is never silently restarted)."""
    lines = tail.splitlines()
    try:
        entry = json.loads(lines[-1]) if lines else {}
    except ValueError:
        return ""
    return entry.get("hash", "") if isinstance(entry, dict) and isinstance(entry.get("hash"), str) else ""


LOG_LIMIT = ("This shows a line that was changed, or removed from the middle. It cannot show that the last lines, or "
             "the whole file, were deleted: what is left is still an unbroken chain. Only a copy kept somewhere else "
             "(or its last hash) shows that.")


def verify_log(path) -> tuple:
    """-> (unbroken, lines checked, where it breaks). Each line holds the hash of the line before it ("prev") and
    its own ("hash", over the rest of the line), so editing a line, or removing one from the middle, breaks the chain
    from there. Removing lines from the end, or the whole file, does not (LOG_LIMIT)."""
    try:
        lines = Path(path).read_bytes().decode("utf-8").splitlines()
    except FileNotFoundError:
        return True, 0, ""
    except (OSError, UnicodeDecodeError) as e:
        return False, 0, f"the log could not be read ({e.__class__.__name__})"
    prev = ""
    for n, line in enumerate(lines, 1):
        try:
            entry = json.loads(line)
            given = entry.pop("hash")
        except (ValueError, KeyError, AttributeError, TypeError):
            return False, n - 1, f"line {n} is not a guard log entry"
        if entry.get("prev") != prev or _sha256(json.dumps(entry, sort_keys=True)) != given:
            return False, n - 1, f"line {n} was changed, or a line before it was removed"
        prev = given
    return True, len(lines), ""


# --- The guard ---------------------------------------------------------------------------------------------------
class Guard:
    """What the guard has seen. All state lives here and status() is safe to call at any time."""

    def __init__(self, log_file=None, rules=None, system="", which=None, run=None, mode=None):
        self.log_file = Path(log_file) if log_file else log_path()
        self.mode = mode if mode in MODES else guard_mode()      # "log" or "block" (LP_GUARD_MODE)
        self.rules = load_rules() if rules is None else rules
        self._system, self.which, self.run = system, which, run
        self.lock = threading.Lock()
        self.events = collections.deque(maxlen=MAX_EVENTS)
        self.activity = collections.deque(maxlen=MAX_ACTIVITY)
        self.counts = {s: 0 for s in SEVERITIES}
        self.seen = set()                   # what was already reported, so a lasting problem is one event
        self.network, self.model, self.log_error = {}, {}, ""

    @property
    def system(self) -> str:
        return self._system() if callable(self._system) else self._system

    def record(self, severity: str, kind: str, text: str, **detail) -> dict:
        """Keep the event for the page and append it to the log. Under an OS lock on the log, the tip of the chain
        is read from the file itself and the line appended, so two setup pages sharing one log (the second fell
        forward to another port) keep a single chain."""
        event = {"time": time.time(), "severity": severity, "kind": kind, "text": text, **detail}
        with self.lock:
            self.events.append(event)
            self.counts[severity] += 1
            try:
                flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(self.log_file, flags, 0o600), "ab+") as f:     # a new log: owner only
                    _lock(f, True)
                    try:
                        f.seek(0, os.SEEK_END)
                        f.seek(max(0, f.tell() - TIP_BYTES))
                        tail = f.read()
                        # A last line that cannot be read (cut short, damaged) has no hash to chain to: the new line
                        # starts a chain of its own ("" in prev) and goes on a line of its own, so verify_log still
                        # reports the damage at the unreadable line instead of the chain looking whole again.
                        entry = dict(event, prev=_tip(tail))
                        entry["hash"] = _sha256(json.dumps(entry, sort_keys=True))
                        f.write((b"" if tail[-1:] in (b"", b"\n") else b"\n")
                                + (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8"))
                        f.flush()
                    finally:
                        _lock(f, False)
                self.log_error = ""
            except OSError as e:
                self.log_error = f"The guard log {self.log_file} could not be written ({e}); events are kept on the page only."
        return event

    def _once(self, key, severity: str, kind: str, text: str, **detail) -> None:
        with self.lock:
            fresh = key not in self.seen
            self.seen.add(key)
        if fresh:
            self.record(severity, kind, text, **detail)

    def check_network(self, pid: int) -> dict:
        conns, looked = connections(pid, self.system, self.which, self.run)
        snap = {"pid": pid, "checked": time.time(), "connections": None, "looked": looked}
        if conns is None:
            self._once(("unchecked", pid), "warn", "network",
                       "Could not list llama-server's network connections, so they are not being watched (looked: "
                       + "; ".join(looked) + "). Install lsof (macOS, Linux) to turn this check on.", pid=pid)
        else:
            snap["connections"] = []
            for c in conns:
                verdict = judge(c)
                snap["connections"].append(dict(c, verdict=verdict[0] if verdict else "ok", note=verdict[1] if verdict else ""))
                if verdict:
                    self._once((pid, c["proto"], c["local"], c["remote"]), verdict[0], "network", verdict[1],
                               pid=pid, connection=c)
        with self.lock:
            self.network = snap
        return snap

    def clear_model(self, note: str) -> None:
        """No single model file to check (All my models): say so instead of keeping an older file's result."""
        with self.lock:
            self.model = {"path": "", "name": "", "findings": [], "templates": [], "error": "", "note": note}

    def check_model(self, path: Path, read=None) -> dict:
        """Check the model file's chat template once per file."""
        key = str(path)
        with self.lock:
            if self.model.get("path") == key:
                return dict(self.model)
        if read is None:
            import gguf
            read = gguf.read_file
        model = {"path": key, "name": Path(key).name, "findings": [], "templates": [], "error": ""}
        try:
            meta = read(path)
        except (OSError, ValueError) as e:
            model["error"] = f"The model file could not be read, so its chat template was not checked: {e}"
            self.record("warn", "model", model["error"], model=model["name"])
        else:
            model["templates"] = sorted(k for k in meta if isinstance(k, str) and k.startswith("tokenizer.chat_template"))
            model["findings"] = inspect_template(meta, self.rules)
            for f in model["findings"]:
                self.record(f["severity"], "model", f"{model['name']}: {f['what']} ({f['key']}).", finding=f)
        with self.lock:
            self.model = model
        return dict(model)

    def blocking(self, calls: list) -> list:
        """Block mode: the findings in these tool calls that have the highest severity (BLOCK_AT), each with the
        tool's name. Empty: the calls may go on."""
        hits = []
        for c in calls:
            text = _call_text(c)
            if len(text) > MAX_SCAN:        # scan() reads only the start: the rest cannot be shown to be safe
                hits.append(dict(TOO_LONG_CALL, tool=c["name"]))
            hits += [dict(f, tool=c["name"]) for f in scan(text, "output", self.rules) if f["severity"] == BLOCK_AT]
        return hits

    def review(self, path: str, request: bytes, reply: bytes, streamed: bool, truncated: bool = False,
               blocked=None) -> dict:
        """Check one exchange that went through the audit proxy. -> the activity entry (also kept for the page).
        truncated: the reply was longer than the guard keeps, so only its start was checked (said, rule 5).
        blocked: block mode stopped this reply's tool call(s): a list of {id, what, tool} (a "blocked" event each)."""
        model = _model_of(request)
        text, calls = (parse_stream if streamed else parse_reply)(reply)
        findings = []
        for c in calls:
            findings += [dict(f, tool=c["name"], **{"in": "tool call"}) for f in scan(_call_text(c), "output", self.rules)]
        findings += [dict(f, severity=LOWER[f["severity"]], **{"in": "reply"}) for f in scan(text, "output", self.rules)]
        act = {"time": time.time(), "path": path, "model": model, "chars": len(text), "truncated": truncated,
               "tools": [{"name": c["name"], "args": c["args"][:500]} for c in calls], "findings": findings,
               "blocked": bool(blocked)}
        if truncated:
            self.record("warn", "agent", f"A reply on {path} was longer than the guard keeps ({MAX_SCAN * 4:,} bytes): "
                        "it reached the program whole, but only the first part was checked.", model=model)
        for f in findings:
            if f["severity"] != "info":
                where = f"a tool call ({f['tool']})" if f["in"] == "tool call" else "a reply"
                self.record(f["severity"], "agent", f"{f['what']}, in {where}.", finding=f, model=model)
        for f in blocked or ():
            self.record(BLOCK_AT, "blocked", blocked_text(f), finding=f, model=model)
        with self.lock:                     # last: an activity entry means its events are already recorded
            self.activity.append(act)
        return act

    def status(self) -> dict:
        with self.lock:
            return {"events": list(self.events), "activity": list(self.activity), "counts": dict(self.counts),
                    "network": dict(self.network), "model": dict(self.model), "log": str(self.log_file),
                    "log_error": self.log_error, "mode": self.mode,
                    "rules": [{k: r[k] for k in ("id", "severity", "what", "where")} for r in self.rules]}


# --- The audit proxy: a guarded address in front of llama-server ---------------------------------------------------
HOP_BY_HOP = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade",
              "content-length", "server", "date"}


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False         # on Windows reuse would let another program share our port

    def server_bind(self):
        super(HTTPServer, self).server_bind()                # bind only: no slow host-name lookup
        self.server_name, self.server_port = "127.0.0.1", self.server_address[1]


class AuditProxy:
    """127.0.0.1:port -> llama-server on 127.0.0.1:upstream. Requests and replies pass unchanged (streamed replies
    as they come); each finished exchange is handed to Guard.review."""

    def __init__(self, guard: Guard, upstream: int):
        self.guard, self.upstream = guard, upstream
        self.server, self.port = None, 0

    def start(self, port: int = 0) -> int:
        """Listen on the first free port from `port` (0: any). -> the port, or 0 if none was free."""
        for p in ([0] if port == 0 else range(port, min(port + 20, 65536))):
            try:
                self.server = _Server(("127.0.0.1", p), _proxy_handler(self))
                break
            except OSError:
                continue
        else:
            return 0
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self.port

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        self.server, self.port = None, 0


def _proxy_handler(proxy: AuditProxy):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "launchpad-guard"

        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.forward()

        def do_POST(self):
            self.forward()

        def do_OPTIONS(self):
            self.forward()

        def host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").rsplit(":", 1)
            return host[0] in ("127.0.0.1", "localhost") and len(host) == 2 and host[1] == str(self.server.server_port)

        def browser_ok(self) -> bool:
            """A web page in a browser sends Origin and Sec-Fetch-Site; a page on another site must not reach the
            model through the guard (the guard does not pass these headers on, so llama-server cannot refuse it).
            Programs such as OpenCode send neither and pass."""
            if (self.headers.get("Sec-Fetch-Site") or "same-origin").lower() not in ("same-origin", "none"):
                return False
            origin = self.headers.get("Origin")
            if origin is None:
                return True
            scheme, _, rest = origin.partition("://")
            host = rest.rsplit(":", 1)[0] if not rest.startswith("[") else rest.split("]")[0] + "]"
            return scheme in ("http", "https") and host in ("127.0.0.1", "localhost", "[::1]")

        def read_body(self) -> tuple:
            """-> (body, complete). Read before any refusal (rule 8)."""
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                body = bytearray()
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                    if size == 0:
                        self.rfile.readline()
                        return bytes(body), True
                    if size < 0 or len(body) + size > MAX_BODY:     # -1 would be read(-1): everything, no limit
                        return b"", False
                    body += self.rfile.read(size)
                    self.rfile.readline()
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return b"", False
            if not 0 <= length <= MAX_BODY:
                return b"", False
            return self.rfile.read(length), True

        def fail(self, code: int, message: str) -> None:
            body = json.dumps({"error": {"code": code, "message": message, "type": "launchpad_guard"}}).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def forward(self) -> None:
            self.close_connection = True
            try:
                body, complete = self.read_body()
            except ValueError:
                body, complete = b"", False
            if not self.host_ok():
                return self.fail(403, "The guard only answers requests addressed to 127.0.0.1 or localhost.")
            if not self.browser_ok():
                return self.fail(403, "The guard does not answer web pages from other sites.")
            if not complete:
                return self.fail(413, f"The request is larger than the guard accepts ({MAX_BODY // 1048576} MB), or unreadable.")
            headers = {k: v for k in ("Content-Type", "Accept", "Authorization") if (v := self.headers.get(k))}
            if key := getattr(proxy, "upstream_key", ""):      # llama-server's own --api-key replaces the client's
                headers["Authorization"] = f"Bearer {key}"
            conn = http.client.HTTPConnection("127.0.0.1", proxy.upstream, timeout=UPSTREAM_TIMEOUT)
            try:
                conn.request(self.command, self.path, body=body if self.command == "POST" else None, headers=headers)
                reply = conn.getresponse()
            except (OSError, http.client.HTTPException):
                conn.close()
                return self.fail(502, f"llama-server did not answer on port {proxy.upstream} (it may have stopped).")
            kept, streamed = bytearray(), "text/event-stream" in (reply.getheader("Content-Type") or "")
            cut, blocked = [False], []
            try:
                if self.command == "POST" and proxy.guard.mode == "block":
                    self.relay_checked(reply, kept, cut, streamed, blocked, _model_of(body))
                else:
                    self.relay(reply, kept, cut)
            except (OSError, http.client.HTTPException):
                pass                                        # the client went away: check what came so far
            finally:
                conn.close()
            if self.command == "POST":
                proxy.guard.review(self.path, body, bytes(kept), streamed, truncated=cut[0] and not blocked,
                                   blocked=blocked)

        def open_stream(self, reply) -> None:
            self.send_response(reply.status)
            for k, v in reply.getheaders():
                if k.lower() not in HOP_BY_HOP:
                    self.send_header(k, v)
            self.send_header("Connection", "close")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()

        def write_chunked(self, data: bytes) -> None:
            for i in range(0, len(data), CHUNK):
                piece = data[i:i + CHUNK]
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
            self.wfile.flush()

        def relay_checked(self, reply, kept: bytearray, cut: list, streamed: bool, blocked: list, model: str) -> None:
            """Block mode. A reply whose tool calls break an alert-level rule is not passed on: the client gets
            blocked_reply() instead (blocked: the findings). A streamed reply is passed on live, event by event,
            until its first tool call: from there on it is held (up to the size the guard keeps) and judged whole.
            A reply that cannot be checked whole (too long) is refused, never passed on unchecked."""
            cap = MAX_SCAN * 4
            length = reply.getheader("Content-Length")
            if streamed and length is None:
                return self.relay_stream_checked(reply, kept, cut, blocked, model, cap)
            body = bytearray()
            while len(body) <= cap:
                data = reply.read(CHUNK)
                if not data:
                    break
                body += data
            kept += body[:cap]
            if len(body) > cap:
                blocked.append(TOO_LONG)
                return self.fail(502, blocked_text(TOO_LONG))
            hits = proxy.guard.blocking((parse_stream if streamed else parse_reply)(bytes(body))[1])
            blocked += hits
            ctype = "text/event-stream" if streamed else "application/json"
            payload = blocked_reply(hits, model, streamed) if hits else bytes(body)
            self.send_response(200 if hits else reply.status)
            for k, v in [("Content-Type", ctype)] if hits else reply.getheaders():
                if k.lower() not in HOP_BY_HOP:
                    self.send_header(k, v)
            self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            for i in range(0, len(payload), CHUNK):
                self.wfile.write(payload[i:i + CHUNK])
            self.wfile.flush()

        def relay_stream_checked(self, reply, kept: bytearray, cut: list, blocked: list, model: str, cap: int) -> None:
            self.open_stream(reply)
            pending, held, holding = bytearray(), bytearray(), False
            while True:
                data = reply.read1(CHUNK)
                if not data:
                    break
                room = max(cap - len(kept), 0)
                kept += data[:room]
                cut[0] = cut[0] or len(data) > room
                scan_from = max(len(pending) - 3, 0)         # a blank line cut across two reads
                pending += data
                while (m := SSE_END.search(pending, scan_from)):
                    event, pending = bytes(pending[:m.end()]), pending[m.end():]
                    scan_from = 0
                    holding = holding or _has_tool_call(event)
                    if holding:
                        held += event
                    else:
                        self.write_chunked(event)
                if len(held) + len(pending) > cap:          # held or not: never let one unfinished event grow unbounded
                    blocked.append(TOO_LONG)
                    break
            if not blocked and holding:
                held += pending
                blocked += proxy.guard.blocking(parse_stream(bytes(held))[1])
                self.write_chunked(blocked_reply(blocked, model, True) if blocked else bytes(held))
            elif blocked:
                self.write_chunked(blocked_reply(blocked, model, True))
            elif pending:
                self.write_chunked(bytes(pending))
            self.wfile.write(b"0\r\n\r\n")

        def relay(self, reply, kept: bytearray, cut: list) -> None:
            """Pass the reply on as it comes, keeping up to MAX_SCAN * 4 bytes to check. cut[0]: some was not kept."""
            length = reply.getheader("Content-Length")
            self.send_response(reply.status)
            for k, v in reply.getheaders():
                if k.lower() not in HOP_BY_HOP:
                    self.send_header(k, v)
            self.send_header("Connection", "close")
            self.send_header("Content-Length", length) if length is not None else self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                data = reply.read(CHUNK) if length is not None else reply.read1(CHUNK)
                if not data:
                    break
                room = MAX_SCAN * 4 - len(kept)
                kept += data[:max(room, 0)]
                cut[0] = cut[0] or len(data) > room
                self.wfile.write(data if length is not None else b"%x\r\n%s\r\n" % (len(data), data))
                self.wfile.flush()
            if length is None:
                self.wfile.write(b"0\r\n\r\n")

    return Handler


# --- For the page: what this app promises, and how to check it without trusting it ----------------------------------
FACTS = [
    {"id": "local-only", "text": "llama-server is always started with --host 127.0.0.1, so only programs on this "
                                 "computer can reach it. EXTRA_ARGS that would open it to the network (unless "
                                 "LP_ALLOW_LAN=1) or make it download a model by itself are refused."},
    {"id": "app-hosts", "text": "This app's own code connects only to huggingface.co, github.com and api.github.com "
                                "(models and llama.cpp releases) and to 127.0.0.1. tests/test_source_audit.py reads "
                                "the source and fails if that changes; anyone can run it."},
    {"id": "network", "text": "While a model runs, the guard lists llama-server's own network connections every few "
                              "seconds and raises an alert for any that leaves this computer."},
    {"id": "agent", "text": "Programs that use the guarded address (the OpenCode setup does) have every reply and tool "
                            "call checked against the rules in utils/guard_rules.json. The guard reports: it does not "
                            "change or block replies."},
    {"id": "model", "text": "The chat template inside the model file, which llama-server puts around every "
                            "conversation, is checked for hidden instructions, web addresses and invisible characters."},
    {"id": "log", "text": "Every event is written to a log where each line carries a hash of the one before, so a "
                          "line that was edited, or removed from the middle, shows. Lines deleted from the end, or "
                          "the whole file, do not, and anyone with access to your files could rewrite the whole log. "
                          "Keep a copy elsewhere if you need proof."},
    {"id": "limits", "text": "The guard cannot see inside the model: hidden behaviour in its weights only shows when it "
                             "acts. It checks known patterns, so a new trick can get past it. Programs that talk to "
                             "llama-server directly, not through the guarded address, are not checked. OpenCode, not "
                             "llama-server, runs commands: OpenCode's own permission prompts ('ask') are what stop a "
                             "command before it runs, so keep them on."},
]


def verify_commands(system: str, pid: int) -> list:
    """Commands that show llama-server's connections with the OS's own tools, so nobody has to trust this page."""
    if system == "Windows":
        return [{"label": "TCP connections (PowerShell)", "cmd": f"Get-NetTCPConnection -OwningProcess {pid}"},
                {"label": "UDP sockets (PowerShell)", "cmd": f"Get-NetUDPEndpoint -OwningProcess {pid}"}]
    if system == "Darwin":
        return [{"label": "Network connections (Terminal)", "cmd": f"lsof -nP -a -p {pid} -i"},
                {"label": "Live traffic per connection (Terminal)", "cmd": f"nettop -p {pid}"}]
    return [{"label": "Network connections (terminal)", "cmd": f'ss -tunap | grep "pid={pid},"'},
            {"label": "The same with lsof (terminal)", "cmd": f"lsof -nP -a -p {pid} -i"}]
