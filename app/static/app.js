"use strict";

const $ = (id) => document.getElementById(id);
const state = { config: null, user: null, conversationId: null, controller: null, docs: [], docsTimer: null };

const store = {
  get(k) { try { return localStorage.getItem(k); } catch { return null; } },
  set(k, v) { try { localStorage.setItem(k, v); } catch {} },
};

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    credentials: "same-origin",
    ...opts,
  });
  if (res.status === 401 && state.config?.auth_mode === "local") {
    showAuth(false);
    throw new Error("Not logged in");
  }
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch {}
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return res.json();
}

// ---------- rendering ----------

function addMessage(role, text, sources = null) {
  const empty = $("messages").querySelector(".empty");
  if (empty) empty.remove();
  const el = document.createElement("div");
  el.className = `msg ${role}`;
  $("messages").appendChild(el);
  if (sources) setSources(el, sources);
  renderText(el, text);
  scrollDown();
  return el;
}

// ---------- citations ----------
const sourceUrl = (s) => Markdown.sourceUrl(s);

// Answers are Markdown (see markdown.js); your own messages stay plain text.
function renderText(el, text) {
  if (el.classList.contains("user")) {
    el.textContent = text;
    return;
  }
  Markdown.render(el, text, el._sources);
  // Fade sources the answer didn't cite (once it has cited at least one).
  if (el._bar) {
    const cited = new Set([...el.querySelectorAll("a.cite")].map((a) => a.textContent));
    for (const chip of el._bar.querySelectorAll("a")) {
      chip.classList.toggle("uncited", cited.size > 0 && !cited.has(chip.dataset.n));
    }
  }
}

function setSources(el, sources) {
  el._sources = sources;
  const bar = document.createElement("div");
  bar.className = "sources";
  if (!sources.length) {
    bar.innerHTML = '<span class="none">No matching passages found in your documents.</span>';
  } else {
    bar.innerHTML = '<span class="label">Sources:</span>';
    for (const s of sources) {
      const a = document.createElement("a");
      a.href = sourceUrl(s);
      a.target = "_blank";
      a.rel = "noopener";
      a.dataset.n = `[${s.n}]`;
      a.textContent = `[${s.n}] ${s.filename}${s.page ? " · p." + s.page : ""}`;
      a.title = s.snippet + (s.snippet.length >= 300 ? "…" : "");
      bar.appendChild(a);
    }
  }
  el._bar = bar;
  el.after(bar);
}

function scrollDown() {
  const m = $("messages");
  m.scrollTop = m.scrollHeight;
}

function clearMessages() {
  $("messages").innerHTML =
    '<div class="empty">Ask anything. Everything runs on this computer — nothing leaves your network.</div>';
}

// ---------- auth ----------
function showAuth(setup) {
  $("ca-help").classList.toggle("hidden", !state.config?.https);
  $("app-view").classList.add("hidden");
  $("auth-view").classList.remove("hidden");
  $("auth-title").textContent = setup ? "Create admin account" : "Sign in";
  $("auth-hint").textContent = setup
    ? "First-time setup: create the administrator account. You can add more users afterwards."
    : "";
  $("auth-form").dataset.mode = setup ? "setup" : "login";
}

$("auth-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  const mode = e.target.dataset.mode;
  $("auth-error").textContent = "";
  try {
    await api(`/api/auth/${mode}`, {
      method: "POST",
      body: JSON.stringify({ username: f.get("username"), password: f.get("password") }),
    });
    e.target.reset();
    await startApp();
  } catch (err) {
    $("auth-error").textContent = err.message;
  }
});

$("logout-btn").addEventListener("click", async () => {
  await api("/api/auth/logout", { method: "POST" });
  location.reload();
});

