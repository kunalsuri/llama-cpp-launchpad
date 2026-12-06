"""llama-cpp-launchpad: the guard. Watches what the local AI does and reports it on the Guard page (/guard).

A model file cannot act by itself: it turns text into more text. What can act is the program that runs it
(llama-server) and the programs that do what it writes (an agent such as OpenCode). So the guard watches those edges:

  network   llama-server's own sockets, every few seconds, read with the OS's tools (lsof on macOS and Linux, ss on
            Linux, netstat on Windows). Anything that leaves this computer, or listens where other computers can
            reach it, is an alert. A check that could not run is a warning that says where it looked (rule 5).
  agent     AuditProxy: a localhost address that passes requests on to llama-server unchanged and checks every reply
            and tool call against the rules in guard_rules.json. It reports; it does not edit or block replies
            (OpenCode's own permission prompts are what stop a command before it runs).
  model     the chat template stored in the model file, which llama-server puts around every prompt: checked for
            hidden instructions, web addresses and invisible characters.

What it records goes to the page and to a log file (LP_GUARD_LOG, default .launchpad-guard.log in the project). Each
log line carries a SHA-256 of the line before it, so an edited or removed line shows (verify_log). That shows
tampering; it cannot prevent someone with access to the files from rewriting the whole log.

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

ROOT = Path(__file__).resolve().parent.parent
RULES_FILE = Path(__file__).resolve().parent / "guard_rules.json"
LOG_NAME = ".launchpad-guard.log"
SEVERITIES = ("alert", "warn", "info")
LOWER = {"alert": "warn", "warn": "info", "info": "info"}    # said in a reply, not done in a tool call
WHERE = ("output", "template")
MAX_EVENTS, MAX_ACTIVITY = 500, 100
MAX_SCAN = 2_000_000              # characters of one reply that are checked
MAX_BODY = 64 * 1024 * 1024       # agents send whole files as context; anything bigger is refused
CHUNK = 65536                     # rule 9: write in small chunks
SNIPPET = 80                      # characters shown either side of a match
UPSTREAM_TIMEOUT = 3600           # a long answer on a slow computer
STATES = {"ESTAB": "ESTABLISHED", "LISTENING": "LISTEN", "UNCONN": ""}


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
    """-> (sockets of process pid, or None when no tool could tell; every place looked, hit or miss)."""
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


def scan(text: str, where: str, rules: list) -> list:
    """-> one finding per rule that matches text: {id, severity, what, match, snippet}."""
    text = (text or "")[:MAX_SCAN]
    found = []
    for r in rules:
        m = r["rx"].search(text) if where in r["where"] else None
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
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(str(tc.get("index", 0)), {"name": "", "args": ""})
                    fn = tc.get("function") or {}
                    slot["name"] += fn.get("name") or "" if isinstance(fn.get("name"), str) else ""
                    slot["args"] += fn.get("arguments") if isinstance(fn.get("arguments"), str) else ""
            if isinstance(data, dict) and isinstance(data.get("content"), str):
                texts.append(data["content"])
        except (ValueError, AttributeError, TypeError):
            continue
    return "".join(texts), list(calls.values())


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def verify_log(path) -> tuple:
    """-> (unbroken, lines checked, where it breaks). Each line holds the hash of the line before it ("prev") and
    its own ("hash", over the rest of the line), so editing or removing a line breaks the chain from there."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return True, 0, ""
    prev = ""
    for n, line in enumerate(lines, 1):
        try:
            entry = json.loads(line)
            given = entry.pop("hash")
        except (ValueError, KeyError, AttributeError):
            return False, n - 1, f"line {n} is not a guard log entry"
        if entry.get("prev") != prev or _sha256(json.dumps(entry, sort_keys=True)) != given:
            return False, n - 1, f"line {n} was changed, or a line before it was removed"
        prev = given
    return True, len(lines), ""


