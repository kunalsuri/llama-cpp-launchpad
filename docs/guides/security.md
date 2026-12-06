# Watch what the local AI does: the Guard

A model you download is a file of numbers. It cannot open a connection, read a file or run a command by itself: it
turns text into more text. Two programs around it can act:

- **llama-server**, the program that runs the model. It is native code and it reads the model file.
- **An agent such as OpenCode**, which reads files, edits code and runs commands *because the model asked it to*.

So the launchpad does not try to judge the model's weights (nothing can see hidden behaviour in them). It watches the
places where a model can do something, shows it on one page in your browser, and keeps a log.

## Open the Guard page

Start the setup page as usual (see [Getting started](../getting-started.md)). The terminal prints two addresses:

```
  llama-cpp-launchpad setup page: http://127.0.0.1:8765/
  Guard (what the local AI does): http://127.0.0.1:8765/guard
```

**Guard** is also in the setup page's top bar. The page updates by itself every 2 seconds. When you start a chat, the
guard starts watching that llama-server straight away.

## What it checks

| Where | What the guard does | Alerts when |
| --- | --- | --- |
| How llama-server is started | Always passes `--host 127.0.0.1`. Refuses `EXTRA_ARGS` that would undo that, or make llama-server download a model by itself (`-hf…`, `--hf-…`, `--model-url`, `--docker-repo`). Same rule in the setup page, `serve.sh` and `serve.ps1`. | Before anything starts: the chat does not start, and the reason is shown. |
| llama-server's network connections | Every 3 seconds, lists the sockets of that one process with your computer's own tools: `lsof` (macOS, Linux), `ss` (Linux), `netstat` (Windows). | A connection leaves this computer, or a socket listens where other computers can reach it. |
| The model file | Reads the chat template stored inside it (`tokenizer.chat_template…`), which llama-server puts around every conversation. Not checked: llama-server's built-in template (used when the file stores none), a template set in `EXTRA_ARGS` (`--chat-template`), and the files served by All my models. | Hidden instructions ("ignore previous instructions", "secretly"…), a web address, or invisible characters (zero-width, text-direction or Unicode tag characters). |
| Agent replies and tool calls | Gives agents a **guarded address** (the chat's port + 1, e.g. `http://127.0.0.1:8081/v1`) that passes everything to llama-server unchanged, streamed replies included, and checks each finished reply against the rules in [`utils/guard_rules.json`](../../utils/guard_rules.json). With `LP_GUARD_MODE=block` it also stops the worst tool calls (see [Block mode](#block-mode-stop-a-dangerous-tool-call)). | A tool call (or, one level lower, a reply) downloads and runs a script, touches SSH keys or saved passwords, changes startup files, decodes and runs hidden text, deletes a home folder or disk, opens a remote shell, uploads data, turns off security tools, asks for administrator rights. |

If a check cannot run, for example because `lsof` is not installed, the page shows a **warning** that names every
place it looked. It never treats "could not check" as "nothing found": a tool that reports no socket at all for
llama-server (which always has its own listening one) counts as a failed check, and the next tool is tried. A reply
longer than the guard keeps (8 MB) still reaches the program whole, with a warning that only its start was checked.
The guarded address refuses web pages from other sites (`Origin`, `Sec-Fetch-Site`); programs such as OpenCode send
neither header and are not affected.

The rules file is plain JSON, so you can read it. Each rule lists examples it must catch and near-misses it must not,
and the tests check both.

## Use OpenCode through the guard

1. Start a chat on the setup page with a coding model.
2. Open **Use it from other programs** and copy **OpenCode (coding agent): opencode.json**. While the guard runs, the
   address in it is the guarded one.
3. Save it as `opencode.json` in your project's folder, then start OpenCode there.

The generated settings:

| Setting | Value | Why |
| --- | --- | --- |
| `provider.launchpad.options.baseURL` | the guarded address | every reply and tool call is checked and shown on the Guard page |
| `permission.edit`, `bash`, `webfetch` | `ask` | OpenCode asks you before it changes a file, runs a command or fetches a page |
| `permission.external_directory` | `deny` | nothing outside the project folder |
| `permission.websearch` | `deny` | a local model has no need to search the web |
| `permission.doom_loop` | `ask` | stop a model that repeats the same action |
| `share` | `disabled` | OpenCode does not upload conversations to share them |
| `autoupdate` | `notify` | OpenCode tells you about updates instead of installing them by itself |

These keys and values come from the configuration types published with OpenCode's SDK (`@opencode-ai/sdk` 1.19.6). The
file name `opencode.json` comes from OpenCode's documentation, which could not be fetched when this was written. If
OpenCode does not pick the file up, check its documentation.

**Keep the `ask` prompts on.** By default the guard reports what it sees; it does not edit or block replies. OpenCode's
prompt is what stops a command before it runs. An alert on the Guard page tells you which prompt to answer **no**. The
optional [block mode](#block-mode-stop-a-dangerous-tool-call) adds a second stop, but it is not a replacement for the
prompts.

## Block mode: stop a dangerous tool call

By default the guard is a **log**: the reply reaches the program first, and the guard checks it afterwards. Set
`LP_GUARD_MODE=block` before you start the setup page to make it stop the worst tool calls instead:

```
LP_GUARD_MODE=block ./scripts/unix/launchpad.sh
```

On Windows, run `$env:LP_GUARD_MODE = "block"` in the same PowerShell window first. Any other value, including an
empty one, means `log`. The Guard page shows the mode in its top box.

What block mode does, for chats that go through the guarded address:

- **A reply without tool calls is passed on as before**, and a streamed one stays live: you see the words as they come.
- **A reply with tool calls is held until it is whole**, up to the size the guard keeps (8 MB). A streamed reply is
  passed on live until its first tool call appears; from there the guard holds the rest and judges it as one piece.
- **If a tool call breaks a rule of the highest severity** (`alert` in
  [`utils/guard_rules.json`](../../utils/guard_rules.json)), the tool call is **not passed on**. The program gets an
  ordinary assistant message in its place, in the form it asked for (one JSON reply, or a stream), saying that the guard
  blocked a tool call and which rule stopped it. The Guard page records a **Blocked** event, and so does the log.
- **A tool call that only matches a `warn` rule is passed on** and reported, as in log mode. So is anything a model
  only *says* in its text: the guard judges what the model asks the program to do.
- **A reply that is too long to check whole is refused**, not passed on unchecked, when it is not streamed or when a
  streamed one holds a tool call. The Guard page says so.

Block mode is a second line, not a wall. It acts only on the rules' patterns (see [Rules are hints](#rules-are-hints-not-a-barrier)),
and only on traffic through the guarded address.

### Planned, not built: ask before running

A third mode, `LP_GUARD_MODE=ask`, would hold a risky tool call and let you decide on the Guard page. It does not
exist: today `ask` is treated as `log`. Building it needs:

1. **A way for the page to answer.** The guard would keep the held reply and wait. The Guard page would show the
   command with **Allow** and **Block** buttons, and send your choice back to the setup page (with its page token, like
   **Check now**).
2. **A time limit and a default.** A person may not be looking. After a while the call must be blocked, never passed on.
3. **Streaming clients that wait.** OpenCode and similar programs would see a silent connection until you answer, so the
   guard would have to keep it alive (or answer with a blocked message and offer a retry).
4. **A record of each decision**, in the log, with who answered and when.

Until then, the `ask` prompts in OpenCode are the way to be asked before a command runs.

## Rules are hints, not a barrier

The rules in `utils/guard_rules.json` are patterns that match text. A model, or text it was told to copy, can write the
same action in a way no pattern expects: split across several tool calls, built from variables, encoded, or padded with
more than a rule's search distance. The guard narrows what slips by and makes it visible; it cannot promise that
nothing does.

Two limits are on purpose, so a huge reply cannot freeze the guard:

- A rule looks at most 200 characters past its first word (`curl … | bash` is found; the same command with 300
  characters of options in between may not be).
- Text longer than 4000 characters is read in overlapping pieces of 4000, so a command that crosses the cut is still
  found. A reply of 2 MB made of the word `curl` is checked in about a second and a half on a typical computer
  (`tests/test_guard.py` checks that it does not run away).

Treat a finding as a reason to look, and a clean page as "no known pattern seen".

## Check it yourself

You do not have to trust the Guard page. While a model runs, **Check it yourself** shows commands that use your
computer's own tools, filled in with llama-server's process number:

| System | Command |
| --- | --- |
| Linux | `ss -tunap \| grep "pid=PID,"` or `lsof -nP -a -p PID -i` |
| macOS | `lsof -nP -a -p PID -i`, or `nettop -p PID` for live traffic |
| Windows (PowerShell) | `Get-NetTCPConnection -OwningProcess PID` and `Get-NetUDPEndpoint -OwningProcess PID` |

A firewall that asks per program gives a second, independent view: OpenSnitch on Linux, LuLu or Little Snitch on macOS,
and the outbound rules of Windows Defender Firewall. This project does not install them.

The launchpad's own code is checked on every test run by `tests/test_source_audit.py`. The audit reads the source and
fails if the code connects anywhere other than `huggingface.co`, `github.com`, `api.github.com` and `127.0.0.1`, runs a
program that is not on its list, or writes outside its folders. Anyone can run it: `python tests/run.py -k test_source_audit`.

## The log

Every event is appended to `.launchpad-guard.log` in the project folder (set `LP_GUARD_LOG` to put it elsewhere). Each
line holds a SHA-256 of the line before it, and the Guard page checks the chain on every update. In plain words:

- **What the chain does catch:** accidental damage (a line cut short by a crash or a full disk, a garbled line) and a
  line that was edited, or removed from the middle. The page says which line. If the last line cannot be read, the
  guard goes on writing on a fresh line, and the page keeps reporting the log as broken at the damaged one.
- **What it does not catch:** anyone who can write the file can delete the last lines, delete the file, or write a
  whole new log with a correct chain. What is left still looks unbroken. The chain is a record, not tamper-proof.
- **What would:** a key kept outside the file (an HMAC over each line, with the key held somewhere the log's writer
  cannot change). That is not built. Until then, if you need proof, keep a copy (or the last line's `hash`)
  somewhere else.

Two setup pages running at once share the default log. Each takes an OS lock on the log (`flock` on macOS and Linux,
`msvcrt.locking` on Windows), reads the last line's hash and appends its line before letting go, so they keep one
chain. The lock only coordinates the guard's own writers: it does not stop another program from changing the file.

The log holds what the guard flagged (the rule, the matched text and a little around it) and when models started and
stopped. It does not keep your prompts or whole replies.

## What the guard cannot do

- **It cannot see inside the model.** Behaviour hidden in the weights only shows when the model acts on it.
- **It matches known patterns.** A new trick, or a harmful command written in a way no rule expects, can get past it.
- **It checks only traffic that goes through the guarded address.** A program that talks to llama-server's own port
  directly (the llama.cpp chat page in your browser, for example) is not checked.
- **It watches llama-server, not OpenCode.** OpenCode may contact its own servers (updates, its model list); that is
  OpenCode, not the model.
- **It watches the chat started from the setup page.** A model comparison (My models) and a llama-server you start
  yourself are not watched.
- **Opening llama-server to your network on purpose** (`LP_ALLOW_LAN=1` with `EXTRA_ARGS="--host 0.0.0.0"`) is
  allowed, and the guard then raises an alert for that listening socket.

Running llama-server in a container or a sandbox, so that even a bug in it cannot reach your files, is not part of the
launchpad yet.