// ---------- models / status ----------
async function loadModels() {
  const sel = $("model-select");
  try {
    const { models, default: def } = await api("/api/models");
    // Embedding models (used for document search) can't chat; keep them out of the picker.
    const chat = models.filter((m) => !/embed|bge-|e5-|minilm/i.test(m));
    sel.innerHTML = "";
    for (const m of chat) sel.add(new Option(m, m));
    const saved = store.get("model");
    // Prefer the user's last choice, then the configured default, then whatever is installed.
    const pick = [saved, def].find((m) => m && chat.includes(m)) || chat[0];
    if (pick) sel.value = pick;
    if (!chat.length) {
      sel.add(new Option(def));
      setStatus(false, "No chat models installed");
    } else if (!chat.includes(def)) {
      setStatus(true, `${chat.length} model(s); default ${def} not installed`);
    } else {
      setStatus(true, `${chat.length} model(s) available`);
    }
  } catch (err) {
    sel.innerHTML = "";
    sel.add(new Option(state.config.default_model));
    setStatus(false, "Model server offline");
  }
}

$("model-select").addEventListener("change", (e) => store.set("model", e.target.value));

function setStatus(ok, text) {
  const s = $("server-status");
  s.className = `status ${ok ? "ok" : "bad"}`;
  s.textContent = text;
}

// ---------- conversations ----------
async function loadConversations() {
  const list = await api("/api/conversations");
  const ul = $("conv-list");
  ul.innerHTML = "";
  for (const c of list) {
    const li = document.createElement("li");
    if (c.id === state.conversationId) li.className = "active";
    const a = document.createElement("a");
    a.href = "#";
    a.textContent = c.title;
    a.title = `${c.title} (${c.model})`;

    a.onclick = (e) => { e.preventDefault(); openConversation(c.id); };
    const del = document.createElement("button");
    del.textContent = "✕";
    del.title = "Delete";
    del.onclick = async () => {
      if (!confirm("Delete this conversation?")) return;
      await api(`/api/conversations/${c.id}`, { method: "DELETE" });
      if (state.conversationId === c.id) newChat();
      loadConversations();
    };
    li.appendChild(a);
    // Workspace badge beside the title (never cut off with it)
    const wsName = c.workspace_id && Workspaces.nameOf(c.workspace_id);
    if (wsName) li.appendChild(el("span", "badge ws-badge", wsName));
    li.appendChild(del);
    ul.appendChild(li);
  }
}

async function openConversation(id) {
  const conv = await api(`/api/conversations/${id}`);
  state.conversationId = id;
  Workspaces.showConversation(conv);
  clearMessages();
  for (const m of conv.messages) addMessage(m.role, m.content, m.sources);
  const sel = $("model-select");
  if (![...sel.options].some((o) => o.value === conv.model)) sel.add(new Option(conv.model));
  sel.value = conv.model;
  document.querySelector(".sidebar").classList.remove("open");
  loadConversations();
}

function newChat() {
  state.conversationId = null;
  clearMessages();
  loadConversations();
  $("input").focus();
}
$("new-chat").addEventListener("click", newChat);
$("menu-btn").addEventListener("click", () => document.querySelector(".sidebar").classList.toggle("open"));

// ---------- chat ----------
function setBusy(busy) {
  $("send-btn").classList.toggle("hidden", busy);
  $("stop-btn").classList.toggle("hidden", !busy);
  $("input").disabled = busy;
}

