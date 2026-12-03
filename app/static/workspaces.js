"use strict";
// Team workspaces: the header selector (which workspace new chats belong to), the
// "Share with" choice for uploads, and the admin dialog to manage workspaces.
// Uses api(), el(), $(), state, newChat() and store from app.js.

const Workspaces = (() => {
  let mine = [];   // workspaces this user belongs to
  let all = [];    // admins: every workspace, with members
  const KEY = "workspace";

  const loggedIn = () => state.config.auth_mode === "local";
  const isAdmin = () => loggedIn() && state.user.is_admin;

  function nameOf(id) {
    return (all.find((w) => w.id === id) || mine.find((w) => w.id === id))?.name;
  }

  /** The workspace new chats go into (null = personal). */
  function current() {
    return $("workspace-select").value || null;
  }

  function renderSelector() {
    const sel = $("workspace-select");
    const saved = store.get(KEY) || "";
    sel.replaceChildren(new Option("Personal", ""), ...mine.map((w) => new Option(w.name, w.id)));
    sel.value = mine.some((w) => w.id === saved) ? saved : "";
    $("workspace-box").classList.toggle("hidden", !mine.length);
  }

  function renderShare() {
    const sel = $("share-select");
    const choices = [new Option("Only me", "private")];
    if (isAdmin()) choices.push(new Option("Everyone", "everyone"));
    for (const w of isAdmin() ? all : mine) choices.push(new Option(`Workspace: ${w.name}`, w.id));
    sel.replaceChildren(...choices);
    // default: the workspace you're working in, if any
    sel.value = current() && choices.some((o) => o.value === current()) ? current() : "private";
    $("share-box").classList.toggle("hidden", !loggedIn() || choices.length < 2);
  }

  async function load() {
    try { mine = loggedIn() ? await api("/api/workspaces") : []; } catch { mine = []; }
    try { all = isAdmin() ? await api("/api/admin/workspaces") : []; } catch { all = []; }
    renderSelector();
    renderShare();
    $("workspaces-btn").classList.toggle("hidden", !isAdmin());
  }

  /** When a chat is opened, show the workspace it belongs to. */
  function showConversation(conv) {
    const sel = $("workspace-select");
    if (conv.workspace_id && mine.some((w) => w.id === conv.workspace_id)) sel.value = conv.workspace_id;
    else sel.value = "";
  }

  // ---------------------------------------------------------------- admin dialog
  async function renderAdmin() {
    const box = $("ws-list");
    box.replaceChildren(el("p", "muted", "Loading…"));
    let users;
    try {
      [all, users] = await Promise.all([api("/api/admin/workspaces"), api("/api/admin/users")]);
    } catch (err) {
      box.replaceChildren(el("p", "error", err.message));
      return;
    }
    box.replaceChildren();
    if (!all.length) box.appendChild(el("p", "muted", "No workspaces yet. Create one below."));
    for (const w of all) {
      const card = el("form", "ws-card");
      const name = el("input");
      name.value = w.name;
      name.required = true;
      name.maxLength = 80;
      name.setAttribute("aria-label", "Workspace name");
      const instr = el("textarea");
      instr.rows = 3;
      instr.value = w.instructions;
      instr.placeholder = "Instructions for the model in this workspace (optional), e.g. \"Answer as our sales team; prices are in EUR.\"";
      const members = el("fieldset", "ws-members");
      members.appendChild(el("legend", "", "Members"));
      const memberIds = new Set(w.members.map((m) => m.id));
      for (const u of users) {
        const lab = el("label", "inline");
        const cb = el("input");
        cb.type = "checkbox";
        cb.value = u.id;
        cb.checked = memberIds.has(u.id);
        lab.append(cb, ` ${u.username}`);
        members.appendChild(lab);
      }
      const err = el("p", "error");
      const save = el("button", "primary", "Save");
      save.type = "submit";
      const del = el("button", "link", "Delete workspace");
      del.type = "button";
      del.onclick = async () => {
        if (!confirm(`Delete "${w.name}"? Its documents become private to whoever uploaded them; nothing is deleted.`)) return;
        await api(`/api/admin/workspaces/${w.id}`, { method: "DELETE" });
        renderAdmin(); load();
      };
      card.onsubmit = async (e) => {
        e.preventDefault();
        err.textContent = "";
        try {
          await api(`/api/admin/workspaces/${w.id}`, {
            method: "PATCH",
            body: JSON.stringify({
              name: name.value.trim(), instructions: instr.value,
              member_ids: [...members.querySelectorAll("input:checked")].map((c) => c.value),
            }),
          });
          save.textContent = "Saved";
          setTimeout(() => (save.textContent = "Save"), 1200);
          load();
        } catch (ex) {
          err.textContent = ex.message;
        }
      };
      const row = el("div", "row-buttons");
      row.append(save, del);
      card.append(name, instr, members, err, row);
      box.appendChild(card);
    }
  }

  function init() {
    $("workspace-select").addEventListener("change", (e) => {
      store.set(KEY, e.target.value);
      renderShare();
      if (state.conversationId) newChat(); // a chat stays in the workspace it started in
    });
    $("workspaces-btn").addEventListener("click", () => {
      $("ws-dialog").showModal();
      renderAdmin();
    });
    $("ws-close").addEventListener("click", () => $("ws-dialog").close());
    $("ws-new").addEventListener("submit", async (e) => {
      e.preventDefault();
      const input = e.target.elements.name;
      $("ws-new-error").textContent = "";
      try {
        await api("/api/admin/workspaces", { method: "POST", body: JSON.stringify({ name: input.value.trim() }) });
        input.value = "";
        renderAdmin(); load();
      } catch (ex) {
        $("ws-new-error").textContent = ex.message;
      }
    });
  }

  return { init, load, current, nameOf, showConversation, shareValue: () => $("share-select").value };
})();
Workspaces.init();
