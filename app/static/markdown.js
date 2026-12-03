"use strict";
// Safe Markdown rendering for model answers (marked + DOMPurify, both bundled in /static/vendor).
//
// Answers can be influenced by uploaded documents (prompt injection), so:
//  - raw HTML in an answer is shown as text, never interpreted;
//  - everything is sanitized by DOMPurify anyway (scripts, event handlers, javascript: links);
//  - images are NOT loaded: they become links. Loading an image from an address the model
//    wrote is a known way to leak chat contents to an outside server;
//  - links open in a new tab without telling the site where the click came from.

const Markdown = (() => {
  const escapeHtml = (s) =>
    String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  const md = new marked.Marked({
    gfm: true,
    breaks: true, // models often use single line breaks
    renderer: {
      html(token) {
        return escapeHtml(token.text); // show raw HTML as text
      },
      image(token) {
        const label = token.text || "image";
        return `<a href="${escapeHtml(token.href)}">🖼 ${escapeHtml(label)}</a>`;
      },
    },
  });

  const purifier = DOMPurify(window);
  purifier.addHook("afterSanitizeAttributes", (node) => {
    if (node.tagName === "A" && node.getAttribute("href")) {
      node.setAttribute("target", "_blank");
      node.setAttribute("rel", "noopener noreferrer");
      if (!node.title) node.title = node.getAttribute("href");
    }
  });
  const PURIFY = {
    FORBID_TAGS: ["style", "img", "svg", "math", "form", "input", "button", "textarea", "select",
                  "iframe", "object", "embed", "video", "audio", "source", "picture"],
    FORBID_ATTR: ["style", "class", "id"],
    ALLOW_DATA_ATTR: false,
  };

  // "[1]", "[1, 2]" or "[1][2]" -> links to the cited documents, outside code and existing links.
  // (lookbehind, so "[1][2]" links both: the "]" before "[2]" isn't consumed)
  const CITE = /(?<=^|[\s.,;:!?()\]])\[(\d+(?:\s*,\s*\d+)*)\]/g;

  function linkCitations(root, sources) {
    if (!sources || !sources.length) return;
    const byN = new Map(sources.map((s) => [s.n, s]));
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      // (top-level text nodes have no parent element)
      acceptNode: (n) => (n.parentElement?.closest("pre, code, a") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
    });
    const nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    for (const node of nodes) {
      const text = node.nodeValue;
      CITE.lastIndex = 0;
      if (!CITE.test(text)) continue;
      CITE.lastIndex = 0;
      const frag = document.createDocumentFragment();
      let last = 0;
      for (const m of text.matchAll(CITE)) {
        const nums = m[1].split(",").map((n) => byN.get(Number(n.trim())));
        if (!nums.every(Boolean)) continue; // e.g. "[7]" when there is no source 7
        frag.append(text.slice(last, m.index));
        for (const s of nums) {
          const a = document.createElement("a");
          a.className = "cite";
          a.href = Markdown.sourceUrl(s);
          a.target = "_blank";
          a.rel = "noopener";
          a.title = `${s.filename}${s.page ? ", page " + s.page : ""}`;
          a.textContent = `[${s.n}]`;
          frag.append(a);
        }
        last = m.index + m[0].length;
      }
      if (last === 0) continue;
      frag.append(text.slice(last));
      node.replaceWith(frag);
    }
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    // Plain-HTTP office installs have no Clipboard API: fall back to a hidden textarea.
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    try { document.execCommand("copy"); } finally { ta.remove(); }
    return Promise.resolve();
  }

  function enhance(root) {
    for (const pre of root.querySelectorAll("pre")) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "copy-code";
      btn.textContent = "Copy";
      btn.addEventListener("click", () => {
        copyText(pre.querySelector("code")?.textContent ?? pre.textContent).then(() => {
          btn.textContent = "Copied";
          setTimeout(() => (btn.textContent = "Copy"), 1500);
        });
      });
      pre.appendChild(btn);
    }
    for (const table of root.querySelectorAll("table")) {
      const wrap = document.createElement("div");
      wrap.className = "table-wrap"; // scroll sideways on small screens
      table.replaceWith(wrap);
      wrap.appendChild(table);
    }
  }

  return {
    sourceUrl: (s) => `/api/documents/${encodeURIComponent(s.document_id)}/file` + (s.page ? `#page=${s.page}` : ""),
    escapeHtml,
    /** Render Markdown into `el` (replacing its contents). */
    render(el, text, sources) {
      const html = purifier.sanitize(md.parse(text || ""), PURIFY);
      const tpl = document.createElement("template");
      tpl.innerHTML = html;
      linkCitations(tpl.content, sources);
      enhance(tpl.content);
      el.replaceChildren(tpl.content);
    },
  };
})();