async function send(text) {
  addMessage("user", text);
  const out = addMessage("assistant", "");
  out.classList.add("cursor");
  let reply = "";
  // Re-render at most once per frame while tokens stream in.
  let renderQueued = false;
  const scheduleRender = () => {
    if (renderQueued) return;
    renderQueued = true;
    requestAnimationFrame(() => {
      renderQueued = false;
      if (out.classList.contains("error")) return; // an error message replaced the answer
      renderText(out, reply);
      scrollDown();
    });
  };
  let thinking = null; // { box, body, started } while a reasoning model thinks
  const finishThinking = () => {
    if (!thinking || thinking.done) return;
    thinking.done = true;
    thinking.box.open = false;
    thinking.box.classList.add("done");
    const secs = Math.max(1, Math.round((Date.now() - thinking.started) / 1000));
    thinking.box.querySelector("summary").textContent = `Thought for ${secs}s`;
  };
  state.controller = new AbortController();
  setBusy(true);
  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      signal: state.controller.signal,
      body: JSON.stringify({
        message: text,
        conversation_id: state.conversationId,
        model: $("model-select").value || null,
        use_documents: $("use-docs").checked,
        document_ids: $("use-docs").checked ? chosenDocumentIds() : null,
        workspace_id: state.conversationId ? null : Workspaces.current(),
      }),
    });
    if (!res.ok) {
      let detail = res.statusText;
      try { detail = (await res.json()).detail; } catch {}
      throw new Error(detail);
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const line = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 2);
        if (!line.startsWith("data:")) continue;
        const ev = JSON.parse(line.slice(5));
        if (ev.type === "meta") {
          state.conversationId = ev.conversation_id;
          if (ev.history_dropped > 0) {
            const note = el("div", "trim-note",
              "This chat is long, so its earliest messages were left out to fit the model's memory.");
            out.before(note);
          }
        } else if (ev.type === "sources") {
          setSources(out, ev.sources);
        } else if (ev.type === "reasoning") {
          if (!thinking) {
            const box = document.createElement("details");
            box.className = "thinking";
            box.open = true;
            box.innerHTML = "<summary>Thinking…</summary><div class=\"thinking-body\"></div>";
            out.before(box);
            thinking = { box, body: box.querySelector(".thinking-body"), started: Date.now() };
          }
          thinking.body.textContent += ev.text;
          thinking.body.scrollTop = thinking.body.scrollHeight;
          scrollDown();
        } else if (ev.type === "token") {
          finishThinking();
          reply += ev.text;
          scheduleRender();
        } else if (ev.type === "error") {
          throw new Error(ev.message);
        }
      }
    }
  } catch (err) {
    if (err.name !== "AbortError") {
      out.classList.add("error");
      out.textContent = (reply ? reply + "\n\n" : "") + "⚠ " + err.message;
    }
  } finally {
    finishThinking();
    out.classList.remove("cursor");
    state.controller = null;
    setBusy(false);
    $("input").focus();
    loadConversations();
  }
}

$("composer").addEventListener("submit", (e) => {
  e.preventDefault();
  const text = $("input").value.trim();
  if (!text || state.controller) return;
  $("input").value = "";
  autoSize();
  send(text);
});
$("stop-btn").addEventListener("click", () => state.controller?.abort());
$("input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    $("composer").requestSubmit();
  }
});
function autoSize() {
  const t = $("input");
  t.style.height = "auto";
  t.style.height = Math.min(t.scrollHeight, 200) + "px";
}
$("input").addEventListener("input", autoSize);

// ---------- admin ----------
async function loadUsers() {
  const users = await api("/api/admin/users");
  const ul = $("user-list");
  ul.innerHTML = "";
  for (const u of users) {
    const li = document.createElement("li");
    const name = document.createElement("span");
    name.textContent = u.username + (u.is_admin ? " (admin)" : "");
    li.appendChild(name);
    if (u.id !== state.user.id) {
      const actions = el("span", "user-actions");
      const setPw = el("button", "link", "Set password");
      setPw.onclick = () => openPasswordDialog(u);
      actions.appendChild(setPw);
      li.appendChild(actions);
      const del = document.createElement("button");
      del.className = "link";
      del.textContent = "Remove";
      del.onclick = async () => {
        if (!confirm(`Remove ${u.username} and their conversations?`)) return;
        await api(`/api/admin/users/${u.id}`, { method: "DELETE" });
        loadUsers();
      };
      actions.appendChild(del);
    }
    ul.appendChild(li);
  }
}

// ---------- passwords ----------
// forUser: null = change your own password; a user object = admin sets theirs.
function openPasswordDialog(forUser = null) {
  const f = $("pw-form");
  f.reset();
  f._forUser = forUser;
  $("pw-error").textContent = "";
  $("pw-title").textContent = forUser ? `Set password for ${forUser.username}` : "Change password";
  $("pw-hint").textContent = forUser
    ? "They will be signed out everywhere and must use the new password."
    : "You'll stay signed in here; other devices are signed out.";
  $("pw-current-row").classList.toggle("hidden", !!forUser);
  f.elements.current.required = !forUser;
  $("pw-dialog").showModal();
}