# --- The guard ---------------------------------------------------------------------------------------------------
class Guard:
    """What the guard has seen. All state lives here and status() is safe to call at any time."""

    def __init__(self, log_file=None, rules=None, system="", which=None, run=None):
        self.log_file = Path(log_file) if log_file else log_path()
        self.rules = load_rules() if rules is None else rules
        self._system, self.which, self.run = system, which, run
        self.lock = threading.Lock()
        self.events = collections.deque(maxlen=MAX_EVENTS)
        self.activity = collections.deque(maxlen=MAX_ACTIVITY)
        self.counts = {s: 0 for s in SEVERITIES}
        self.seen = set()                   # what was already reported, so a lasting problem is one event
        self.network, self.model, self.log_error = {}, {}, ""
        self.last_hash = self._last_hash()

    @property
    def system(self) -> str:
        return self._system() if callable(self._system) else self._system

    def _last_hash(self) -> str:
        try:
            lines = self.log_file.read_text(encoding="utf-8").splitlines()
            return json.loads(lines[-1]).get("hash", "") if lines else ""
        except (OSError, ValueError, AttributeError):
            return ""

    def record(self, severity: str, kind: str, text: str, **detail) -> dict:
        event = {"time": time.time(), "severity": severity, "kind": kind, "text": text, **detail}
        with self.lock:
            self.events.append(event)
            self.counts[severity] += 1
            entry = dict(event, prev=self.last_hash)
            entry["hash"] = _sha256(json.dumps(entry, sort_keys=True))
            try:
                with open(self.log_file, "a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, sort_keys=True) + "\n")
                self.last_hash, self.log_error = entry["hash"], ""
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

    def review(self, path: str, request: bytes, reply: bytes, streamed: bool) -> dict:
        """Check one exchange that went through the audit proxy. -> the activity entry (also kept for the page)."""
        try:
            req = json.loads(request or b"{}")
        except ValueError:
            req = {}
        model = req.get("model") if isinstance(req, dict) and isinstance(req.get("model"), str) else ""
        text, calls = (parse_stream if streamed else parse_reply)(reply)
        findings = []
        for c in calls:
            findings += [dict(f, tool=c["name"], **{"in": "tool call"}) for f in scan(f"{c['name']} {c['args']}", "output", self.rules)]
        findings += [dict(f, severity=LOWER[f["severity"]], **{"in": "reply"}) for f in scan(text, "output", self.rules)]
        act = {"time": time.time(), "path": path, "model": model, "chars": len(text),
               "tools": [{"name": c["name"], "args": c["args"][:500]} for c in calls], "findings": findings}
        with self.lock:
            self.activity.append(act)
        for f in findings:
            if f["severity"] != "info":
                where = f"a tool call ({f['tool']})" if f["in"] == "tool call" else "a reply"
                self.record(f["severity"], "agent", f"{f['what']}, in {where}.", finding=f, model=model)
        return act

    def status(self) -> dict:
        with self.lock:
            return {"events": list(self.events), "activity": list(self.activity), "counts": dict(self.counts),
                    "network": dict(self.network), "model": dict(self.model), "log": str(self.log_file),
                    "log_error": self.log_error,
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

        def read_body(self) -> tuple:
            """-> (body, complete). Read before any refusal (rule 8)."""
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                body = bytearray()
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                    if size == 0:
                        self.rfile.readline()
                        return bytes(body), True
                    if len(body) + size > MAX_BODY:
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
            if not complete:
                return self.fail(413, f"The request is larger than the guard accepts ({MAX_BODY // 1048576} MB), or unreadable.")
            headers = {k: v for k in ("Content-Type", "Accept", "Authorization") if (v := self.headers.get(k))}
            conn = http.client.HTTPConnection("127.0.0.1", proxy.upstream, timeout=UPSTREAM_TIMEOUT)
            try:
                conn.request(self.command, self.path, body=body if self.command == "POST" else None, headers=headers)
                reply = conn.getresponse()
            except (OSError, http.client.HTTPException):
                conn.close()
                return self.fail(502, f"llama-server did not answer on port {proxy.upstream} (it may have stopped).")
            kept, streamed = bytearray(), "text/event-stream" in (reply.getheader("Content-Type") or "")
            try:
                self.relay(reply, kept)
            except (OSError, http.client.HTTPException):
                pass                                        # the client went away: check what came so far
            finally:
                conn.close()
            if self.command == "POST":
                proxy.guard.review(self.path, body, bytes(kept), streamed)

        def relay(self, reply, kept: bytearray) -> None:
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
                if len(kept) < MAX_SCAN * 4:
                    kept += data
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
    {"id": "log", "text": "Every event is written to a log where each line carries a hash of the one before, so an "
                          "edited or removed line shows. That shows tampering; it cannot stop someone with access to "
                          "your files from rewriting the whole log."},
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
