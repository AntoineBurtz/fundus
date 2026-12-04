/* Fundus – Scans und Handschriften: Zeilen korrigieren, Faksimile, Ausschnitte */
(function () {
  "use strict";
  const box = document.querySelector(".scan");
  if (!box) return;
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  async function api(method, url, body) {
    const res = await fetch(url, {
      method, headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || data.detail || res.statusText);
    return data;
  }

  // Neu laden, Ansicht und Scrollposition behalten (app.js stellt die Position wieder her)
  function reload(view, hash) {
    sessionStorage.setItem("fundus-scroll", JSON.stringify({ path: location.pathname, y: window.scrollY }));
    const url = new URL(location.href);
    url.searchParams.set("view", view || box.dataset.view);
    ["msg", "line", "h", "edit"].forEach((k) => url.searchParams.delete(k));
    url.hash = hash || "";
    location.replace(url.toString());
  }

  // ------------------------------------------------ Ansichten
  let dirty = false;  // Text geändert → Lesefassung muss neu geladen werden
  function setView(view, push = true) {
    if (view === "lesen" && dirty) return reload("lesen");
    box.dataset.view = view;
    $$(".view-tabs button", box).forEach((b) => b.classList.toggle("on", b.dataset.view === view));
    $$(".scan-pane", box).forEach((p) => p.classList.toggle("on", p.dataset.pane === view));
    if (push) {
      const url = new URL(location.href);
      url.searchParams.set("view", view);
      url.searchParams.delete("line");
      history.replaceState(null, "", url.toString());
    }
  }
  $$(".view-tabs button", box).forEach((b) => b.addEventListener("click", () => setView(b.dataset.view)));
  setView(box.dataset.view, false);

  function showLine(id, view = "zeilen") {
    setView(view);
    const el = view === "zeilen" ? document.getElementById(`line-${id}`)
      : $(`.fx-line[data-line="${id}"]`, box);
    if (!el) return;
    $$(".line.focus, .fx-line.focus", box).forEach((x) => x.classList.remove("focus"));
    el.classList.add("focus");
    el.scrollIntoView({ block: "center", behavior: "smooth" });
    if (view === "zeilen") { const ta = $(".ln-text", el); if (ta) setTimeout(() => ta.focus({ preventScroll: true }), 300); }
  }

  // Einstieg über Suchtreffer: ?line=…
  if (box.dataset.focusLine) setTimeout(() => showLine(box.dataset.focusLine), 150);

  // ------------------------------------------------ Zeilen bearbeiten
  const autosize = (ta) => { ta.style.height = "auto"; ta.style.height = `${ta.scrollHeight + 2}px`; };
  $$(".ln-text", box).forEach((ta) => {
    autosize(ta);
    ta.dataset.saved = ta.value;
    ta.addEventListener("input", () => autosize(ta));
    ta.addEventListener("blur", () => saveLine(ta.closest(".line")));
    ta.addEventListener("keydown", (e) => {
      if (e.key !== "Enter" || e.shiftKey) return;
      e.preventDefault();
      const li = ta.closest(".line");
      saveLine(li, (e.ctrlKey || e.metaKey) ? { status: "geprüft" } : null);
      const lines = $$(".line", box);
      const next = lines[lines.indexOf(li) + 1];
      if (next) { const n = $(".ln-text", next); n.focus(); n.scrollIntoView({ block: "center", behavior: "smooth" }); }
    });
  });

  async function saveLine(li, extra) {
    const ta = $(".ln-text", li);
    const body = Object.assign({}, extra || {});
    if (ta.value.replace(/\s+/g, " ").trim() !== ta.dataset.saved.replace(/\s+/g, " ").trim()) body.text = ta.value;
    if (!Object.keys(body).length) return;
    const flag = $(".ln-saved", li);
    try {
      const res = await api("PATCH", `/api/scan/lines/${li.dataset.line}`, body);
      ta.value = res.text; ta.dataset.saved = res.text; autosize(ta);
      if ("text" in body) dirty = true;
      applyLineState(li, res);
      flag.textContent = "gespeichert"; flag.classList.remove("err");
      setTimeout(() => (flag.textContent = ""), 1400);
    } catch (err) {
      flag.textContent = "Fehler: " + err.message; flag.classList.add("err");
    }
  }

  function applyLineState(li, res) {
    li.classList.toggle("st-geprüft", res.status === "geprüft");
    li.classList.toggle("st-maschinell", res.status !== "geprüft");
    li.classList.toggle("unsure", !!res.uncertain);
    li.classList.toggle("empty", !res.text);
    $(".ln-ok", li).setAttribute("aria-pressed", String(res.status === "geprüft"));
    $(".ln-unsure", li).setAttribute("aria-pressed", String(!!res.uncertain));
    if (res.origin) $(".ln-origin", li).textContent = res.origin;
    const g = $(`.fx-line[data-line="${li.dataset.line}"]`, box);
    if (g) { g.classList.toggle("checked", res.status === "geprüft"); g.classList.toggle("unsure", !!res.uncertain); }
    updateStats();
  }

  function updateStats() {
    const lines = $$(".line", box);
    const checked = lines.filter((l) => l.classList.contains("st-geprüft")).length;
    const meter = $(".scan-stats .meter span", box);
    if (meter && lines.length) meter.style.width = `${(checked / lines.length) * 100}%`;
  }

  $$(".line", box).forEach((li) => {
    $(".ln-ok", li).addEventListener("click", () => saveLine(li, {
      status: li.classList.contains("st-geprüft") ? "maschinell" : "geprüft" }));
    $(".ln-unsure", li).addEventListener("click", () => saveLine(li, {
      uncertain: !li.classList.contains("unsure") }));
    $(".ln-del", li).addEventListener("click", async () => {
      if (!window.confirm("Zeile löschen?")) return;
      await api("DELETE", `/api/scan/lines/${li.dataset.line}`);
      reload("zeilen");
    });
  });

  $$("[data-goto-page]", box).forEach((b) => b.addEventListener("click", () => {
    setView("faksimile");
    const fig = document.getElementById(`page-${b.dataset.gotoPage}`);
    if (fig) fig.scrollIntoView({ block: "start", behavior: "smooth" });
  }));

  // Lesefassung: Doppelklick auf eine Zeile → Bildzeile zeigen
  const reader = $("#reader", box);
  if (reader) reader.addEventListener("dblclick", (e) => {
    const blk = e.target.closest(".blk[data-line]");
    if (blk) { window.getSelection().removeAllRanges(); showLine(blk.dataset.line); }
  });
  // Zitat-Angabe in der Seitenleiste → Stelle im Bild
  $$("[data-line-jump]").forEach((b) => b.addEventListener("click", () => {
    const off = Number(b.dataset.lineJump);
    const blk = $$(".blk[data-line]", box).filter((x) => Number(x.dataset.off) <= off).pop();
    if (blk) showLine(blk.dataset.line);
  }));

  // ------------------------------------------------ Faksimile
  const toggle = $("#fax-lines");
  if (toggle) toggle.addEventListener("change", () => box.classList.toggle("hide-lines", !toggle.checked));
  const mode = () => ($("input[name=faxmode]:checked", box) || { value: "view" }).value;
  $$("input[name=faxmode]", box).forEach((r) => r.addEventListener("change", () => {
    box.classList.toggle("drawing", mode() !== "view");
  }));

  $$(".fx-line", box).forEach((g) => g.addEventListener("click", () => {
    if (mode() === "view") showLine(g.dataset.line);
  }));
  $$(".fx-region", box).forEach((g) => g.addEventListener("click", () => {
    if (mode() !== "view") return;
    const card = document.getElementById(`region-${g.dataset.region}`);
    if (card) { card.scrollIntoView({ block: "center", behavior: "smooth" }); card.classList.add("focus"); }
  }));

  function toImage(svg, ev) {
    const r = svg.getBoundingClientRect();
    const w = Number(svg.dataset.w), h = Number(svg.dataset.h);
    return {
      x: Math.max(0, Math.min(w, ((ev.clientX - r.left) / r.width) * w)),
      y: Math.max(0, Math.min(h, ((ev.clientY - r.top) / r.height) * h)),
    };
  }

  $$(".fax-stage svg", box).forEach((svg) => {
    let start = null, temp = null;
    svg.addEventListener("pointerdown", (ev) => {
      if (mode() === "view" || ev.button !== 0) return;
      ev.preventDefault();
      svg.setPointerCapture(ev.pointerId);
      start = toImage(svg, ev);
      temp = document.createElementNS("http://www.w3.org/2000/svg", "rect");
      temp.setAttribute("class", mode() === "line" ? "fx-draw" : "fx-draw region");
      svg.appendChild(temp);
    });
    svg.addEventListener("pointermove", (ev) => {
      if (!start) return;
      const p = toImage(svg, ev);
      temp.setAttribute("x", Math.min(start.x, p.x)); temp.setAttribute("y", Math.min(start.y, p.y));
      temp.setAttribute("width", Math.abs(p.x - start.x)); temp.setAttribute("height", Math.abs(p.y - start.y));
    });
    svg.addEventListener("pointerup", async (ev) => {
      if (!start) return;
      const p = toImage(svg, ev);
      const rect = { x: Math.min(start.x, p.x), y: Math.min(start.y, p.y), w: Math.abs(p.x - start.x), h: Math.abs(p.y - start.y) };
      start = null;
      const pageId = Number(svg.closest(".fax-page").dataset.page);
      if (rect.w < 6 || rect.h < 6) { temp.remove(); return; }
      try {
        if (mode() === "line") {
          await api("POST", "/api/scan/lines", { page_id: pageId, ...rect });
          reload("faksimile");
        } else {
          const label = window.prompt("Bezeichnung für den Ausschnitt (z. B. „Etikett 3: 2guttata“):", "");
          if (label === null) { temp.remove(); return; }
          await api("POST", "/api/scan/regions", { page_id: pageId, ...rect, label });
          reload("faksimile");
        }
      } catch (err) { temp.remove(); window.alert(err.message); }
    });
  });

  // ------------------------------------------------ Ausschnitte
  $$(".region[data-region]", box).forEach((li) => {
    const id = li.dataset.region;
    const save = (field, el) => api("PATCH", `/api/scan/regions/${id}`, { [field]: el.value }).catch((e) => window.alert(e.message));
    const lab = $(".rg-label", li), note = $(".rg-note", li);
    if (lab) lab.addEventListener("change", () => save("label", lab));
    if (note) note.addEventListener("change", () => save("note", note));
    const del = $(".rg-del", li);
    if (del) del.addEventListener("click", async () => {
      if (!window.confirm("Ausschnitt löschen?")) return;
      await api("DELETE", `/api/scan/regions/${id}`);
      reload("faksimile");
    });
  });

  // Seitenbezeichnung: speichern beim Verlassen des Feldes
  $$(".pg-label input", box).forEach((inp) => {
    const initial = inp.value;
    inp.addEventListener("change", () => { if (inp.value !== initial) inp.form.submit(); });
  });
})();