$("pw-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  const pw = f.elements.new.value;
  if (pw !== f.elements.repeat.value) {
    $("pw-error").textContent = "The new passwords don't match.";
    return;
  }
  try {
    if (f._forUser) {
      await api(`/api/admin/users/${f._forUser.id}/password`, {
        method: "POST", body: JSON.stringify({ password: pw }),
      });
    } else {
      await api("/api/auth/password", {
        method: "POST",
        body: JSON.stringify({ current_password: f.elements.current.value, new_password: pw }),
      });
    }
    $("pw-dialog").close();
  } catch (err) {
    $("pw-error").textContent = err.message;
  }
});
$("pw-cancel").addEventListener("click", () => $("pw-dialog").close());
$("password-btn").addEventListener("click", () => openPasswordDialog());

$("admin-btn").addEventListener("click", () => { loadUsers(); $("admin-dialog").showModal(); });
$("admin-close").addEventListener("click", () => $("admin-dialog").close());
$("add-user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  $("admin-error").textContent = "";
  try {
    await api("/api/admin/users", {
      method: "POST",
      body: JSON.stringify({
        username: f.get("username"),
        password: f.get("password"),
        is_admin: f.get("is_admin") === "on",
      }),
    });
    e.target.reset();
    loadUsers();
  } catch (err) {
    $("admin-error").textContent = err.message;
  }
});

// ---------- admin: system status ----------
function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

async function loadSystem() {
  const box = $("system-info");
  box.innerHTML = '<p class="muted">Loading…</p>';
  let info;
  try {
    info = await api("/api/admin/system");
  } catch (err) {
    box.innerHTML = "";
    box.appendChild(el("p", "error", err.message));
    return;
  }
  const dl = el("dl");
  const row = (label, value, note) => {
    dl.appendChild(el("dt", "", label));
    const dd = el("dd", "", value);
    if (note) dd.appendChild(el("div", "note", note));
    dl.appendChild(dd);
    return dd;
  };
  const p = info.profile;
  const profDd = row("Setup",
    p ? p.title : "Custom settings",
    p ? p.summary : "These settings don't match a hardware profile (edited by hand).");
  if (info.recommended && (!p || p.name !== info.recommended.name)) {
    profDd.appendChild(el("div", "tip", `Recommended for this hardware: ${info.recommended.title}`));
  }
  row("Hardware", info.hardware.description,
      info.hardware.amd_gpu_gb ? `GPU can use ${info.hardware.amd_gpu_gb} GB` : "");
  if ((info.servers || []).length > 1) {
    // Several machines: one line each, with status, load and models.
    const up = info.servers.filter((x) => x.healthy).length;
    const dd = row("Model servers", `${up} of ${info.servers.length} up`, "Requests go to the least busy server that has the model.");
    const list = el("ul", "server-list");
    for (const x of info.servers) {
      const li = el("li");
      const state = x.healthy ? "up" : x.healthy === false ? "down" : "not checked yet";
      li.append(el("span", `server-state ${x.healthy ? "up" : "down"}`, x.healthy ? "●" : "○"), " ",
                el("strong", "", x.url), ` · ${state}`);
      if (x.healthy) li.append(` · ${x.active}/${x.capacity} busy${x.waiting ? `, ${x.waiting} waiting` : ""} · ${x.latency_ms} ms`);
      li.appendChild(el("div", "note", x.healthy ? (x.models.join(", ") || "no models") : (x.error || "")));
      list.appendChild(li);
    }
    dd.appendChild(list);
  } else {
    row("Model program", info.runtime.label, info.runtime.url);
  }
  row("Models", `Chat: ${info.models.chat}`, `Document search: ${info.models.embedding || "keyword only"}`);
  row("Who can connect", info.access.label, `${info.access.host}:${info.access.port}`);
  const b = info.backups;
  if (b.last) {
    const ageDays = (Date.now() / 1000 - b.last) / 86400;
    row("Backups", `Last: ${new Date(b.last * 1000).toLocaleString()}${ageDays > 2 ? " (over 2 days ago!)" : ""}`,
        `${b.count} kept (keeps ${b.keep}) in ${b.dir}`);
  } else {
    row("Backups", "None yet", `Run "python -m app.cli backup", or re-run the installer to schedule daily backups. Folder: ${b.dir}`);
  }
  const docs = info.documents;
  const docDd = row("Documents", `${docs.total} indexed${docs.outdated ? ` · ${docs.outdated} would improve with re-indexing` : ""}`,
    docs.ocr ? `OCR: ${docs.ocr} (${docs.ocr_languages})` : "OCR: not installed, so scanned PDFs and images can't be read. Install Tesseract (see README).");
  if (docs.outdated) {
    const btn = el("button", "link", `Re-index ${docs.outdated} document${docs.outdated === 1 ? "" : "s"}`);
    btn.onclick = async () => {
      btn.disabled = true;
      await api("/api/documents/reindex", { method: "POST", body: JSON.stringify({ only_outdated: true }) });
      loadSystem();
      loadDocuments();
    };
    docDd.appendChild(btn);
  }
  if (info.https.enabled) {
    const dd = row("HTTPS", `On · certificate valid until ${info.https.expires || "?"}`,
      `Covers: ${(info.https.names || []).join(", ")}\nCA fingerprint (SHA-256): ${info.https.ca_fingerprint || "?"}`);
    const a = el("a", "", "Download certificate for staff devices");
    a.href = "/ca.crt";
    dd.appendChild(a);
  } else {
    row("HTTPS", "Off", info.access.key === "network"
      ? "Logins cross the network unencrypted. Turn on HTTPS by re-running setup." : "");
  }
  const perServer = (info.servers || []).length > 1 ? ` per server (${info.servers.length} servers)` : "";
  row("Capacity", `${info.performance.max_concurrent_generations} answer(s) at once${perServer}`,
      `${info.performance.queued_requests} waiting now · ${info.performance.context_tokens.toLocaleString()}-token context · ${info.performance.rag_top_k} excerpts per document question · uploads up to ${info.performance.max_upload_mb} MB`);
  box.innerHTML = "";
  box.appendChild(dl);
  $("system-hint").textContent = "To change the setup: " + info.how_to_change;
}

