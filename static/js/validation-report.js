// The validation report window: the report in the chosen format, then Download.
// Opened by saveValidationReport in templates/webchat.html; served by validation_module (report_script).
// The server makes the file for the preview and keeps it, so Download gives exactly the file that was shown.
const API = "/api/web/validation-report";
const TYPES = {
  pdf: ["PDF", "application/pdf"],
  xlsx: ["Excel", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"],
  docx: ["Word", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"],
  pptx: ["PowerPoint", "application/vnd.openxmlformats-officedocument.presentationml.presentation"],
};
const CSS = `
  .vrep { position: fixed; inset: 0; z-index: 35; display: grid; place-items: center; padding: 3vh 3vw; background: rgba(10,9,20,.6); backdrop-filter: blur(6px); }
  .vrep-win { width: min(1080px, 100%); height: 100%; display: flex; flex-direction: column; overflow: hidden; border-radius: 22px; color: var(--ink);
              background: var(--surface); border: 1px solid var(--line); box-shadow: var(--shadow-lg); }
  .vrep-top { display: flex; align-items: center; gap: 10px; padding: 12px 12px 12px 18px; border-bottom: 1px solid var(--line); }
  .vrep-top b { flex: 1; min-width: 0; font-size: 15px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .vrep-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; padding: 10px 18px; border-bottom: 1px solid var(--line); }
  .vrep-tabs { display: flex; gap: 4px; padding: 4px; border-radius: 12px; background: var(--surface2); margin-inline-end: auto; }
  .vrep button { font: inherit; cursor: pointer; } .vrep button:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .vrep-tabs button, .vrep-sheets button { border: 0; border-radius: 9px; padding: 7px 13px; background: none; color: var(--muted); font-size: 13.5px; font-weight: 600; }
  .vrep-tabs button[aria-selected=true], .vrep-sheets button[aria-selected=true] { background: var(--surface); color: var(--ink); box-shadow: var(--shadow-sm); }
  .vrep-get { border: 0; border-radius: 11px; padding: 10px 18px; font-weight: 700; font-size: 14px; color: #fff; background: linear-gradient(135deg, #6366f1, #8b5cf6); }
  .vrep-get:disabled { opacity: .5; cursor: default; }
  .vrep-x { border: 0; width: 36px; height: 36px; border-radius: 10px; background: none; color: var(--muted); font-size: 22px; line-height: 1; }
  .vrep-x:hover { background: var(--surface2); color: var(--ink); }
  .vrep-body { flex: 1; overflow: auto; padding: 18px; background: var(--bg); }
  .vrep-body img.page { display: block; width: 100%; max-width: 820px; height: auto; margin: 0 auto 16px; background: #fff; border-radius: 4px; box-shadow: 0 2px 14px rgba(10,9,20,.25); }
  .vrep-note { text-align: center; color: var(--muted); padding: 12vh 20px; } .vrep-note.small { padding: 4px 20px 14px; font-size: 13px; }
  .vrep-spin { width: 34px; height: 34px; margin: 0 auto 14px; border-radius: 50%; border: 3px solid var(--line); border-top-color: var(--accent); animation: vrepspin 1s linear infinite; }
  @keyframes vrepspin { to { transform: rotate(360deg); } }
  .vrep-sheets { display: flex; gap: 4px; margin-bottom: 10px; overflow-x: auto; }
  .vrep-grid { overflow-x: auto; background: #fff; border-radius: 4px; box-shadow: 0 2px 14px rgba(10,9,20,.25); color: #262626; font: 14px/1.4 Calibri, Carlito, Arial, sans-serif; padding: 14px; }
  .vrep-paper { position: relative; width: max-content; min-width: 100%; min-height: 470px; }
  .vrep-paper::after { content: ""; position: absolute; inset: 0; background: var(--mark) center top / auto 470px repeat-y; pointer-events: none; }
  .vrep-grid table { border-collapse: collapse; table-layout: fixed; color: #262626; font: inherit; } .vrep-grid td, .vrep-grid th { padding: 4px 6px; vertical-align: top; text-align: start; overflow-wrap: anywhere; }
  .vrep-grid .cell { border: 1px solid #C9D3E6; } .vrep-grid th.cell { background: #2F56A3; color: #fff; } .vrep-grid tr.alt .cell { background: #EEF2FA; }
  .vrep-grid .free { white-space: nowrap; color: #6B6B6B; font-size: 12px; height: 22px; } .vrep-grid .title { color: #1C3666; font-weight: 700; font-size: 18px; }
  @media (max-width: 640px) { .vrep { padding: 0; } .vrep-win { border-radius: 0; border: 0; } .vrep-body { padding: 10px; } }
  @media (prefers-reduced-motion: reduce) { .vrep-spin { animation-duration: 4s; } }`;

const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
let close = null;                                              // closes the open window, if any

export function open({ chat, id, format, language, t, toast }) {
  if (!TYPES[format]) return;
  if (close) close();
  if (!document.getElementById("vrepCss")) { const s = el("style"); s.id = "vrepCss"; s.textContent = CSS; document.head.append(s); }
  const before = document.activeElement, made = {};            // made: format -> the server's answer, and the file once it has arrived
  let current = null, saving = false;

  const root = el("div", "vrep"), win = el("div", "vrep-win"), top = el("div", "vrep-top"), bar = el("div", "vrep-bar"), body = el("div", "vrep-body");
  const name = el("b"), x = el("button", "vrep-x", "×"), tabs = el("div", "vrep-tabs"), get = el("button", "vrep-get", t("Download"));
  name.setAttribute("data-no-i18n", "");                       // the rest of the window follows the language of the page
  win.setAttribute("role", "dialog"); win.setAttribute("aria-modal", "true"); win.setAttribute("aria-label", t("Validation report"));
  x.type = get.type = "button"; x.setAttribute("aria-label", t("Close")); body.tabIndex = 0; body.setAttribute("aria-live", "polite");
  tabs.setAttribute("role", "tablist");
  for (const f in TYPES) {
    const b = el("button", "", TYPES[f][0]); b.type = "button"; b.dataset.format = f; b.setAttribute("role", "tab"); b.onclick = () => show(f); tabs.append(b);
  }
  top.append(name, x); bar.append(tabs, get); win.append(top, bar, body); root.append(win); document.body.append(root);

  const key = e => {
    if (e.key === "Escape") { e.stopPropagation(); close(); }
    if (e.key !== "Tab") return;                               // the focus stays in the window
    const all = [...win.querySelectorAll("button:not(:disabled), [tabindex='0']")], first = all[0], last = all[all.length - 1];
    if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  };
  document.addEventListener("keydown", key, true);
  close = () => { document.removeEventListener("keydown", key, true); root.remove(); close = null; if (before && before.isConnected) before.focus(); };
  x.onclick = () => close(); root.onclick = e => { if (e.target === root) close(); };
  get.onclick = () => save(current);
  x.focus();
  show(format);

  const request = f => ({ method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ c: chat, id, format: f, language }) });
  async function ask(path, f) {
    const r = await fetch(API + path, request(f));
    if (r.status === 401) { location.href = "/auth/login?next=/app"; throw new Error("Please sign in again."); }
    if (!r.ok) {
      const said = await r.json().catch(() => ({}));
      throw Object.assign(new Error(said.error || "I couldn't create the report. Please try again."), { reason: said.reason || `HTTP ${r.status}` });
    }
    return r;
  }

  async function show(f) {
    current = f; get.disabled = true; name.textContent = t("Validation report");
    tabs.querySelectorAll("button").forEach(b => b.setAttribute("aria-selected", String(b.dataset.format === f)));
    if (!made[f] || made[f].info.wait) {
      const wait = el("div", "vrep-note"), text = el("div", "", t("Creating your report…")); wait.append(el("div", "vrep-spin"), text); body.replaceChildren(wait);
      await null;                                              // "request" below is ready once open() has finished
      try {
        for (;;) {                                             // Word and PowerPoint previews can take a minute: ask again until it's there
          const info = await (await ask("/preview", f)).json();
          if (info.making) {                                   // the file itself isn't ready yet
            await new Promise(r => setTimeout(r, 1000));
            if (current !== f || !root.isConnected) return;
            continue;
          }
          if (!made[f]) made[f] = { blob: ask("", f).then(r => r.blob()).catch(() => null) };   // fetched now, so "Save as" can write it at once
          made[f].info = info;
          if (current !== f || !root.isConnected) return;      // another format was chosen meanwhile, or the window was closed
          name.textContent = name.title = info.name; get.disabled = saving;
          if (!info.wait) break;
          text.textContent = t("Preparing the preview. This can take a minute. You can already download the report.");
          await new Promise(r => setTimeout(r, 1000));
          if (current !== f || !root.isConnected) return;
        }
      } catch (e) {
        if (current === f && root.isConnected) problem(f, e.message, e.reason || e.name, true);
        return;
      }
    }
    const { info } = made[f];
    name.textContent = name.title = info.name; get.disabled = saving; body.scrollTop = 0;
    if (info.pages) pages(info); else if (info.sheets) sheets(info, 0); else problem(f, info.message, info.reason);
  }

  function problem(f, message, reason, again) {                // what went wrong, with a word IT can look up in VIRA's log
    const note = el("div", "vrep-note"); note.append(el("div", "", t(message)));
    if (reason) { const r = el("div", "vrep-note small", `[Validation] ${f}: ${reason}`); r.setAttribute("data-no-i18n", ""); note.append(r); }
    if (again) { const b = el("button", "vrep-get", t("Try again")); b.type = "button"; b.onclick = () => show(f); note.append(b); }
    body.replaceChildren(note);
  }

  function pages(info) {
    body.replaceChildren(...info.pages.map((p, i) => { const g = el("img", "page"); g.width = p.w; g.height = p.h; g.alt = `${t("Page")} ${i + 1} / ${info.total}`; g.src = p.src; return g; }));
    if (info.total > info.pages.length) body.append(el("div", "vrep-note small", `${info.pages.length} / ${info.total}. ${t("Download the report to see every page.")}`));
  }

  function sheets(info, at) {                                  // Excel, drawn the way the workbook looks
    const list = el("div", "vrep-sheets"), grid = el("div", "vrep-grid"), paper = el("div", "vrep-paper"), table = el("table"), cols = el("colgroup"), s = info.sheets[at];
    info.sheets.forEach((o, i) => { const b = el("button", "", o.name); b.type = "button"; b.setAttribute("aria-selected", String(i === at)); b.onclick = () => sheets(info, i); list.append(b); });
    s.widths.forEach(w => { const c = el("col"); c.style.width = Math.round(w * 7.2) + "px"; cols.append(c); });
    table.style.width = Math.round(s.widths.reduce((a, b) => a + b, 0) * 7.2) + "px"; table.append(cols);
    s.rows.forEach((row, r) => {
      const tr = el("tr"), inside = r >= s.head && r <= s.end;
      if (inside) { s.widths.forEach((_, c) => tr.append(el(r === s.head ? "th" : "td", "cell", row[c] ?? ""))); if ((r - s.head) % 2 === 0 && r > s.head) tr.className = "alt"; }
      else { const td = el("td", r ? "free" : "free title", row[0] ?? ""); td.colSpan = s.widths.length; tr.append(td); }
      table.append(tr);
    });
    paper.style.setProperty("--mark", `url("${info.watermark}")`);
    for (const e of [list, grid]) e.setAttribute("data-no-i18n", "");   // already in the report's language
    paper.append(table); grid.append(paper); body.replaceChildren(list, grid);
  }

  function normalDownload(f) {                                 // the server sends the file; the browser puts it in its download folder
    const a = el("a"); a.href = `${API}?${new URLSearchParams({ c: chat, id, format: f, language })}`; a.download = made[f].info.name;
    document.body.append(a); a.click(); a.remove();
    toast(t("Report downloaded. Look in your Downloads folder."));
  }

  async function save(f) {
    if (saving || !made[f]) return;
    saving = true; get.disabled = true;
    let target = null;
    try {
      if (!window.showSaveFilePicker) return normalDownload(f);
      try {                                                    // Edge and Chrome: "Save as". It has to open right after the click
        target = await window.showSaveFilePicker({ id: "vira-reports", suggestedName: made[f].info.name, types: [{ description: TYPES[f][0], accept: { [TYPES[f][1]]: ["." + f] } }] });
      } catch (e) {
        if (e.name === "AbortError") return;                   // cancelled: the window stays open
        throw e;
      }
      const blob = await made[f].blob || await (await ask("", f)).blob();
      const out = await target.createWritable(); await out.write(blob); await out.close();
      toast(`${t("Report saved:")} ${target.name}`);
    } catch (e) {                                              // company settings or the browser's protection can refuse that file: download it normally
      console.warn("[VIRA] Save as failed, using a normal download:", e.name, e.message);
      if (target && target.remove) try { if (!(await target.getFile()).size) await target.remove(); } catch {}   // no empty file left behind
      normalDownload(f);
    } finally { saving = false; get.disabled = !made[current]; }
  }
}
