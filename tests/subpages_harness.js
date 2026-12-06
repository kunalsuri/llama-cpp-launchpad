// Runs the real <script> of ui/tasks/index.html and ui/translation/index.html against a minimal fake DOM,
// fake fetch, and fake localStorage, printing one JSON line per scenario: {"name", "ok", "detail"}.
// Driven by tests/test_ui_server.py (TestPageScript). Usage: node tests/subpages_harness.js ui
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");

class El {
  constructor(tag = "div", id = "", hidden = false, className = "", attrs = {}) {
    this.tagName = tag.toUpperCase();
    this.id = id;
    this.hidden = hidden;
    this.disabled = false;
    this.className = className;
    this._text = "";
    this.innerHTML = "";
    this.value = "";
    this.placeholder = "";
    this.title = "";
    this.style = {};
    this.scrollHeight = 40;
    this.scrollTop = 0;
    this.children = [];
    this.attrs = Object.assign({}, attrs);
    this.handlers = {};
    this.onclick = null;
    this.onchange = null;
    this.oninput = null;
    this.classList = {
      add: (...c) => { const s = new Set(this.className.split(/\s+/).filter(Boolean)); c.forEach((x) => s.add(x)); this.className = [...s].join(" "); },
      remove: (...c) => { this.className = this.className.split(/\s+/).filter((x) => x && !c.includes(x)).join(" "); },
      toggle: (c, on) => { const has = this.classList.contains(c); const want = on === undefined ? !has : !!on; (want ? this.classList.add : this.classList.remove)(c); return want; },
      contains: (c) => this.className.split(/\s+/).filter(Boolean).includes(c),
    };
  }
  // Like the DOM: assigning textContent throws away every child node. A <select> loses its options, so its
  // value is empty until the next <option> is appended (which then becomes the selected one).
  get textContent() { return this._text; }
  set textContent(v) {
    this._text = String(v);
    this.children = [];
    if (this.tagName === "SELECT") this.value = "";
  }
  appendChild(child) {
    this.children.push(child);
    if (child && child.tagName === "OPTION" && !this.value) this.value = child.value;
    return child;
  }
  addEventListener(ev, fn) { (this.handlers[ev] = this.handlers[ev] || []).push(fn); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  querySelectorAll(sel) {
    const out = [];
    const walk = (n) => {
      for (const c of n.children || []) {
        if (sel === "button" && c.tagName === "BUTTON") out.push(c);
        else if (sel === ".answer" && c.classList && c.classList.contains("answer")) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
  contains(target) {
    if (target === this) return true;
    return (this.children || []).some((c) => c && c.contains && c.contains(target));
  }
  focus() {}
  click() { if (this.onclick) this.onclick({ currentTarget: this, stopPropagation() {}, preventDefault() {} }); }
}

function sseResponse(pieces) {
  const enc = new TextEncoder();
  const bodyText = pieces.map((p) => `data: ${JSON.stringify({ choices: [{ delta: { content: p } }] })}\n\n`).join("")
    + `data: ${JSON.stringify({ choices: [], usage: { completion_tokens: pieces.length } })}\n\ndata: [DONE]\n\n`;
  let read = false;
  return {
    ok: true,
    status: 200,
    body: {
      getReader() {
        return {
          async read() {
            if (read) return { done: true, value: undefined };
            read = true;
            return { done: false, value: enc.encode(bodyText) };
          },
        };
      },
    },
  };
}

function loadSubpage(htmlPath, { modelsBody = { data: [{ id: "/models/Qwen3-4B-Q4_K_M.gguf" }] }, replyPieces = ["OK."], blockStorage = false } = {}) {
  const html = fs.readFileSync(htmlPath, "utf8");
  const script = html.slice(html.indexOf("<script>") + 8, html.indexOf("</script>"));
  const els = new Map();
  const root = new El("body", "body");
  for (const m of html.matchAll(/<(\w+)([^>]*)>/g)) {
    const tag = m[1].toLowerCase();
    const attrsRaw = m[2];
    const idm = /\bid="([^"]+)"/.exec(attrsRaw);
    const clsm = /\bclass="([^"]*)"/.exec(attrsRaw);
    const dtm = /\bdata-task="([^"]+)"/.exec(attrsRaw);
    const dfm = /\bdata-form="([^"]+)"/.exec(attrsRaw);
    const attrs = {};
    if (dtm) attrs["data-task"] = dtm[1];
    if (dfm) attrs["data-form"] = dfm[1];
    const el = new El(tag, idm ? idm[1] : "", /\bhidden\b/.test(attrsRaw), clsm ? clsm[1] : "", attrs);
    if (idm) els.set(idm[1], el);
    root.appendChild(el);
  }
  const tasksGroup = els.get("tasks");
  if (tasksGroup) {
    for (const m of html.matchAll(/<button[^>]*data-task="([^"]+)"[^>]*>/g)) {
      const b = new El("button", "", false, "", { "data-task": m[1], "aria-pressed": m[1] === "summarize" ? "true" : "false" });
      tasksGroup.appendChild(b);
    }
  }
  const fform = els.get("fform");
  if (fform) {
    for (const m of html.matchAll(/<button[^>]*data-form="([^"]+)"[^>]*>/g)) {
      const b = new El("button", "", false, "", { "data-form": m[1], "aria-pressed": m[1] === "vous" ? "true" : "false" });
      fform.appendChild(b);
    }
  }
  const store = new Map();
  const sent = [];
  const docHandlers = {};
  const localStorage = {
    getItem(k) { if (blockStorage) throw new Error("SecurityError"); return store.has(k) ? store.get(k) : null; },
    setItem(k, v) { if (blockStorage) throw new Error("SecurityError"); store.set(k, String(v)); },
  };
  const ctx = {
    document: {
      getElementById: (id) => els.get(id) || null,
      querySelectorAll: (sel) => {
        if (sel === "#tasks button" && tasksGroup) return tasksGroup.children;
        if (sel === ".answer") return root.querySelectorAll(".answer");
        return [];
      },
      createElement: (tag) => new El(tag),
      addEventListener: (ev, fn) => { (docHandlers[ev] = docHandlers[ev] || []).push(fn); },
    },
    window: { addEventListener() {}, innerHeight: 900 },
    navigator: { clipboard: { writeText: async () => {} } },
    localStorage,
    AbortController: global.AbortController,
    TextDecoder: global.TextDecoder,
    performance: { now: () => 1000 },
    FileReader: function () {},
    setTimeout: () => 1,
    fetch: async (url, opts) => {
      if (url === "/v1/models") return { ok: true, json: async () => modelsBody };
      if (url === "/v1/chat/completions") {
        sent.push(JSON.parse(opts.body));
        return sseResponse(replyPieces);
      }
      return { ok: false, status: 404, text: async () => "not found" };
    },
    console,
  };
  vm.createContext(ctx);
  vm.runInContext(script, ctx);
  const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };
  return { els, sent, store, tasksGroup, fform, settle, docHandlers };
}