async function runChecks(speed) {
  const list = $("check-list");
  const buttons = [$("check-btn"), $("speed-btn")];
  buttons.forEach((b) => (b.disabled = true));
  list.innerHTML = "";
  list.appendChild(el("li", "muted", speed ? "Running checks and a speed test…" : "Running checks…"));
  try {
    const res = await api("/api/admin/system/check", {
      method: "POST",
      body: JSON.stringify({ speed_test: speed }),
    });
    list.innerHTML = "";
    for (const c of res.checks) {
      const li = el("li");
      li.appendChild(el("span", `pill ${c.status}`, c.status === "FAIL" ? "problem" : c.status));
      const body = el("div");
      body.appendChild(el("div", "", c.title));
      if (c.detail) body.appendChild(el("div", "detail", c.detail));
      li.appendChild(body);
      list.appendChild(li);
    }
  } catch (err) {
    list.innerHTML = "";
    list.appendChild(el("li", "error", err.message));
  } finally {
    buttons.forEach((b) => (b.disabled = false));
  }
}

$("system-btn").addEventListener("click", () => {
  $("check-list").innerHTML = "";
  loadSystem();
  $("system-dialog").showModal();
  document.querySelector(".sidebar").classList.remove("open");
});
$("system-close").addEventListener("click", () => $("system-dialog").close());
$("check-btn").addEventListener("click", () => runChecks(false));
$("speed-btn").addEventListener("click", () => runChecks(true));

