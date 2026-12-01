"use strict";

const $ = (id) => document.getElementById(id);
const state = { config: null, user: null, conversationId: null, controller: null };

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
function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// Tiny, safe formatter: fenced code blocks and inline code. Everything is escaped first.
function format(text) {
  return escapeHtml(text)
    .replace(/\n?```[\w-]*\n?([\s\S]*?)(```\n?|$)/g, (_, code) => `<pre><code>${code.replace(/\n$/, "")}</code></pre>`)
    .replace(/`([^`\n]+)`/g, "<code>$1</code>");
}

function addMessage(role, text) {
  const empty = $("messages").querySelector(".empty");
  if (empty) empty.remove();
  const el = document.createElement("div");
  el.className = `msg ${role}`;
  el.innerHTML = format(text);
  $("messages").appendChild(el);
  scrollDown();
  return el;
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
    sel.innerHTML = "";
    const list = models.includes(def) ? models : [def, ...models];
    for (const m of list) sel.add(new Option(m, m, false, m === def));
    setStatus(true, `${models.length} model(s) available`);
  } catch (err) {
    sel.innerHTML = "";
    sel.add(new Option(state.config.default_model));
    setStatus(false, "Model server offline");
  }
}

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
    li.append(a, del);
    ul.appendChild(li);
  }
}

async function openConversation(id) {
  const conv = await api(`/api/conversations/${id}`);
  state.conversationId = id;
  clearMessages();
  for (const m of conv.messages) addMessage(m.role, m.content);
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
        } else if (ev.type === "token") {
          reply += ev.text;
          out.innerHTML = format(reply);
          scrollDown();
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
      const del = document.createElement("button");
      del.className = "link";
      del.textContent = "Remove";
      del.onclick = async () => {
        if (!confirm(`Remove ${u.username} and their conversations?`)) return;
        await api(`/api/admin/users/${u.id}`, { method: "DELETE" });
        loadUsers();
      };
      li.appendChild(del);
    }
    ul.appendChild(li);
  }
}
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
  await Promise.all([loadModels(), loadConversations()]);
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