const results = [];
async function check(name, fn) {
  try {
    const err = await fn();
    results.push({ name, ok: !err, detail: err || "" });
  } catch (e) {
    results.push({ name, ok: false, detail: String((e && e.stack) || e) });
  }
}

(async () => {
  const uiDir = process.argv[2];
  const tasksPath = path.join(uiDir, "tasks", "index.html");
  const transPath = path.join(uiDir, "translation", "index.html");

  await check("tasks: loads model name and defaults to summarize", async () => {
    const p = loadSubpage(tasksPath);
    await p.settle();
    if (p.els.get("model").textContent !== "Qwen3-4B-Q4_K_M") return "model badge: " + p.els.get("model").textContent;
    if (p.els.get("option").value !== "short") return "default option: " + p.els.get("option").value;
  });

  await check("tasks: switching to explain sets code mode and builds code prompt", async () => {
    const p = loadSubpage(tasksPath, { replyPieces: ["Explained."] });
    await p.settle();
    p.tasksGroup.children[1].click();
    if (!p.els.get("form").classList.contains("code")) return "form missing code class";
    const sel = p.els.get("option");
    if (sel.children.length !== 2) return "explain should offer 2 options, got " + sel.children.length;
    if (sel.value !== "beginner") return "explain should select beginner, got " + sel.value;
    p.els.get("text").value = "print(1)";
    await p.els.get("form").handlers.submit[0]({ preventDefault() {} });
    await p.settle();
    if (!p.sent.length) return "no completion request sent";
    const userMsg = p.sent[0].messages[1].content;
    if (!p.sent[0].messages[0].content.includes("new to programming")) return "system prompt for beginner: " + p.sent[0].messages[0].content;
    if (!userMsg.includes("Explain this code") || !userMsg.includes("print(1)")) return "user prompt: " + userMsg;
    if (p.els.get("output").textContent !== "Explained.") return "output: " + p.els.get("output").textContent;
    if (!p.store.get("lp.tasks.history.v1")) return "history not saved";
  });

  await check("tasks: rejects files over 1 MB without replacing text", async () => {
    const p = loadSubpage(tasksPath);
    await p.settle();
    p.els.get("text").value = "keep";
    p.els.get("file").handlers.change[0].call({ files: [{ name: "huge.txt", size: 2 * 1024 * 1024 }], value: "huge.txt" });
    if (p.els.get("text").value !== "keep") return "text overwritten";
    if (!p.els.get("file-status").textContent.includes("limit is 1 MB")) return "status: " + p.els.get("file-status").textContent;
  });

  await check("tasks: blocked localStorage warns and still renders output", async () => {
    const p = loadSubpage(tasksPath, { blockStorage: true, replyPieces: ["Done."] });
    await p.settle();
    if (!p.els.get("history-note").textContent.includes("not saving history")) return "note: " + p.els.get("history-note").textContent;
    p.els.get("text").value = "hello";
    await p.els.get("form").handlers.submit[0]({ preventDefault() {} });
    await p.settle();
    if (p.els.get("output").textContent !== "Done.") return "output: " + p.els.get("output").textContent;
  });

  await check("translation: loads model name and defaults to English -> French (vous)", async () => {
    const p = loadSubpage(transPath);
    await p.settle();
    if (p.els.get("model").textContent !== "Qwen3-4B-Q4_K_M") return "model: " + p.els.get("model").textContent;
    if (p.els.get("from").value !== "English" || p.els.get("to").value !== "French") return "langs mismatch";
    if (p.els.get("fform").hidden) return "French form toggle should be visible";
  });

  await check("translation: swap languages hides vous/tu and handles Detect language", async () => {
    const p = loadSubpage(transPath);
    await p.settle();
    p.els.get("swap").click();
    if (p.els.get("from").value !== "French" || p.els.get("to").value !== "English") return "swap failed";
    if (!p.els.get("fform").hidden) return "fform should hide for English";
    p.els.get("from").value = "Detect language";
    p.els.get("to").value = "English";
    p.els.get("swap").click();
    if (p.els.get("from").value !== "English" || p.els.get("to").value !== "Spanish") return "auto swap: " + p.els.get("from").value + "->" + p.els.get("to").value;
  });

  await check("translation: sends tu prompt for French and saves history", async () => {
    const p = loadSubpage(transPath, { replyPieces: ["Salut !"] });
    await p.settle();
    p.fform.children[1].click();
    p.els.get("text").value = "Hi there";
    await p.els.get("form").handlers.submit[0]({ preventDefault() {} });
    await p.settle();
    if (!p.sent.length) return "no request sent";
    const sys = p.sent[0].messages[0].content;
    if (!sys.includes('"tu"')) return "system prompt missing tu: " + sys;
    const saved = JSON.parse(p.store.get("lp.translation.history.v1") || "[]");
    if (saved.length !== 1 || saved[0].output !== "Salut !") return "saved: " + JSON.stringify(saved);
  });

  await check("translation: blocked localStorage degrades cleanly", async () => {
    const p = loadSubpage(transPath, { blockStorage: true, replyPieces: ["Bonjour"] });
    await p.settle();
    if (!p.els.get("history-note").textContent.includes("not saving history")) return "note: " + p.els.get("history-note").textContent;
    p.els.get("text").value = "Hello";
    await p.els.get("form").handlers.submit[0]({ preventDefault() {} });
    await p.settle();
    if (!p.els.get("history-summary").textContent.includes("(1)")) return "summary: " + p.els.get("history-summary").textContent;
  });

  for (const r of results) console.log(JSON.stringify(r));
  process.exit(results.every((r) => r.ok) ? 0 : 1);
})();