// ---------- documents ----------
function fmtSize(n) {
  return n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(0)} KB` : `${(n / 1048576).toFixed(1)} MB`;
}

async function loadDocuments() {
  try {
    state.docs = await api("/api/documents");
  } catch {
    return;
  }
  const ready = state.docs.filter((d) => d.status === "ready").length;
  $("doc-count").textContent = state.docs.length ? `(${ready})` : "";
  renderDocuments();
  clearTimeout(state.docsTimer);
  if (state.docs.some((d) => d.status === "processing")) {
    state.docsTimer = setTimeout(loadDocuments, 1500);
  }
}

// Which documents to search: remembered per browser as the set of *excluded* ids,
// so new uploads are searched by default.
function excludedDocs() {
  try { return new Set(JSON.parse(store.get("excludedDocs") || "[]")); } catch { return new Set(); }
}
function saveExcluded(set) {
  store.set("excludedDocs", JSON.stringify([...set]));
}
function searchableDocs() {
  const excluded = excludedDocs();
  const ready = state.docs.filter((d) => d.status === "ready");
  return { ready, chosen: ready.filter((d) => !excluded.has(d.id)) };
}
// null = search everything; otherwise the chosen ids
function chosenDocumentIds() {
  const { ready, chosen } = searchableDocs();
  return chosen.length === ready.length ? null : chosen.map((d) => d.id);
}
function updateScopeLabel() {
  const { ready, chosen } = searchableDocs();
  const btn = $("docs-scope");
  btn.classList.toggle("hidden", ready.length === 0 || chosen.length === ready.length);
  btn.textContent = chosen.length ? `(${chosen.length} of ${ready.length})` : "(none chosen)";
}

async function reindex(path, body) {
  $("docs-error").textContent = "";
  try {
    await api(path, { method: "POST", body: JSON.stringify(body || {}) });
  } catch (err) {
    $("docs-error").textContent = err.message;
  }
  loadDocuments();
}

function renderDocuments() {
  const ul = $("doc-list");
  ul.innerHTML = "";
  // drop remembered choices for documents that no longer exist
  const excluded = excludedDocs();
  const ids = new Set(state.docs.map((d) => d.id));
  const kept = new Set([...excluded].filter((id) => ids.has(id)));
  if (kept.size !== excluded.size) saveExcluded(kept);
  updateScopeLabel();

  const fixable = state.docs.filter((d) => d.outdated && (d.mine || state.user.is_admin));
  const banner = $("docs-banner");
  banner.classList.toggle("hidden", !fixable.length);
  banner.replaceChildren();
  if (fixable.length) {
    const reasons = [...new Set(fixable.map((d) => d.outdated))].join("; ");
    banner.append(`${fixable.length} document${fixable.length === 1 ? "" : "s"} would improve with re-indexing (${reasons}). `);
    const btn = el("button", "link", "Re-index them");
    btn.onclick = () => reindex("/api/documents/reindex", { only_outdated: true });
    banner.appendChild(btn);
  }

  if (!state.docs.length) {
    ul.innerHTML = '<li class="muted">No documents yet.</li>';
    return;
  }
  for (const d of state.docs) {
    const li = el("li");
    const pick = el("input");
    pick.type = "checkbox";
    pick.className = "doc-pick";
    pick.title = "Search this document";
    pick.disabled = d.status !== "ready";
    pick.checked = d.status === "ready" && !kept.has(d.id);
    pick.onchange = () => {
      const set = excludedDocs();
      if (pick.checked) set.delete(d.id); else set.add(d.id);
      saveExcluded(set);
      updateScopeLabel();
    };
    li.appendChild(pick);

    const main = el("div", "doc-main");
    const name = el("a", "doc-name", d.filename);
    name.href = `/api/documents/${d.id}/file`;
    name.target = "_blank";
    name.rel = "noopener";
    const meta = el("div", "doc-meta");
    if (d.status === "processing") meta.textContent = "Indexing…";
    else if (d.status === "error") { meta.textContent = d.note || "Failed"; meta.classList.add("err"); }
    else meta.textContent = `${fmtSize(d.size)} · ${d.chunk_count} section${d.chunk_count === 1 ? "" : "s"}`;
    const badge = (text, title) => {
      const b = el("span", "badge", text);
      if (title) b.title = title;
      meta.append(" ", b);
    };
    if (d.shared) badge("shared");
    if (d.workspace) badge(d.workspace.name, "Shared with this workspace");
    if (d.status === "ready" && !d.semantic) badge("keyword search only", d.note || "No embedding model available");
    if (d.status === "ready" && /OCR/.test(d.note || "")) badge("OCR", d.note);
    if (d.outdated && d.status !== "error") badge("re-index recommended", d.outdated);
    main.append(name, meta);
    if (d.status === "ready" && d.note) main.appendChild(el("div", "doc-note", d.note));
    li.appendChild(main);

    if (d.mine || state.user.is_admin) {
      const actions = el("span", "doc-actions");
      if (d.status !== "processing") {
        const re = el("button", "link", "Re-index");
        re.title = "Read the file again (e.g. after installing OCR or a new embedding model)";
        re.onclick = () => reindex(`/api/documents/${d.id}/reindex`);
        actions.appendChild(re);
      }
      const del = el("button", "link", "Delete");
      del.onclick = async () => {
        if (!confirm(`Delete ${d.filename}?`)) return;
        try { await api(`/api/documents/${d.id}`, { method: "DELETE" }); } catch (err) { $("docs-error").textContent = err.message; }
        loadDocuments();
      };
      actions.appendChild(del);
      li.appendChild(actions);
    }
    ul.appendChild(li);
  }
}

async function uploadFiles(files) {
  const errors = [];
  const maxBytes = state.config.max_upload_mb * 1048576;
  $("docs-error").textContent = "";
  let uploaded = 0;
  for (const file of files) {
    if (file.size > maxBytes) {
      errors.push(`${file.name}: larger than ${state.config.max_upload_mb} MB`);
      continue;
    }
    const fd = new FormData();
    fd.append("file", file);
    fd.append("share", Workspaces.shareValue() || "private");
    const res = await fetch("/api/documents", { method: "POST", body: fd, credentials: "same-origin" });
    if (res.ok) uploaded++;
    else {
      let detail = res.statusText;
      try { detail = (await res.json()).detail; } catch {}
      errors.push(`${file.name}: ${detail}`);
    }
  }
  $("docs-error").textContent = errors.join(" · ");
  if (uploaded) {
    $("use-docs").checked = true;
    store.set("useDocs", "1");
  }
  loadDocuments();
}

$("docs-btn").addEventListener("click", () => {
  loadDocuments();
  $("docs-dialog").showModal();
  document.querySelector(".sidebar").classList.remove("open");
});
$("docs-close").addEventListener("click", () => $("docs-dialog").close());
$("docs-scope").addEventListener("click", (e) => {
  e.preventDefault(); // it sits inside the "Use documents" label
  loadDocuments();
  $("docs-dialog").showModal();
});
$("file-input").addEventListener("change", (e) => {
  uploadFiles([...e.target.files]);
  e.target.value = "";
});
$("use-docs").addEventListener("change", (e) => store.set("useDocs", e.target.checked ? "1" : "0"));

// Drag files anywhere onto the window to upload them.
let dragDepth = 0;
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
window.addEventListener("dragenter", (e) => {
  if (!hasFiles(e) || $("app-view").classList.contains("hidden")) return;
  dragDepth++;
  $("drop-overlay").classList.remove("hidden");
});
window.addEventListener("dragleave", () => {
  if (--dragDepth <= 0) { dragDepth = 0; $("drop-overlay").classList.add("hidden"); }
});
window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
window.addEventListener("drop", (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  $("drop-overlay").classList.add("hidden");
  if ($("app-view").classList.contains("hidden")) return;
  if (!$("docs-dialog").open) $("docs-dialog").showModal();
  uploadFiles([...e.dataTransfer.files]);
});

// ---------- boot ----------
async function startApp() {
  state.user = await api("/api/auth/me");
  $("auth-view").classList.add("hidden");
  $("app-view").classList.remove("hidden");
  if (state.config.auth_mode === "local") {
    $("user-box").classList.remove("hidden");
    $("user-name").textContent = state.user.username;
    $("admin-btn").classList.toggle("hidden", !state.user.is_admin);
  }
  $("file-input").accept = state.config.document_types.join(",");
  $("doc-types").textContent = `Supported: ${state.config.document_types.join(" ")} (max ${state.config.max_upload_mb} MB).`;
  await Workspaces.load();
  $("system-btn").classList.toggle("hidden", !state.user.is_admin);
  $("usage-btn").classList.toggle("hidden", !state.user.is_admin);
  $("use-docs").checked = store.get("useDocs") === "1";
  await Promise.all([loadModels(), loadConversations(), loadDocuments()]);
  $("input").focus();
}

(async function boot() {
  state.config = await api("/api/config");
  if (state.config.needs_setup) return showAuth(true);
  try {
    await startApp();
  } catch {
    /* showAuth already called on 401 */
  }
})();
