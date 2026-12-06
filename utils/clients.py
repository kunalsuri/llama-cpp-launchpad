"""llama-cpp-launchpad: what to type into other programs to use the llama-server the setup page is running.

Each entry is checked against that program's own documentation (November 2026):
  - any OpenAI-compatible program: base URL http://127.0.0.1:PORT/v1. llama-server checks no key unless it was
    started with --api-key, and with one model it ignores the "model" field; in router mode the field picks the model
    (llama.cpp tools/server/README.md)
  - Open WebUI: Admin Panel > Settings > Connections > OpenAI API (as README.md of this project describes)
  - Continue: config.yaml, provider llama.cpp, apiBase without /v1 (Continue docs, model-providers/more/llamacpp)
  - aider: OPENAI_API_BASE, OPENAI_API_KEY and --model openai/<name> (aider docs, llms/openai-compat)
  - OpenCode: opencode.json with a provider using @ai-sdk/openai-compatible, options.baseURL / apiKey, a models map,
    and "permission" (the Config types of @opencode-ai/sdk 1.19.6 on npm; the file name is from memory, not verified)
A command is given only when its program was found (rule 3), written for this OS's shell.

guarded: the port of the guard's audit address (guard.AuditProxy) in front of llama-server, or 0 when it is not
running. Agents get that address, so their replies and tool calls are checked; the direct address stays available.

Python standard library only. Pure: it builds text and touches nothing.
"""
from __future__ import annotations

KEY = "sk-local"
# OpenCode's permissions: anything that acts asks first; nothing outside the project folder; no web search (a local
# model has no need of one). Reading files is left to OpenCode's default: the model is local, so what it reads only
# leaves this computer through an action, and every action asks.
OPENCODE_PERMISSION = (("edit", "ask"), ("bash", "ask"), ("webfetch", "ask"), ("websearch", "deny"),
                       ("external_directory", "deny"), ("doom_loop", "ask"))


def _js(text: str) -> str:
    """A JSON string literal (clients.py imports nothing, so no json module). Control characters, which JSON does not
    allow raw (a Unix file name may hold a newline), become \\u escapes."""
    text = str(text).replace("\\", "\\\\").replace('"', '\\"')
    return '"' + "".join(c if c >= " " else "\\u%04x" % ord(c) for c in text) + '"'


def opencode(base: str, models: list, guarded: bool) -> dict:
    first = models[0] if models else "local"
    entries = ",\n".join(f"        {_js(m)}: {{ \"name\": {_js(m)} }}" for m in (models or [first]))
    perms = ",\n".join(f"    {_js(k)}: {_js(v)}" for k, v in OPENCODE_PERMISSION)
    text = ("{\n  \"provider\": {\n    \"launchpad\": {\n      \"npm\": \"@ai-sdk/openai-compatible\",\n"
            f"      \"name\": {_js('llama.cpp on this computer' + (' (guarded)' if guarded else ''))},\n"
            f"      \"options\": {{ \"baseURL\": {_js(base + '/v1')}, \"apiKey\": {_js(KEY)} }},\n"
            f"      \"models\": {{\n{entries}\n      }}\n    }}\n  }},\n"
            f"  \"model\": {_js('launchpad/' + first)},\n  \"share\": \"disabled\",\n  \"autoupdate\": \"notify\",\n"
            f"  \"permission\": {{\n{perms}\n  }}\n}}\n")
    watched = ("Every reply and tool call goes through the guard: watch them on the Guard page." if guarded else
               "The guard is not running, so this address is not watched: start the chat from the setup page.")
    return {"id": "opencode", "label": "OpenCode (coding agent): opencode.json", "kind": "file", "text": text,
            "note": "Save as opencode.json in your project's folder. " + watched + " OpenCode asks before it edits "
                    "a file, runs a command or fetches a web page, and may not work outside the project folder: "
                    "keep those prompts on, they are what stop a bad command. OpenCode itself may still contact "
                    "its own servers (updates, its list of models); that is OpenCode, not the model."}


def snippets(port: int, models: list, system: str, which, guarded: int = 0) -> list:
    """-> [{id, label, kind: values | file | cmd | missing, text, note}] for llama-server on 127.0.0.1:port."""
    base = f"http://127.0.0.1:{port}"
    first = models[0] if models else "local"
    several = len(models) > 1
    names = ", ".join(models) if models else first
    note = ("Every request names the model it wants; llama.cpp loads it when asked." if several else
            "With one model, llama-server answers whatever model name is asked for, so any name works.")
    checked = f"\nGuarded address (checked by the guard): http://127.0.0.1:{guarded}/v1" if guarded else ""
    out = [
        {"id": "openai", "label": "Any program that speaks the OpenAI API", "kind": "values", "note": note,
         "text": f"Address (base URL): {base}/v1{checked}\nAPI key: any text, e.g. {KEY} (it is not checked)\n"
                 f"Model{'s' if several else ''}: {names}"},
        opencode(f"http://127.0.0.1:{guarded}" if guarded else base, models, bool(guarded)),
        {"id": "open-webui", "label": "Open WebUI", "kind": "values",
         "note": "Then pick the model in a new chat. See the README for starting Open WebUI on port 3000.",
         "text": f"Admin Panel > Settings > Connections > OpenAI API\nURL: {base}/v1 "
                 f"(Open WebUI in Docker: http://host.docker.internal:{port}/v1)\nAPI key: {KEY}"},
        {"id": "continue", "label": "Continue (VS Code, JetBrains): config.yaml", "kind": "file",
         "note": "Add this to Continue's config.yaml (or add the model entry to the models you have).",
         "text": "name: Local llama.cpp\nversion: 0.0.1\nschema: v1\n\nmodels:\n"
                 + "".join(f"  - name: {m}\n    provider: llama.cpp\n    model: {m}\n    apiBase: {base}\n"
                           for m in (models or [first]))},
    ]
    if which("aider"):
        cmd = (f'$env:OPENAI_API_BASE="{base}/v1"; $env:OPENAI_API_KEY="{KEY}"; aider --model openai/{first}'
               if system == "Windows" else f"OPENAI_API_BASE={base}/v1 OPENAI_API_KEY={KEY} aider --model openai/{first}")
        out.append({"id": "aider", "label": "aider (in your project's folder)", "kind": "cmd", "text": cmd,
                    "note": "aider may warn that it does not know this model; that is expected."})
    else:
        out.append({"id": "aider", "label": "aider", "kind": "missing", "note": "",
                    "text": "aider was not found on this computer (looked on your PATH). Install it, then come back "
                            "here for the command."})
    return out
