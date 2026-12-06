"""llama-cpp-launchpad: what to type into other programs to use the llama-server the setup page is running.

Each entry is checked against that program's own documentation (November 2026):
  - any OpenAI-compatible program: base URL http://127.0.0.1:PORT/v1. llama-server checks the key it was started with
    (--api-key; the setup page makes a new one every run and only the guard knows it), and with one model it ignores
    the "model" field; in router mode the field picks the model (llama.cpp tools/server/README.md)
  - Open WebUI: Admin Panel > Settings > Connections > OpenAI API (as README.md of this project describes)
  - Continue: config.yaml, provider llama.cpp, apiBase without /v1 (Continue docs, model-providers/more/llamacpp)
  - aider: OPENAI_API_BASE, OPENAI_API_KEY and --model openai/<name> (aider docs, llms/openai-compat)
  - OpenCode: opencode.json with a provider using @ai-sdk/openai-compatible, options.baseURL / apiKey, a models map,
    and "permission" (the Config types of @opencode-ai/sdk 1.19.6 on npm; the file name is from memory, not verified)
A command is given only when its program was found (rule 3), written for this OS's shell.

guarded: the port of the guard's audit address (guard.AuditProxy) in front of llama-server, or 0 when it is not
running. Every program gets that address (any key works there, e.g. sk-local: the guard sends llama-server's own key),
so replies and tool calls are checked. The direct address needs llama-server's own key, which is never shown.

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
    # llama-server is started with a key of its own (new every run, never shown); the guard adds it to what it passes
    # on. So the guarded address takes any key, and every program is pointed there when the guard is running.
    api = f"http://127.0.0.1:{guarded}" if guarded else base
    if guarded:
        address = (f"Address (base URL): {api}/v1 (the guarded address: every reply is checked by the guard)\n"
                   f"API key: any text, e.g. {KEY} (the guard adds llama-server's own key)\n"
                   f"Not {base}/v1: that address needs llama-server's own key, which is made new every run and is "
                   "not shown.\n")
    else:
        address = (f"Address (base URL): {base}/v1\n"
                   "API key: llama-server has a key of its own, made new every run and not shown, so this address "
                   "needs it. The guarded address (once the guard is running) takes any text, e.g. "
                   f"{KEY}: use that one.\n")
    docker = ("Open WebUI in Docker cannot reach the guarded address (the guard answers only 127.0.0.1 and localhost) "
              "and has no key for llama-server's own address, so run Open WebUI outside Docker." if guarded else
              f"Open WebUI in Docker would use http://host.docker.internal:{port}/v1, which needs llama-server's own "
              "key; start the chat from the setup page so the guarded address exists.")
    out = [
        {"id": "openai", "label": "Any program that speaks the OpenAI API", "kind": "values", "note": note,
         "text": f"{address}Model{'s' if several else ''}: {names}"},
        opencode(api, models, bool(guarded)),
        {"id": "open-webui", "label": "Open WebUI", "kind": "values",
         "note": "Then pick the model in a new chat. See the README for starting Open WebUI on port 3000. " + docker,
         "text": f"Admin Panel > Settings > Connections > OpenAI API\nURL: {api}/v1\nAPI key: {KEY}"},
        {"id": "continue", "label": "Continue (VS Code, JetBrains): config.yaml", "kind": "file",
         "note": "Add this to Continue's config.yaml (or add the model entry to the models you have).",
         "text": "name: Local llama.cpp\nversion: 0.0.1\nschema: v1\n\nmodels:\n"
                 + "".join(f"  - name: {m}\n    provider: llama.cpp\n    model: {m}\n    apiBase: {api}\n"
                           f"    apiKey: {KEY}\n" for m in (models or [first]))},
    ]
    if which("aider"):
        cmd = (f'$env:OPENAI_API_BASE="{api}/v1"; $env:OPENAI_API_KEY="{KEY}"; aider --model openai/{first}'
               if system == "Windows" else f"OPENAI_API_BASE={api}/v1 OPENAI_API_KEY={KEY} aider --model openai/{first}")
        out.append({"id": "aider", "label": "aider (in your project's folder)", "kind": "cmd", "text": cmd,
                    "note": "aider may warn that it does not know this model; that is expected."})
    else:
        out.append({"id": "aider", "label": "aider", "kind": "missing", "note": "",
                    "text": "aider was not found on this computer (looked on your PATH). Install it, then come back "
                            "here for the command."})
    return out
