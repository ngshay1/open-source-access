"use strict";
// Admin usage dashboard: headline figures, advice, three single-series charts (inline SVG,
// no library) each with a table view, and a per-person table. Uses api(), el() and $()
// from app.js.

const Usage = (() => {
  const SVG = "http://www.w3.org/2000/svg";
  const fmt = (n) => (n == null ? "–" : n >= 10000 ? `${(n / 1000).toFixed(n >= 100000 ? 0 : 1)}K` : n.toLocaleString());
  const svg = (tag, attrs = {}) => {
    const n = document.createElementNS(SVG, tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    return n;
  };
  let days = 30;

  // ---------------------------------------------------------------- tooltip (one, shared)
  let tip;
  function showTip(target, title, value) {
    if (!tip) {
      tip = el("div", "chart-tip");
      document.body.appendChild(tip);
    }
    tip.replaceChildren(el("strong", "", value), el("div", "muted", title));
    const dialog = target.closest("dialog");
    if (dialog && tip.parentElement !== dialog) dialog.appendChild(tip); // stay above the modal
    const r = target.getBoundingClientRect();
    tip.style.display = "block";
    const w = tip.offsetWidth;
    tip.style.left = `${Math.min(Math.max(8, r.left + r.width / 2 - w / 2), innerWidth - w - 8)}px`;
    tip.style.top = `${Math.max(8, r.top - tip.offsetHeight - 8)}px`;
  }
  function hideTip() {
    if (tip) tip.style.display = "none";
  }

  // Nice round axis ticks: 0 and 2-4 steps up to >= max.
  function ticks(max) {
    if (max <= 0) return [0, 1];
    const raw = max / 3;
    const mag = 10 ** Math.floor(Math.log10(raw));
    const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
    const out = [];
    for (let v = 0; v <= max + step * 0.001; v += step) out.push(+v.toFixed(6));
    if (out[out.length - 1] < max) out.push(+(out[out.length - 1] + step).toFixed(6));
    return out;
  }

  // ---------------------------------------------------------------- charts
  const W = 640, H = 200, PAD = { l: 40, r: 8, t: 10, b: 24 };

  function frame(yTicks, yFmt) {
    const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "chart", role: "img" });
    const top = yTicks[yTicks.length - 1] || 1;
    const y = (v) => PAD.t + (H - PAD.t - PAD.b) * (1 - v / top);
    for (const t of yTicks) {
      root.appendChild(svg("line", { x1: PAD.l, x2: W - PAD.r, y1: y(t), y2: y(t), class: t ? "grid" : "axis" }));
      const label = svg("text", { x: PAD.l - 6, y: y(t) + 4, class: "tick", "text-anchor": "end" });
      label.textContent = yFmt(t);
      root.appendChild(label);
    }
    return { root, y };
  }

  function xLabels(root, items, xCenter, every) {
    const last = items.length - 1;
    items.forEach((it, i) => {
      // every Nth label, plus the last one, without crowding the last one
      if (i !== last && (i % every || last - i < every)) return;
      const t = svg("text", { x: xCenter(i), y: H - 6, class: "tick", "text-anchor": "middle" });
      t.textContent = it.short;
      root.appendChild(t);
    });
  }

  /** Columns: one series. items: [{label, short, value, display}] */
  function columns(items, { yFmt = fmt, every = 1 } = {}) {
    const { root, y } = frame(ticks(Math.max(...items.map((i) => i.value), 0)), yFmt);
    const band = (W - PAD.l - PAD.r) / items.length;
    const bw = Math.min(24, Math.max(2, band - 2)); // <= 24px wide, >= 2px surface gap
    const cx = (i) => PAD.l + band * i + band / 2;
    items.forEach((it, i) => {
      const top = y(it.value), base = y(0), x = cx(i) - bw / 2;
      if (it.value > 0) {
        const r = Math.min(4, bw / 2, base - top); // rounded data end, square at the baseline
        root.appendChild(svg("path", {
          class: "bar",
          d: `M${x},${base} V${top + r} Q${x},${top} ${x + r},${top} H${x + bw - r} Q${x + bw},${top} ${x + bw},${top + r} V${base} Z`,
        }));
      }
      // hit target: the whole band, keyboard-focusable
      const hit = svg("rect", { x: PAD.l + band * i, y: PAD.t, width: band, height: base - PAD.t,
                                class: "hit", tabindex: 0, "aria-label": `${it.label}: ${it.display}` });
      const on = () => { hit.classList.add("on"); showTip(hit, it.label, it.display); };
      const off = () => { hit.classList.remove("on"); hideTip(); };
      hit.addEventListener("pointerenter", on);
      hit.addEventListener("focus", on);
      hit.addEventListener("pointerleave", off);
      hit.addEventListener("blur", off);
      root.appendChild(hit);
    });
    xLabels(root, items, cx, every);
    return root;
  }

  /** Line: one series, gaps where value is null; crosshair + tooltip per x. */
  function line(items, { yFmt = fmt, every = 1 } = {}) {
    const vals = items.map((i) => i.value).filter((v) => v != null);
    const { root, y } = frame(ticks(Math.max(...vals, 0)), yFmt);
    const step = (W - PAD.l - PAD.r) / items.length;
    const cx = (i) => PAD.l + step * i + step / 2;
    let d = "", pen = false;
    items.forEach((it, i) => {
      if (it.value == null) { pen = false; return; }
      d += `${pen ? "L" : "M"}${cx(i)},${y(it.value)} `;
      pen = true;
    });
    if (d) root.appendChild(svg("path", { d, class: "line" }));
    // lone points (no neighbours) still need a visible mark
    items.forEach((it, i) => {
      const alone = it.value != null && items[i - 1]?.value == null && items[i + 1]?.value == null;
      if (alone) root.appendChild(svg("circle", { cx: cx(i), cy: y(it.value), r: 4, class: "dot" }));
    });
    const hair = svg("line", { y1: PAD.t, y2: H - PAD.b, class: "crosshair" });
    const dot = svg("circle", { r: 4, class: "dot" });
    hair.style.display = dot.style.display = "none";
    root.append(hair, dot);
    items.forEach((it, i) => {
      const hit = svg("rect", { x: PAD.l + step * i, y: PAD.t, width: step, height: H - PAD.t - PAD.b,
                                class: "hit", tabindex: 0, "aria-label": `${it.label}: ${it.display}` });
      const on = () => {
        hair.setAttribute("x1", cx(i)); hair.setAttribute("x2", cx(i)); hair.style.display = "";
        if (it.value != null) { dot.setAttribute("cx", cx(i)); dot.setAttribute("cy", y(it.value)); dot.style.display = ""; }
        else dot.style.display = "none";
        showTip(hit, it.label, it.display);
      };
      const off = () => { hair.style.display = dot.style.display = "none"; hideTip(); };
      hit.addEventListener("pointerenter", on);
      hit.addEventListener("focus", on);
      hit.addEventListener("pointerleave", off);
      hit.addEventListener("blur", off);
      root.appendChild(hit);
    });
    xLabels(root, items, cx, every);
    return root;
  }

  function table(headers, rows) {
    const t = el("table", "data-table");
    const tr = el("tr");
    headers.forEach((h) => tr.appendChild(el("th", "", h)));
    t.appendChild(el("thead")).appendChild(tr);
    const body = el("tbody");
    rows.forEach((r) => {
      const row = el("tr");
      r.forEach((c) => row.appendChild(el("td", "", String(c))));
      body.appendChild(row);
    });
    t.appendChild(body);
    return t;
  }

  function figure(title, note, chartEl, tableEl) {
    const f = el("figure", "chart-card");
    f.appendChild(el("figcaption", "", title));
    if (note) f.appendChild(el("div", "muted small", note));
    f.appendChild(chartEl);
    const det = el("details", "table-view");
    det.appendChild(el("summary", "", "Show as table"));
    det.appendChild(tableEl);
    f.appendChild(det);
    return f;
  }

  function tile(label, value, sub) {
    const t = el("div", "stat");
    t.appendChild(el("div", "stat-label", label));
    t.appendChild(el("div", "stat-value", value));
    if (sub) t.appendChild(el("div", "stat-sub", sub));
    return t;
  }

  const ICON = { good: "✓", warning: "!", serious: "✕" };
  const LABEL = { good: "Good", warning: "Attention", serious: "Problem" };

  // ---------------------------------------------------------------- dashboard
  async function load() {
    const box = $("usage-body");
    box.replaceChildren(el("p", "muted", "Loading…"));
    for (const b of document.querySelectorAll("#usage-range button")) b.classList.toggle("on", +b.dataset.days === days);
    $("usage-csv").href = `/api/admin/usage.csv?days=${days}`;
    let u;
    try {
      u = await api(`/api/admin/usage?days=${days}`);
    } catch (err) {
      box.replaceChildren(el("p", "error", err.message));
      return;
    }
    const t = u.totals;
    const parts = [];
    if (!u.tracking) parts.push(el("p", "advice warning", "Usage tracking is off (USAGE_TRACKING=off), so nothing new is recorded."));

    const tiles = el("div", "stats");
    tiles.append(
      tile("Questions asked", fmt(t.requests), t.with_documents ? `${fmt(t.with_documents)} used documents` : ""),
      tile("People", fmt(t.people), ""),
      tile("Typical wait", t.wait_median_s == null ? "–" : `${t.wait_median_s} s`,
           t.wait_p95_s == null ? "" : `95% started within ${t.wait_p95_s} s`),
      tile("Speed", t.speed_median_tps == null ? "–" : `${t.speed_median_tps} tok/s`, "median while answering"),
      tile("Tokens", fmt(t.tokens), t.tokens_estimated ? "estimated" : "reported by the model server"),
      tile("Failed / stopped", `${fmt(t.errors)} / ${fmt(t.stopped)}`, ""),
    );
    parts.push(tiles);

    const advice = el("ul", "advice-list");
    for (const a of u.advice) {
      const li = el("li", `advice ${a.status}`);
      li.append(el("span", "advice-icon", ICON[a.status]), el("strong", "", `${LABEL[a.status]}: `), a.text);
      advice.appendChild(li);
    }
    parts.push(advice);

    const every = Math.ceil(u.daily.length / 8);
    const dayLabel = (d) => new Date(d + "T00:00").toLocaleDateString(undefined, { month: "short", day: "numeric" });
    const daily = u.daily.map((d) => ({ label: dayLabel(d.date), short: dayLabel(d.date), value: d.requests,
                                        display: `${d.requests} question${d.requests === 1 ? "" : "s"}, ${d.people} ${d.people === 1 ? "person" : "people"}` }));
    parts.push(figure("Questions per day", "", columns(daily, { every }),
      table(["Day", "Questions", "People", "Tokens", "Slowest start (95%)"],
            u.daily.map((d) => [d.date, d.requests, d.people, fmt(d.tokens), d.wait_p95_s == null ? "–" : `${d.wait_p95_s} s`]))));

    const hours = u.hours.map((n, h) => ({ label: `${String(h).padStart(2, "0")}:00–${String(h).padStart(2, "0")}:59`,
                                          short: String(h).padStart(2, "0"), value: n, display: `${n} question${n === 1 ? "" : "s"}` }));
    parts.push(figure("Busiest hours", "When questions are asked, all days combined", columns(hours, { every: 3 }),
      table(["Hour", "Questions"], hours.map((h) => [h.label, h.value]))));

    const waits = u.daily.map((d) => ({ label: dayLabel(d.date), short: dayLabel(d.date), value: d.wait_p95_s,
                                        display: d.wait_p95_s == null ? "no questions" : `95% started within ${d.wait_p95_s} s` }));
    parts.push(figure("Wait before answers start", "95th percentile per day: lower is better", line(waits, { every, yFmt: (v) => `${v} s` }),
      table(["Day", "95% started within"], u.daily.map((d) => [d.date, d.wait_p95_s == null ? "–" : `${d.wait_p95_s} s`]))));

    const people = el("figure", "chart-card");
    people.appendChild(el("figcaption", "", "People"));
    people.appendChild(u.users.length
      ? table(["Name", "Questions", "Used documents", "Tokens", "Last active"],
              u.users.map((p) => [p.username, p.requests, p.documents, fmt(p.tokens), new Date(p.last * 1000).toLocaleString()]))
      : el("p", "muted", "Nobody has asked anything in this period."));
    parts.push(people);
    if (u.models.length > 1) {
      const m = el("figure", "chart-card");
      m.appendChild(el("figcaption", "", "Models"));
      m.appendChild(table(["Model", "Questions"], u.models.map((x) => [x.model, x.requests])));
      parts.push(m);
    }
    box.replaceChildren(...parts);
  }

  function init() {
    $("usage-btn").addEventListener("click", () => {
      $("usage-dialog").showModal();
      document.querySelector(".sidebar").classList.remove("open");
      load();
    });
    $("usage-close").addEventListener("click", () => { hideTip(); $("usage-dialog").close(); });
    for (const b of document.querySelectorAll("#usage-range button")) {
      b.addEventListener("click", () => { days = +b.dataset.days; load(); });
    }
  }
  return { init, load, ticks };
})();
Usage.init();
